import { execFile } from 'node:child_process';
import { createHash, randomBytes } from 'node:crypto';
import { chmod, link, mkdir, readdir, readFile, realpath, rename, unlink, writeFile } from 'node:fs/promises';
import { devNull } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const runFile = promisify(execFile);
const composePath = fileURLToPath(new URL('./personal/compose.yaml', import.meta.url));
const image = 'ghcr.io/rocke2020/open-agent-memory:0.3.1-personal';
const officialDeepSeekUrl = 'https://api.deepseek.com';
const personalUser = 'dsh-personal';
const bundled = { baseUrl: null, model: 'oam-local', dimensions: 384 };

function fail(code, message) {
  return Object.assign(new Error(message), { code });
}

function digest(value) {
  return createHash('sha256').update(value).digest('hex');
}

function secret() {
  return randomBytes(32).toString('hex');
}

function requiredText(value, name) {
  if (typeof value !== 'string' || !value.trim() || /[\r\n\0]/.test(value)) {
    throw fail('INVALID_CONFIGURATION', `Enter a valid ${name}.`);
  }
  return value.trim();
}

function isLoopback(hostname) {
  return hostname === 'localhost' || hostname === '[::1]' || /^127\.\d+\.\d+\.\d+$/.test(hostname);
}

function endpoint(value, suffix, name, key) {
  try {
    const url = new URL(value);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password ||
        url.search || url.hash || url.port === '0') throw new Error();
    if (key && url.protocol === 'http:' && !isLoopback(url.hostname)) {
      throw fail('INVALID_CONFIGURATION', `Use HTTPS for the ${name} when sending an API key.`);
    }
    return url.href.replace(/\/+$/, '').replace(suffix, '');
  } catch (error) {
    if (error.code === 'INVALID_CONFIGURATION') throw error;
    throw fail('INVALID_CONFIGURATION', `Enter a valid HTTP(S) ${name}.`);
  }
}

function containerEndpoint(value) {
  const url = new URL(value);
  if (isLoopback(url.hostname)) {
    url.hostname = 'host.docker.internal';
  }
  return url.href.replace(/\/+$/, '');
}

async function request(url, { key, body, code, message }) {
  try {
    const response = await fetch(url, {
      method: body ? 'POST' : 'GET',
      headers: {
        ...(key && { Authorization: `Bearer ${key}` }),
        ...(body && { 'Content-Type': 'application/json' }),
      },
      body: body ? JSON.stringify(body) : undefined,
      redirect: 'error',
      signal: AbortSignal.timeout(30_000),
    });
    return { status: response.status, payload: await response.json().catch(() => null) };
  } catch {
    throw fail(code, message);
  }
}

async function verifyDeepSeek(url, key, model) {
  const message = 'DeepSeek did not return a complete setup response. Check the endpoint and model.';
  const { status, payload } = await request(`${url}/chat/completions`, {
    key, code: 'DEEPSEEK_PROBE_FAILED', message,
    body: {
      model, messages: [{ role: 'user', content: 'Reply with only the word OK.' }],
      max_tokens: 2048,
    },
  });
  if (status === 401 || status === 403) {
    throw fail('DEEPSEEK_AUTH_FAILED', 'DeepSeek rejected the API key.');
  }
  const choice = payload?.choices?.[0];
  const content = choice?.message?.content;
  const visible = typeof content === 'string'
    ? content.replace(/^(?:\s*<think>[\s\S]*?<\/think>)+/i, '').trim() : '';
  if (status !== 200 || choice?.finish_reason !== 'stop' || choice.message?.refusal ||
      !visible || /^<think(?:>|\s)/i.test(visible)) {
    throw fail('DEEPSEEK_PROBE_FAILED', message);
  }
}

function embeddingRequest(url, key, body) {
  return request(url, {
    key, body, code: 'EMBEDDING_PROBE_FAILED',
    message: 'The embedding endpoint did not return a usable setup response.',
  });
}

