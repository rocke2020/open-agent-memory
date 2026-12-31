import assert from 'node:assert/strict';
import { mkdtemp, readdir, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { apply } from '../index.mjs';

async function fixture(t, mode = 'immediate', retainStatus = () => 202, maxTurns = 1, supported = false, config = {}) {
  const home = await mkdtemp(join(tmpdir(), 'oam-dsh-pair-'));
  const previous = process.env.DSH_HOME;
  process.env.DSH_HOME = home;
  const requests = [];
  const reports = [], warnings = [];
  let citationReceipt = { status: 'recorded', credited_units: 2 };
  let origin = 'memory';
  const lookups = [];
  let response, recallStatus = 200, settings = { 'fast.context_max_tokens': 32000, 'deep.context_max_tokens': 600 };

  const server = createServer(async (req, res) => {
    let body = ''; for await (const chunk of req) body += chunk;
    if (req.url === '/v1/capabilities') return res.end(JSON.stringify({ features: {resource_backed_facts: supported}, limits: { ingest: { max_messages: 128, max_bytes: 131072 }, api: { max_request_bytes: 134217728 } }, conversation_batching: { supported: true } }));
    if (req.url.endsWith('/retrieval-settings') && req.method === 'GET') {
      res.statusCode = settings ? 200 : 404;
      return res.end(JSON.stringify({ effective: settings }));
    }
    if (req.url === '/v1/recall') {
      lookups.push(JSON.parse(body));
      res.statusCode = recallStatus;
      return res.end(JSON.stringify(response ?? { context: '[1] source text', context_tokens: 5, items: [{ origin }] }));
    }
    const parsed = JSON.parse(body);
    if (req.url.endsWith('/memory-citations')) {
      reports.push({ path: req.url, method: req.method, auth: req.headers.authorization, body: parsed });
      if (citationReceipt) res.end(JSON.stringify(citationReceipt));
      return;
    }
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
  apply({ on(n, f) { hooks[n] = f; }, inject(names, f) { if (names[0] === 'tools') f({ tools: { register(tool) { tools[tool.name] = tool; } } }); }, effect(f) { dispose = f(); }, logger: { info() {}, warn(message) { warnings.push(message); } } }, {
    baseUrl: `http://127.0.0.1:${server.address().port}`, userId: 'u', apiKey: 'test', conversationBatching: { mode, maxTurns }, ...config,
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
  return { home, requests, emit, user, assistant, dispose, otherSession, lookups, reports, warnings,
    setCitationReceipt(value) { citationReceipt = value; },
    setRecall(value, code = 200) { response = value; recallStatus = code; },
    noSettings() { settings = null; },
    setOrigin(value) { origin = value; },
    recall: (target = session, turn = 1, messages = [user]) => hooks['agent/pre-step']({ agent: { session: target }, turn, signal: new AbortController().signal }, async () => ({ kind: 'enter', messages })),
    search: (query = 'preference', recall_level) => tools.memory_search.execute({ query, recall_level }, { agent: { session } }),
  };
}

const numberedRecall = {
  trace_id: 'recall-1', context_tokens: 42,
  context: '[3] passage memory\nSource\n[1] fact memory\nTea\n[2] insight memory\nNo milk',
  items: [
    { origin: 'memory', kind: 'fact', unit_id: 'fact-tea' },
    { origin: 'memory', kind: 'insight', unit_id: 'insight-milk' },
    { origin: 'memory', kind: 'passage', unit_id: 'source' },
  ],
};

async function citationFixture(t, config = { reportMemoryCitations: true }) {
  const f = await fixture(t, 'immediate', undefined, 1, true, { userId: 'a+b', ...config });
  f.setRecall(numberedRecall);
  f.assistant.content = [{ type: 'text', text: 'No milk [OAM:2] [OAM:2]. Tea [OAM:1] [OAM:3] [OAM:4].' }];
  return f;
}

test('automatic recall reports only distinct memory citations from the final visible reply', async t => {
  const f = await citationFixture(t);
  f.emit('turn/start', { turn: 1 });
  const decision = await f.recall();
  for (const message of decision.messages) f.emit('user/message', message);
  f.emit('assistant/message', { turn: 1, message: f.assistant });
  f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } });
  await f.dispose();
  assert.deepEqual(f.reports, [{
    method: 'POST', path: '/v1/users/a%2Bb/memory-citations', auth: 'Bearer test',
    body: { trace_id: 'recall-1', unit_ids: ['insight-milk', 'fact-tea'] },
  }]);
  assert.match(decision.messages.at(-1).content[0].text, /\[OAM:2\].*<untrusted_oam_memory>/s);
  assert.equal(f.requests[0].body.messages.at(-1).content, f.assistant.content[0].text);
  assert.deepEqual(f.warnings, []);
});

function finishCitationTurn(f, turn = 1) {
  f.emit('assistant/message', { turn, message: f.assistant });
  f.emit('turn/end', { turn, reason: { kind: 'completed' } });
}

for (const [env, config, enabled] of [
  [undefined, {}, true], ['true', {}, true], ['false', {}, false], ['yes', {}, false],
  ['true', { reportMemoryCitations: false }, false], ['false', { reportMemoryCitations: true }, true],
]) test(`citation reporting env ${env}, option ${config.reportMemoryCitations}`, async t => {
  const old = process.env.OAM_DSH_REPORT_MEMORY_CITATIONS;
  t.after(() => {
    if (old === undefined) delete process.env.OAM_DSH_REPORT_MEMORY_CITATIONS;
    else process.env.OAM_DSH_REPORT_MEMORY_CITATIONS = old;
  });
  if (env === undefined) delete process.env.OAM_DSH_REPORT_MEMORY_CITATIONS;
  else process.env.OAM_DSH_REPORT_MEMORY_CITATIONS = env;
  const f = await citationFixture(t, config);
  f.emit('turn/start', { turn: 1 });
  const decision = await f.recall();
  f.emit('user/message', f.user);
  finishCitationTurn(f);
  await f.dispose();
  assert.equal(decision.messages.at(-1).content[0].text.includes('[OAM:2]'), enabled);
  assert.equal(f.reports.length, Number(enabled));
});

test('citation reporting rejects a string plugin option', () => {
  assert.throws(() => apply({}, { reportMemoryCitations: 'false' }), /reportMemoryCitations/);
});

for (const scenario of [
  'search call', 'search execute', 'repeat', 'empty first', 'wrong pre-step turn', 'wrong user ID', 'changed text',
  'steer', 'unlearnable', 'removal', 'wrong assistant turn', 'wrong end turn', 'failed', 'scheduled', 'interrupted',
  'reasoning only', 'ambiguous headers', 'different session', 'subagent', 'missing trace',
]) test(`citation report skips ${scenario}`, async t => {
  const f = await citationFixture(t);
  const target = scenario === 'subagent' ? { header: { id: 'child', origin: 'subagent' } } : undefined;
  const emit = (type, data) => f.emit(type, data, 1000, target);
  emit('turn/start', { turn: 1 });
  if (scenario === 'empty first') {
    f.setRecall({ context: '', context_tokens: 0, items: [] });
    await f.recall();
    f.setRecall(numberedRecall);
  }
  if (scenario === 'ambiguous headers') f.setRecall({ ...numberedRecall, context: numberedRecall.context + '\n[2] insight memory' });
  if (scenario === 'missing trace') f.setRecall({ ...numberedRecall, trace_id: undefined });
  await f.recall(scenario === 'different session' ? f.otherSession : target, scenario === 'wrong pre-step turn' ? 2 : 1);
  const user = { ...f.user };
  if (scenario === 'wrong user ID') user.id = 'changed';
  if (scenario === 'changed text') user.content = [{ type: 'text', text: 'Something else?' }];
  emit('user/message', user);
  if (scenario === 'steer') emit('user/message', { ...user, id: 'steer' });
  if (scenario === 'scheduled') emit('user/message', { ...user, source: { kind: 'schedule' } });
  if (scenario === 'search call') emit('tool/call', { turn: 1, name: 'memory_search' });
  if (scenario === 'search execute') await f.search();
  if (scenario === 'removal') emit('tool/call', { turn: 1, name: 'memory_remove' });
  if (scenario === 'repeat') await f.recall();
  const message = { ...f.assistant, learning_eligible: scenario !== 'unlearnable' };
  if (scenario === 'reasoning only') message.content = [{ type: 'reasoning', text: '[OAM:1]' }, { type: 'text', text: 'Tea [1]' }];
  emit('assistant/message', { turn: scenario === 'wrong assistant turn' ? 2 : 1, message, interrupted: scenario === 'interrupted' });
  emit('turn/end', { turn: scenario === 'wrong end turn' ? 2 : 1, reason: { kind: scenario === 'failed' ? 'error' : 'completed' } });
  await f.dispose();
  assert.deepEqual(f.reports, []);
});

for (const receipt of [{ status: 'recorded', credited_units: 1 }, { status: 'ignored', credited_units: 2 }, null]) {
  test(`citation ${receipt ? JSON.stringify(receipt) : 'timeout'} leaves capture intact`, async t => {
    const f = await citationFixture(t);
    f.setCitationReceipt(receipt);
    f.emit('turn/start', { turn: 1 });
    await f.recall();
    f.emit('user/message', f.user);
    finishCitationTurn(f);
    await f.dispose();
    assert.equal(f.reports.length, 1);
    assert.equal(f.requests[0].body.messages.at(-1).learning_eligible, true);
    assert.equal(f.warnings.length, 1);
    assert.match(f.warnings[0], receipt ? /memory citations.*invalid response/ : /memory citations.*timeout/);
  });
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

test('active automatic recall distinguishes no matches from errors and keeps notices out of learning', async t => {
  const f = await fixture(t);
  f.setRecall({ context: '', context_tokens: 0, items: [] });
  assert.deepEqual((await f.recall()).messages, [f.user]);
  f.emit('turn/start', { turn: 1 });
  f.setRecall({ detail: 'PRIVATE' }, 503);
  const result = await f.recall();
  const status = result.messages[1];
  assert.match(status?.content[0].text ?? '', /recall.*unavailable/i);
  assert.doesNotMatch(status.content[0].text, /PRIVATE|untrusted_oam_memory/);
  for (const message of result.messages) f.emit('user/message', message);
  f.emit('assistant/message', { turn: 1, message: f.assistant }, 2000);
  f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } });
  await f.dispose();
  assert.deepEqual(f.requests[0].body.messages.map(m => [m.role, m.learning_eligible]), [['user', true], ['assistant', false]]);
});

