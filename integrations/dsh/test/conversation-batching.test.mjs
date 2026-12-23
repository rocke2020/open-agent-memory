import assert from 'node:assert/strict';
import { mkdtemp, readdir, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { createConversationBatcher, formatToolCall } from '../conversation-batching.mjs';
import { apply } from '../index.mjs';

const limits = { ingest: { max_messages: 128, max_bytes: 131072 }, api: { max_request_bytes: 134217728 } };
const receipt = { source_id: 'src', operation_id: 'op', revision: 1, readiness: { accepted: true } };

async function fixture(t, { activeLimits = limits, loseFirstResponse = false, firstRetainReceipt = receipt, defaultCapture = false } = {}) {
  const directory = await mkdtemp(join(tmpdir(), 'oam-dsh-batching-'));
  const previousHome = process.env.DSH_HOME;
  process.env.DSH_HOME = directory;
  const requests = [];
  const server = createServer(async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    if (req.url === '/v1/capabilities') {
      res.end(JSON.stringify({ limits: activeLimits, conversation_batching: {
        supported: true, enabled: false, ...(defaultCapture ? { default_capture: true } : {}),
      } }));
      return;
    }
    requests.push({ path: req.url, key: req.headers['idempotency-key'], body: JSON.parse(body), authorization: req.headers.authorization });
    if (loseFirstResponse && requests.length === 1) return res.destroy();
    res.writeHead(202, { 'content-type': 'application/json' });
    const reply = requests.length === 1 ? firstRetainReceipt : receipt;
    res.end(JSON.stringify(req.url.endsWith('/conversation-turns') ? { status: 'buffered', turn_id: 'turn' } : reply));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const closes = [];
  t.after(async () => {
    await Promise.all(closes.map(close => close()));
    await new Promise(resolve => server.close(resolve));
    await rm(directory, { recursive: true, force: true });
    if (previousHome === undefined) delete process.env.DSH_HOME;
    else process.env.DSH_HOME = previousHome;
  });
  return { requests, setDefaultCapture(value) { defaultCapture = value; }, mount(conversationBatching, userId = 'dsh') {
    const hooks = {};
    let close;
    const ctx = { on(n, f) { hooks[n] = f; }, inject() {}, effect(f) { close = f(); }, logger: { info() {}, warn() {} } };
    apply(ctx, { baseUrl: `http://127.0.0.1:${server.address().port}`, userId, apiKey: 'test', conversationBatching });
    closes.push(close);
    return { close, async capture(sessionId, turn, texts) {
      const session = { header: { id: sessionId } };
      const handle = (type, data) => hooks['session/event'](session, { type, data, time: Date.UTC(2026, 0, 1) });
      handle('turn/start', { turn });
      texts.forEach((text, i) => handle('user/message', { role: 'user', id: `${turn}:${i}`, source: { kind: 'user' }, content: [{ type: 'text', text }] }));
      return handle('turn/end', { turn, reason: { kind: 'completed' } });
    } };
  } };
}

async function waitFor(check, timeout = 3000) {
  for (let elapsed = 0; elapsed < timeout; elapsed += 25) {
    if (check()) return;
    await new Promise(resolve => setTimeout(resolve, 25));
  }
  assert.ok(check(), 'expected the queued request to reach OAM');
}

test('tool arguments keep distinct ordinary targets and reject unstructured values', () => {
  assert.equal(formatToolCall('lookup', '{"reference":"A-17","exact":true}'),
    'Tool called: lookup {"reference":"A-17","exact":true}');
  assert.equal(formatToolCall('lookup', { reference: 'B-18' }), 'Tool called: lookup {"reference":"B-18"}');
  for (const args of [undefined, '{malformed TOKEN', '["array"]', '"quoted token"', 'null', 42]) {
    assert.equal(formatToolCall('lookup', args), 'Tool called: lookup');
  }
});

test('tool arguments omit credentials recursively before formatting', () => {
  const line = formatToolCall('lookup', {
    name: 'order', auth: 'hidden', cookieHeader: 'hidden', 'api-key': 'hidden', refreshToken: 'hidden',
    PASSWORD: 'hidden', clientSecret: 'hidden', credentials: 'hidden', sshPrivateKey: 'hidden',
    nested: { client_assertion: 'hidden', recoveryCode: 'hidden', otp_code: 'hidden', verification_code: 'hidden', Authorization: 'hidden', headers: [['Set-Cookie', 'hidden']], reference: 'A-17' },
    list: [{ bearerToken: 'hidden', id: 12 }], constructor: 'hidden',
  });
  assert.deepEqual(JSON.parse(line.slice('Tool called: lookup '.length)), {
    name: 'order', nested: '{"reference":"A-17"}', list: '[{"id":12}]',
  });
});

test('tool argument previews cap Unicode values, field count and complete escaped line bytes', () => {
  const emoji = '🙂'.repeat(120);
  const escaped = 'one\ntwo\u2028three';
  const prefix = 'Tool called: lookup ';
  const line = formatToolCall('lookup', { label: emoji + 'excluded', note: escaped });
  assert.deepEqual(JSON.parse(line.slice(prefix.length)), { label: emoji, note: escaped });
  assert.doesNotMatch(line, /[\n\r\u2028\u2029]/u);
  const wide = Object.fromEntries(Array.from({ length: 20 }, (_, index) => ['key' + index, emoji]));
  assert.ok(Buffer.byteLength(formatToolCall('lookup', wide)) <= 2_048);
  const small = Object.fromEntries(Object.keys(wide).map(key => [key, 'x']));
  assert.equal(Object.keys(JSON.parse(formatToolCall('lookup', small).slice(prefix.length))).length, 8);
});

const user = { role: 'user', content: 'User question', event_time: '2026-01-01T00:00:00.123Z', learning_eligible: true };
const tool = { ...user, role: 'tool', content: 'Tool called: lookup' };
const assistant = { ...user, role: 'assistant', content: 'Final reply' };
const paired = [user, assistant];
const withTool = [user, tool, assistant];
const withArguments = [user, { ...tool, content: 'Tool called: lookup {"reference":"A-17"}' }, assistant];
const withInvalidSummary = [user, { ...tool, content: 'Tool called: lookup {"password":"not a summary"}' }, assistant];
const withLegacyTool = [user, { ...tool, content: 'Legacy tool result' }, assistant];
const wire = value => Buffer.byteLength(JSON.stringify(value));
const retain = messages => ({ input_type: 'interaction', user_id: 'test', messages });
const append = messages => ({ conversation_id: 'a'.repeat(64), messages });

for (const [mode, label, activeLimits, input = withTool, expected = paired, rejectStatus] of [
  ['server', 'a 413 after capabilities discovery', limits, withArguments, paired, 413],
  ['client', 'a 422 after capabilities discovery', limits, withArguments, paired, 422],
  ['client', 'message count', { ...limits, ingest: { ...limits.ingest, max_messages: 2 } }],
  ['immediate', 'content bytes', { ...limits, ingest: { ...limits.ingest, max_bytes: 30 } }],
  ['server', 'append request bytes', { ...limits, api: { max_request_bytes: wire(append(withTool)) - 1 } }],
  ['server', 'normalized retain bytes', { ...limits, api: { max_request_bytes: wire(append(withTool)) } }],
  ['client', 'a bounded arguments summary exceeding message count', { ...limits, ingest: { ...limits.ingest, max_messages: 2 } }, withArguments],
  ['server', 'a non-formatter tool row', { ...limits, ingest: { ...limits.ingest, max_messages: 2 } }, withInvalidSummary, withInvalidSummary],
  ['server', 'room for the summary', limits, withTool, withTool],
  ['server', 'legacy tool output', { ...limits, ingest: { ...limits.ingest, max_messages: 2 } }, withLegacyTool, withLegacyTool],
]) {
  test(`outbox preserves conversation capture with ${label}`, async t => {
    const directory = await mkdtemp(join(tmpdir(), 'oam-tool-summary-batch-'));
    const attempts = [];
    const batcher = createConversationBatcher({
      options: { mode, maxTurns: 1, idleSeconds: 1, maxEstimatedTokens: 1000 },
      directory, identity: 'test', userId: 'test',
      async request(path, body) {
        if (path === '/v1/capabilities') return { limits: activeLimits, conversation_batching: { supported: true } };
        attempts.push(body);
        if (rejectStatus && attempts.length === 1) throw Object.assign(new Error('limit'), {status: rejectStatus});
        return mode === 'server' ? { status: 'buffered', turn_id: 'turn' } : receipt;
      },
      warn() {}, info() {},
    });
    t.after(async () => {
      await batcher.close();
      await rm(directory, { recursive: true, force: true });
    });
    batcher.enqueue('a'.repeat(64), 'turn', input);
    const encode = mode === 'server' ? append : retain;
    const wanted = rejectStatus ? [encode(input), encode(expected)] : [encode(expected)];
    await waitFor(() => attempts.length >= wanted.length);
    assert.deepEqual(attempts, wanted);
  });
}

test('DSH counts a multi-message completed run once and recovers the batch after restart', async t => {
  const { mount, requests } = await fixture(t);
  const options = { maxTurns: 2 };
  const first = mount(options);
  await first.capture('session-a', 1, ['first message', 'more from same turn']);
  await first.close();
  assert.equal(requests.length, 0);
  const second = mount(options);
  await second.capture('session-a', 1, ['first message', 'more from same turn']);
  await second.capture('session-b', 1, ['unrelated']);
  await second.capture('session-a', 2, ['follow-up']);
  await waitFor(() => requests.length === 1);
  assert.deepEqual(requests[0].body.messages.map(item => item.content), ['first message', 'more from same turn', 'follow-up']);
  assert.equal(requests[0].path, '/v1/retain');
});

test('DSH server mode submits a complete turn without waiting for a local threshold', async t => {
  const { mount, requests } = await fixture(t);
  await mount({ mode: 'server' }).capture('session-a', 1, ['first', 'second']);
  await waitFor(() => requests.length === 1);
  assert.deepEqual(requests[0].body.messages.map(item => item.content), ['first', 'second']);
  assert.equal(requests[0].path, '/v1/users/dsh/conversation-turns');
  assert.match(requests[0].body.conversation_id, /^[a-f0-9]{64}$/);
  assert.ok(requests[0].key);
});

test('DSH resumes queued turns only for their original user collection', async t => {
  const { mount, requests } = await fixture(t);
  const options = { maxTurns: 2 };
  const first = mount(options, 'user-a');
  await first.capture('same-session', 1, ['user A first']);
  await first.close();
  assert.equal(requests.length, 0);

  const second = mount(options, 'user-b');
  await second.capture('same-session', 1, ['user B first']);
  await second.capture('same-session', 2, ['user B second']);
  await waitFor(() => requests.length === 1);
  assert.deepEqual(requests[0].body.messages.map(item => item.content), ['user B first', 'user B second']);
  assert.equal(requests[0].body.user_id, 'user-b');
  assert.equal(requests[0].authorization, 'Bearer test');
  await second.close();

  const resumed = mount(options, 'user-a');
  await resumed.capture('same-session', 2, ['user A second']);
  await waitFor(() => requests.length === 2);
  assert.deepEqual(requests[1].body.messages.map(item => item.content), ['user A first', 'user A second']);
  assert.equal(requests[1].body.user_id, 'user-a');
});

test('DSH default capture sends ordered turns to a server that supports the fixed window', async t => {
  const { mount, requests } = await fixture(t, { defaultCapture: true });
  const host = mount();
  await host.capture('session-a', 1, ['first']);
  await host.capture('session-a', 2, ['second']);
  await waitFor(() => requests.length === 2);
  assert.deepEqual(requests.map(item => item.path), Array(2).fill('/v1/users/dsh/conversation-turns'));
  assert.equal(requests[0].body.conversation_id, requests[1].body.conversation_id);
  assert.notEqual(requests[0].key, requests[1].key);
  assert.deepEqual(requests.map(item => item.body.messages[0].content), ['first', 'second']);
});

test('DSH default capture keeps the original retain route on retry after server upgrade', async t => {
  const { mount, requests, setDefaultCapture } = await fixture(t, { loseFirstResponse: true });
  await mount().capture('session-a', 1, ['from an older server']);
  await waitFor(() => requests.length === 1);
  assert.equal(requests[0].path, '/v1/retain');
  setDefaultCapture(true);
  await waitFor(() => requests.length === 2, 6500);
  assert.deepEqual(requests[1], requests[0]);
});

test('idle time sends a pending conversation without another host event', async t => {
  const { mount, requests } = await fixture(t);
  await mount({ idleSeconds: 1 }).capture('session-a', 1, ['A single unfinished batch']);
  assert.equal(requests.length, 0);
  await waitFor(() => requests.length === 1);
  assert.equal(requests[0].body.messages[0].content, 'A single unfinished batch');
});

test('selecting immediate mode drains pending turns before the next immediate retain', async t => {
  const { mount, requests } = await fixture(t);
  const first = mount({ idleSeconds: 1 });
  await first.capture('session-a', 1, ['buffered before disabling']);
  await first.close();
  const second = mount({ mode: 'immediate' });
  await second.capture('session-a', 2, ['captured after disabling']);
  await waitFor(() => requests.length === 2);
  assert.deepEqual(requests.map(request => request.body.messages[0].content), [
    'buffered before disabling', 'captured after disabling',
  ]);
});

test('token threshold counts Unicode code points and rounds the total once', async t => {
  const { mount, requests } = await fixture(t);
  const { capture } = mount({ maxEstimatedTokens: 3 });
  await capture('session-a', 1, ['中']); // 6 quarter units, below the 3-token boundary.
  await capture('session-a', 2, ['x']); // 7 units total. Rounding per message would incorrectly reach 3 tokens.
  await new Promise(resolve => setTimeout(resolve, 75));
  assert.equal(requests.length, 0);
  await capture('session-a', 3, ['🙂']); // 15 units total, threshold reached.
  await waitFor(() => requests.length === 1);
  assert.deepEqual(requests[0].body.messages.map(item => item.content), ['中', 'x', '🙂']);
});

test('retain part retries match the original body and key before the next part sends', async t => {
  const { mount, requests } = await fixture(t, {
    activeLimits: { ...limits, ingest: { ...limits.ingest, max_messages: 2 } }, loseFirstResponse: true,
  });
  const { capture } = mount({ maxTurns: 3 });
  await capture('session-a', 1, ['a']);
  await capture('session-a', 2, ['b']);
  await capture('session-a', 3, ['c']);
  await waitFor(() => requests.length === 3, 8000);
  assert.deepEqual(requests[0], requests[1]);
  assert.notEqual(requests[1].key, requests[2].key);
  assert.deepEqual(requests.map(request => request.body.messages.map(item => item.content)), [['a', 'b'], ['a', 'b'], ['c']]);
});

test('an invalid 202 retain receipt leaves the original part queued for an exact retry', async t => {
  const { mount, requests } = await fixture(t, {
    firstRetainReceipt: { ...receipt, operation_id: {}, source_id: true, revision: 0 },
  });
  await mount({ maxTurns: 1 }).capture('session-a', 1, ['keep the original']);
  await waitFor(() => requests.length === 2, 6500);
  assert.deepEqual(requests[0], requests[1]);
});

test('a shared outbox retries after 5, 10 and 20 seconds, then pauses across restart', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'oam-dsh-retry-limit-'));
  const start = Date.UTC(2026, 0, 1);
  t.mock.timers.enable({ apis: ['Date', 'setTimeout'], now: start });
  const attempts = [];
  const warnings = [];
  let fail = true;
  const mount = () => createConversationBatcher({
    options: { mode: 'client', maxTurns: 1, idleSeconds: 30, maxEstimatedTokens: 100 },
    directory, identity: 'test', userId: 'dsh',
    async request(path, body, key) {
      if (path === '/v1/capabilities') return { limits };
      attempts.push({ body, key, at: Date.now() - start });
      if (fail) {
        // A size rejection on replay cannot rule out acceptance before the first response was lost.
        if (attempts.length === 2) throw Object.assign(new Error('limit'), {status: 422});
        throw new Error('HTTP 503');
      }
      return receipt;
    },
    warn: warning => warnings.push(warning),
  });
  let active, peer;
  t.after(async () => {
    await Promise.all([active?.close(), peer?.close()]);
    await rm(directory, { recursive: true, force: true });
  });
  async function advance(ms) {
    t.mock.timers.tick(ms);
    await setImmediate();
  }

  active = mount();
  peer = mount();
  active.enqueue('session-a', 'turn-1', withArguments);
  await advance(0);
  await advance(5000);
  assert.deepEqual(attempts.map(({ at }) => at), [0, 5000]);

  await Promise.all([active.close(), peer.close()]);
  active = mount();
  await advance(0);
  await advance(9999);
  assert.equal(attempts.length, 2);
  await advance(1);
  await advance(19999);
  assert.equal(attempts.length, 3);
  await advance(1);
  await advance(60_000);
  assert.deepEqual(attempts.map(({ at }) => at), [0, 5000, 15000, 35000]);
  assert.match(warnings.at(-1), /delivery paused.*HTTP 503.*queued.*check/i);
  assert.equal(active.deliveryPaused('session-a'), true);
  assert.equal(active.takeDeliveryNotice('session-b'), undefined);
  assert.match(active.takeDeliveryNotice('session-a'), /paused.*queued.*check/i);
  assert.equal(active.takeDeliveryNotice('session-a'), undefined);
  assert.equal(active.deliveryPaused('session-a'), true);
  assert.equal(active.deliveryPaused('session-b'), false);

  await active.close();
  active = mount();
  fail = false;
  await advance(60_000);
  assert.equal(attempts.length, 4);
  assert.match(active.takeDeliveryNotice('session-a'), /paused/i);
  await active.close();

  const [filename] = await readdir(directory);
  const { DatabaseSync } = process.getBuiltinModule('node:sqlite');
  const db = new DatabaseSync(join(directory, filename));
  try {
    assert.equal(db.prepare('UPDATE windows SET retry_count=0, retry_at=0 WHERE retry_count=4').run().changes, 1);
  } finally {
    db.close();
  }
  active = mount();
  await advance(0);
  assert.equal(attempts.length, 5);
  const { body, key } = attempts[0];
  assert.deepEqual(body.messages, withArguments);
  for (const [i, attempt] of attempts.entries()) {
    assert.deepEqual(attempt, { body, key, at: [0, 5000, 15000, 35000, 155000][i] });
  }
});

