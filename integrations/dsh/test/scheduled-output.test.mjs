import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createServer } from 'node:http';
import { link, mkdir, mkdtemp, realpath, rm, symlink, utimes, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { apply } from '../index.mjs';

async function fixture(t, config = {}) {
  const requests = [];
  const keys = [];
  const hooks = {};
  let dispose;
  const server = createServer(async (req, res) => {
    if (req.url.endsWith('/retrieval-settings')) return res.end('{}');
    const response = new Response(req, { headers: req.headers });
    const body = req.headers['content-type'].startsWith('multipart/') ? await response.formData() : await response.json();
    requests.push({ path: req.url, body });
    if (req.url === '/v1/recall') return res.end(JSON.stringify({ context: '', context_tokens: 0, items: [] }));
    keys.push(req.headers['idempotency-key']);
    res.writeHead(202, { 'content-type': 'application/json' });
    res.end(JSON.stringify({
      operation_id: 'op', source_id: 'src', revision: 1,
      readiness: { accepted: true }, document_id: 'doc',
    }));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(async () => {
    await dispose?.();
    await new Promise(resolve => server.close(resolve));
  });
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
  const session = { header: { id: 'scheduled-session' } };
  return {
    requests,
    keys,
    preStep(messages) {
      const decision = { kind: 'enter', messages };
      return hooks['agent/pre-step']({
        agent: { session }, messages, turn: 6, step: 1, signal: new AbortController().signal,
        modelSelection: { provider: 'test', model: 'test' },
      }, async () => decision);
    },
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
  const dir = await realpath(await mkdtemp(join(tmpdir(), 'oam-scheduled-')));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const path = join(dir, 'report-2026-12-10.md');
  const rule = { path: join(dir, 'report-{date}.md'), timeZone: 'Asia/Shanghai' };
  const host = await fixture(t, options.native ? {} : { scheduledOutputFiles: { 'job-1': rule } });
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
  if (options.emitReminder !== false) host.emit('user/message', message);
  const content = '  A finished café report.\n';
  if (options.symlink) {
    await writeFile(join(dir, 'other'), content);
    await symlink(join(dir, 'other'), path);
  } else {
    await writeFile(path, options.disk ?? content);
  }
  function write(callId = 'write-1', text = content, target = path) {
    host.emit('tool/call', { turn: 6, step: 2, callId, name: 'write', arguments: JSON.stringify({ file_path: target, content: text }) });
  }
  function confirm(callId = 'write-1', overrides = {}) {
    const msg = { role: 'tool', toolCallId: callId, source: { kind: 'tool', callId }, isError: false, ...overrides.message };
    host.emit('tool/result', { turn: 6, step: 2, ...overrides, message: msg, meta: { path, operation: 'create', ...overrides.meta } }, 2000);
  }
  async function end(reason = 'error') {
    host.emit('turn/end', { turn: 6, reason: { kind: reason } }, 3000);
    await host.dispose();
  }
  function present(paths = [path], turn = 6) {
    host.emit('deliverables/presented', { turn, callId: 'present-1', files: paths.map(path => ({ path })) }, 2500);
  }
  return { ...host, message, content, path, write, confirm, present, end };
}

test('scheduled pre-step supplies presentation guidance without recalling the schedule prompt', async t => {
  const run = await scheduledFile(t, { native: true, emitReminder: false });
  const notice = { ...scheduled, content: [{ type: 'text', text: '[SCHEDULE CHANGE]\nThe task was renamed.' }] };
  for (const messages of [[run.message], [notice, run.message]]) {
    const decision = await run.preStep(messages);
    assert.ok(decision.messages.some(message => !messages.includes(message) &&
      message.content.some(block => /\bpresent\b/i.test(block.text) && /\bfiles?\b/i.test(block.text))));
  }
  assert.deepEqual(run.requests, []);

  const human = { ...scheduled, source: { kind: 'user' } };
  assert.deepEqual((await run.preStep([human])).messages, [human]);
  assert.deepEqual(run.requests.map(request => request.path), ['/v1/recall']);
});

for (const single of [false, true]) {
  test('default capture recovers a native presented file for a single-job ' + (single ? 'reminder' : 'batch'), async t => {
    const run = await scheduledFile(t, { native: true, single });
    run.write();
    run.confirm();
    run.present();
    await run.end();
    assert.deepEqual(run.requests, [{ path: '/v1/users/u/resources', body: {
      input_type: 'document', update_mode: 'replace', text: run.content, title: 'report-2026-12-10.md', source_created_at: '1970-01-01T00:00:02.000Z',
    } }]);
  });
}

test('default capture uses distinct Resource identities for two files written at the same time', async t => {
  const run = await scheduledFile(t, { native: true });
  const other = run.path + '.txt';
  const text = '# Plain text, not Markdown.\n';
  await writeFile(other, text);
  run.write();
  run.confirm();
  run.write('write-2', text, other);
  run.confirm('write-2', { meta: { path: other } });
  run.present([run.path, other, other]);
  await run.end();
  assert.deepEqual(run.requests.map(request => request.body.text).sort(), [run.content, text].sort());
  assert.deepEqual(run.requests.map(r => r.body.title).sort(), ['report-2026-12-10.md', 'report-2026-12-10.md.txt']);
  assert.ok(run.keys.every(key => typeof key === 'string' && key.length > 0));
  assert.equal(new Set(run.keys).size, 2);
});

function confirmWrite(run) {
  run.write();
  run.confirm();
}

test('a remote write to the same absolute path preserves the already presented local deliverable', async t => {
  const run = await scheduledFile(t, { native: true });
  confirmWrite(run);
  run.present();
  run.write('remote-write', 'Remote filesystem bytes only.\n');
  run.toolResult({ name: 'write', callId: 'remote-write', environment: { id: 'remote' } });
  run.confirm('remote-write', { meta: { operation: 'update' } });
  await run.end();
  assert.deepEqual(run.requests.map(request => request.body.text), [run.content]);
});

test('configured recovery and repeated native presentation share one Resource identity', async t => {
  const run = await scheduledFile(t);
  for (let replay = 0; replay < 2; replay++) {
    if (replay === 1) {
      run.emit('turn/start', { turn: 6 });
      run.emit('user/message', run.message);
    }
    confirmWrite(run);
    run.present();
    run.present();
    run.emit('turn/end', { turn: 6, reason: { kind: 'error' } }, 3000);
  }
  await run.dispose();
  assert.deepEqual(run.requests.map(request => request.body.text), [run.content, run.content]);
  assert.equal(typeof run.keys[0], 'string');
  assert.equal(run.keys[0], run.keys[1]);
});

for (const [name, arrange, options] of [
  ['a write with no presentation', confirmWrite],
  ['presentation without a write', run => run.present()],
  ['presentation before the write', run => { run.present(); confirmWrite(run); }],
  ['presentation in a different turn', run => { confirmWrite(run); run.present([run.path], 5); }],
  ['a write in a different turn', run => {
    run.write();
    run.confirm('write-1', { turn: 5 });
    run.present();
  }],
  ['an aborted turn', run => { confirmWrite(run); run.present(); }, { reason: 'aborted' }],
  ['mixed human input', run => {
    confirmWrite(run);
    run.present();
    run.emit('user/message', { ...scheduled, source: { kind: 'user' } });
  }],
  ['a remote write', run => {
    run.write();
    run.toolResult({ name: 'write', callId: 'write-1', environment: { id: 'remote' } });
    run.confirm();
    run.present();
  }],
  ['changed bytes', async run => {
    confirmWrite(run);
    run.present();
    await writeFile(run.path, 'Different contents.\n');
  }],
  ['a rewrite after presentation without re-presenting', async run => {
    confirmWrite(run);
    run.present();
    const replacement = 'A later unpublished revision.\n';
    await writeFile(run.path, replacement);
    run.write('write-2', replacement);
    run.confirm('write-2');
  }],
  ['a multi-job batch', run => { confirmWrite(run); run.present(); }, { batch: true }],
]) {
  test('default capture skips ' + name, async t => {
    const run = await scheduledFile(t, { ...options, native: true });
    await arrange(run);
    await run.end(options?.reason);
    assert.deepEqual(run.requests, []);
  });
}

test('a native presentation saves the document once and leaves the receipt in DSH', async t => {
  const run = await scheduledFile(t, { native: true });
  run.write();
  run.confirm();
  run.present();
  run.emit('assistant/message', { ...reply('Final reply'), turn: 6 }, 2750);
  await run.end('completed');
  assert.deepEqual(run.requests.map(request => request.body.text), [run.content]);
});

for (const mode of ['plain', 'linked', 'read then plain', 'read then linked']) {
  test('a presented reference cannot hide the output: ' + mode, async t => {
    const run = await scheduledFile(t, { native: true });
    const reference = run.path + '.txt';
    await writeFile(reference, 'Previously saved notes');
    confirmWrite(run);
    const time = Date.now() + 100;
    if (mode.startsWith('read')) {
      run.emit('tool/call', { turn: 6, step: 3, name: 'bash', callId: 'ref',
        arguments: JSON.stringify({ command: 'cat "' + reference + '"' }) }, time);
      run.emit('tool/result', { turn: 6, step: 3, message: { role: 'tool', isError: false,
        toolCallId: 'ref', source: { kind: 'tool', callId: 'ref' } } }, time + 1);
    }
    run.emit('deliverables/presented', { turn: 6, files: [{ path: reference }] }, time + 2);
    const linked = mode.endsWith('linked');
    const content = linked ? '[Report](' + run.path + ')' : 'Complete story in this reply.';
    run.emit('assistant/message', { ...reply(content), turn: 6 }, time + 3);
    run.emit('turn/end', { turn: 6, reason: { kind: 'completed' } }, time + 4);
    await run.dispose();
    assert.deepEqual(run.requests.map(r => r.body.text), [linked ? run.content : content]);
  });
}

// The event types, order and retry count reproduce the morning news failure.
// The schedule ID, document, filesystem root and HTTP receiver are test-owned.
test('December 10 failure: a confirmed write survives a link check and five model retries ending in HTTP 429', async t => {
  const run = await scheduledFile(t, { native: true });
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
    run.emit('llm/retry', { turn: 6, step: 8, retry, maxRetries: 5, failure: { code: 'RATE_LIMIT' } });
    run.emit('llm/retry-started', { turn: 6, step: 8, retry });
  }
  run.emit('assistant/attempt', { turn: 6, step: 8 });
  run.emit('turn/end', { turn: 6, reason: { kind: 'error', error: { code: 'RATE_LIMIT' } } });
  await run.dispose();
  assert.deepEqual(run.requests, [{ path: '/v1/users/u/resources', body: {
    input_type: 'document', update_mode: 'replace', text: run.content, title: 'report-2026-12-10.md', source_created_at: '1970-01-01T00:00:02.000Z',
  } }]);
});

for (const single of [false, true]) {
  test('failed single-job ' + (single ? 'reminder' : 'batch') + ' recovers exact confirmed text at write time', async t => {
    const run = await scheduledFile(t, { single });
    run.write();
    run.confirm();
    await run.end();
    assert.deepEqual(run.requests, [{ path: '/v1/users/u/resources', body: {
      input_type: 'document', update_mode: 'replace', text: run.content, title: 'report-2026-12-10.md', source_created_at: '1970-01-01T00:00:02.000Z',
    } }]);
  });
}

test('an unmarked new document is the output of a successful job without any path rule', async t => {
  const run = await scheduledFile(t, { native: true });
  confirmWrite(run);
  run.emit('assistant/message', { ...reply('Published.'), turn: 6 }, 2500);
  await run.end('completed');
  assert.deepEqual(run.requests.map(r => r.body.text), [run.content]);
});

test('an automatic document selection keeps the final full rewrite in the creating turn', async t => {
  const run = await scheduledFile(t, { native: true });
  run.write('first', 'Earlier text');
  run.confirm('first');
  run.write('second');
  run.confirm('second', { meta: { operation: 'update' } });
  run.emit('assistant/message', { ...reply('Published.'), turn: 6 }, 2500);
  await run.end('completed');
  assert.deepEqual(run.requests.map(r => r.body.text), [run.content]);
});

test('a separate patched document prevents guessing a sole native write', async t => {
  const run = await scheduledFile(t, { native: true });
  confirmWrite(run);
  run.emit('tool/call', { turn: 6, step: 3, callId: 'patch', name: 'apply_patch', arguments: '{}' }, 2100);
  run.emit('tool/result', { turn: 6, step: 3, message: { role: 'tool', isError: false,
    toolCallId: 'patch', source: { kind: 'tool', callId: 'patch' } },
    meta: { stopped: false, diffs: [{ path: run.path + '.txt' }] } }, 2200);
  run.emit('assistant/message', { ...reply('Final report'), turn: 6 }, 2500);
  await run.end('completed');
  assert.deepEqual(run.requests.map(r => r.body.text), ['Final report']);
});

const exhausted = { turn: 6, step: 3, retry: 3, maxRetries: 3, failure: { code: 'RATE_LIMIT' } };

test('an interrupted model can leave a single verified new document after exhausting retries', async t => {
  const run = await scheduledFile(t, { native: true });
  confirmWrite(run);
  run.emit('llm/retry', exhausted, 2200);
  run.emit('turn/end', { turn: 6, reason: { kind: 'error', error: { code: 'RATE_LIMIT' } } }, 3000);
  await run.dispose();
  assert.deepEqual(run.requests.map(r => [r.body.text, r.body.source_created_at]),
    [[run.content, '1970-01-01T00:00:02.000Z']]);
});

for (const [name, act, retry = exhausted] of [
  ['older file update', r => { r.write(); r.confirm('write-1', { meta: { operation: 'update' } }); }],
  ['a rewrite after presentation without re-presenting', r => {
    r.write('earlier', 'Previous finished version');
    r.confirm('earlier');
    r.present();
    r.write('rewrite');
    r.confirm('rewrite', { meta: { operation: 'update' } });
  }],
  ['ambiguous documents', r => {
    confirmWrite(r);
    r.write('second', 'Other', r.path + '.txt');
    r.confirm('second', { meta: { path: r.path + '.txt' } });
  }],
  ['incomplete retries', confirmWrite, { ...exhausted, retry: 1 }],
  ['another provider failure', confirmWrite, { ...exhausted, failure: { code: 'INVALID_REQUEST' } }],
  ['retries before a successful step', confirmWrite, { ...exhausted, step: 2 }],
]) {
  test('rate limit skips ' + name, async t => {
    const run = await scheduledFile(t, { native: true });
    act(run);
    run.emit('llm/retry', retry, 2200);
    run.emit('step/end', { turn: 6, step: 3 }, 2500);
    run.emit('turn/end', { turn: 6, reason: { kind: 'error', error: { code: 'RATE_LIMIT' } } }, 3000);
    await run.dispose();
    assert.deepEqual(run.requests, []);
  });
}

async function shellDocument(t, options = {}) {
  const run = await scheduledFile(t, { native: true, single: true });
  const path = join(dirname(run.path), 'New report.md');
  const start = Date.now() - 100;
  const command = options.command ?? (options.variable
    ? 'cd "' + dirname(dirname(path)) + '" && stem="New report" && generate "' + basename(dirname(path)) + '/$stem.md"'
    : 'generate "' + path + '"');
  run.emit('tool/call', { turn: 6, step: 3, name: 'bash', callId: 'local', arguments: JSON.stringify({ command }) }, start);
  await writeFile(path, run.content);
  if (options.remote) run.toolResult({ name: 'bash', callId: 'local', host: { id: 'remote' } });
  const time = Date.now() + 100;
  const message = { role: 'tool', isError: !!options.failed, toolCallId: 'local', source: { kind: 'tool', callId: 'local' } };
  run.emit('tool/result', { turn: 6, step: 3, message, meta: { cwd: dirname(path) } }, time);
  if (options.variable) {
    run.emit('tool/call', { turn: 6, step: 4, name: 'bash', callId: 'verify',
      arguments: JSON.stringify({ command: 'check "' + path + '"' }) }, time + 1);
    run.emit('tool/result', { turn: 6, step: 4, message: { role: 'tool', isError: false,
      toolCallId: 'verify', source: { kind: 'tool', callId: 'verify' } }, meta: { cwd: dirname(path) } }, time + 1);
  }
  async function finish({ present = true, text = 'Done.' } = {}) {
    if (present) run.emit('deliverables/presented', { turn: 6, files: [{ path }, { path: path + '.jpg' }, { path }] }, time + 1);
    run.emit('assistant/message', { ...reply(text), turn: 6 }, time + 2);
    run.emit('turn/end', { turn: 6, reason: { kind: 'completed' } }, time + 3);
    await run.dispose();
    return run.requests.map(r => r.body.text);
  }
  return { ...run, path, finish };
}

test('a presented shell document wins over its receipt and excludes an illustration', async t => {
  const run = await shellDocument(t);
  assert.deepEqual(await run.finish(), [run.content]);
});

test('a final link can identify a document independently confirmed by a local call', async t => {
  const run = await shellDocument(t);
  assert.deepEqual(await run.finish({ present: false, text: '[Read this](<' + run.path + '>)' }), [run.content]);
});

test('a shell can build a nested filename from a variable and later verify the exact path', async t => {
  const run = await shellDocument(t, { variable: true });
  assert.deepEqual(await run.finish({ present: false, text: '[Read](<' + run.path + '>)' }), [run.content]);
});

for (const [name, options] of [
  ['remote command', { remote: true }],
  ['failed command', { failed: true }],
  ['unrelated command', { command: 'generate "/another/folder/New report.md"' }],
]) {
  test(name + ' cannot authorize a local file or promote an unrelated write', async t => {
    const run = await shellDocument(t, options);
    confirmWrite(run);
    const text = '[Reference](<' + run.path + '>)';
    assert.deepEqual(await run.finish({ present: false, text }), [text]);
  });
}

for (const [name, change] of [
  ['hardlink', path => link(path, path + '.alias')],
  ['symlink', async path => {
    await writeFile(path + '.source', 'private');
    await rm(path);
    await symlink(path + '.source', path);
  }],
  ['non-text file', path => writeFile(path, Buffer.from([255]))],
  ['blank file', path => writeFile(path, ' ')],
]) {
  test('a presented ' + name + ' cannot promote a different scratch document', async t => {
    const run = await shellDocument(t);
    confirmWrite(run);
    await change(run.path);
    assert.deepEqual(await run.finish(), []);
  });
}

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

test('scheduled Markdown attaches existing relative images without bash activity', async t => {
  const text = '# Report\n![First](./图.png)\n![Again](图.png)\n![Next](pics/two%20cats(1).png)\n' +
    '![Link](link.png) ![Hard](alias.png) ![Hidden](pics/../hidden.png) ![Bad](secret.png)\n' +
    '![Remote](https://example.com/remote.png)\n```\n![Code](example.png)\n```';
  const run = await scheduledFile(t, { native: true, disk: text });
  const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jMioAAAAASUVORK5CYII=', 'base64');
  const dir = dirname(run.path);
  await mkdir(join(dir, 'pics'));
  for (const name of ['图.png', 'pics/two cats(1).png', 'hidden.png', 'example.png', 'unreferenced.png']) {
    await writeFile(join(dir, name), png);
  }
  await utimes(join(dir, '图.png'), 1, 1);
  await symlink(join(dir, '图.png'), join(dir, 'link.png'));
  await link(join(dir, 'unreferenced.png'), join(dir, 'alias.png'));
  await writeFile(join(dir, 'secret.png'), 'not an image');
  run.write('write-1', text);
  run.confirm();
  run.present();
  await run.end('completed');
  assert.equal(run.requests.length, 1);
  const { body } = run.requests[0];
  assert.ok(body instanceof FormData);
  assert.equal(JSON.parse(body.get('metadata')).title, 'Report');
  assert.equal(body.get('original').name, 'report-2026-12-10.md');
  assert.equal(await body.get('original').text(), text);
  assert.deepEqual(body.getAll('image').map(file => file.name), ['./图.png', './pics/two cats(1).png']);
  assert.deepEqual(Buffer.from(await body.get('image').arrayBuffer()), png);
  assert.equal(JSON.parse(body.get('metadata')).input_type, 'document');
});

for (const [scenario, text, title] of [
  ['first H1 outside code', '~~~sh\n# comment\n~~~\n## Part\n  # 小小的灯 ###\r\n# Another', '小小的灯'],
  ['fence in a list', '- ```sh\n  # shell comment\n  ```\n\n# Actual report', 'Actual report'],
  ['numbered list fence', '10. ~~~sh\n    # comment\n    ~~~\n\n# Report', 'Report'],
  ['hidden comment', '<!--\n# Draft\n-->\n\n# Report', 'Report'],
  ['front matter', '---\ntitle: draft\n# metadata comment\n---\n# Visible report', 'Visible report'],
  ['opening rule', '---\n# Visible report', 'Visible report'],
  ['multiline underlined H1', 'Introduction\n\nQuarterly\nOperations Report\n===\n', 'Quarterly Operations Report'],
  ['underlined H1', 'A fine day\n===\nBody', 'A fine day'],
  ['list before H1', '1. Item\n===\n\n# Actual title', 'Actual title'],
  ['empty H1', '#   \nBody', 'report-2026-12-10.md'],
  ['no H1', '## Part\n#tag\n    # Code', 'report-2026-12-10.md'],
  ['long H1', '# ' + '🌟'.repeat(257), '🌟'.repeat(256)],
]) {
  test('scheduled Markdown without images uses the correct title for ' + scenario, async t => {
    const run = await scheduledFile(t, { native: true, disk: text });
    run.write('write-1', text);
    run.confirm();
    run.present();
    await run.end('completed');
    assert.equal(run.requests[0].body.title, title);
    assert.equal(run.requests[0].body.text, text);
  });
}
