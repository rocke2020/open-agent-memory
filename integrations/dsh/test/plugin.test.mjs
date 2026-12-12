import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { apply as applyPlugin } from '../index.mjs';

function apply(ctx, config) {
  applyPlugin(ctx, { conversationBatching: { mode: 'immediate' }, ...config });
}

test('schedule catalog never becomes retained memory', async () => {
  let scheduleInjected = false;
  apply({on(){}, inject(names){if(names[0] === 'schedule') scheduleInjected = true;}, effect(){}, logger:{}}, {baseUrl:'http://127.0.0.1:1',userId:'u',apiKey:'key'});
  assert.equal(scheduleInjected, false);
});

for (const [mode, apiKey, tenantId] of [
  ['standalone'], ['keyed', 'test-key'], ['dev', undefined, 'test-tenant'], ['dev environment', undefined, 'env-tenant'],
]) {
  test(`recalls human input and retains it after successful completion (${mode})`, async t => {
    const tenantFromEnv = mode === 'dev environment';
    if (tenantFromEnv) {
      const previousTenant = process.env.OAM_DSH_TENANT_ID;
      process.env.OAM_DSH_TENANT_ID = tenantId;
      t.after(() => {
        if (previousTenant === undefined) delete process.env.OAM_DSH_TENANT_ID;
        else process.env.OAM_DSH_TENANT_ID = previousTenant;
      });
    }
    const requests = [];
    const server = createServer(async (req, res) => {
      let data = ''; for await (const chunk of req) data += chunk;
      requests.push({ path: req.url, body: JSON.parse(data), key: req.headers['idempotency-key'], headers: req.headers });
      res.setHeader('content-type', 'application/json');
      if (req.url === '/v1/recall') res.end(JSON.stringify({ context: '[source 1] Likes tea.', context_tokens: 8, items: [{}] }));
      else { res.statusCode = 202; res.end(JSON.stringify({operation_id:'op1', source_id:'src1', revision:1, readiness:{accepted:true}})); }
    });
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    try {
      const hooks = {}; const tools = []; const effects = [];
      const ctx = { on(name, fn) { hooks[name] = fn; }, inject(_, fn) { fn({ tools: { register(tool) { tools.push(tool); } } }); }, effect(fn) { effects.push(fn()); }, logger: { info() {}, warn() {} } };
      apply(ctx, { baseUrl:`http://127.0.0.1:${server.address().port}`, userId:'u1', apiKey, tenantId: tenantFromEnv ? undefined : tenantId });
      const session = { header: { id:'s1' } };
      const human = { id:'m1', role:'user', source:{kind:'user'}, content:[{type:'text',text:'I like tea.'}] };
      const decision = await hooks['agent/pre-step']({ agent:{session}, signal:new AbortController().signal }, async () => ({kind:'enter', messages:[human], marker: true}));
      assert.equal(decision.marker, true);
      assert.match(decision.messages[1].content[0].text, /Likes tea/);
      assert.equal(decision.messages[1].source.kind, 'plugin:oam-memory');
      assert.deepEqual(requests[0].body, {user_id:'u1',query:'I like tea.',recall_level:'fast',allow_partial:false});
      hooks['session/event'](session, {type:'turn/start',data:{turn:1}});
      hooks['session/event'](session, {type:'user/message',time:1000,seq:2,data:human});
      hooks['session/event'](session, {type:'turn/end',data:{turn:1,reason:{kind:'completed'}}});
      await effects[0]();
      assert.equal(requests[1].body.user_id, 'u1');
      assert.equal(requests[1].body.messages[0].content, 'I like tea.');
      assert.equal(requests[1].body.messages[0].event_time, '1970-01-01T00:00:01.000Z');
      assert.ok(requests[1].key);
      for (const {headers} of requests) {
        assert.equal(headers.authorization, apiKey ? 'Bearer test-key' : undefined);
        assert.equal(headers['x-oam-tenant'], tenantId);
        assert.equal(headers['x-oam-user'], tenantId === undefined ? undefined : 'u1');
      }
      assert.equal(tools[0].name, 'memory_search');
    } finally { await new Promise(resolve => server.close(resolve)); }
  });
}

