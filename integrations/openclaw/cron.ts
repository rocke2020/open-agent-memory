import { createHash } from 'node:crypto';
import { cronFileTool, readConfirmedText, settleWrite, writeInvocation } from './cron-files.ts';
import { publishScheduledResource } from './scheduled-resource.mjs';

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
    return JSON.stringify([ctx.sessionKey, ctx.sessionId]);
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
  async function publish(jobId, key, content, event_time, signal, fileIdentity) {
    const parts = [config.userId, config.targetAgentId, key];
    const idempotencyKey = `oam-oc-cron-${hash(parts.concat(fileIdentity ?? [content, event_time]))}`;
    try {
      const receipt = await publishScheduledResource({ request: (path, body, key) => request(path, body, key, signal), userId: config.userId,
        key: idempotencyKey, text: content, createdAt: event_time });
      api.logger.info(`oam-openclaw: cron report job=${jobId} operation=${receipt.operation_id}`);
    } catch (error) {
      api.logger.warn(`oam-openclaw: cron report job=${jobId} ${safeError(error)}`);
    }
  }
  async function flush(key, item) {
    if (!item.output || !item.finished) return;
    remove(key);
    await publish(item.finished, key, item.output.content, item.output.event_time, lifecycle.signal);
  }
  api.on('before_tool_call', (event, ctx) => {
    const key = identity(ctx);
    if (lifecycle.signal.aborted || !key || ctx.trigger !== 'cron') return;
    const call = writeInvocation(event, ctx);
    if (call) (entry(key).inFlight ??= new Map()).set(call.callId, call);
  });
  api.on('after_tool_call', (event, ctx) => {
    const key = identity(ctx);
    if (lifecycle.signal.aborted || !key) return;
    const call = writeInvocation(event, ctx);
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
      const signal = lifecycle.signal;
      for (const write of item?.writes?.values() ?? []) {
        if (!write.presented || !write.sha256) continue;
        const content = await readConfirmedText(write);
        if (signal.aborted || ctx?.abortSignal?.aborted) return;
        if (content === undefined) {
          api.logger.warn(`oam-openclaw: cron report job=${job.id} skipped: file no longer matches confirmed write`);
          continue;
        }
        await publish(job.id, key, content, new Date(write.time).toISOString(), signal, ['file', write.runId, write.callId, write.path]);
      }
      return;
    }
    const item = entry(key);
    delete item.inFlight;
    delete item.writes;
    item.finished = job.id;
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
        item.output = output;
        await flush(key, item);
      } catch (error) {
        api.logger.warn(`oam-openclaw: cron output ${safeError(error)}`);
      }
    },
    clear() { lifecycle.abort(); for (const key of pending.keys()) remove(key); },
  };
}
