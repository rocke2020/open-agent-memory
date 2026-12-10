import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { createServer } from 'node:http';
import { mkdtemp, mkdir, readFile, rm, stat, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { test } from 'node:test';
import { promisify } from 'node:util';

async function setup(t, { authStatus = 200, finishReason = 'stop', userExists = false, holdProbe, containerReachable = true } = {}) {
  const workspace = await mkdtemp(join(tmpdir(), 'oam-dsh-test-'));
  const directory = join(workspace, 'profile with spaces');
  const requests = [];
  const server = createServer(async (request, response) => {
    let payload = '';
    for await (const chunk of request) payload += chunk;
    requests.push({ path: request.url, method: request.method, key: request.headers.authorization });
    response.setHeader('Content-Type', 'application/json');
    if (request.url === '/chat/completions') {
      if (holdProbe) await holdProbe;
      response.statusCode = authStatus;
      const { model, max_tokens } = JSON.parse(payload);
      assert.equal(model, 'deepseek-flash');
      assert.ok(max_tokens >= 1024);
      response.end(JSON.stringify({ choices: [{ finish_reason: finishReason, message: { content: 'Connection works.' } }] }));
    } else if (request.url === '/v1/models') {
      response.end(JSON.stringify({ data: [{ id: 'example-model' }] }));
    } else if (request.url === '/v1/embeddings') {
      const { model } = JSON.parse(payload);
      assert.equal(model, 'example-model');
      assert.equal(request.headers.authorization, undefined);
      response.end(JSON.stringify({ model, data: [{ index: 0, embedding: [0.1, 0.2, 0.3] }] }));
    } else if (request.method === 'POST' && request.url === '/v1/users' && userExists) {
      response.statusCode = 422;
      response.end(JSON.stringify({ detail: { code: 'InvalidRequest', message: 'user_id already exists' } }));
    } else if (request.method === 'POST' && request.url === '/v1/credentials') {
      const { user_id } = JSON.parse(payload);
      response.statusCode = 201;
      response.end(JSON.stringify({ principal_id: `user:${user_id}`, credential_id: 'key_recovered', state: 'active', secret: 'oam_personal_test_key' }));
    } else if (request.method === 'POST' && request.url === '/v1/users') {
      const { user_id } = JSON.parse(payload);
      response.statusCode = 201;
      response.end(JSON.stringify({ user_id, credential_id: 'key_first', secret: 'oam_personal_test_key' }));
    } else if (request.url === '/health/ready') {
      response.end(JSON.stringify({ ready: true, database: 'connected', schema: 'current', embedded_worker_running: true }));
    } else if (request.url.endsWith('/profiles') && request.headers.authorization === 'Bearer oam_personal_test_key') {
      response.end(JSON.stringify({ items: [] }));
    } else {
      response.statusCode = 401;
      response.end('{}');
    }
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  t.after(async () => {
    await new Promise((resolve) => server.close(resolve));
    await rm(workspace, { recursive: true, force: true });
  });
  const { port } = server.address();
  const bin = join(workspace, 'bin');
  const log = join(workspace, 'docker.jsonl');
  await mkdir(bin);
  await writeFile(join(bin, 'docker'), `#!/usr/bin/env node
const { appendFileSync, readFileSync } = require('node:fs');
const args = process.argv.slice(2);
const containerProbe = args.includes('run') && args.includes('api') && args.includes('python');
const input = containerProbe ? JSON.parse(readFileSync(0, 'utf8')) : undefined;
const { VLM_API_KEY, VLM_MODEL, VLM_BASE_URL, OAM_EMBEDDING_URL, OAM_EMBEDDING_MODEL, OAM_EMBEDDING_KEY, OAM_ROOT_API_KEY, OAM_PERSONAL_IMAGE, OAM_PERSONAL_HTTP_PORT, OAM_PERSONAL_CONFIG, POSTGRES_PASSWORD } = process.env;
appendFileSync(${JSON.stringify(log)}, JSON.stringify({ args, input, VLM_API_KEY, VLM_MODEL, VLM_BASE_URL, OAM_EMBEDDING_URL, OAM_EMBEDDING_MODEL, OAM_EMBEDDING_KEY, OAM_ROOT_API_KEY, OAM_PERSONAL_IMAGE, OAM_PERSONAL_HTTP_PORT, OAM_PERSONAL_CONFIG, POSTGRES_PASSWORD }) + '\\n');
if (args.includes('context')) console.log('unix:///tmp/mock-docker.sock');
if (args.includes('run')) console.log('-- canonical runtime-role SQL fixture');
if (args.includes('port')) console.log('127.0.0.1:${port}');
if (containerProbe && !${containerReachable}) process.exitCode = 1;
`, { mode: 0o755 });
  const path = process.env.PATH;
  const image = process.env.OAM_PERSONAL_IMAGE;
  process.env.PATH = `${bin}:${path}`;
  process.env.OAM_PERSONAL_IMAGE = 'oam-personal:test';
  t.after(() => {
    process.env.PATH = path;
    if (image === undefined) delete process.env.OAM_PERSONAL_IMAGE;
    else process.env.OAM_PERSONAL_IMAGE = image;
  });
  return {
    directory, requests, url: `http://127.0.0.1:${port}`,
    options: { directory, deepseekUrl: `http://127.0.0.1:${port}`, deepseekApiKey: "v'$ ! literal key" },
    dockerCalls: async () => (await readFile(log, 'utf8')).trim().split('\n').map(JSON.parse),
  };
}

async function personalModule() {
  const result = await import('../personal-runtime.mjs').catch((error) => {
    if (error.code === 'ERR_MODULE_NOT_FOUND' && error.url?.endsWith('/personal-runtime.mjs')) return undefined;
    throw error;
  });
  assert.equal(typeof result?.connectPersonal, 'function', 'the personal provisioning entrypoint is available');
  return result;
}

test('personal connection persists a scoped key and reuses it on reconnect', async (t) => {
  const { directory, requests, options, url, dockerCalls } = await setup(t);
  delete process.env.OAM_PERSONAL_IMAGE;
  const { connectPersonal, loadPersonal } = await personalModule();
  assert.equal(await loadPersonal(directory), undefined);
  const first = await connectPersonal(options);
  assert.equal(first.baseUrl, url);
  assert.equal(first.apiKey, 'oam_personal_test_key');
  assert.deepEqual(await loadPersonal(directory), first);
  assert.deepEqual(await connectPersonal(options), first);
  assert.equal(requests.filter(({ path }) => path === '/v1/users').length, 1);
  assert.equal(requests.filter(({ path, key }) => path === `/v1/users/${first.userId}/profiles` && key === 'Bearer oam_personal_test_key').length, 2);
  const calls = await dockerCalls();
  const runtimeImages = calls.filter(({ args }) => args.includes('--file'))
    .map(({ OAM_PERSONAL_IMAGE }) => OAM_PERSONAL_IMAGE);
  assert.deepEqual([...new Set(runtimeImages)], ['ghcr.io/rocke2020/open-agent-memory:0.3.2-personal']);
  assert.equal(new Set(calls.map(({ POSTGRES_PASSWORD }) => POSTGRES_PASSWORD).filter(Boolean)).size, 1);
  assert.equal(new Set(calls.map(({ OAM_ROOT_API_KEY }) => OAM_ROOT_API_KEY).filter(Boolean)).size, 1);
  assert.ok(calls.some((call) => call.OAM_PERSONAL_HTTP_PORT === String(new URL(url).port)));
  assert.equal((await stat(directory)).mode & 0o077, 0);
});

test('embedding configuration keeps the DeepSeek credential on its own binding', async (t) => {
  const { options, url, dockerCalls } = await setup(t);
  const { connectPersonal } = await personalModule();
  await connectPersonal({ ...options, embeddingUrl: `${url}/v1/embeddings` });
  const calls = await dockerCalls();
  assert.ok(calls.some((call) => call.VLM_API_KEY === options.deepseekApiKey && call.VLM_MODEL === 'deepseek-flash'));
  const bound = calls.filter((call) => call.OAM_EMBEDDING_URL);
  assert.ok(bound.length > 0);
  assert.ok(bound.every((call) => call.OAM_EMBEDDING_URL === `http://host.docker.internal:${new URL(url).port}/v1` &&
    call.OAM_EMBEDDING_MODEL === 'example-model' && !call.OAM_EMBEDDING_KEY));
  const config = JSON.parse(await readFile(bound[0].OAM_PERSONAL_CONFIG, 'utf8'));
  assert.equal(config.models.embedding.api_key_env, null);
  assert.equal(config.index.embedding_dimensions, 3);
  await assert.rejects(
    connectPersonal({ ...options, embeddingUrl: `${url}/v1`, embeddingModel: 'different-model' }),
    { code: 'EMBEDDING_SPACE_CHANGED' },
  );
});

test('rejected DeepSeek credentials do not create a personal runtime', async (t) => {
  const { directory, options, dockerCalls, requests } = await setup(t, { authStatus: 401 });
  const { connectPersonal, loadPersonal } = await personalModule();
  await assert.rejects(connectPersonal(options), { code: 'DEEPSEEK_AUTH_FAILED' });
  assert.equal(await loadPersonal(directory), undefined);
  assert.equal(requests.some((request) => request.path === '/v1/users'), false);
  assert.equal((await dockerCalls()).some(({ args }) => args.includes('up')), false);
});

test('a committed user without a saved key can be reconnected', async (t) => {
  const { options, requests } = await setup(t, { userExists: true });
  const { connectPersonal } = await personalModule();
  assert.equal((await connectPersonal(options)).apiKey, 'oam_personal_test_key');
  assert.equal(requests.filter(({ path }) => path === '/v1/credentials').length, 1);
});

test('DeepSeek setup rejects truncated HTTP 200 generation', async (t) => {
  const { options, dockerCalls } = await setup(t, { finishReason: 'length' });
  const { connectPersonal } = await personalModule();
  await assert.rejects(connectPersonal(options), { code: 'DEEPSEEK_PROBE_FAILED' });
  assert.equal((await dockerCalls()).some(({ args }) => args.includes('up')), false);
});

test('Connect rejects an insecure remote credential URL before contacting Docker', async (t) => {
  const { options } = await setup(t);
  const { connectPersonal } = await personalModule();
  await assert.rejects(connectPersonal({ ...options, deepseekUrl: 'http://provider.example' }),
    { code: 'INVALID_CONFIGURATION' });
});

test('Connect rejects a remote Docker daemon before sending provider credentials', async (t) => {
  const { options, requests } = await setup(t);
  const previousHost = process.env.DOCKER_HOST;
  process.env.DOCKER_HOST = 'ssh://remote.example';
  t.after(() => {
    if (previousHost === undefined) delete process.env.DOCKER_HOST;
    else process.env.DOCKER_HOST = previousHost;
  });
  const { connectPersonal } = await personalModule();
  await assert.rejects(connectPersonal(options), { code: 'DOCKER_UNAVAILABLE' });
  assert.deepEqual(requests, []);
});

test('simultaneous DSH processes cannot provision competing state for one profile', async (t) => {
  let finishProbe;
  const holdProbe = new Promise((resolve) => { finishProbe = resolve; });
  const { options, requests, dockerCalls } = await setup(t, { holdProbe });
  const runtimeUrl = new URL('../personal-runtime.mjs', import.meta.url);
  const runProcess = () => promisify(execFile)(process.execPath, ['--input-type=module', '-e', `
    import { connectPersonal } from ${JSON.stringify(runtimeUrl.href)};
    try {
      const connection = await connectPersonal(${JSON.stringify(options)});
      console.log(JSON.stringify({ ready: Boolean(connection.apiKey) }));
    } catch (error) {
      console.log(JSON.stringify({ code: error.code }));
    }
  `], {timeout: 5000}).then(({ stdout }) => JSON.parse(stdout));
  const first = runProcess();
  try {
    for (let attempt = 0; attempt < 200 && !requests.length; attempt++) await delay(10);
    assert.equal(requests[0]?.path, '/chat/completions');
    assert.deepEqual(await runProcess(), { code: 'PERSONAL_RUNTIME_FAILED' });
  } finally {
    finishProbe();
    await first;
  }
  assert.deepEqual(await first, { ready: true });
  const calls = await dockerCalls();
  assert.equal(new Set(calls.map(({ POSTGRES_PASSWORD }) => POSTGRES_PASSWORD).filter(Boolean)).size, 1);
});

test('Connect checks the rewritten provider address before issuing an OAM key', async (t) => {
  const { directory, options, url, requests, dockerCalls } = await setup(t, { containerReachable: false });
  const { connectPersonal, loadPersonal } = await personalModule();
  await assert.rejects(connectPersonal(options), { code: 'PERSONAL_PROVIDER_UNREACHABLE' });
  assert.equal(await loadPersonal(directory), undefined);
  assert.equal(requests.filter(({ path }) => path === '/chat/completions').length, 1);
  assert.equal(requests.some(({ path }) => path === '/v1/users'), false);
  await assert.rejects(readFile(join(directory,'runtime.json')), { code:'ENOENT' });
  assert.equal((await dockerCalls()).some(({args}) => args.includes('up')), false);
  const probe = (await dockerCalls()).find(({ input }) => input);
  assert.deepEqual(probe.input, { host: 'host.docker.internal', port: Number(new URL(url).port), tls: false });
});

test('an omitted or blank DeepSeek URL uses the official API for setup and indexing', async (t) => {
  const { options, url, dockerCalls } = await setup(t);
  const fetchLocal = globalThis.fetch;
  const probes = [];
  t.mock.method(globalThis, 'fetch', (target, init) => {
    const requestUrl = new URL(target);
    if (requestUrl.origin === url) return fetchLocal(target, init);
    probes.push(requestUrl.href);
    assert.equal(requestUrl.href, 'https://api.deepseek.com/chat/completions');
    return fetchLocal(url + requestUrl.pathname, init);
  });
  const { connectPersonal } = await personalModule();
  for (const deepseekUrl of [undefined, '', '   ']) {
    await connectPersonal({ ...options, deepseekUrl });
  }
  assert.equal(probes.length, 3);
  const starts = (await dockerCalls()).filter(call => call.args.includes('up') && call.args.includes('api'));
  assert.ok(starts.length >= 3);
  assert.ok(starts.every(call => call.VLM_BASE_URL === 'https://api.deepseek.com' && call.VLM_MODEL === 'deepseek-flash'));
});
