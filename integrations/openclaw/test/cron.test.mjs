import test from 'node:test';
import assert from 'node:assert/strict';
import { registerCronCapture } from '../cron.ts';
const ctx = { agentId: 'main', trigger: 'cron', jobId: 'news', sessionId: 's', sessionKey: 'agent:main:cron:news:run:s' };
const event = { ...ctx, action: 'finished', jobId: 'news', status: 'ok', job: { id: 'news', agentId: 'main', payload: { kind: 'agentTurn' }, schedule: { kind: 'cron' } } };
const output = { content: 'Full story', event_time: '2026-12-06T00:00:00Z' };
function setup(parse, request) {
  const hooks = {};
  const api = { on(name, fn) { hooks[name] = fn; }, logger: { info() {}, warn() {} } };
  return { hooks, capture: registerCronCapture(api, { captureCronJobs: true, targetAgentId: 'main', userId: 'u' }, request, String, parse) };
}
test('stop fences parsing across restart and aborts in-flight submission', async () => {
  let resolve;
  let calls = 0;
  let signal;
  const { hooks, capture } = setup(() => new Promise(r => { resolve = r; }), async (_path, _body, _key, s) => {
    calls++; signal = s;
    return { operation_id: 'op', source_id: 'src', revision: 1, readiness: { accepted: true } };
  });
  const parsing = capture.observe({ success: true, messages: [] }, ctx);
  capture.clear();
  capture.start();
  resolve(output);
  await parsing;
  await hooks.cron_changed(event, {});
  assert.equal(calls, 0);
  const fresh = capture.observe({ success: true, messages: [] }, ctx);
  resolve(output);
  await fresh;
  assert.equal(calls, 1);
  capture.clear();
  assert.equal(signal.aborted, true);
});
test('parser failures are contained and job identities must agree', async () => {
  let calls = 0;
  const { capture, hooks } = setup(async () => { throw new Error('parse failure'); }, async () => { calls++; });
  await assert.doesNotReject(capture.observe({ success: true, messages: [] }, ctx));
  await hooks.cron_changed({ ...event, jobId: 'other', job: { ...event.job, id: 'other' } }, {});
  assert.equal(calls, 0);
  capture.clear();
});
test('stop cancels an outstanding Resource request', async () => {
  let entered;
  const started = new Promise(resolve => { entered = resolve; });
  let aborted = false;
  const { hooks, capture } = setup(async () => output, async (_path, _body, _key, signal) => {
    entered();
    await new Promise((_resolve, reject) => signal.addEventListener('abort', () => {
      aborted = true;
      reject(new Error('aborted'));
    }, { once: true }));
  });
  await hooks.cron_changed(event, {});
  const submission = capture.observe({ success: true, messages: [] }, ctx);
  await started;
  capture.clear();
  await submission;
  assert.equal(aborted, true);
});
