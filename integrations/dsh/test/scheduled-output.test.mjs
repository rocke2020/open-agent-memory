import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createServer } from 'node:http';
import { apply } from '../index.mjs';

async function fixture(t) {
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