test('a locked outbox cannot hold up a prompt while checking for a pause', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'oam-outbox-lock-'));
  const active = createConversationBatcher({ directory, identity: 'lock', userId: 'u',
    options: { mode: 'server' }, warn() {} });
  t.after(async () => { await active.close(); await rm(directory, { recursive: true, force: true }); });
  const { DatabaseSync } = process.getBuiltinModule('node:sqlite');
  const peer = new DatabaseSync(join(directory, (await readdir(directory)).find(name => name.endsWith('.sqlite'))));
  try {
    peer.exec('BEGIN EXCLUSIVE');
    const start = performance.now();
    assert.equal(active.takeDeliveryNotice('a'), undefined);
    assert.ok(performance.now() - start < 500, 'optional prompt status must skip a locked outbox');
  } finally { peer.close(); }
  assert.equal(active.deliveryPaused('a'), false);
});

test('a hard batch split cannot detach an eligible document reply from its user', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'oam-split-'));
  const parts = [];
  const batcher = createConversationBatcher({
    options: { mode: 'client', maxTurns: 1, idleSeconds: 1, maxEstimatedTokens: 1000 },
    directory, identity: 'test', userId: 'test',
    async request(path, body) {
      if (path === '/v1/capabilities') return { limits: { ...limits, ingest: { ...limits.ingest, max_messages: 1 } } };
      parts.push(body);
      return receipt;
    },
    warn() {}, info() {},
  });
  t.after(async () => {
    await batcher.close();
    await rm(directory, { recursive: true, force: true });
  });
  batcher.enqueue('conversation', 'turn', [user, { ...assistant, resource_refs: [{ source_id: 'doc', source_version: 1 }] }]);
  await waitFor(() => parts.length === 2);
  assert.deepEqual(parts, [retain([user]), retain([{ ...assistant, learning_eligible: false }])]);
});
