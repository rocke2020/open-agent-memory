import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { apply } from '../index.mjs';

async function fixture(t, mode = 'immediate', retainStatus = () => 202) {
  const home = await mkdtemp(join(tmpdir(), 'oam-dsh-pair-'));
  const previous = process.env.DSH_HOME;
  process.env.DSH_HOME = home;
  const requests = [];
  let origin = 'memory';
  const server = createServer(async (req, res) => {
    let body = ''; for await (const chunk of req) body += chunk;
    if (req.url === '/v1/capabilities') return res.end(JSON.stringify({ limits: { ingest: { max_messages: 128, max_bytes: 131072 }, api: { max_request_bytes: 134217728 } }, conversation_batching: { supported: true } }));
    if (req.url === '/v1/recall') return res.end(JSON.stringify({ context: '[1] source text', context_tokens: 5, items: [{ origin }] }));
    const parsed = JSON.parse(body);
    requests.push({ path: req.url, key: req.headers['idempotency-key'], body: parsed });
    const status = retainStatus(parsed);
    if (status === undefined) return req.socket.destroy();
    res.writeHead(status, { 'content-type': 'application/json' });
    if (status !== 202) return res.end(JSON.stringify({ detail: 'rejected' }));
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
  const otherSession = { header: { id: 'other-session' } };
  const emit = (type, data, time = 1000, target = session) => hooks['session/event'](target, { type, data, time });
  const user = { id: 'u1', role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: 'My preference?' }] };
  const assistant = { id: 'a1', role: 'assistant', source: { kind: 'model', provider: 'test', model: 'test' }, content: [{ type: 'text', text: 'You prefer tea.' }] };
  return { requests, emit, user, assistant, dispose, otherSession, setOrigin(value) { origin = value; },
    recall: () => hooks['agent/pre-step']({ agent: { session }, signal: new AbortController().signal }, async () => ({ kind: 'enter', messages: [user] })),
    search: () => tools.memory_search.execute({ query: 'preference' }, { agent: { session } }),
  };
}

for (const mode of ['immediate', 'client', 'server']) test(`${mode} captures user and completed final assistant together with original roles and times`, async t => {
  const f = await fixture(t, mode);
  f.emit('turn/start', { turn: 1 });
  f.emit('user/message', f.user);
  f.emit('assistant/message', { turn: 1, step: 1, message: { ...f.assistant, content: [{ type: 'text', text: 'Searching now' }, { type: 'tool-call', name: 'search', id: 'tool', arguments: '{}' }] }, stream: [] }, 1500);
  f.emit('tool/call', { turn: 1, step: 1, callId: 'tool', name: 'shipment_lookup', arguments: '{"tracking_id":"ZX-001","api_key":"PRIVATE ARGUMENT"}' }, 1600);
  f.emit('tool/call', { turn: 1, step: 1, callId: 'repeat', name: 'shipment_lookup', arguments: { tracking_id: 'ZX-002', query: `${'q'.repeat(120)}TRUNCATE_ME` } }, 1650);
  f.emit('tool/call', { turn: 1, step: 1, callId: 'lookup', name: 'inventory_lookup' }, 1660);
  f.emit('tool/result', { turn: 1, step: 1, message: { id: 'result-tool', role: 'tool', source: { kind: 'tool', callId: 'tool' }, toolCallId: 'tool', content: [{ type: 'text', text: 'RAW TOOL RESULT' }], isError: false } }, 1700);
  f.emit('assistant/message', { turn: 1, step: 2, message: f.assistant, stream: [] }, 2000);
  f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } }, 3000);
  if (mode !== 'immediate') {
    for (let i = 0; i < 100 && !f.requests.length; i++) await new Promise(resolve => setTimeout(resolve, 10));
  }
  await f.dispose();
  assert.equal(f.requests.length, 1);
  assert.deepEqual(f.requests[0].body.messages, [
    { role: 'user', content: 'My preference?', event_time: '1970-01-01T00:00:01.000Z', learning_eligible: true },
    { role: 'tool', content: [
      'Tool called: shipment_lookup {"tracking_id":"ZX-001"}',
      `Tool called: shipment_lookup {"tracking_id":"ZX-002","query":"${'q'.repeat(120)}"}`,
      'Tool called: inventory_lookup',
    ].join('\n'), event_time: '1970-01-01T00:00:01.600Z', learning_eligible: true },
    { role: 'assistant', content: 'You prefer tea.', event_time: '1970-01-01T00:00:02.000Z', learning_eligible: true },
  ]);
  assert.ok(f.requests[0].key);
});

