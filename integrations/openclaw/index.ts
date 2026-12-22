import { createHash } from 'node:crypto';
import { join, posix, resolve } from 'node:path';
import { createRequire } from 'node:module';
import { realpathSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import { pathToFileURL } from 'node:url';
import { createConversationBatcher, formatToolCall, parseConversationBatching } from './conversation-batching.mjs';
import { checkedRecall, memoryContext, recallBody, RECALL_UNAVAILABLE, SETTINGS_TIMEOUT_MS, withoutInlineMedia } from './memory-context.mjs';
import { cronFileGuidance, cronFileToolName } from './cron-files.ts';
import { registerCronCapture } from './cron.ts';

const AUTO_RECALL_TIMEOUT_MS = 4_000;
const TOOL_RECALL_TIMEOUT_MS = 12_000;
const REMOVE_TIMEOUT_MS = 12_000;
const CAPTURE_TIMEOUT_MS = 12_000;
const DEFAULT_CONTEXT_TOKENS = 1_024;
const MAX_RESPONSE_CHARS = 1_048_576;
const MAX_RESPONSE_BYTES = 4 * MAX_RESPONSE_CHARS;
const MAX_PENDING_LOCAL_TURNS = 128;
const MAX_CAPTURE_TOOL_CALLS = 20;
const TOOL_IDENTIFIER = /^[A-Za-z0-9_-]{1,128}$/;
const TOOL_DISPATCHERS = new Set(['tool_call', 'dispatch_action']);
const DEFAULT_TARGET_AGENT_ID = 'main';
const AGENT_ID = /^[a-z0-9][a-z0-9_-]{0,63}$/i;
const INTERNAL_SESSION = /^(?:cron|subagent|acp|internal-session-effects):/;
const INCOGNITO_SESSION = /^(?:dashboard|subagent|internal-session-effects):incognito-[^:]+$/;
const CHANNEL_SESSION = /^[^:]+:(?:group|channel|dm|direct):|^[^:]+:[^:]+:(?:dm|direct):/;
const REMOVAL_ID = /^[A-Za-z0-9][A-Za-z0-9_-]*$/;
const TYPED_REMOVAL_REQUEST = /^memory_remove\(\s*(?:memory_id|insight_id)\s*=\s*(?:[A-Za-z0-9][A-Za-z0-9_-]*|"[A-Za-z0-9][A-Za-z0-9_-]*"|'[A-Za-z0-9][A-Za-z0-9_-]*')\s*\)$/;

function sha256(value) {
  return createHash('sha256').update(value).digest('hex');
}

function configured(raw, registrationMode) {
  const key = raw?.apiKey;
  const targetAgentId = raw?.targetAgentId ?? DEFAULT_TARGET_AGENT_ID;
  const inspectionSecretRef = ['discovery', 'tool-discovery'].includes(registrationMode) &&
    key && typeof key === 'object' && ['env', 'file', 'exec'].includes(key.source) &&
    typeof key.provider === 'string' && key.provider.trim() &&
    typeof key.id === 'string' && key.id.trim();
  const baseUrl = new URL(raw?.baseUrl);
  const loopback = ['localhost', '127.0.0.1', '[::1]'].includes(baseUrl.hostname);
  if ((baseUrl.protocol !== 'https:' && !(baseUrl.protocol === 'http:' && loopback)) ||
      baseUrl.username || baseUrl.password || baseUrl.search || baseUrl.hash || baseUrl.pathname !== '/') {
    throw new Error('OAM baseUrl must be an HTTPS origin or loopback HTTP origin');
  }
  if (typeof targetAgentId !== 'string' || !AGENT_ID.test(targetAgentId.trim())) {
    throw new Error('targetAgentId must be a valid OpenClaw agent ID');
  }
  if (typeof raw.userId !== 'string' || !raw.userId.trim() ||
      (key !== undefined && !(typeof key === 'string' && key.trim()) && !inspectionSecretRef) ||
      !Array.isArray(raw.allowedDirectConversations) ||
      (raw.allowedDirectConversations.length === 0 && raw.allowLocalMainAgent !== true) ||
      (raw.allowLocalMainAgent !== undefined && typeof raw.allowLocalMainAgent !== 'boolean')) {
    throw new Error('OAM userId and an approved route are required. A supplied apiKey must be a nonempty resolved apiKey');
  }
  if (raw.captureCronJobs !== undefined && typeof raw.captureCronJobs !== 'boolean') {
    throw new Error('captureCronJobs must be a boolean');
  }
  for (const route of raw.allowedDirectConversations) {
    if (!route || !['channel', 'chatId', 'senderId'].every((field) => typeof route[field] === 'string' && route[field].trim()) ||
        (route.accountId !== undefined && (typeof route.accountId !== 'string' || !route.accountId.trim()))) {
      throw new Error('Each approved direct conversation needs channel, chatId, and senderId');
    }
  }
  const maxContextTokens = raw.maxContextTokens ?? DEFAULT_CONTEXT_TOKENS;
  if (!Number.isInteger(maxContextTokens) || maxContextTokens < 1 || maxContextTokens > 32_768) {
    throw new Error('maxContextTokens must be between 1 and 32768');
  }
  return { ...raw, baseUrl: baseUrl.origin, targetAgentId: targetAgentId.trim().toLowerCase(), maxContextTokens,
    conversationBatching: parseConversationBatching(raw.conversationBatching) };
}

function approved(config, route) {
  if (!route?.channel || !route?.chatId || !route?.senderId) return false;
  return config.allowedDirectConversations.some((allowed) =>
    allowed.channel === route.channel && allowed.chatId === route.chatId &&
    allowed.senderId === route.senderId && (allowed.accountId ?? undefined) === (route.accountId ?? undefined));
}

function localAgentSession(config, sessionKey) {
  if (typeof sessionKey !== 'string') return false;
  const prefix = `agent:${config.targetAgentId}:`;
  if (!sessionKey.startsWith(prefix)) return false;
  const rest = sessionKey.slice(prefix.length);
  return Boolean(rest) && !INTERNAL_SESSION.test(rest) && !INCOGNITO_SESSION.test(rest) &&
    !CHANNEL_SESSION.test(rest);
}

function localAgentHookRoute(config, ctx) {
  return config.allowLocalMainAgent === true && ctx?.agentId === config.targetAgentId &&
    localAgentSession(config, ctx.sessionKey) &&
    ctx.channel === 'webchat' &&
    (ctx.chatId === 'webchat' || ctx.chatId === ctx.sessionKey) &&
    !ctx.accountId && !ctx.senderId && ctx.inputProvenance === undefined;
}

function localAgentToolRoute(config, ctx) {
  return config.allowLocalMainAgent === true && ctx?.agentId === config.targetAgentId &&
    localAgentSession(config, ctx.sessionKey) &&
    ctx.messageChannel === 'webchat' && !ctx.agentAccountId &&
    !ctx.nativeChannelId && !ctx.requesterSenderId && ctx.senderIsOwner === true;
}

function hookRoute(config, ctx) {
  return ctx?.agentId === config.targetAgentId && ctx.trigger === 'user' &&
    ((ctx.inputProvenance?.kind === 'external_user' && approved(config, ctx)) ||
     localAgentHookRoute(config, ctx));
}

function toolRoute(config, ctx) {
  if (ctx?.agentId !== config.targetAgentId || typeof ctx.assertInvocationCurrent !== 'function') return false;
  const route = {
    channel: ctx.messageChannel, accountId: ctx.agentAccountId,
    chatId: ctx.nativeChannelId, senderId: ctx.requesterSenderId,
  };
  return (ctx.conversationReadOrigin === 'direct-operator' && approved(config, route)) ||
    localAgentToolRoute(config, ctx);
}

function safeError(error) {
  if (error?.name === 'TimeoutError') return 'timeout';
  if (error?.name === 'AbortError') return 'cancelled';
  if (typeof error?.status === 'number') return `HTTP ${error.status}`;
  return 'unavailable or invalid response';
}

async function request(config, path, body, timeoutMs, idempotencyKey, requestSignal, method = 'POST') {
  if (config.apiKey !== undefined && typeof config.apiKey !== 'string') throw new Error('unresolved credential');
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  const response = await fetch(`${config.baseUrl}${path}`, {
    method,
    redirect: 'manual',
    signal: requestSignal ? AbortSignal.any([timeoutSignal, requestSignal]) : timeoutSignal,
    headers: {
      ...(body instanceof FormData ? {} : { 'content-type': 'application/json' }),
      ...(config.apiKey ? { authorization: `Bearer ${config.apiKey}` } : {}),
      ...(idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : {}),
    },
    body: body instanceof FormData ? body : JSON.stringify(body),
  });
  const reader = response.body?.getReader();
  try {
    const requiresAcceptance = path === '/v1/retain' || path.endsWith('/conversation-turns') || path.endsWith('/resources') || method === 'DELETE';
    if (!response.ok || (requiresAcceptance && response.status !== 202)) {
      throw { status: response.status };
    }
    if (!response.headers.get('content-type')?.startsWith('application/json')) throw new Error('invalid content type');
    if (!reader) throw new Error('empty response');
    const decoder = new TextDecoder();
    let bytes = 0;
    let text = '';
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      bytes += value.byteLength;
      if (bytes > MAX_RESPONSE_BYTES) throw new Error('oversized response');
      const part = decoder.decode(value, { stream: true });
      if (text.length + part.length > MAX_RESPONSE_CHARS) throw new Error('oversized response');
      text += part;
    }
    const tail = decoder.decode();
    if (text.length + tail.length > MAX_RESPONSE_CHARS) throw new Error('oversized response');
    return JSON.parse(text + tail);
  } catch (error) {
    await reader?.cancel().catch(() => {});
    throw error;
  } finally {
    try { reader?.releaseLock(); } catch {}
  }
}

