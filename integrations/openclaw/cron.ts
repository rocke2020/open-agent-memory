import { createHash } from 'node:crypto';
import { publishScheduledResource } from './scheduled-resource.mjs';

const hash = (value) => createHash('sha256').update(JSON.stringify(value)).digest('hex');
const MAX_PENDING = 128;
const MAX_AGE_MS = 10 * 60 * 1000;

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
  function entry(key) {
    const now = Date.now();
    for (const [id, item] of pending) if (now - item.at > MAX_AGE_MS) remove(id);
    if (!pending.has(key)) {
      if (pending.size >= MAX_PENDING) remove(pending.keys().next().value);
      const timer = setTimeout(() => remove(key), MAX_AGE_MS);
      timer.unref?.();
      pending.set(key, { at: now, timer });
    }
    return pending.get(key);
  }
  async function flush(key, item) {
    if (!item.output || !item.finished) return;
    remove(key);
    const { content, event_time } = item.output;
    const idempotencyKey = `oam-oc-cron-${hash([config.userId, config.targetAgentId, key, content, event_time])}`;
    try {
      const signal = lifecycle.signal;
      const receipt = await publishScheduledResource({ request: (path, body, key) => request(path, body, key, signal), userId: config.userId,
        key: idempotencyKey, text: content, createdAt: event_time });
      api.logger.info(`oam-openclaw: cron report job=${item.finished} operation=${receipt.operation_id}`);
    } catch (error) {
      api.logger.warn(`oam-openclaw: cron report job=${item.finished} ${safeError(error)}`);
    }
  }
  api.on('cron_changed', async (event, ctx) => {
    const key = identity(event);
    const job = event?.job;
    if (lifecycle.signal.aborted || !key || event.action !== 'finished' || !job || event.jobId !== job.id ||
        job.agentId !== config.targetAgentId || job.payload?.kind !== 'agentTurn' ||
        !['cron', 'every'].includes(job.schedule?.kind) || ctx?.abortSignal?.aborted) return;
    if (event.status !== 'ok' || event.error || event.deliverySuppressionReason ||
        (event.completionStatus && event.completionStatus !== 'succeeded')) {
      remove(key);
      return;
    }
    const item = entry(key);
    item.finished = job.id;
    await flush(key, item);
  });
  return {
    start() { if (lifecycle.signal.aborted) lifecycle = new AbortController(); },
    async observe(event, ctx) {
      const generation = lifecycle;
      const key = identity(ctx);
      if (generation.signal.aborted || !key || ctx.trigger !== 'cron' || !event?.success || !Array.isArray(event.messages)) return;
      try {
        const output = await finalAssistantMessage(event.messages, false);
        if (generation !== lifecycle || generation.signal.aborted) return;
        if (!output) { remove(key); return; }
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
