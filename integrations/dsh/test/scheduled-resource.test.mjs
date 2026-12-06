import test from 'node:test';
import assert from 'node:assert/strict';
import { publishScheduledResource } from '../scheduled-resource.mjs';

const output = {
  userId: 'my/user', key: 'scheduled-123', text: 'Today’s full report.', createdAt: '2026-12-06T10:09:00.000Z',
};
const receipt = { operation_id: 'op_1', source_id: 'res_1', revision: 1, readiness: { accepted: true } };

test('publishes just the timestamped document and accepts a confirmed Resource receipt', async () => {
  const request = async (path, body, key) => {
    assert.equal(path, '/v1/users/my%2Fuser/resources');
    assert.equal(key, 'scheduled-123');
    assert.deepEqual(body, { input_type: 'document', update_mode: 'replace', source_created_at: output.createdAt, text: output.text });
    return receipt;
  };
  assert.deepEqual(await publishScheduledResource({ ...output, request }), receipt);
});

test('uses a stable client document ID for a server that requires it', async () => {
  const request = async (_path, body, key) => {
    if (!body.document_id) throw Object.assign(new Error('HTTP 422'), { status: 422 });
    assert.equal(body.document_id, key);
    return receipt;
  };
  assert.deepEqual(await publishScheduledResource({ ...output, request }), receipt);
});

test('rejected authorization, ambiguous failures and unaccepted receipts never trigger an alternate write', async () => {
  for (const outcome of [new Error('HTTP 403'), new Error('timeout'), { ...receipt, readiness: { accepted: false } }]) {
    let calls = 0;
    const request = async () => { calls++; if (outcome instanceof Error) throw outcome; return outcome; };
    await assert.rejects(publishScheduledResource({ ...output, request }));
    assert.equal(calls, 1);
  }
});
