import { createHash, randomUUID } from 'node:crypto';
import { setupPersonalMemory, registerConfiguredStatus } from './personal-setup.mjs';
import { scheduledFileRules, scheduledReminder, scheduledFiles, observeScheduledFile, scheduledDocuments } from './scheduled-file.mjs';
import { publishScheduledResource, readImages, uploadAttachment } from './scheduled-resource.mjs';
import { checkedRecall, citationMap, citationReport, CITATION_GUIDANCE, CITATION_TIMEOUT_MS, distinctReferences, recalledReferences, memoryContext, recallBody, RECALL_UNAVAILABLE, SETTINGS_TIMEOUT_MS, withoutInlineMedia } from './memory-context.mjs';
import { homedir } from 'node:os';
import { basename, join } from 'node:path';
import { createConversationBatcher, formatToolCall, parseConversationBatching } from './conversation-batching.mjs';

export const name = 'oam-memory';
export const inject = ['sessions'];
const TIMEOUT_MS = 10000;
const MAX_CONTEXT_TOKENS = 18000;
const REMOVAL_ID = /^[A-Za-z0-9][A-Za-z0-9_-]*$/;
const MAX_CAPTURED_TOOL_CALLS = 20;
const MAX_TOOL_NAME_LENGTH = 128;
const UNSAFE_TOOL_NAME_CHAR = /[^A-Za-z0-9_-]/;

export function apply(ctx, input = {}) {
  if (input.reportMemoryCitations !== undefined && typeof input.reportMemoryCitations !== 'boolean') {
    throw new Error('reportMemoryCitations must be a boolean');
  }
  const baseUrl = input.baseUrl ?? process.env.OAM_DSH_URL;
  const userId = input.userId ?? process.env.OAM_DSH_USER_ID;
  const apiKey = input.apiKey ?? process.env.OAM_DSH_API_KEY;
  if (input.tenantId !== undefined || process.env.OAM_DSH_TENANT_ID !== undefined) {
    throw new Error('oam-memory no longer supports tenantId or OAM_DSH_TENANT_ID. Verify the target collection before removing the setting.');
  }
  if (![baseUrl, userId, apiKey].some(value => value !== undefined)) {
    return ctx.inject(['profileContext'], scope => setupPersonalMemory(scope, input, startMemory));
  }
  if (ctx.get?.('profileContext')) registerConfiguredStatus(ctx);
  return startMemory(ctx, {...input, baseUrl, userId, apiKey});
}