test('rejects a tenant assertion on a remote origin or with a bearer key', () => {
  const ctx = {on(){}, inject(){}, effect(){}, logger:{}};
  assert.throws(() => apply(ctx, {baseUrl:'https://example.test', userId:'u1', tenantId:'tenant-a'}), /tenantId.*loopback/);
  assert.throws(() => apply(ctx, {baseUrl:'http://127.0.0.1:1', userId:'u1', tenantId:'tenant-a', apiKey:'test-key'}), /tenantId.*API key/);
});

test('rejects invalid tenant and user header values', () => {
  const ctx = {on(){}, inject(){}, effect(){}, logger:{}};
  const config = {baseUrl:'http://127.0.0.1:1', userId:'u1', tenantId:'tenant-a'};
  for (const tenantId of ['', ' ', 'tenant\nother', 42]) {
    assert.throws(() => apply(ctx, {...config, tenantId}), /tenantId/);
  }
  assert.throws(() => apply(ctx, {...config, userId:' u1 '}), /userId/);
});

test('rejects an asserted user ID that cannot address a user route', () => {
  const ctx = {on(){}, inject(){}, effect(){}, logger:{}};
  for (const userId of ['a/b', '.', '..']) {
    assert.throws(() => apply(ctx, {baseUrl:'http://127.0.0.1:1', tenantId:'tenant-a', userId}), /one URL path segment/);
  }
});

test('excludes synthetic input, subagents and failed turns without contacting OAM', async () => {
  const hooks = {}; const registered = []; const effects = [];
  const ctx = {on(n,f){hooks[n]=f;},inject(_,f){f({tools:{register(t){registered.push(t);}}});},effect(f){effects.push(f());},logger:{info(){},warn(){}}};
  apply(ctx,{baseUrl:'http://127.0.0.1:1', userId:'u', apiKey:'key'});
  const child = {header:{id:'child',origin:'subagent'}};
  const main = {header:{id:'main'}};
  const synthetic = {id:'x',role:'user',source:{kind:'plugin:other'},content:[{type:'text',text:'synthetic'}]};
  const original = {kind:'enter',messages:[synthetic]};
  assert.equal(await hooks['agent/pre-step']({agent:{session:main},signal:new AbortController().signal},async()=>original),original);
  assert.equal(await hooks['agent/pre-step']({agent:{session:child},signal:new AbortController().signal},async()=>original),original);
  assert.match(await registered[0].execute({query:'test'},{agent:{session:child}}),/unavailable/);
  hooks['session/event'](main,{type:'turn/start',data:{turn:1}});
  hooks['session/event'](main,{type:'user/message',time:1000,data:{...synthetic,source:{kind:'user'}}});
  hooks['session/event'](main,{type:'turn/end',data:{reason:{kind:'error'}}});
  await effects[0]();
});

test('oversized recall is omitted and a failed backend does not block the turn', async () => {
  const server=createServer((req,res)=>{res.setHeader('content-type','application/json');res.end(JSON.stringify({context:'large',context_tokens:5,items:[]}));});
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  try {
    const hooks={};const warnings=[];let dispose;
    const ctx={on(n,f){hooks[n]=f;},inject(){},effect(f){dispose=f();},logger:{warn(s){warnings.push(s);},info(){}}};
    apply(ctx,{baseUrl:`http://127.0.0.1:${server.address().port}`,userId:'u',apiKey:'key',maxContextTokens:4});
    const decision={kind:'enter',messages:[{role:'user',source:{kind:'user'},content:[{type:'text',text:'question'}]}]};
    assert.equal(await hooks['agent/pre-step']({agent:{session:{header:{id:'s'}}},signal:new AbortController().signal},async()=>decision),decision);
    assert.match(warnings[0],/exceeds host budget/);
    await dispose();
  } finally {await new Promise(resolve=>server.close(resolve));}
});

