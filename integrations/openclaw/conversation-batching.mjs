import { createHash } from 'node:crypto';
import { closeSync, existsSync, mkdirSync, openSync } from 'node:fs';
import { join } from 'node:path';
import { withoutInlineMedia } from './memory-context.mjs';

const MAX_PENDING_TURNS = 2_000;
const MAX_PENDING_BYTES = 16 * 1024 * 1024;
const RETRY_DELAYS_MS = [5_000, 10_000, 20_000];
const MAX_DELIVERY_ATTEMPTS = 1 + RETRY_DELAYS_MS.length;
// Covers capability discovery and delivery, each with a host timeout of at most 12 seconds.
const DELIVERY_RESERVATION_MS = 30_000;
const OUTBOX_RETRY_MS = 5_000;
const OUTBOX_BUSY_MS = 4_000;
const DELIVERY_HELP = 'Messages remain queued locally. Check the OAM connection and follow the plugin manual to resume delivery.';
const CJK = /[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef\u1100-\u11ff\u3130-\u318f\u{20000}-\u{2ebef}]/u;
const ASTRAL = /[\u{10000}-\u{1ffff}\u{2ebf0}-\u{10ffff}]/u;

function digest(value) {
  return createHash('sha256').update(value).digest('hex');
}

function hasId(value) {
  return typeof value === 'string' && value.trim().length > 0;
}

export function parseConversationBatching(raw) {
  if (raw === undefined) return { mode: 'auto', maxTurns: 1, idleSeconds: 1, maxEstimatedTokens: 1 };
  if (!raw || typeof raw !== 'object' || Array.isArray(raw) ||
      Object.keys(raw).some(key => !['mode', 'maxTurns', 'idleSeconds', 'maxEstimatedTokens'].includes(key))) {
    throw new Error('invalid conversationBatching options');
  }
  const { mode = 'client', maxTurns = 30, idleSeconds = 1_800, maxEstimatedTokens = 100_000 } = raw;
  if (!['client', 'server', 'immediate'].includes(mode) ||
      [maxTurns, idleSeconds, maxEstimatedTokens].some(value => !Number.isSafeInteger(value) || value <= 0) ||
      idleSeconds > Math.floor((Number.MAX_SAFE_INTEGER - Date.now()) / 1000)) {
    throw new Error('invalid conversationBatching thresholds or mode');
  }
  return mode === 'immediate' ? null : { mode, maxTurns, idleSeconds, maxEstimatedTokens };
}

export function estimateConversationUnits(text) {
  let units = 0;
  for (const character of text) units += CJK.test(character) ? 6 : ASTRAL.test(character) ? 8 : 1;
  return units;
}

const interactionBody = (userId, messages) => ({ input_type: 'interaction', user_id: userId, messages });
const jsonBytes = value => Buffer.byteLength(JSON.stringify(value));
const contentSize = messages => messages.reduce((total, message) => total + Buffer.byteLength(message.content), 0);

const MAX_ARGUMENT_VALUE = 120;
const MAX_ARGUMENT_FIELDS = 8;
const MAX_TOOL_LINE_BYTES = 2_048;
const MAX_TOOL_LINES = 20;
const ARGUMENT_KEY = /^[A-Za-z0-9_.-]{1,64}$/;
const TOOL_LINE = /^Tool called: ([A-Za-z0-9_-]{1,128})(?: (\{.*\}))?$/u;
const SENSITIVE_KEY = /(?:authorization|authentication|oauth|bearer|cookie|password|passwd|passphrase|passcode|token|secret|credential|privatekey|apikey|accesskey|sessionkey|sessionid|signature|encryptionkey|signingkey|sshkey|jwt|csrf|xsrf)|(?:auth|headers?)$/;
const OMITTED_KEYS = new Set(['key', 'pin', 'pwd', 'otp', 'otpcode', 'clientassertion', 'recoverycode', 'verificationcode', 'auth', 'header', 'headers', 'constructor', 'prototype', '__proto__']);
const escapeLineSeparators = text => text.replace(/[\u0085\u2028\u2029]/gu,
  character => `\\u${character.charCodeAt(0).toString(16).padStart(4, '0')}`);