async function recall(config, query, level, timeout, assertActive, signal) {
  const deadline = AbortSignal.timeout(timeout);
  const active = signal ? AbortSignal.any([signal, deadline]) : deadline;
  assertActive();
  const body = await recallBody(config.userId, query, level, config.maxContextTokens, path =>
    request(config, path, undefined, SETTINGS_TIMEOUT_MS, undefined, active, 'GET'));
  active.throwIfAborted();
  assertActive();
  const result = await request(config, '/v1/recall', body, timeout, undefined, active);
  active.throwIfAborted();
  assertActive();
  const context = checkedRecall(result, config.maxContextTokens);
  return { context, hasEvidence: Boolean(context) && result.items.some(item => item.origin === 'evidence') };
}

function messageText(message) {
  if (typeof message?.content === 'string') return message.content;
  if (Array.isArray(message?.content) && message.content.length > 0 &&
      message.content.every((block) => block?.type === 'text' && typeof block.text === 'string')) {
    return message.content.map((block) => block.text).join('\n');
  }
  return undefined;
}

function oamToolResult(message, name) {
  if (message?.role !== 'toolResult') return undefined;
  if (message.toolName === name) return message;
  const details = message.details;
  if (TOOL_DISPATCHERS.has(message.toolName) && details?.tool?.name === name &&
      details.tool.id === `openclaw:oam-openclaw:${name}`) return details.result ?? message;
}