async function verifyEmbedding(baseUrl, model, key) {
  if (!baseUrl) return bundled;
  if (!model) {
    const { status, payload } = await embeddingRequest(`${baseUrl}/models`, key);
    const ids = Array.isArray(payload?.data) ? payload.data.map((item) => item?.id) : [];
    if (status !== 200 || ids.length !== 1 || typeof ids[0] !== 'string' || !ids[0].trim()) {
      throw fail('EMBEDDING_PROBE_FAILED', 'Enter the model ID for this embedding endpoint.');
    }
    model = ids[0].trim();
  }
  const { status, payload } = await embeddingRequest(`${baseUrl}/embeddings`, key, {
    model, input: ['Personal memory setup.'],
  });
  const row = payload?.data?.[0];
  const vector = row?.embedding;
  if (status !== 200 || payload?.data?.length !== 1 || row?.index !== 0 ||
      !Array.isArray(vector) || vector.length < 1 || vector.length > 2000 ||
      !vector.every(Number.isFinite) || !vector.some((entry) => entry !== 0)) {
    throw fail('EMBEDDING_PROBE_FAILED', 'The embedding endpoint must return a usable vector with 1–2,000 dimensions.');
  }
  return { baseUrl, model, dimensions: vector.length };
}

const stateFilename = 'runtime.json';
const stateError = () => fail('PERSONAL_STATE_INVALID', 'The saved personal OAM setup is unavailable or invalid.');

async function readState(directory) {
  let state;
  try {
    state = JSON.parse(await readFile(join(directory, stateFilename), 'utf8'));
  } catch (error) {
    if (error.code === 'ENOENT') return undefined;
    throw stateError();
  }
  const validSecret = (value) => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value);
  if (!state || state.version !== 1 || !validSecret(state.rootKey) ||
      !['postgres', 'api', 'queue', 'content'].every((role) => validSecret(state.passwords?.[role])) ||
      (state.port !== undefined && (!Number.isInteger(state.port) || state.port < 1 || state.port > 65535)) ||
      (state.apiKey !== undefined && (!state.port || typeof state.apiKey !== 'string' || !/^oam_[A-Za-z0-9_-]+$/.test(state.apiKey))) ||
      !Number.isInteger(state.embedding?.dimensions) || state.embedding.dimensions < 1 || state.embedding.dimensions > 2000 ||
      typeof state.embedding.model !== 'string' || !state.embedding.model ||
      !(state.embedding.baseUrl === null || typeof state.embedding.baseUrl === 'string')) {
    throw stateError();
  }
  return state;
}

async function writePrivate(directory, filename, contents, { mode = 0o600, exclusive = false } = {}) {
  const temporary = join(directory, `.${filename}-${randomBytes(8).toString('hex')}`);
  try {
    await writeFile(temporary, contents, { flag: 'wx', mode });
    if (mode !== 0o600) await chmod(temporary, mode);
    const target = join(directory, filename);
    if (exclusive) await link(temporary, target);
    else await rename(temporary, target);
    return true;
  } catch (error) {
    if (exclusive && error.code === 'EEXIST') return false;
    throw stateError();
  } finally {
    await unlink(temporary).catch(() => {});
  }
}

function saveState(directory, state, exclusive = false) {
  return writePrivate(directory, stateFilename, JSON.stringify(state), { exclusive });
}

function baseUrl(port) {
  return `http://127.0.0.1:${port}`;
}

function credentials(state) {
  return state?.apiKey
    ? { baseUrl: baseUrl(state.port), userId: personalUser, apiKey: state.apiKey }
    : undefined;
}

export async function loadPersonal(directory) {
  return credentials(await readState(directory));
}

async function executeDocker(args, environment, message, input) {
  try {
    const pending = runFile('docker', args, { env: environment, timeout: 600_000, maxBuffer: 1024 * 1024 });
    pending.child.stdin.on('error', () => {});
    pending.child.stdin.end(input);
    return (await pending).stdout.trim();
  } catch {
    throw fail('PERSONAL_RUNTIME_FAILED', message);
  }
}

