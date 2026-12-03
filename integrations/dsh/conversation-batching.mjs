import { createHash } from 'node:crypto';
import { closeSync, existsSync, mkdirSync, openSync } from 'node:fs';
import { join } from 'node:path';

const MAX_PENDING_TURNS = 2_000;
const MAX_PENDING_BYTES = 16 * 1024 * 1024;
const RETRY_MS = 5_000;
const CJK = /[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef\u1100-\u11ff\u3130-\u318f\u{20000}-\u{2ebef}]/u;
const ASTRAL = /[\u{10000}-\u{1ffff}\u{2ebf0}-\u{10ffff}]/u;

function digest(value) {
  return createHash('sha256').update(value).digest('hex');
}

function hasId(value) {
  return typeof value === 'string' && value.trim().length > 0;
}

export function parseConversationBatching(raw) {
  if (raw === undefined) return null;
  if (!raw || typeof raw !== 'object' || Array.isArray(raw) ||
      Object.keys(raw).some(key => !['mode', 'maxTurns', 'idleSeconds', 'maxEstimatedTokens'].includes(key))) {
    throw new Error('invalid conversationBatching options');
  }
  const { mode = 'client', maxTurns = 30, idleSeconds = 1_800, maxEstimatedTokens = 100_000 } = raw;
  if (!['client', 'server'].includes(mode) ||
      [maxTurns, idleSeconds, maxEstimatedTokens].some(value => !Number.isSafeInteger(value) || value <= 0) ||
      idleSeconds > Math.floor((Number.MAX_SAFE_INTEGER - Date.now()) / 1000)) {
    throw new Error('invalid conversationBatching thresholds or mode');
  }
  return { mode, maxTurns, idleSeconds, maxEstimatedTokens };
}

export function estimateConversationUnits(text) {
  let units = 0;
  for (const character of text) units += CJK.test(character) ? 6 : ASTRAL.test(character) ? 8 : 1;
  return units;
}