function usableArgumentKey(key) {
  const normalized = key.toLowerCase().replace(/[^a-z0-9]/g, '');
  return ARGUMENT_KEY.test(key) && !OMITTED_KEYS.has(key.toLowerCase()) &&
    !OMITTED_KEYS.has(normalized) && !SENSITIVE_KEY.test(normalized);
}

function isArgumentRecord(value) {
  if (!value || typeof value !== 'object') return false;
  const prototype = Object.getPrototypeOf(value);
  return prototype === Object.prototype || prototype === null;
}

function shortenArgument(text) {
  // Each code point occupies at most two UTF-16 code units.
  return [...text.slice(0, 2 * MAX_ARGUMENT_VALUE)].slice(0, MAX_ARGUMENT_VALUE).join('');
}

function cleanArgument(value, depth, cleanText) {
  if (typeof value === 'string') return shortenArgument(cleanText(value));
  if (value === null || typeof value === 'boolean' || Number.isFinite(value)) return value;
  if (depth === 0) return undefined;
  if (Array.isArray(value)) {
    const safe = [];
    for (let index = 0; index < Math.min(value.length, MAX_ARGUMENT_FIELDS); index++) {
      const item = cleanArgument(Object.getOwnPropertyDescriptor(value, index)?.value, depth - 1, cleanText);
      if (item !== undefined) safe.push(item);
    }
    return safe.length ? safe : undefined;
  }
  if (isArgumentRecord(value)) {
    const safe = Object.create(null);
    for (const [key, item] of cleanFields(value, depth, cleanText)) safe[key] = item;
    return Object.keys(safe).length ? safe : undefined;
  }
}

function* cleanFields(value, depth, cleanText) {
  let count = 0;
  for (const key of Object.keys(value)) {
    if (!usableArgumentKey(key)) continue;
    const safe = cleanArgument(Object.getOwnPropertyDescriptor(value, key)?.value, depth - 1, cleanText);
    if (safe === undefined) continue;
    yield [key, safe];
    if (++count === MAX_ARGUMENT_FIELDS) return;
  }
}

export function formatToolCall(name, args, cleanText = withoutInlineMedia) {
  const prefix = `Tool called: ${name}`;
  try {
    const object = typeof args === 'string' ? JSON.parse(args) : args;
    if (!isArgumentRecord(object)) return prefix;
    const fields = Object.create(null);
    let line = prefix;
    for (const [key, value] of cleanFields(object, 6, cleanText)) {
      fields[key] = value !== null && typeof value === 'object' ? shortenArgument(JSON.stringify(value)) : value;
      const candidate = `${prefix} ${escapeLineSeparators(JSON.stringify(fields))}`;
      if (Buffer.byteLength(candidate) > MAX_TOOL_LINE_BYTES) break;
      line = candidate;
    }
    return line;
  } catch {
    return prefix;
  }
}

function isToolSummary(content) {
  if (typeof content !== 'string') return false;
  const lines = content.split('\n');
  return lines.length <= MAX_TOOL_LINES && lines.every(line => {
    const match = TOOL_LINE.exec(line);
    if (!match) return false;
    // Validate the persisted shape without rewriting pre-upgrade arguments.
    return formatToolCall(match[1], match[2], text => text) === line;
  });
}