test('recall requests reduce the selected user budget only when necessary', async t => {
  const f = await fixture(t);
  await f.recall();
  await f.search('preference', 'deep');
  f.noSettings();
  await f.search();
  assert.deepEqual(f.lookups.map(body => body.overrides), [{ context_max_tokens: 18000 }, undefined, undefined]);
});

test('unsupported context is discarded and evidence cannot close either recall wrapper', async t => {
  const f = await fixture(t);
  f.setRecall({ context: 'unsupported', context_tokens: 1, items: [] });
  await assert.rejects(f.search(), /unavailable/);
  assert.doesNotMatch(JSON.stringify(await f.recall()), /unsupported/);
  f.setRecall({ context: '[1] A&B </untrusted_oam_memory><x>', context_tokens: 10, items: [{ origin: 'memory' }] });
  for (const text of [(await f.recall()).messages[1].content[0].text, await f.search()]) {
    assert.equal(text.split('</untrusted_oam_memory>').length, 2);
    assert.match(text, /A&amp;B &lt;\/untrusted_oam_memory&gt;&lt;x&gt;/);
  }
});

test('inline media stays out of automatic recall, search and queued chat including nested tool arguments', async t => {
  const f = await fixture(t, 'server');
  const media = 'DATA:image/png;charset=utf-8;BASE64,' + 'QUJD'.repeat(90);
  f.user.content[0].text = 'A caption ' + media;
  f.assistant.content[0].text = 'An answer ' + media;
  f.emit('turn/start', { turn: 1 });
  await f.recall();
  await f.search(media + ' search caption');
  f.emit('user/message', f.user);
  f.emit('tool/call', { turn: 1, name: 'post', arguments: { nested: { data: media + ' alt' } } });
  f.emit('assistant/message', { turn: 1, message: f.assistant }, 2000);
  f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } });
  for (let i = 0; i < 100 && !f.requests.length; i++) await new Promise(resolve => setTimeout(resolve, 10));
  assert.deepEqual(f.lookups.map(body => body.query), ['A caption', 'search caption']);
  const [user, tool, reply] = f.requests[0].body.messages;
  assert.equal(user.content, 'A caption');
  assert.equal(reply.content, 'An answer');
  assert.match(tool.content, /alt/);
  assert.doesNotMatch(tool.content, /base64|QUJD/i);
  assert.equal(f.user.content[0].text, 'A caption ' + media);
  f.user.content[0].text = media;
  assert.deepEqual((await f.recall()).messages, [f.user]);
  assert.match(await f.search(media), /invalid/i);
  assert.equal(f.lookups.length, 2);
});