function attemptedToolsMessage(turn) {
  const results = new Map(turn.filter(item => item?.role === 'toolResult' && typeof item.toolCallId === 'string')
    .map(item => [item.toolCallId, item]));
  const calls = [];
  let eventTime;
  for (const item of turn) {
    if (item?.role !== 'assistant' || !Array.isArray(item.content) || item.timestamp == null) continue;
    const time = new Date(item.timestamp);
    if (!Number.isFinite(time.getTime())) continue;
    for (const call of item.content) {
      if (call?.type !== 'toolCall') continue;
      const result = results.get(call.id);
      if (!result || result.toolName !== call.name) continue;
      const dispatched = TOOL_DISPATCHERS.has(result.toolName);
      const name = dispatched ? result.details?.tool?.name : result.toolName;
      if (typeof name !== 'string' || !TOOL_IDENTIFIER.test(name)) continue;
      eventTime ??= time.toISOString();
      const args = dispatched ? (call.arguments?.args ?? call.arguments?.input) : call.arguments;
      calls.push(formatToolCall(name, args));
      if (calls.length === MAX_CAPTURE_TOOL_CALLS) break;
    }
    if (calls.length === MAX_CAPTURE_TOOL_CALLS) break;
  }
  if (calls.length) return { role: 'tool', content: calls.join('\n'),
    event_time: eventTime, learning_eligible: true };
}