function fitToolSummary(messages, userId, limits, conversation) {
  const summary = messages.at(-2);
  if (summary?.role !== 'tool' || summary.learning_eligible !== true || messages.at(-1)?.role !== 'assistant' ||
      messages.at(-1).learning_eligible !== true ||
      !messages.slice(0, -2).every(message => message.role === 'user') || messages.length < 3 ||
      !isToolSummary(summary.content)) return messages;
  const { max_messages: maxMessages, max_bytes: maxBytes } = limits?.ingest ?? {};
  const maxRequestBytes = limits?.api?.max_request_bytes;
  if ([maxMessages, maxBytes, maxRequestBytes].some(value => !Number.isSafeInteger(value) || value <= 0)) return messages;
  if (messages.length <= maxMessages && contentSize(messages) <= maxBytes) {
    if (conversation === undefined) {
      if (jsonBytes(interactionBody(userId, messages)) <= maxRequestBytes) return messages;
    } else {
      // The server includes RetainMessage defaults and serializes timestamps to microseconds.
      const normalized = messages.map(message => ({
        ...message,
        event_time: message.event_time?.replace(/\.(\d{3})Z$/, (_, ms) => ms === '000' ? 'Z' : `.${ms}000Z`),
        temporal_annotations: message.temporal_annotations ?? [],
      }));
      if (jsonBytes({ conversation_id: conversation, messages }) <= maxRequestBytes &&
          jsonBytes(interactionBody(userId, normalized)) <= maxRequestBytes) return messages;
    }
  }
  return [...messages.slice(0, -2), messages.at(-1)];
}

function retainParts(turns, userId, limits) {
  const { max_messages: maxMessages, max_bytes: maxBytes } = limits?.ingest ?? {};
  const maxRequestBytes = limits?.api?.max_request_bytes;
  if ([maxMessages, maxBytes, maxRequestBytes].some(value => !Number.isSafeInteger(value) || value <= 0)) {
    throw new Error('invalid OAM interaction limits');
  }
  const body = messages => interactionBody(userId, messages);
  const emptyBytes = jsonBytes(body([]));
  const parts = [];
  let messages = [], contentBytes = 0, encodedBytes = emptyBytes;
  function append(next) {
    const bytes = contentSize(next);
    const wire = next.reduce((n, message) => n + jsonBytes(message) + 1, 0);
    if (messages.length + next.length > maxMessages || contentBytes + bytes > maxBytes ||
        encodedBytes + wire - Number(messages.length === 0) > maxRequestBytes) return false;
    encodedBytes += wire - Number(messages.length === 0);
    messages.push(...next);
    contentBytes += bytes;
    return true;
  }
  function flush() {
    if (messages.length) parts.push(body(messages));
    messages = [];
    contentBytes = 0;
    encodedBytes = emptyBytes;
  }
  for (const turn of turns) {
    if (append(turn)) continue;
    flush();
    if (append(turn)) continue;
    // Keep the final user and referenced reply together even after steering.
    const paired = turn.at(-1)?.resource_refs && turn.at(-2)?.role === 'user';
    for (const message of paired ? turn.slice(0, -2) : turn) {
      if (append([message])) continue;
      flush();
      if (!append([message])) throw new Error('a queued message exceeds the OAM interaction limits');
    }
    if (paired) {
      flush();
      if (append(turn.slice(-2))) continue;
      // A single pair cannot fit. Preserve the transcript without learning an orphan reply.
      const {resource_refs, ...reply} = turn.at(-1);
      if (!append([turn.at(-2)])) throw new Error('a queued message exceeds the OAM interaction limits');
      flush();
      if (!append([{...reply, learning_eligible: false}])) throw new Error('a queued message exceeds the OAM interaction limits');
    }
  }
  flush();
  return parts;
}

