import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { apply } from '../index.mjs';

async function fixture(t, mode = 'immediate') {
  const home = await mkdtemp(join(tmpdir(), 'oam-dsh-pair-'));
  const previous = process.env.DSH_HOME;
  process.env.DSH_HOME = home;
  const requests = [];
  let origin = 'memory';
  const server = createServer(async (req, res) => {
    let body = ''; for await (const chunk of req) body += chunk;
    if (req.url === '/v1/capabilities') return res.end(JSON.stringify({ limits: { ingest: { max_messages: 128, max_bytes: 131072 }, api: { max_request_bytes: 134217728 } }, conversation_batching: { supported: true } }));
    if (req.url === '/v1/recall') return res.end(JSON.stringify({ context: '[1] source text', context_tokens: 5, items: [{ origin }] }));
    requests.push({ path: req.url, key: req.headers['idempotency-key'], body: JSON.parse(body) });
    res.writeHead(202, { 'content-type': 'application/json' });
    res.end(JSON.stringify(req.url.endsWith('/conversation-turns') ? { status: 'buffered', turn_id: 'turn' } : { operation_id: 'op', source_id: 'src', revision: 1, readiness: { accepted: true } }));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const hooks = {}, tools = {};
  let dispose;
  apply({ on(n, f) { hooks[n] = f; }, inject(names, f) { if (names[0] === 'tools') f({ tools: { register(tool) { tools[tool.name] = tool; } } }); }, effect(f) { dispose = f(); }, logger: { info() {}, warn() {} } }, {
    baseUrl: `http://127.0.0.1:${server.address().port}`, userId: 'u', apiKey: 'test', conversationBatching: { mode, maxTurns: 1 },
  });
  t.after(async () => {
    await dispose();
    await new Promise(resolve => server.close(resolve));
    if (previous === undefined) delete process.env.DSH_HOME; else process.env.DSH_HOME = previous;
    await rm(home, { recursive: true, force: true });
  });
  const session = { header: { id: 'session' } };
  const emit = (type, data, time = 1000) => hooks['session/event'](session, { type, data, time });
  const user = { id: 'u1', role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: 'My preference?' }] };
  const assistant = { id: 'a1', role: 'assistant', source: { kind: 'model', provider: 'test', model: 'test' }, content: [{ type: 'text', text: 'You prefer tea.' }] };
  return { requests, emit, user, assistant, dispose, setOrigin(value) { origin = value; },
    recall: () => hooks['agent/pre-step']({ agent: { session }, signal: new AbortController().signal }, async () => ({ kind: 'enter', messages: [user] })),
    search: () => tools.memory_search.execute({ query: 'preference' }, { agent: { session } }),
  };
}

for (const mode of ['immediate', 'client', 'server']) test(`${mode} captures user and completed final assistant together with original roles and times`, async t => {
  const f = await fixture(t, mode);
  f.emit('turn/start', { turn: 1 });
  f.emit('user/message', f.user);
  f.emit('assistant/message', { turn: 1, step: 1, message: { ...f.assistant, content: [{ type: 'text', text: 'Searching now' }, { type: 'tool-call', name: 'search', id: 'tool', arguments: '{}' }] }, stream: [] }, 1500);
  f.emit('tool/result', { content: [{ type: 'text', text: 'RAW TOOL RESULT' }] });
  f.emit('assistant/message', { turn: 1, step: 2, message: f.assistant, stream: [] }, 2000);
  f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } }, 3000);
  if (mode !== 'immediate') {
    for (let i = 0; i < 100 && !f.requests.length; i++) await new Promise(resolve => setTimeout(resolve, 10));
  }
  await f.dispose();
  assert.equal(f.requests.length, 1);
  assert.deepEqual(f.requests[0].body.messages, [
    { role: 'user', content: 'My preference?', event_time: '1970-01-01T00:00:01.000Z', learning_eligible: true },
    { role: 'assistant', content: 'You prefer tea.', event_time: '1970-01-01T00:00:02.000Z', learning_eligible: true },
  ]);
  assert.ok(f.requests[0].key);
});

