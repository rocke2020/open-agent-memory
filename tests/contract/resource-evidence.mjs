// node --experimental-strip-types --test tests/contract/resource-evidence.mjs
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { test } from 'node:test';
import { apply } from '../../integrations/dsh/index.mjs';
import openclaw from '../../integrations/openclaw/index.ts';

const question = "This is my father's medical report. Please summarize it.";
const reply = 'Your father was diagnosed with diabetes in 2024. He probably needs different medication.';
const finding = 'The patient was diagnosed with diabetes in 2024.';
const report = { source_id: 'report', source_version: 3 };
const evidence = {
  kind: 'resource_passage', origin: 'evidence', unit_id: 'report-p3',
  citations: [{ ...report, page: 3 }], text: finding,
};
const memory = { origin: 'memory', kind: 'fact', text: 'The user likes concise summaries.' };
const bytes = Buffer.from(finding);
const file = { name: 'report.txt', bytes: bytes.length,
  attachmentId: createHash('sha256').update(bytes).digest('hex') };

function endpoint(t, scenario) {
  const saved = [], uploads = [], unexpected = [];
  const receipt = { source_id: 'report', revision: 3, operation_id: 'operation',
    readiness: { accepted: true, memory_ready: false } };
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    const req = new Request(url, options);
    const route = new URL(req.url).pathname;
    if (route === '/v1/capabilities') {
      return Response.json({ features: { resource_backed_facts: scenario !== 'legacy' } });
    }
    if (route.endsWith('/retrieval-settings')) return Response.json({});
    if (route === '/v1/recall') {
      const { query } = await req.json();
      if (scenario === 'outage') return Response.json({}, { status: 503 });
      let items = [evidence];
      if (scenario === 'memory' || query !== question) items = [memory];
      if (scenario === 'mixed') items = [memory, evidence];
      if (scenario === 'backed-fact') items = [{ ...memory, text: finding, citations: [
        { source_id: 'chat', source_version: 1, passage_id: 'chat-p1' },
        { ...report, passage_id: 'report-p3', support_kind: 'resource', page: 3 },
      ] }];
      if (scenario === 'missing-citation') items = [{ ...evidence, citations: [] }];
      if (scenario === 'empty' || scenario === 'file') items = [];
      const context = items.map((item,i) => '[' + (i+1) + '] ' + item.text).join('\n');
      return Response.json({ context, context_tokens: items.length ? 28 : 0, items });
    }
    if (route === '/v1/users/lin/resources') {
      const form = await req.formData();
      const original = form.get('original');
      uploads.push({ metadata: JSON.parse(form.get('metadata')), name: original.name,
        bytes: Buffer.from(await original.arrayBuffer()), key: req.headers.get('idempotency-key') });
      return Response.json(receipt, { status: 202 });
    }
    if (route === '/v1/retain') {
      saved.push({ body: await req.json(), key: req.headers.get('idempotency-key') });
      return Response.json({ ...receipt, source_id: 'turn', revision: 1 }, { status: 202 });
    }
    unexpected.push(route);
    return Response.json({}, { status: 404 });
  });
  return { saved, uploads, unexpected };
}