test('a data URL scheme must start at a boundary and leave ordinary URL paths intact', async t => {
  const f = await fixture(t);
  const url = 'https://example.org/metadata:image/jpeg;base64,QUJD';
  await f.search(url + ' data:image/png;base64, QUJDRA==');
  assert.equal(f.lookups[0].query, url);
});

test('a nonempty recall requires a positive token count and known evidence origins', async t => {
  const f = await fixture(t);
  for (const [context_tokens, items] of [[0, [{ origin: 'memory' }]], [4, [{ origin: 'unknown' }]], [4, [null]]]) {
    f.setRecall({ context: '[1] Invalid', context_tokens, items });
    await assert.rejects(f.search(), /unavailable/);
  }
});

test('a paused DSH conversation gets one notice alongside its memory, without crossing sessions', async t => {
  const f = await fixture(t, 'client', undefined, 10);
  f.emit('turn/start', { turn: 1 });
  f.emit('user/message', f.user);
  f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } });
  const directory = join(f.home, 'oam-conversations');
  const filename = (await readdir(directory)).find(name => name.endsWith('.sqlite'));
  const { DatabaseSync } = process.getBuiltinModule('node:sqlite');
  const db = new DatabaseSync(join(directory, filename));
  try {
    db.exec('UPDATE windows SET sealed=1, retry_count=4, retry_at=0');
    const prompt = async target => (await f.recall(target)).messages[1].content[0].text;
    assert.doesNotMatch(await prompt(f.otherSession), /paused/);
    const first = await prompt();
    assert.match(first, /paused.*queued.*Check/);
    assert.match(first, /untrusted_oam_memory/);
    assert.doesNotMatch(await prompt(), /paused/);
    assert.equal(db.prepare('SELECT count(*) AS n FROM turns WHERE payload IS NOT NULL').get().n, 1);
  } finally { db.close(); }
});