test('a failed attempt contributes its call summary without leaking the result or carrying over', async t => {
  const f = await fixture(t);
  f.emit('turn/start', { turn: 1 });
  f.emit('user/message', f.user);
  f.emit('tool/call', { turn: 1, step: 1, callId: 'lookup', name: 'shipment_lookup', arguments: '{"tracking_id":"ZX-003","password":"PRIVATE REFERENCE"}' }, 1200);
  f.emit('tool/result', { turn: 1, step: 1, message: { id: 'result-lookup', role: 'tool', source: { kind: 'tool', callId: 'lookup' }, toolCallId: 'lookup', content: [{ type: 'text', text: 'PRIVATE FAILURE DETAILS' }], isError: true } }, 1400);
  f.emit('assistant/message', { turn: 1, step: 2, message: { ...f.assistant, content: [{ type: 'text', text: 'Please try again later.' }] }, stream: [] }, 1500);
  f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } }, 1600);

  f.emit('turn/start', { turn: 2 }, 2000);
  f.emit('tool/call', { turn: 2, name: 'before_human' }, 2050);
  f.emit('user/message', { ...f.user, id: 'u2', content: [{ type: 'text', text: 'Thanks.' }] }, 2100);
  f.emit('tool/call', { turn: 1, name: 'stale_call' }, 2150);
  f.emit('tool/call', { name: 'uncorrelated_call' }, 2151);
  f.emit('tool/call', { turn: 2, name: 'other_session_call' }, 2152, f.otherSession);
  f.emit('assistant/message', { turn: 2, step: 1, message: { ...f.assistant, id: 'a2', content: [{ type: 'text', text: 'You’re welcome.' }] }, stream: [] }, 2200);
  f.emit('turn/end', { turn: 2, reason: { kind: 'completed' } }, 2300);
  await f.dispose();

  assert.deepEqual(f.requests.map(request => request.body.messages.map(message => [message.role, message.content, message.learning_eligible])), [
    [['user', 'My preference?', true], ['tool', 'Tool called: shipment_lookup {"tracking_id":"ZX-003"}', true], ['assistant', 'Please try again later.', true]],
    [['user', 'Thanks.', true], ['assistant', 'You’re welcome.', true]],
  ]);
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
    f.emit('tool/call', { turn: 1, name: 'search' }, 1500);
    f.emit('assistant/message', { ...data, turn: 1, stream: [] }, 2000);
    f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } });
  }
  await f.dispose();
  assert.equal(f.requests.length, 3);
  assert.ok(f.requests.every(r => r.body.messages.length === 1 && r.body.messages[0].role === 'user'));
});

test('tool names stay local for removal, command, and explicit learning exclusions', async t => {
  const f = await fixture(t);
  for (const exclusion of ['removal', 'user', 'assistant', 'command']) {
    f.emit('turn/start', { turn: 1 });
    f.emit('user/message', { ...f.user, ...(exclusion === 'command' ? { command: true } : {}), learning_eligible: exclusion !== 'user' });
    f.emit('tool/call', { turn: 1, name: exclusion === 'removal' ? 'memory_remove' : 'search' }, 1500);
    f.emit('assistant/message', { turn: 1, message: { ...f.assistant, learning_eligible: exclusion !== 'assistant' }, stream: [] }, 2000);
    f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } });
  }
  await f.dispose();
  assert.deepEqual(f.requests.map(r => r.body.messages.map(m => m.learning_eligible)), [[false, false], [false, false], [true, false], [false, false]]);
});