function retainParts(turns, userId, limits) {
  const { max_messages: maxMessages, max_bytes: maxBytes } = limits?.ingest ?? {};
  const maxRequestBytes = limits?.api?.max_request_bytes;
  if ([maxMessages, maxBytes, maxRequestBytes].some(value => !Number.isSafeInteger(value) || value <= 0)) {
    throw new Error('invalid OAM interaction limits');
  }
  const body = messages => ({ input_type: 'interaction', user_id: userId, messages });
  const emptyBytes = Buffer.byteLength(JSON.stringify(body([])));
  const parts = [];
  let messages = [], contentBytes = 0, encodedBytes = emptyBytes;
  function append(next) {
    const bytes = next.reduce((n, message) => n + Buffer.byteLength(message.content), 0);
    const wire = next.reduce((n, message) => n + Buffer.byteLength(JSON.stringify(message)) + 1, 0);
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
    for (const message of turn) {
      if (append([message])) continue;
      flush();
      if (!append([message])) throw new Error('a queued message exceeds the OAM interaction limits');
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
  db.exec(`PRAGMA busy_timeout=4000;
    CREATE TABLE IF NOT EXISTS windows (
      id INTEGER PRIMARY KEY AUTOINCREMENT, conversation TEXT NOT NULL, mode TEXT NOT NULL,
      due INTEGER NOT NULL, max_turns INTEGER NOT NULL, idle_seconds INTEGER NOT NULL,
      max_tokens INTEGER NOT NULL, turn_count INTEGER NOT NULL DEFAULT 0,
      units INTEGER NOT NULL DEFAULT 0, sealed INTEGER NOT NULL DEFAULT 0,
      parts TEXT, next_part INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS windows_conversation ON windows(conversation, id);
    CREATE TABLE IF NOT EXISTS turns (
      conversation TEXT NOT NULL, turn_key TEXT NOT NULL, window_id INTEGER NOT NULL,
      ordinal INTEGER NOT NULL, hash TEXT NOT NULL, payload TEXT,
      PRIMARY KEY (conversation, turn_key)
    );
    CREATE INDEX IF NOT EXISTS turns_window ON turns(window_id, ordinal);`);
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
      const sealed = window.mode === 'server' || count >= window.max_turns || Math.ceil(units / 4) >= window.max_tokens;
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
        if (unavailable) return schedule(RETRY_MS);
        try {
          const next = db.prepare(`SELECT MIN(CASE WHEN sealed=1 THEN retry_at ELSE due END) AS at
            FROM windows w WHERE NOT EXISTS (SELECT 1 FROM windows prior WHERE prior.conversation=w.conversation AND prior.id<w.id)`).get();
          if (next.at !== null) schedule(Math.min(2_147_483_647, Math.max(0, next.at - Date.now())));
        } catch {
          warn('conversation outbox unavailable');
          schedule(RETRY_MS);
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
      let parts;
      if (window.mode === 'server') {
        if (capabilities?.conversation_batching?.supported !== true) throw new Error('OAM does not support server conversation batching');
        // The append endpoint can acknowledge an exact retry after server batching is disabled.
        parts = [{ conversation_id: window.conversation, messages: JSON.parse(turns[0].payload) }];
      } else {
        parts = retainParts(turns.map(turn => JSON.parse(turn.payload)), userId, capabilities?.limits);
      }
      db.prepare('UPDATE windows SET parts=? WHERE id=? AND parts IS NULL').run(JSON.stringify(parts), window.id);
      window = db.prepare('SELECT * FROM windows WHERE id=?').get(window.id);
      if (!window) return;
    }
    const parts = JSON.parse(window.parts);
    const serverMode = window.mode === 'server';
    const path = serverMode ? `/v1/users/${encodeURIComponent(userId)}/conversation-turns` : '/v1/retain';
    const first = db.prepare('SELECT turn_key FROM turns WHERE window_id=? ORDER BY ordinal LIMIT 1').get(window.id);
    const key = serverMode ? first.turn_key : `oam-batch-${digest(JSON.stringify([identity, window.conversation, first.turn_key, window.next_part]))}`;
    const result = await request(path, parts[window.next_part], key, cancel.signal);
    if (serverMode ? result?.status !== 'buffered' || !hasId(result.turn_id)
      : !hasId(result?.operation_id) || !hasId(result.source_id) || !Number.isInteger(result.revision) ||
        result.revision < 1 || result.readiness?.accepted !== true) {
      throw new Error('invalid conversation acceptance receipt');
    }
    const accepted = commit(() => {
      const advanced = db.prepare('UPDATE windows SET next_part=next_part+1,retry_at=0 WHERE id=? AND next_part=?')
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
      const window = db.prepare(`SELECT * FROM windows w WHERE sealed=1 AND retry_at<=?
        AND NOT EXISTS (SELECT 1 FROM windows prior WHERE prior.conversation=w.conversation AND prior.id<w.id)
        ORDER BY id LIMIT 1`).get(now);
      if (!window) return;
      try {
        await deliver(window);
      } catch (error) {
        if (closed) return;
        db.prepare('UPDATE windows SET retry_at=? WHERE id=? AND next_part=?').run(Date.now() + RETRY_MS, window.id, window.next_part);
        const reason = Number.isInteger(error?.status) && error.status >= 100 && error.status <= 599
          ? `HTTP ${error.status}`
          : /^HTTP \d{3}$|^invalid (conversation acceptance receipt|OAM interaction limits)$|^a queued message exceeds the OAM interaction limits$|^OAM does not support server conversation batching$/.test(error?.message)
            ? error.message : 'unavailable';
        warn(`conversation delivery deferred (${reason})`);
      }
    }
  }

  schedule(0);
  return { enqueue, close() {
    if (closing) return closing;
    closed = true;
    clearTimeout(timer);
    cancel.abort();
    closing = Promise.resolve(running).finally(() => db.close());
    return closing;
  } };
}
