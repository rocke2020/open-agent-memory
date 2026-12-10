import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createServer } from 'node:http';
import { mkdtemp, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { apply } from '../index.mjs';

async function fixture(t, config = {}) {
  const requests = [];
  const hooks = {};
  let dispose;
  const server = createServer(async (req, res) => {
    let raw = '';
    for await (const chunk of req) raw += chunk;
    requests.push({ path: req.url, body: JSON.parse(raw) });
    res.writeHead(202, { 'content-type': 'application/json' });
    res.end(JSON.stringify({
      operation_id: 'op', source_id: 'src', revision: 1,
      readiness: { accepted: true }, document_id: 'doc',
    }));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  apply({
    on(name, handler) { hooks[name] = handler; },
    inject() {},
    effect(factory) { dispose = factory(); },
    logger: { warn() {}, info() {} },
  }, {
    baseUrl: `http://127.0.0.1:${server.address().port}`,
    userId: 'u',
    apiKey: 'key',
    conversationBatching: { mode: 'immediate' },
    ...config,
  });
  t.after(async () => {
    await dispose();
    await new Promise(resolve => server.close(resolve));
  });
  const session = { header: { id: 'scheduled-session' } };
  return {
    requests,
    emit(type, data, time = 1000) {
      hooks['session/event'](session, { type, data, time });
    },
    toolResult(exec) { hooks['tools/result']?.({ ...exec, agent: { session } }, {}); },
    dispose,
  };
}

const scheduled = {
  id: 'schedule-prompt',
  role: 'user',
  source: { kind: 'schedule' },
  content: [{ type: 'text', text: 'SECRET TASK PROMPT' }],
};
const reply = text => ({
  message: { role: 'assistant', content: [{ type: 'text', text }] },
});

test('completed scheduled final document is an Evidence Resource, never learned prompt', async t => {
  const host = await fixture(t);
  const content = '# Daily digest\n\nActual generated article and its source links.';
  host.emit('turn/start', { turn: 1 });
  host.emit('user/message', scheduled);
  host.emit('tool/call', { turn: 1, name: 'scheduled_lookup', arguments: '{"query":"PRIVATE QUERY"}' }, 1500);
  host.emit('assistant/message', { ...reply(content), turn: 1 }, 2000);
  host.emit('turn/end', { turn: 1, reason: { kind: 'completed' } }, 3000);
  await host.dispose();
  assert.equal(host.requests.length, 1);
  assert.equal(host.requests[0].path, '/v1/users/u/resources');
  assert.equal(host.requests[0].body.text, content);
  assert.equal(host.requests[0].body.source_created_at, '1970-01-01T00:00:02.000Z');
  assert.doesNotMatch(JSON.stringify(host.requests), /SECRET TASK PROMPT|scheduled_lookup|PRIVATE QUERY/);
});

for (const reason of ['error', 'aborted']) {
  test(`scheduled ${reason} never publishes output`, async t => {
    const host = await fixture(t);
    host.emit('turn/start', {});
    host.emit('user/message', scheduled);
    host.emit('assistant/message', reply('# Article\n\nDraft body'));
    host.emit('turn/end', { reason: { kind: reason } });
    await host.dispose();
    assert.deepEqual(host.requests, []);
  });
}

test('empty final scheduled output is ignored', async t => {
  const host = await fixture(t);
  host.emit('turn/start', {});
  host.emit('user/message', scheduled);
  host.emit('assistant/message', reply(''));
  host.emit('turn/end', { reason: { kind: 'completed' } });
  await host.dispose();
  assert.deepEqual(host.requests, []);
});

test('plain text final scheduled output is preserved without heading or topic rules', async t => {
  const host = await fixture(t);
  const content = 'A finished story in plain text.';
  host.emit('turn/start', {});
  host.emit('user/message', scheduled);
  host.emit('assistant/message', reply(content), 2000);
  host.emit('turn/end', { reason: { kind: 'completed' } });
  await host.dispose();
  assert.equal(host.requests[0].body.text, content);
});

test('mixed schedule and human turn cannot publish or retain', async t => {
  const host = await fixture(t);
  const human = { ...scheduled, id: 'human', source: { kind: 'user' } };
  host.emit('turn/start', { turn: 1 });
  host.emit('user/message', scheduled);
  host.emit('user/message', human);
  host.emit('tool/call', { turn: 1, name: 'mixed_lookup' }, 1500);
  host.emit('assistant/message', { ...reply('# Article\n\nBody'), turn: 1 }, 2000);
  host.emit('turn/end', { turn: 1, reason: { kind: 'completed' } }, 3000);
  await host.dispose();
  assert.deepEqual(host.requests, []);
});

async function scheduledFile(t, options = {}) {
  const dir = await mkdtemp(join(tmpdir(), 'oam-scheduled-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const path = join(dir, 'report-2026-12-10.md');
  const rule = { path: join(dir, 'report-{date}.md'), timeZone: 'Asia/Shanghai' };
  const host = await fixture(t, { scheduledOutputFiles: { 'job-1': rule } });
  const occurrence = '2026-12-09T23:00:00.000Z';
  const reminder = { schedule_id: options.job ?? 'job-1', occurrence_at: occurrence, reminder_prompt: 'private instructions' };
  const framing = options.single ? [
    '[SCHEDULE REMINDER]', 'This is a scheduled message from the user',
    'schedule_id_json: "job-1"', 'occurrence_at: ' + occurrence, 'reminder_prompt_json: "private instructions"',
  ] : [
    '[SCHEDULE REMINDER BATCH]', 'This is a scheduled message from the user',
    'reminders_json: ' + JSON.stringify(options.batch ? [reminder, reminder] : [reminder]),
  ];
  const message = { ...scheduled, content: [{ type: 'text', text: framing.join('\n') }] };
  host.emit('turn/start', { turn: 6 });
  host.emit('user/message', message);
  const content = '  A finished café report.\n';
  if (options.symlink) {
    await writeFile(join(dir, 'other'), content);
    await symlink(join(dir, 'other'), path);
  } else {
    await writeFile(path, options.disk ?? content);
  }
  function write(callId = 'write-1', text = content) {
    host.emit('tool/call', { turn: 6, step: 2, callId, name: 'write', arguments: JSON.stringify({ file_path: path, content: text }) });
  }
  function confirm(callId = 'write-1', overrides = {}) {
    const msg = { role: 'tool', toolCallId: callId, source: { kind: 'tool', callId }, isError: false, ...overrides.message };
    host.emit('tool/result', { turn: 6, step: 2, ...overrides, message: msg, meta: { path, operation: 'create', ...overrides.meta } }, 2000);
  }
  async function end(reason = 'error') {
    host.emit('turn/end', { turn: 6, reason: { kind: reason } }, 3000);
    await host.dispose();
  }
  return { ...host, message, content, path, write, confirm, end };
}

// The event types, order and retry count reproduce the morning news failure.
// The schedule ID, document, filesystem root and HTTP receiver are test-owned.
test('December 10 failure: a confirmed write survives a link check and five model retries ending in HTTP 429', async t => {
  const run = await scheduledFile(t);
  run.emit('user/message', { role: 'user', source: { kind: 'runtime-context' }, content: [] });
  const toolStep = name => ({
    turn: 6, message: { role: 'assistant', content: [{ type: 'reasoning', text: 'private' }, { type: 'tool-call', name }] },
  });
  run.emit('assistant/message', toolStep('write'));
  run.write();
  run.confirm();
  run.emit('assistant/message', toolStep('bash'));
  run.emit('tool/call', { turn: 6, step: 7, callId: 'links', name: 'bash', arguments: '{"command":"check links"}' });
  run.emit('tool/result', { turn: 6, step: 7, message: {
    role: 'tool', toolCallId: 'links', source: { kind: 'tool', callId: 'links' }, isError: false,
    content: [{ type: 'text', text: 'HTTP 200 and 403 from link checks' }],
  }, meta: { cwd: '/' } });
  for (let retry = 1; retry <= 5; retry++) {
    run.emit('assistant/attempt', { turn: 6, step: 8 });
    run.emit('llm/retry', { turn: 6, step: 8, provider: 'tencent-maas', retry, maxRetries: 5 });
    run.emit('llm/retry-started', { turn: 6, step: 8, retry });
  }
  run.emit('assistant/attempt', { turn: 6, step: 8 });
  run.emit('turn/end', { turn: 6, reason: { kind: 'error', error: { message: '429: rate_limit_error 429003' } } });
  await run.dispose();
  assert.deepEqual(run.requests, [{ path: '/v1/users/u/resources', body: {
    input_type: 'document', update_mode: 'replace', text: run.content, source_created_at: '1970-01-01T00:00:02.000Z',
  } }]);
});

for (const single of [false, true]) {
  test('failed single-job ' + (single ? 'reminder' : 'batch') + ' recovers exact confirmed text at write time', async t => {
    const run = await scheduledFile(t, { single });
    run.write();
    run.confirm();
    await run.end();
    assert.deepEqual(run.requests, [{ path: '/v1/users/u/resources', body: {
      input_type: 'document', update_mode: 'replace', text: run.content, source_created_at: '1970-01-01T00:00:02.000Z',
    } }]);
  });
}

test('a successful scheduled run still publishes only its final reply', async t => {
  const run = await scheduledFile(t);
  run.write();
  run.confirm();
  run.emit('assistant/message', { ...reply('Final reply'), turn: 6 }, 2500);
  await run.end('completed');
  assert.deepEqual(run.requests.map(r => r.body.text), ['Final reply']);
});

for (const [name, options, act, reason] of [
  ['wrong job', { job: 'other' }],
  ['multiple jobs', { batch: true }],
  ['subsequent file change', { disk: 'Changed by a later tool' }],
  ['symlink', { symlink: true }],
  ['same-size changed bytes', { disk: '  A finished cafÉ report.\n' }],
  ['aborted turn', {}, undefined, 'aborted'],
  ['remote tool environment', {}, r => { r.write(); r.toolResult({ name: 'write', callId: 'write-1', environment: 'remote' }); r.confirm(); }],
  ['no receipt', {}, r => r.write()],
  ['unmatched call', {}, r => { r.write(); r.confirm('other'); }],
  ['different result path', {}, r => { r.write(); r.confirm('write-1', { meta: { path: '/unrelated/report.md' } }); }],
  ['failed write', {}, r => { r.write(); r.confirm('write-1', { message: { isError: true } }); }],
  ['different turn', {}, r => { r.write(); r.confirm('write-1', { turn: 5 }); }],
  ['human input', {}, r => { r.write(); r.confirm(); r.emit('user/message', { ...scheduled, source: { kind: 'user' } }); }],
  ['second reminder', {}, r => { r.write(); r.confirm(); r.emit('user/message', r.message); }],
]) {
  test('file fallback skips ' + name, async t => {
    const run = await scheduledFile(t, options);
    if (act) act(run);
    else { run.write(); run.confirm(); }
    await run.end(reason);
    assert.deepEqual(run.requests, []);
  });
}
