// The OpenClaw write receipt distinguishes a persisted change from a no-op.
import { createHash } from 'node:crypto';
import { readVerifiedFile } from './scheduled-resource.mjs';
import { isAbsolute, normalize, resolve, sep } from 'node:path';

export const cronFileToolName = 'memory_present_file';
export const cronFileGuidance = 'For each finished local text document, request write and then memory_present_file with the same absolute path before optional work. Mark only final deliverables. Continue to return the requested final reply.';

export function writeInvocation(event, ctx) {
  const path = event.params?.path;
  if (event.toolName !== 'write' || ctx.toolName !== 'write' || !ctx.runId || event.runId !== ctx.runId ||
      !event.toolCallId || event.toolCallId !== ctx.toolCallId || typeof path !== 'string' || !path.trim()) return;
  if (!isAbsolute(path) && (path.startsWith('~') || path.startsWith('@') || path.includes(':') ||
      path.split(sep).includes('..'))) return;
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
  const matched = started?.runId === call.runId && started.path === call.path;
  const created = event.result.details.created === true ||
    (prior?.runId === call.runId && (prior.matched || prior.presented) && prior.created);
  // Preserve receipt order until agent_end supplies the workspace for relative paths.
  writes.delete(call.path);
  writes.set(call.path, { ...call, matched, created, time: Date.now(), size: Buffer.byteLength(content),
    sha256: content.trim() ? createHash('sha256').update(content).digest('hex') : undefined,
    presented: matched && started.presented });
}

const documentPath = /\.(?:md|markdown|mdx|txt|rst|adoc)$/i;

// The agent hook supplies the workspace and run identity. A reply link may select
// a confirmed write, but never supplies a path to read on its own.
export function completedCronFiles(writes, { runId, workspaceDir, sandboxed, content }) {
  if (!writes?.size || !runId || sandboxed !== false || !workspaceDir || !isAbsolute(workspaceDir)) return [];
  const documents = new Map();
  for (const write of writes.values()) {
    if (write.runId !== runId || !write.sha256 || (!write.presented && !write.matched)) continue;
    if (write.presented || documentPath.test(write.path)) {
      const path = resolve(workspaceDir, write.path);
      documents.set(path, { ...write, path, created: write.created || documents.get(path)?.created });
    }
  }
  const marked = [...documents.values()].filter(write => write.presented);
  if (marked.length) return marked;
  const links = new Set();
  for (const link of content.matchAll(/\]\((?:<([^>\n]+)>|([^\s)]+))\)/g)) {
    const path = link[1] ?? link[2];
    if (!path.includes('://') && documentPath.test(path)) links.add(resolve(workspaceDir, path));
  }
  if (links.size) return [...documents.values()].filter(write => links.has(write.path));
  const [only] = documents.values();
  return documents.size === 1 && only.created ? [only] : [];
}

export function cronFileTool(ctx, key, pending, signal) {
  const source = ctx?.inputProvenance;
  if (!key || !ctx.runId || ctx.backgroundRun || ctx.sandboxed || ctx.sandbox || !ctx.workspaceDir ||
      typeof ctx.assertInvocationCurrent !== 'function' || source?.kind !== 'internal_system' || source.sourceTool !== 'cron' ||
      !source.jobId || ctx.sessionKey !== `agent:${ctx.agentId}:cron:${source.jobId}:run:${ctx.sessionId}` ||
      source.sourceSessionKey !== ctx.sessionKey || source.runId !== ctx.sessionId || signal.aborted) return null;
  return {
    name: cronFileToolName, label: 'Mark finished cron file',
    description: 'Select a finished text document for the OAM Library, including recovery if this cron run later fails. Use the absolute path of the local write.',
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
        return { content: [{ type: 'text', text: 'Selected for the Library once the write succeeds and the job finishes.' }] };
      } catch {
        return { isError: true, content: [{ type: 'text', text: 'A local write in this active cron run is required. Supply its absolute path.' }] };
      }
    },
  };
}

export async function readConfirmedText(write) {
  if (!isAbsolute(write.path)) return;
  const bytes = await readVerifiedFile(write.path, write, [], write.size);
  return bytes?.toString('utf8');
}

// Only match literal paths from successful local foreground commands. An image
// must also be referenced by the verified document and created during the call.
export function execInvocation(event, ctx) {
  if (event.toolName !== 'exec' || ctx.toolName !== 'exec' || !ctx.runId || event.runId !== ctx.runId ||
      !event.toolCallId || event.toolCallId !== ctx.toolCallId) return;
  return event.toolCallId;
}

export function settleExec(item, event, callId) {
  const started = item?.executions?.get(callId);
  if (!started || started.runId !== event.runId) return;
  item.executions.delete(callId);
  const { command, host } = event.params ?? {};
  const details = event.result?.details;
  if (event.error || event.result?.isError || details?.status !== 'completed' || details.exitCode !== 0 ||
      details.nodeId || (host && host !== 'gateway' && host !== 'auto') || typeof command !== 'string' ||
      !/\.(png|jpe?g|gif|webp)\b/i.test(command)) return;
  (item.edits ??= []).push({ ...started, command, cwd: details.cwd, time: Date.now() });
}
