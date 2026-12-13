// DSH supplies local tool receipts and final delivery declarations within one turn.
import { isUtf8 } from 'node:buffer';
import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { lstat, open, realpath } from 'node:fs/promises';
import { basename, dirname, extname, isAbsolute, relative } from 'node:path';

const MAX_DOCUMENT_BYTES = 16 * 1024 * 1024;
const isDocument = path => typeof path === 'string' && isAbsolute(path) && /\.(?:md|markdown|mdx|txt|rst|adoc)$/i.test(path);

// Existing profile rules remain optional for error recovery.
export function scheduledFileRules(config = {}) {
  const rules = new Map();
  for (const [id, rule] of Object.entries(config)) {
    if (typeof rule?.path !== 'string' || !isAbsolute(rule.path)) throw new Error('scheduled output file requires an absolute path');
    let date;
    if (rule.path.includes('{date}')) {
      if (!rule.timeZone) throw new Error('dated scheduled output file requires a timeZone');
      date = new Intl.DateTimeFormat('sv-SE', { timeZone: rule.timeZone, year: 'numeric', month: '2-digit', day: '2-digit' });
    }
    rules.set(id, { path: rule.path, date });
  }
  return rules;
}

// DSH wraps an exact schedule ID and UTC occurrence in one of two host frames.
export function scheduledReminder(message) {
  if (message?.source?.kind !== 'schedule' || message.role !== 'user' || !message.id || message.content?.length !== 1 || message.content[0].type !== 'text') return;
  const lines = message.content[0].text?.split('\n');
  if (lines?.[1] !== 'This is a scheduled message from the user') return;
  let id, occurrence;
  try {
    if (lines[0] === '[SCHEDULE REMINDER BATCH]' && lines.length === 3 && lines[2].startsWith('reminders_json: ')) {
      const reminders = JSON.parse(lines[2].slice('reminders_json: '.length));
      if (!Array.isArray(reminders) || reminders.length !== 1) return;
      ({ schedule_id: id, occurrence_at: occurrence } = reminders[0]);
    } else if (lines[0] === '[SCHEDULE REMINDER]' && lines.length >= 5 &&
        lines[2].startsWith('schedule_id_json: ') && lines[3].startsWith('occurrence_at: ') && lines[4].startsWith('reminder_prompt_json: ')) {
      id = JSON.parse(lines[2].slice('schedule_id_json: '.length));
      occurrence = lines[3].slice('occurrence_at: '.length);
    }
    if (typeof id !== 'string' || !id || typeof occurrence !== 'string' || new Date(occurrence).toISOString() !== occurrence) return;
    return { id, occurrence, messageId: message.id };
  } catch {
    // Unknown host framing or invalid occurrence cannot establish this job's identity.
  }
}

export function scheduledFiles(reminder, rules) {
  if (!reminder) return;
  const rule = rules.get(reminder.id);
  const configuredPath = rule?.date ? rule.path.replaceAll('{date}', rule.date.format(new Date(reminder.occurrence))) : rule?.path;
  return {
    messageId: reminder.messageId, configuredPath, pending: new Map(), confirmed: new Map(),
    presented: new Map(), edits: [],
  };
}

export function observeScheduledFile(files, event) {
  const { data, time } = event;
  if (event.type === 'llm/retry' && data.failure?.code === 'RATE_LIMIT' &&
      Number.isSafeInteger(data.step) && Number.isSafeInteger(data.retry) && data.retry > 0 && data.retry === data.maxRetries) {
    files.rateLimitedStep = data.step;
  } else if (event.type === 'llm/retry' || event.type === 'assistant/message' || event.type === 'tool/call' ||
      (data.step !== undefined && data.step !== files.rateLimitedStep)) {
    files.rateLimitedStep = undefined;
  }
  if (event.type === 'deliverables/presented') {
    if (!Array.isArray(data.files)) return;
    for (const file of data.files) {
      if (isDocument(file?.path) || files.confirmed.has(file?.path)) files.presented.set(file.path, time);
    }
    return;
  }
  if (event.type === 'tool/call' && data.callId && ['write', 'edit', 'apply_patch', 'bash'].includes(data.name)) {
    let args;
    try { args = JSON.parse(data.arguments); } catch { return; }
    const call = { name: data.name, step: data.step, start: time };
    if (data.name === 'write') {
      if (typeof args?.file_path !== 'string' || typeof args.content !== 'string') return;
      call.size = Buffer.byteLength(args.content);
      if (args.content.trim()) call.sha256 = createHash('sha256').update(args.content).digest('hex');
    }
    if (data.name === 'bash' && typeof args?.command === 'string') call.command = args.command;
    files.pending.set(data.callId, call);
    return;
  }
  if (event.type !== 'tool/result') return;
  const { message, meta } = data;
  const call = files.pending.get(message?.toolCallId);
  files.pending.delete(message?.toolCallId);
  if (!call || call.step !== data.step || message.role !== 'tool' || message.isError !== false ||
      message.source?.kind !== 'tool' || message.source.callId !== message.toolCallId ||
      !Number.isFinite(time) || !Number.isFinite(new Date(time).getTime())) return;
  if (call.name === 'bash') {
    if (call.command) files.edits.push({ ...call, time, cwd: meta?.cwd });
    return;
  }
  if (call.name === 'apply_patch' || call.name === 'edit') {
    const paths = call.name === 'edit' ? [meta?.path] :
      !meta?.stopped && Array.isArray(meta?.diffs) ? meta.diffs.map(diff => diff?.path) : [];
    for (const path of new Set(paths.filter(isDocument))) files.edits.push({ path, start: call.start, time });
    return;
  }
  if (typeof meta?.path !== 'string' || !isAbsolute(meta.path) || !['create', 'update'].includes(meta.operation)) return;
  const created = meta.operation === 'create' || files.confirmed.get(meta.path)?.created;
  files.confirmed.delete(meta.path);
  if (files.presented.delete(meta.path)) files.rewrotePresentedFile = true;
  if (call.sha256) files.confirmed.set(meta.path, { ...call, time, created });
}