test('failed turns, interrupted prefixes, tool-only and reasoning-only messages never become final replies', async t => {
  const f = await fixture(t);
  for (const reason of ['error', 'aborted', 'max-tokens']) {
    f.emit('turn/start', { turn: 1 }); f.emit('user/message', f.user);
    f.emit('assistant/message', { message: f.assistant, stream: [] }, 2000);
    f.emit('turn/end', { reason: { kind: reason } });
  }
  for (const data of [
    { message: f.assistant, interrupted: true },
    { message: { ...f.assistant, content: [{ type: 'reasoning', text: 'PRIVATE REASONING' }] } },
    { message: { ...f.assistant, content: [{ type: 'tool-call', name: 'search', id: 'tool', arguments: '{}' }] } },
  ]) {
    f.emit('turn/start', { turn: 1 }); f.emit('user/message', f.user);
    f.emit('assistant/message', { ...data, stream: [] }, 2000);
    f.emit('turn/end', { reason: { kind: 'completed' } });
  }
  await f.dispose();
  assert.equal(f.requests.length, 3);
  assert.ok(f.requests.every(r => r.body.messages.length === 1 && r.body.messages[0].role === 'user'));
});

test('removal and explicit host learning flags apply to the paired evidence', async t => {
  const f = await fixture(t);
  for (const removal of [true, false, 'command']) {
    f.emit('turn/start', { turn: 1 });
    f.emit('user/message', { ...f.user, ...(removal === 'command' ? {command: true} : {learning_eligible: false}) });
    if (removal === true) f.emit('tool/call', { name: 'memory_remove' });
    f.emit('assistant/message', { message: { ...f.assistant, ...(removal === 'command' ? {} : {learning_eligible: false}) }, stream: [] }, 2000);
    f.emit('turn/end', { reason: { kind: 'completed' } });
  }
  await f.dispose();
  assert.deepEqual(f.requests.map(r => r.body.messages.map(m => m.learning_eligible)), [[false, false], [false, false], [false, false]]);
});

for (const route of ['recall', 'search']) test(`${route} evidence provenance excludes only the document-derived assistant reply`, async t => {
  const f = await fixture(t);
  for (const origin of ['evidence', 'memory']) {
    f.emit('turn/start', { turn: 1 }); f.emit('user/message', f.user);
    f.setOrigin(origin); await f[route]();
    f.emit('assistant/message', { message: f.assistant, stream: [] }, 2000);
    f.emit('turn/end', { reason: { kind: 'completed' } });
  }
  await f.dispose();
  assert.deepEqual(f.requests.map(r => r.body.messages.map(m => m.learning_eligible)), [[true, false], [true, true]]);
});

test('assistant visible whitespace remains exact and steering cannot reuse a previous reply', async t => {
  const f = await fixture(t);
  f.emit('turn/start', { turn: 1 }); f.emit('user/message', f.user);
  f.emit('assistant/message', { message: { ...f.assistant, content: [{ type: 'text', text: '\n  Tea.  \n' }] }, stream: [] }, 2000);
  f.emit('turn/end', { reason: { kind: 'completed' } });
  f.emit('turn/start', { turn: 2 }); f.emit('user/message', f.user);
  f.emit('assistant/message', { message: f.assistant, stream: [] }, 2000);
  f.emit('user/message', { ...f.user, id: 'steer', content: [{ type: 'text', text: 'Actually, coffee.' }] }, 2500);
  f.emit('turn/end', { reason: { kind: 'completed' } });
  await f.dispose();
  assert.deepEqual(f.requests[1].body.messages.map(m => m.role), ['user', 'user']);
  assert.equal(f.requests[0].body.messages[1].content, '\n  Tea.  \n');
});

test('an explicitly ineligible human control message also excludes its ordinary final reply', async t => {
  const f = await fixture(t);
  f.emit('turn/start', { turn: 1 });
  f.emit('user/message', { ...f.user, learning_eligible: false });
  f.emit('assistant/message', { message: f.assistant, stream: [] }, 2000);
  f.emit('turn/end', { reason: { kind: 'completed' } });
  await f.dispose();
  assert.deepEqual(f.requests[0].body.messages.map(m => m.learning_eligible), [false, false]);
});