// Both plugins ship independently. Keep this identical to the file in integrations/openclaw.
export function createConversationBatcher({ options, directory, identity, userId, request, warn, info }) {
  const filename = join(directory, `${digest(identity)}.sqlite`);
  if (!options && !existsSync(filename)) return null;
  const { DatabaseSync } = process.getBuiltinModule('node:sqlite');
  mkdirSync(directory, { recursive: true, mode: 0o700 });
  closeSync(openSync(filename, 'a', 0o600));
  const db = new DatabaseSync(filename);
  db.exec(`PRAGMA busy_timeout=${OUTBOX_BUSY_MS};
    CREATE TABLE IF NOT EXISTS windows (
      id INTEGER PRIMARY KEY AUTOINCREMENT, conversation TEXT NOT NULL, mode TEXT NOT NULL,
      due INTEGER NOT NULL, max_turns INTEGER NOT NULL, idle_seconds INTEGER NOT NULL,
      max_tokens INTEGER NOT NULL, turn_count INTEGER NOT NULL DEFAULT 0,
      units INTEGER NOT NULL DEFAULT 0, sealed INTEGER NOT NULL DEFAULT 0,
      parts TEXT, next_part INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL DEFAULT 0,
      retry_count INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS windows_conversation ON windows(conversation, id);
    CREATE TABLE IF NOT EXISTS turns (
      conversation TEXT NOT NULL, turn_key TEXT NOT NULL, window_id INTEGER NOT NULL,
      ordinal INTEGER NOT NULL, hash TEXT NOT NULL, payload TEXT,
      PRIMARY KEY (conversation, turn_key)
    );
    CREATE INDEX IF NOT EXISTS turns_window ON turns(window_id, ordinal);`);
  commit(() => {
    if (!db.prepare("SELECT 1 FROM pragma_table_info('windows') WHERE name='retry_count'").get()) {
      db.exec('ALTER TABLE windows ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0');
    }
  });
  if (!options && !db.prepare('SELECT 1 FROM windows LIMIT 1').get()) {
    db.close();
    return null;
  }
  const policy = options ?? { mode: 'immediate', maxTurns: 1, idleSeconds: 1, maxEstimatedTokens: 1 };
  const cancel = new AbortController();
  let timer, running, closed = false, closing;

  function commit(fn) {
    db.exec('BEGIN IMMEDIATE');
    try {
      const result = fn();
      db.exec('COMMIT');
      return result;
    } catch (error) {
      db.exec('ROLLBACK');
      throw error;
    }
  }

  function enqueue(conversation, turnKey, messages) {
    if (closed) throw new Error('conversation batching is closed');
    const payload = JSON.stringify(messages);
    const hash = digest(payload);
    commit(() => {
      const previous = db.prepare('SELECT hash FROM turns WHERE conversation=? AND turn_key=?').get(conversation, turnKey);
      if (previous) {
        if (previous.hash !== hash) throw new Error('conflicting conversation turn');
        return;
      }
      const pending = db.prepare('SELECT count(*) AS count, coalesce(sum(length(CAST(payload AS BLOB))), 0) AS bytes FROM turns WHERE payload IS NOT NULL').get();
      if (pending.count >= MAX_PENDING_TURNS || pending.bytes + Buffer.byteLength(payload) > MAX_PENDING_BYTES) {
        throw new Error('conversation buffer is full');
      }
      const now = Date.now();
      db.prepare('UPDATE windows SET sealed=1 WHERE conversation=? AND sealed=0 AND due<=?').run(conversation, now);
      let window = db.prepare('SELECT * FROM windows WHERE conversation=? ORDER BY id DESC LIMIT 1').get(conversation);
      if (policy.mode !== 'client' || !window || window.sealed) {
        window = db.prepare(`INSERT INTO windows(conversation, mode, due, max_turns, idle_seconds, max_tokens)
          VALUES (?, ?, ?, ?, ?, ?) RETURNING *`).get(
          conversation, policy.mode, now, policy.maxTurns, policy.idleSeconds, policy.maxEstimatedTokens,
        );
      }
      const count = window.turn_count + 1;
      const units = window.units + messages.reduce((total, message) => total + estimateConversationUnits(message.content), 0);
      const sealed = window.mode !== 'client' || count >= window.max_turns || Math.ceil(units / 4) >= window.max_tokens;
      db.prepare('INSERT INTO turns VALUES (?, ?, ?, ?, ?, ?)').run(conversation, turnKey, window.id, count, hash, payload);
      db.prepare('UPDATE windows SET due=?,turn_count=?,units=?,sealed=? WHERE id=?').run(
        now + window.idle_seconds * 1000, count, units, Number(sealed), window.id,
      );
    });
    schedule(0);
  }

  function schedule(delay) {
    if (closed || running) return;
    clearTimeout(timer);
    timer = setTimeout(() => {
      let unavailable = false;
      running = drain().catch(() => {
        unavailable = true;
        warn('conversation outbox unavailable');
      }).finally(() => {
        running = undefined;
        if (closed) return;
        if (unavailable) return schedule(OUTBOX_RETRY_MS);
        try {
          const next = db.prepare(`SELECT MIN(CASE WHEN sealed=1 THEN retry_at ELSE due END) AS at
            FROM windows w WHERE retry_count<?
            AND NOT EXISTS (SELECT 1 FROM windows prior WHERE prior.conversation=w.conversation AND prior.id<w.id)`)
            .get(MAX_DELIVERY_ATTEMPTS);
          if (next.at !== null) schedule(Math.min(2_147_483_647, Math.max(0, next.at - Date.now())));
        } catch {
          warn('conversation outbox unavailable');
          schedule(OUTBOX_RETRY_MS);
        }
      });
    }, delay);
    timer.unref();
  }

  async function deliver(window) {
    if (!window.parts) {
      const turns = db.prepare('SELECT turn_key,payload FROM turns WHERE window_id=? ORDER BY ordinal').all(window.id);
      if (!turns.length || turns.some(turn => !turn.payload)) return;
      const capabilities = await request('/v1/capabilities', undefined, undefined, cancel.signal);
      let mode = window.mode;
      if (mode === 'auto') {
        mode = capabilities?.conversation_batching?.default_capture === true ? 'server' : 'immediate';
      }
      let parts;
      if (mode === 'server') {
        if (capabilities?.conversation_batching?.supported !== true) throw new Error('OAM does not support server conversation batching');
        const messages = fitToolSummary(JSON.parse(turns[0].payload), userId, capabilities?.limits, window.conversation);
        parts = [{ conversation_id: window.conversation, messages }];
      } else {
        const messages = turns.map(turn => fitToolSummary(JSON.parse(turn.payload), userId, capabilities?.limits));
        parts = retainParts(messages, userId, capabilities?.limits);
      }
      const saved = db.prepare(`UPDATE windows SET parts=?,mode=? WHERE id=? AND parts IS NULL AND retry_count=? AND retry_at=?
        RETURNING parts,mode`).get(JSON.stringify(parts), mode, window.id, window.retry_count, window.retry_at);
      if (!saved) return;
      window.parts = saved.parts;
      window.mode = saved.mode;
    }
    const parts = JSON.parse(window.parts);
    const serverMode = window.mode === 'server';
    const path = serverMode ? `/v1/users/${encodeURIComponent(userId)}/conversation-turns` : '/v1/retain';
    const first = db.prepare('SELECT turn_key FROM turns WHERE window_id=? ORDER BY ordinal LIMIT 1').get(window.id);
    const key = serverMode ? first.turn_key : `oam-batch-${digest(JSON.stringify([identity, window.conversation, first.turn_key, window.next_part]))}`;
    const part = parts[window.next_part];
    let result;
    try {
      result = await request(path, part, key, cancel.signal);
    } catch (error) {
      // A previous delivery attempt may have been accepted without returning a receipt.
      if (window.retry_count !== 1 || ![413, 422].includes(error?.status)) throw error;
      const original = part.messages.filter((message, i, messages) =>
        !(message.role === 'tool' && message.learning_eligible === true &&
          messages[i - 1]?.role === 'user' && messages[i + 1]?.role === 'assistant' &&
          messages[i + 1].learning_eligible === true && isToolSummary(message.content)));
      if (original.length === part.messages.length) throw error;
      // Save the reduced body before sending so a lost receipt replays the same bytes and key.
      parts[window.next_part] = { ...part, messages: original };
      db.prepare(`UPDATE windows SET parts=?,retry_at=0,retry_count=0 WHERE id=? AND next_part=? AND retry_count=? AND retry_at=?`)
        .run(JSON.stringify(parts), window.id, window.next_part, window.retry_count, window.retry_at);
      return;
    }
    if (serverMode ? result?.status !== 'buffered' || !hasId(result.turn_id)
      : !hasId(result?.operation_id) || !hasId(result.source_id) || !Number.isInteger(result.revision) ||
        result.revision < 1 || result.readiness?.accepted !== true) {
      throw new Error('invalid conversation acceptance receipt');
    }
    const accepted = commit(() => {
      const advanced = db.prepare('UPDATE windows SET next_part=next_part+1,retry_at=0,retry_count=0 WHERE id=? AND next_part=?')
        .run(window.id, window.next_part).changes;
      if (advanced && window.next_part + 1 === parts.length) {
        db.prepare('UPDATE turns SET payload=NULL WHERE window_id=?').run(window.id);
        db.prepare('DELETE FROM windows WHERE id=?').run(window.id);
      }
      return advanced;
    });
    if (accepted) info?.(`conversation accepted mode=${window.mode} part=${window.next_part + 1}/${parts.length} request=${digest(key).slice(0, 12)}`);
  }

  async function drain() {
    while (!closed) {
      const now = Date.now();
      db.prepare('UPDATE windows SET sealed=1 WHERE sealed=0 AND due<=?').run(now);
      const window = db.prepare(`UPDATE windows SET retry_count=retry_count+1,retry_at=? WHERE id=(
        SELECT id FROM windows w WHERE sealed=1 AND retry_at<=? AND retry_count<?
        AND NOT EXISTS (SELECT 1 FROM windows prior WHERE prior.conversation=w.conversation AND prior.id<w.id)
        ORDER BY id LIMIT 1) RETURNING *`).get(now + DELIVERY_RESERVATION_MS, now, MAX_DELIVERY_ATTEMPTS);
      if (!window) return;
      try {
        await deliver(window);
      } catch (error) {
        const delay = RETRY_DELAYS_MS[window.retry_count - 1];
        const retryAt = delay === undefined ? 0 : Date.now() + delay;
        const updated = db.prepare(`UPDATE windows SET retry_at=? WHERE id=? AND next_part=? AND retry_count=? AND retry_at=?`)
          .run(retryAt, window.id, window.next_part, window.retry_count, window.retry_at);
        if (!updated.changes) continue;
        const reason = Number.isInteger(error?.status) && error.status >= 100 && error.status <= 599
          ? `HTTP ${error.status}`
          : /^HTTP \d{3}$|^invalid (conversation acceptance receipt|OAM interaction limits)$|^a queued message exceeds the OAM interaction limits$|^OAM does not support server conversation batching$/.test(error?.message)
            ? error.message : 'unavailable';
        if (delay === undefined) {
          warn(`conversation delivery paused after ${RETRY_DELAYS_MS.length} retries (${reason}). ${DELIVERY_HELP}`);
        } else {
          warn(`conversation delivery deferred (${reason})`);
        }
      }
    }
  }

  schedule(0);
  const notified = new Map();
  function pausedWindow(conversation) {
    return db.prepare('SELECT id FROM windows WHERE conversation=? AND retry_count>=? AND retry_at<=? LIMIT 1')
      .get(conversation, MAX_DELIVERY_ATTEMPTS, Date.now());
  }

  function takeDeliveryNotice(conversation) {
    if (closed) return;
    let window;
    try {
      // A prompt must never wait behind a writer. Restore the delivery timeout
      // before returning control to another callback on this connection.
      db.exec('PRAGMA busy_timeout=0');
      try { window = pausedWindow(conversation); }
      finally { db.exec(`PRAGMA busy_timeout=${OUTBOX_BUSY_MS}`); }
    } catch { warn('conversation delivery status unavailable'); return; }
    if (!window) { notified.delete(conversation); return; }
    if (notified.get(conversation) === window.id) return;
    notified.set(conversation, window.id);
    return `Tell the user that OAM delivery is paused for this conversation. ${DELIVERY_HELP}`;
  }

  return { enqueue, takeDeliveryNotice, deliveryPaused: conversation => Boolean(pausedWindow(conversation)), close() {
    if (closing) return closing;
    closed = true;
    clearTimeout(timer);
    cancel.abort();
    closing = Promise.resolve(running).finally(() => db.close());
    return closing;
  } };
}