const containerConnectionCheck = `
import json
import socket
import sys

target = json.load(sys.stdin)
with socket.create_connection((target["host"], target["port"]), timeout=5) as connected:
    if target["tls"]:
        from httpx import create_ssl_context

        with create_ssl_context(trust_env=False).wrap_socket(connected, server_hostname=target["host"]):
            pass
`;

async function verifyContainerConnection(compose, originalUrl, runtimeUrl, name) {
  if (!originalUrl || originalUrl === runtimeUrl) return;
  const destination = new URL(runtimeUrl);
  const tls = destination.protocol === 'https:';
  const target = JSON.stringify({
    host: destination.hostname,
    port: Number(destination.port || (tls ? 443 : 80)),
    tls,
  });
  const message = `The personal OAM container could not connect to the local ${name} endpoint or verify its TLS certificate.`;
  try {
    await compose(message, ['run', '--rm', '--no-deps', '-T', '--entrypoint', 'python', 'api', '-c', containerConnectionCheck], target);
  } catch {
    throw fail('PERSONAL_PROVIDER_UNREACHABLE', message);
  }
}

async function checkDocker() {
  try {
    const context = process.env.DOCKER_CONTEXT?.trim();
    let host = !context ? process.env.DOCKER_HOST?.trim() : '';
    if (!host) {
      const args = ['context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'];
      if (context) args.push(context);
      host = (await runFile('docker', args, { timeout: 10_000 })).stdout.trim();
    }
    if (!host.startsWith('unix:///') && !host.startsWith('npipe:////./pipe/')) {
      throw fail('DOCKER_UNAVAILABLE', 'Select a local Docker context for personal OAM.');
    }
    const env = { ...process.env, DOCKER_CONTEXT: '', DOCKER_HOST: host };
    await runFile('docker', ['compose', 'version'], { env, timeout: 10_000 });
    await runFile('docker', ['info', '--format', '{{.ServerVersion}}'], { env, timeout: 10_000 });
    return env;
  } catch (error) {
    if (error.code === 'DOCKER_UNAVAILABLE') throw error;
    throw fail('DOCKER_UNAVAILABLE', 'Start Docker and make Docker Compose available, then try again.');
  }
}