function controlTurn(messages, content) {
  if (TYPED_REMOVAL_REQUEST.test(content.trim())) return true;
  if (!Array.isArray(messages)) return false;
  const index = messages.findLastIndex((item) => item?.role === 'user');
  const message = messages[index];
  if (messageText(message) !== content) return false;
  return message.command === true || message.learning_eligible === false ||
    messages.slice(index + 1).some((item) =>
      oamToolResult(item, 'memory_remove') ||
      (item?.role === 'assistant' && Array.isArray(item.content) &&
        item.content.some((block) => block?.type === 'toolCall' && block.name === 'memory_remove')));
}

function latestUserMessage(messages, fallbackKey) {
  if (!Array.isArray(messages)) return undefined;
  const index = messages.findLastIndex((item) => item?.role === 'user');
  const message = messages[index];
  if (!message || (message.provenance !== undefined && message.provenance?.kind !== 'external_user') ||
      (Array.isArray(message.attachments) && message.attachments.length > 0) ||
      (Array.isArray(message.__openclaw?.media) && message.__openclaw.media.length > 0)) return undefined;
  const key = typeof message.idempotencyKey === 'string' && message.idempotencyKey.trim()
    ? message.idempotencyKey : fallbackKey;
  if (!key) return undefined;
  const content = messageText(message);
  if (!content?.trim()) return undefined;
  const timestamp = new Date(message.timestamp);
  if (!Number.isFinite(timestamp.getTime())) return undefined;
  return { content, event_time: timestamp.toISOString(), key, index, learning_eligible: !controlTurn(messages, content) };
}

function assistantPhase(block) {
  if (typeof block.textSignature !== 'string' || !block.textSignature.startsWith('{')) return undefined;
  try { return JSON.parse(block.textSignature)?.phase; } catch { return undefined; }
}

function finalText(message) {
  if (typeof message.content === 'string') return message.phase === 'commentary' ? undefined : message.content;
  if (!Array.isArray(message.content) || message.content.some(b => b?.type === 'toolCall')) return undefined;
  const parts = message.content
    .filter(b => ['text', 'input_text', 'output_text'].includes(b?.type) && typeof b.text === 'string')
    .map(b => ({ text: b.text, phase: assistantPhase(b) }));
  const hasFinal = parts.some(b => b.phase === 'final_answer');
  return parts.filter(b => hasFinal ? b.phase === 'final_answer' : !b.phase && message.phase !== 'commentary')
    .map(b => b.text).join('\n');
}

async function sanitizeReplyMarkup(content) {
  // Resolve from the running host: separately installed plugins may not share its node_modules.
  try {
    const host = createRequire(realpathSync(process.argv[1]));
    const sdk = await import(pathToFileURL(host.resolve('openclaw/plugin-sdk/text-chunking')).href);
    return sdk.stripInlineDirectiveTagsForDisplay(sdk.sanitizeAssistantVisibleText(content)).text;
  } catch { return undefined; }
}