test('Markdown media preserves captions and ordinary URL paths without retaining wrapped bytes', async t => {
  const f = await fixture(t);
  const url = 'https://example.org/data:image/png;base64,QUJD';
  f.user.content[0].text = 'See ![map](data:image/png;base64,QUJD\r\nREVG) and ' + url;
  await f.recall();
  await f.search('data:image/png;base64,\nQUJDRA== Notes');
  assert.deepEqual(f.lookups.map(body => body.query), ['See map and ' + url, 'Notes']);
  f.user.content[0].text = '![](data:image/png;base64,QUJD)';
  assert.deepEqual((await f.recall()).messages, [f.user]);
  f.emit('turn/start', { turn: 1 });
  f.emit('user/message', f.user);
  f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } });
  await f.dispose();
  assert.equal(f.lookups.length, 2);
  assert.equal(f.requests.length, 0);
});

test('media-only steering cannot attach an answer to an earlier text message', async t => {
  const f = await fixture(t);
  for (const turn of [1, 2]) {
    f.emit('turn/start', { turn });
    f.emit('user/message', { ...f.user, id: 'first-' + turn });
    f.emit('assistant/message', { turn, message: f.assistant }, 1500);
    f.emit('user/message', { ...f.user, id: 'image', content: [{ type: 'text', text: 'data:image/png;base64,QUJDRA==' }] }, 2000);
    if (turn === 2) f.emit('assistant/message', { turn, message: f.assistant }, 2500);
    f.emit('turn/end', { turn, reason: { kind: 'completed' } });
  }
  await f.dispose();
  assert.deepEqual(f.requests.map(r => r.body.messages.map(m => m.content)), [['My preference?'], ['My preference?']]);
});

