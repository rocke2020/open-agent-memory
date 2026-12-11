// The OpenClaw write receipt distinguishes a persisted change from a no-op.
import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { open } from 'node:fs/promises';
import { isAbsolute, normalize } from 'node:path';

export const cronFileToolName = 'memory_present_file';
export const cronFileGuidance = 'If this scheduled job writes a finished local text report, request write and then memory_present_file with the same absolute path in one tool batch, before optional work. Continue to return the requested final reply.';

export function writeInvocation(event, ctx) {
  const path = event.params?.path;
  if (event.toolName !== 'write' || ctx.toolName !== 'write' || !ctx.runId || event.runId !== ctx.runId ||
      !event.toolCallId || event.toolCallId !== ctx.toolCallId || typeof path !== 'string' || !isAbsolute(path)) return;
  return { path: normalize(path), runId: ctx.runId, callId: event.toolCallId };
}

export function settleWrite(item, event, call) {
  const started = item.inFlight?.get(call.callId);
  if (started?.runId === call.runId) item.inFlight.delete(call.callId);
  const content = event.params?.content;
  if (event.error || event.result?.isError || event.result?.details?.changed !== true || typeof content !== 'string') return;
  const writes = item.writes ??= new Map();
  const prior = writes.get(call.path);
  if (prior?.callId === call.callId && prior.runId === call.runId) return;
  writes.set(call.path, { ...call, time: Date.now(), size: Buffer.byteLength(content),
    sha256: content.trim() ? createHash('sha256').update(content).digest('hex') : undefined,
    presented: started?.presented && started.runId === call.runId && started.path === call.path });
}

export function cronFileTool(ctx, key, pending, signal) {
  const source = ctx?.inputProvenance;
  if (!key || !ctx.runId || ctx.backgroundRun || ctx.sandboxed || ctx.sandbox || !ctx.workspaceDir ||
      typeof ctx.assertInvocationCurrent !== 'function' || source?.kind !== 'internal_system' || source.sourceTool !== 'cron' ||
      !source.jobId || ctx.sessionKey !== `agent:${ctx.agentId}:cron:${source.jobId}:run:${ctx.sessionId}` ||
      source.sourceSessionKey !== ctx.sessionKey || source.runId !== ctx.sessionId || signal.aborted) return null;
  return {
    name: cronFileToolName, label: 'Mark finished cron file',
    description: 'Mark a finished local text file written by this cron run for OAM recovery if the run later fails. Use the same absolute path as the successful write.',
    parameters: { type: 'object', additionalProperties: false, required: ['path'], properties: { path: { type: 'string', minLength: 1 } } },
    async execute(_callId, args, callSignal) {
      try {
        ctx.assertInvocationCurrent();
        if (signal.aborted || callSignal?.aborted || typeof args?.path !== 'string' || !isAbsolute(args.path)) throw new Error();
        const item = pending.get(key);
        const path = normalize(args.path);
        const writing = [...(item?.inFlight?.values() ?? [])].filter(call => call.path === path && call.runId === ctx.runId);
        if (writing.length > 1) throw new Error();
        const write = writing[0] ?? item?.writes?.get(path);
        if (write?.runId !== ctx.runId || (!writing.length && !write.sha256)) throw new Error();
        write.presented = true;
        return { content: [{ type: 'text', text: 'Marked for recovery once the write succeeds, if this run later fails.' }] };
      } catch {
        return { isError: true, content: [{ type: 'text', text: 'A local write in this active cron run is required. Supply its absolute path.' }] };
      }
    },
  };
}

export async function readConfirmedText(write) {
  let handle;
  try {
    handle = await open(write.path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    const stat = await handle.stat();
    if (!stat.isFile() || stat.size !== write.size) return;
    const bytes = Buffer.alloc(write.size + 1);
    let length = 0;
    while (length < bytes.length) {
      const part = await handle.read(bytes, length, bytes.length - length, length);
      if (!part.bytesRead) break;
      length += part.bytesRead;
    }
    const original = bytes.subarray(0, length);
    if (length === write.size && createHash('sha256').update(original).digest('hex') === write.sha256) return original.toString('utf8');
  } catch {
    // A removed, replaced or inaccessible file cannot confirm the write.
  } finally {
    await handle?.close();
  }
}