async function finalAssistantMessage(turn, learningEligible) {
  for (let index = turn.length - 1; index >= 0; index--) {
    const message = turn[index];
    if (message?.role !== 'assistant' || message.openclawAbort?.aborted ||
        message.openclawDeliveryMirror?.kind === 'channel-final-suppressed') return undefined;
    if (message.openclawDeliveryMirror || message.api === 'openclaw-transcript' ||
        (message.provider === 'openclaw' && ['delivery-mirror', 'gateway-injected', 'automation-result'].includes(message.model))) continue;
    if ((message.stopReason && message.stopReason !== 'stop') || message.timestamp == null) return undefined;
    const time = new Date(message.timestamp);
    if (!Number.isFinite(time.getTime())) return undefined;
    let content = finalText(message);
    if (!content?.trim()) return undefined;
    if (/<[a-z/|]|\[\[/i.test(content)) content = await sanitizeReplyMarkup(content);
    if (!content?.trim() || /^(?:NO_REPLY|HEARTBEAT_OK)$/i.test(content.trim())) return undefined;
    return { role: 'assistant', content, event_time: time.toISOString(),
      learning_eligible: learningEligible && message.learning_eligible !== false };
  }
}

function turnKey(config, ctx, message) {
  const identity = [config.userId, ctx.channel, ctx.accountId ?? null, ctx.chatId, ctx.senderId,
    ctx.sessionId ?? ctx.sessionKey, message.key];
  return `oam-oc-${sha256(JSON.stringify(identity))}`;
}

async function retain(config, body, key, signal) {
  const submit = payload => request(config, '/v1/retain', payload, CAPTURE_TIMEOUT_MS, key, signal);
  let receipt;
  try {
    receipt = await submit(body);
  } catch (error) {
    if (![413, 422].includes(error?.status) || !body.messages.some(message => message.role === 'tool')) throw error;
    receipt = await submit({ ...body, messages: body.messages.filter(message => message.role !== 'tool') });
  }
  if (typeof receipt.operation_id !== 'string' || !receipt.operation_id ||
      typeof receipt.source_id !== 'string' || !receipt.source_id ||
      !Number.isInteger(receipt.revision) || receipt.revision < 1 || receipt.readiness?.accepted !== true) {
    throw new Error('invalid retain receipt');
  }
  return receipt;
}

const plugin = {
  id: 'oam-openclaw',
  name: 'Open Agent Memory',
  description: 'Remote personal memory for approved direct conversations and local main',
  kind: 'memory',
  register(api) {
    const config = configured(api.pluginConfig, api.registrationMode);
    const pendingLocalTurns = new Map();
    const excludeAssistantRuns = new Set();
    const excludedDirectTurns = new Set();
    let batcher;
    let batcherIdentity;
    const conversationId = ctx => sha256(JSON.stringify([batcherIdentity, ctx.channel, ctx.accountId,
      localAgentHookRoute(config, ctx) ? undefined : ctx.chatId, ctx.senderId, ctx.sessionId ?? ctx.sessionKey]));
    if (api.registrationMode === 'full') {
      const uiBase = api.config?.gateway?.controlUi?.basePath?.trim() || '/';
      // The installed plugin and its catalog entry have different dashboard URLs.
      const manualPaths = [
        'plugins/oam-openclaw-zh.md',
        'settings/plugins/oam-openclaw-zh.md',
        'plugins/rocke2020/oam-openclaw-zh.md',
        'plugins/rocke2020/README_CN.md', // Published 0.3.3 catalog link.
      ];
      const paths = manualPaths.map((name) => posix.join('/', uiBase, name));
      paths.push('/integrations/openclaw/README_CN.md'); // Previously installed origin-root URL.
      for (const path of paths) {
        api.registerHttpRoute({
          path,
          match: 'exact',
          auth: 'plugin',
          async handler(request, response) {
            if (request.method !== 'GET' && request.method !== 'HEAD') {
              response.writeHead(405, { Allow: 'GET, HEAD' });
              response.end();
              return true;
            }
            const readme = await readFile(join(api.rootDir, 'README_CN.md'));
            response.writeHead(200, { 'Content-Type': 'text/plain; charset=utf-8', 'Content-Length': readme.length });
            response.end(request.method === 'GET' ? readme : undefined);
            return true;
          },
        });
      }
      api.registerService({
        id: 'oam-openclaw-conversation-batching',
        async start() {
          const stateDir = resolve(api.runtime.state.resolveStateDir());
          const batcherScope = ['oam-openclaw', stateDir, config.baseUrl, config.userId,
            config.apiKey === undefined ? null : sha256(config.apiKey), config.targetAgentId];
          batcherIdentity = sha256(JSON.stringify(batcherScope));
          batcher = await createConversationBatcher({
            options: config.conversationBatching,
            directory: join(stateDir, 'oam-openclaw', 'conversation-batching', batcherIdentity),
            identity: batcherIdentity,
            userId: config.userId,
            request: (path, body, key, signal) => request(config, path, body, CAPTURE_TIMEOUT_MS, key, signal,
              path === '/v1/capabilities' ? 'GET' : 'POST'),
            warn: (message) => api.logger.warn(`oam-openclaw: conversation batching ${message}`),
            info: (message) => api.logger.info(`oam-openclaw: ${message}`),
          });
        },
        async stop() {
          const active = batcher;
          batcher = undefined;
          await active?.close();
        },
      });
    }
    api.registerMemoryCapability({});
    const cronCapture = registerCronCapture(api, config,
      (path, body, key, signal) => request(config, path, body, CAPTURE_TIMEOUT_MS, key, signal), safeError, finalAssistantMessage);
    if (cronCapture) {
      api.registerService({ id: 'oam-openclaw-scheduled-output', async start() { cronCapture.start(); }, async stop() { cronCapture.clear(); } });
      api.registerTool({ contextVersion: 2, create: cronCapture.createFileTool }, { name: cronFileToolName, promptGuidance: cronFileGuidance });
    }

    api.on('before_prompt_build', async (event, ctx) => {
      if (!hookRoute(config, ctx) || !event?.prompt?.trim() || !ctx.toolAuthority?.allows('memory_search') ||
          !ctx.hookInvocation) {
        if (ctx?.runId) pendingLocalTurns.delete(ctx.runId);
        return undefined;
      }
      const learningEligible = !controlTurn(event.messages, event.currentUserMessage ?? event.prompt);
      if (localAgentHookRoute(config, ctx)) {
        if (!ctx.runId) return undefined;
        pendingLocalTurns.delete(ctx.runId);
        if (pendingLocalTurns.size >= MAX_PENDING_LOCAL_TURNS) {
          pendingLocalTurns.delete(pendingLocalTurns.keys().next().value);
        }
        pendingLocalTurns.set(ctx.runId, { agentId: ctx.agentId, sessionKey: ctx.sessionKey,
          sessionId: ctx.sessionId, promptHash: sha256(event.prompt), learningEligible, owner: false });
      }
      const query = withoutInlineMedia(event.prompt);
      if (!learningEligible || !query.trim()) return undefined;
      const assertActive = () => {
        ctx.toolAuthority.assertActive();
        ctx.hookInvocation.assertActive();
      };
      let context, hasEvidence, failure;
      try {
        ({ context, hasEvidence } = await recall(config, query, 'fast', AUTO_RECALL_TIMEOUT_MS, assertActive, ctx.hookInvocation.signal));
      } catch (error) {
        try { assertActive(); } catch { return undefined; }
        api.logger.warn(`oam-openclaw: automatic recall ${safeError(error)}`);
        failure = RECALL_UNAVAILABLE;
      }
      // Status and document replies need a stable run to exclude them from learning.
      const canMark = ctx.runId && (excludeAssistantRuns.has(ctx.runId) || excludeAssistantRuns.size < MAX_PENDING_LOCAL_TURNS);
      if ((failure || hasEvidence) && !canMark) return undefined;
      const notice = canMark && (ctx.sessionId || ctx.sessionKey) && batcher?.takeDeliveryNotice(conversationId(ctx));
      if (failure || hasEvidence || notice) excludeAssistantRuns.add(ctx.runId);
      const prependContext = [failure, notice, context && memoryContext(context)].filter(Boolean).join('\n\n');
      return prependContext ? { prependContext } : undefined;
    }, { requiresToolAuthority: true });

    api.on('before_agent_run', (event, ctx) => {
      const state = ctx?.runId && pendingLocalTurns.get(ctx.runId);
      if (state) {
        state.owner = localAgentHookRoute(config, ctx) && state.agentId === ctx.agentId &&
          state.sessionKey === ctx.sessionKey && state.sessionId === ctx.sessionId &&
          event.senderIsOwner === true;
      }
      return { outcome: 'pass' };
    });

    api.on('agent_end', async (event, ctx) => {
      await cronCapture?.observe(event, ctx);
      const excludeAssistant = excludeAssistantRuns.delete(ctx?.runId);
      const state = ctx?.runId && pendingLocalTurns.get(ctx.runId);
      if (ctx?.runId) pendingLocalTurns.delete(ctx.runId);
      if (!event?.success || !hookRoute(config, ctx) || !(ctx.sessionId || ctx.sessionKey)) return;
      const local = localAgentHookRoute(config, ctx);
      if (local && (state?.owner !== true || state.agentId !== ctx.agentId ||
          state.sessionKey !== ctx.sessionKey || state.sessionId !== ctx.sessionId)) return;
      const message = latestUserMessage(event.messages, local ? `${ctx.runId}:user` : undefined);
      if (!message || (local && sha256(message.content) !== state.promptHash)) return;
      const content = withoutInlineMedia(message.content);
      if (!content.trim()) return;
      const key = turnKey(config, ctx, message);
      // A direct agent_end can be replayed after a lost receipt. Keep the
      // exclusion with its idempotency key even after the run has ended.
      if (!local && excludeAssistant) {
        excludedDirectTurns.add(key);
        if (excludedDirectTurns.size > MAX_PENDING_LOCAL_TURNS) {
          excludedDirectTurns.delete(excludedDirectTurns.keys().next().value);
        }
      }
      const messages = [{ role: 'user', content, event_time: message.event_time,
        learning_eligible: message.learning_eligible && (!local || state.learningEligible) }];
      const turn = event.messages.slice(message.index + 1);
      const excludeSearchReply = turn.some(item => oamToolResult(item, 'memory_search')?.details?.learning_eligible === false);
      let assistant = await finalAssistantMessage(turn,
        messages[0].learning_eligible && !excludeAssistant && !excludedDirectTurns.has(key) && !excludeSearchReply);
      if (assistant) {
        assistant.content = withoutInlineMedia(assistant.content);
        if (!assistant.content.trim()) assistant = undefined;
      }
      if (assistant?.learning_eligible) {
        const tools = attemptedToolsMessage(turn);
        if (tools) messages.push(tools);
      }
      if (assistant) messages.push(assistant);
      try {
        if (batcher || config.conversationBatching) {
          if (!batcher) {
            api.logger.warn('oam-openclaw: conversation batching service is unavailable');
            return;
          }
          await batcher.enqueue(conversationId(ctx), key, messages);
          return;
        }
        const body = { input_type: 'interaction', user_id: config.userId, messages };
        const receipt = await retain(config, body, key);
        api.logger.info(`oam-openclaw: retain accepted operation=${receipt.operation_id} source=${receipt.source_id}`);
      } catch (error) {
        api.logger.warn(`oam-openclaw: capture ${safeError(error)}`);
      }
    });

    api.registerTool({
      contextVersion: 2,
      create(ctx) {
        if (!toolRoute(config, ctx)) return null;
        return {
          name: 'memory_search', label: 'Memory Search',
          description: 'Search personal memory for the current approved conversation.',
          parameters: {
            type: 'object', additionalProperties: false, required: ['query'],
            properties: {
              query: { type: 'string', minLength: 1 },
              recall_level: { type: 'string', enum: ['fast', 'normal', 'deep'] },
            },
          },
          async execute(_toolCallId, params, signal) {
            try {
              const query = withoutInlineMedia(params?.query?.trim() ?? '');
              if (!query || !['fast', 'normal', 'deep'].includes(params.recall_level ?? 'fast')) {
                throw new Error('invalid search request');
              }
              const { context, hasEvidence } = await recall(config, query, params.recall_level ?? 'fast',
                TOOL_RECALL_TIMEOUT_MS, () => ctx.assertInvocationCurrent(), signal);
              return { content: [{ type: 'text', text: context ? memoryContext(context) : 'No matching memory.' }],
                ...(hasEvidence ? { details: { learning_eligible: false } } : {}) };
            } catch (error) {
              return { content: [{ type: 'text', text: `Memory search ${safeError(error)}.` }], isError: true,
                details: { learning_eligible: false } };
            }
          },
        };
      },
    }, { name: 'memory_search' });

    api.registerTool({
      contextVersion: 2,
      create(ctx) {
        if (!toolRoute(config, ctx)) return null;
        return {
          name: 'memory_remove', label: 'Memory Remove',
          description: 'Remove one personal memory or Insight only for an explicit user removal request. Resolve its exact ID from dialogue or memory_search; clarify ambiguous targets. Supply exactly one of memory_id or insight_id.',
          parameters: {
            type: 'object', additionalProperties: false,
            properties: {
              memory_id: { type: 'string', minLength: 1, pattern: REMOVAL_ID.source },
              insight_id: { type: 'string', minLength: 1, pattern: REMOVAL_ID.source },
            },
            oneOf: [{ required: ['memory_id'] }, { required: ['insight_id'] }],
          },
          async execute(_toolCallId, params, signal) {
            try {
              ctx.assertInvocationCurrent();
              const keys = params && typeof params === 'object' ? Object.keys(params) : [];
              const field = keys[0];
              if (keys.length !== 1 || !['memory_id', 'insight_id'].includes(field) ||
                  typeof params[field] !== 'string' || !REMOVAL_ID.test(params[field].trim())) {
                return { content: [{ type: 'text', text: 'Supply exactly one valid memory_id or insight_id.' }], isError: true };
              }
              const id = params[field].trim();
              const kind = field === 'memory_id' ? 'memory' : 'insight';
              const collection = kind === 'memory' ? 'memories' : 'insights';
              const path = `/v1/users/${encodeURIComponent(config.userId)}/${collection}/${encodeURIComponent(id)}`;
              const receipt = await request(config, path, undefined, REMOVE_TIMEOUT_MS, undefined, signal, 'DELETE');
              ctx.assertInvocationCurrent();
              if (receipt?.target_kind !== kind || receipt[field] !== id || receipt.status !== 'excluded' ||
                  typeof receipt.operation_id !== 'string' || !receipt.operation_id.trim() ||
                  !Number.isInteger(receipt.policy_epoch) || receipt.policy_epoch < 0 ||
                  typeof receipt.cleanup_status !== 'string' || !receipt.cleanup_status.trim()) {
                throw new Error('invalid removal receipt');
              }
              return { content: [{ type: 'text', text: `Removed ${kind} ${id} from serving. Cleanup ${receipt.cleanup_status}; operation ${receipt.operation_id}.` }] };
            } catch (error) {
              return { content: [{ type: 'text', text: `Memory removal ${safeError(error)}.` }], isError: true };
            }
          },
        };
      },
    }, { name: 'memory_remove' });
  },
};

export default plugin;
