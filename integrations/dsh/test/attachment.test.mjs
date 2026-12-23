import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {test} from 'node:test';
import {apply} from '../index.mjs';

const data = Buffer.from('A verified report.');
const file = { name: 'report.txt', bytes: data.length, attachmentId: 'sha256:' + createHash('sha256').update(data).digest('hex') };
const receipt = { operation_id: 'op', readiness: {accepted: true}, revision: 1, source_id: 'doc' };

async function capture(t, scenario) {
  let dispose, reads = 0;
  const uploads = [], pairs = [], warnings = [], hooks = {};
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    const request = new Request(url, init);
    if (url.pathname === '/v1/capabilities') return Response.json({
      features: { resource_backed_facts: scenario === 'legacy' ? 'true' : true },
      limits: { resource: { max_bytes: scenario === 'oversize' ? data.length - 1 : data.length } },
    });
    if (url.pathname === '/v1/users/lin/resources') {
      const body = await request.formData();
      uploads.push([request.headers.get('idempotency-key'), Buffer.from(await body.get('original').arrayBuffer())]);
      if (scenario === 'lost' && uploads.length === 1) throw new TypeError('transport');
      if (scenario === 'rejected') return Response.json({}, {status: 403});
      if (scenario === 'invalid') return Response.json({...receipt, revision: 0}, {status: 202});
    } else {
      assert.equal(url.pathname, '/v1/retain');
      pairs.push((await request.json()).messages);
    }
    return Response.json(receipt, {status: 202});
  });
  apply({
    on(name, fn) { hooks[name] = fn; }, effect(fn) { dispose = fn(); },
    logger: { warn(message) { warnings.push(message); } },
    inject(names, fn) {
      if (names.includes('attachments')) fn({ attachments: { async *readFileStream() {
        reads++;
        yield scenario === 'corrupt' ? Buffer.alloc(data.length) : data;
      } } });
    },
  }, {baseUrl: 'http://127.0.0.1:1', userId: 'lin', conversationBatching: {mode: 'immediate'}});
  const session = {header: {id: 'session'}};
  const emit = (type, data) => hooks['session/event'](session, {type, data, time: 123});
  for (const turn of [1, 2]) {
    emit('turn/start', {turn});
    const content = [{type: 'text', text: 'Summarize /private/report.txt'}];
    if (turn === 1) {
      content.push({type: 'file', attachment: file});
      if (scenario === 'duplicate') content.push({type: 'file', attachment: file});
    }
    emit('user/message', {role: scenario === 'spoof' && turn === 1 ? 'assistant' : 'user',
      source: {kind: 'user'}, id: 'user' + turn, content});
    emit('assistant/message', {turn, message: {role: 'assistant', content: [{type: 'text', text: 'OK'}]}});
    emit('turn/end', {turn, reason: {kind: 'completed'}});
  }
  await dispose();
  assert.equal(pairs.at(-1)[1].learning_eligible, true);
  assert.equal(pairs.at(-1)[1].resource_refs, undefined);
  return {reads, uploads, pairs, warnings};
}

for (const scenario of ['lost', 'duplicate', 'legacy', 'oversize', 'corrupt', 'spoof', 'rejected', 'invalid']) {
  test('attachment admission and next turn after ' + scenario, async t => {
    const {reads, uploads, pairs, warnings} = await capture(t, scenario);
    assert.equal(reads, ['legacy', 'oversize', 'spoof'].includes(scenario) ? 0 : 1);
    assert.equal(uploads.length, scenario === 'lost' ? 2 : ['duplicate', 'rejected', 'invalid'].includes(scenario) ? 1 : 0);
    if (scenario === 'spoof') return;
    const [user, reply] = pairs[0];
    assert.equal(user.learning_eligible, true);
    if (['lost', 'duplicate'].includes(scenario)) {
      assert.deepEqual(reply.resource_refs, [{source_id: 'doc', source_version: 1}]);
      assert.deepEqual(uploads[0][1], data);
      if (scenario === 'lost') assert.deepEqual(uploads[0], uploads[1]);
    } else {
      assert.equal(reply.learning_eligible, false);
      assert.equal(reply.resource_refs, undefined);
      assert.match(warnings.join(' '), /attachment delivery failed/);
      assert.doesNotMatch(warnings.join(' '), /report/);
    }
  });
}