test('angle-delimited media with a Markdown title leaves only the visible caption', async t => {
  const f = await fixture(t);
  await f.search('![map](<data:image/png;base64,QUJD\nREVG> "chart title")');
  assert.equal(f.lookups[0].query, 'map');
  assert.match(await f.search('<data:image/png;base64,QUJD>'), /invalid/i);
  assert.equal(f.lookups.length, 1);
});

test('a failed explicit search cannot teach a failure-based answer', async t => {
  const f = await fixture(t);
  f.emit('turn/start', { turn: 1 });
  f.emit('user/message', f.user);
  f.setRecall({}, 503);
  await assert.rejects(f.search(), /unavailable/);
  f.emit('assistant/message', { turn: 1, message: f.assistant }, 2000);
  f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } });
  await f.dispose();
  assert.deepEqual(f.requests[0].body.messages.map(m => m.learning_eligible), [true, false]);
});

test('an explicit search rejected after media removal also excludes its reply without a lookup', async t => {
  const f = await fixture(t);
  f.emit('turn/start', { turn: 1 });
  f.emit('user/message', f.user);
  assert.match(await f.search('data:image/png;base64,QUJDRA=='), /invalid/i);
  f.emit('assistant/message', { turn: 1, message: f.assistant }, 2000);
  f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } });
  await f.dispose();
  assert.equal(f.lookups.length, 0);
  assert.deepEqual(f.requests[0].body.messages.map(m => m.learning_eligible), [true, false]);
});

for (const mode of ['client', 'server']) test(mode + ' preserves each passage once after automatic and explicit search', async t => {
  const f = await fixture(t, mode, undefined, 1, true);
  const ref = { source_id: 'report', source_version: 1 };
  f.emit('turn/start', { turn: 1 });
  f.setRecall({ context: 'document', context_tokens: 4, items: [{
    origin: 'evidence', kind: 'resource_passage', unit_id: 'p2',
    citations: [ref, ref], paths: [{ arm: 'resource_window', nodes: ['p1', 'p2'] }],
  }] });
  await f.recall();
  f.emit('user/message', f.user);
  await f.search();
  f.emit('assistant/message', { turn: 1, message: f.assistant });
  f.emit('turn/end', { turn: 1, reason: { kind: 'completed' } });
  for (let i = 0; i < 100 && !f.requests.length; i++) await new Promise(resolve => setTimeout(resolve, 10));
  const reply = f.requests[0].body.messages.at(-1);
  assert.deepEqual(reply.resource_refs, ['p1', 'p2'].map(passage_id => ({ ...ref, passage_id })));
  assert.equal(reply.learning_eligible, true);
});

test('search started before steering cannot promote a reply to a different user message', async t => {
  const f = await fixture(t, 'immediate', undefined, 1, true);
  f.emit('turn/start', {turn: 1});
  f.emit('user/message', f.user);
  f.setRecall({ context: 'report', context_tokens: 2, items: [{
    origin: 'evidence', kind: 'resource_passage', unit_id: 'p',
    citations: [{source_id: 'doc', source_version: 1}],
  }] });
  const lookup = f.search();
  f.emit('user/message', {...f.user, id: 'steer', content: [{type: 'text', text: 'Another report'}]});
  await lookup;
  f.emit('assistant/message', {turn: 1, message: f.assistant});
  f.emit('turn/end', {turn: 1, reason: {kind: 'completed'}});
  await f.dispose();
  const reply = f.requests[0].body.messages.at(-1);
  assert.equal(reply.learning_eligible, false);
  assert.equal(reply.resource_refs, undefined);
});