async function capture(t, app, scenario) {
  const host = endpoint(t, scenario);
  const config = { baseUrl: 'http://127.0.0.1:1', userId: 'lin', apiKey: 'fixture',
    conversationBatching: { mode: 'immediate' } };
  const hooks = {}, on = (name, handler) => { hooks[name] = handler; };
  const logger = { info() {}, warn() {}, error() {} };
  const now = Date.parse('2026-12-23T01:00:00Z');
  const user = { id: 'user-1', role: 'user', timestamp: now, idempotencyKey: 'user-1' };
  let context;
  if (app === 'dsh') {
    let dispose;
    const attachments = { async *readFileStream(ref) {
      if (ref.attachmentId !== file.attachmentId) throw new Error('Unknown fixture');
      yield bytes;
    } };
    apply({ logger, on, attachments, effect(f) { dispose = f(); },
      inject(names, f) { if (names.includes('attachments')) f({ attachments }); } }, config);
    const session = { header: { id: 'example' } };
    const emit = (type, data) => hooks['session/event'](session, { type, time: now, data });
    user.source = { kind: 'user' };
    user.content = [{ type: 'text', text: question }];
    if (scenario === 'file') user.content.push({ type: 'file', attachment: file });
    try {
      emit('turn/start', { turn: 1 });
      const decision = await hooks['agent/pre-step'](
        { agent: { session }, signal: new AbortController().signal },
        async () => ({ kind: 'enter', messages: [user] }),
      );
      context = decision.messages[1]?.content[0].text;
      for (const message of decision.messages) emit('user/message', message);
      emit('assistant/message', { turn: 1, message: { role: 'assistant',
        content: [{ type: 'text', text: reply }] } });
      emit('turn/end', { turn: 1, reason: { kind: 'completed' } });
    } finally { await dispose(); }
  } else {
    openclaw.register({ registrationMode: 'full', config: {}, logger, on,
      pluginConfig: { ...config, allowedDirectConversations: [
        { channel: 'telegram', chatId: '42', senderId: '7' },
      ] },
      registerHttpRoute() {}, registerService() {}, registerTool() {}, registerMemoryCapability() {},
    });
    const route = { agentId: 'main', trigger: 'user', channel: 'telegram',
      inputProvenance: { kind: 'external_user', sourceChannel: 'telegram' },
      chatId: '42', senderId: '7', sessionId: 'direct', runId: 'run-1',
      toolAuthority: { allows: name => name === 'memory_search', assertActive() {} },
      hookInvocation: { assertActive() {} } };
    user.content = question;
    context = (await hooks.before_prompt_build({ prompt: question, messages: [user] }, route))?.prependContext;
    await hooks.agent_end({ success: true, messages: [
      user, { role: 'assistant', content: reply, timestamp: now + 5000 },
    ] }, route);
  }
  assert.deepEqual(host.unexpected, []);
  if (['evidence', 'mixed', 'backed-fact', 'legacy'].includes(scenario)) assert.ok(context?.includes(finding));
  if (scenario === 'outage') assert.match(context, /recall.*unavailable/i);
  assert.equal(host.saved.length, 1);
  const [{ body, key }] = host.saved;
  assert.ok(key);
  assert.deepEqual(body.messages.map(m => [m.role, m.content]), [['user', question], ['assistant', reply]]);
  const [human, assistant] = body.messages;
  assert.equal(human.learning_eligible, true);
  assert.equal(human.resource_refs, undefined);
  return { assistant, uploads: host.uploads, key };
}

for (const app of ['dsh', 'openclaw']) {
  for (const scenario of ['memory', 'empty', 'evidence', 'mixed', 'backed-fact', 'outage', 'legacy', 'missing-citation']) {
    test(app + ' capture after ' + scenario, async t => {
      const { assistant, uploads } = await capture(t, app, scenario);
      assert.equal(uploads.length, 0, 'do not re-upload a recalled Resource');
      const linked = ['evidence', 'mixed', 'backed-fact'].includes(scenario);
      assert.deepEqual(
        [assistant.learning_eligible, assistant.resource_refs ?? []],
        [linked || ['memory', 'empty'].includes(scenario), linked ? [{ ...report, passage_id: 'report-p3' }] : []],
      );
    });
  }
}

test('DSH saves the original attachment once and uses the accepted pending version', async t => {
  const { assistant, uploads, key } = await capture(t, 'dsh', 'file');
  assert.equal(uploads.length, 1, 'expected one Resource upload from the typed attachment');
  const [upload] = uploads;
  assert.equal(upload.metadata.input_type, 'document');
  assert.equal(upload.name, 'report.txt');
  assert.deepEqual(upload.bytes, bytes);
  assert.ok(upload.key && upload.key !== key);
  assert.equal(assistant.learning_eligible, true);
  assert.deepEqual(assistant.resource_refs, [report]);
});
