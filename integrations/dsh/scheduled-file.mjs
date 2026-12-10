// A profile may name the local output file for one scheduled occurrence.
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
export function scheduledFileFor(message, rules) {
  if (!rules.size || !message.id || message.content?.length !== 1 || message.content[0].type !== 'text') return;
  const lines = message.content[0].text?.split('\n');
  if (lines?.[1] !== 'This is a scheduled message from the user') return;
  let id, occurrence;
  try {
    if (lines[0] === '[SCHEDULE REMINDER BATCH]' && lines.length === 3 && lines[2].startsWith('reminders_json: ')) {
      const reminders = JSON.parse(lines[2].slice('reminders_json: '.length));
      if (!Array.isArray(reminders) || reminders.length !== 1) return;
      ({ schedule_id: id, occurrence_at: occurrence } = reminders[0]);
    } else if (lines[0] === '[SCHEDULE REMINDER]' && lines.length === 5 &&
        lines[2].startsWith('schedule_id_json: ') && lines[3].startsWith('occurrence_at: ') && lines[4].startsWith('reminder_prompt_json: ')) {
      id = JSON.parse(lines[2].slice('schedule_id_json: '.length));
      occurrence = lines[3].slice('occurrence_at: '.length);
    }
    const rule = rules.get(id);
    if (!rule || typeof occurrence !== 'string' || new Date(occurrence).toISOString() !== occurrence) return;
    const path = rule.date ? rule.path.replaceAll('{date}', rule.date.format(new Date(occurrence))) : rule.path;
    return { path, messageId: message.id, writes: new Map() };
  } catch {
    // Unknown host framing or invalid occurrence cannot establish this job's identity.
  }
}

export function observeScheduledWrite(file, event) {
  const { data, time } = event;
  if (event.type === 'tool/call' && data.name === 'write' && data.callId) {
    let args;
    try { args = JSON.parse(data.arguments); } catch { return; }
    if (typeof args?.file_path === 'string' && typeof args.content === 'string') {
      file.writes.set(data.callId, { content: args.content, step: data.step });
    }
  }
  if (event.type !== 'tool/result') return;
  const { message, meta } = data;
  const call = file.writes.get(message?.toolCallId);
  file.writes.delete(message?.toolCallId);
  if (message?.role !== 'tool' || message.isError !== false || meta?.path !== file.path) return;
  if (!['create', 'update'].includes(meta.operation)) return;
  file.output = undefined;
  if (call && call.step === data.step && message.source?.kind === 'tool' && message.source.callId === message.toolCallId &&
      call.content.trim() && Number.isFinite(new Date(time).getTime()) && Number.isFinite(time)) {
    file.output = { content: call.content, time };
  }
}

export async function unchangedScheduledOutput(file) {
  if (!file?.output) return;
  const expected = Buffer.from(file.output.content);
  let handle;
  try {
    handle = await open(file.path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    const stat = await handle.stat();
    if (!stat.isFile() || stat.size !== expected.length) return;
    // A later edit or shell command can change the file after DSH confirms the write.
    const buffer = Buffer.alloc(Math.min(64 * 1024, expected.length + 1));
    let offset = 0;
    while (offset <= expected.length) {
      const { bytesRead } = await handle.read(buffer, 0, Math.min(buffer.length, expected.length + 1 - offset), offset);
      if (!bytesRead) return offset === expected.length ? file.output : undefined;
      if (!expected.subarray(offset, offset + bytesRead).equals(buffer.subarray(0, bytesRead))) return;
      offset += bytesRead;
    }
  } catch {
    // A removed or inaccessible artifact cannot confirm the captured bytes.
  } finally {
    await handle?.close();
  }
}