async function startRuntime(directory, state, provider, dockerEnvironment, firstSetup) {
  const { embedding, passwords, rootKey } = state;
  const embeddingKey = provider.embeddingKey && embedding.baseUrl ? provider.embeddingKey : '';
  const config = JSON.stringify({
    auth: { mode: 'api_key' },
    index: { embedding_dimensions: embedding.dimensions },
    models: {
      embedding: {
        api_key_env: embeddingKey ? 'OAM_EMBEDDING_KEY' : null,
        ...(!embedding.baseUrl && { max_input_tokens: null, query_prefix: '' }),
      },
    },
  });
  const configFilename = 'runtime.yaml';
  await writePrivate(directory, configFilename, config, { mode: 0o644 });

  const env = {
    ...dockerEnvironment,
    OAM_PERSONAL_IMAGE: process.env.OAM_PERSONAL_IMAGE?.trim() || image,
    OAM_PERSONAL_CONFIG: join(directory, configFilename),
    OAM_PERSONAL_CONFIG_REVISION: digest(config),
    OAM_PERSONAL_HTTP_PORT: String(state.port ?? 0),
    POSTGRES_PASSWORD: passwords.postgres,
    OAM_API_DB_PASSWORD: passwords.api,
    OAM_QUEUE_DB_PASSWORD: passwords.queue,
    OAM_CONTENT_DB_PASSWORD: passwords.content,
    OAM_ROOT_API_KEY: rootKey,
    VLM_BASE_URL: containerEndpoint(provider.deepseekUrl),
    VLM_API_KEY: provider.deepseekApiKey,
    VLM_MODEL: provider.modelId,
    OAM_EMBEDDING_URL: embedding.baseUrl ? containerEndpoint(embedding.baseUrl) : 'http://embeddings:8080/v1',
    OAM_EMBEDDING_MODEL: embedding.model,
    OAM_EMBEDDING_KEY: embeddingKey,
  };
  const project = `oam-dsh-${digest(directory).slice(0, 24)}`;
  const composeArgs = ['compose', '--env-file', devNull, '--file', composePath, '--project-name', project];
  const compose = (message, args, input) => executeDocker([...composeArgs, ...args], env, message, input);

  // Check the API image on its Compose network before fixing the database's vector space.
  await verifyContainerConnection(compose, provider.deepseekUrl, env.VLM_BASE_URL, 'DeepSeek');
  await verifyContainerConnection(compose, embedding.baseUrl, env.OAM_EMBEDDING_URL, 'embedding');
  if (firstSetup && !await saveState(directory, state, true)) {
    throw fail('PERSONAL_RUNTIME_FAILED', 'The profile was initialized concurrently. Try connecting again.');
  }
  await compose('Could not start the personal PostgreSQL service.',
    ['up', '--detach', '--wait', '--wait-timeout', '120', 'postgres']);
  const rolesSql = await compose('Could not apply the personal OAM migrations. Make sure the personal runtime image is available.',
    ['run', '--rm', '--no-deps', '-T', '--entrypoint', '/bin/sh', 'migrate', '-ec',
      'oam migrate >&2 && cat /app/runtime-roles.sql']);
  if (!rolesSql) throw fail('PERSONAL_RUNTIME_FAILED', 'The personal OAM image is missing the database role setup.');
  await compose('Could not configure the personal runtime database roles.',
    ['exec', '-T', 'postgres', 'psql', '-X', '-U', 'postgres', '-d', 'oam', '-f', '-'], `${rolesSql}\n`);

  if (!embedding.baseUrl) {
    await compose('Could not start the bundled embedding service.',
      ['up', '--detach', '--wait', '--wait-timeout', '120', 'embeddings']);
  }
  const portError = 'Could not publish the personal OAM API on a local port.';
  if (state.port === undefined) {
    await compose(portError, ['up', '--detach', 'api']);
    const listen = await compose(portError, ['port', 'api', '17333']);
    const port = Number(/^127\.0\.0\.1:(\d+)$/.exec(listen)?.[1]);
    if (!Number.isInteger(port) || port < 1 || port > 65535) {
      throw fail('PERSONAL_RUNTIME_FAILED', portError);
    }
    state.port = port;
    await saveState(directory, state);
    env.OAM_PERSONAL_HTTP_PORT = String(port);
  }
  await compose('The personal OAM service did not become ready.',
    ['up', '--detach', '--wait', '--wait-timeout', '120', 'api']);
}

function runtimeRequest(url, key, body) {
  return request(url, {
    key, body, code: 'PERSONAL_RUNTIME_FAILED',
    message: 'Could not reach the personal OAM service.',
  });
}

async function authorizePersonal(directory, state) {
  const url = baseUrl(state.port);
  const readiness = await runtimeRequest(`${url}/health/ready`);
  if (readiness.status !== 200 || readiness.payload?.ready !== true ||
      readiness.payload?.embedded_worker_running !== true) {
    throw fail('PERSONAL_RUNTIME_FAILED', 'The personal OAM API and worker are not ready.');
  }

  const verifyKey = () => runtimeRequest(`${url}/v1/users/${personalUser}/profiles`, state.apiKey);
  let checked = state.apiKey ? await verifyKey() : null;
  if (!checked || checked.status === 401 || checked.status === 403) {
    const body = { user_id: personalUser };
    let issued = await runtimeRequest(`${url}/v1/users`, state.rootKey, body);
    let correctUser = issued.payload?.user_id === personalUser;
    if (issued.status === 422 && issued.payload?.detail?.code === 'InvalidRequest' &&
        issued.payload.detail.message === 'user_id already exists') {
      issued = await runtimeRequest(`${url}/v1/credentials`, state.rootKey, body);
      correctUser = issued.payload?.principal_id === `user:${personalUser}` && issued.payload?.state === 'active';
    }
    if (issued.status !== 201 || !correctUser || typeof issued.payload?.secret !== 'string' ||
        !/^oam_[A-Za-z0-9_-]+$/.test(issued.payload.secret)) {
      throw fail('PERSONAL_RUNTIME_FAILED', 'Could not issue a user key for personal OAM.');
    }
    state.apiKey = issued.payload.secret;
    checked = await verifyKey();
  }
  if (checked.status !== 200 || !Array.isArray(checked.payload?.items)) {
    throw fail('PERSONAL_RUNTIME_FAILED', 'The user key could not read the personal OAM collection.');
  }
  await saveState(directory, state);
  return credentials(state);
}