function startMemory(ctx, input, observe = undefined) {
  const {baseUrl, userId, apiKey} = input;
  const reportMemoryCitations = input.reportMemoryCitations ?? ((process.env.OAM_DSH_REPORT_MEMORY_CITATIONS ?? 'true') === 'true');
  if (!baseUrl || !userId) throw new Error('oam-memory requires OAM_DSH_URL and OAM_DSH_USER_ID');
  if (apiKey !== undefined && (typeof apiKey !== 'string' || !apiKey.trim())) throw new Error('OAM_DSH_API_KEY must be nonempty when supplied');
  const url = new URL(baseUrl);
  const loopback = ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname);
  if (url.username || url.password || url.search || url.hash || url.pathname !== '/' || (url.protocol !== 'https:' && !(url.protocol === 'http:' && loopback))) throw new Error('oam-memory requires a secure origin or loopback HTTP');
  const authHeaders = apiKey ? {authorization: `Bearer ${apiKey}`} : {};
  const contextLimit = input.maxContextTokens ?? MAX_CONTEXT_TOKENS;
  if (!Number.isSafeInteger(contextLimit) || contextLimit <= 0) throw new Error('invalid context limit');
  const fileRules = scheduledFileRules(input.scheduledOutputFiles);
  const pending = new Set();
  const turns = new WeakMap();
  const saving = new WeakMap();
  let attachments;
  ctx.inject(['attachments'], inner => {
    attachments = inner.attachments;
    return () => { attachments = undefined; };
  });
  const interactiveCancellation = new AbortController();
  let closed = false;
  const skip = session => !session || session.header?.origin === 'subagent';
  const log = (level, message) => ctx.logger?.[level]?.(`oam-memory: ${message}`);
  const safeError = error => error?.name === 'TimeoutError' ? 'timeout' : (/^HTTP \d{3}$/.test(error?.message ?? '') || error?.message === 'recall context exceeds host budget') ? error.message : 'unavailable or invalid response';
  async function request(path, body, key, signal, method = 'POST') {
    if (path === '/v1/capabilities') method = 'GET';
    const start = Date.now();
    const signals = [AbortSignal.timeout(TIMEOUT_MS)]; if (signal) signals.push(signal);
    const multipart = body instanceof FormData;
    const response = await fetch(new URL(path, url), {method, redirect:'error', signal:AbortSignal.any(signals), headers:{...(multipart ? {} : {'content-type':'application/json'}), ...authHeaders, ...(key ? {'Idempotency-Key':key} : {})}, body:multipart ? body : JSON.stringify(body)});
    if (!response.ok || (path === '/v1/capabilities' && response.status !== 200) || ((key || method === 'DELETE') && response.status !== 202)) {
      throw Object.assign(new Error(`HTTP ${response.status}`), {status: response.status});
    }
    const data = await response.json();
    if (path.endsWith('/conversation-turns') && data?.status === 'buffered' && typeof data.turn_id === 'string') observe?.buffered(key, data.turn_id);
    log('info', `${path} status=${response.status} duration_ms=${Date.now()-start}`);
    return data;
  }
  const batching = parseConversationBatching(input.conversationBatching);
  const batchDirectory = join(process.env.DSH_HOME || join(homedir(), '.dsh'), 'oam-conversations');
  const scope = JSON.stringify([url.origin, userId, apiKey === undefined ? null : createHash('sha256').update(apiKey).digest('hex')]);
  const batcher = createConversationBatcher({ options: batching, directory: batchDirectory, identity: scope, userId,
    request, warn: message => log('warn', message), info: message => log('info', message) });
  const digest = value => createHash('sha256').update(JSON.stringify(value)).digest('hex');
  const conversationId = session => digest(['dsh', url.origin, userId, batchDirectory, session.header.id]);
  async function recall(query, level, signal, includeRemovalIds = false) {
    const signals = [interactiveCancellation.signal, AbortSignal.timeout(TIMEOUT_MS)];
    if (signal) signals.push(signal);
    const recallSignal = AbortSignal.any(signals);
    const body = await recallBody(userId, query, level, contextLimit, path =>
      request(path, undefined, undefined, AbortSignal.any([recallSignal, AbortSignal.timeout(SETTINGS_TIMEOUT_MS)]), 'GET'));
    recallSignal.throwIfAborted();
    const result = await request('/v1/recall', body, undefined, recallSignal);
    recallSignal.throwIfAborted();
    const context = checkedRecall(result, contextLimit);
    const refs = context ? recalledReferences(result.items) : [];
    if (!context || !includeRemovalIds) return {context, refs, result};
    const targets = result.items.flatMap((item, index) => {
      const field = item?.kind === 'fact' ? 'memory_id' : item?.kind === 'insight' ? 'insight_id' : undefined;
      const id = item?.[field];
      return item?.origin === 'memory' && field && typeof id === 'string' && REMOVAL_ID.test(id) ? [`[${index + 1}] ${field}=${id}`] : [];
    });
    return {context: targets.length ? `${context}\n\nExact removal IDs for numbered context references:\n${targets.join('\n')}` : context, refs};
  }
  function track(task) {
    pending.add(task);
    task.finally(() => pending.delete(task));
    return task;
  }
  async function reportCitations(citations, content) {
    try {
      const body = citationReport(citations, content);
      if (!body) return;
      const path = `/v1/users/${encodeURIComponent(userId)}/memory-citations`;
      const receipt = await request(path, body, undefined, AbortSignal.timeout(CITATION_TIMEOUT_MS));
      if (receipt?.status !== 'recorded' || receipt.credited_units !== body.unit_ids.length) throw new Error('invalid receipt');
    } catch (error) {
      log('warn', `memory citations failed: ${safeError(error)}`);
    }
  }
  function recordRecall(current, refs, userId) {
    if (!current || refs?.length === 0) return;
    if (!refs || !userId || (current.refUser && current.refUser !== userId)) {
      current.excludeAssistant = true;
      return;
    }
    current.refUser = userId;
    current.refs.push(...refs);
  }
  function capabilities(current) {
    return current.capabilities ??= request('/v1/capabilities', undefined, undefined, AbortSignal.timeout(SETTINGS_TIMEOUT_MS))
      .catch(() => undefined);
  }
  async function uploadFiles(current, session, id, files) {
    const server = await capabilities(current);
    const seen = new Set();
    for (const file of files) {
      try {
        const hash = /^(?:sha256:)?([a-f0-9]{64})$/.exec(file?.attachmentId)?.[1];
        if (!hash || !attachments || server?.features?.resource_backed_facts !== true) throw new Error('attachment unavailable');
        if (seen.has(hash)) continue;
        seen.add(hash);
        const key = 'oam-dsh-file-' + digest([conversationId(session), id, hash]);
        const ref = await uploadAttachment({ request, capabilities: server, key, name: file.name, userId,
          async read(limit) {
            if (!Number.isSafeInteger(file.bytes) || file.bytes <= 0 || file.bytes > limit) throw new Error('invalid size');
            const data = Buffer.alloc(file.bytes);
            let size = 0;
            for await (const chunk of attachments.readFileStream(file, AbortSignal.timeout(TIMEOUT_MS))) {
              if (!(chunk instanceof Uint8Array) || chunk.byteLength > data.length - size) throw new Error('invalid chunk');
              data.set(chunk, size);
              size += chunk.byteLength;
            }
            if (size !== data.length || createHash('sha256').update(data).digest('hex') !== hash) throw new Error('invalid bytes');
            return data;
          },
        });
        current.documents.set(JSON.stringify(ref), ref);
      } catch (error) {
        current.excludeAssistant = true;
        log('warn', `attachment delivery failed: ${safeError(error)}`);
      }
    }
  }
  const text = message => message?.role === 'user' && message.source?.kind === 'user' && Array.isArray(message.content) ? withoutInlineMedia(message.content.filter(p => p.type === 'text' && typeof p.text === 'string').map(p => p.text).join('\n')).trim() : '';
  const isScheduleDelivery = message => message?.source?.kind === 'schedule' &&
    !message.content?.[0]?.text?.startsWith('[SCHEDULE CHANGE]\n');
  async function sendScheduledOutput(session, messageId, content, time, path, includePath) {
    const identity = [userId, session.header.id, messageId, time];
    if (includePath) identity.push(path);
    const key = createHash('sha256').update(JSON.stringify(identity)).digest('hex');
    const receipt = await publishScheduledResource({ request, userId, key, text: content,
      filename: path && basename(path), images: path && await readImages(path, content),
      createdAt: new Date(time).toISOString(), warn: message => log('warn', message) });
    log('info', `scheduled output accepted operation=${receipt.operation_id} source=${receipt.source_id}`);
  }
  async function publishScheduledOutput(current, session, reason) {
    const { scheduledFiles: files, assistant } = current;
    const outputs = files ? await scheduledDocuments(files, assistant, reason) : [];
    if (!outputs.length && reason.kind === 'completed' && assistant) {
      return sendScheduledOutput(session, current.scheduledMessageId, assistant.content, assistant.time);
    }
    for (const output of outputs) {
      try {
        const content = await output.read();
        if (content === undefined) {
          log('warn', 'scheduled output skipped: could not verify local document');
          continue;
        }
        // Preserve the identity of a single completed reply and of legacy configured recovery.
        const includePath = reason.kind === 'completed' ? outputs.length > 1 : output.path !== files.configuredPath;
        await sendScheduledOutput(session, files.messageId, content, output.time, output.path, includePath);
      } catch (error) {
        log('warn', `schedule capture failed: ${safeError(error)}`);
      }
    }
  }
  ctx.on('agent/pre-step', async ({agent, signal, turn}, next) => {
    const current = turns.get(agent?.session);
    const decision = await next();
    if (closed || skip(agent?.session) || signal.aborted || decision.kind !== 'enter') return decision;
    const reminders = decision.messages.filter(isScheduleDelivery);
    if (reminders.length === 1 && scheduledReminder(reminders[0]) && !decision.messages.some(message => message?.source?.kind === 'user')) {
      const guidance = 'If this job writes a finished local text file for the user and the present tool is available, call present for that file as soon as it is final, before optional follow-up work. When writing the final version, you can request write and present in that order in the same tool batch. Continue to return the requested final reply.';
      return { ...decision, messages: [...decision.messages, {
        id: randomUUID(), role: 'user', source: { kind: 'plugin:oam-memory', form: 'scheduled-delivery' },
        content: [{ type: 'text', text: guidance }],
      }] };
    }
    const query = decision.messages.map(text).filter(Boolean).join('\n\n');
    if (!query) return decision;
    if (reportMemoryCitations && current) {
      if (current.recalled) current.ambiguousCitations = true;
      current.recalled = true;
    }
    const sessionId = agent.session.header?.id;
    let context, refs, failure, result;
    try {
      ({context, refs, result} = await recall(query, 'fast', signal));
    } catch (error) {
      if (signal.aborted || closed) return decision;
      log('warn', `recall failed: ${safeError(error)}`);
      failure = RECALL_UNAVAILABLE;
    }
    if (signal.aborted || closed) return decision;
    if (turns.get(agent.session) !== current) return decision;
    const notice = batcher?.takeDeliveryNotice(conversationId(agent.session));
    let citations;
    if (reportMemoryCitations && current && !current.ambiguousCitations && context && !notice && !current.scheduled &&
        typeof sessionId === 'string' && sessionId.trim() && Number.isSafeInteger(turn) && turn === current.turn) {
      const users = decision.messages.filter(message => message?.source?.kind === 'user');
      const [user] = users;
      if (users.length === 1 && typeof user.id === 'string' && user.id.trim() && !user.command && user.learning_eligible !== false) {
        citations = citationMap(result, context);
        if (citations) current.citation = { citations, sessionId, messageId: user.id, query };
      }
    }
    const content = [failure, notice, citations && CITATION_GUIDANCE, context && memoryContext(context)].filter(Boolean).join('\n\n');
    if (!content) return decision;
    if (current && (failure || notice)) current.excludeAssistant = true;
    if (context) recordRecall(current, refs, decision.messages.findLast(message => text(message))?.id);
    return {...decision, messages:[...decision.messages, {
      id:randomUUID(), role:'user', content:[{type:'text',text:content}],
      source:{kind:'plugin:oam-memory', form:context ? 'recall' : 'status'},
    }]};
  }, {prepend:true});
  ctx.on('tools/result', exec => {
    if (exec.host !== undefined || exec.environment !== undefined) {
      turns.get(exec.agent?.session)?.scheduledFiles?.pending.delete(exec.callId);
    }
  });
  ctx.on('session/event', (session, event) => {
    if (closed || skip(session)) return;
    if (event.type === 'turn/start') {
      turns.set(session, {turn:event.data?.turn,messages:[],toolCalls:[],refs:[],documents:new Map(),learningEligible:true,excludeAssistant:false});
      return;
    }
    const current = turns.get(session);
    if (!current) return;
    if (current.scheduledFiles && !current.human && event.data?.turn === current.turn) {
      observeScheduledFile(current.scheduledFiles, event);
    }
    if (event.type === 'tool/call') {
      const name = event.data?.name;
      if (name === 'memory_remove') current.learningEligible = false;
      if (name === 'memory_search') current.ambiguousCitations = true;
      if (current.capturableUser && !current.scheduled && !current.assistant && Number.isSafeInteger(current.turn) &&
          event.data?.turn === current.turn && typeof event.time === 'number' && Number.isFinite(new Date(event.time).getTime()) &&
          typeof name === 'string' && name.length > 0 && name.length <= MAX_TOOL_NAME_LENGTH &&
          !UNSAFE_TOOL_NAME_CHAR.test(name) && current.toolCalls.length < MAX_CAPTURED_TOOL_CALLS) {
        current.toolCalls.push({line:formatToolCall(name, event.data.arguments),time:event.time});
      }
      return;
    }
    if (event.type === 'user/message') {
      if (event.data?.source?.kind === 'schedule') {
        // DSH injects job-change notices with the same source as actual reminders.
        if (isScheduleDelivery(event.data)) {
          current.scheduledFiles = current.sawReminder ? undefined : scheduledFiles(scheduledReminder(event.data), fileRules);
          current.sawReminder = true;
        }
        current.scheduled = true;
        current.scheduledMessageId = event.data.id;
        current.assistant = undefined;
      }
      const content = text(event.data);
      if (event.data?.source?.kind === 'user' && event.data.role === 'user') {
        if (current.human) current.ambiguousCitations = true;
        current.human = true;
        const parts = Array.isArray(event.data.content) ? event.data.content : [];
        const files = parts.filter(part => part.type === 'file').map(part => ({...part.attachment}));
        if (parts.some(part => part.type === 'image')) current.excludeAssistant = true;
        if (files.length) {
          const id = event.data.id;
          if (typeof id !== 'string' || !id.trim() || !session.header?.id || !Number.isSafeInteger(current.turn) ||
              !current.learningEligible || event.data.command === true ||
              event.data.learning_eligible === false || current.scheduled) current.excludeAssistant = true;
          else {
            if (current.fileUser && current.fileUser !== id) current.excludeAssistant = true;
            current.fileUser = id;
            current.upload = track(Promise.resolve(current.upload).then(() => uploadFiles(current, session, id, files)));
          }
        }
        current.assistant = undefined;
        current.toolCalls.length = 0;
        current.capturableUser = Boolean(content && event.data.id && Number.isFinite(event.time));
      }
      if (event.data?.command === true || event.data?.learning_eligible === false) current.learningEligible = false;
      if (content && event.data.id && Number.isFinite(event.time)) current.messages.push({id:event.data.id,role:'user',content,time:event.time,learningEligible:event.data.learning_eligible !== false && event.data.command !== true});
      return;
    }
    if (event.type === 'assistant/message') {
      // DSH commits one message per model step, including tool calls and interrupted prefixes.
      // Only the last complete step without tool calls is a final visible reply.
      current.assistant = undefined;
      const message = event.data?.message;
      if (event.data?.interrupted || message?.role !== 'assistant' || !Array.isArray(message.content) ||
          message.content.some(part => part.type === 'tool-call') || !Number.isFinite(event.time)) return;
      let content = message.content.filter(part => part.type === 'text' && typeof part.text === 'string').map(part => part.text).join('\n');
      if (!current.scheduled) content = withoutInlineMedia(content);
      if (content.trim() && current.scheduled) current.sawFinalReply = true;
      if (content.trim()) current.assistant = {role:'assistant',content,time:event.time,turn:event.data.turn,learningEligible:message.learning_eligible !== false && event.data.learning_eligible !== false};
      return;
    }
    if (event.type !== 'turn/end') return;
    turns.delete(session);
    if (current.scheduled) {
      const reason = event.data?.reason?.kind;
      if (current.human) return;
      if (current.scheduledFiles && (!Number.isSafeInteger(current.turn) || event.data.turn !== current.turn ||
          (current.assistant && current.assistant.turn !== current.turn))) return;
      if (reason === 'completed' || (reason === 'error' && current.scheduledFiles && !current.sawFinalReply)) {
        const task = publishScheduledOutput(current, session, event.data.reason)
          .catch(error => log('warn', `schedule capture failed: ${safeError(error)}`)).finally(() => pending.delete(task));
        pending.add(task);
      }
      return;
    }
    if (event.data?.reason?.kind !== 'completed' || !current.messages.length) return;
    // Keep completed turns in session order while a receipt is still pending.
    const prior = saving.get(session);
    if (!prior && !current.upload && !current.refs.length) return saveTurn(current, session, event);
    const task = track(Promise.resolve(prior).then(async () => {
      await current.upload;
      if (current.refs.length && (await capabilities(current))?.features?.resource_backed_facts !== true) current.excludeAssistant = true;
      saveTurn(current, session, event);
    }).catch(error => log('warn', `capture failed: ${safeError(error)}`)));
    saving.set(session, task);
    task.finally(() => { if (saving.get(session) === task) saving.delete(session); });
  });
  function saveTurn(current, session, event) {
    const messages = current.messages.map(message => ({
      role: message.role, content: message.content, event_time: new Date(message.time).toISOString(),
      learning_eligible: current.learningEligible && message.learningEligible,
    }));
    if (current.assistant && current.capturableUser) {
      const refs = [...distinctReferences(current.refs), ...current.documents.values()];
      const id = current.messages.at(-1).id;
      const sameTurn = current.assistant.turn === current.turn && event.data.turn === current.turn;
      if (refs.length && (!Number.isSafeInteger(current.turn) || !sameTurn || (current.fileUser && current.fileUser !== id) ||
          (current.refUser && current.refUser !== id))) current.excludeAssistant = true;
      const learningEligible = current.learningEligible && current.assistant.learningEligible && !current.excludeAssistant;
      // The host appends the user message after pre-step, even for plain memory with no Resource refs.
      const citation = current.citation;
      if (learningEligible && sameTurn && citation && !current.ambiguousCitations && session.header?.id === citation.sessionId &&
          current.messages.length === 1 && citation.messageId === id && citation.query === current.messages[0].content) {
        track(reportCitations(citation.citations, current.assistant.content));
      }
      if (learningEligible && current.toolCalls.length && sameTurn) {
        messages.push({
          role: 'tool',
          content: current.toolCalls.map(call => call.line).join('\n'),
          event_time: new Date(current.toolCalls[0].time).toISOString(),
          learning_eligible: true,
        });
      }
      messages.push({
        role: 'assistant', content: current.assistant.content, event_time: new Date(current.assistant.time).toISOString(),
        learning_eligible: learningEligible,
        ...(learningEligible && refs.length ? {resource_refs: refs} : {}),
      });
    }
    if (batcher) {
      const conversation = conversationId(session);
      const key = `oam-dsh-${digest([conversation, event.data.turn ?? current.messages[0].id])}`;
      try {
        batcher.enqueue(conversation, key, messages);
        observe?.saving(key, () => batcher.deliveryPaused(conversation));
      } catch (error) {
        const reason = ['conversation buffer is full', 'conflicting conversation turn'].includes(error?.message) ? error.message : 'outbox unavailable';
        observe?.failed(key);
        log('warn', `conversation capture failed (${reason})`);
      }
      return;
    }
    const key = createHash('sha256').update(JSON.stringify([userId,session.header.id,current.messages[0].id])).digest('hex');
    const body = {input_type:'interaction',user_id:userId,messages};
    const task = request('/v1/retain',body,key).catch(error => {
      if (error?.status !== 413 && error?.status !== 422) throw error;
      const originalMessages = messages.filter(message => message.role !== 'tool');
      if (originalMessages.length === messages.length) throw error;
      return request('/v1/retain', {...body, messages: originalMessages}, key);
    }).then(receipt => {
      if (!receipt.operation_id || !receipt.source_id || !Number.isInteger(receipt.revision) || receipt.readiness?.accepted !== true) throw new Error('invalid retain receipt');
      log('info', `retain accepted operation=${receipt.operation_id} source=${receipt.source_id}`);
    }).catch(error => log('warn', `retain failed: ${safeError(error)}`)).finally(() => pending.delete(task));
    pending.add(task);
  }
  ctx.inject(['tools'], inner => inner.tools.register({name:'memory_search', description:'Search the configured user memory for cited evidence.', parameters:{type:'object',properties:{query:{type:'string'},recall_level:{type:'string',enum:['fast','normal','deep']}},required:['query'],additionalProperties:false}, output:{schema:{type:'string'},render:(_args,value)=>[{type:'text',text:value}]}, async execute(args, exec) {
    if (closed || skip(exec?.agent?.session)) return 'Memory search unavailable for this session.';
    const current = turns.get(exec.agent.session);
    if (current) current.ambiguousCitations = true;
    const userMessageId = current?.messages.at(-1)?.id;
    const query = typeof args?.query === 'string' && withoutInlineMedia(args.query);
    if (!query || !query.trim() || !['fast','normal','deep'].includes(args.recall_level ?? 'fast')) {
      if (current) current.excludeAssistant = true;
      return 'Invalid memory search request.';
    }
    try {
      const {context, refs} = await recall(query, args.recall_level ?? 'fast', exec.signal, true);
      if (turns.get(exec.agent.session) !== current) throw new Error('stale search');
      recordRecall(current, refs, userMessageId);
      return context ? memoryContext(context) : 'No matching memory.';
    } catch {
      if (current) current.excludeAssistant = true;
      log('warn', 'search failed');
      throw new Error('Memory search unavailable.');
    }
  }}, {when: ({agent}) => !closed && !skip(agent?.session)}));
  ctx.inject(['tools'], inner => inner.tools.register({
    name:'memory_remove',
    description:'Remove one personal memory or Insight only for an explicit user removal request. Resolve its exact ID from dialogue or memory_search; clarify ambiguous targets. Supply exactly one of memory_id or insight_id.',
    parameters:{type:'object',properties:{memory_id:{type:'string',minLength:1,pattern:REMOVAL_ID.source},insight_id:{type:'string',minLength:1,pattern:REMOVAL_ID.source}},oneOf:[{required:['memory_id']},{required:['insight_id']}],additionalProperties:false},
    output:{schema:{type:'string'},render:(_args,value)=>[{type:'text',text:value}]},
    async execute(args, exec) {
      if (closed || skip(exec?.agent?.session)) throw new Error('Memory removal unavailable for this session.');
      const current = turns.get(exec.agent.session);
      if (current) current.learningEligible = false;
      const keys = args && typeof args === 'object' ? Object.keys(args) : [];
      const field = keys[0];
      if (keys.length !== 1 || !['memory_id','insight_id'].includes(field) || typeof args[field] !== 'string' || !REMOVAL_ID.test(args[field].trim())) throw new Error('Supply exactly one valid memory_id or insight_id.');
      const id = args[field].trim();
      const kind = field === 'memory_id' ? 'memory' : 'insight';
      const collection = kind === 'memory' ? 'memories' : 'insights';
      const signal = exec.signal ? AbortSignal.any([exec.signal,interactiveCancellation.signal]) : interactiveCancellation.signal;
      try {
        const receipt = await request(`/v1/users/${encodeURIComponent(userId)}/${collection}/${encodeURIComponent(id)}`, undefined, undefined, signal, 'DELETE');
        if (receipt?.target_kind !== kind || receipt[field] !== id || receipt.status !== 'excluded' || typeof receipt.operation_id !== 'string' || !receipt.operation_id.trim() || !Number.isInteger(receipt.policy_epoch) || receipt.policy_epoch < 0 || typeof receipt.cleanup_status !== 'string' || !receipt.cleanup_status.trim()) throw new Error('invalid removal receipt');
        log('info', `removal excluded kind=${kind} target=${id}`);
        return `Removed ${kind} ${id} from serving.`;
      } catch (error) { log('warn', `removal failed: ${safeError(error)}`); throw new Error('Memory removal unavailable.'); }
    },
  }, {when: ({agent}) => !closed && !skip(agent?.session)}));
  ctx.effect(() => async () => {closed = true; interactiveCancellation.abort(); while (pending.size) await Promise.allSettled([...pending]); await batcher?.close();});
}
export default {name, inject, apply};
