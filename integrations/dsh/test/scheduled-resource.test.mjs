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

test('a rejected image upload preserves the report and key only on definitive rejection', async () => {
  const images = new Map([['cover.png', Buffer.from('broken')]]);
  for (const status of [400, 413, 415, 422, 401, 403, 409, 500, undefined]) {
    const calls = [], warnings = [];
    const request = async (_path, body, key) => {
      calls.push({ body, key });
      if (calls.length === 1) throw Object.assign(new Error('upload failed'), { status });
      return receipt;
    };
    const result = publishScheduledResource({ ...output, filename: 'summary.md', images, request, warn: m => warnings.push(m) });
    if ([400, 413, 415, 422].includes(status)) {
      assert.deepEqual(await result, receipt);
      assert.equal(JSON.parse(calls[0].body.get('metadata')).title, 'summary.md');
      assert.equal(calls[1].body.title, 'summary.md');
      assert.equal(calls[1].body.text, output.text);
      assert.equal(calls[1].key, output.key);
      assert.equal(calls.length, 2);
      assert.equal(warnings.length, 1);
    } else {
      await assert.rejects(result);
      assert.equal(calls.length, 1);
      assert.equal(warnings.length, 0);
    }
    assert.ok(calls[0].body instanceof FormData);
  }
});