// Match literal path operands only. Never expand shell syntax, execute a command or scan a directory.
function mentions(command, value) {
  if (!value) return false;
  let offset = 0;
  while ((offset = command.indexOf(value, offset)) !== -1) {
    const before = command[offset - 1];
    offset += value.length;
    const after = command[offset];
    if ((!before || /[\s"'=(<>]/.test(before)) && (!after || /[\s"')&;<>]/.test(after))) return true;
  }
  return false;
}

function shellOperand({ command, cwd }, path) {
  const cd = /^\s*cd\s+(?:"([^"]+)"|'([^']+)'|([^\s;&]+))\s*(?:&&|;|\n)/.exec(command);
  const directory = cd ? cd[1] ?? cd[2] ?? cd[3] : cwd;
  if (typeof directory !== 'string' || !isAbsolute(directory)) return;
  const operand = relative(directory, path);
  if (!operand.startsWith('..') && !isAbsolute(operand)) return operand;
}

function inCall(call, ms) {
  return call.start <= ms && Math.floor(ms) <= call.time;
}

// A delivery link is a hint only. Require independent local activity for this path.
// A shell may construct the name in a variable and reference the resolved path later.
function localEdits(files, path, until) {
  const stem = basename(path, extname(path));
  const exact = [], indirect = [];
  for (const edit of files.edits) {
    if (edit.time > until) continue;
    if (edit.path) {
      if (edit.path === path) exact.push(edit);
      continue;
    }
    const operand = shellOperand(edit, path);
    if (mentions(edit.command, path) || mentions(edit.command, operand)) exact.push(edit);
    else if (operand && mentions(edit.command, stem) &&
        (dirname(operand) === '.' || edit.command.includes(dirname(operand) + '/$'))) indirect.push(edit);
  }
  return exact.length ? exact.concat(indirect) : [];
}

async function readDocument(path, write, edits) {
  let handle;
  try {
    if (await realpath(path) !== path) return;
    handle = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    const stat = await handle.stat();
    if (!stat.isFile() || stat.nlink !== 1 || !stat.size || stat.size > MAX_DOCUMENT_BYTES) return;
    const changedByTool = edits.some(edit => inCall(edit, stat.mtimeMs)) &&
      ((write?.created && inCall(write, stat.birthtimeMs)) || edits.some(edit => inCall(edit, stat.birthtimeMs)));
    if (!changedByTool && stat.size !== write?.size) return;
    const bytes = Buffer.alloc(stat.size + 1);
    let offset = 0;
    while (offset < bytes.length) {
      const { bytesRead } = await handle.read(bytes, offset, bytes.length - offset, offset);
      if (!bytesRead) break;
      offset += bytesRead;
    }
    if (offset !== stat.size || (await handle.stat()).ctimeMs !== stat.ctimeMs) return;
    const original = bytes.subarray(0, offset);
    if (!changedByTool && createHash('sha256').update(original).digest('hex') !== write.sha256) return;
    if (!isUtf8(original) || original.includes(0)) return;
    const text = original.toString('utf8');
    if (text.trim()) return text;
  } catch {
    // Unavailable or changed files cannot establish a local output.
  } finally {
    await handle?.close();
  }
}

export async function scheduledDocuments(files, assistant, reason) {
  const completed = reason.kind === 'completed';
  const outputs = new Map();
  async function select(path, until) {
    const write = files.confirmed.get(path);
    const edits = completed ? localEdits(files, path, until) : [];
    if (!write) {
      if (!edits.length) return;
      // A shell command can simply read an existing reference. It must not
      // displace the actual report. Recheck the file on the open handle below.
      const stat = await lstat(path).catch(() => undefined);
      if (stat?.isFile() && edits.every(edit => stat.birthtimeMs < edit.start)) return;
    }
    outputs.set(path, { path, time: assistant?.time ?? write?.time ?? until,
      read: () => readDocument(path, write, edits) });
  }
  for (const [path, time] of files.presented) await select(path, time);
  if (!completed && files.configuredPath && files.confirmed.has(files.configuredPath)) {
    await select(files.configuredPath, files.confirmed.get(files.configuredPath).time);
  }
  let declared = files.presented.size > 0;
  if (!outputs.size && completed && assistant) {
    for (const match of assistant.content.matchAll(/\]\((?:<([^>\n]+)>|([^\s)]+))\)/g)) {
      const path = match[1] ?? match[2];
      if (!isDocument(path)) continue;
      declared = true;
      await select(path, assistant.time);
    }
  }
  const limited = reason.error?.code === 'RATE_LIMIT' && files.rateLimitedStep !== undefined &&
    !files.configuredPath && !files.rewrotePresentedFile;
  if (!outputs.size && !declared && (completed || limited)) {
    const documents = new Set([...files.confirmed.keys()].filter(isDocument));
    for (const edit of files.edits) if (edit.path) documents.add(edit.path);
    if (documents.size === 1) {
      const [path] = documents;
      const write = files.confirmed.get(path);
      if (write?.created && (completed || files.rateLimitedStep > write.step)) await select(path, assistant?.time ?? write.time);
    }
  }
  return [...outputs.values()];
}