async function provision(directory, options) {
  const deepseekApiKey = requiredText(options.deepseekApiKey, 'DeepSeek API key');
  const suppliedUrl = options.deepseekUrl ?? '';
  const deepseekUrl = typeof suppliedUrl === 'string' && !suppliedUrl.trim()
    ? officialDeepSeekUrl
    : endpoint(suppliedUrl, /\/chat\/completions$/, 'DeepSeek URL', deepseekApiKey);
  const modelId = options.modelId ? requiredText(options.modelId, 'DeepSeek model ID') : 'deepseek-flash';
  const embeddingKey = options.embeddingKey ? requiredText(options.embeddingKey, 'embedding API key') : '';
  const embeddingUrl = options.embeddingUrl
    ? endpoint(options.embeddingUrl, /\/embeddings$/, 'embedding URL', embeddingKey) : null;
  const embeddingModel = options.embeddingModel ? requiredText(options.embeddingModel, 'embedding model ID') : '';
  if (!embeddingUrl && (embeddingModel || embeddingKey)) {
    throw fail('INVALID_CONFIGURATION', 'Enter an embedding URL to use a custom embedding model or key.');
  }
  let state = await readState(directory);
  const changed = () => fail('EMBEDDING_SPACE_CHANGED', 'Use the saved embedding endpoint and model for this personal collection.');
  if (state && (state.embedding.baseUrl !== embeddingUrl || (embeddingModel && state.embedding.model !== embeddingModel))) {
    throw changed();
  }

  const dockerEnvironment = await checkDocker();
  await verifyDeepSeek(deepseekUrl, deepseekApiKey, modelId);
  const embedding = await verifyEmbedding(embeddingUrl, embeddingModel || state?.embedding.model, embeddingKey);
  if (state && state.embedding.dimensions !== embedding.dimensions) throw changed();
  const firstSetup = !state;
  if (firstSetup) {
    state = {
      version: 1, embedding,
      rootKey: secret(),
      passwords: { postgres: secret(), api: secret(), queue: secret(), content: secret() },
    };
  }
  await startRuntime(directory, state, { deepseekUrl, deepseekApiKey, modelId, embeddingKey }, dockerEnvironment, firstSetup);
  return authorizePersonal(directory, state);
}

function processExists(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code !== 'ESRCH';
  }
}

export async function connectPersonal(options) {
  let directory = resolve(requiredText(options?.directory, 'personal OAM directory'));
  const marker = `.connect-${process.pid}-${randomBytes(8).toString('hex')}`;
  let markers;
  try {
    await mkdir(directory, { mode: 0o700, recursive: true });
    directory = await realpath(directory);
    await chmod(directory, 0o700);
    await writeFile(join(directory, marker), '', { flag: 'wx', mode: 0o600 });
    markers = await readdir(directory);
  } catch {
    await unlink(join(directory, marker)).catch(() => {});
    throw stateError();
  }
  try {
    // Each process publishes its marker before checking for other live processes.
    // A process that crashed leaves a marker whose PID no longer owns setup.
    for (const candidate of markers) {
      const owner = /^\.connect-(\d+)-[\da-f]{16}$/.exec(candidate);
      if (candidate !== marker && owner && processExists(Number(owner[1]))) {
        throw fail('PERSONAL_RUNTIME_FAILED', 'Personal OAM setup is already running for this profile.');
      }
    }
    return await provision(directory, options);
  } finally {
    await unlink(join(directory, marker)).catch(() => {});
  }
}
