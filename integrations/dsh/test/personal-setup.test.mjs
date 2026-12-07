import test, {beforeEach} from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { apply } from '../index.mjs';

beforeEach(t => {
  for (const key of ['OAM_DSH_URL', 'OAM_DSH_API_KEY', 'OAM_DSH_USER_ID']) {
    const value = process.env[key];
    delete process.env[key];
    t.after(() => { if (value !== undefined) process.env[key] = value; });
  }
});

test('an empty DSH profile can open setup before configuring memory', async () => {
  const routes = new Map();
  const hooks = [];
  const directory = await mkdtemp(join(tmpdir(), 'dsh-setup-'));
  const ctx = {
    profileContext: {dir:directory},
    connection: { fetch: {register(route) { routes.set(route.path, route); return () => {}; }}},
    on(event) { hooks.push(event); },
    inject(_, fn) { return fn(ctx); },
    effect(fn) { fn(); },
  };
  try {
    await apply(ctx);
    const route = routes.get('/api/oam-personal/status');
    assert.ok(route, 'owner setup status must be available before provisioning');
    assert.deepEqual(await (await route.fetch(new Request('http://localhost/api/oam-personal/status'))).json(), {state:'unconfigured'});
    assert.deepEqual(hooks, []);
    const setup = routes.get('/api/oam-personal/connect');
    const badForm = new Request('http://localhost/api/oam-personal/connect', { method:'POST', body:'deepseekApiKey=secret' });
    assert.equal((await setup.fetch(badForm)).status, 415);
  } finally {
    const {rm} = await import('node:fs/promises');
    await rm(directory,{recursive:true});
  }
});

test('a saved profile reports readiness only after its indexed conversation is searchable', async (t) => {
  const { createServer } = await import('node:http');
  const { mkdir, rm, writeFile } = await import('node:fs/promises');
  const root = await mkdtemp(join(tmpdir(), 'dsh-memory-ready-'));
  const profileDir = join(root, 'oam-personal');
  const directory = join(root, 'home');
  await mkdir(profileDir);
  const previousHome = process.env.DSH_HOME;
  process.env.DSH_HOME = directory;
  let searchable = false;
  let materialized = false;
  let online = true;
  const received = Promise.withResolvers();
  const server = createServer(async (req, res) => {
    if (req.url === '/health/ready') { res.writeHead(online ? 200 : 503); return res.end(JSON.stringify({ready:online,embedded_worker_running:online})); }
    assert.equal(req.headers.authorization, 'Bearer oam_fixture');
    res.setHeader('content-type', 'application/json');
    if (req.url === '/v1/capabilities') return res.end(JSON.stringify({conversation_batching:{supported:true}}));
    if (req.url.endsWith('/conversation-turns')) {
      res.statusCode = 202; res.end(JSON.stringify({turn_id:'turn1',status:'buffered'})); received.resolve(); return;
    }
    if (req.url.endsWith('/conversation-turns/turn1')) return res.end(JSON.stringify({
      turn_id:'turn1', status:materialized ? 'materialized' : 'pending', parts:materialized ? [{operation_id:'op1'}] : [],
    }));
    if (req.url.endsWith('/operations/op1')) return res.end(JSON.stringify({operation_id:'op1',
      status:searchable ? 'succeeded' : 'processing', readiness:{memory_ready:searchable}}));
    res.statusCode = 404; res.end('{}');
  });
  await new Promise(resolve => server.listen(0,'127.0.0.1',resolve));
  const secret = 'a'.repeat(64);
  await writeFile(join(profileDir,'runtime.json'),JSON.stringify({version:1,rootKey:secret,
    passwords:{postgres:secret,api:secret,content:secret,queue:secret},port:server.address().port,
    apiKey:'oam_fixture',embedding:{model:'oam-local',dimensions:384,baseUrl:null}}));
  const routes = new Map(), hooks = new Map(), cleanups = [];
  const ctx = {profileContext:{dir:root}, connection:{fetch:{register(r){routes.set(r.path,r);return () => {};}}},
    plugin(plugin){plugin.apply(ctx);return {dispose(){}};}, tools:{register(){}}, on(event, fn){hooks.set(event,fn);}, inject(_, fn){return fn(ctx);},
    effect(fn){cleanups.push(fn());}};
  try {
    await apply(ctx);
    const status = async () => (await (await routes.get('/api/oam-personal/status').fetch()).json()).state;
    assert.equal(await status(),'connected');
    online = false;
    assert.equal(await status(),'offline');
    online = true;
    const event = hooks.get('session/event');
    const session = {header:{id:'session1'}};
    event(session, {type:'turn/start',data:{turn:1}});
    event(session, {type:'user/message',seq:1,time:1000,data:{id:'m1',role:'user',source:{kind:'user'},content:[{type:'text',text:'My bicycle is named Juniper.'}]}});
    event(session, {type:'turn/end',data:{turn:1,reason:{kind:'completed'}}});
    assert.equal(await status(),'saving');
    await Promise.race([received.promise, new Promise((_, reject) => setTimeout(() => reject(new Error('turn delivery timed out')),3000).unref())]);
    materialized = true;
    assert.equal(await status(),'saving');
    searchable = true;
    for (let i = 0; i < 30 && await status() !== 'ready'; i++) await new Promise(resolve => setTimeout(resolve,10));
    assert.equal(await status(),'ready');
  } finally {
    for (const cleanup of cleanups.reverse()) await cleanup?.();
    if (previousHome === undefined) delete process.env.DSH_HOME; else process.env.DSH_HOME = previousHome;
    await new Promise(resolve => server.close(resolve));
    await rm(root,{recursive:true});
  }
});
