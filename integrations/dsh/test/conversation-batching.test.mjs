import assert from 'node:assert/strict';
import { mkdtemp, readdir, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { createConversationBatcher } from '../conversation-batching.mjs';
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
    requests.push({ path: req.url, key: req.headers['idempotency-key'], body: JSON.parse(body) });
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
  return { requests, setDefaultCapture(value) { defaultCapture = value; }, mount(conversationBatching) {
    const hooks = {};
    let close;
    const ctx = { on(n, f) { hooks[n] = f; }, inject() {}, effect(f) { close = f(); }, logger: { info() {}, warn() {} } };
    apply(ctx, { baseUrl: `http://127.0.0.1:${server.address().port}`, userId: 'dsh', apiKey: 'test', conversationBatching });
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
      if (fail) throw new Error('HTTP 503');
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
  active.enqueue('session-a', 'turn-1', [{ role: 'user', content: 'saved turn' }]);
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
  assert.match(warnings.at(-1), /delivery paused.*HTTP 503/);
  assert.equal(active.deliveryPaused('session-a'), true);
  assert.equal(active.deliveryPaused('session-b'), false);

  await active.close();
  active = mount();
  fail = false;
  await advance(60_000);
  assert.equal(attempts.length, 4);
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
  assert.deepEqual(body.messages, [{ role: 'user', content: 'saved turn' }]);
  for (const [i, attempt] of attempts.entries()) {
    assert.deepEqual(attempt, { body, key, at: [0, 5000, 15000, 35000, 155000][i] });
  }
});
