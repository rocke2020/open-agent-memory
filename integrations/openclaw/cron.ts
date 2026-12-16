import { createHash } from 'node:crypto';
import { completedCronFiles, cronFileTool, execInvocation, readConfirmedText, settleExec, settleWrite, writeInvocation } from './cron-files.ts';
import { publishScheduledResource, readImages } from './scheduled-resource.mjs';

const hash = (value) => createHash('sha256').update(JSON.stringify(value)).digest('hex');
const MAX_PENDING = 128;
const MAX_AGE_MS = 10 * 60 * 1000;

// The finished hook omits the terminal snapshot when the scheduler watchdog wins.
// Only its phase-qualified execution deadline distinguishes this path from an unspecified abort.
function recoverableFileFailure(event) {
  if (event.status !== 'error' || event.completionStatus !== 'failed' || event.deliverySuppressionReason) return false;
  const terminal = event.agentTerminal;
  if (!terminal) return /^cron: job execution timed out \(last phase: [^()\r\n]+\)$/.test(event.error ?? '');
  return terminal.version === 1 && terminal.lastAssistantStopReason === 'error' &&
    ['empty', 'reasoning_only', 'non_text'].includes(terminal.finalTextState);
}

export function registerCronCapture(api, config, request, safeError, finalAssistantMessage) {
  if (config.captureCronJobs !== true) return;
  const pending = new Map();
  let lifecycle = new AbortController();
  function identity(ctx) {
    if (ctx?.agentId !== config.targetAgentId || typeof ctx.sessionId !== 'string' ||
        !ctx.sessionId || typeof ctx.sessionKey !== 'string' ||
        !ctx.sessionKey.startsWith(`agent:${config.targetAgentId}:cron:`) ||
        !ctx.sessionKey.endsWith(`:run:${ctx.sessionId}`)) return;
    const pathJobId = ctx.sessionKey.slice(`agent:${config.targetAgentId}:cron:`.length, -`:run:${ctx.sessionId}`.length);
    if (!pathJobId || (ctx.jobId !== undefined && ctx.jobId !== pathJobId)) return;
    const key = JSON.stringify([ctx.sessionKey, ctx.sessionId]);
    if (!pending.get(key)?.consumed) return key;
  }
  function remove(key) {
    clearTimeout(pending.get(key)?.timer);
    pending.delete(key);
  }
  function expireUnmarked(key) {
    const item = pending.get(key);
    for (const files of [item?.writes, item?.inFlight]) {
      if (files) for (const file of files.values()) if (file.presented) return;
    }
    remove(key);
  }
  function entry(key) {
    const now = Date.now();
    for (const [id, item] of pending) if (now - item.at > MAX_AGE_MS) expireUnmarked(id);
    if (!pending.has(key)) {
      if (pending.size >= MAX_PENDING) remove(pending.keys().next().value);
      const timer = setTimeout(() => expireUnmarked(key), MAX_AGE_MS);
      timer.unref?.();
      pending.set(key, { at: now, timer });
    }
    const item = pending.get(key);
    item.at = now;
    item.timer.refresh();
    return item;
  }
  async function publish(jobId, key, content, event_time, signal, fileIdentity, images) {
    const parts = [config.userId, config.targetAgentId, key];
    const idempotencyKey = `oam-oc-cron-${hash(parts.concat(fileIdentity ?? [content, event_time]))}`;
    try {
      const receipt = await publishScheduledResource({ request: (path, body, key) => request(path, body, key, signal), userId: config.userId,
        key: idempotencyKey, text: content, images, createdAt: event_time,
        warn: message => api.logger.warn(`oam-openclaw: cron report job=${jobId} ${message}`) });
      api.logger.info(`oam-openclaw: cron report job=${jobId} operation=${receipt.operation_id}`);
    } catch (error) {
      api.logger.warn(`oam-openclaw: cron report job=${jobId} ${safeError(error)}`);
    }
  }
  async function publishFiles(jobId, key, files, abortSignal, edits = []) {
    const signal = lifecycle.signal;
    for (const write of files) {
      const content = await readConfirmedText(write);
      if (signal.aborted || abortSignal?.aborted) return;
      if (content === undefined) {
        api.logger.warn(`oam-openclaw: cron report job=${jobId} skipped: file no longer matches confirmed write`);
        continue;
      }
      const local = edits.filter(edit => edit.runId === write.runId);
      const images = local.length ? await readImages({ edits: local }, write.path, content, Infinity) : undefined;
      if (signal.aborted || abortSignal?.aborted) return;
      await publish(jobId, key, content, new Date(write.time).toISOString(), signal,
        ['file', write.runId, write.callId, write.path], images);
    }
  }
  async function flush(key, item) {
    if (!item.output || !item.finished) return;
    remove(key);
    if (item.abortSignal?.aborted) return;
    const files = completedCronFiles(item.writes, item.output);
    if (files.length) {
      // A repeated callback pair must not turn the same run's receipt into a second Resource.
      entry(key).consumed = true;
      return publishFiles(item.finished, key, files, item.abortSignal, item.edits);
    }
    await publish(item.finished, key, item.output.content, item.output.event_time, lifecycle.signal);
  }
  api.on('before_tool_call', (event, ctx) => {
    const key = identity(ctx);
    if (lifecycle.signal.aborted || !key || ctx.trigger !== 'cron') return;
    const call = writeInvocation(event, ctx);
    const execId = execInvocation(event, ctx);
    if (execId) (entry(key).executions ??= new Map()).set(execId, { runId: ctx.runId, start: Date.now() });
    if (call) (entry(key).inFlight ??= new Map()).set(call.callId, call);
  });
  api.on('after_tool_call', (event, ctx) => {
    const key = identity(ctx);
    if (lifecycle.signal.aborted || !key) return;
    const call = writeInvocation(event, ctx);
    const execId = execInvocation(event, ctx);
    if (execId) settleExec(pending.get(key), event, execId);
    if (call) settleWrite(entry(key), event, call);
  });
  api.on('cron_changed', async (event, ctx) => {
    const key = identity(event);
    const job = event?.job;
    if (lifecycle.signal.aborted || !key || event.action !== 'finished' || !job || event.jobId !== job.id ||
        job.agentId !== config.targetAgentId) return;
    if (job.payload?.kind !== 'agentTurn' || !['cron', 'every'].includes(job.schedule?.kind) || ctx?.abortSignal?.aborted) {
      remove(key);
      return;
    }
    const deliveryFailed = event.status === 'ok' && event.completionStatus === 'failed' && event.deliveryStatus === 'not-delivered';
    if (event.deliverySuppressionReason || event.status !== 'ok' || event.error ||
        (event.completionStatus && event.completionStatus !== 'succeeded' && !deliveryFailed)) {
      const item = pending.get(key);
      remove(key);
      if (!recoverableFileFailure(event)) return;
      const files = [...(item?.writes?.values() ?? [])].filter(write => write.presented && write.sha256);
      return publishFiles(job.id, key, files, ctx?.abortSignal, item?.edits);
    }
    const item = entry(key);
    delete item.inFlight;
    item.finished = job.id;
    item.abortSignal = ctx?.abortSignal;
    await flush(key, item);
  });
  return {
    createFileTool(ctx) { return cronFileTool(ctx, identity(ctx), pending, lifecycle.signal); },
    start() { if (lifecycle.signal.aborted) lifecycle = new AbortController(); },
    async observe(event, ctx) {
      const generation = lifecycle;
      const key = identity(ctx);
      if (generation.signal.aborted || !key || ctx.trigger !== 'cron' || !event?.success || !Array.isArray(event.messages)) return;
      try {
        const output = await finalAssistantMessage(event.messages, false);
        if (generation !== lifecycle || generation.signal.aborted) return;
        if (!output) {
          // The native agent_end hook can succeed even when the model's terminal message is an error.
          const item = pending.get(key);
          if (item?.writes?.size) delete item.output;
          else remove(key);
          return;
        }
        const item = entry(key);
        item.output = { ...output, runId: ctx.runId, workspaceDir: ctx.workspaceDir, sandboxed: ctx.sandboxed };
        await flush(key, item);
      } catch (error) {
        api.logger.warn(`oam-openclaw: cron output ${safeError(error)}`);
      }
    },
    clear() { lifecycle.abort(); for (const key of pending.keys()) remove(key); },
  };
}
