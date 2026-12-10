// DSH identifies finished files by presentation; profiles can also designate a path.
import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { open } from 'node:fs/promises';
import { isAbsolute } from 'node:path';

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
  return { messageId: reminder.messageId, configuredPath, pendingWrites: new Map(), confirmed: new Map() };
}

export function observeScheduledFile(files, event) {
  const { data, time } = event;
  if (event.type === 'deliverables/presented') {
    if (!Array.isArray(data.files)) return;
    for (const file of data.files) {
      const write = files.confirmed.get(file?.path);
      if (write) write.presented = true;
    }
    return;
  }
  if (event.type === 'tool/call' && data.name === 'write' && data.callId) {
    let args;
    try { args = JSON.parse(data.arguments); } catch { return; }
    if (typeof args?.file_path === 'string' && typeof args.content === 'string') {
      // Keep only the fingerprint of a possible deliverable, even before its write settles.
      files.pendingWrites.set(data.callId, {
        step: data.step, size: Buffer.byteLength(args.content),
        sha256: args.content.trim() ? createHash('sha256').update(args.content).digest('hex') : undefined,
      });
    }
  }
  if (event.type !== 'tool/result') return;
  const { message, meta } = data;
  const call = files.pendingWrites.get(message?.toolCallId);
  files.pendingWrites.delete(message?.toolCallId);
  if (!call || call.step !== data.step || message.role !== 'tool' || message.isError !== false ||
      message.source?.kind !== 'tool' || message.source.callId !== message.toolCallId ||
      typeof meta?.path !== 'string' || !isAbsolute(meta.path) || !['create', 'update'].includes(meta.operation)) return;
  // A new full write replaces the prior version and its presentation.
  files.confirmed.delete(meta.path);
  if (call.sha256 && Number.isFinite(time) && Number.isFinite(new Date(time).getTime())) {
    files.confirmed.set(meta.path, { size: call.size, sha256: call.sha256, time, presented: false });
  }
}

export async function unchangedScheduledText(path, write) {
  let handle;
  try {
    handle = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    const stat = await handle.stat();
    if (!stat.isFile() || stat.size !== write.size) return;
    // Bound the read to the confirmed write plus one byte to detect concurrent growth.
    const bytes = Buffer.alloc(write.size + 1);
    let offset = 0;
    while (offset < bytes.length) {
      const { bytesRead } = await handle.read(bytes, offset, bytes.length - offset, offset);
      if (!bytesRead) break;
      offset += bytesRead;
    }
    const original = bytes.subarray(0, offset);
    if (offset === write.size && createHash('sha256').update(original).digest('hex') === write.sha256) return original.toString('utf8');
  } catch {
    // A removed or inaccessible artifact cannot confirm the captured bytes.
  } finally {
    await handle?.close();
  }
}
