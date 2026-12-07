import { join } from 'node:path';

const ERROR_CODES = new Set(['INVALID_CONFIGURATION', 'DEEPSEEK_AUTH_FAILED', 'DEEPSEEK_PROBE_FAILED',
  'EMBEDDING_PROBE_FAILED', 'EMBEDDING_SPACE_CHANGED', 'DOCKER_UNAVAILABLE', 'PERSONAL_STATE_INVALID', 'PERSONAL_PROVIDER_UNREACHABLE']);
const json = (value, status = 200) => Response.json(value, {status, headers:{'cache-control':'no-store'}});

function route(ctx, name, method, handler) {
  ctx.effect(() => ctx.connection.fetch.register({
    path: '/api/oam-personal/' + name, methods:[method], requestBody:'buffered', fetch:handler,
  }));
}

export function registerConfiguredStatus(ctx) {
  ctx.inject(['connection'], scope => route(scope, 'status', 'GET', () => json({state:'existing-server'})));
}

export async function setupPersonalMemory(ctx, input, startMemory) {
  const directory = join(ctx.profileContext.dir, 'oam-personal');
  const {loadPersonal, connectPersonal} = await import('./personal-runtime.mjs');
  let connection;
  let connecting = false;
  let memoryFiber;
  let disposed = false;
  let latest;
  ctx.effect(() => () => { disposed = true; });

  const observe = {
    saving(key, deliveryPaused) { latest = {key, deliveryPaused, state:'saving'}; },
    buffered(key, turnId) {
      if (!latest || latest.key === key) latest = {key, turnId, state:'saving'};
    },
    failed(key) { latest = {key, state:'save-failed'}; },
  };

  async function activate(credentials) {
    if (disposed) return;
    if (connection && Object.keys(credentials).every(key => credentials[key] === connection[key])) return;
    if (memoryFiber) await memoryFiber.dispose();
    connection = undefined;
    latest = undefined;
    memoryFiber = ctx.plugin({name:'oam-personal-memory', apply(scope) {
      startMemory(scope, {...input, ...credentials, conversationBatching:{mode:'server'}}, observe);
    }});
    await memoryFiber;
    connection = credentials;
  }

  const restored = await loadPersonal(directory);
  if (restored) await activate(restored);
  ctx.inject(['connection'], scope => {
    route(scope, 'status', 'GET', async () => {
      if (connecting) return json({state:'connecting'});
      if (!connection) return json({state:'unconfigured'});
      try {
        const response = await fetch(new URL('/health/ready', connection.baseUrl), {redirect:'error', signal:AbortSignal.timeout(3000)});
        if (!response.ok) return json({state:'offline'});
        const health = await response.json();
        if (health.ready !== true || health.embedded_worker_running !== true) return json({state:'offline'});
      } catch { return json({state:'offline'}); }
      const turn = latest;
      try {
        if (turn?.deliveryPaused?.()) return json({state:'save-failed'});
      } catch { return json({state:'status-unavailable'}); }
      if (turn?.turnId && turn.state === 'saving') {
        try {
          const userPath = '/v1/users/' + encodeURIComponent(connection.userId);
          async function read(path, id) {
            const url = new URL(userPath + '/' + path + '/' + encodeURIComponent(id), connection.baseUrl);
            const res = await fetch(url, {redirect:'error', headers:{authorization:'Bearer ' + connection.apiKey}, signal:AbortSignal.timeout(5000)});
            if (!res.ok) throw new Error('status unavailable');
            return res.json();
          }
          const receipt = await read('conversation-turns', turn.turnId);
          if (receipt.turn_id !== turn.turnId) return json({state:'status-unavailable'});
          if (['blocked','withdrawn'].includes(receipt.status)) turn.state = 'save-failed';
          if (receipt.status === 'materialized' && receipt.parts?.length) {
            let ready = true;
            for (const {operation_id} of receipt.parts) {
              const op = await read('operations', operation_id);
              if (op.operation_id !== operation_id) return json({state:'status-unavailable'});
              if (['failed','partial','cancelled'].includes(op.status)) turn.state = 'save-failed';
              ready &&= op.status === 'succeeded' && op.readiness?.memory_ready === true;
            }
            if (ready) turn.state = 'ready';
          }
        } catch { return json({state:'status-unavailable'}); }
      }
      return json({state:latest?.state ?? 'connected'});
    });
    route(scope, 'connect', 'POST', async request => {
      if (request.headers.get('content-type')?.split(';')[0] !== 'application/json') return json({}, 415);
      let form;
      try { form = await request.json(); } catch { return json({error:'INVALID_CONFIGURATION'}, 400); }
      if (!form || typeof form !== 'object' || Array.isArray(form)) return json({error:'INVALID_CONFIGURATION'}, 400);
      if (connecting) return json({state:'connecting'}, 409);
      connecting = true;
      try {
        const {deepseekUrl, deepseekApiKey, modelId, embeddingUrl, embeddingKey, embeddingModel} = form;
        await activate(await connectPersonal({directory, deepseekUrl, deepseekApiKey, modelId, embeddingUrl, embeddingKey, embeddingModel}));
        return json({state:'connected'});
      } catch (error) {
        const code = ERROR_CODES.has(error.code) ? error.code : 'PERSONAL_RUNTIME_FAILED';
        return json({error:code}, 400);
      } finally { connecting = false; }
    });
  });
}