for (const route of ['recall', 'search']) test(`${route} evidence provenance excludes only the document-derived assistant reply`, async t => {
  const f = await fixture(t);
  for (const origin of ['evidence', 'memory']) {
    f.emit('turn/start', { turn: 1 }); f.emit('user/message', f.user);
    f.setOrigin(origin); await f[route]();
    f.emit('tool/call', { turn: 1, name: 'memory_search' }, 1500);
    f.emit('assistant/message', { turn: 1, message: f.assistant, stream: [] }, 2000);
    f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } });
  }
  await f.dispose();
  assert.deepEqual(f.requests.map(r => r.body.messages.map(m => [m.role, m.learning_eligible])), [
    [['user', true], ['assistant', false]],
    [['user', true], ['tool', true], ['assistant', true]],
  ]);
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

test('only the first 20 valid calls following the latest human input belong to the final reply', async t => {
  const f = await fixture(t);
  f.emit('turn/start', { turn: 1 });
  f.emit('user/message', f.user);
  f.emit('tool/call', { turn: 1, name: 'before_steer' }, 1100);
  f.emit('user/message', { ...f.user, id: 'u2', content: [{ type: 'text', text: 'Try coffee instead.' }] }, 1200);
  f.emit('tool/call', { turn: 1, name: 'invalid_time' }, Number.MAX_VALUE);
  for (const name of ['invalid\n', 'contains space', 'x'.repeat(129)]) {
    f.emit('tool/call', { turn: 1, name }, 1250);
  }
  const names = Array.from({ length: 21 }, (_, index) => index % 2 === 0 ? 'valid-Tool_0' : 'valid-Tool_1');
  for (const name of names) f.emit('tool/call', { turn: 1, name }, 1300);
  f.emit('assistant/message', { turn: 1, message: f.assistant }, 1500);
  f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } }, 1600);
  await f.dispose();

  const messages = f.requests[0].body.messages;
  assert.deepEqual(messages.map(message => message.role), ['user', 'user', 'tool', 'assistant']);
  assert.equal(messages[2].content, names.slice(0, 20).map(name => `Tool called: ${name}`).join('\n'));
  assert.equal(messages[2].event_time, '1970-01-01T00:00:01.300Z');
});

for (const [scenario, status, enriched, rejectOriginal, expectedRoles] of [
  ['retries the original turn after a 422 message cap', 422, true, false, [['user', 'tool', 'assistant'], ['user', 'assistant']]],
  ['only tries the original turn once after a 413', 413, true, true, [['user', 'tool', 'assistant'], ['user', 'assistant']]],
  ['does not retry an original turn after a 422', 422, false, true, [['user', 'assistant']]],
  ['does not retry an idempotency conflict', 409, true, false, [['user', 'tool', 'assistant']]],
  ['does not retry a server error', 500, true, false, [['user', 'tool', 'assistant']]],
  ['does not retry a disconnected request', undefined, true, false, [['user', 'tool', 'assistant']]],
]) test(`immediate retain ${scenario}`, async t => {
  const f = await fixture(t, 'immediate', body => rejectOriginal || body.messages.length > 2 ? status : 202);
  f.emit('turn/start', { turn: 1 });
  f.emit('user/message', f.user);
  if (enriched) f.emit('tool/call', { turn: 1, name: 'search', arguments: { query: 'tea' } }, 1500);
  f.emit('assistant/message', { turn: 1, message: f.assistant }, 2000);
  f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } }, 3000);
  await f.dispose();

  assert.deepEqual(f.requests.map(request => request.body.messages.map(message => message.role)), expectedRoles);
  if (expectedRoles.length === 2) {
    const [rejected, retry] = f.requests;
    assert.ok(rejected.key);
    assert.equal(retry.key, rejected.key);
    assert.deepEqual(retry.body, {
      ...rejected.body,
      messages: [rejected.body.messages[0], rejected.body.messages[2]],
    });
  }
});