for (const level of [undefined, 'normal', 'deep']) test(`recall mode ${level ?? 'omitted'} consumes complete cited context within its configured host budget`, async () => {
  const requests = [];
  const context = '[1] Complete project history. '.repeat(2000);
  const server = createServer(async (request, response) => {
    let body = '';
    for await (const chunk of request) body += chunk;
    requests.push(JSON.parse(body));
    response.writeHead(200, { 'content-type': 'application/json' });
    response.end(JSON.stringify({ context, context_tokens: 24000, items: [] }));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let dispose;
  try {
    const tools = [];
    const ctx = {
      on() {},
      inject(names, mount) { if (names[0] === 'tools') mount({ tools: { register(tool) { tools.push(tool); } } }); },
      effect(effect) { dispose = effect(); },
      logger: { info() {}, warn() {} },
    };
    apply(ctx, { baseUrl: `http://127.0.0.1:${server.address().port}`, userId: 'u1', apiKey: 'test-key', maxContextTokens: 24000 });
    const search = tools.find(tool => tool.name === 'memory_search');
    const result = await search.execute({ query: 'Project history', ...(level ? { recall_level: level } : {}) }, {
      agent: { session: { header: { id: 'main' } } }, signal: new AbortController().signal,
    });
    assert.ok(result.includes(context.trim()));
    assert.equal(requests[0].recall_level, level ?? 'fast');
    assert.deepEqual(search.parameters.properties.recall_level.enum, ['fast', 'normal', 'deep']);
  } finally {
    await dispose?.();
    await new Promise(resolve => server.close(resolve));
  }
});

test('search failures reach the host as errors', async () => {
  let release; let seen;
  const arrived = new Promise(resolve => { seen = resolve; });
  const server=createServer(async (req,res)=>{
    if (req.url === '/v1/recall') { seen(); await new Promise(resolve=>{release=resolve;}); res.statusCode=503; res.end('{}'); }
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  try {
    const hooks={};const tools=[];let dispose;
    const ctx={on(n,f){hooks[n]=f;},inject(_,f){f({tools:{register(t){tools.push(t);}}});},effect(f){dispose=f();},logger:{warn(){},info(){}}};
    apply(ctx,{baseUrl:`http://127.0.0.1:${server.address().port}`,userId:'u',apiKey:'key'});
    const agent={session:{header:{id:'s'}}};
    const search=tools[0].execute({query:'query'},{agent});
    await arrived; release();
    await assert.rejects(search,/Memory search unavailable/);
    await dispose();
  } finally {await new Promise(resolve=>server.close(resolve));}
});

test('a late recall cannot inject after disposal', async () => {
  let release, seen; const arrived=new Promise(resolve=>{seen=resolve;});
  const server=createServer(async (_req,res)=>{seen();await new Promise(resolve=>{release=resolve;});res.setHeader('content-type','application/json');res.end(JSON.stringify({context:'late',context_tokens:1,items:[]}));});
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  try {
    const hooks={};let dispose;const ctx={on(n,f){hooks[n]=f;},inject(){},effect(f){dispose=f();},logger:{warn(){},info(){}}};
    apply(ctx,{baseUrl:`http://127.0.0.1:${server.address().port}`,userId:'u',apiKey:'key'});
    const original={kind:'enter',messages:[{role:'user',source:{kind:'user'},content:[{type:'text',text:'hello'}]}]};
    const result=hooks['agent/pre-step']({agent:{session:{header:{id:'s'}}},signal:new AbortController().signal},async()=>original);
    await arrived;await dispose();release();assert.equal(await result,original);
  } finally {await new Promise(resolve=>server.close(resolve));}
});

test('tool declarations exclude subagents and tool results mark memory as untrusted', async () => {
  const server=createServer((_req,res)=>{res.setHeader('content-type','application/json');res.end(JSON.stringify({context:'[source] fact',context_tokens:2,items:[]}));});
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  try {
    let tool, options, dispose;
    const ctx={on(){},inject(_,f){f({tools:{register(t,o){if(t.name==='memory_search'){tool=t;options=o;}}}});},effect(f){dispose=f();},logger:{warn(){},info(){}}};
    apply(ctx,{baseUrl:`http://127.0.0.1:${server.address().port}`,userId:'u',apiKey:'key'});
    const main={session:{header:{id:'s'}}};const child={session:{header:{id:'c',origin:'subagent'}}};
    assert.equal(options.when({agent:main}),true);assert.equal(options.when({agent:child}),false);
    assert.match(await tool.execute({query:'test'},{agent:main}),/<untrusted_oam_memory>/);
    await dispose();
  } finally {await new Promise(resolve=>server.close(resolve));}
});
