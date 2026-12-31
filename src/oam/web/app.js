(() => {
  "use strict";

  const LANGUAGE_STORAGE_KEY = "oam-inspector-language";
  const bindings = new WeakMap();
  const msg = (key, params = {}) => ({ uiMessage: true, key, params });
  let language = "en";

  function translate(value) {
    if (typeof value === "function") return translate(value());
    if (!value?.uiMessage) return String(value ?? "");
    const template = INSPECTOR_LOCALES[language]?.[value.key] ?? value.key;
    return template.replace(/\{(\w+)\}/g, (_, key) => translate(value.params[key]));
  }

  function bind(node, attribute, value) {
    const marker = attribute === "textContent" ? "data-i18n" : `data-i18n-${attribute}`;
    if (value?.uiMessage || typeof value === "function") {
      if (!bindings.has(node)) bindings.set(node, new Map());
      bindings.get(node).set(attribute, value);
      node.setAttribute(marker, value.key || "");
    } else {
      bindings.get(node)?.delete(attribute);
      node.removeAttribute(marker);
    }
    if (attribute === "textContent") node.textContent = translate(value);
    else node.setAttribute(attribute, translate(value));
  }

  const setText = (node, value) => bind(node, "textContent", value);
  const setAttribute = (node, attribute, value) => bind(node, attribute, value);
  const viewLabel = (view, title = false) => {
    if (!title && ["memories", "insights", "resources"].includes(view)) return msg(view);
    return msg({
      home: "Home", resources: "Library", "profile-data": "Profile Data", profiles: "Profiles",
      memories: "Memories", originals: "Original evidence", insights: "Insights", retrieve: "Retrieved evidence", reflect: "Reflect",
      entities: "Entities", "request-logs": "Request Logs", configs: "Configs",
    }[view]);
  };
  const enumValues = new Set([
    "fact", "insight", "memory", "basic", "preferences", "patterns", "projects", "relationships",
    "experiences", "general_insights", "chat", "interaction", "evidence", "resource",
    "accepted", "queued", "pending", "running", "processing", "succeeded", "partial",
    "partial_failed", "failed_terminal", "failed", "cancelled", "current", "skipped",
    "ready", "missing", "blocked", "unavailable", "complete", "completed", "not_required",
    "fast", "mid", "deep", "normal", "user", "assistant", "system", "developer", "tool",
  ]);
  const enumLabel = (value) => enumValues.has(value) ? msg(value) : value;
  const recallLabels = { fast: "Fast", normal: "Normal", deep: "Deep" };
  const indexingLabels = { light: "Light", generative: "Generative" };
  const rankingLabels = { dense: "Semantic", lexical: "Lexical", graph: "Graph", temporal: "Temporal" };
  const configFields = {
    default_recall_level: "Default recall mode",
    fast_context_max_tokens: "Fast context budget (tokens)",
    normal_context_max_tokens: "Normal context budget (tokens)",
    deep_context_max_tokens: "Deep context budget (tokens)",
  };
  const indexingFields = {
    chunk_ingestion_target_estimated_tokens: "Chunk target (estimated tokens)",
    chunk_ingestion_max_estimated_tokens: "Chunk maximum (estimated tokens)",
    index_generation_token_budget: "Indexing generation budget (tokens)",
  };
  const libraryFields = {
    indexing_mode: "Indexing mode",
    generate_abstract: "Generate abstracts",
    pdf_markdown_method: "PDF reading method",
  };
  const configChoices = {
    default_recall_level: recallLabels,
    indexing_mode: { light: "Light (no generation)", generative: "Generative" },
    pdf_markdown_method: { local: "Local", vlm: "VLM", mineru: "MinerU" },
  };
  const batchingEnabled = "conversation_batching_enabled";
  const batchingIdle = "conversation_batching_idle_seconds";
  const batchingFields = {
    [batchingEnabled]: "Use conversation thresholds",
    conversation_batching_window_seconds: "Fixed window (seconds)",
    conversation_batching_max_turns: "Maximum turns",
    [batchingIdle]: "Idle timeout (minutes)",
    conversation_batching_max_estimated_tokens: "Maximum batch size (estimated tokens)",
  };
  const refreshModes = { incremental: "Incremental refresh", full: "Full refresh" };
  const packingModes = { standard: "Standard", compact: "Compact" };
  const profileChoices = { mode: refreshModes, refresh_mode: refreshModes, evidence_packing: packingModes };
  const policyFields = {
    mode: "Refresh mode",
    evidence_packing: "Evidence packing",
    refresh_after_consolidation: "Refresh after consolidation",
    min_refresh_interval_seconds: "Minimum refresh interval (seconds)",
    refresh_cron: "Refresh schedule (UTC cron)",
    full_refresh_cron: "Full refresh schedule (UTC cron)",
  };
  const profileFields = {
    enabled: "Profile enabled",
    max_input_tokens: "Maximum input tokens",
    max_memory_tokens: "Maximum memory tokens",
    max_response_tokens: "Maximum response tokens",
    max_content_bytes: "Maximum content size (bytes)",
    max_output_tokens: "Output target (tokens)",
    attempt_timeout_seconds: "Attempt timeout (seconds)",
    ...Object.fromEntries(Object.entries(policyFields).map(([key, name]) => [key === "mode" ? "refresh_mode" : key, name])),
    schedule_poll_seconds: "Schedule polling interval (seconds)",
    schedule_batch_size: "Schedule batch size",
  };

  function profileValue(key, value) {
    if (typeof value === "boolean") return msg(value ? "Enabled" : "Disabled");
    if (profileChoices[key]) return msg(profileChoices[key][value] || "Unavailable");
    if (key.endsWith("_cron")) return value || msg("Not scheduled");
    return value ?? msg("No limit");
  }

  function profileField(key, name, value, baseline, saved, change, global = false) {
    const field = global ? "profile_" + key : key;
    // A saved empty schedule disables inheritance. Only Reset sends null.
    const original = saved ? (value ?? "") : null;
    const choices = profileChoices[key];
    const checkbox = typeof value === "boolean";
    const control = element(choices ? "select" : "input");
    control.id = (global ? "operator-" : "profile-policy-") + field;
    control.name = field;
    if (choices) {
      for (const [id, title] of Object.entries(choices)) {
        const option = element("option", msg(title));
        option.value = id;
        control.append(option);
      }
    } else if (checkbox) control.type = "checkbox";
    else if (key.endsWith("_cron")) setAttribute(control, "placeholder", msg("Not scheduled"));
    else {
      control.type = "number";
      control.required = key !== "max_output_tokens";
      control.min = key === "min_refresh_interval_seconds" ? "0" : "1";
      control.max = ({schedule_poll_seconds: 3600, schedule_batch_size: 1000})[key] || Number.MAX_SAFE_INTEGER;
      if (key === "max_output_tokens") control.min = "1024";
      if (key === "attempt_timeout_seconds") {
        control.min = String(Number.MIN_VALUE);
        control.max = (2 ** 31 - 1) / 1000; // PostgreSQL statement_timeout in seconds.
        control.step = "any";
      }
      if (!control.required) setAttribute(control, "placeholder", msg("Inherit YAML default"));
    }
    const label = element("label", msg(name));
    label.htmlFor = control.id;
    const input = element("div", undefined, checkbox ? "config-input credential-visibility" : "config-input");
    input.append(...(checkbox ? [control, label] : [label, control]));
    const row = element("div", undefined, "config-setting");
    const note = element("p", undefined, "form-note");
    const reset = button(msg("Reset"), () => {
      display(baseline);
      update(null);
    });
    setAttribute(reset, "aria-label", msg(global ? "Reset {setting} to YAML default" : "Reset {setting}", { setting: msg(name) }));
    function display(next) {
      if (checkbox) control.checked = next;
      else control.value = next ?? "";
    }
    function update(next) {
      const custom = next !== null;
      reset.disabled = !custom && control.validity.valid;
      row.classList.toggle("custom", custom);
      const source = global ? (custom ? "Override active. YAML default is {value}" : "YAML default is {value}") : null;
      setText(note, source ? msg(source, {value: profileValue(key, baseline)}) :
        () => [custom && msg("Custom"), msg("Inherited"), profileValue(key, baseline)].filter(v => v !== false).map(translate).join(" · "));
      change(field, next === original ? undefined : next);
    }
    display(value);
    update(original);
    control.addEventListener("input", () => {
      const next = checkbox ? control.checked : control.type === "number" ?
        (control.value === "" ? null : control.valueAsNumber) : control.value.trim();
      update(next);
    });
    row.append(input, reset, note);
    if (key === "evidence_packing") {
      const hint = element("p", msg("Applies to incremental and full refreshes of the Default Profile with default instructions."), "form-note");
      hint.id = control.id + "-hint";
      control.setAttribute("aria-describedby", hint.id);
      row.append(hint);
    }
    return row;
  }

  function groupProfileSchedules(fields) {
    const schedules = fields.querySelectorAll('input[name$="_cron"]');
    if (!schedules.length) return;
    const group = element("div", undefined, "profile-schedules retrieval-fields");
    const hint = element("p", msg("For example, 0 3 * * * runs daily at 03:00 UTC. Clear a schedule to turn it off. Reset restores the inherited schedule."), "form-note");
    hint.id = fields.id + "-schedule-hint";
    for (const control of schedules) {
      control.setAttribute("aria-describedby", hint.id);
      group.append(control.closest(".config-setting"));
    }
    group.append(hint);
    fields.append(group);
  }

  // An explicit trigger suppresses the other inherited trigger. Preview that
  // effect without saving the inherited field as a second override.
  function previewProfileTriggers(fields, baseline, prefix = "") {
    const after = fields.querySelector(`[name="${prefix}refresh_after_consolidation"]`);
    const cron = fields.querySelector(`[name="${prefix}refresh_cron"]`);
    if (!after || !cron) return;
    const afterRow = after.closest(".config-setting");
    const cronRow = cron.closest(".config-setting");
    function preview() {
      const customAfter = afterRow.classList.contains("custom");
      const customCron = cronRow.classList.contains("custom");
      if (!customAfter) after.checked = baseline[after.name] && !(customCron && cron.value.trim());
      if (!customCron) cron.value = customAfter && after.checked ? "" : baseline[cron.name] ?? "";
    }
    for (const row of [afterRow, cronRow]) {
      row.addEventListener("input", preview);
      row.querySelector("button").addEventListener("click", preview);
    }
  }

  function validProfileTriggers(form, prefix = "") {
    if (form.elements.namedItem(prefix + "refresh_after_consolidation")?.checked &&
        form.elements.namedItem(prefix + "refresh_cron")?.value.trim()) {
      status(msg("Choose a schedule or refresh after consolidation."), true);
      return false;
    }
    return true;
  }

  const secondsPerMinute = 60;

  function idleMinutes(seconds) {
    const whole = Math.floor(seconds / secondsPerMinute);
    const remainder = seconds % secondsPerMinute;
    if (!remainder) return String(whole);
    const decimal = (remainder / secondsPerMinute).toFixed(8).slice(1).replace(/0+$/, "");
    return `${whole}${decimal}`;
  }

  function idleSeconds(minutes) {
    const parts = /^(\d*)(?:\.(\d+))?$/.exec(minutes);
    if (!parts) return NaN;
    // Keep the whole minutes exact even near the maximum safe seconds.
    const [, whole, fraction = "0"] = parts;
    return Number(BigInt(whole) * BigInt(secondsPerMinute) +
      BigInt(Math.round(Number(`0.${fraction}`) * secondsPerMinute)));
  }

  function configValue(key, value) {
    if (Object.hasOwn(configChoices[key] || {}, value)) return msg(configChoices[key][value]);
    if (typeof value === "boolean") return msg(value ? "Enabled" : "Disabled");
    if (key === batchingIdle) return idleMinutes(value);
    return value ?? msg("No limit");
  }
  const operatorSettingsPath = "/v1/operator/memory-settings";
  const operatorMonitoringPath = "/v1/operator/monitoring";
  const operationFailureLabels = { failed_terminal: "failed", partial_failed: "partial" };

  function insightTitle(item) {
    const title = item.kind === "insight" ? item.title || item.locator?.title || item.locator?.retrieval_text : null;
    return typeof title === "string" ? title.trim() : "";
  }

  function memoryDisplayItem(item) {
    const prefix = "Assistant: ";
    const stripPrefix = item.kind === "fact" && item.locator?.role === "assistant" && item.text?.startsWith(prefix);
    return {
      ...item,
      text: stripPrefix ? item.text.slice(prefix.length) : item.text,
      display_time: item.display_time || item.mentioned_at || item.source_created_at || item.created_at,
    };
  }

  function errorMessage(error) {
    const code = error.message || "Unknown";
    if (error instanceof TypeError) return msg("Unable to reach the service. Check the connection and try again.");
    if (code === "RecallUnavailable") return msg("Retrieval is currently unavailable ({code}).", { code });
    return msg("Request failed ({code}).", { code });
  }

  function supportedLanguage(value) {
    const locale = String(value || "").toLowerCase();
    const [base, ...subtags] = locale.split("-");
    if (base === "zh") {
      if (subtags.includes("hans")) return "zh-CN";
      if (subtags.some(tag => ["hant", "tw", "hk", "mo"].includes(tag))) return "zh-TW";
      return "zh-CN";
    }
    return base === "en" || Object.hasOwn(INSPECTOR_LOCALES, base) ? base : null;
  }

  function setLanguage(value, persist = false) {
    language = supportedLanguage(value) || "en";
    document.documentElement.lang = language;
    document.getElementById("language").value = language;
    for (const node of document.querySelectorAll("[data-i18n], [data-i18n-aria-label], [data-i18n-placeholder], [data-i18n-title], [data-i18n-alt]")) {
      for (const [attribute, message] of bindings.get(node) || []) bind(node, attribute, message);
    }
    if (persist) {
      try { localStorage.setItem(LANGUAGE_STORAGE_KEY, language); } catch (_) { /* Page-only preference when storage is disabled. */ }
    }
  }

  function initializeLanguage() {
    for (const node of document.querySelectorAll("[data-i18n]")) setText(node, msg(node.dataset.i18n));
    for (const attribute of ["aria-label", "placeholder"]) {
      for (const node of document.querySelectorAll(`[data-i18n-${attribute}]`)) setAttribute(node, attribute, msg(node.getAttribute(`data-i18n-${attribute}`)));
    }
    let saved;
    try { saved = localStorage.getItem(LANGUAGE_STORAGE_KEY); } catch (_) { /* Browser language remains available without storage. */ }
    const browserLanguage = (navigator.languages?.length ? navigator.languages : [navigator.language]).map(supportedLanguage).find(Boolean);
    setLanguage(supportedLanguage(saved) || browserLanguage || "en");
    document.getElementById("language").addEventListener("change", event => {
      setLanguage(event.target.value, true);
      renderCollectionUpdated();
    });
  }

  const byId = (id) => document.getElementById(id);
  const current = (generation) => generation === state.generation;
  const currentDetail = (generation, view, requestId) => current(generation) && view === state.view && requestId === state.detailRequest;
  const pendingResourceTitles = new Map();
  let pendingResourceListTitles = null;
  const state = {
    authMode: null,
    libraryImages: false,
    webLogin: null, // Unknown until capability discovery succeeds.
    directory: null,
    credential: "",
    operatorCredential: "",
    operatorSettings: null,
    operatorResets: new Set(),
    operatorProfileChanges: {},
    operatorConflict: false,
    operatorMonitoringPending: false,
    user: "",
    view: "memories",
    items: [],
    selectedItemKey: null,
    resourceExport: null,
    nextAfter: null,
    generation: 0,
    draftKey: null,
    profileRequest: 0,
    profileId: "user",
    savedProfiles: new Map([["user", null]]),
    profileListRequest: 0,
    profileRemovalPending: false,
    profilePolicyRequest: 0,
    profileChanges: {},
    detailRequest: 0,
    listRequest: 0,
    browsePath: null,
    libraryReturn: null,
    resourceLabels: [],
    resourceQuery: "",
    resourceType: "",
    resourceStatus: "",
    pendingListRequest: null,
    retrievalRequest: 0,
    defaultModeRequests: new WeakMap(),
    latestRetrieval: null,
    retrievalStorageKey: null,
    logErrorsOnly: false,
    logOffset: 0,
    collectionLayout: "table",
    collectionTotal: null,
    collectionCategory: "",
    collectionRole: "",
    collectionSourceId: "",
    collectionMemoryId: "",
    originalQuery: "",
    originalEpoch: null,
    originalPages: 0,
    originalReturn: null,
    originalPosition: null,
    linkRequest: null,
    entityLayout: "list",
    graphDispose: null,
    savedProfileInstruction: "",
    collectionUpdatedAt: {},
    profileUpdatedAt: null,
    profileRevision: null,
  };
  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined) setText(node, text);
    if (className) node.className = className;
    return node;
  }

  function status(message, isError = false) {
    const node = byId("status");
    setText(node, message);
    node.dataset.state = isError ? "error" : "info";
  }

  // First pages only. A connection owns both the results and any pending reads.
  const browseCache = new Map();
  const browseFreshMs = 60_000;
  const browseCacheLimit = 16;
  const basicPage = "memories?memory_type=basic";
  const insightPage = "memories?memory_type=insight";
  const statsPath = "memory-stats";
  const fresh = entry => entry?.data && Date.now() - entry.at < browseFreshMs;

  function browseRead(path, force = false) {
    const previous = browseCache.get(path);
    browseCache.delete(path);
    if (!force && (previous?.pending || fresh(previous))) {
      browseCache.set(path, previous);
      return previous;
    }
    const entry = { data: previous?.data, at: previous?.at, linkRequest: previous?.linkRequest };
    browseCache.set(path, entry);
    if (browseCache.size > browseCacheLimit) browseCache.delete(browseCache.keys().next().value);
    const active = () => browseCache.get(path) === entry;
    entry.pending = json(route(path), { shouldHandleUnauthorized: active }).then(data => {
      if (!active()) return;
      entry.data = data;
      entry.linkRequest = null;
      entry.at = Date.now();
    }).finally(() => { entry.pending = null; });
    return entry;
  }

  function invalidateLibrary(countChanged = false) {
    for (const path of browseCache.keys()) {
      if (path === "resources" || path.startsWith("resources?")) browseCache.delete(path);
    }
    if (countChanged) {
      browseCache.delete(statsPath);
      invalidateCollectionCount();
      if (state.view === "home") loadHome();
    }
  }

  function invalidateCollectionCount() {
    const row = byId("collection-picker-items").querySelector('li:has([aria-current="true"])');
    if (row) {
      pendingCounts.get(row)?.abort();
      delete row.dataset.countAt;
    }
  }

  function invalidateAfterRemoval() {
    browseCache.clear();
    invalidateCollectionCount();
    state.linkRequest = null;
    if (state.view === "home") loadHome();
  }

  function resetContent() {
    browseCache.clear();
    state.linkRequest = null;
    byId("home-content").replaceChildren();
    clearSourceMessages();
    disposeEntityGraph();
    closeEntity();
    state.generation += 1;
    state.defaultModeRequests = new WeakMap();
    state.latestRetrieval = null;
    byId("retrieval-views").hidden = true;
    state.retrievalStorageKey = null;
    state.items = [];
    state.selectedItemKey = null;
    state.nextAfter = null;
    state.draftKey = null;
    state.collectionSourceId = "";
    state.collectionMemoryId = "";
    state.originalQuery = "";
    state.originalEpoch = null;
    state.originalReturn = null;
    state.originalPosition = null;
    byId("original-search").reset();
    byId("memory-id-filter").reset();
    clearTimeout(resourceFilterTimer);
    state.resourceLabels = []; state.resourceQuery = "";
    state.resourceType = state.resourceStatus = "";
    state.libraryReturn = null;
    state.resourceExport = null;
    byId("resource-batch-upload").replaceChildren();
    byId("resource-batch-upload").hidden = true;
    byId("batch-upload").setAttribute("aria-expanded", "false");
    byId("resource-filters").reset();
    state.profileRequest += 1;
    state.profilePolicyRequest += 1;
    state.profileId = "user";
    state.profileRemovalPending = false;
    state.savedProfiles = new Map([["user", null]]);
    byId("saved-profile-list").replaceChildren();
    state.detailRequest += 1;
    state.listRequest += 1;
    byId("search-form").reset();
    byId("reflect-form").reset();
    byId("entity-search-form").reset();
    byId("log-filter-form").reset();
    setLogScope(false);
    state.logOffset = 0;
    byId("log-page-size").value = "10";
    setText(byId("log-total-calls"), "—");
    setText(byId("log-success-rate"), "—");
    setText(byId("request-scope"), "");
    setText(byId("log-page-summary"), "");
    byId("log-page-buttons").replaceChildren();
    state.requestScope = null;
    state.savedProfileInstruction = "";
    state.collectionUpdatedAt = {};
    state.profileUpdatedAt = null;
    state.profileRevision = null;
    byId("create-collection-dialog").close();
    byId("create-collection-form").reset();
    byId("create-profile-dialog").close();
    byId("create-profile-form").reset();
    byId("create-saved-profile").disabled = false;
    byId("cancel-create-profile").disabled = false;
    setText(byId("create-profile-error"), "");
    byId("profile-policy-settings").open = false;
    byId("profile-policy-scope").value = "profile";
    state.profileChanges = {};
    setText(byId("profile-policy-status"), "");
    byId("profile-policy-fields").replaceChildren();
    byId("profile-instruction").value = "";
    setText(byId("profile-instruction-status"), "");
    setText(byId("profile-default-prompt"), "");
    byId("profile-prompt-details").open = false;
    byId("profile-customization").open = false;
    byId("profile-refresh-mode").value = "incremental";
    byId("profile-packing-control").hidden = true;
    byId("profile-evidence-packing").value = "";
    byId("profile-use-default").hidden = true;
    byId("collection-updated").replaceChildren();
    byId("collection-updated").hidden = true;
    byId("item-list").replaceChildren();
    setText(byId("list-summary"), "");
    byId("detail").replaceChildren(element("p", msg("Select an item to inspect its source and readiness.")));
    byId("load-more").hidden = true;
    byId("workspace").hidden = true;
    byId("account").hidden = true;
    byId("switch-collection").hidden = true;
    byId("sign-out").hidden = false;
    byId("scope-label").hidden = false;
    setText(byId("scope-label"), "");
    setText(byId("switch-collection-label"), "");
    byId("switch-collection").removeAttribute("title");
    byId("scope-label").removeAttribute("title");
  }

  function clearSourceMessages() {
    closeAudioClip();
    clearPdfReader();
    clearResourceReads();
    if (retrievedImageUrl) {
      URL.revokeObjectURL(retrievedImageUrl);
      retrievedImageUrl = null;
    }
    byId("source-panel").hidden = true;
    byId("source-messages").replaceChildren();
    byId("workspace-grid").classList.remove("with-memory");
  }

  function route(suffix) {
    return `/v1/users/${encodeURIComponent(state.user)}/${suffix}`;
  }

  function request(path, options = {}) {
    if (state.webLogin && state.directory) return apiRequest(path, { ...options, session: true });
    const headers = new Headers(options.headers || {});
    if (state.webLogin) headers.set("X-OAM-Inspector", "personal");
    if (state.credential) headers.set("Authorization", `Bearer ${state.credential}`);
    return apiRequest(path, { ...options, headers });
  }

  async function apiRequest(path, { session = false, shouldHandleUnauthorized, ...options } = {}) {
    const directory = state.directory;
    const generation = state.generation;
    const headers = new Headers(options.headers);
    const response = await fetch(path, {
      ...options, headers, cache: "no-store", mode: "same-origin",
      credentials: state.webLogin && !session ? "omit" : "same-origin",
    });
    if (!response.ok) {
      let code = `HTTP ${response.status}`;
      try {
        const payload = await response.json();
        code = payload.detail?.code || code;
      } catch (_) {
        // The status code remains the safe error when a proxy returns non-JSON.
      }
      const error = new Error(code);
      error.status = response.status;
      const directoryDenied = response.status === 401 && directory && directory === state.directory &&
        (session || (directory.credential && headers.get("Authorization") === `Bearer ${directory.credential}`));
      // Recall uses the connected user's memory grant. Debug and write grants are separate.
      const recall = path === "/v1/recall";
      const collection = path.startsWith(route(""));
      const readingMemory = recall || path === route("memory-links") || path === route("evidence/search") || path === route("profile/generate") ||
        (!options.method && !path.startsWith(route("debug/")) && !path.startsWith(route("operations/")));
      const collectionDenied = !byId("workspace").hidden && (collection || recall) &&
        (response.status === 401 || (readingMemory && (code === "UserUnavailable" || response.status === 403)));
      if ((directoryDenied || collectionDenied) && current(generation) && !options.signal?.aborted &&
          (shouldHandleUnauthorized?.() ?? true)) {
        showConnection();
        showError(error);
      }
      throw error;
    }
    return response;
  }

  async function json(path, options) {
    return (await request(path, options)).json();
  }

  function button(text, action, className = "secondary") {
    const node = element("button", text, className);
    node.type = "button";
    node.addEventListener("click", action);
    return node;
  }

  function labelValue(label, value) {
    const row = element("div", undefined, "detail-row");
    row.append(element("strong", label), element("span", value ?? msg("Unavailable")));
    return row;
  }

  function showError(error) {
    status(errorMessage(error), true);
  }

  async function capabilities() {
    return (await apiRequest("/v1/capabilities")).json();
  }

  function showRecallDefault() {
    const option = byId("recall-level").querySelector('option[value=""]');
    showDefaultOption(option, "retrieval-settings", "default_recall_level", recallLabels);
  }

  async function showDefaultOption(option, path, key, labels) {
    // A reopened ZIP panel can reuse its select while an earlier read is still in flight.
    const view = state.view;
    const requestId = Symbol();
    state.defaultModeRequests.set(option, requestId);
    const active = () => option.isConnected && state.view === view && state.defaultModeRequests.get(option) === requestId;
    const label = value => setText(option, () => `${translate(value)} · ${translate(msg("Use collection default"))}`);
    label(msg("Loading settings…"));
    try {
      const settings = await json(route(path), { shouldHandleUnauthorized: active });
      const mode = settings.effective?.[key];
      if (active()) label(msg(Object.hasOwn(labels, mode) ? labels[mode] : "Unknown"));
    } catch (_) {
      if (active()) label(msg("Unknown"));
    }
  }

  async function loadUserConfigs() {
    const generation = state.generation;
    const requestId = ++state.detailRequest;
    const active = () => currentDetail(generation, "configs", requestId);
    const detail = byId("detail");
    const retrieval = element("div");
    const library = element("details");
    library.id = "library-settings";
    const deployment = element("div");
    detail.replaceChildren(retrieval, library, deployment);
    loadLibrarySettings(library, active);
    loadDeploymentSettings(deployment, active);
    await loadUserRetrievalSettings(retrieval, active);
  }

  async function loadDeploymentSettings(container, active) {
    try {
      const { limits, features, models } = await capabilities();
      if (!active() || !container.isConnected) return;
      if (limits?.profile) container.append(profileDefaultsSection(limits.profile, features));
      if (models) container.append(systemSettingsSection(models, limits?.index));
    } catch (error) {
      if (active() && container.isConnected) showError(error);
    }
  }

  function profileDefaultsSection(limits, features) {
    const section = element("details");
    section.id = "profile-defaults";
    section.append(element("summary", msg("Profile defaults")),
      element("p", msg("Applies to all users. Only administrators can edit these defaults."), "form-note"));
    const grid = element("div", undefined, "retrieval-fields");
    for (const [key, name] of Object.entries(profileFields)) {
      if (Object.hasOwn(limits, key)) grid.append(labelValue(msg(name), profileValue(key, limits[key])));
    }
    section.append(grid);
    if (features?.operator_memory_settings) {
      section.append(button(msg(features.administrator_memory_settings ? "Administrator sign-in" : "Operator sign-in"), () => signOut(true)));
    }
    return section;
  }

  function systemSettingsSection(models, indexLimits) {
    const section = element("details");
    section.id = "system-settings";
    section.append(element("summary", msg("System settings")),
      element("p", msg("Read-only. These values come from server configuration."), "form-note"));
    for (const [role, title] of [["vlm", "VLM model"], ["embedding", "Embedding model"]]) {
      const binding = models[role];
      const group = element("div", undefined, "system-model");
      group.append(
        element("h4", msg(title)),
        labelValue(msg("Model"), binding?.model ?? msg("Unavailable")),
        labelValue(msg("Protocol"), binding?.protocol ?? "—"),
        labelValue(msg("Status"), msg(binding ? "Configured" : "Not configured")),
      );
      if (role === "embedding" && Array.isArray(binding?.modalities) && binding.modalities.length) {
        const modalities = binding.modalities.map(item => translate(msg(item === "image" ? "Image" : "Text")));
        group.append(labelValue(msg("Modalities"), modalities.join(", ")));
      }
      if (role === "embedding" && indexLimits?.embedding_dimensions != null) {
        group.append(labelValue(msg("Embedding dimension"), indexLimits.embedding_dimensions));
      }
      section.append(group);
    }
    return section;
  }

  async function loadUserRetrievalSettings(panel, active) {
    panel.replaceChildren(element("p", msg("Loading settings…")));
    try {
      const settings = await json(route("retrieval-settings"), { shouldHandleUnauthorized: active });
      if (!active()) return;
      renderUserConfigs(settings, panel, active);
      status(msg("Settings loaded."));
    } catch (error) {
      if (!active()) return;
      panel.replaceChildren(element("p", msg("Server settings are unavailable.")), button(msg("Reload settings"), () => loadUserRetrievalSettings(panel, active)));
      showError(error);
    }
  }

  function renderUserConfigs(settings, panel, active) {
    const { baseline, effective, overrides } = settings;
    const form = element("form", undefined, "retrieval-settings");
    const fields = element("fieldset");
    const actions = element("div", undefined, "retrieval-actions");
    const save = element("button", msg("Save changes"));
    save.type = "submit";
    const resetAll = button(msg("Reset all"), () => {
      for (const reset of resets) reset();
    });
    actions.append(save, resetAll);
    const note = element("p", msg("Only {user} uses these settings. Reset a field to follow the server default.", { user: state.user }), "form-note");
    const basics = element("div", undefined, "retrieval-fields");
    fields.append(note, actions, basics);
    form.append(fields);
    const groups = new Map();
    const changes = new Map();
    let conflict = false;
    const resets = [];
    const choices = {
      default_recall_level: Object.keys(recallLabels),
      lexical_ranking: ["whole_query", "per_term"],
      partial_match_gate: ["off", "user_fact_exchange"],
      fact_source_bodies: ["required", "ranked", "ranked_deduplicated", "assistant_deduplicated"],
      lexical_ranker: ["bm25", "fts"],
      entity_semantic_graph: ["off", "light", "full", "corroborated"],
    };
    function groupFor(key) {
      if (key === "default_recall_level") return basics;
      const group = key.split(".")[0];
      const mode = recallLabels[group];
      const name = mode || (group === "normal_arm_weights" ? "Ranking weights" : "Shared retrieval settings");
      if (!groups.has(name)) {
        const section = element("details");
        const grid = element("div", undefined, "retrieval-fields");
        const title = mode ? msg("{mode} retrieval settings", { mode: msg(mode) }) : msg(name);
        section.append(element("summary", title), grid);
        fields.append(section);
        groups.set(name, grid);
      }
      return groups.get(name);
    }

    // Edit the saved preference even when a smaller server pool limits current recall.
    for (const [key, value] of Object.entries({ ...baseline, ...overrides })) {
      const field = key.split(".").at(-1);
      if (field === "personal_evidence_candidates" || field === "personal_evidence") continue;
      const labelKey = key.startsWith("normal_arm_weights.") ? rankingLabels[field] : configFields[key.replace(".", "_")];
      const title = labelKey ? msg(labelKey) : msg(field.replaceAll("_", " ").replace(/^./, c => c.toUpperCase())
        .replace(/^Rrf k$/, "RRF k").replace(/^Fts rank weights$/, "FTS rank weights (D, C, B, A)"));
      const boolean = typeof value === "boolean";
      const weights = key === "fts_rank_weights";
      const options = boolean ? [true, false] : choices[field];
      const control = element(options ? "select" : "input");
      control.id = "personal-" + key;
      control.name = key;
      const display = (v) => boolean ? msg(v ? "Enabled" : "Disabled") : configValue(key, v);
      if (options) {
        for (const choice of options) {
          const option = element("option", display(choice));
          option.value = choice;
          control.append(option);
        }
      } else if (weights) {
        control.type = "text";
      } else {
        control.type = "number";
        control.required = baseline[key] !== null;
        if (key.startsWith("normal_arm_weights.")) {
          control.step = "any";
          control.min = String(Number.MIN_VALUE);
        } else if (["query_entity_boost", "graph_seed_min_similarity", "temporal_semantic_floor"].includes(key)) {
          control.min = "0";
          control.max = "1";
          control.step = "any";
        } else {
          control.min = "1";
          control.max = Number.MAX_SAFE_INTEGER;
        }
      }
      const label = element("label", title);
      label.htmlFor = control.id;
      const input = element("div", undefined, "config-input");
      input.append(label, control);
      const row = element("div", undefined, "config-setting");
      const source = element("p", undefined, "form-note");
      const saved = Object.hasOwn(overrides, key);
      function update(next) {
        const custom = next !== null;
        if ((custom && saved && JSON.stringify(next) === JSON.stringify(value)) || (!custom && !saved)) changes.delete(key);
        else changes.set(key, next);
        reset.disabled = !custom && control.validity.valid;
        save.disabled = conflict || !changes.size;
        row.classList.toggle("custom", custom);
        setText(source, msg(custom ? "Custom · Server default · {value}" : "Server default · {value}", { value: display(baseline[key]) }));
      }
      const inherit = () => {
        control.value = baseline[key] ?? "";
        control.setCustomValidity("");
        update(null);
      };
      resets.push(inherit);
      const reset = button(msg("Reset"), inherit);
      setAttribute(reset, "aria-label", msg("Reset {setting} to server default", { setting: title }));
      control.value = value ?? "";
      if (baseline[key] === null) setAttribute(control, "placeholder", msg("No limit"));
      update(saved ? value : null);
      control.addEventListener("input", () => {
        control.setCustomValidity("");
        let next = control.value;
        if (weights) {
          const parts = next.split(",");
          next = parts.map(Number);
          if (parts.length !== 4 || parts.some(part => !part.trim()) || next.some(n => !Number.isFinite(n) || n < 0 || n > 1)) {
            control.setCustomValidity(translate(msg("Use four weights between 0 and 1, separated by commas.")));
          }
        } else if (boolean) next = next === "true";
        else if (control.type === "number") next = next ? control.valueAsNumber : null;
        update(!saved && JSON.stringify(next) === JSON.stringify(baseline[key]) ? null : next);
      });
      row.append(input, reset, source);
      if (effective[key] !== value && typeof value === "number") {
        row.append(element("p", msg("Effective limit · {value}", { value: effective[key] }), "form-note"));
      }
      groupFor(key).append(row);
    }
    form.addEventListener("invalid", event => {
      const section = event.target.closest("details");
      if (section) section.open = true;
      status(msg("Check the highlighted settings before saving."), true);
    }, true);
    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (!active() || fields.disabled || conflict || !changes.size) return;
      for (const mode of Object.keys(recallLabels)) {
        const fused = form.elements.namedItem(mode + ".fused_candidates");
        for (const field of ["max_results", "rerank_candidates"]) {
          const limit = form.elements.namedItem(mode + "." + field);
          if (!fused || !limit || (changes.get(fused.name) == null && changes.get(limit.name) == null)) continue;
          if (limit.valueAsNumber > fused.valueAsNumber) {
            limit.closest("details").open = true;
            limit.focus();
            status(msg("Maximum results and rerank candidates cannot exceed fused candidates."), true);
            return;
          }
        }
      }
      fields.disabled = true;
      status(msg("Saving settings…"));
      try {
        const result = await json(route("retrieval-settings"), {
          shouldHandleUnauthorized: active,
          method: "PATCH", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ expected_revision: settings.revision, overrides: Object.fromEntries(changes) }),
        });
        if (!active()) return;
        renderUserConfigs(result, panel, active);
        status(msg("Settings saved."));
      } catch (error) {
        if (!active()) return;
        fields.disabled = false;
        if (error.message === "MemorySettingsConflict") {
          conflict = true;
          save.disabled = true;
          actions.append(button(msg("Reload settings"), () => loadUserRetrievalSettings(panel, active)));
          status(msg("Settings changed on the server. Reload settings before saving again."), true);
        } else showError(error);
      }
    });
    panel.replaceChildren(form);
  }

  function setCredentialVisibility(toggle, visible) {
    toggle.checked = visible;
    byId(toggle.getAttribute("aria-controls")).type = visible ? "text" : "password";
  }


  async function loadLibrarySettings(panel, active) {
    const body = element("div");
    panel.replaceChildren(element("summary", msg("Library settings")), body);
    body.append(element("p", msg("Loading settings…"), "form-note"));
    try {
      const settings = await json(route("library-settings"), { shouldHandleUnauthorized: active });
      if (active() && settings.effective) renderLibrarySettings(settings, panel, body, active);
      else if (active()) panel.hidden = true;
    } catch (error) {
      if (!active()) return;
      if (error.status === 404) {
        panel.hidden = true;
        return;
      }
      body.replaceChildren(element("p", msg("Server settings are unavailable."), "form-note"),
        button(msg("Reload settings"), () => loadLibrarySettings(panel, active)));
    }
  }

  function renderLibrarySettings(settings, panel, body, active) {
    const form = element("form", undefined, "retrieval-settings");
    const fields = element("fieldset");
    const grid = element("div", undefined, "retrieval-fields");
    const save = element("button", msg("Save changes"));
    save.type = "submit";
    const changes = new Map();
    let modeControl;
    let syncAbstractControl;
    fields.append(element("p", msg("Light skips generative AI during indexing. Embeddings and speech recognition may still incur fees."), "form-note"));
    for (const [key, title] of Object.entries(libraryFields)) {
      const baseline = settings.baseline[key];
      const saved = Object.hasOwn(settings.overrides, key);
      const original = settings.effective[key];
      const choices = configChoices[key];
      const control = element(choices ? "select" : "input");
      if (choices) {
        for (const [value, name] of Object.entries(choices)) {
          const option = element("option", msg(name));
          option.value = value;
          control.append(option);
        }
        control.value = original;
      } else {
        control.type = "checkbox";
        control.checked = original;
      }
      function update(value) {
        if (value === null ? !saved : value === original) changes.delete(key);
        else changes.set(key, value);
        reset.disabled = value === null || (!saved && value === baseline);
        save.disabled = !changes.size;
        if (key === "indexing_mode") syncAbstractControl();
      }
      const reset = button(msg("Reset"), () => {
        if (choices) control.value = baseline;
        else control.checked = baseline;
        update(null);
      });
      setAttribute(reset, "aria-label", msg("Reset {setting} to server default", { setting: msg(title) }));
      reset.disabled = !saved;
      control.addEventListener("input", () => {
        const value = choices ? control.value : control.checked;
        update(!saved && value === baseline ? null : value);
      });
      const row = element("div", undefined, "config-setting");
      const input = field(msg(title), control);
      if (!choices) {
        input.classList.add("credential-visibility");
        input.prepend(control);
      }
      if (key === "indexing_mode") modeControl = control;
      if (key === "generate_abstract") {
        syncAbstractControl = () => {
          const light = modeControl.value === "light";
          const pending = changes.get(key);
          const preferred = pending === null ? baseline : pending ?? original;
          control.checked = !light && preferred;
          control.disabled = light;
          reset.disabled = light || pending === null || (!saved && pending === undefined);
        };
        syncAbstractControl();
      }
      row.append(input);
      if (settings.can_write) row.append(reset);
      row.append(element("p", msg("Server default · {value}", { value: configValue(key, baseline) }), "form-note"));
      grid.append(row);
    }
    fields.append(grid);
    fields.disabled = !settings.can_write;
    form.append(fields);
    if (settings.can_write) form.append(save);
    save.disabled = true;
    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (!active() || fields.disabled || !changes.size) return;
      fields.disabled = save.disabled = true;
      try {
        const result = await json(route("library-settings"), {
          shouldHandleUnauthorized: active,
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ expected_revision: settings.revision, ...Object.fromEntries(changes) }),
        });
        if (!active()) return;
        renderLibrarySettings(result, panel, body, active);
        status(msg("Settings saved."));
      } catch (error) {
        if (!active()) return;
        if (error.message === "MemorySettingsConflict") {
          form.append(button(msg("Reload settings"), () => loadLibrarySettings(panel, active)));
          status(msg("Settings changed on the server. Reload settings before saving again."), true);
        } else {
          fields.disabled = save.disabled = false;
          showError(error);
        }
      }
    });
    body.replaceChildren(form);
  }

  function renderConnection() {
    const browsing = state.directory !== null;
    const unlock = state.authMode === "shared_key" && !browsing;
    const personal = !browsing && !unlock;
    setText(byId("connection-title"), msg(browsing ? "Memory collections" : unlock ? "Unlock memory collections" : "Connect to a personal memory"));
    byId("connect-description").hidden = !personal;
    byId("connect-form").hidden = !personal;
    byId("shared-connect-form").hidden = !unlock;
    byId("collection-picker").hidden = !browsing;
    byId("lock-collections").hidden = state.authMode !== "shared_key";
  }

  function showConnection(operator = false) {
    closeCollectionSwitcher();
    resetContent();
    state.credential = "";
    state.user = "";
    state.directory = null;
    collectionObserver.disconnect();
    visibleCollections.clear();
    clearTimeout(ageTimer);
    for (const request of pendingCounts.values()) request.abort();
    pendingCounts.clear();
    state.operatorCredential = "";
    state.operatorSettings = null;
    state.operatorProfileChanges = {};
    state.operatorResets.clear();
    state.operatorConflict = false;
    state.operatorMonitoringPending = false;
    for (const id of ["operator-profile-fields", "operator-recall-fields", "operator-index-fields", "operator-batching-fields", "operator-monitoring-data", "operator-usage-data", "operator-monitoring-status", "operator-model-status", "operator-service"]) {
      byId(id).replaceChildren();
    }
    setOperatorView("configuration");
    byId("operator-workspace").hidden = true;
    byId("connect-form").reset();
    byId("shared-connect-form").reset();
    byId("shared-connect-form").querySelector("button").disabled = false;
    byId("collection-picker-items").replaceChildren();
    byId("collection-search").value = "";
    byId("collection-picker-empty").hidden = true;
    byId("collection-search-empty").hidden = true;
    byId("load-more-collections").hidden = true;
    byId("load-more-collections").disabled = false;
    setCredentialVisibility(byId("show-credential"), false);
    byId("operator-connect-form").reset();
    setCredentialVisibility(byId("show-operator-credential"), false);
    byId("operator-connect-form").querySelector("button[type=submit]").disabled = false;
    byId("operator-credential").disabled = false;
    byId("connection").hidden = operator;
    byId("operator-connection").hidden = !operator;
    if (operator) {
      byId("operator-credential").focus();
    } else if (state.authMode === "none") {
      const directory = { credential: "", nextOffset: null };
      state.directory = directory;
      renderConnection();
      openDirectory(directory);
    } else {
      renderConnection();
      const userFromPath = userFromURLPath();
      if (userFromPath && userFromPath !== "ui") byId("user").value = userFromPath;
      byId(state.authMode === "shared_key" ? "shared-credential" : "user").focus();
    }
  }

  function userFromURLPath() {
    const parts = window.location.pathname.split("/").filter(Boolean);
    if (parts.length !== 2 || parts[0] !== "ui") return "";
    try {
      return decodeURIComponent(parts[1]).trim();
    } catch (_) {
      return "";
    }
  }

  async function openDirectory(directory) {
    const user = userFromURLPath();
    const generation = state.generation;
    if (!await loadDirectory(directory) || !user) return;
    // A later page can populate the picker, but a manual choice supersedes the bookmark.
    while (state.directory === directory && current(generation)) {
      const row = Array.from(byId("collection-picker-items").children).find(item => item.dataset.user === user);
      if (row) {
        await openCollection(user, directory.credential);
        return;
      }
      if (directory.nextOffset === null || directory.loading) return;
      const loaded = await loadDirectory(directory, directory.nextOffset);
      if (!loaded) return;
    }
  }

  function collectionSearch() {
    return byId("collection-search").value.trim().toLowerCase();
  }

  function collectionPickerActive() {
    return !byId("connection").hidden || byId("collection-switcher").matches(":popover-open");
  }

  function filterCollections() {
    const search = collectionSearch();
    const rows = Array.from(byId("collection-picker-items").children);
    for (const row of rows) row.hidden = !row.dataset.user.toLowerCase().includes(search);
    byId("collection-search-empty").hidden = !search || state.directory?.nextOffset !== null || rows.some(row => !row.hidden);
  }

  function updateCurrentCollection() {
    for (const row of byId("collection-picker-items").children) {
      const selected = row.dataset.user === state.user;
      row.querySelector("button").setAttribute("aria-current", String(selected));
    }
  }

  async function selectCollection(user, directory, home = !byId("connection").hidden) {
    closeCollectionSwitcher();
    if (user === state.user && !byId("workspace").hidden) return;
    if (!await openCollection(user, directory.credential, home ? "home" : undefined) || state.user !== user) return;
    const url = new URL(window.location.href);
    url.pathname = `/ui/${encodeURIComponent(user)}`;
    if (home) url.search = "?view=home";
    window.history.replaceState(window.history.state, "", url);
  }

  async function createCollection(event) {
    event.preventDefault();
    const directory = state.directory;
    const generation = state.generation;
    const dialog = byId("create-collection-dialog");
    const field = byId("new-collection-id");
    const submit = byId("create-collection");
    const cancel = byId("cancel-create-collection");
    const errorField = byId("create-collection-error");
    if (!directory || submit.disabled) return;
    const user = field.value.trim();
    if (!user) { field.value = ""; field.reportValidity(); return; }
    setText(errorField, "");
    field.disabled = submit.disabled = cancel.disabled = true;
    try {
      const headers = { "Content-Type": "application/json" };
      if (directory.credential) headers.Authorization = `Bearer ${directory.credential}`;
      const response = await apiRequest("/v1/collections", {
        method: "POST", headers, session: state.webLogin, body: JSON.stringify({ user_id: user }),
      });
      const created = await response.json();
      if (response.status !== 201 || created.user_id !== user) throw new Error("InvalidResponse");
      if (!current(generation)) return;
      byId("collection-search").value = "";
      byId("collection-picker-items").prepend(collectionRow(created, directory));
      byId("collection-picker-empty").hidden = true;
      filterCollections();
      dialog.close();
      await selectCollection(user, directory, true);
    } catch (error) {
      if (!current(generation) || !dialog.open) return;
      setText(errorField, error.message === "CollectionAlreadyExists" ? msg("A collection with this user ID already exists.") :
        error.status === 422 ? msg("Choose a different user ID, up to 256 characters.") : errorMessage(error));
    } finally {
      field.disabled = submit.disabled = cancel.disabled = false;
      if (dialog.open) field.focus();
    }
  }

  const formatCount = value => value == null ? "—" : new Intl.NumberFormat(language).format(value);
  const validCount = value => Number.isSafeInteger(value) && value >= 0;
  const validCollectionCounts = (memories, resources) =>
    validCount(memories) && validCount(resources) && validCount(memories + resources);

  function collectionAge(timestamp) {
    const minutes = Math.max(0, (Date.now() - Date.parse(timestamp)) / 60_000);
    const relative = new Intl.RelativeTimeFormat(language, { style: "narrow", numeric: "auto" });
    if (minutes < 1) return relative.format(0, "second");
    if (minutes < 60) return relative.format(-Math.floor(minutes), "minute");
    if (minutes < 1440) return relative.format(-Math.floor(minutes / 60), "hour");
    return relative.format(-Math.floor(minutes / 1440), "day");
  }

  // The directory has no totals. Read only aggregate statistics for rows in view.
  const visibleCollections = new Set();
  const pendingCounts = new Map();
  const maxCollectionStatsRequests = 2;
  const collectionObserver = new IntersectionObserver(entries => {
    for (const { target: row, isIntersecting } of entries) {
      if (!isIntersecting || !row.isConnected) {
        visibleCollections.delete(row);
        continue;
      }
      visibleCollections.add(row);
      if (row.dataset.user !== state.user) continue;
      const basic = browseCache.get(basicPage);
      const stats = browseCache.get(statsPath);
      if (fresh(basic) && fresh(stats) && validCollectionCounts(basic.data.total, stats.data.resource_count)) {
        pendingCounts.get(row)?.abort();
        showCollectionCount(row, basic.data.total, stats.data.resource_count, Math.min(basic.at, stats.at));
      }
    }
    refreshCollectionAges();
    loadVisibleCounts();
  });

  let ageTimer;
  function refreshCollectionAges() {
    clearTimeout(ageTimer);
    for (const row of visibleCollections) {
      const time = row.querySelector("time");
      if (time) setText(time, () => collectionAge(time.dateTime));
    }
    if (visibleCollections.size) ageTimer = setTimeout(refreshCollectionAges, 60_000);
  }

  function showCollectionCount(row, memories, resources, fetchedAt = Date.now()) {
    const count = row.querySelector("data");
    setText(count, () => formatCount(memories == null ? null : memories + resources));
    setAttribute(count, "title", memories == null ? "" : () =>
      `${translate(msg("Memories from messages"))} ${formatCount(memories)} + ${translate(msg("Library"))} ${formatCount(resources)}`);
    row.dataset.countAt = fetchedAt;
  }

  function loadVisibleCounts() {
    const directory = state.directory;
    if (!directory || !collectionPickerActive()) return;
    for (const row of visibleCollections) {
      if (pendingCounts.size >= maxCollectionStatsRequests) break;
      if (row.hidden || pendingCounts.has(row) ||
          Date.now() - Number(row.dataset.countAt) < browseFreshMs) continue;
      const controller = new AbortController();
      pendingCounts.set(row, controller);
      showCollectionCount(row, null);
      const headers = directory.credential ? { Authorization: `Bearer ${directory.credential}` } : {};
      apiRequest(`/v1/users/${encodeURIComponent(row.dataset.user)}/${statsPath}?count_only=true`, {
        headers, session: state.webLogin, signal: controller.signal,
      }).then(response => response.json())
        .then(({ memory_count, resource_count }) => {
          if (!controller.signal.aborted && validCollectionCounts(memory_count, resource_count)) {
            showCollectionCount(row, memory_count, resource_count);
          }
        })
        .catch(() => { /* A missing statistic must not block switching. */ })
        .finally(() => {
          if (!controller.signal.aborted) row.dataset.countAt = Date.now();
          pendingCounts.delete(row);
          loadVisibleCounts();
        });
    }
  }

  function copyCollectionName(user) {
    const feedback = element("output");
    let timer;
    const copy = button(undefined, async () => {
      try {
        await navigator.clipboard.writeText(user);
        setText(feedback, msg("Copied"));
      } catch {
        setText(feedback, msg("Copy failed"));
      }
      clearTimeout(timer);
      timer = setTimeout(() => setText(feedback, ""), 1800);
    }, "collection-copy");
    iconControl(copy, "copy", "Copy name");
    copy.append(feedback);
    return copy;
  }

  function collectionRow(item, directory) {
    const row = element("li");
    row.dataset.user = item.user_id;
    const choice = button(undefined, () => selectCollection(item.user_id, directory), "secondary collection-choice");
    choice.title = item.user_id;
    choice.setAttribute("aria-label", item.user_id);
    const name = element("span", item.user_id);
    name.id = `collection-name-${encodeURIComponent(item.user_id)}`;
    choice.append(name);
    const meta = element("small");
    meta.id = `collection-meta-${encodeURIComponent(item.user_id)}`;
    choice.setAttribute("aria-describedby", meta.id);
    meta.append(element("data", "—"));
    choice.append(meta);
    const copy = copyCollectionName(item.user_id);
    copy.setAttribute("aria-describedby", name.id);
    row.append(choice, copy);
    if (item.last_write_at) setCollectionTime(row, item.last_write_at);
    else showCollectionCount(row, 0, 0);
    collectionObserver.observe(row);
    return row;
  }

  function setCollectionTime(row, timestamp) {
    const time = row.querySelector("time") || element("time");
    time.dateTime = timestamp;
    setText(time, () => collectionAge(timestamp));
    setAttribute(time, "title", () => displayTime(timestamp));
    if (!time.parentNode) row.querySelector("small").append(time);
  }

  function directoryPage(directory, offset, since) {
    const params = new URLSearchParams({ limit: 50, offset });
    if (since) params.set("last_write_at_gte", since);
    const headers = directory.credential ? { Authorization: `Bearer ${directory.credential}` } : {};
    return apiRequest(`/v1/users?${params}`, { headers, session: state.webLogin }).then(response => response.json());
  }

  // Refresh accepted-input times without replacing loaded pages, focus or search results.
  async function refreshCollectionTimes(directory) {
    if (Date.now() - directory.timesAt < browseFreshMs) return;
    directory.timesAt = Date.now();
    const rows = new Map(Array.from(byId("collection-picker-items").children, row => [row.dataset.user, row]));
    const since = new Date(directory.latestWrite).toISOString();
    let latest = directory.latestWrite;
    let offset = 0;
    do {
      const page = await directoryPage(directory, offset, since);
      if (state.directory !== directory) return;
      for (const item of page.items) {
        if (!item.last_write_at) continue;
        latest = Math.max(latest, Date.parse(item.last_write_at));
        const row = rows.get(item.user_id);
        if (row) setCollectionTime(row, item.last_write_at);
      }
      offset += page.items.length;
      if (!page.items.length || offset >= page.total) {
        directory.latestWrite = latest;
        return;
      }
    } while (collectionPickerActive());
  }

  async function loadDirectory(directory, offset = 0, focusPage = false) {
    if (directory.loading) return;
    directory.loading = true;
    const openingWebDirectory = state.webLogin && !state.directory;
    const generation = state.generation;
    const list = byId("collection-picker-items");
    const more = byId("load-more-collections");
    const unlock = byId("shared-connect-form").querySelector("button");
    byId("new-collection").disabled = more.disabled = unlock.disabled = true;
    status(msg("Loading collections…"));
    try {
      do {
        const page = await directoryPage(directory, offset);
        if (!current(generation) && state.directory !== directory) return;
        state.directory = directory;
        const nextOffset = page.offset + page.items.length;
        directory.nextOffset = page.items.length && nextOffset < page.total ? nextOffset : null;
        if (!offset) {
          directory.timesAt = Date.now();
          directory.latestWrite = Math.max(0, ...page.items.map(item => Date.parse(item.last_write_at) || 0));
          list.replaceChildren();
        }
        // A newly created row can appear again or shift an earlier row onto this page.
        const shown = new Set(Array.from(list.children, row => row.dataset.user));
        const rows = page.items.filter(item => !shown.has(item.user_id)).map(item => collectionRow(item, directory));
        list.append(...rows);
        updateCurrentCollection();
        filterCollections();
        if (focusPage && offset && !collectionSearch()) rows[0]?.querySelector("button").focus();
        offset = directory.nextOffset;
      } while (offset !== null && collectionPickerActive() && collectionSearch());
      const empty = !list.children.length;
      byId("collection-picker-empty").hidden = !empty;
      more.hidden = directory.nextOffset === null;
      if (current(generation)) {
        renderConnection();
        status("");
      }
      return true;
    } catch (error) {
      if (openingWebDirectory) throw error;
      if (current(generation) || (state.directory === directory && collectionPickerActive())) showError(error);
      return false;
    } finally {
      directory.loading = false;
      if (current(generation) || state.directory === directory) byId("new-collection").disabled = more.disabled = unlock.disabled = false;
    }
  }

  function returnCollectionPicker() {
    byId("switcher-operator").hidden = true;
    byId("collection-picker-home").append(byId("collection-picker"));
  }

  function closeCollectionSwitcher() {
    const switcher = byId("collection-switcher");
    if (switcher.matches(":popover-open")) switcher.hidePopover();
    byId("switch-collection").removeAttribute("aria-expanded");
    returnCollectionPicker();
  }

  function switchCollection(event) {
    event.preventDefault();
    if (!state.directory) {
      showConnection();
      status("");
      return;
    }
    const toggle = byId("switch-collection");
    const switcher = byId("collection-switcher");
    if (switcher.matches(":popover-open")) {
      closeCollectionSwitcher();
      return;
    }
    const bounds = toggle.getBoundingClientRect();
    switcher.style.setProperty("--switcher-top", `${bounds.bottom + 6}px`);
    switcher.style.setProperty("--switcher-left", `${bounds.left}px`);
    byId("switcher-operator").hidden = byId("operator-sign-in").hidden;
    switcher.prepend(byId("collection-picker"));
    byId("collection-search").value = "";
    filterCollections();
    switcher.showPopover();
    toggle.setAttribute("aria-expanded", "true");
    byId("collection-search").focus();
    refreshCollectionTimes(state.directory).catch(() => { /* Keep the last directory snapshot. */ });
  }

  function renderOperatorSettings(settings) {
    state.operatorSettings = settings;
    state.operatorResets.clear();
    state.operatorConflict = false;
    const renderField = ([key, name]) => {
      const label = element("label", msg(name));
      const control = document.createElement(key === "default_recall_level" ? "select" : "input");
      control.id = `operator-${key}`;
      control.name = key;
      label.htmlFor = control.id;
      control.required = key !== "index_generation_token_budget" && key !== batchingEnabled;
      if (key === "default_recall_level") {
        for (const [value, title] of Object.entries(recallLabels)) {
          const option = element("option", msg(title));
          option.value = value;
          control.append(option);
        }
      } else if (key === batchingEnabled) {
        control.type = "checkbox";
      } else {
        control.type = "number";
        control.min = key === batchingIdle ? "0" : "1";
        control.step = key === batchingIdle ? "any" : "1";
        if (Object.hasOwn(batchingFields, key) && key !== batchingIdle) control.max = Number.MAX_SAFE_INTEGER;
      }
      const setValue = (value) => {
        if (key === batchingEnabled) control.checked = value;
        else control.value = key === batchingIdle ? idleMinutes(value) : value ?? "";
      };
      const baselineValue = settings.baseline[key];
      setValue(settings.effective[key]);
      if (key === "index_generation_token_budget") setAttribute(control, "placeholder", msg("Inherit YAML default"));
      const checkbox = key === batchingEnabled;
      const field = element("div", undefined, checkbox ? "config-input credential-visibility" : "config-input");
      field.append(...(checkbox ? [control, label] : [label, control]));
      const reset = button(msg("Reset"), () => {
        setValue(baselineValue);
        state.operatorResets.add(key);
        reset.disabled = true;
      });
      setAttribute(reset, "aria-label", msg("Reset {setting} to YAML default", { setting: msg(name) }));
      reset.disabled = !Object.hasOwn(settings.overrides, key);
      control.addEventListener("input", () => {
        state.operatorResets.delete(key);
        const matchesBaseline = checkbox ? control.checked === baselineValue :
          control.value === String(key === batchingIdle ? idleMinutes(baselineValue) : baselineValue ?? "");
        reset.disabled = !Object.hasOwn(settings.overrides, key) && matchesBaseline;
      });
      const source = Object.hasOwn(settings.overrides, key) ? "Override active. YAML default is {value}" : "YAML default is {value}";
      const baseline = element("p", msg(source, { value: configValue(key, settings.baseline[key]) }), "form-note");
      const row = element("div", undefined, "config-setting");
      row.append(field, reset, baseline);
      return row;
    };
    byId("operator-recall-fields").replaceChildren(...Object.entries(configFields).map(renderField));
    const index = Object.entries(indexingFields).filter(([key]) => Object.hasOwn(settings.effective, key));
    byId("operator-index-fields").replaceChildren(...index.map(renderField));
    byId("operator-index-settings").hidden = !index.length;
    const batching = Object.entries(batchingFields).filter(([key]) => Object.hasOwn(settings.effective, key));
    byId("operator-batching-fields").replaceChildren(...batching.map(renderField));
    byId("operator-batching-settings").hidden = !batching.length;
    state.operatorProfileChanges = {};
    const profile = byId("operator-profile-fields");
    profile.replaceChildren();
    for (const [key, name] of Object.entries(profileFields)) {
      const field = "profile_" + key;
      if (!Object.hasOwn(settings.effective, field)) continue;
      profile.append(profileField(key, name, settings.effective[field], settings.baseline[field],
        Object.hasOwn(settings.overrides, field), (id, value) => {
          if (value === undefined) delete state.operatorProfileChanges[id];
          else state.operatorProfileChanges[id] = value;
        }, true));
    }
    groupProfileSchedules(profile);
    previewProfileTriggers(profile, settings.baseline, "profile_");
    byId("operator-profile-settings").hidden = !profile.childElementCount;
  }

  function setOperatorView(view) {
    for (const tab of document.querySelectorAll("[data-operator-view]")) {
      const selected = tab.dataset.operatorView === view;
      tab.setAttribute("aria-pressed", String(selected));
      byId(`operator-${tab.dataset.operatorView}`).hidden = !selected;
    }
    if (view !== "configuration") loadOperatorMonitoring();
  }

  function operatorStatusCard(title, entries) {
    const card = element("div", undefined, "operator-status-card");
    card.append(element("h3", msg(title)), ...entries.map(([label, value]) => labelValue(msg(label), value)));
    return card;
  }

  function renderOperatorMonitoring(health, snapshot) {
    const capacity = health?.capacity;
    const queue = snapshot?.queue;
    const worker = health?.embedded_worker_running;
    const operations = snapshot?.recent_operations || [];
    byId("operator-monitoring-data").replaceChildren(
      operatorStatusCard("Service readiness", [
        ["Readiness", health && msg(health.ready ? "Ready" : "Not ready")],
        ["Database", health && msg(health.database === "connected" ? "Connected" : "Unavailable")],
        ["Schema", health && msg(health.schema === "current" ? "Current" : "Unavailable")],
        ...(health?.reason ? [["Reason", health.reason.replaceAll("_", " ")]] : []),
      ]),
      operatorStatusCard("Workers and queue", [
        ["Embedded worker", health && msg(worker == null ? "Disabled" : worker ? "Running" : "Unavailable")],
        ["Due now", queue?.ready], ["Scheduled", queue?.scheduled], ["Running", queue?.running],
        ["Expired leases", queue?.expired_leases],
        ["Oldest due work", queue?.oldest_ready_seconds != null ? msg("{seconds} s", { seconds: Math.floor(queue.oldest_ready_seconds) }) : msg(queue ? "None" : "Unavailable")],
        ["Recent failures", snapshot && operations.filter(row => Object.hasOwn(operationFailureLabels, row.status)).length],
      ]),
      operatorStatusCard("Model capacity", [
        ["Generation slots occupied", capacity?.llm_occupied],
        ["Embedding slots occupied", capacity?.embedding_occupied],
        ["Generation outcomes unknown", capacity?.llm_unknown],
        ["Embedding outcomes unknown", capacity?.embedding_unknown],
      ]),
    );
    const updated = snapshot?.observed_at ? msg("Updated {time}", { time: () => displayTime(snapshot.observed_at) }) : msg("Queue and operation activity are unavailable.");
    setText(byId("operator-monitoring-status"), queue?.has_more ? msg("Queue counts are sampled. {status}", { status: updated }) : updated);
    setText(byId("operator-model-status"), updated);
    const data = byId("operator-usage-data");
    if (!operations.length) {
      data.replaceChildren(element("p", msg(snapshot ? "No recent operations." : "Model usage is unavailable.")));
      return;
    }
    const table = element("table", undefined, "inspection-table");
    const head = table.createTHead().insertRow();
    for (const label of ["Time", "Operation", "Status", "Generation input", "Generation output", "Cached input", "Reasoning tokens", "Embedding input"]) {
      const cell = element("th", msg(label));
      cell.scope = "col";
      head.append(cell);
    }
    const body = table.createTBody();
    for (const row of operations) {
      const { usage, embedding_usage: embedding } = row;
      const values = [
        () => displayTime(row.updated_at), row.kind.replaceAll("_", " "), enumLabel(operationFailureLabels[row.status] || row.status),
        usage.input_tokens, usage.output_tokens, usage.cached_input_tokens, usage.reasoning_tokens, embedding.input_tokens,
      ];
      body.insertRow().append(...values.map(value => element("td", value ?? "—")));
    }
    data.replaceChildren(table);
  }

  async function loadOperatorMonitoring() {
    if (state.operatorMonitoringPending || !state.operatorCredential) return;
    const generation = state.generation;
    state.operatorMonitoringPending = true;
    const refresh = [...document.querySelectorAll("[data-refresh-operator]")];
    for (const control of refresh) control.disabled = true;
    for (const id of ["operator-monitoring-status", "operator-model-status"]) setText(byId(id), msg("Loading…"));
    try {
      const [health, snapshot] = await Promise.allSettled([
        fetch("/health/ready", { cache: "no-store" }).then(response => {
          if (response.ok || response.status === 503) return response.json();
          return null;
        }),
        apiRequest(operatorMonitoringPath, { headers: { Authorization: `Bearer ${state.operatorCredential}` } }).then(response => response.json()),
      ]);
      if (!current(generation)) return;
      renderOperatorMonitoring(health.value, snapshot.value);
    } finally {
      if (current(generation)) {
        state.operatorMonitoringPending = false;
        for (const control of refresh) control.disabled = false;
      }
    }
  }

  async function loadOperatorSettings(patch) {
    const generation = state.generation;
    const connecting = byId("operator-workspace").hidden;
    const signIn = byId("operator-connect-form").querySelector("button[type=submit]");
    const credential = byId("operator-credential");
    const fields = byId("operator-settings-fields");
    const save = byId("save-operator-settings");
    const reload = byId("reload-operator-settings");
    signIn.disabled = credential.disabled = fields.disabled = save.disabled = reload.disabled = true;
    status(msg(patch ? "Saving settings…" : "Loading settings…"));
    try {
      const response = await apiRequest(operatorSettingsPath, {
        headers: { Authorization: `Bearer ${state.operatorCredential}`, ...(patch ? { "Content-Type": "application/json" } : {}) },
        ...(patch ? { method: "PATCH", body: JSON.stringify(patch) } : {}),
      });
      const settings = await response.json();
      if (!current(generation)) return;
      renderOperatorSettings(settings);
      if (connecting) {
        byId("operator-connection").hidden = true;
        byId("operator-workspace").hidden = false;
        byId("account").hidden = false;
        setText(byId("scope-label"), msg("Operator"));
        setText(byId("operator-service"), msg("Admin access verified on {service}", { service: window.location.origin }));
        byId("operator-settings-title").focus();
      }
      status(msg(patch ? "Settings saved." : "Settings loaded."));
    } catch (error) {
      if (!current(generation)) return;
      if (connecting) state.operatorCredential = "";
      if (error.message === "MemorySettingsConflict") {
        state.operatorConflict = true;
        status(msg("Settings changed on the server. Reload settings before saving again."), true);
      } else {
        showError(error);
      }
    } finally {
      if (current(generation)) {
        signIn.disabled = credential.disabled = fields.disabled = reload.disabled = false;
        save.disabled = state.operatorConflict;
      }
    }
  }

  function connectOperator(event) {
    event.preventDefault();
    const control = byId("operator-credential");
    state.operatorCredential = control.value.trim();
    control.value = "";
    setCredentialVisibility(byId("show-operator-credential"), false);
    if (state.operatorCredential) loadOperatorSettings();
  }

  function saveOperatorSettings(event) {
    event.preventDefault();
    const settings = state.operatorSettings;
    if (!settings || state.operatorConflict || byId("save-operator-settings").disabled) return;
    const fields = event.currentTarget.elements;
    if (fields.namedItem("chunk_ingestion_target_estimated_tokens")?.valueAsNumber > fields.namedItem("chunk_ingestion_max_estimated_tokens")?.valueAsNumber) {
      status(msg("Chunk target cannot exceed the maximum."), true);
      return;
    }
    if (!validProfileTriggers(event.currentTarget, "profile_")) return;
    const patch = { expected_revision: settings.revision, ...state.operatorProfileChanges };
    for (const key of Object.keys({ ...configFields, ...indexingFields, ...batchingFields })) {
      const control = fields.namedItem(key);
      if (!control) continue;
      if (state.operatorResets.has(key)) {
        if (Object.hasOwn(settings.overrides, key)) patch[key] = null;
      } else if (key === batchingEnabled) {
        if (control.checked !== settings.effective[key]) patch[key] = control.checked;
      } else if (key === batchingIdle) {
        const seconds = idleSeconds(control.value);
        if (!Number.isSafeInteger(seconds) || seconds < 1) {
          status(msg("Enter an idle timeout that rounds to a positive whole number of seconds."), true);
          return;
        }
        if (seconds !== settings.effective[key]) patch[key] = seconds;
      } else if (control.value !== String(settings.effective[key] ?? "")) {
        patch[key] = control.type === "number" ? (control.value ? control.valueAsNumber : null) : control.value;
      }
    }
    if (Object.keys(patch).length > 1) loadOperatorSettings(patch);
  }

  async function loadSavedRetrieval() {
    // Only personal sign-ins on loopback persist retrieval results.
    if (state.directory || !state.credential || !["localhost", "127.0.0.1", "[::1]"].includes(window.location.hostname)) return {};
    let key;
    try {
      // Keep the existing local storage key for personal API credentials.
      const scope = new TextEncoder().encode(JSON.stringify(["default", state.user, state.credential]));
      const digest = await crypto.subtle.digest("SHA-256", scope);
      key = `oam-inspector-retrieval:${Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("")}`;
      const saved = JSON.parse(localStorage.getItem(key));
      if (Array.isArray(saved?.result?.items) && typeof saved.query === "string" && typeof saved.duration === "string") return { key, saved };
    } catch (_) {
      // A missing or unreadable snapshot does not prevent connecting.
    }
    return { key };
  }

  async function connect(event) {
    event.preventDefault();
    const credential = byId("credential").value;
    byId("credential").value = "";
    setCredentialVisibility(byId("show-credential"), false);
    await openCollection(byId("user").value.trim(), credential);
  }

  async function openCollection(user, credential, initialView) {
    resetContent();
    state.user = user;
    state.credential = credential;
    const generation = state.generation;
    status(msg("Checking access…"));
    try {
      const memories = browseRead(basicPage);
      const resources = browseRead("resources");
      await Promise.all([memories.pending, resources.pending]);
      if (generation !== state.generation) return;
      const { key = null, saved = null } = await loadSavedRetrieval();
      if (generation !== state.generation) return;
      state.retrievalStorageKey = key;
      state.latestRetrieval = saved;
      setText(byId("scope-label"), user);
      setAttribute(byId("scope-label"), "title", user);
      byId("scope-label").hidden = Boolean(state.directory);
      setText(byId("switch-collection-label"), state.directory ? user : msg("Switch user"));
      setAttribute(byId("switch-collection"), "aria-label", msg(state.directory ? "Switch collection" : "Switch user"));
      const toggle = byId("switch-collection");
      if (state.directory) {
        toggle.title = user;
        toggle.setAttribute("aria-haspopup", "dialog");
        toggle.setAttribute("popovertarget", "collection-switcher");
      } else {
        toggle.removeAttribute("aria-haspopup");
        toggle.removeAttribute("popovertarget");
      }
      updateCurrentCollection();
      byId("connection").hidden = true;
      byId("workspace").hidden = false;
      byId("account").hidden = false;
      byId("switch-collection").hidden = false;
      byId("sign-out").hidden = state.authMode === "none";
      state.collectionUpdatedAt.memories = memories.data.updated_at || null;
      state.collectionUpdatedAt.resources = resources.data.updated_at || null;
      state.view = "memories";
      setView(initialView || personalViewFromURL(), "replace");
      loadProfileHeader();
      // Home and Insights share these reads. Opening either joins a pending preload.
      for (const path of [insightPage, statsPath]) browseRead(path).pending?.catch(() => {});
      status(msg("Connected."));
      return true;
    } catch (error) {
      if (generation !== state.generation) return;
      state.credential = "";
      resetContent();
      byId("connection").hidden = false;
      showError(error);
      return false;
    }
  }

  async function updateWebSession(method, key) {
    const response = await apiRequest("/ui/session", {
      method, session: true, redirect: "error",
      ...(method === "POST" && { headers: { "Content-Type": "application/json" }, body: JSON.stringify({ key }) }),
    });
    if ((await response.json()).success !== true) throw new Error("Invalid session response");
  }

  async function clearWebSession() {
    try {
      await updateWebSession("DELETE");
      return true;
    } catch (_) {
      status(msg("Sign-out failed. Clear this site's cookies before leaving."), true);
      return false;
    }
  }

  async function openWebDirectory(key) {
    // Keep all sign-in controls unavailable until the cookie exchange and directory read settle.
    byId("connection").hidden = true;
    status(msg("Loading collections…"));
    let loadingDirectory = false;
    try {
      if (key !== undefined) await updateWebSession("POST", key);
      loadingDirectory = true;
      await openDirectory({ credential: "", nextOffset: null });
    } catch (error) {
      // A 401 is expected on first load, but a successful exchange has set a cookie.
      if (loadingDirectory && (key !== undefined || error.status !== 401)) {
        const cleared = await clearWebSession();
        showConnection();
        if (!cleared) return;
      }
      if (key === undefined && error.status === 401) status("");
      else showError(error);
    } finally {
      byId("connection").hidden = !byId("workspace").hidden;
      if (!state.directory) byId("shared-credential").focus();
    }
  }

  async function signOut(operator = false) {
    // A failed capabilities request can leave a prior cookie behind the personal form.
    const endSession = state.webLogin !== false;
    if (userFromURLPath()) window.history.replaceState(window.history.state, "", "/ui/");
    showConnection(operator);
    if (endSession) {
      const panel = byId(operator ? "operator-connection" : "connection");
      panel.hidden = true;
      status("");
      const cleared = await clearWebSession();
      panel.hidden = false;
      byId(operator ? "operator-credential" : "shared-credential").focus();
      if (!cleared) return;
    }
    status(operator ? "" : msg("Signed out. Page-held content and credential were cleared."));
  }

  const personalViews = new Set(["home", "memories", "originals", "insights", "entities", "retrieve", "reflect", "resources", "profiles", "request-logs", "configs"]);

  function personalViewFromURL() {
    const params = new URL(window.location.href).searchParams;
    const view = params.get("view");
    if (view === "memories" && params.get("type") === "insight") return "insights";
    if (view === "memories" && params.get("type") === "original") return "originals";
    return personalViews.has(view) ? view : "memories";
  }

  function setView(view, historyMode = "push", { category = "", sourceRole = "", sourceId = state.collectionSourceId, memoryId = "", refresh = false } = {}) {
    const originals = view === "originals";
    const library = view === "resources";
    clearTimeout(resourceFilterTimer);
    state.libraryReturn = null;
    byId("library-drop").hidden = true;
    byId("resource-options").hidePopover();
    byId("workspace-grid").classList.toggle("library-view", library);
    if (library) {
      byId("select-originals").before(byId("list-summary"));
      readResourceFilters();
    } else byId("memory-link-types").before(byId("list-summary"));
    const collection = isMemoryCollection(view);
    const returning = originals && state.view === "memories" ? state.originalReturn : null;
    if (view !== "memories" || sourceId !== state.originalReturn?.sourceId) state.originalReturn = null;
    byId("back-originals").hidden = !state.originalReturn;
    if (originals) sourceId = "";
    state.originalPosition = null;
    state.originalQuery = returning?.query || "";
    byId("original-query").value = state.originalQuery;
    byId("original-search").hidden = !originals;
    byId("clear-originals").hidden = !state.originalQuery;
    const backLabel = library ? "Back to Library" : originals ? "Back" : "Close details";
    setText(byId("close-memory"), originals || library ? msg(backLabel) : "×");
    setAttribute(byId("close-memory"), "aria-label", msg(backLabel));
    byId("inspector-home").hidden = view !== "home";
    byId("workspace-grid").hidden = view === "home";
    const url = new URL(window.location.href);
    if (historyMode === "replace") {
      category = url.searchParams.get("category");
      sourceRole = url.searchParams.get("source_role");
    }
    const nextCategory = view === "memories" && ["fact", "preference", "experience"].includes(category) ? category : "";
    if (nextCategory) url.searchParams.set("category", nextCategory);
    else url.searchParams.delete("category");
    const nextRole = view === "memories" && ["assistant", "user"].includes(sourceRole) ? sourceRole : "";
    if (nextRole) url.searchParams.set("source_role", nextRole);
    else url.searchParams.delete("source_role");
    url.searchParams.set("view", collection ? "memories" : view);
    if (view === "insights") url.searchParams.set("type", "insight");
    else if (originals) url.searchParams.set("type", "original");
    else if (["original", "insight"].includes(url.searchParams.get("type"))) url.searchParams.delete("type");
    if (historyMode === "replace" || url.href !== window.location.href) {
      window.history[historyMode === "replace" ? "replaceState" : "pushState"](window.history.state, "", url);
    }
    byId("workspace-grid").classList.toggle("collection-view", collection);
    byId("memory-layouts").hidden = !collection || originals || Boolean(memoryId);
    byId("close-memory").hidden = !collection && !library;
    byId("memory-collections").hidden = !collection;
    const results = byId("memory-results");
    const listPanel = document.querySelector(".list-panel");
    if (collection) results.append(byId("item-list"), byId("load-more"));
    else {
      byId("saved-profile-list").before(byId("item-list"));
      listPanel.append(byId("load-more"));
    }
    results.hidden = !collection;
    const detailPanel = document.querySelector(".detail-panel");
    (collection ? detailPanel : byId("workspace-grid")).append(byId("source-panel"));
    const changingFilter = view === state.view && (state.collectionCategory !== nextCategory || state.collectionRole !== nextRole || state.collectionSourceId !== sourceId);
    if (collection && (!changingFilter || memoryId || state.collectionMemoryId)) byId("query").value = "";
    state.collectionCategory = nextCategory;
    state.collectionRole = nextRole;
    state.collectionSourceId = sourceId;
    state.collectionMemoryId = memoryId;
    state.linkRequest = null;
    byId("memory-categories").hidden = view !== "memories";
    for (const tab of byId("memory-categories").querySelectorAll("button")) {
      tab.setAttribute("aria-pressed", String(tab.dataset.category === nextCategory));
    }
    byId("memory-source-filter").hidden = view !== "memories";
    byId("memory-source-role").value = nextRole;
    byId("memory-id-filter").hidden = view !== "memories";
    byId("memory-id").value = memoryId || sourceId;
    byId("memory-link-types").hidden = !collection || originals || Boolean(memoryId) || state.collectionLayout !== "links";
    state.collectionTotal = null;
    for (const tab of document.querySelectorAll("[data-collection]")) {
      tab.setAttribute("aria-pressed", String(tab.dataset.collection === view));
    }
    clearSourceMessages();
    disposeEntityGraph();
    closeEntity();
    state.logOffset = 0;
    if (view === "reflect" || state.view === "reflect" || (state.view === "retrieve" && view !== "retrieve")) status("");
    state.view = view;
    state.browsePath = null;
    byId("retrieval-views").hidden = true;
    renderCollectionUpdated();
    state.detailRequest += 1;
    state.listRequest += 1;
    state.items = [];
    state.selectedItemKey = null;
    state.nextAfter = null;
    byId("item-list").replaceChildren();
    byId("detail").replaceChildren(element("p", msg("Loading details…")));
    setText(byId("list-summary"), "");
    byId("load-more").hidden = true;
    setText(byId("list-title"), view === "profiles" ? msg("Saved Profiles") : viewLabel(view, true));
    byId("new-resource").hidden = !["resources", "profile-data"].includes(view);
    const addLabel = msg(view === "profile-data" ? "Add Profile Data" : "Add Resource");
    setText(byId("new-resource"), addLabel);
    setAttribute(byId("new-resource"), "aria-label", addLabel);
    byId("upload-options").hidden = !library;
    byId("select-originals").hidden = view !== "resources";
    if (view !== "resources") {
      byId("resource-batch-upload").hidden = true;
      byId("batch-upload").setAttribute("aria-expanded", "false");
    }
    state.resourceExport = null;
    renderResourceExport();
    byId("resource-filters").hidden = view !== "resources";
    byId("entity-search-form").hidden = view !== "entities";
    byId("log-filter-form").hidden = view !== "request-logs";
    byId("log-note").hidden = true;
    byId("request-overview").hidden = view !== "request-logs";
    byId("log-pagination").hidden = view !== "request-logs";
    byId("entity-layout-controls").hidden = view !== "entities";
    byId("entity-description").hidden = view !== "entities";
    byId("entity-graph").hidden = view !== "entities" || state.entityLayout !== "relationships";
    byId("workspace-grid").classList.toggle("entities-view", view === "entities");
    detailPanel.hidden = collection || library || ["entities", "request-logs"].includes(view);
    if (collection) setText(byId("list-title"), msg("Memories"));
    if (view === "request-logs") setText(byId("list-title"), msg("Captured requests"));
    byId("workspace-grid").classList.toggle("logs-view", view === "request-logs");
    byId("search-form").hidden = originals || Boolean(memoryId) || (!collection && view !== "retrieve");
    byId("reflect-form").hidden = view !== "reflect";
    setText(byId("query-label"), view === "retrieve" ? msg("What would you like to retrieve?") : msg("Filter loaded items"));
    setAttribute(byId("query"), "placeholder", msg(collection ? "Filter by text or source" : "Ask for supporting evidence"));
    byId("retrieval-mode-field").hidden = view !== "retrieve";
    setText(byId("search-form").querySelector("button"), msg("Retrieve evidence"));
    byId("profile-form").hidden = view !== "profiles";
    byId("refresh-profile").hidden = view !== "profiles";
    byId("profile-refresh-controls").hidden = view !== "profiles";
    const detailTitle = view === "profiles" ? savedProfileName(state.profileId) : view === "configs" ? viewLabel(view) : msg("Details");
    setText(byId("detail-title"), detailTitle);
    byId("add-profile").hidden = view !== "profiles";
    byId("remove-profile").hidden = view !== "profiles" || state.profileId === "user";
    byId("saved-profile-list").hidden = view !== "profiles";
    listPanel.hidden = view === "configs";
    byId("workspace-grid").classList.toggle("profile-view", view === "profiles");
    byId("workspace-grid").classList.toggle("configs-view", view === "configs");
    byId("item-list").hidden = view === "profiles" || (view === "entities" && state.entityLayout === "relationships");
    byId("refresh-list").hidden = ["profiles", "retrieve", "reflect", "request-logs"].includes(view);
    for (const tab of document.querySelectorAll("[data-view]")) {
      tab.setAttribute("aria-pressed", String(tab.dataset.view === (collection ? "memories" : view)));
    }
    if (originals) return loadOriginals(false, returning);
    if (view === "home") {
      loadHome();
      return;
    }
    if (view === "retrieve") {
      showRecallDefault();
      if (state.latestRetrieval) {
        showRetrievedEvidence(state.latestRetrieval, true);
      } else {
        byId("detail").replaceChildren(element("p", msg("Enter a query to retrieve cited evidence. Open a result to inspect it.")));
      }
      return;
    }
    if (view === "reflect") {
      byId("detail").replaceChildren(element("h3", msg("Ready to reflect")), element("p", msg("Ask a question to generate a cited response from eligible memory.")));
      return;
    }
    if (view === "profiles") {
      renderSavedProfiles();
      listSavedProfiles();
      if (byId("profile-policy-settings").open) profilePolicy();
      loadProfile();
      return;
    }
    if (view === "configs") {
      loadUserConfigs();
      return;
    }
    loadList(false, true, { navigate: !refresh }).catch(showError);
  }

  let homeRequest = 0;
  const homePreviewLimit = 5;
  function loadHome(force = false) {
    const request = ++homeRequest;
    const content = byId("home-content");
    const facts = browseRead(basicPage, force);
    const insights = browseRead(insightPage, force);
    const stats = browseRead(statsPath, force);
    const current = () => request === homeRequest && state.view === "home" &&
      browseCache.get(basicPage) === facts && browseCache.get(insightPage) === insights &&
      browseCache.get(statsPath) === stats;
    // Each panel can show its last successful data even when another read fails.
    if (!force) renderAvailable();
    for (const entry of [facts, insights, stats]) {
      entry.pending?.then(() => {
        if (current()) renderAvailable(entry);
      }, error => {
        if (!current()) return;
        if (!entry.data) renderAvailable(entry);
        if (force || entry !== stats) showError(error);
      });
    }

    function renderAvailable(changed) {
      if (changed !== stats) {
        if (facts.data) renderPreview(facts.data, insights.data);
        else content.replaceChildren(element("p", msg(facts.pending ? "Loading details…" : "Unable to load overview.")));
      }
      if (stats.data || !stats.pending) renderSummary(facts.data, insights.data, stats.data);
    }

    function renderPreview(facts, insights) {
      state.collectionUpdatedAt.memories = facts.updated_at || null;
      renderCollectionUpdated();
      content.replaceChildren();
      const overview = element("div", undefined, "home-overview");
      const recentMemories = (facts.items || []).slice(0, homePreviewLimit).map(memoryDisplayItem);
      const recentItems = [...recentMemories, ...(insights?.items || []).slice(0, homePreviewLimit)];
      const selectRecord = item => openMemory(item.insight_id || item.memory_id, item.kind);
      if (recentItems.length) {
        const mapCard = element("section", undefined, "card home-map");
        const graph = element("div", undefined, "memory-constellation");
        mapCard.append(element("h3", msg("Source map")), graph);
        drawMemoryConstellation(graph, recentItems, {
          element, msg, setAttribute, onSelect: selectRecord,
          description: msg("Lines show sources cited by recent memories from messages and insights (up to {limit} of each).", { limit: homePreviewLimit }),
        });
        overview.append(mapCard);
      }
      const section = element("section", null, "card");
      const updated = element("p", null, "muted home-updated");
      updated.append(element("span", msg("Last indexed")), element("span", () => facts.updated_at ? displayTime(facts.updated_at) : "—"));
      section.append(element("h3", msg("Recent {limit} memories from messages", { limit: homePreviewLimit })), updated);
      for (const item of recentMemories) {
        const row = button(undefined, () => selectRecord(item), "home-record secondary");
        row.append(element("span", item.text || item.memory_id));
        section.append(row);
      }
      if (!recentMemories.length) section.append(element("p", msg("No current {view} are available.", { view: viewLabel("memories") })));
      overview.append(section);
      content.append(overview);
    }

    function renderSummary(facts, insights, stats) {
      content.querySelector(".home-summary")?.remove();
      const categories = ["fact", "preference", "experience"];
      const linkKinds = ["temporal", "semantic", "entity", "causal"];
      const countsFor = (group, keys) => keys.every(key => validCount(group?.[key])) ? keys.map(key => group[key]) : null;
      const memoryCounts = countsFor(stats?.memory_categories, categories);
      const linkCounts = countsFor(stats?.link_types, linkKinds);
      const totalOf = counts => counts?.reduce((sum, count) => sum + count, 0);
      const openMemoryLinks = kind => {
        for (const control of byId("memory-link-types").querySelectorAll("button")) {
          control.setAttribute("aria-pressed", String(kind ? control.dataset.linkKind === kind : !control.disabled));
        }
        state.collectionLayout = "links";
        setView("memories", "push", { sourceId: "" });
      };
      const summary = element("div", undefined, "card home-summary");
      const totals = element("div", undefined, "home-totals");
      for (const [label, count, open] of [
        ["Memories from messages", totalOf(memoryCounts) ?? facts?.total, () => setView("memories")],
        ["Insights", insights?.total, () => setView("insights")],
        ["Resources", validCount(stats?.resource_count) ? stats.resource_count : null, () => setView("resources")],
        ["Memory links", totalOf(linkCounts), () => openMemoryLinks()],
      ]) {
        const card = count != null ? button(undefined, open, "home-total") : element("div", undefined, "home-total");
        card.append(element("span", msg(label)), element("strong", () => formatCount(count)));
        totals.append(card);
      }
      const distributions = element("div", undefined, "home-distributions");
      const distribution = (title, keys, labels, counts, totalLabel, emptyLabel, onSelect) => {
        const section = element("section", undefined, "home-distribution");
        setAttribute(section, "aria-label", msg(title));
        section.append(element("h3", msg(title)));
        if (!counts) {
          section.append(element("p", msg("Unavailable"), "muted"));
          return section;
        }
        const total = totalOf(counts);
        section.append(element("p", msg(totalLabel, { count: () => formatCount(total) }), "home-distribution-total muted"));
        if (!total) {
          section.append(element("p", msg(emptyLabel), "muted"));
          return section;
        }
        const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        svg.setAttribute("class", "home-distribution-bar");
        svg.setAttribute("width", "100%");
        svg.setAttribute("height", "12");
        svg.setAttribute("aria-hidden", "true");
        const legend = element("ul", undefined, "home-distribution-legend");
        let offset = 0;
        counts.forEach((count, index) => {
          if (keys[index] === "causal" && count === 0) return;
          const segment = document.createElementNS(svg.namespaceURI, "rect");
          segment.setAttribute("x", `${offset / total * 100}%`);
          segment.setAttribute("width", `${count / total * 100}%`);
          segment.setAttribute("height", "12");
          segment.setAttribute("class", `home-color-${keys[index]}`);
          svg.append(segment);
          offset += count;

          const item = element("li");
          const row = button(undefined, () => onSelect(keys[index]), "home-distribution-row");
          const swatch = element("span", undefined, `home-swatch home-color-${keys[index]}`);
          swatch.setAttribute("aria-hidden", "true");
          row.append(swatch, element("span", msg(labels[index])), element("span", () => formatCount(count)),
            element("span", () => new Intl.NumberFormat(language, { style: "percent", maximumFractionDigits: 1 }).format(count / total), "muted"));
          item.append(row);
          legend.append(item);
        });
        section.append(svg, legend);
        return section;
      };
      distributions.append(
        distribution("Memory composition", categories, ["Facts", "Preferences", "Experiences"], memoryCounts, "{count} memories from messages", "No memories from messages yet.",
          category => {
            state.collectionLayout = "table";
            setView("memories", "push", { category, sourceId: "" });
          }),
        distribution("Link types", linkKinds, ["Temporal", "Semantic", "Entity", "Causal"], linkCounts, "{count} memory links", "No memory links yet.", openMemoryLinks),
      );
      summary.append(totals, distributions);
      content.prepend(summary);
    }
  }

  function selectedProfileRoute() {
    return state.profileId === "user" ? "profile" : `profiles/${encodeURIComponent(state.profileId)}`;
  }

  function savedProfileName(id) {
    return id === "user" ? msg("Default Profile") : state.savedProfiles.get(id) || id;
  }

  function renderSelectedProfile() {
    for (const row of byId("saved-profile-list").querySelectorAll("button")) {
      row.setAttribute("aria-current", String(row.dataset.profileId === state.profileId));
    }
    setText(byId("detail-title"), savedProfileName(state.profileId));
    byId("remove-profile").hidden = state.view !== "profiles" || state.profileId === "user";
    byId("remove-profile").disabled = state.profileRemovalPending;
  }

  function renderSavedProfiles() {
    const rows = [...state.savedProfiles.keys()].map(id => {
      const row = element("li");
      const select = button(undefined, () => selectSavedProfile(id), "list-item");
      select.dataset.profileId = id;
      select.append(element("span", savedProfileName(id)));
      if (id === "user") select.append(element("small", msg("Built-in")));
      row.append(select);
      return row;
    });
    byId("saved-profile-list").replaceChildren(...rows);
    renderSelectedProfile();
  }

  async function listSavedProfiles() {
    const generation = state.generation;
    const requestId = ++state.profileListRequest;
    const isCurrent = () => current(generation) && state.view === "profiles" && requestId === state.profileListRequest;
    try {
      const result = await json(route("profiles"));
      if (!isCurrent()) return;
      const profiles = (result.items || []).map(item => [item.profile_id, item.name]);
      state.savedProfiles = new Map([["user", null], ...profiles]);
      renderSavedProfiles();
    } catch (error) { if (isCurrent()) showError(error); }
  }

  function selectSavedProfile(profileId) {
    state.profileId = profileId;
    byId("profile-evidence-packing").value = "";
    byId("profile-packing-control").hidden = true;
    renderSelectedProfile();
    state.savedProfileInstruction = "";
    byId("profile-instruction").value = "";
    setText(byId("profile-instruction-status"), "");
    byId("profile-use-default").hidden = true;
    byId("detail").replaceChildren();
    state.profileUpdatedAt = null;
    state.profileRevision = null;
    renderCollectionUpdated();
    state.profilePolicyRequest += 1;
    byId("profile-policy-fields").replaceChildren();
    if (byId("profile-policy-settings").open) profilePolicy();
    loadProfile();
  }

  async function createSavedProfile() {
    const generation = state.generation;
    const nameField = byId("new-profile-name");
    const name = nameField.value.trim();
    const instruction = byId("new-profile-instruction").value.trim();
    const submit = byId("create-saved-profile");
    const cancel = byId("cancel-create-profile");
    const dialog = byId("create-profile-dialog");
    const errorField = byId("create-profile-error");
    if (submit.disabled) return;
    const nameLength = [...name].length;
    if (nameLength === 0 || nameLength > 128) {
      setText(errorField, msg(nameLength ? "Use 128 characters or fewer for the profile name." : "Enter a profile name."));
      nameField.focus();
      return;
    }
    setText(errorField, "");
    submit.disabled = cancel.disabled = true;
    try {
      const created = await json(route("profiles"), { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name, ...(instruction ? { instruction } : {}) }) });
      if (!current(generation)) return;
      dialog.close();
      byId("create-profile-form").reset();
      state.profileListRequest += 1;
      state.savedProfiles.set(created.profile_id, created.name);
      if (state.view === "profiles") {
        renderSavedProfiles();
        selectSavedProfile(created.profile_id);
        listSavedProfiles();
      }
    } catch (error) {
      if (!current(generation) || !dialog.open) return;
      const duplicate = error.message === "ProfileAlreadyExists";
      setText(errorField, duplicate ? msg("A profile with this name already exists.") : errorMessage(error));
      if (duplicate) nameField.focus();
    } finally {
      if (current(generation)) submit.disabled = cancel.disabled = false;
    }
  }

  async function removeSavedProfile() {
    const profileId = state.profileId;
    if (profileId === "user" || state.profileRemovalPending) return;
    const name = savedProfileName(profileId);
    if (!window.confirm(translate(msg("Remove Profile {name}? Its saved content and automatic refresh settings will be removed.", { name })))) return;
    const generation = state.generation;
    state.profileRemovalPending = true;
    byId("remove-profile").disabled = true;
    state.profileListRequest += 1;
    try {
      await request(route(`profiles/${encodeURIComponent(profileId)}`), { method: "DELETE" });
      if (!current(generation)) return;
      state.profileListRequest += 1;
      state.savedProfiles.delete(profileId);
      const wasSelected = state.profileId === profileId;
      if (wasSelected) state.profileId = "user";
      if (state.view === "profiles") {
        renderSavedProfiles();
        if (wasSelected) {
          selectSavedProfile("user");
          byId("saved-profile-list").querySelector('[data-profile-id="user"]').focus();
        }
        listSavedProfiles();
      }
      status(msg("Profile {name} removed.", { name }));
    } catch (error) {
      if (current(generation)) showError(error);
    } finally {
      if (current(generation)) {
        state.profileRemovalPending = false;
        byId("remove-profile").disabled = false;
      }
    }
  }

  async function profilePolicy(save = false) {
    const form = byId("profile-policy-form");
    const fields = byId("profile-policy-fields");
    const apply = byId("save-profile-policy");
    const info = byId("profile-policy-status");
    if (save && (apply.disabled || !validProfileTriggers(form))) return;
    const generation = state.generation;
    const profileId = state.profileId;
    const scope = byId("profile-policy-scope").value;
    const requestId = ++state.profilePolicyRequest;
    const active = () => current(generation) && state.view === "profiles" &&
      profileId === state.profileId && requestId === state.profilePolicyRequest;
    const path = scope === "user" ? "profile/policy" : `profiles/${encodeURIComponent(profileId)}/policy`;
    if (!save) {
      fields.replaceChildren();
      state.profileChanges = {};
    }
    apply.disabled = fields.disabled = true;
    setText(info, msg(save ? "Saving settings…" : "Loading settings…"));
    try {
      const result = await json(route(path), {
        shouldHandleUnauthorized: active,
        ...(save && { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(state.profileChanges) }),
      });
      if (!active()) return;
      state.profileChanges = {};
      const change = (key, value) => {
        if (value === undefined) delete state.profileChanges[key];
        else state.profileChanges[key] = value;
        apply.disabled = !Object.keys(state.profileChanges).length;
        // Undoing the last draft can finish a deferred switch back to default instructions.
        if (apply.disabled && !fields.disabled) restorePackingSetting();
      };
      const parent = result.baseline || result.policy;
      fields.replaceChildren(...Object.entries(policyFields)
        .filter(([key]) => Object.hasOwn(result.policy, key))
        .map(([key, name]) => profileField(key, name, result.policy[key], parent[key], Object.hasOwn(result.overrides, key), change)));
      groupProfileSchedules(fields);
      previewProfileTriggers(fields, parent);
      if (result.paused) fields.append(element("strong", msg("Paused")));
      if (result.pending_mode) fields.append(labelValue(msg("Pending mode"), profileValue("mode", result.pending_mode)));
      if (result.last_success_at) fields.append(labelValue(msg("Last successful refresh"), () => displayTime(result.last_success_at)));
      if (result.last_full_at) fields.append(labelValue(msg("Last full refresh"), () => displayTime(result.last_full_at)));
      setText(info, save ? msg("Settings saved.") : "");
    } catch (error) {
      if (active()) setText(info, errorMessage(error));
    } finally {
      if (active()) {
        fields.disabled = false;
        apply.disabled = !Object.keys(state.profileChanges).length;
      }
    }
  }

  function profileReadCurrent(generation, requestId) {
    return current(generation) && state.view === "profiles" && requestId === state.profileRequest;
  }

  function trackProfileRefresh(operationId, generation, requestId) {
    window.setTimeout(async () => {
      if (!profileReadCurrent(generation, requestId)) return;
      try {
        const operation = await json(route(`operations/${encodeURIComponent(operationId)}`));
        if (!profileReadCurrent(generation, requestId)) return;
        if (["pending", "processing"].includes(operation.status)) {
          trackProfileRefresh(operationId, generation, requestId);
        } else {
          loadProfile();
        }
      } catch (error) {
        if (profileReadCurrent(generation, requestId)) showError(error);
      }
    }, 3000);
  }

  async function loadProfile() {
    const generation = state.generation;
    const requestId = ++state.profileRequest;
    try {
      status(msg("Loading User Profile…"));
      const profile = await json(route(selectedProfileRoute()));
      if (!profileReadCurrent(generation, requestId)) return false;
      const message = showProfile(profile);
      status(message || msg("User Profile loaded."));
      const refresh = profile.refresh_operation;
      if (["accepted", "running"].includes(refresh?.status)) {
        trackProfileRefresh(refresh.operation_id, generation, requestId);
      }
      return true;
    } catch (error) {
      if (profileReadCurrent(generation, requestId)) showError(error);
      return false;
    }
  }

  function profileParagraph(text) {
    const paragraph = element("p");
    let start = 0;
    for (const match of text.matchAll(/\*\*([^*\n]+)\*\*/g)) {
      paragraph.append(document.createTextNode(text.slice(start, match.index)), element("strong", match[1]));
      start = match.index + match[0].length;
    }
    paragraph.append(document.createTextNode(text.slice(start)));
    return paragraph;
  }

  function renderProfileContent(content) {
    try {
      const parsed = JSON.parse(content);
      if (parsed !== null && typeof parsed === "object") {
        return element("pre", JSON.stringify(parsed, null, 2), "source-text");
      }
    } catch (_) {
      // The content is Markdown or another text format.
    }
    if (!content.startsWith("## Main content\n")) return element("pre", content, "source-text");
    const rendered = element("div", undefined, "profile-content");
    const mainContent = content.split("\n\n## References\n", 1)[0];
    for (const line of mainContent.split("\n")) {
      if (!line.trim()) continue;
      if (line.startsWith("## ")) rendered.append(element("h4", line.slice(3)));
      else rendered.append(profileParagraph(line.startsWith("- ") ? line.slice(2) : line));
    }
    return rendered;
  }

  function profileStatusLine(profile, statusOverride) {
    const labels = {
      current: msg("Up to date"),
      dirty: msg("Out of date"),
      stale: msg("Out of date"),
      partial: msg("Some inputs unavailable"),
      uncovered: msg("Up to date"),
      missing: profile.profile_revision == null ? msg("Not created") : msg("Needs rebuild"),
    };
    const line = element("div", undefined, "profile-freshness");
    setAttribute(line, "aria-label", msg("User Profile status"));
    const badge = element("span", statusOverride || labels[profile.freshness] || msg("Status unknown"), "profile-state");
    badge.dataset.freshness = profile.freshness || "unknown";
    line.append(badge);
    return line;
  }

  function showProfileUpdated(profile) {
    state.profileUpdatedAt = profile.updated_at || null;
    state.profileRevision = profile.profile_revision ?? null;
    renderCollectionUpdated();
  }

  function renderCollectionUpdated() {
    const node = byId("collection-updated");
    if (state.view === "originals") {
      node.hidden = true;
      return;
    }
    const view = ["insights", "resources", "profiles"].includes(state.view) ? state.view : "memories";
    const timestamp = view === "profiles" ? state.profileUpdatedAt : state.collectionUpdatedAt[view];
    const label = { memories: "Memory updated {time}", insights: "Insight updated {time}", resources: "Resource updated {time}", profiles: "Profile updated {time}" }[view];
    const updated = timestamp ? new Date(timestamp) : null;
    if (updated && !Number.isNaN(updated.getTime())) {
      const time = element("time", msg(label, {
        time: updated.toLocaleString(language, { dateStyle: "medium", timeStyle: "short" }),
      }));
      time.dateTime = timestamp;
      setAttribute(time, "title", () => updated.toLocaleString(language, { dateStyle: "full", timeStyle: "long" }));
      node.replaceChildren(time);
      node.hidden = false;
    } else if (view === "profiles" && state.profileRevision != null) {
      node.replaceChildren(element("span", msg("Profile update time not recorded")));
      node.hidden = false;
    } else {
      node.replaceChildren();
      node.hidden = true;
    }
  }

  async function loadProfileHeader() {
    const generation = state.generation;
    const requestId = state.profileRequest;
    try {
      const profile = await json(route("profile?max_tokens=0"));
      if (current(generation) && state.user && requestId === state.profileRequest) showProfileUpdated(profile);
    } catch (_) {
      // The header time is optional; the User Profile view reports read errors.
    }
  }

  function restorePackingSetting() {
    const fields = byId("profile-policy-fields");
    if (state.profileId !== "user" || state.savedProfileInstruction ||
        byId("profile-policy-scope").value !== "profile" || !fields.childElementCount ||
        fields.querySelector('[name="evidence_packing"]')) return;
    if (byId("profile-policy-settings").open) profilePolicy();
    else fields.replaceChildren();
  }

  function showProfileInstruction(instruction) {
    const editor = byId("profile-instruction");
    if (editor.value === state.savedProfileInstruction) editor.value = instruction;
    const changedEligibility = Boolean(state.savedProfileInstruction) !== Boolean(instruction);
    state.savedProfileInstruction = instruction;
    byId("profile-packing-control").hidden = state.profileId !== "user" || Boolean(instruction);
    if (changedEligibility && state.profileId === "user" && byId("profile-policy-scope").value === "profile") {
      const fields = byId("profile-policy-fields");
      if (instruction) {
        fields.querySelector('[name="evidence_packing"]')?.closest(".config-setting").remove();
        delete state.profileChanges.evidence_packing;
        byId("save-profile-policy").disabled = !Object.keys(state.profileChanges).length;
      } else if (!Object.keys(state.profileChanges).length) {
        restorePackingSetting();
      }
    }
    setText(byId("profile-instruction-status"), instruction
      ? msg("Saved custom instruction active; it supplements the default prompt.")
      : msg("Default prompt active; no saved custom instruction."));
    byId("profile-use-default").hidden = !instruction;
  }

  function showProfile(profile) {
    showProfileUpdated(profile);
    showProfileInstruction(profile.instruction || "");
    setText(byId("profile-default-prompt"), profile.default_prompt);
    setText(byId("refresh-profile"), profile.profile_revision == null ? msg("Create profile") : msg("Refresh profile"));
    const detail = byId("detail");
    const failedInputs = profile.failed_inputs || 0;
    const blockedInputs = profile.blocked_inputs || 0;
    const uncoveredInputs = profile.uncovered_inputs || 0;
    const refresh = profile.refresh_operation;
    let refreshLabel, refreshMessage;
    if (["accepted", "running"].includes(refresh?.status)) {
      refreshLabel = msg(refresh.status === "accepted" ? "Pending" : "Processing");
      refreshMessage = msg("User Profile creation/refresh pending; operation {id}.", { id: refresh.operation_id });
    } else if (["partial_failed", "failed_terminal"].includes(refresh?.status)) {
      refreshLabel = msg("Failed");
      refreshMessage = msg("Last profile refresh failed ({reason}).", {
        reason: refresh.error_detail || refresh.error || translate(msg("Status unknown")),
      });
    } else if (refresh?.status === "cancelled") {
      refreshLabel = msg("Cancelled");
      refreshMessage = msg("Last profile refresh was cancelled.");
    }
    detail.replaceChildren();
    detail.append(profileStatusLine(profile, profile.profile_revision == null ? refreshLabel : null));
    if (profile.content) detail.append(renderProfileContent(profile.content));
    if (refreshMessage) detail.append(element("p", refreshMessage));
    if (blockedInputs > 0) detail.append(labelValue(msg("Failed initial processing"), blockedInputs));
    let message = "";
    if (!profile.content && !(profile.profile_revision == null && refreshMessage)) {
      if ((profile.omitted || []).some(item => item.reason === "budget")) {
        message = msg("This User Profile exceeds the server's display limit.");
      } else if (profile.profile_revision == null) {
        message = msg("No generated User Profile yet. Use Create profile to create one from eligible inputs.");
      } else if (profile.freshness === "missing") {
        message = msg("This stored revision has no User Profile document. Use Refresh profile to build one from current sources.");
      } else {
        message = msg("The stored User Profile is unavailable for these inputs. Refresh it to rebuild from current sources.");
      }
      detail.append(element("p", message));
    }
    if (blockedInputs > 0) detail.append(element("p", msg("{count} memory input{plural} could not be prepared. Check the input operation before refreshing the User Profile.", { count: blockedInputs, plural: blockedInputs === 1 ? "" : "s" })));
    if (profile.packing || failedInputs > 0 || uncoveredInputs > 0) {
      const generationDetails = element("details");
      generationDetails.append(element("summary", msg("Generation details")));
      if (profile.packing) {
        const { requested, applied, grouped_facts, memory_tokens, input_tokens } = profile.packing;
        const mode = name => translate(profileValue("evidence_packing", name));
        generationDetails.append(
          labelValue(msg("Revision"), profile.profile_revision),
          labelValue(msg("Evidence packing"), () => requested === applied ? mode(applied) : `${mode(requested)} → ${mode(applied)}`),
          labelValue(msg("Grouped facts"), grouped_facts),
          labelValue(msg("Evidence tokens"), memory_tokens),
          labelValue(msg("Model input tokens"), input_tokens),
        );
      }
      if (failedInputs > 0) {
        generationDetails.append(labelValue(msg("Failed Insight inputs"), failedInputs));
        generationDetails.append(element("p", msg("{count} Insight input{plural} failed. {lead} only ready information.", { count: failedInputs, plural: failedInputs === 1 ? "" : "s", lead: profile.content ? msg("This User Profile uses") : msg("A refreshed User Profile can use") })));
      }
      if (uncoveredInputs > 0) generationDetails.append(labelValue(msg("Insights outside this summary"), uncoveredInputs));
      detail.append(generationDetails);
    }
    const references = profile.references || [];
    if (references.length) {
      const referenceDetails = element("details", undefined, "profile-references");
      referenceDetails.append(element("summary", msg("Reference details ({count})", { count: references.length })));
      for (const [index, reference] of references.entries()) {
        const row = element("div", undefined, "citation");
        if (reference.kind === "profile_data") {
          row.append(element("p", msg("[{index}] Provided profile details", { index: index + 1 })));
          row.append(labelValue(msg("Source"), reference.profile_data_id));
        } else {
          const passages = reference.passages || [reference];
          const dates = [...new Set(passages.filter(passage => passage.event_time).map(passage => passage.event_time.slice(0, 10)))];
          row.append(element("p", dates.length ? msg("[{index}] Conversation on {dates}", { index: index + 1, dates: dates.join("; ") }) : msg("[{index}] Conversation", { index: index + 1 })));
          for (const passage of passages) {
            row.append(labelValue(msg("Conversation"), passage.source_id));
            row.append(labelValue(msg("Passage"), passage.passage_id));
          }
        }
        referenceDetails.append(row);
      }
      detail.append(referenceDetails);
    }
    return refreshMessage || message;
  }

  async function refreshProfile(body = {}) {
    body = { ...body, mode: byId("profile-refresh-mode").value };
    const packing = byId("profile-evidence-packing");
    if (packing.value && !body.instruction && !byId("profile-packing-control").hidden) {
      body.evidence_packing = packing.value;
    }
    const generation = state.generation;
    const requestId = ++state.profileRequest;
    try {
      status(msg("Checking User Profile inputs…"));
      const outcome = await json(route(`${selectedProfileRoute()}/refresh`), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!current(generation) || state.view !== "profiles" || requestId !== state.profileRequest) return;
      packing.value = "";
      if (body.reset_instruction) byId("profile-instruction").value = "";
      if (body.instruction || body.reset_instruction) showProfileInstruction(body.instruction || "");
      if (outcome.status === "unchanged") {
        if (await loadProfile()) status(msg("Nothing new to create or refresh. Stored User Profile reused with zero generation calls."));
      } else {
        showReceipt(outcome.operation_id, outcome);
        byId("detail").append(button(msg("View User Profile"), loadProfile));
        status(msg("User Profile creation/refresh pending; operation {id}.", { id: outcome.operation_id }));
        trackProfileRefresh(outcome.operation_id, generation, requestId);
      }
    } catch (error) {
      if (current(generation) && state.view === "profiles" && requestId === state.profileRequest) {
        if (error.message === "ProfileInputsNotReady") {
          status(msg("User Profile inputs are not ready. Check the input operation, then try again."), true);
        } else {
          showError(error);
        }
      }
    }
  }

  const parseLabels = value => [...new Set(value.split(",").map(label => label.trim()).filter(Boolean))];

  function readMemory(id, isInsight = false) {
    return json(route(`memories/${encodeURIComponent(id)}?memory_type=${isInsight ? "insight" : "basic"}`));
  }

  async function lookupMemory(id) {
    const items = [];
    if (id !== "." && id !== ".." && !id.includes("/")) {
      try {
        items.push(await readMemory(id));
      } catch (error) {
        if (error.message !== "MemoryUnavailable") throw error;
      }
    }
    return { items, total: items.length, next_after: null };
  }

  async function loadList(append, updateDetail = true, { background = false, navigate = false } = {}) {
    const view = state.view;
    if (view === "originals") return loadOriginals(append, null, updateDetail);
    if (!["memories", "insights", "resources", "profile-data", "entities", "request-logs"].includes(view)) return;
    // Rechecking a visible tab must not supersede a foreground search or a pending list.
    if (background && state.pendingListRequest === state.listRequest) return;
    const generation = state.generation;
    const requestId = background && navigate ? state.listRequest : ++state.listRequest;
    state.pendingListRequest = requestId;
    const detailRequest = state.detailRequest;
    const isCurrent = () => current(generation) && view === state.view && requestId === state.listRequest &&
      (!background || (!state.resourceExport && detailRequest === state.detailRequest));
    const savedTitles = view === "resources" ? new Map() : null;
    pendingResourceListTitles = savedTitles;
    const memoryId = view === "memories" ? state.collectionMemoryId : "";
    const params = new URLSearchParams();
    if (append && state.nextAfter && view !== "request-logs") params.set("after", state.nextAfter);
    if (view === "memories" || view === "insights") {
      params.set("memory_type", view === "insights" ? "insight" : "basic");
      if (view === "memories" && state.collectionCategory) params.set("category", state.collectionCategory);
      if (view === "memories" && state.collectionRole) params.set("source_role", state.collectionRole);
      if (view === "memories" && state.collectionSourceId) params.set("source_id", state.collectionSourceId);
    }
    if (view === "resources") {
      for (const label of state.resourceLabels || []) params.append("label", label);
      if (state.resourceQuery) params.set("q", state.resourceQuery);
      if (state.resourceType) params.set("file_type", state.resourceType);
      if (state.resourceStatus) params.set("status", state.resourceStatus);
    }
    if (view === "entities") params.set("query", byId("entity-query").value.trim());
    if (view === "request-logs") {
      if (byId("log-operation").value.trim()) params.set("operation", byId("log-operation").value.trim());
      if (byId("log-request-id").value.trim()) params.set("request_id", byId("log-request-id").value.trim());
      if (state.logErrorsOnly) params.set("errors_only", "true");
      if (byId("log-status").value) params.set("status_code", byId("log-status").value);
      params.set("limit", byId("log-page-size").value);
      params.set("offset", String(state.logOffset));
    }
    const isGraph = view === "entities" && state.entityLayout === "relationships";
    const endpoint = isGraph ? "entities/graph" : view === "insights" ? "memories" : view;
    const suffix = params.size ? `?${params}` : "";
    const path = background && navigate ? state.browsePath : endpoint + suffix;
    const cacheable = !append && !memoryId && ["memories", "insights", "resources", "entities"].includes(view);
    state.browsePath = cacheable ? path : null;
    let entry = cacheable && browseRead(path, !navigate);
    const cached = navigate && entry?.data;
    if (!background && !cached) status(msg("Loading {view}…", { view: viewLabel(view) }));
    try {
      if (cached && !background) display(cached);
      if (entry) {
        if (!entry.pending) return;
        // Only an intervening write can evict the active page. Never retry a current failure.
        while (isCurrent()) {
          try {
            await entry.pending;
          } catch (error) {
            if (browseCache.get(path) === entry) throw error;
          }
          if (!isCurrent() || (cached && state.resourceExport)) return;
          if (browseCache.get(path) === entry) {
            display(entry.data, navigate && (background || Boolean(cached)));
            return;
          }
          entry = browseRead(path);
        }
      } else {
        const data = memoryId ? await lookupMemory(memoryId) : await json(route(path));
        if (!isCurrent()) return;
        display(data);
      }
    } catch (error) {
      if (isCurrent()) {
        if (view === "resources" && !state.items.length) byId("item-list").replaceChildren(element("li", errorMessage(error), "library-empty"));
        else if (updateDetail && detailRequest === state.detailRequest && !state.items.length) byId("detail").replaceChildren(element("p", errorMessage(error)));
        throw error;
      }
    } finally {
      if (state.pendingListRequest === requestId) state.pendingListRequest = null;
      if (pendingResourceListTitles === savedTitles) pendingResourceListTitles = null;
    }
    if (view === "resources" && append) return refreshStaleLibrary();

    function display(data, rechecking = false) {
      // A replacement page can omit selected rows or contain newer versions.
      if (view === "resources" && !append) state.resourceExport?.selected.clear();
      // A title saved during this request takes precedence over its older list snapshot.
      if (savedTitles?.size) {
        for (const row of data.items) {
          if (savedTitles.has(row.resource_id)) row.title = savedTitles.get(row.resource_id);
        }
      }
      if (!append && !memoryId && !params.has("category") && !params.has("source_role") && !params.has("source_id") && ["memories", "insights", "resources"].includes(view)) {
        state.collectionUpdatedAt[view] = data.updated_at || null;
        renderCollectionUpdated();
      }
      if (isGraph) {
        disposeEntityGraph();
        state.items = data.nodes;
        state.graphDispose = drawEntityGraph(byId("entity-graph"), data, { element, button, msg, setAttribute, setText, onSelect: openEntity, onError: showError });
        setText(byId("list-summary"), msg("{count} entities", { count: data.total }));
        if (data.truncated || data.edges_truncated) byId("entity-graph").append(element("p", msg("Showing up to 500 entities and 5,000 co-occurrences. Search to narrow the graph."), "graph-bound-note"));
        if (!data.nodes.length) byId("entity-graph").append(element("p", msg("No entities found."), "graph-empty"));
      } else {
        const followList = !(rechecking && view === "resources") && updateDetail && detailRequest === state.detailRequest;
        applyList(data, append, followList);
        if (view === "resources") {
          state.collectionTotal = data.total;
          setText(byId("list-summary"), listSummary(staleLibraryTotal() ? null : data.total));
        }
      }
      if (!background) status(view === "resources" && staleLibraryTotal() ? ""
        : msg("{count} current {view} shown.", { count: state.items.length, view: viewLabel(view) }));
    }
  }

  function itemKey(item) {
    return item.profile_data_id ? `profile-data:${item.profile_data_id}` : item.resource_id ? `resource:${item.resource_id}`
      : item.kind === "insight" ? `insight:${item.insight_id}` : `memory:${item.memory_id || item.unit_id}`;
  }

  function isMemoryCollection(view = state.view) {
    return view === "memories" || view === "insights" || view === "originals";
  }

  function collectionDate(value, options, missing = msg("Unavailable"), indexedAt) {
    if (!value || !Number.isFinite(Date.parse(value))) return element("span", missing);
    const time = element("time", () => new Intl.DateTimeFormat(language, options).format(new Date(value)));
    time.dateTime = value;
    setAttribute(time, "title", () => indexedAt
      ? `${displayTime(value)}\n${translate(msg("Indexed at"))} ${displayTime(indexedAt)}`
      : displayTime(value));
    return time;
  }

  // The reader changes preview widths. Anchor the selected control, since rows above it rewrap.
  function originalPosition(control) {
    return { top: control.getBoundingClientRect().top, windowTop: window.scrollY };
  }

  function restoreOriginalPosition(control, position) {
    control.focus({ preventScroll: true });
    window.scrollTo(0, position.windowTop);
    byId("item-list").scrollTop += control.getBoundingClientRect().top - position.top;
  }

  function originalRow(item) {
    const row = element("li", undefined, "original-row");
    row.dataset.sourceId = item.source_id;
    const open = button("", () => {
      state.originalPosition = originalPosition(open);
      byId("item-list").querySelector('[aria-current="true"]')?.setAttribute("aria-current", "false");
      open.setAttribute("aria-current", "true");
      inspectSource(item.source_id, item);
    }, "list-item");
    const meta = element("small");
    meta.append(element("span", msg("Added")), " ", collectionDate(item.created_at, { dateStyle: "medium", timeStyle: "short" }), " · ",
      element("span", enumLabel(item.role) || msg("Unavailable")));
    open.append(meta, element("span", item.preview, "item-title"));
    row.append(open);
    const count = msg("Linked memories ({count})", { count: item.memory_count });
    if (item.memory_count) {
      const link = button(count, () => {
        state.originalReturn = {
          sourceId: item.source_id, query: state.originalQuery, pages: state.originalPages,
          ...originalPosition(link),
        };
        state.collectionLayout = "table";
        setView("memories", "push", { sourceId: item.source_id });
      }, "original-link");
      row.append(link);
    } else row.append(element("small", count, "original-count"));
    return row;
  }

  function clearOriginalRows() {
    state.originalPosition = null;
    state.items = [];
    state.nextAfter = null;
    state.originalPages = 0;
    state.originalEpoch = null;
    byId("item-list").replaceChildren();
    byId("load-more").hidden = true;
    setText(byId("list-summary"), "");
  }

  function sourceUnavailable(error) {
    return [401, 403, 404].includes(error.status) || error.message === "SourcePolicyChanged";
  }

  async function loadOriginals(append, returning = null, updateDetail = true) {
    const generation = state.generation;
    const requestId = ++state.listRequest;
    const active = () => current(generation) && requestId === state.listRequest && state.view === "originals";
    const list = byId("item-list");
    const query = state.originalQuery;
    const more = byId("load-more");
    more.hidden = true;
    byId("clear-originals").hidden = !query;
    if (!append) {
      if (updateDetail) closeCollectionDetail();
      clearOriginalRows();
    }
    const detailRequest = state.detailRequest;
    const initialFocus = document.activeElement;
    list.querySelector(".original-error")?.remove();
    status(msg("Loading {view}…", { view: viewLabel("originals") }));
    try {
      // Re-read previously loaded pages on return. Linked memories may have been removed.
      do {
        const data = await json(route("evidence/search"), {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ query, after: state.nextAfter || undefined }),
          shouldHandleUnauthorized: active,
        });
        if (!active()) return;
        if (state.originalEpoch !== null && data.policy_epoch !== state.originalEpoch) throw new Error("SourcePolicyChanged");
        state.originalEpoch = data.policy_epoch;
        state.items.push(...data.items);
        state.nextAfter = data.next_after;
        state.originalPages++;
        list.append(...data.items.map(originalRow));
      } while (state.nextAfter && returning && state.originalPages < returning.pages);
      if (!state.items.length) list.append(element("li", query ? msg("No matching items.") : msg("No searchable sources yet."), "collection-empty"));
      more.hidden = !state.nextAfter;
      setText(byId("list-summary"), msg("{count} shown{support}", { count: state.items.length, support: "" }));
      status("");
      if (returning && detailRequest === state.detailRequest &&
          (document.activeElement === initialFocus || document.activeElement === document.body)) {
        const row = [...list.children].find(node => node.dataset.sourceId === returning.sourceId);
        const target = row?.querySelector(".original-link") || row?.querySelector(".list-item");
        if (target) restoreOriginalPosition(target, returning);
        else byId("original-query").focus();
      }
    } catch (error) {
      if (!active()) return;
      const stale = error.status === 422 || sourceUnavailable(error);
      if (stale) {
        closeCollectionDetail();
        clearOriginalRows();
      }
      const failure = element("li", undefined, "original-error collection-empty");
      failure.append(element("p", errorMessage(error)), button(stale ? msg("Refresh") : msg("Retry"),
        () => loadOriginals(!stale && append, returning)));
      list.append(failure);
      showError(error);
    }
  }

  function applyLinkVisibility(graph) {
    const enabled = new Set([...byId("memory-link-types").querySelectorAll('button[aria-pressed="true"]:enabled')].map(control => control.dataset.linkKind));
    for (const line of graph.querySelectorAll(".memory-link-edge")) {
      line.toggleAttribute("hidden", !enabled.has(line.dataset.kind));
    }
  }

  function updateGraphSelection(container) {
    const nodes = container.querySelectorAll('svg [role="button"]');
    if (!nodes.length) return;
    const item = state.items.find(record => itemKey(record) === state.selectedItemKey);
    for (const node of nodes) {
      const selected = item && (node.hasAttribute("data-unit-id") ? node.dataset.unitId === item.unit_id
        : node.dataset.memoryId === (item.memory_id || item.insight_id));
      node.setAttribute("aria-current", String(Boolean(selected)));
    }
  }

  async function renderLinkGraph(container, items) {
    const shown = items.slice(0, 200);
    const ids = shown.map(item => item.unit_id);
    // Links belong to the exact displayed page. Appended pages stay view-local.
    const page = browseCache.get(state.browsePath);
    const owner = page?.data?.items === state.items ? page : state;
    const cached = owner.linkRequest;
    // A complete graph contains every edge of its subsets. A truncated graph only serves its exact set.
    if (!cached || (!cached.complete && cached.ids.size !== ids.length) || !ids.every(id => cached.ids.has(id))) {
      const result = json(route("memory-links"), {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ unit_ids: ids }),
      });
      owner.linkRequest = { ids: new Set(ids), result, complete: false };
    }
    const request = owner.linkRequest;
    container.append(element("p", msg("Loading links…"), "form-note"));
    try {
      const { edges, truncated } = await request.result;
      request.complete = !truncated;
      if (!container.isConnected || owner.linkRequest !== request) return;
      drawMemoryLinkGraph(container, shown, edges, { element, msg, setAttribute, onSelect: openItem });
      updateGraphSelection(container);
      applyLinkVisibility(container);
      if (items.length > shown.length) container.append(element("p", msg("Showing {count} of {total} matching memories.", { count: shown.length, total: items.length }), "form-note"));
      if (truncated) container.append(element("p", msg("Showing the first {count} links.", { count: edges.length }), "form-note"));
    } catch (error) {
      if (owner.linkRequest === request) owner.linkRequest = null;
      if (!container.isConnected) return;
      container.replaceChildren(element("p", errorMessage(error), "form-note"));
    }
  }

  function listSummary(total, support = "") {
    return msg(total == null ? "{count} shown{support}" : "{count} of {total} shown{support}", {
      count: state.items.length, total, support,
    });
  }

  function renderCollection() {
    const list = byId("item-list");
    list.replaceChildren();
    const query = byId("query").value.trim().toLowerCase();
    const items = state.items.map(memoryDisplayItem).filter(item => !query || [
      item.text, insightTitle(item), ...(item.citations || []).map(c => c.source_id),
    ].some(value => value?.toLowerCase().includes(query)));
    const layout = state.collectionMemoryId ? "table" : state.collectionLayout;
    byId("memory-link-types").hidden = layout !== "links";
    for (const control of byId("memory-layouts").children) {
      control.setAttribute("aria-pressed", String(control.dataset.layoutView === layout));
    }
    setText(byId("list-summary"), query ? msg("{count} matching · {loaded} loaded", { count: items.length, loaded: state.items.length })
      : listSummary(state.collectionTotal));
    const body = element("li", undefined, "collection-body");
    list.append(body);
    if (!items.length) {
      body.append(element("p", query || state.collectionMemoryId ? msg("No matching items.") : msg("No current {view} are available.", { view: viewLabel(state.view) }), "collection-empty"));
      if (state.view === "memories" && state.collectionSourceId && !state.items.length) {
        body.append(button(msg("View original evidence"), () => inspectSource(state.collectionSourceId)));
      }
      return;
    }
    if (layout === "links") {
      const graph = element("div", undefined, "memory-link-graph");
      body.append(graph);
      renderLinkGraph(graph, items);
      return;
    }
    if (layout === "map") {
      const graph = element("div", undefined, "memory-constellation");
      body.append(graph);
      drawMemoryConstellation(graph, items, { element, msg, setAttribute, onSelect: openItem });
      updateGraphSelection(graph);
      return;
    }
    const fromMessages = state.view === "memories";
    let rows;
    if (layout === "table") {
      const table = element("table", undefined, "collection-table");
      if (fromMessages) table.classList.add("message-table");
      const header = table.createTHead().insertRow();
      const columns = fromMessages ? ["Memory", "Entities", "Occurred", "Mentioned"] : ["Memory", "Time"];
      for (const key of columns) {
        const th = element("th", msg(key));
        th.scope = "col";
        header.append(th);
      }
      rows = table.createTBody();
      body.append(table);
    }
    let previousDay = null;
    for (const item of items) {
      const control = button("", () => openItem(item), "list-item memory-list-item");
      control.dataset.unitId = item.unit_id || item.memory_id || item.insight_id;
      control.dataset.itemKey = itemKey(item);
      control.setAttribute("aria-current", String(itemKey(item) === state.selectedItemKey));
      control.append(element("span", insightTitle(item) || item.text || msg("Memory"), "item-title"));
      if (item.kind === "insight" && item.subtype) control.append(element("small", enumLabel(item.subtype)));
      if (rows) {
        const row = rows.insertRow();
        row.insertCell().append(control);
        row.addEventListener("click", event => {
          if (!event.target.closest("button")) openItem(item);
        });
        if (fromMessages) {
          const cell = row.insertCell();
          const entities = item.entities || [];
          const chips = element("div", undefined, "collection-entity-chips");
          const previewCount = 2;
          for (const { name } of entities.slice(0, previewCount)) {
            chips.append(element("span", name, "collection-entity-chip"));
          }
          if (entities.length > previewCount) chips.append(element("span", `+${entities.length - previewCount}`));
          cell.append(entities.length ? chips : "—");
          row.insertCell().append(element("span", msg("Occurred"), "collection-date-label"),
            collectionDate(item.occurred_start, { dateStyle: "medium" }, "—"));
        }
        const date = row.insertCell();
        if (fromMessages) {
          const fallback = !item.mentioned_at && item.display_time;
          const label = fallback ? (item.source_created_at ? "Source created" : "Indexed at") : "Mentioned";
          date.append(element("span", msg(label), fallback ? "collection-date-source" : "collection-date-label"));
        }
        date.append(collectionDate(item.display_time, { dateStyle: "medium" }, "—", item.created_at));
      } else {
        const day = item.display_time ? new Date(item.display_time).toDateString() : "";
        if (day !== previousDay) {
          const heading = element("h3");
          heading.append(collectionDate(item.display_time, { dateStyle: "long" }));
          body.append(heading);
          previousDay = day;
        }
        const entry = element("div", undefined, "collection-event");
        entry.append(collectionDate(item.display_time, { timeStyle: "short" }, "—", item.created_at), control);
        body.append(entry);
      }
    }
  }

  function closeCollectionDetail(restoreFocus = false) {
    const control = byId("item-list").querySelector('[aria-current="true"]');
    state.selectedItemKey = null;
    state.detailRequest += 1;
    clearSourceMessages();
    document.querySelector(".detail-panel").hidden = true;
    byId("detail").replaceChildren();
    control?.setAttribute("aria-current", "false");
    if (restoreFocus && control && state.originalPosition) {
      restoreOriginalPosition(control, state.originalPosition);
    } else if (restoreFocus) (control || byId(state.view === "originals" ? "original-query" : "query")).focus();
    state.originalPosition = null;
  }

  const libraryStatuses = {
    accepted: "Pending", running: "In progress", succeeded: "Completed",
    partial_failed: "Partial failure", failed_terminal: "Failed", cancelled: "Cancelled",
  };
  const libraryIcons = {
    copy: "M8 10a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-9a2 2 0 0 1-2-2z M5 16a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2",
    search: "M17 17l4 4 M19 11a8 8 0 1 1-16 0 8 8 0 1 1 16 0",
    clear: "M6 6l12 12 M18 6L6 18",
    expand: "M6 9l6 6 6-6",
    download: "M12 3v12m-5-5 5 5 5-5 M4 15v5h16v-5",
    delete: "M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7m4-7v7",
    document: "M14 2H5v20h14V7l-5-5v5h5 M9 12h6 M9 16h6",
    text: "M4 7V4h16v3 M12 4v16m-4 0h8",
    image: "M3 4h18v16H3z M3 17l5-5 4 4 4-5 5 5 M15 8h.3",
    audio: "M3 10v4 M7 6v12 M12 3v18 M17 7v10 M21 10v4",
  };

  function libraryIcon(name) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    const path = document.createElementNS(svg.namespaceURI, "path");
    path.setAttribute("d", libraryIcons[name]);
    svg.append(path);
    return svg;
  }

  function iconControl(control, icon, label) {
    control.append(libraryIcon(icon));
    setAttribute(control, "aria-label", msg(label));
    setAttribute(control, "title", msg(label));
    return control;
  }

  function librarySize(bytes) {
    if (!validCount(bytes)) return "—";
    const unit = bytes < 1024 ? 0 : bytes < 1024 ** 2 ? 1 : bytes < 1024 ** 3 ? 2 : 3;
    const number = new Intl.NumberFormat(language, { maximumFractionDigits: 1 });
    return number.format(bytes / 1024 ** unit) + " " + ["B", "KB", "MB", "GB"][unit];
  }

  function libraryLabels(labels) {
    const cell = element("td", undefined, "library-labels");
    if (!labels?.length) return cell;
    const chips = element("div");
    for (const label of labels) {
      const chip = button(label, () => {
        const field = byId("resource-filter-labels");
        field.value = [...new Set([...parseLabels(field.value), label])].join(", ");
        byId("resource-filters").requestSubmit();
        field.focus();
      }, "library-chip");
      chip.title = label;
      chips.append(chip);
    }
    if (labels.length > 2) {
      const more = button("+" + (labels.length - 2), () => {
        const open = chips.classList.toggle("expanded");
        more.setAttribute("aria-expanded", String(open));
        setText(more, open ? "−" : "+" + (labels.length - 2));
        setAttribute(more, "aria-label", msg(open ? "Close" : "Show all labels"));
      }, "library-overflow");
      more.setAttribute("aria-expanded", "false");
      setAttribute(more, "aria-label", msg("Show all labels"));
      chips.append(more);
    }
    cell.append(chips);
    return cell;
  }

  function libraryActions(item) {
    const cell = element("td", undefined, "library-actions");
    const download = button("", async () => {
      download.disabled = true;
      try { await downloadOriginal(item, null, { fromList: true }); }
      finally { download.disabled = false; }
    }, "library-icon");
    const remove = button("", () => deleteSource(item.resource_id, "resources", resourceTitle(item), { fromRow: true }), "library-icon library-delete");
    cell.append(iconControl(download, "download", "Download original"), iconControl(remove, "delete", "Delete Resource"));
    for (const action of [download, remove]) action.setAttribute("aria-description", resourceTitle(item));
    return cell;
  }

  // Documents can leave a status filter between pages. Keep selections until export mode ends.
  function staleLibraryTotal() {
    return state.collectionTotal != null && state.items.length > state.collectionTotal;
  }

  async function refreshStaleLibrary() {
    if (!state.resourceExport && staleLibraryTotal()) await loadList(false, false, { background: true });
  }

  function renderLibrary(list) {
    const filtered = state.resourceLabels.length || state.resourceQuery || state.resourceType || state.resourceStatus;
    byId("clear-resource-filters").hidden = !filtered;
    if (!state.items.length) {
      list.append(element("li", filtered ? msg("No documents match these filters.") :
        msg("No current {view} are available.", { view: viewLabel("resources") }), "library-empty"));
      return;
    }
    const table = element("table", undefined, "library-table");
    table.setAttribute("aria-labelledby", "list-title");
    const header = table.createTHead().insertRow();
    for (const label of ["Document", "Passages", "Size", "Labels", "Added", "Actions"]) {
      const heading = element("th", msg(label));
      heading.scope = "col";
      if (label === "Added") heading.setAttribute("aria-sort", "descending");
      header.append(heading);
    }
    const body = table.createTBody();
    for (const item of state.items) {
      const row = body.insertRow();
      const title = resourceTitle(item);
      const name = element("div", undefined, "library-name");
      const checkbox = element("input");
      checkbox.type = "checkbox";
      checkbox.dataset.resourceId = item.resource_id;
      setAttribute(checkbox, "aria-label", msg("Select {title}", { title }));
      checkbox.addEventListener("change", () => {
        const selected = state.resourceExport.selected;
        if (checkbox.checked) selected.add(item.resource_id);
        else selected.delete(item.resource_id);
        renderResourceExport();
      });
      const control = button("", () => openItem(item, control), "list-item");
      control.dataset.unitId = item.resource_id;
      control.setAttribute("aria-current", String(itemKey(item) === state.selectedItemKey));
      const family = item.media_type?.split("/")[0];
      const icon = libraryIcon(["text", "image", "audio"].includes(family) ? family : "document");
      icon.dataset.kind = isPdfResource(item) ? "pdf" : family;
      const text = element("span", undefined, "library-filename");
      const heading = element("span", title, "resource-title");
      heading.title = title;
      text.append(heading);
      if (title !== item.resource_id) {
        const id = element("small", item.resource_id);
        id.title = item.resource_id;
        text.append(id);
      }
      control.append(icon, text);
      name.append(checkbox, control);
      if (item.operation_status && item.operation_status !== "succeeded") {
        const status = element("span", msg(libraryStatuses[item.operation_status] || "Status unknown"), "library-status");
        status.dataset.status = item.operation_status;
        name.append(status);
      }
      row.insertCell().append(name);
      const count = row.insertCell();
      count.append(element("span", () => formatCount(item.passage_count)), element("span", msg("Passages"), "library-caption"));
      if (typeof item.source_searchable === "boolean") {
        setAttribute(count, "title", msg(item.source_searchable ? "Searchable" : "Not searchable"));
      }
      setText(row.insertCell(), () => librarySize(item.byte_length));
      row.append(libraryLabels(item.labels));
      const added = row.insertCell();
      if (Number.isFinite(Date.parse(item.added_at))) {
        const time = element("time", () => Date.now() - Date.parse(item.added_at) < 7 * 86400000
          ? collectionAge(item.added_at) : new Date(item.added_at).toLocaleDateString(language, { dateStyle: "medium" }));
        time.dateTime = item.added_at;
        setAttribute(time, "title", () => displayTime(item.added_at));
        added.append(time);
      } else added.textContent = "—";
      row.append(libraryActions(item));
      row.addEventListener("click", event => {
        if (!event.target.closest("button, input") && window.getSelection().isCollapsed) control.click();
      });
    }
    const wrapper = element("li");
    wrapper.append(table);
    list.append(wrapper);
  }

  function applyList(data, append, updateDetail = true) {
    state.linkRequest = null;
    state.items = append ? state.items.concat(data.items) : data.items;
    state.nextAfter = data.next_after;
    const list = byId("item-list");
    // A pending save can redraw the list after Back restored focus to the document.
    const focusedResource = state.view === "resources" && list.querySelector(".list-item:focus")?.dataset.unitId;
    list.replaceChildren();
    if (["entities", "request-logs"].includes(state.view)) {
      if (state.view === "request-logs") state.requestScope = data.scope;
      renderInspectionTable(list);
      byId("load-more").hidden = state.view === "request-logs" || !state.nextAfter;
      if (state.view === "request-logs") renderRequestOverview(data);
      setText(byId("list-summary"), state.view === "entities" ? msg("{count} entities", { count: data.total }) : "");
      if (!state.items.length && updateDetail) byId("detail").replaceChildren(element("p", msg(state.view === "entities" ? "No entities found." : "No requests match these filters.")));
      return;
    }
    if (isMemoryCollection()) {
      state.collectionTotal = data.total ?? (append ? state.collectionTotal : null);
      // A fresh first page can exclude a selection from a later cursor page.
      if (!append && updateDetail && state.selectedItemKey && !state.items.some(item => itemKey(item) === state.selectedItemKey)) {
        closeCollectionDetail();
      }
      renderCollection();
      byId("load-more").hidden = !state.nextAfter;
      return;
    }
    if (state.view === "resources") {
      if (!append && updateDetail && state.selectedItemKey && !state.items.some(item => itemKey(item) === state.selectedItemKey)) {
        closeLibraryDetail(false);
      }
      renderLibrary(list);
      renderResourceExport();
      if (focusedResource) {
        list.querySelector(`[data-unit-id="${CSS.escape(focusedResource)}"]`)?.focus({ preventScroll: true });
      }
      byId("load-more").hidden = !state.nextAfter;
      return;
    }
    for (const item of state.items) {
      const resource = state.view === "profile-data";
      const retrievedResource = state.view === "retrieve" && item.kind === "resource_passage";
      const citation = retrievedResource ? item.citations?.[0] : null;
      const image = citation?.asset ? citation : null;
      const id = resource ? item.profile_data_id || item.resource_id
        : item.kind === "insight" ? item.insight_id : item.memory_id || item.unit_id;
      const kind = resource ? msg("Profile Data")
        : item.kind === "insight" && item.subtype ? msg("{kind} · {subtype}", { kind: enumLabel(item.kind), subtype: enumLabel(item.subtype) }) : enumLabel(item.kind);
      const row = element("li");
      const title = resource ? resourceTitle(item)
        : image ? image.filename || msg("Image") : insightTitle(item) || item.text || id;
      const control = button("", event => openItem(item, event.currentTarget), "list-item");
      control.append(element("span", title, resource ? "resource-title" : "item-title"));
      control.dataset.unitId = item.unit_id || id;
      control.setAttribute("aria-current", String(itemKey(item) === state.selectedItemKey));
      if (image) {
        control.append(element("small", () => {
          const label = translate(msg("Image")) + (image.image == null ? "" : ` ${image.image}`);
          return image.slide == null ? label : `${translate(msg("Slide"))} ${image.slide} · ${label}`;
        }));
      } else if (!retrievedResource) {
        control.append(element("small", resource ? msg("{kind} · {media} · version {version}", { kind, media: item.media_type, version: item.active_version }) : item.kind === "insight" ? kind : msg("{kind} · {id}", { kind, id })));
      }
      row.append(control);
      list.append(row);
    }
    byId("load-more").hidden = !state.nextAfter;
    setText(byId("list-summary"), listSummary(data.total, state.view === "insights" ? msg(" · supported by memories") : ""));
    if (!append && updateDetail && state.view === "profile-data") {
      if (!state.items.length) {
        state.detailRequest += 1;
        state.selectedItemKey = null;
        clearSourceMessages();
        byId("detail").replaceChildren(element("p", msg("No current {view} are available.", { view: viewLabel(state.view) })));
      } else if (!state.items.some(item => itemKey(item) === state.selectedItemKey)) {
        openItem(state.items[0]);
      }
    }
  }

  function displayTime(value) {
    return value ? new Date(value).toLocaleString(language) : translate(msg("Unavailable"));
  }

  function setLogScope(errorsOnly) {
    state.logErrorsOnly = errorsOnly;
    byId("log-all").setAttribute("aria-pressed", String(!errorsOnly));
    byId("log-errors").setAttribute("aria-pressed", String(errorsOnly));
  }

  function disposeEntityGraph() {
    state.graphDispose?.();
    state.graphDispose = null;
    byId("entity-graph").replaceChildren();
  }

  function closeEntity() {
    const drawer = byId("entity-drawer");
    if (drawer.matches(":popover-open")) drawer.hidePopover();
  }

  function clearEntityDetails(event) {
    if (event.newState !== "closed") return;
    state.detailRequest += 1;
    byId("entity-drawer-content").replaceChildren();
    setText(byId("entity-drawer-title"), "");
  }

  function requestParts(operation) {
    const separator = operation.indexOf(" ");
    const method = separator < 0 ? "" : operation.slice(0, separator);
    const path = separator < 0 ? operation : operation.slice(separator + 1);
    const parts = path.split("/");
    return { method, path, type: parts[2] === "users" ? parts[4] || "users" : parts[2] || "" };
  }

  function renderRequestOverview(data) {
    const summary = data.summary || {};
    setText(byId("log-total-calls"), summary.total_calls == null ? "—" : String(summary.total_calls));
    setText(byId("log-success-rate"), summary.success_rate == null ? "—" : `${Number(summary.success_rate).toFixed(0)}%`);
    const scope = data.scope || {};
    setText(byId("request-scope"), msg("Current scope: {tenant} / {user}", { tenant: scope.tenant_id || "—", user: scope.user_id || state.user }));
    const limit = data.limit || Number(byId("log-page-size").value), offset = data.offset || 0;
    const page = Math.floor(offset / limit) + 1, pages = Math.max(1, Math.ceil(data.total / limit));
    setText(byId("log-page-summary"), msg("{total} requests · Page {page} / {pages}", { total: data.total, page, pages }));
    const controls = byId("log-page-buttons");
    const go = next => { state.logOffset = (next - 1) * limit; loadList(false).catch(showError); };
    const previous = button(msg("Previous page"), () => go(page - 1));
    previous.disabled = page <= 1;
    controls.replaceChildren(previous);
    let previousNumber = 0;
    for (const number of [...new Set([1, page - 1, page, page + 1, pages])].filter(n => n >= 1 && n <= pages).sort((a, b) => a - b)) {
      if (previousNumber && number > previousNumber + 1) controls.append(element("span", "…", "pagination-gap"));
      previousNumber = number;
      const control = button(String(number), () => go(number));
      if (number === page) control.setAttribute("aria-current", "page");
      controls.append(control);
    }
    const next = button(msg("Next page"), () => go(page + 1));
    next.disabled = page >= pages;
    controls.append(next);
  }

  function renderInspectionTable(list) {
    const entities = state.view === "entities";
    const row = element("li", undefined, "table-scroll");
    const table = element("table", undefined, "inspection-table");
    const header = element("tr");
    const labels = entities ? ["Name", "Linked memories", "First seen", "Last seen"] : ["Time", "API type", "Method", "Path", "HTTP status", "Duration", "Request ID", "Account ID", "User ID"];
    for (const label of labels) {
      const cell = element("th", msg(label)); cell.scope = "col";
      if (entities && label === "Linked memories") cell.setAttribute("aria-sort", "descending");
      header.append(cell);
    }
    const head = element("thead"); head.append(header);
    const body = element("tbody");
    for (const item of state.items) {
      const tr = element("tr");
      if (entities) {
        const name = element("td");
        name.append(button(item.name, () => openEntity(item), "table-link secondary"));
        tr.append(name, element("td", String(item.memory_count)), element("td", () => displayTime(item.first_mentioned_at)), element("td", () => displayTime(item.last_mentioned_at)));
      } else {
        const code = element("span", String(item.status), "http-status");
        code.dataset.state = item.status >= 400 ? "error" : "success";
        if (item.error_code) code.title = item.error_code;
        const statusCell = element("td"); statusCell.append(code);
        const id = element("td");
        const copy = button(item.request_id, async () => {
          try { await navigator.clipboard.writeText(item.request_id); status(msg("Request ID copied.")); }
          catch (_) { status(msg("Could not copy. Select the Request ID to copy it manually."), true); }
        }, "table-link secondary request-id");
        setAttribute(copy, "title", msg("Copy Request ID"));
        id.append(copy);
        const parts = requestParts(item.operation);
        tr.append(element("td", () => displayTime(item.time)), element("td", parts.type, "request-api"), element("td", parts.method, "request-method"), element("td", parts.path, "request-operation"), statusCell, element("td", `${Number(item.duration_ms).toFixed(1)} ms`), id, element("td", state.requestScope?.tenant_id || "—"), element("td", state.requestScope?.user_id || state.user));
      }
      body.append(tr);
    }
    table.append(head, body); row.append(table);
    list.append(row);
    if (!state.items.length) {
      const empty = element("p", msg(entities ? "No entities found." : "No requests match these filters."), "table-empty");
      row.append(empty);
    }
  }

  function highlightedChunk(text, mentions, quotes, { spans, mergeOverlaps = false } = {}) {
    const paragraph = element("pre", undefined, "entity-source-chunk");
    // Python offsets count Unicode code points, so convert before slicing in JS.
    const chars = Array.from(text);
    let located = spans;
    if (located == null) {
      located = [];
      for (const name of new Set(mentions.filter(Boolean))) {
        const start = text.indexOf(name);
        // Ambiguous legacy occurrences stay unhighlighted.
        if (start >= 0 && text.indexOf(name, start + 1) < 0 &&
            quotes.some(quote => quote && quote.includes(name) && text.includes(quote))) {
          const left = Array.from(text.slice(0, start)).length;
          located.push([left, left + Array.from(name).length]);
        }
      }
    }
    let start = 0, mark;
    for (const [left, right] of located.filter(span => Array.isArray(span) && span.length === 2)
      .sort((a, b) => a[0] - b[0] || a[1] - b[1])) {
      if (!Number.isInteger(left) || !Number.isInteger(right) || left < 0 || right <= left || right > chars.length) continue;
      if (left < start) {
        if (mergeOverlaps && right > start) {
          mark.append(document.createTextNode(chars.slice(start, right).join("")));
          start = right;
        }
        continue;
      }
      mark = element("mark", chars.slice(left, right).join(""));
      paragraph.append(document.createTextNode(chars.slice(start, left).join("")), mark);
      start = right;
    }
    paragraph.append(document.createTextNode(chars.slice(start).join("")));
    return paragraph;
  }

  function renderCitedEvidence(panel, item, sources) {
    const chunks = new Map();
    for (const citation of item.citations) {
      if (!citation.source_id || !citation.passage_id) continue;
      const quote = citation.quote ?? citation.span?.quote;
      const key = JSON.stringify([citation.source_id, citation.source_version, citation.passage_id,
        citation.support_kind === "resource" ? quote : null]);
      if (!chunks.has(key)) chunks.set(key, { citation, quotes: new Set() });
      if (typeof quote === "string" && quote) chunks.get(key).quotes.add(quote);
    }
    if (!chunks.size) return;

    const title = element("h4", msg("Cited evidence"));
    title.id = "cited-evidence-title";
    panel.setAttribute("aria-labelledby", title.id);
    panel.append(title);
    for (const { citation, quotes } of chunks.values()) {
      const row = element("div", undefined, "citation");
      if (!sources) {
        const resource = citation.support_kind === "resource";
        if (resource) {
          row.append(labelValue(msg("Resource"), citation.source_id));
          if (citation.page != null) row.append(labelValue(msg("Page"), citation.page));
        }
        for (const quote of quotes) row.append(element("blockquote", quote, "source-text"));
        if (resource) row.append(button(msg("Inspect source"), () => openMemoryResource(item, citation)));
        panel.append(row);
        continue;
      }
      const source = sources.get(citation.source_id);
      const sameVersion = Number.isInteger(citation.source_version) && source?.active_version === citation.source_version;
      const passage = sameVersion ? source.passages?.find(item => item.passage_id === citation.passage_id) : null;
      if (passage?.text) {
        const terms = [...quotes];
        row.append(highlightedChunk(passage.text, terms, terms, { mergeOverlaps: true }));
      } else {
        row.append(element("p", msg("Cited passage unavailable."), "form-note"));
        if (sameVersion && source.passages_truncated) {
          for (const quote of quotes) row.append(element("blockquote", quote, "source-text"));
        }
      }
      panel.append(row);
    }
    panel.hidden = false;
  }

  async function openEntity(item) {
    const generation = state.generation, requestId = ++state.detailRequest, view = state.view;
    const drawer = byId("entity-drawer"), content = byId("entity-drawer-content");
    const isCurrent = () => currentDetail(generation, view, requestId) && drawer.matches(":popover-open");
    setText(byId("entity-drawer-title"), item.name);
    content.replaceChildren(element("p", msg("Loading details…")));
    if (!drawer.matches(":popover-open")) drawer.showPopover();
    const memories = element("div", undefined, "entity-timeline");
    const displayedChunks = new Map();
    const originalNames = element("p"), aliases = element("p");
    const nameSets = { original_names: new Set(), aliases: new Set() };
    const moreNames = button(msg("Load more names"), () => loadNames(moreNames.dataset.after));
    function appendNames(data) {
      for (const key of ["original_names", "aliases"]) for (const name of data[key] || []) nameSets[key].add(name);
      originalNames.textContent = [...nameSets.original_names].join(", ") || "—";
      aliases.textContent = [...nameSets.aliases].join(", ") || "—";
      moreNames.hidden = !data.names_next_after; moreNames.dataset.after = data.names_next_after || "";
    }
    async function loadNames(namesAfter) {
      moreNames.disabled = true;
      try {
        const data = await json(route(`entities/${encodeURIComponent(item.entity_id)}/memories?${new URLSearchParams({ names_after: namesAfter })}`));
        if (isCurrent()) appendNames(data);
      } catch (error) { if (isCurrent()) showError(error); }
      finally { moreNames.disabled = false; }
    }
    const more = button(msg("Load more"), () => loadPage(more.dataset.after));
    async function loadPage(after) {
      more.disabled = true;
      try {
        const suffix = after ? `?${new URLSearchParams({ after })}` : "";
        const data = await json(route(`entities/${encodeURIComponent(item.entity_id)}/memories${suffix}`));
        if (!isCurrent()) return;
        if (!after) {
          const info = element("div", undefined, "entity-info-grid");
          info.append(labelValue(msg("Linked memories"), String(data.memory_count ?? item.memory_count)), labelValue(msg("First seen"), () => displayTime(data.first_mentioned_at || item.first_mentioned_at)));
          setText(byId("entity-drawer-title"), data.name);
          appendNames(data);
          content.replaceChildren(info, labelValue(msg("Entity ID"), item.entity_id), element("h4", msg("Original names")), originalNames, element("h4", msg("Aliases")), aliases, moreNames, element("h4", msg("Original chunks")), element("p", msg("Recorded entity mentions are highlighted in their original source chunks."), "form-note"), memories, more);
        }
        for (const memory of data.items) {
          for (const chunk of memory.source_chunks || []) {
            const key = JSON.stringify([chunk.source_id, chunk.source_version, chunk.passage_id]);
            const previous = displayedChunks.get(key);
            if (previous) {
              previous.mentions.push(...chunk.mentions);
              previous.quotes.push(chunk.quote);
              if (chunk.mention_spans != null) previous.spans = [...(previous.spans || []), ...chunk.mention_spans];
              const paragraph = highlightedChunk(chunk.text, previous.mentions, previous.quotes, { spans: previous.spans });
              previous.paragraph.replaceWith(paragraph);
              previous.paragraph = paragraph;
              continue;
            }
            const entry = element("div", undefined, "entity-timeline-entry");
            const paragraph = highlightedChunk(chunk.text, chunk.mentions || [], [chunk.quote], { spans: chunk.mention_spans });
            entry.append(element("small", () => displayTime(memory.mention_time || memory.source_created_at || memory.created_at)), paragraph,
              element("small", msg("Source {source} · chunk {passage}", { source: chunk.source_id, passage: chunk.passage_id }), "form-note"),
              button(msg("Open learned memory"), () => { closeEntity(); openMemory(memory.memory_id); }, "secondary"));
            memories.append(entry);
            displayedChunks.set(key, { paragraph, mentions: [...(chunk.mentions || [])], quotes: [chunk.quote], spans: chunk.mention_spans });
          }
        }
        if (!displayedChunks.size && !data.next_after) memories.replaceChildren(element("p", msg("No original chunks are currently available."), "form-note"));
        more.hidden = !data.next_after; more.dataset.after = data.next_after || "";
      } catch (error) {
        if (isCurrent()) { content.replaceChildren(element("p", errorMessage(error))); showError(error); }
      } finally { more.disabled = false; }
    }
    await loadPage(null);
  }

  function openCollectionReader() {
    if (!isMemoryCollection()) return;
    const panel = document.querySelector(".detail-panel");
    panel.hidden = false;
    byId("close-memory").focus({ preventScroll: true });
    panel.scrollTop = 0;
    if (matchMedia("(max-width: 60rem)").matches) panel.scrollIntoView({ block: "start" });
  }

  function openLibraryDetail(opener) {
    const list = byId("item-list");
    state.libraryReturn = { opener, listTop: list.scrollTop, windowTop: window.scrollY };
    const panel = document.querySelector(".detail-panel");
    panel.hidden = false;
    panel.scrollTop = 0;
    byId("close-memory").focus({ preventScroll: true });
    if (matchMedia("(max-width: 64rem)").matches) panel.scrollIntoView({ block: "start" });
  }

  function closeLibraryDetail(restoreFocus = true) {
    const position = state.libraryReturn;
    const list = byId("item-list");
    const control = position?.opener?.isConnected ? position.opener : list.querySelector('[aria-current="true"]');
    state.libraryReturn = null;
    closeCollectionDetail();
    if (restoreFocus && position) {
      (control || byId("resource-filter-query")).focus({ preventScroll: true });
      list.scrollTop = position.listTop;
      window.scrollTo(0, position.windowTop);
    }
  }

  function pdfReturnAction(opener) {
    if (state.view === "resources") return () => closeLibraryDetail();
    const list = byId("item-list");
    const listTop = list.scrollTop, windowTop = window.scrollY;
    const trace = byId("detail").querySelector(".trace-record");
    const candidates = opener.closest(".trace-candidates");
    const candidatesTop = candidates?.scrollTop;
    return () => {
      state.detailRequest += 1;
      clearSourceMessages();
      const detail = byId("detail");
      if (trace) {
        detail.replaceChildren(trace);
        selectRetrievalView(trace.dataset.view);
      } else if (state.view === "retrieve" && state.latestRetrieval) {
        showRetrieval(state.latestRetrieval);
      } else {
        detail.replaceChildren(element("p", msg("Select an item to inspect its source and readiness.")));
      }
      const control = opener.isConnected ? opener : list.querySelector('[aria-current="true"]');
      control?.focus({ preventScroll: true });
      list.scrollTop = listTop;
      if (candidates) candidates.scrollTop = candidatesTop;
      window.scrollTo(0, windowTop);
    };
  }

  async function openItem(item, opener) {
    const back = opener && (state.view === "resources" || item.kind === "resource_passage") && pdfReturnAction(opener);
    clearSourceMessages();
    if (state.view === "resources") openLibraryDetail(opener);
    else openCollectionReader();
    if (state.view === "retrieve") selectRetrievalView(null);
    state.selectedItemKey = itemKey(item);
    updateGraphSelection(byId("item-list"));
    for (const [index, control] of [...byId("item-list").querySelectorAll(".list-item")].entries()) {
      control.setAttribute("aria-current", String((control.dataset.itemKey || itemKey(state.items[index])) === state.selectedItemKey));
    }
    const generation = state.generation;
    const requestId = ++state.detailRequest;
    const view = state.view;
    byId("detail").replaceChildren(element("p", msg("Loading details…")));
    try {
      const sourceId = view === "resources" ? item.resource_id
        : view === "retrieve" && item.kind === "resource_passage" ? item.citations?.[0]?.source_id : null;
      const pendingTitle = sourceId && pendingResourceTitles.get(`${generation}:${sourceId}`);
      if (pendingTitle) {
        try { await pendingTitle; }
        catch (error) { if (currentDetail(generation, view, requestId)) showError(error); }
        if (!currentDetail(generation, view, requestId)) return;
      }
      if (["resources", "profile-data"].includes(state.view)) {
        const suffix = view === "resources" ? "?include_page_count=true" : "";
        const detail = await readResourceDetail(item, suffix);
        if (!currentDetail(generation, view, requestId)) return;
        showResource(detail, back);
      } else if (state.view === "retrieve" && item.kind === "resource_passage") {
        await showRetrievedResource(item, generation, view, requestId, back);
      } else if (state.view === "retrieve" && !["fact", "insight"].includes(item.kind)) {
        byId("detail").replaceChildren(element("h3", msg("Retrieved passage")), element("p", item.text, "source-text"));
        appendExcerptNotice(byId("detail"), item.excerpt);
        for (const citation of item.citations || []) {
          const detail = byId("detail");
          const passageId = citation.passage_id ?? (item.kind === "passage" ? item.unit_id : undefined);
          detail.append(labelValue(msg("Source"), citation.source_id), labelValue(msg("Passage"), passageId));
          if (item.kind === "passage" && citation.source_id) {
            detail.append(button(msg("Inspect source"), () => inspectSource(citation.source_id, { ...citation, passage_id: passageId })));
          }
          if (citation.source_id && citation.source_version) {
            appendAudioClip(detail, { resource_id: citation.source_id, active_version: citation.source_version }, citation);
          }
        }
      } else {
        const isInsight = item.kind === "insight";
        const id = isInsight ? item.insight_id : item.memory_id;
        const data = await readMemory(id, isInsight);
        if (!current(generation) || state.view !== view || requestId !== state.detailRequest) return;
        await showMemory(data, generation, requestId);
      }
    } catch (error) {
      if (!current(generation) || state.view !== view || requestId !== state.detailRequest) return;
      showError(error);
      byId("detail").replaceChildren(element("p", msg("This item is no longer available under current policy.")));
    }
  }

  function openMemory(id, kind = "fact") {
    const view = kind === "insight" ? "insights" : "memories";
    if (state.view !== view) setView(view);
    openItem(kind === "insight" ? { kind, insight_id: id } : { kind, memory_id: id });
  }

  function relationshipLabel(link) {
    const incoming = link.direction === "incoming";
    if (link.kind === "caused_by") return incoming ? msg("Led to") : msg("Caused by");
    if (link.kind === "updates") return incoming ? msg("Updated by") : msg("Updates");
    if (link.kind === "shared_entity") return msg("Shared entity · {name}", { name: link.entity_name });
    if (link.kind === "temporal") {
      const basis = { event: msg("Event time"), referenced: msg("Referenced time"), mentioned: msg("Mentioned time"), created: msg("Source created"), updated: msg("Source updated") }[link.time_basis] || msg("Time-related");
      const seconds = link.gap_seconds;
      if (seconds === 0) return msg("{basis} · overlapping or same time", { basis });
      const [size, unit] = seconds >= 86400 ? [86400, "day"] : seconds >= 3600 ? [3600, "hour"] : [60, "minute"];
      const amount = Math.max(1, Math.round(seconds / size));
      return msg("{basis} · {duration} apart", { basis, duration: () => new Intl.NumberFormat(language, { style: "unit", unit, unitDisplay: "long" }).format(amount) });
    }
    return msg("Similar meaning");
  }

  const MAP_NEIGHBORS_PER_PAGE = 6;
  const MAP_ROW_HEIGHT_PX = 145;
  const connectionKinds = {
    caused_by: [msg("Cause & effect"), "causal"], updates: [msg("Updates"), "updates"],
    temporal: [msg("Time"), "temporal"], shared_entity: [msg("Shared entity"), "entity"],
    semantic: [msg("Similar meaning"), "semantic"],
  };

  function connectionMap(item, links, page, changePage) {
    const region = element("section", undefined, "connection-map");
    setAttribute(region, "aria-label", msg("Connection map"));
    const peers = new Map();
    for (const link of links) {
      const id = link.memory_kind === "insight" ? link.insight_id : link.memory_id;
      const key = `${link.memory_kind}:${id}`;
      if (!peers.has(key)) peers.set(key, { id, kind: link.memory_kind, text: link.text, links: [] });
      peers.get(key).links.push(link);
    }
    const neighbors = [...peers.values()];
    const start = page * MAP_NEIGHBORS_PER_PAGE;
    const shown = neighbors.slice(start, start + MAP_NEIGHBORS_PER_PAGE);
    const sides = [[], []];
    for (const peer of shown) {
      const directed = peer.links.find(link => ["caused_by", "updates"].includes(link.kind));
      const side = directed ? Number(directed.direction === "incoming") : Number(sides[0].length > sides[1].length);
      sides[side].push(peer);
    }
    const height = Math.max(380, (Math.max(...sides.map(side => side.length)) + 1) * MAP_ROW_HEIGHT_PX);
    const canvas = element("div", undefined, "map-canvas");
    canvas.style.height = `${height}px`;
    const svgElement = (tag, attributes) => {
      const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
      for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
      return node;
    };
    const svg = svgElement("svg", { viewBox: `0 0 1000 ${height}`, preserveAspectRatio: "none", "aria-hidden": "true" });
    const defs = svgElement("defs", {});
    for (const kind of ["caused_by", "updates"]) {
      const marker = svgElement("marker", { id: `map-arrow-${kind}`, viewBox: "0 0 8 8", refX: "7", refY: "4", markerWidth: "7", markerHeight: "7", orient: "auto-start-reverse" });
      marker.append(svgElement("path", { d: "M0,0 L8,4 L0,8 Z", class: `map-arrow ${connectionKinds[kind][1]}` }));
      defs.append(marker);
    }
    svg.append(defs);
    canvas.append(svg);
    const currentNode = element("div", undefined, "map-node map-current");
    currentNode.style.left = "50%";
    currentNode.style.top = "50%";
    currentNode.append(element("strong", msg("This memory")), element("span", item.text, "map-node-text"));
    currentNode.title = item.text;
    canvas.append(currentNode);
    for (const [sideIndex, side] of sides.entries()) {
      for (const [index, peer] of side.entries()) {
        const y = height * (index + 1) / (side.length + 1);
        const edgeGroups = new Map();
        for (const link of peer.links) edgeGroups.set(`${link.kind}:${link.direction}`, link);
        const edgePaths = [];
        for (const [edgeIndex, link] of [...edgeGroups.values()].entries()) {
          const offset = (edgeIndex - (edgeGroups.size - 1) / 2) * 7;
          const x1 = sideIndex ? 640 : 300;
          const x2 = sideIndex ? 700 : 360;
          const y1 = (sideIndex ? height / 2 : y) + offset;
          const y2 = (sideIndex ? y : height / 2) + offset;
          const middle = (x1 + x2) / 2;
          const path = svgElement("path", { d: `M${x1},${y1} C${middle},${y1} ${middle},${y2} ${x2},${y2}`, class: `map-edge ${connectionKinds[link.kind][1]}`, "data-kind": link.kind });
          if (["caused_by", "updates"].includes(link.kind)) {
            const pointsToPeer = link.kind === "caused_by" ? link.direction === "incoming" : link.direction === "outgoing";
            path.setAttribute(pointsToPeer === Boolean(sideIndex) ? "marker-end" : "marker-start", `url(#map-arrow-${link.kind})`);
          }
          svg.append(path);
          edgePaths.push(path);
        }
        const node = button("", () => openMemory(peer.id, peer.kind), "map-node secondary");
        setAttribute(node, "aria-label", msg("Open connected memory {id}", { id: peer.id }));
        node.style.left = sideIndex ? "84%" : "16%";
        node.style.top = `${y / height * 100}%`;
        setAttribute(node, "title", () => `${[...new Set(peer.links.map(link => translate(relationshipLabel(link))))].join("; ")}\n${peer.text}`);
        node.append(element("span", peer.text, "map-node-text"), element("small", () => [...new Set(peer.links.map(link => translate(connectionKinds[link.kind][0])))].join(" · ")));
        const highlight = (active) => edgePaths.forEach(path => path.classList.toggle("map-edge-active", active));
        node.addEventListener("pointerenter", () => highlight(true));
        node.addEventListener("pointerleave", () => highlight(false));
        node.addEventListener("focus", () => highlight(true));
        node.addEventListener("blur", () => highlight(false));
        canvas.append(node);
      }
    }
    const legend = element("div", undefined, "map-legend");
    for (const kind of [...new Set(links.map(link => link.kind))]) {
      const [label, className] = connectionKinds[kind];
      legend.append(element("span", label, className));
    }
    region.append(canvas, legend);
    const footer = element("div", undefined, "map-footer");
    footer.append(element("small", msg("{start}–{end} of {total} connected memories", { start: start + 1, end: start + shown.length, total: neighbors.length })));
    if (neighbors.length > MAP_NEIGHBORS_PER_PAGE) {
      const previous = button(msg("Previous"), () => changePage(page - 1));
      previous.disabled = page === 0;
      const next = button(msg("Next"), () => changePage(page + 1));
      next.disabled = start + shown.length >= neighbors.length;
      footer.append(previous, next);
    }
    region.append(footer);
    return region;
  }

  function memoryConnections(item) {
    const wrapper = element("div");
    const entities = element("section", undefined, "memory-section");
    const entityTitle = item.kind === "insight" ? msg("Entities in supporting memories") : msg("Entities in this memory");
    setAttribute(entities, "aria-label", entityTitle);
    entities.append(element("h4", entityTitle));
    const chips = element("div", undefined, "entity-chips");
    const connections = element("section", undefined, "memory-section");
    setAttribute(connections, "aria-label", msg("Memory connections"));
    const links = item.relationships || [];
    let filter = "all";
    let selectedEntity = null;
    let layout = links.length ? "map" : "list";
    let mapPage = 0;
    const layouts = element("div", undefined, "connection-layouts");
    const map = element("div");
    const filters = element("div", undefined, "connection-filters");
    setAttribute(filters, "aria-label", msg("Filter connections"));
    const list = element("ul", undefined, "connection-list");
    const render = () => {
      for (const control of filters.children) control.setAttribute("aria-pressed", String(!selectedEntity && control.dataset.filter === filter));
      for (const chip of chips.children) chip.setAttribute("aria-pressed", String(chip.dataset.entityId === selectedEntity));
      list.replaceChildren();
      map.replaceChildren();
      for (const control of layouts.children) control.setAttribute("aria-pressed", String(control.dataset.layout === layout));
      list.hidden = layout !== "list";
      map.hidden = layout !== "map";
      const visible = links.filter(link => selectedEntity ? link.entity_id === selectedEntity
        : filter === "all" || (filter === "causal" ? link.kind === "caused_by" : filter === "time" ? link.kind === "temporal" : filter === "entities" ? link.kind === "shared_entity" : ["updates", "semantic"].includes(link.kind)));
      if (layout === "map" && visible.length) map.append(connectionMap(item, visible, mapPage, page => { mapPage = page; render(); }));
      for (const link of layout === "list" ? visible : []) {
        const row = element("li", undefined, "connection-item");
        row.append(element("span", relationshipLabel(link), "connection-label"));
        if (link.kind === "temporal" && link.time) {
          const formatTime = (start, end) => start ? () => `${new Date(start).toLocaleString(language)}${end && end !== start ? ` – ${new Date(end).toLocaleString(language)}` : ""}` : msg("Not recorded");
          row.append(element("p", msg("This memory: {time}", { time: formatTime(link.time.memory_start, link.time.memory_end) }), "form-note"));
          row.append(element("p", msg("Related memory: {time}", { time: formatTime(link.time.related_start, link.time.related_end) }), "form-note"));
        }
        row.append(element("p", link.text));
        const id = link.memory_kind === "insight" ? link.insight_id : link.memory_id;
        const control = button(msg("Open memory →"), () => openMemory(id, link.memory_kind));
        setAttribute(control, "aria-label", msg("Open memory {id}", { id }));
        row.append(control);
        list.append(row);
      }
      if (!visible.length) (layout === "map" ? map : list).append(element("p", links.length ? msg("No connections match this filter.") : msg("No stored connections."), "form-note"));
    };
    for (const entity of item.entities || []) {
      const chip = button(entity.name, () => { selectedEntity = selectedEntity === entity.entity_id ? null : entity.entity_id; mapPage = 0; render(); }, "entity-chip secondary");
      chip.dataset.entityId = entity.entity_id;
      setAttribute(chip, "title", msg("Mentioned as {mention}. Show connections through this entity.", { mention: entity.mention }));
      chips.append(chip);
    }
    entities.append(chips);
    if (chips.children.length > 1 && item.kind !== "insight") {
      entities.append(element("p", msg("Mentioned together: {names}", { names: item.entities.map(entity => entity.name).join(" ↔ ") }), "form-note"));
      entities.append(element("p", msg("The memory above describes their relationship; co-mentions alone do not establish a typed relationship."), "form-note"));
    }
    connections.append(element("h4", msg("Memory connections")));
    if (links.length) {
      for (const [key, label] of [["map", msg("Map")], ["list", msg("List")]]) {
        const control = button(label, () => { layout = key; render(); });
        control.dataset.layout = key;
        layouts.append(control);
      }
      connections.append(layouts);
      for (const [key, label] of [["all", msg("All")], ["causal", msg("Causal")], ["time", msg("Time")], ["entities", msg("Shared entities")], ["other", msg("Updates & similar")]]) {
        if (key === "causal" && !links.some(link => link.kind === "caused_by")) continue;
        const control = button(label, () => { filter = key; selectedEntity = null; mapPage = 0; render(); });
        control.dataset.filter = key;
        filters.append(control);
      }
      connections.append(filters);
    }
    connections.append(map, list);
    if (item.relationships_truncated) connections.append(element("p", msg("Showing the first 50 connections. Causal and update links appear first."), "form-note"));
    render();
    if (chips.children.length) wrapper.append(entities);
    wrapper.append(connections);
    return wrapper;
  }

  async function showMemory(item, generation, requestId) {
    item = memoryDisplayItem(item);
    const detail = byId("detail");
    const citations = item.citations || [];
    const isInsight = item.kind === "insight";
    const memoryTitle = isInsight ? "Insight" : item.locator?.role === "assistant" ? "Memory mostly from an assistant message"
      : item.locator?.role === "user" ? "Memory mostly from a user message" : "Memory";
    const targetId = isInsight ? item.insight_id : item.memory_id;
    const revision = item.insight_revision ?? item.memory_revision ?? item.revision;
    const sourceMessages = byId("source-messages");
    const citedEvidence = element("section");
    citedEvidence.hidden = true;
    sourceMessages.replaceChildren();
    byId("source-panel").hidden = false;
    byId("workspace-grid").classList.add("with-memory");
    if (citations.length) sourceMessages.append(element("p", msg("Loading source messages…")));
    else sourceMessages.append(element("p", msg("No source messages available.")));
    const heading = element("div", undefined, "panel-heading");
    heading.append(
      element("h3", insightTitle(item) || targetId),
      button(isInsight ? msg("Remove Insight") : msg("Remove Memory Unit"), () => removeMemoryUnit(item)),
    );
    detail.replaceChildren(
      element("span", item.kind === "insight" ? msg("Insight") : msg("Memory"), "badge"),
      heading,
      element("h4", msg(memoryTitle)),
      element("p", item.text, "source-text"),
      labelValue(msg("Original time"), () => displayTime(item.display_time)),
      labelValue(msg("Indexed at"), () => displayTime(item.created_at)),
      citedEvidence,
      memoryConnections(item),
      labelValue(msg("Origin"), enumLabel(item.origin)),
      labelValue(msg("Canonical ID"), targetId),
      labelValue(msg("Revision"), revision),
    );
    if (!isInsight && item.category) {
      const categories = { fact: "Facts", preference: "Preferences", experience: "Experiences" };
      detail.append(labelValue(msg("Category"), msg(categories[item.category])));
    }
    if (isInsight && item.subtype) detail.append(labelValue(msg("Subtype"), enumLabel(item.subtype)));
    detail.append(element("h4", msg("Supporting memories")));
    if (item.supports?.length) {
      for (const support of item.supports) {
        detail.append(labelValue(msg("Memory"), support.memory_id));
        const control = button(msg("Open supporting memory →"), () => openMemory(support.memory_id));
        setAttribute(control, "aria-label", msg("Open supporting memory {id}", { id: support.memory_id }));
        detail.append(control);
        if (support.support_revision !== undefined) detail.append(labelValue(msg("Support revision"), support.support_revision));
      }
    } else {
      detail.append(element("p", msg("No supporting memories recorded.")));
    }
    const affected = item.affected_insight_ids || [];
    detail.append(element("h4", msg("Affected dependent Insights")));
    if (affected.length) for (const insightId of affected) detail.append(button(insightId, () => openMemory(insightId, "insight")));
    else detail.append(element("p", msg("No dependent Insights are affected.")));
    detail.append(element("h4", msg("Source provenance")));
    for (const citation of citations) {
      const row = element("div", undefined, "citation");
      row.append(labelValue(msg("Source"), citation.source_id || msg("Unknown")));
      row.append(labelValue(msg("Version"), citation.source_version));
      row.append(labelValue(msg("Passage"), citation.passage_id));
      if (citation.source_id && citation.support_kind !== "resource") {
        row.append(button(msg("Inspect source"), () => inspectSource(citation.source_id, citation)));
        row.append(button(msg("Delete this source"), () => deleteSource(citation.source_id, false)));
      }
      detail.append(row);
    }
    if (!citations.length) return;
    if (citations.some(c => ["resource", "request", "statement"].includes(c.support_kind))) {
      // The conversation original may include rejected claims. Keep the full
      // transcript behind explicit inspection and display only the cited spans.
      renderCitedEvidence(citedEvidence, item);
      sourceMessages.replaceChildren();
      for (const citation of citations) {
        if (citation.support_kind === "resource" || !citation.span?.quote) continue;
        const group = element("div", undefined, "citation");
        group.append(element("h4", citation.source_id), labelValue(msg("Role"), enumLabel(citation.span.role)),
          element("pre", citation.span.quote, "source-text"));
        sourceMessages.append(group);
      }
      return;
    }
    const sourceIds = [...new Set(citations.map((citation) => citation.source_id).filter(Boolean))];
    const sources = await Promise.all(sourceIds.map(async (sourceId) => {
      try { return await json(route(`evidence/${encodeURIComponent(sourceId)}`)); }
      catch (_) { return null; }
    }));
    if (!current(generation) || !["memories", "insights", "retrieve"].includes(state.view) || requestId !== state.detailRequest) return;
    renderCitedEvidence(citedEvidence, item, new Map(sourceIds.map((id, index) => [id, sources[index]])));
    sourceMessages.replaceChildren();
    for (const [index, source] of sources.entries()) {
      const group = element("div", undefined, "citation");
      group.append(element("h4", sourceIds[index]));
      if (!source) group.append(element("p", msg("Source messages unavailable.")));
      else if (!source.original?.messages?.length) group.append(element("p", msg("No source messages available.")));
      else for (const message of source.original.messages) {
        if (message.resource_refs?.length) continue;
        group.append(labelValue(msg("Role"), enumLabel(message.role)));
        group.append(element("pre", typeof message.content === "string" ? message.content : JSON.stringify(message.content), "source-text"));
      }
      sourceMessages.append(group);
    }
    if (!sources.length) sourceMessages.append(element("p", msg("No source messages available.")));
  }

  async function removeMemoryUnit(item) {
    const isInsight = item.kind === "insight";
    const targetId = isInsight ? item.insight_id : item.memory_id;
    const target = msg("{type} {id}", { type: isInsight ? msg("Insight") : msg("Memory Unit"), id: targetId });
    if (!targetId) {
      status(msg("This item has no canonical removal ID."), true);
      return;
    }
    if (!window.confirm(translate(msg("Remove {target}? The selected {type} will be excluded without deleting its source.", { target, type: isInsight ? msg("Insight") : msg("Memory Unit") })))) return;
    const generation = state.generation;
    try {
      const endpoint = isInsight ? `insights/${encodeURIComponent(targetId)}` : `memories/${encodeURIComponent(targetId)}`;
      const receipt = await json(route(endpoint), { method: "DELETE" });
      if (!current(generation)) return;
      const removalGeneration = ++state.generation;
      invalidateAfterRemoval();
      state.detailRequest += 1;
      state.items = [];
      state.nextAfter = null;
      byId("item-list").replaceChildren();
      byId("load-more").hidden = true;
      try {
        await loadList(false, false);
      } catch (error) {
        if (current(removalGeneration)) {
          showReceipt(receipt.operation_id, receipt);
          status(msg("{target} excluded; list refresh failed: {error}", { target, error: errorMessage(error) }), true);
        }
        return;
      }
      if (current(removalGeneration)) {
        showReceipt(receipt.operation_id, receipt);
        status(msg("{target} excluded. Cleanup is {status}.", { target, status: enumLabel(receipt.cleanup_status) }));
      }
    } catch (error) { if (current(generation)) showError(error); }
  }

  async function inspectSource(sourceId, reference = {}) {
    clearSourceMessages();
    const generation = state.generation;
    const view = state.view;
    const requestId = ++state.detailRequest;
    const detail = byId("detail");
    const active = () => currentDetail(generation, view, requestId);
    openCollectionReader();
    detail.replaceChildren(element("p", msg("Loading source messages…")));
    status("");
    try {
      const source = await json(route(`evidence/${encodeURIComponent(sourceId)}`), { shouldHandleUnauthorized: active });
      if (!active()) return;
      const version = reference.active_version ?? reference.source_version;
      if ((version != null && source.active_version !== version) ||
          (view === "originals" && source.policy_epoch !== state.originalEpoch)) {
        throw new Error("SourcePolicyChanged");
      }
      const passage = source.passages?.find(item => item.passage_id === reference.passage_id);
      const index = reference.message_index ?? reference.span?.message_index ?? passage?.locator?.message_index;
      detail.replaceChildren(element("span", msg("Source Evidence"), "badge"));
      if (reference.memory_count === 0) detail.append(element("p", msg("No current memories cite this source."), "form-note"));
      let selected;
      for (const [position, message] of (source.original?.messages || []).entries()) {
        const block = element("section", undefined, "original-message");
        const meta = element("div", undefined, "original-meta");
        meta.append(element("strong", enumLabel(message.role)));
        if (message.event_time) meta.append(collectionDate(message.event_time, { dateStyle: "medium", timeStyle: "short" }));
        if (message.learning_eligible === false) meta.append(element("span", msg("Context only"), "badge"));
        block.append(meta, element("p", message.content, "source-text"));
        if (position === index) {
          selected = block;
          block.classList.add("matched-message");
        }
        detail.append(block);
      }
      const metadata = element("details");
      metadata.append(
        element("summary", msg("Source details")),
        labelValue(msg("Source"), sourceId),
        labelValue(msg("Active version"), source.active_version),
        labelValue("SHA-256", source.sha256),
        element("pre", JSON.stringify(source.original, null, 2), "source-text"),
        button(msg("Delete this source"), () => deleteSource(sourceId, false)),
      );
      if (source.passages?.length) {
        metadata.append(element("h4", msg("Retained passages")));
        for (const passage of source.passages) {
          metadata.append(labelValue(msg("Passage"), passage.passage_id), labelValue(msg("Locator"), JSON.stringify(passage.locator)));
          metadata.append(element("p", passage.text, "source-text"));
        }
      }
      if (source.passages_truncated) metadata.append(element("p", msg("More passages exist than this detail view displays.")));
      detail.append(metadata);
      status(msg("Current source {id} opened.", { id: sourceId }));
      if (selected && index > 0) selected.scrollIntoView({ block: "start" });
    } catch (error) {
      if (!active()) return;
      const stale = sourceUnavailable(error);
      if (stale && view === "originals") {
        state.listRequest++;
        clearOriginalRows();
      }
      detail.replaceChildren(element("p", stale ? msg("Source changed. Refresh and try again.") : errorMessage(error)));
      if (!stale) detail.append(button(msg("Retry"), () => inspectSource(sourceId, reference)));
      else if (isMemoryCollection()) detail.append(button(msg("Refresh"), () => {
        closeCollectionDetail();
        loadList(false).catch(showError);
      }));
      else if (view === "retrieve") detail.append(button(msg("Refresh"), () => byId("search-form").requestSubmit()));
    }
  }

  const resourceId = (item) => item.profile_data_id || item.resource_id;
  const resourceTitle = (item) => item.profile_data_id || item.title || item.resource_id;
  const resourcePath = (item) => `${item.profile_data_id ? "profile-data" : "resources"}/${encodeURIComponent(resourceId(item))}`;
  const isPdfResource = (item) => !item.profile_data_id && item.media_type === "application/pdf" && item.active_version > 0;

  let retrievedImageUrl = null;
  let disposePdfReader = null;
  let disposeResourceRead = null;

  function clearPdfReader() {
    disposePdfReader?.();
    disposePdfReader = null;
  }

  function readResourceDetail(item, suffix = "") {
    const controller = new AbortController();
    disposeResourceRead = () => controller.abort();
    return json(route(resourcePath(item) + suffix), { signal: controller.signal });
  }

  function clearResourceReads() {
    disposeResourceRead?.();
    disposeResourceRead = null;
  }

  function resourceAccessLost(error) {
    return ["AuthenticationFailed", "AdministrationDenied", "SourceUnavailable", "UserUnavailable"].includes(error.message);
  }

  function unavailableSource() {
    state.detailRequest += 1;
    clearSourceMessages();
    byId("detail").replaceChildren(element("p", msg("This item is no longer available under current policy.")));
  }

  function originalReadFailed(item, error) {
    if (isPdfResource(item) && resourceAccessLost(error)) unavailableSource();
    else showError(error);
  }

  function appendExcerptNotice(detail, excerpt) {
    if (excerpt) detail.append(element("p", msg("Excerpt: characters {start}–{end} of {total}", {
      start: excerpt.start + 1, end: excerpt.end, total: excerpt.original_length,
    }), "form-note"));
  }

  function hasPdfCrop(item, locator) {
    return isPdfResource(item) && locator && Number.isSafeInteger(locator.page) && locator.page >= 1 &&
      Number.isSafeInteger(locator.figure) && locator.figure >= 1 && locator.figure <= 8;
  }

  function pdfVisualLabel(kind) {
    return msg(kind === "equation" ? "Equation" : "Figure");
  }

  function appendCitedPdfCrop(detail, item, locator, previews, openPage) {
    const base = `${resourcePath(item)}/pages/${locator.page}/image?version=${item.active_version}`;
    const label = pdfVisualLabel(locator.visual_kind);
    const note = msg("{type} · Page {page} · From the original PDF", { type: label, page: locator.page });
    const slot = element("div");
    const original = element("button", msg("Open original page"), "secondary");
    original.type = "button";
    detail.append(element("p", note, "form-note"), slot, original);
    const preview = { slot, path: `${base}&figure=${locator.figure}`, text: note };
    if (openPage) original.addEventListener("click", openPage);
    else Object.assign(preview, { original, fullPage: base });
    previews.set(slot, preview);
  }

  async function openMemoryResource(memory, citation) {
    const generation = state.generation, view = state.view, requestId = ++state.detailRequest;
    clearSourceMessages();
    openCollectionReader();
    byId("detail").replaceChildren(element("p", msg("Loading details…")));
    try {
      // A correction can withdraw this attribution without changing the document.
      const insight = memory.kind === "insight";
      const currentMemory = await readMemory(insight ? memory.insight_id : memory.memory_id, insight);
      if (!currentDetail(generation, view, requestId)) return;
      const currentCitation = currentMemory.citations?.find(c => c.support_kind === "resource" &&
        c.source_id === citation.source_id && c.source_version === citation.source_version &&
        c.passage_id === citation.passage_id && c.parse_revision === citation.parse_revision &&
        c.page === citation.page && (c.quote ?? c.span?.quote) === (citation.quote ?? citation.span?.quote));
      const quote = currentCitation?.quote ?? currentCitation?.span?.quote;
      if (!quote) return unavailableSource();
      await showRetrievedResource({
        unit_id: currentCitation.passage_id, text: quote, citations: [currentCitation],
      }, generation, view, requestId, () => openItem(memory));
    } catch (error) {
      if (currentDetail(generation, view, requestId)) unavailableSource();
    }
  }

  async function showRetrievedResource(item, generation, view, requestId, back) {
    const citation = item.citations?.[0];
    if (!citation?.source_id || !Number.isInteger(citation.source_version)) throw new Error("ResourceUnavailable");
    const linked = citation.support_kind === "resource";
    const resource = await readResourceDetail({ resource_id: citation.source_id }, linked ? "?include_page_count=true" : "");
    if (!currentDetail(generation, view, requestId)) return;
    if (resource.resource_id !== citation.source_id || resource.active_version !== citation.source_version) throw new Error("ResourceUnavailable");
    const pdf = isPdfResource(resource);
    const detail = pdf ? element("section", undefined, "pdf-citation") : byId("detail");
    if (pdf) {
      const count = resource.pdf_markdown?.page_count || resource.page_count;
      if (!Number.isSafeInteger(citation.page) || citation.page < 1 || (count && citation.page > count)) throw new Error("ResourceUnavailable");
      detail.tabIndex = -1;
    } else {
      detail.replaceChildren(element("h3", resourceTitle(resource), "resource-title"));
      if (linked) detail.append(button(msg("Open memory →"), back),
        button(msg("Inspect original"), () => inspectOriginal(resource)), originalDownloadButton(resource));
    }
    const crop = hasPdfCrop(resource, citation);
    detail.append(element("h4", crop ? pdfVisualLabel(citation.visual_kind) : msg(citation.asset ? "Image" : "Paragraph")));
    if (citation.slide != null) detail.append(labelValue(msg("Slide"), citation.slide));
    if (citation.page != null) detail.append(labelValue(msg("Page"), citation.page));
    if (citation.asset) {
      const response = await request(route(originalPath(resource, { asset: citation.asset })));
      const blob = await response.blob();
      if (!currentDetail(generation, view, requestId)) return;
      retrievedImageUrl = URL.createObjectURL(blob);
      const image = element("img", undefined, "retrieved-image");
      image.alt = item.text;
      image.src = retrievedImageUrl;
      detail.append(image, button(msg("Download cited image"), () => downloadOriginal(resource, citation.asset)));
    }
    if (!citation.asset || linked) {
      detail.append(element("p", item.text, "source-text"));
      appendExcerptNotice(detail, item.excerpt);
      for (const locator of item.citations) appendAudioClip(detail, resource, locator);
    }
    if (pdf) {
      showResource(resource, back, { page: citation.page, detail, crop: crop && citation });
    }
    detail.append(labelValue(msg("Source"), citation.source_id), labelValue(msg("Version"), citation.source_version));
    if (item.unit_id) detail.append(labelValue(msg("Passage ID"), item.unit_id));
    for (const locator of item.citations) {
      const reference = locator.asset ?? locator.block ?? locator.passage_id;
      if (reference != null && reference !== item.unit_id) {
        detail.append(labelValue(msg(locator.asset ? "Image" : "Paragraph"), reference));
      }
    }
  }

  function resourceTitleEditor(item, heading) {
    const editor = element("details", undefined, "resource-title-editor");
    const edit = element("summary", msg("Edit title"));
    const form = element("form", undefined, "inline-fields resource-metadata-editor");
    const title = element("textarea");
    title.rows = 1;
    title.value = item.title ?? "";
    setAttribute(title, "aria-label", msg("Resource title"));
    const save = element("button", msg("Save title"), "secondary");
    save.type = "submit";
    form.append(title, save);
    editor.append(edit, form);
    editor.addEventListener("toggle", () => { if (editor.open) title.focus(); });
    form.addEventListener("submit", async event => {
      event.preventDefault();
      const generation = state.generation, view = state.view, requestId = state.detailRequest;
      const key = `${generation}:${item.resource_id}`;
      save.disabled = title.readOnly = true;
      const pending = json(route(`${resourcePath(item)}/title`), { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title: title.value }) });
      pendingResourceTitles.set(key, pending);
      try {
        const result = await pending;
        if (!current(generation)) return;
        invalidateLibrary();
        if (state.view !== view) return;
        pendingResourceListTitles?.set(item.resource_id, result.title);
        item.title = result.title;
        if (currentDetail(generation, view, requestId)) {
          setText(heading, resourceTitle(item));
          title.value = result.title;
          editor.open = false;
          edit.focus();
        }
        if (state.resourceQuery) {
          await loadList(false, false);
          return;
        }
        const rows = state.items.map(row => row.resource_id === item.resource_id ? { ...row, title: result.title } : row);
        applyList({ items: rows, next_after: state.nextAfter }, false, false);
      } catch (error) { if (currentDetail(generation, view, requestId)) showError(error); }
      finally {
        pendingResourceTitles.delete(key);
        save.disabled = title.readOnly = false;
      }
    });
    return editor;
  }

  function showResource(item, back, cited) {
    const pdf = isPdfResource(item);
    const detail = pdf ? element("div", undefined, "pdf-details") : byId("detail");
    const metadata = [
      labelValue(msg("Media type"), item.media_type),
      labelValue(msg("Active version"), item.active_version),
      ...(item.profile_data_id ? [labelValue(msg("Original bytes"), item.byte_length)] : []),
      labelValue("SHA-256", item.sha256),
      labelValue(msg("Index operation"), item.operation_status ? enumLabel(item.operation_status) : msg("Pending")),
    ];
    const heading = element("h3", resourceTitle(item), "resource-title");
    const pdfPassages = pdf && element("details");
    if (!pdf) detail.replaceChildren(element("span", msg(item.profile_data_id ? "Profile Data" : "Resource"), "badge"), heading);
    if (!item.profile_data_id && !cited) {
      const editor = resourceTitleEditor(item, heading);
      if (pdf) detail.append(editor);
      else {
        const tools = element("div", undefined, "actions");
        tools.append(editor, originalDownloadButton(item));
        detail.append(tools);
      }
    }
    if (item.profile_data_id) {
      detail.append(...metadata, labelValue(msg("Subtype"), item.subtype), element("h4", msg("Exact Profile fields")));
      for (const value of item.mapped_fields || []) {
        detail.append(labelValue(value.key, JSON.stringify(value.value)));
        if (value.qualifier) detail.append(labelValue(msg("Qualifier"), value.qualifier));
      }
      if (!item.mapped_fields?.length) detail.append(element("p", msg("No current mapped fields. Check the operation status.")));
      detail.append(element("p", msg("Profile Data changes require an explicit User Profile refresh."), "form-note"));
    }
    if (item.abstract) {
      if (!item.profile_data_id) detail.append(element("h4", msg("Abstract")));
      detail.append(element("p", item.abstract, "source-text"));
    }
    if (pdf) {
      detail.append(pdfPassages);
    } else if (item.markdown_images?.length) {
      const reader = element("article", msg("Loading details…"), "pdf-page-body");
      detail.append(reader);
      const attachments = element("div", undefined, "actions");
      for (const path of item.markdown_images) {
        attachments.append(button(() => translate(msg("Download original")) + " · " + path,
          () => downloadOriginal(item, "markdown:" + path), "original-download"));
      }
      detail.append(attachments);
      if (item.passages?.length) {
        const passages = element("details");
        passages.append(element("summary", msg("Extracted passages")));
        appendResourcePassages(passages, item);
        detail.append(passages);
      }
      loadMarkdownReader(reader, item);
    } else if (item.passages?.length || Number.isInteger(item.page_count)) appendResourcePassages(detail, item);
    const actions = element("div", undefined, "actions");
    if (!pdf) actions.append(button(msg("Inspect original"), () => inspectOriginal(item)));
    if (item.profile_data_id) actions.append(button(msg("Download original"), () => downloadOriginal(item)));
    if (!cited) {
      actions.append(button(msg("Revise"), () => showResourceForm(item)));
      actions.append(button(msg(item.profile_data_id ? "Delete Profile Data" : "Delete Resource"), () => deleteSource(resourceId(item), item.profile_data_id ? "profile-data" : "resources", resourceTitle(item))));
    }
    if (item.operation_id) actions.append(button(msg("Operation status"), () => showOperation(item.operation_id)));
    detail.append(actions);
    if (!item.profile_data_id && !cited) {
      const form = element("form", undefined, "inline-fields resource-metadata-editor");
      const labels = element("input"); labels.value = (item.labels || []).join(", ");
      const save = element("button", msg("Save labels"), "secondary"); save.type = "submit";
      form.append(field(msg("Labels (comma-separated)"), labels), save);
      form.addEventListener("submit", async event => {
        event.preventDefault();
        const generation = state.generation, view = state.view, requestId = state.detailRequest;
        save.disabled = true;
        try {
          const result = await json(route(`${resourcePath(item)}/labels`), { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ labels: parseLabels(labels.value) }) });
          if (!current(generation)) return;
          invalidateLibrary();
          if (state.view !== view) return;
          // Back can close the reader while the save is pending. The list still needs the result.
          const matches = values => state.resourceLabels.every(label => values?.includes(label));
          const membershipChanged = matches(item.labels) !== matches(result.labels);
          if (currentDetail(generation, view, requestId)) {
            item.labels = result.labels;
            labels.value = result.labels.join(", ");
          }
          if (membershipChanged) {
            await loadList(false, false);
            return;
          }
          const rows = state.items.map(row => row.resource_id === item.resource_id ? { ...row, labels: result.labels } : row);
          applyList({ items: rows, next_after: state.nextAfter }, false, false);
        } catch (error) { if (currentDetail(generation, view, requestId)) showError(error); }
        finally { save.disabled = false; }
      });
      detail.append(form);
    }
    if (!item.profile_data_id) {
      detail.append(labelValue(msg("Source ID"), item.resource_id), ...metadata, labelValue(msg("Abstract"), enumLabel(item.abstract_status)));
      if (typeof item.source_searchable === "boolean") detail.append(labelValue(msg("Indexing"), msg(item.source_searchable ? "Searchable" : "Not searchable")));
    }
    if (pdf) appendPdfReader(item, { details: detail, heading, back, cited, passages: pdfPassages });
  }

  function* markdownImages(text) {
    let fence = "", offset = 0;
    const inline = /`+[^`]*`+|(?<!\\)!\[([^\[\]\n]*)\]\(\s*(?:<([^>\n]+)>|((?:[^\s()]|\([^\s()]*\))+))(?:\s+(?:"[^"\n]*"|'[^'\n]*'))?\s*\)/g;
    for (const line of text.split("\n")) {
      const marker = /^ {0,3}(`{3,}|~{3,})(.*)/.exec(line);
      if (marker) {
        if (!fence) fence = marker[1];
        else if (marker[1].startsWith(fence) && !marker[2].trim()) fence = "";
      } else if (!fence && !/^(    |\t)/.test(line)) {
        for (const match of line.matchAll(inline)) {
          if (match[1] === undefined) continue;
          const target = (match[2] || match[3]).split(/[?#]/, 1)[0];
          // Match urllib.parse.unquote, including literal '%' and malformed escapes.
          const value = target.replaceAll("+", "%2B").replaceAll("&", "%26");
          const path = new URLSearchParams("path=" + value).get("path").replace(/^\.\//, "");
          yield { path, alt: match[1], start: offset + match.index, end: offset + match.index + match[0].length };
        }
      }
      offset += line.length + 1;
    }
  }

  async function loadMarkdownReader(reader, item) {
    const controller = new AbortController();
    disposeResourceRead = () => controller.abort();
    const paths = new Set(item.markdown_images);
    try {
      const response = await request(route(originalPath(item)), { signal: controller.signal });
      // Match splitlines() on admitted UTF-8 originals. Keep the saved bytes untouched.
      const text = (await response.text()).replace(/\r\n?|[\f\u0085\u2028\u2029]/g, "\n");
      if (controller.signal.aborted || !reader.isConnected) return;
      reader.replaceChildren();
      const previews = new Map();
      let offset = 0;
      for (const { path, alt, start, end } of markdownImages(text)) {
        if (!paths.has(path)) continue;
        renderPdfMarkdown(reader, text.slice(offset, start));
        const slot = element("div", alt || path);
        reader.append(slot);
        const asset = "markdown:" + path;
        previews.set(slot, { slot, asset, path: originalPath(item, { asset }), text: alt });
        offset = end;
      }
      renderPdfMarkdown(reader, text.slice(offset));
      if (previews.size) disposeResourceRead = observePassageImages(previews);
    } catch (error) {
      if (!controller.signal.aborted && reader.isConnected) setText(reader, errorMessage(error));
    }
  }

  function observePassageImages(previews, onError) {
    const controller = new AbortController();
    const { signal } = controller;
    const urls = new Set();
    const visible = new Set();
    // Each asset request can decode the whole original, including the other images.
    const maxConcurrent = 2;
    let inFlight = 0;
    const observer = new IntersectionObserver(entries => {
      if (signal.aborted) return;
      for (const { target, isIntersecting } of entries) {
        if (!previews.has(target)) continue;
        if (isIntersecting) visible.add(target);
        else visible.delete(target);
      }
      loadVisible();
    }, { rootMargin: "200px" });
    for (const [row, preview] of previews) {
      observer.observe(row);
      preview.original?.addEventListener("click", () => {
        preview.original.disabled = true;
        preview.showOriginal = true;
        loadImage(preview, true);
      });
    }

    function loadVisible() {
      while (!signal.aborted && inFlight < maxConcurrent && visible.size) {
        const row = visible.values().next().value;
        visible.delete(row);
        observer.unobserve(row);
        const preview = previews.get(row);
        previews.delete(row);
        inFlight++;
        loadImage(preview).finally(() => {
          inFlight--;
          loadVisible();
        });
      }
    }

    // Repeated Markdown references share the download and object URL for this reader.
    const downloads = new Map();
    async function imageURL(path, asset) {
      const response = await request(route(path), { signal });
      const blob = await response.blob();
      const allowed = asset?.startsWith("markdown:") ? ["image/png", "image/jpeg", "image/gif", "image/webp"] : ["image/png"];
      if (signal.aborted || !allowed.includes(blob.type) || !blob.size) return;
      const url = URL.createObjectURL(blob);
      urls.add(url);
      return url;
    }

    async function loadImage(preview, original = false) {
      const { slot, asset, text } = preview;
      const path = original ? preview.fullPage : preview.path;
      const active = () => !signal.aborted && Boolean(preview.showOriginal) === original;
      const unavailable = () => {
        if (!active()) return;
        downloads.delete(path);
        slot.replaceChildren(element("span", msg("Unavailable"), "form-note"));
        if (preview.retry) {
          preview.retry.hidden = false;
          preview.retry.onclick = () => {
            preview.tile.focus({ preventScroll: true });
            preview.retry.hidden = true;
            slot.replaceChildren();
            previews.set(preview.tile, preview);
            observer.observe(preview.tile);
          };
        }
        if (original) preview.original.disabled = false;
      };
      if (!active()) return;
      try {
        if (!downloads.has(path)) downloads.set(path, imageURL(path, asset));
        const url = await downloads.get(path);
        if (!active()) return;
        if (!url) return unavailable();
        const image = element("img", undefined, "retrieved-image");
        setAttribute(image, "alt", original ? msg("Original page") : text);
        image.addEventListener("error", unavailable, { once: true });
        image.src = url;
        slot.replaceChildren(image);
      } catch (error) {
        if (active()) onError?.(error);
        unavailable();
      }
    }

    return () => {
      observer.disconnect();
      controller.abort();
      for (const url of urls) URL.revokeObjectURL(url);
    };
  }

  function appendResourcePassages(detail, item, onError) {
    const pageKey = item.media_type === "application/pdf" ? "page" : "slide";
    const pageLabel = msg(pageKey === "page" ? "Page" : "Slide");
    const hasPages = isPdfResource(item) || item.page_count > 0 || item.passages?.some(passage => Number.isInteger(passage.locator?.[pageKey]));
    const results = element("div");

    function render({ passages = [], passages_truncated }) {
      clearResourceReads();
      results.replaceChildren();
      const previews = new Map();
      let previousPage;
      for (const passage of passages) {
        const page = passage.locator?.[pageKey];
        if (Number.isInteger(page) && page !== previousPage) {
          results.append(element("h5", msg("{type} {id}", { type: pageLabel, id: page })));
          previousPage = page;
        }
        const row = element("div", undefined, "citation");
        const asset = passage.locator?.asset;
        if (asset) {
          const slot = element("div");
          row.append(slot);
          previews.set(row, { slot, asset, path: originalPath(item, { asset }), text: passage.text });
        }
        row.append(element("p", passage.text, "source-text"), labelValue(msg("Locator"), JSON.stringify(passage.locator)));
        if (hasPdfCrop(item, passage.locator)) appendCitedPdfCrop(row, item, passage.locator, previews);
        appendAudioClip(row, item, passage.locator);
        if (asset) row.append(button(msg("Download cited image"), () => downloadOriginal(item, asset)));
        results.append(row);
      }
      if (previews.size) disposeResourceRead = observePassageImages(previews, onError);
      if (!passages.length) results.append(element("p", msg("No matching items.")));
      if (passages_truncated) results.append(element("p", msg("More passages exist than this detail view displays.")));
    }

    const heading = element(isPdfResource(item) ? "summary" : "h4", msg("Extracted passages"));
    if (isPdfResource(item) || !item.markdown_images?.length) detail.append(heading);
    if (Number.isInteger(item.page_count)) {
      detail.append(labelValue(msg(pageKey === "page" ? "Total pages" : "Total slides"), item.page_count));
    }
    if (hasPages) {
      const form = element("form", undefined, "actions resource-page-filter");
      const number = element("input");
      number.type = "number";
      number.min = "1";
      number.required = true;
      const apply = element("button", msg("Apply filters"));
      apply.type = "submit";
      form.append(field(pageLabel, number), apply, button(msg("All"), () => {
        form.reset();
        render(item);
      }));
      form.addEventListener("submit", async event => {
        event.preventDefault();
        clearResourceReads();
        const controller = new AbortController();
        const { signal } = controller;
        disposeResourceRead = () => controller.abort();
        results.replaceChildren(element("p", msg("Loading details…")));
        try {
          const query = new URLSearchParams({ page: number.valueAsNumber });
          const filtered = await json(route(`${resourcePath(item)}?${query}`), { signal });
          if (!results.isConnected || signal.aborted) return;
          if (filtered.active_version !== item.active_version) throw new Error("ResourceUnavailable");
          render(filtered);
        } catch (error) {
          if (results.isConnected && !signal.aborted) {
            onError?.(error);
            results.replaceChildren(element("p", errorMessage(error)));
          }
        }
      });
      detail.append(form);
    }
    detail.append(results);
    render(item);
  }

  function pdfTableCells(line) {
    const cells = [""];
    for (const token of line.trim().match(/\\.|[^\\|]+|./g) || []) {
      if (token === "|") cells.push("");
      else cells[cells.length - 1] += token;
    }
    if (line.trimStart().startsWith("|")) cells.shift();
    if (!cells.at(-1)) cells.pop();
    return cells.map(cell => cell.trim());
  }

  function pdfInlineElement(tag, value) {
    const node = element(tag);
    const escapes = /\\([\\`*_{}\[\]()#+.\-!|<>~])/g;
    const tokens = /\\([\\`*_{}\[\]()#+.\-!|<>~])|(?<![\w*_])(\*{1,2}|_{1,2})(?![\s*_])((?:\\.|[^\\*_\n])+?)(?<!\s)\2(?![\w*_])/g;
    let end = 0;
    for (const match of value.matchAll(tokens)) {
      const [token, escaped, marker, content] = match;
      const start = match.index;
      node.append(value.slice(end, start));
      node.append(escaped || element(marker.length === 2 ? "strong" : "em", content.replace(escapes, "$1")));
      end = start + token.length;
    }
    node.append(value.slice(end));
    return node;
  }

  function renderPdfMarkdown(body, markdown) {
    const lines = markdown.split(/\r?\n/);
    const heading = line => /^(#{1,6})\s+(.+)$/.exec(line);
    const listItem = line => /^ {0,3}([-+*]|\d+[.)])\s+(.+)$/.exec(line);

    // Treat every page and converter body as untrusted document text.
    for (let i = 0; i < lines.length;) {
      const line = lines[i++].trimEnd();
      if (!line.trim()) continue;
      const title = heading(line);
      const item = listItem(line);
      const cells = pdfTableCells(line);
      const divider = pdfTableCells(lines[i] || "");
      if (title) body.append(pdfInlineElement(`h${Math.min(3 + title[1].length, 6)}`, title[2]));
      else if (item) {
        const ordered = /^\d/.test(item[1]);
        const list = element(ordered ? "ol" : "ul");
        if (ordered) list.start = parseInt(item[1], 10);
        list.append(pdfInlineElement("li", item[2]));
        while (i < lines.length) {
          const next = listItem(lines[i]);
          if (!next || /^\d/.test(next[1]) !== ordered) break;
          list.append(pdfInlineElement("li", next[2]));
          i++;
        }
        body.append(list);
      } else if (cells.length > 1 && divider.length === cells.length && divider.every(cell => /^:?-{3,}:?$/.test(cell))) {
        const wrapper = element("div", undefined, "pdf-table-scroll");
        wrapper.tabIndex = 0;
        wrapper.setAttribute("role", "region");
        setAttribute(wrapper, "aria-label", msg("Table"));
        const table = element("table");
        const header = table.createTHead().insertRow();
        for (const cell of cells) {
          const label = pdfInlineElement("th", cell);
          label.scope = "col";
          header.append(label);
        }
        const rows = table.createTBody();
        i++;
        while (i < lines.length && lines[i].includes("|")) {
          const values = pdfTableCells(lines[i]);
          if (values.length !== cells.length) break;
          const row = rows.insertRow();
          for (const value of values) row.append(pdfInlineElement("td", value));
          i++;
        }
        wrapper.append(table);
        body.append(wrapper);
      } else {
        const paragraph = [line];
        while (i < lines.length && lines[i].trim() && !heading(lines[i]) && !listItem(lines[i]) && !lines[i].includes("|")) {
          paragraph.push(lines[i++]);
        }
        body.append(pdfInlineElement("p", paragraph.join("\n")));
      }
    }
  }

  function appendPdfReader(item, { details, heading, back, cited, passages }) {
    const generation = state.generation, view = state.view;
    const reader = element("section", undefined, "pdf-reader");
    setAttribute(reader, "aria-label", msg("PDF reader"));
    const header = element("div", undefined, "pdf-header");
    const toolbar = element("div", undefined, "pdf-toolbar");
    const returnButton = button(msg(cited ? "Back to results" : "Back to Library"), back);
    const allPages = button(msg("All pages"), () => showGrid(true));
    const position = element("strong", undefined, "pdf-position");
    position.setAttribute("aria-live", "polite");
    const number = element("input");
    number.type = "number";
    number.min = "1";
    number.required = true;
    setAttribute(number, "aria-label", msg("Page number"));
    const previous = button("‹", () => jump(page - 1));
    const next = button("›", () => jump(page + 1));
    const go = element("button", "↵", "secondary");
    go.type = "submit";
    for (const [control, label] of [[previous, "Previous page"], [next, "Next page"], [go, "Go to page"]]) {
      setAttribute(control, "aria-label", msg(label));
      setAttribute(control, "title", msg(label));
    }
    const navigation = element("form", undefined, "pdf-page-navigation");
    navigation.append(previous, number, go, next);
    // A late page count must not replace an explicit page choice with the grid.
    number.addEventListener("input", () => { discovering = false; });
    navigation.addEventListener("submit", event => {
      event.preventDefault();
      discovering = false;
      jump(number.valueAsNumber);
    });
    function setDetails(open) {
      if (open === !details.hidden) return;
      details.hidden = !open;
      setText(toggle, msg(open ? "View" : "Details"));
      toggle.setAttribute("aria-expanded", String(open));
      if (open) appendResourcePassages(passages, item, checkPreviewAccess);
      else {
        clearResourceReads();
        passages.replaceChildren();
      }
    }

    const toggle = button(msg("Details"), () => {
      if (!details.hidden && fromGrid) showGrid(true);
      else {
        fromGrid = !grid.hidden;
        discovering = false;
        setDetails(details.hidden);
        jump(page);
      }
    });
    toggle.setAttribute("aria-controls", "pdf-details");
    toggle.setAttribute("aria-expanded", "false");
    details.id = "pdf-details";
    details.hidden = true;
    const grid = element("ol", undefined, "pdf-grid");
    grid.hidden = true;
    const controls = element("div", undefined, "pdf-controls");
    toolbar.append(returnButton, heading, button(msg("Open original"), () => openOriginalPdf(item)), originalDownloadButton(item), toggle);
    controls.append(allPages, position, navigation);
    header.append(toolbar, controls);
    if (cited) {
      const evidence = button(msg("Cited evidence"), () => {
        if (page !== cited.page || !details.hidden || !grid.hidden) {
          setDetails(false);
          jump(cited.page);
        }
        cited.detail.focus();
        cited.detail.scrollIntoView({ block: "start" });
      });
      controls.append(evidence);
    }
    const options = element("div", undefined, "pdf-reading-methods");
    const choice = element("select");
    const replacePage = button(msg("Replace this page"), () => startReplacement(selected, "page", choice.value));
    const replaceDocument = button("", () => startReplacement(selected, "document", choice.value));
    const replacementControls = element("div", undefined, "actions pdf-replacement-controls");
    replacementControls.append(field(msg("Replacement method"), choice), replacePage, replaceDocument);
    const providerNote = element("p", msg("VLM sends the selected page images and available text to the configured provider."), "form-note");
    providerNote.hidden = true;
    const operationActions = element("div", undefined, "actions");
    const replacementNotice = element("p", undefined, "form-note");
    replacementNotice.setAttribute("role", "status");
    options.append(replacementControls, providerNote, replacementNotice, operationActions);
    choice.addEventListener("change", () => {
      preferredMethod = choice.value;
      renderOptions(selected);
    });
    const method = element("p", undefined, "form-note");
    const origin = element("p", undefined, "form-note");
    const progress = element("p", undefined, "form-note");
    progress.setAttribute("role", "status");
    const notice = element("p", undefined, "pdf-reader-notice form-note");
    notice.setAttribute("role", "status");
    const body = element("article", undefined, "pdf-page-body");
    const preview = element("div", undefined, "pdf-page-preview");
    preview.tabIndex = 0;
    preview.setAttribute("role", "region");
    setAttribute(preview, "aria-label", msg("Original page"));
    preview.hidden = true;
    details.prepend(method, progress, origin, options, notice, body);
    reader.append(header, grid, preview, details);
    const citationImages = new Map();
    if (cited) {
      if (cited.crop) appendCitedPdfCrop(cited.detail, item, cited.crop, citationImages, () => {
        preview.focus({ preventScroll: true });
        reader.scrollIntoView({ block: "start" });
      });
      reader.append(cited.detail);
    }
    byId("detail").replaceChildren(reader);

    const labels = { local: "Local", vlm: "VLM transcription", mineru: "MinerU" };
    let summary = item.pdf_markdown;
    let page = cited?.page || 1, count = summary?.page_count || item.page_count || null;
    let fromGrid = false, discovering = !cited && !count;
    let disposeImages = null;
    let selected = null, preferredMethod = null, imageUrl = null;
    let documentSubmitting = false;
    const figureUrls = new Set();
    const active = selection => selection && selected === selection && reader.isConnected && current(generation) && view === state.view;
    const pending = status => status === "pending" || status === "processing";
    const version = new URLSearchParams({ version: item.active_version });
    const pagePath = (selection, suffix = "") => route(`${resourcePath(item)}/pages/${selection.page}${suffix}?${version}`);

    async function pdfPng(path, options) {
      const response = await request(path, options);
      const blob = await response.blob();
      if (blob.type !== "image/png" || !blob.size) throw new Error("PdfPageImageUnavailable");
      return blob;
    }

    function clearPageBody() {
      for (const url of figureUrls) URL.revokeObjectURL(url);
      figureUrls.clear();
      body.replaceChildren();
    }

    function figureCount(selection, { markdown, reading_markdown: reading }) {
      // Only the suffix minted by the server can supply figure selectors.
      const prefix = markdown + "\n\n";
      if (typeof reading !== "string" || !reading.startsWith(prefix)) return 0;
      const maxFigures = 8;
      const lines = reading.slice(prefix.length).split("\n\n", maxFigures + 1);
      if (lines.length > maxFigures) return 0;
      return lines.every((line, index) => {
        const figure = index + 1;
        return line === `![Figure ${figure}](./${selection.page}/image?${version}&figure=${figure})`;
      }) ? lines.length : 0;
    }

    async function showFigure(selection, number, kind, loaded) {
      const slot = element("figure", undefined, "pdf-inline-figure");
      const available = () => active(selection) && slot.isConnected;
      const failed = () => slot.replaceChildren(element("span", msg("Unavailable")));
      body.append(slot);
      try {
        const blob = await pdfPng(pagePath(selection, "/image") + `&figure=${number}`, {
          signal: selection.controller.signal, shouldHandleUnauthorized: available,
        });
        if (!available()) return;
        const url = URL.createObjectURL(blob);
        figureUrls.add(url);
        const image = element("img");
        if (kind === "equation" || kind === "figure") {
          const note = msg("{type} · Page {page} · From the original PDF", { type: pdfVisualLabel(kind), page: selection.page });
          setAttribute(image, "alt", note);
          slot.append(element("figcaption", note));
        } else setAttribute(image, "alt", () => `${translate(msg("Image"))} ${number}`);
        image.addEventListener("error", () => {
          if (!available()) return;
          URL.revokeObjectURL(url);
          figureUrls.delete(url);
          failed();
        }, { once: true });
        image.addEventListener("load", () => {
          if (available()) loaded?.();
        }, { once: true });
        slot.append(image, button(msg("Download cited image"), () => saveDownload(blob, `figure-${number}.png`)));
        image.src = url;
      } catch (error) {
        if (!available()) return;
        if (accessLost(error)) unavailableSource();
        else failed();
      }
    }

    async function showImage(selection) {
      const unavailable = () => {
        if (!active(selection)) return;
        preview.replaceChildren(element("p", msg("The original page preview is unavailable. Use Download original.")),
          button(msg("Retry"), () => jump(page)));
      };
      preview.hidden = false;
      preview.replaceChildren(element("p", msg("Loading original page…")));
      try {
        const blob = await pdfPng(pagePath(selection, "/image"), { signal: selection.controller.signal });
        if (!active(selection)) return;
        imageUrl = URL.createObjectURL(blob);
        const image = element("img");
        setAttribute(image, "alt", msg("Original PDF page {page}", { page: selection.page }));
        image.addEventListener("error", unavailable, { once: true });
        if (cited) image.addEventListener("load", () => {
          if (active(selection) && document.activeElement === cited.detail) cited.detail.scrollIntoView({ block: "start" });
        }, { once: true });
        image.src = imageUrl;
        preview.replaceChildren(image);
      } catch (error) {
        if (!active(selection)) return;
        if (accessLost(error)) unavailableSource();
        else if (error.message === "PdfPageOutOfRange") preview.replaceChildren(element("p", msg("Unavailable")));
        else unavailable();
      }
    }

    function accessLost(error) {
      if (error.message === "PdfPageOutOfRange") return page === cited?.page && grid.hidden;
      return error.message === "ResourceUnavailable" || resourceAccessLost(error);
    }

    function checkPreviewAccess(error) {
      if (accessLost(error)) unavailableSource();
    }

    function disposeSelection() {
      disposeImages?.();
      disposeImages = null;
      grid.replaceChildren();
      clearTimeout(selected?.timer);
      selected?.controller.abort();
      selected = null;
      if (imageUrl) URL.revokeObjectURL(imageUrl);
      imageUrl = null;
      preview.replaceChildren();
      preview.hidden = true;
      for (const slot of citationImages.keys()) slot.replaceChildren();
      clearPageBody();
    }

    function showGrid(restore) {
      disposeSelection();
      discovering = false;
      setDetails(false);
      grid.hidden = false;
      navigation.hidden = allPages.hidden = true;
      if (cited) cited.detail.hidden = true;
      setText(position, msg("Pages ({count})", { count }));
      const previews = new Map();
      for (let i = 1; i <= count; i++) {
        const cell = element("li");
        const tile = button("", () => jump(i), "pdf-tile");
        const label = msg("Page {page}", { page: i });
        setAttribute(tile, "aria-label", label);
        const slot = element("span", undefined, "pdf-thumbnail");
        tile.append(slot, element("span", i, "pdf-number"));
        if (restore && i === page) tile.setAttribute("aria-current", "page");
        const retry = element("button", msg("Retry"), "secondary pdf-retry");
        retry.type = "button";
        retry.hidden = true;
        cell.append(tile, retry);
        grid.append(cell);
        previews.set(tile, { slot, tile, retry, text: label, path: `${resourcePath(item)}/pages/${i}/image?${version}` });
      }
      const target = grid.querySelector('[aria-current="page"]') || grid.querySelector("button");
      target.focus({ preventScroll: true });
      if (restore) target.scrollIntoView({ block: "center" });
      else reader.scrollIntoView({ block: "start" });
      disposeImages = observePassageImages(previews, checkPreviewAccess);
    }

    function updateNavigation() {
      allPages.hidden = !(count > 1);
      setText(position, msg(count ? "Page {page} of {count}" : "Page {page}", { page, count }));
      if (count) number.max = String(count);
      else number.removeAttribute("max");
      previous.disabled = page <= 1;
      next.disabled = !count || page >= count;
      replaceDocument.hidden = !count;
      if (count) setText(replaceDocument, msg("Replace all {count} pages", { count }));
    }

    function jump(target) {
      if (!Number.isSafeInteger(target) || target < 1 || (count && target > count)) return;
      disposeSelection();
      grid.hidden = true;
      navigation.hidden = false;
      page = target;
      number.value = String(page);
      selected = { page, controller: new AbortController(), readId: 0, available: [] };
      updateNavigation();
      number.focus({ preventScroll: true });
      reader.scrollIntoView({ block: "start" });
      updateText(method, summary?.method ? msg("Reading method: {method}", { method: msg(labels[summary.method]) }) : "");
      updateText(origin, "");
      renderOptions(selected);
      if (details.hidden) showImage(selected);
      if (!details.hidden || !count) readPage(selected);
      if (cited) {
        cited.detail.hidden = !details.hidden || page !== cited.page;
        if (!cited.detail.hidden && citationImages.size) {
          disposeImages = observePassageImages(new Map(citationImages), checkPreviewAccess);
        }
      }
    }

    function updateText(node, text) {
      if (node.textContent !== translate(text)) setText(node, text);
    }

    function updateProgress() {
      if (!summary) return;
      if (!summary.page_count) {
        updateText(progress, summary.state === "failed" ? "" : msg("Preparing PDF pages…"));
        return;
      }
      const base = msg("{ready} of {count} pages ready", { ready: summary.ready, count: summary.page_count });
      updateText(progress, summary.pending || summary.failed
        ? msg("{status} · {pending} pending · {failed} failed", { status: base, pending: summary.pending, failed: summary.failed })
        : base);
    }

    function renderOptions(selection) {
      const { available, replacement, failure, checkFailed } = selection;
      const submitting = documentSubmitting || selection.submitting;
      const offered = Object.keys(labels).filter(key => available.includes(key));
      if (offered.join() !== choice.dataset.methods) {
        choice.dataset.methods = offered.join();
        choice.replaceChildren(...offered.map(key => {
          const option = element("option", msg(labels[key]));
          option.value = key;
          return option;
        }));
        const desired = preferredMethod || selection.method;
        if (offered.includes(desired)) choice.value = desired;
      }
      replacementControls.hidden = offered.length === 0;
      providerNote.hidden = replacementControls.hidden || choice.value !== "vlm";
      const state = replacement?.state;
      const busy = submitting || pending(state);
      const blocked = state === "failed" && replacement.retryable !== true && replacement.method === choice.value;
      choice.disabled = busy;
      replacePage.disabled = busy || (blocked && replacement.scope === "page") ||
        (selection.contentReady && selection.method === choice.value);
      replaceDocument.disabled = busy || (blocked && replacement.scope === "document");
      const replacementLabels = {
        pending: "Replacement is queued.", processing: "Replacement is in progress.", failed: "Replacement failed.",
      };
      updateText(replacementNotice, submitting ? msg("Submitting replacement…") : state ? msg(replacementLabels[state]) : "");

      const issue = state === "failed" ? replacement : failure;
      const mayRetry = issue?.retryable === true && (issue.operation_id || issue.scope === "document") &&
        (!issue.scope || offered.includes(issue.method));
      const actionKey = JSON.stringify([checkFailed, issue?.operation_id, issue?.scope, issue?.method, mayRetry]);
      if (actionKey !== operationActions.dataset.actionKey) {
        operationActions.dataset.actionKey = actionKey;
        const restoreFocus = operationActions.contains(document.activeElement);
        operationActions.replaceChildren();
        if (checkFailed) operationActions.append(button(msg("Check page status"), () => readPage(selection)));
        if (issue?.operation_id) operationActions.append(button(msg("Operation status"), () => showOperation(issue.operation_id)));
        if (mayRetry) operationActions.append(button(msg(issue.scope ? "Retry replacement" : "Retry page processing"), () => retryPage(selection, issue)));
        if (restoreFocus) number.focus({ preventScroll: true });
      }
      for (const control of operationActions.querySelectorAll("button")) control.disabled = submitting;
    }

    function schedulePageRead(selection, delay) {
      selection.timer = setTimeout(() => {
        if (!active(selection)) return;
        if (document.hidden) schedulePageRead(selection, delay);
        else readPage(selection, true);
      }, delay);
    }

    function renderPage(selection, result) {
      const retained = {
        retained_mineru: "Retained MinerU extraction",
        retained_vision: "Retained vision descriptions",
      }[result.content_origin];
      updateText(origin, retained ? msg(retained) : "");
      if (result.state === "ready") {
        updateText(notice, result.passages_truncated ? msg("More passages exist than this detail view displays.") : "");
        const figures = figureCount(selection, result);
        const display = figures === 1 && typeof result.display_markdown === "string"
          ? result.display_markdown : "";
        if (selection.markdown !== result.markdown || selection.retained !== retained ||
            selection.figures !== figures || selection.display !== display || selection.visualKind !== result.visual_kind) {
          clearPageBody();
          const text = element("div");
          for (let figure = 1; figure <= figures; figure++) {
            showFigure(selection, figure, result.visual_kind, display ? () => {
              if (!text.isConnected) return;
              text.replaceChildren();
              renderPdfMarkdown(text, display);
            } : null);
          }
          if (retained) text.append(element("p", result.markdown));
          else renderPdfMarkdown(text, result.markdown);
          body.append(text);
          selection.markdown = result.markdown;
          selection.retained = retained;
          selection.figures = figures;
          selection.display = display;
          selection.visualKind = result.visual_kind;
        }
        return;
      }
      if (!result.replacement || result.state === "no_text") {
        clearPageBody();
        selection.markdown = null;
      }
      if (result.state === "pending") updateText(notice, msg(result.operation_status === "processing" ? "Processing this page…" : "Waiting to process this page…"));
      else if (result.state === "failed") updateText(notice, msg("This page could not be processed."));
      else updateText(notice, msg("No readable text on this page."));
    }

    async function readPage(selection, quiet = false, force = false) {
      if (!active(selection) || (selection.reading && !force)) return;
      clearTimeout(selection.timer);
      const readId = ++selection.readId;
      const currentRead = () => active(selection) && readId === selection.readId;
      selection.reading = true;
      if (!quiet) updateText(notice, msg("Loading PDF page…"));
      try {
        const result = await json(pagePath(selection), { signal: selection.controller.signal, shouldHandleUnauthorized: currentRead });
        if (!currentRead()) return;
        if (result.resource_id !== item.resource_id || result.version !== item.active_version || result.page !== selection.page ||
            !Object.hasOwn(labels, result.method)) throw new Error("ResourceUnavailable");
        if (!["ready", "no_text", "pending", "failed"].includes(result.state) ||
            (result.state === "ready" && typeof result.markdown !== "string")) throw new Error("InvalidPdfPageResponse");
        if (result.page_count && count !== result.page_count) {
          count = result.page_count;
          updateNavigation();
        }
        summary = result.pdf_markdown || summary;
        updateProgress();
        if (discovering && count > 1) return showGrid(false);
        if (details.hidden) {
          if (!count && result.state === "pending") schedulePageRead(selection, 2000);
          return;
        }
        selection.checkFailed = false;
        selection.replacement = result.replacement || selection.rejectedReplacement;
        selection.failure = result.state === "failed" ? result : null;
        selection.method = result.method;
        selection.contentReady = result.state === "ready" || result.state === "no_text";
        selection.available = result.available_conversions || [];
        updateText(method, msg("Reading method: {method}", { method: msg(labels[result.method]) }));
        renderPage(selection, result);
        renderOptions(selection);
        if (result.state === "pending" || pending(result.replacement?.state)) schedulePageRead(selection, 2000);
        else if (summary?.state === "discovering" || summary?.pending > 0) schedulePageRead(selection, 4000);
      } catch (error) {
        if (!currentRead()) return;
        if (accessLost(error)) return unavailableSource();
        updateText(notice, errorMessage(error));
        selection.checkFailed = true;
        renderOptions(selection);
      } finally {
        if (currentRead()) selection.reading = false;
      }
    }

    async function submitPageAction(selection, submit, replacement = null) {
      if (!active(selection) || selection.submitting || documentSubmitting) return;
      const documentScope = replacement?.scope === "document";
      const visibleSelection = () => documentScope ? selected : selection;
      if (documentScope) documentSubmitting = true;
      else selection.submitting = true;
      renderOptions(selection);
      try {
        const receipt = await submit();
        const visible = visibleSelection();
        if (!active(visible)) return;
        visible.rejectedReplacement = replacement && receipt.state === "failed" ? {
          ...replacement, state: receipt.state, operation_id: receipt.operation_id, retryable: receipt.retryable,
        } : null;
        await readPage(visible, true, true);
      } catch (error) {
        if (!active(visibleSelection())) return;
        // Losing write access alone does not invalidate the displayed source.
        if (replacement && error.message === "SourceUnavailable") unavailableSource();
        else updateText(notice, errorMessage(error));
      } finally {
        if (documentScope) documentSubmitting = false;
        else selection.submitting = false;
        const visible = visibleSelection();
        if (active(visible)) renderOptions(visible);
      }
    }

    function startReplacement(selection, scope, method) {
      if (!active(selection) || !selection.available.includes(method)) return;
      const path = scope === "document" ? route(`${resourcePath(item)}/conversions?${version}`) : pagePath(selection, "/conversions");
      return submitPageAction(selection, () => json(path, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ method }),
      }), { scope, method });
    }

    function retryPage(selection, issue) {
      if (issue.retryable !== true) return;
      if (issue.scope === "document") return startReplacement(selection, "document", issue.method);
      if (selection.retryFor !== issue.operation_id) selection.retryKey = null;
      selection.retryFor = issue.operation_id;
      selection.retryKey ||= crypto.randomUUID();
      return submitPageAction(selection, async () => {
        await json(route(`operations/${encodeURIComponent(issue.operation_id)}/retry`), {
          method: "POST", headers: { "Idempotency-Key": selection.retryKey },
        });
        selection.retryKey = null;
      });
    }

    disposePdfReader = disposeSelection;
    updateProgress();
    if (!cited && count > 1) showGrid(false);
    else jump(page);
  }

  let audioPreview = null;

  function closeAudioClip() {
    if (!audioPreview) return;
    const { player, url } = audioPreview;
    audioPreview = null;
    player.pause();
    player.removeAttribute("src");
    player.load();
    player.parentElement?.remove();
    if (url) URL.revokeObjectURL(url);
  }

  function appendAudioClip(row, item, locator) {
    if (!item.active_version || !Number.isInteger(locator?.start_ms) || !Number.isInteger(locator.end_ms) ||
        locator.start_ms < 0 || locator.end_ms <= locator.start_ms) return;
    const interval = `${locator.start_ms / 1000}–${locator.end_ms / 1000} s`;
    row.append(element("span", interval), button(msg("Open audio clip"), async () => {
      closeAudioClip();
      const player = element("audio");
      player.controls = true;
      player.preload = "metadata";
      const preview = element("div");
      preview.append(player);
      row.append(preview);
      audioPreview = { player, url: null };
      try {
        const response = await request(route(originalPath(item, { audioStartMs: locator.start_ms })));
        const blob = await response.blob();
        if (audioPreview?.player !== player || !player.isConnected) return;
        const url = URL.createObjectURL(blob);
        audioPreview.url = url;
        player.src = url;
      } catch (error) {
        if (audioPreview?.player === player && player.isConnected) {
          closeAudioClip();
          showError(error);
        }
      }
    }));
  }

  function originalPath(item, { asset, audioStartMs } = {}) {
    const path = `${resourcePath(item)}/original`;
    if (item.profile_data_id || !item.active_version) return path;
    const params = new URLSearchParams({ version: String(item.active_version) });
    if (asset) params.set("asset", asset);
    if (audioStartMs !== undefined) params.set("audio_start_ms", String(audioStartMs));
    return `${path}?${params}`;
  }

  async function inspectOriginal(item) {
    const generation = state.generation;
    const view = state.view;
    const requestId = state.detailRequest;
    try {
      if (!item.media_type.startsWith("text/") && item.media_type !== "application/json") {
        status(msg("This original is binary. Use Download original to inspect it in a local viewer."));
        return;
      }
      const response = await request(route(originalPath(item)));
      const text = await response.text();
      if (!currentDetail(generation, view, requestId)) return;
      const preview = element("pre", text, "original-preview");
      byId("detail").append(element("h4", msg("Original source text")), preview);
      status(msg("Original rendered as text. Source markup was not executed."));
    } catch (error) { if (currentDetail(generation, view, requestId)) showError(error); }
  }

  function originalDownloadButton(item) {
    const download = button(msg("Download original"), () => downloadOriginal(item),
      isPdfResource(item) ? "secondary" : "original-download");
    if (item.metadata?.filename) download.title = filenameLeaf(item.metadata.filename);
    return download;
  }

  function filenameLeaf(path) {
    return path?.split(/[\\/]/).at(-1) || "original";
  }

  async function downloadOriginal(item, asset = null, { fromList = false } = {}) {
    const { generation, view, detailRequest } = state;
    const active = () => current(generation) && state.view === view && (fromList || state.detailRequest === detailRequest);
    try {
      if (fromList) {
        // The original filename can differ from the title. Only fetch it on demand.
        const detail = await json(route(resourcePath(item)), { shouldHandleUnauthorized: active });
        if (!active()) return;
        if (detail.active_version !== item.active_version) throw new Error("ResourceUnavailable");
        item = detail;
      }
      const response = await request(route(originalPath(item, { asset })), { shouldHandleUnauthorized: active });
      const blob = await response.blob();
      if (!active()) return;
      const name = asset?.startsWith("markdown:") ? asset.slice("markdown:".length)
        : asset ? "figure.png" : item.metadata?.filename;
      const filename = filenameLeaf(name);
      // A media type such as text/plain can make the browser append .txt to README.
      const pastedText = item.media_type === "text/plain" && !item.metadata?.file_upload;
      const extensionless = name && !pastedText && filename.lastIndexOf(".") <= 0;
      saveDownload(extensionless ? blob.slice(0, blob.size, "application/octet-stream") : blob, filename);
      status(msg("Original download started."));
    } catch (error) {
      if (active()) {
        if (fromList) showError(error);
        else originalReadFailed(item, error);
      }
    }
  }

  function saveDownload(blob, filename) {
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = filename;
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function renderResourceExport() {
    const selection = state.resourceExport;
    const inputs = byId("item-list").querySelectorAll("[data-resource-id]");
    let count = 0;
    for (const input of inputs) {
      input.hidden = !selection;
      input.disabled = selection?.busy ?? false;
      input.checked = selection?.selected.has(input.dataset.resourceId) ?? false;
      if (input.checked) count += 1;
    }
    byId("select-originals").setAttribute("aria-pressed", String(!!selection));
    byId("select-originals").disabled = selection?.busy ?? false;
    byId("resource-export-actions").hidden = !selection;
    byId("select-shown-resources").disabled = !selection || selection.busy || count === inputs.length;
    const download = byId("export-originals");
    download.disabled = !selection || selection.busy || count === 0;
    setText(download, msg("Export ZIP ({count})", { count }));
  }

  async function exportResourceOriginals() {
    const selection = state.resourceExport;
    if (!selection || selection.busy) return;
    const items = state.items.filter(item => selection.selected.has(item.resource_id));
    if (!items.length) return;
    selection.busy = true;
    renderResourceExport();
    status(msg("Preparing ZIP export…"));
    const isCurrent = () => state.resourceExport === selection;
    const names = new Set();
    let item;
    try {
      const archive = new StoredZip();
      for (item of items) {
        const detail = await json(route(resourcePath(item)));
        if (!isCurrent()) return;
        const response = await request(route(originalPath(item)));
        const blob = await response.blob();
        if (!isCurrent()) return;
        const filename = exportFilename(detail, names);
        await archive.add(filename, blob);
        if (!isCurrent()) return;
      }
      saveDownload(archive.blob(), "resource-originals.zip");
      status(msg("ZIP download started."));
    } catch (error) {
      if (isCurrent()) status(msg("Could not export {title}. {error}", { title: resourceTitle(item), error: errorMessage(error) }), true);
    } finally {
      if (isCurrent()) {
        selection.busy = false;
        renderResourceExport();
      }
    }
  }

  function exportFilename(item, names) {
    const fallback = `${item.resource_id}.${item.media_type === "application/pdf" ? "pdf" : item.media_type === "text/html" ? "html" : item.media_type === "text/plain" ? "txt" : "bin"}`;
    const leaf = filenameLeaf(item.metadata?.filename || fallback);
    const cleaned = leaf.replace(/[<>:"|?*\u0000-\u001f]/g, "_").trim().replace(/[. ]+$/, "");
    const filename = cleaned || "original";
    const dot = filename.lastIndexOf(".");
    const stem = dot > 0 ? filename.slice(0, dot) : filename;
    const extension = dot > 0 ? filename.slice(dot) : "";
    const key = (name) => name.normalize("NFC").toLowerCase();
    let unique = filename;
    for (let suffix = 1; names.has(key(unique)); suffix += 1) unique = `${stem} (${suffix})${extension}`;
    names.add(key(unique));
    return unique;
  }

  // ZIP32 with stored entries. Keep original bodies as Blobs so assembling the
  // archive doesn't require copying all originals into one JavaScript buffer.
  class StoredZip {
    static crcTable = Uint32Array.from({ length: 256 }, (_, value) => {
      for (let bit = 0; bit < 8; bit += 1) value = (value >>> 1) ^ (value & 1 ? 0xedb88320 : 0);
      return value;
    });
    parts = [];
    directory = [];
    offset = 0;
    directorySize = 0;

    async add(filename, original) {
      const name = new TextEncoder().encode(filename);
      const local = new Uint8Array(30 + name.length);
      const entry = new Uint8Array(46 + name.length);
      if (name.length > 0xffff || this.directory.length >= 0xfffe ||
          this.offset + local.length + original.size + this.directorySize + entry.length + 22 >= 0xffffffff) {
        throw new Error("ZipSizeLimitExceeded");
      }
      let crc = 0xffffffff;
      for await (const chunk of original.stream()) {
        for (const byte of chunk) crc = (crc >>> 8) ^ StoredZip.crcTable[(crc ^ byte) & 0xff];
      }
      const header = new DataView(local.buffer);
      header.setUint32(0, 0x04034b50, true);
      header.setUint16(4, 20, true);
      header.setUint16(6, 0x0800, true); // UTF-8 filename
      header.setUint16(12, 33, true); // DOS date for 1980-01-01
      header.setUint32(14, (crc ^ 0xffffffff) >>> 0, true);
      header.setUint32(18, original.size, true);
      header.setUint32(22, original.size, true);
      header.setUint16(26, name.length, true);
      local.set(name, 30);

      const record = new DataView(entry.buffer);
      record.setUint32(0, 0x02014b50, true);
      record.setUint16(4, 20, true);
      entry.set(local.subarray(4, 30), 6); // Fields shared by the two headers.
      record.setUint32(42, this.offset, true);
      entry.set(name, 46);
      this.parts.push(local, original);
      this.directory.push(entry);
      this.offset += local.length + original.size;
      this.directorySize += entry.length;
    }

    blob() {
      const end = new DataView(new ArrayBuffer(22));
      end.setUint32(0, 0x06054b50, true);
      end.setUint16(8, this.directory.length, true);
      end.setUint16(10, this.directory.length, true);
      end.setUint32(12, this.directorySize, true);
      end.setUint32(16, this.offset, true);
      return new Blob([...this.parts, ...this.directory, end.buffer], { type: "application/zip" });
    }
  }

  async function openOriginalPdf(item) {
    const generation = state.generation, view = state.view, requestId = state.detailRequest;
    const viewer = window.open("about:blank", "_blank");
    if (!viewer) {
      status(msg("The original PDF could not be opened. Use Download original."), true);
      return;
    }
    const active = () => !viewer.closed && currentDetail(generation, view, requestId);
    let url;
    try {
      viewer.opener = null;
      viewer.document.title = translate(msg("Open original PDF"));
      viewer.document.body.textContent = translate(msg("Loading details…"));
      const response = await request(route(originalPath(item)), { shouldHandleUnauthorized: active });
      const blob = await response.blob();
      if (!active()) {
        viewer.close();
        return;
      }
      if (blob.type !== "application/pdf" || !blob.size) throw new Error("ResourceUnavailable");
      url = URL.createObjectURL(blob);
      viewer.location.replace(url);
      const release = setInterval(() => {
        if (!viewer.closed) return;
        clearInterval(release);
        URL.revokeObjectURL(url);
      }, 1000);
    } catch (error) {
      if (url) URL.revokeObjectURL(url);
      const shouldReport = active();
      viewer.close();
      if (shouldReport) originalReadFailed(item, error);
    }
  }

  function field(title, control) {
    const label = element("label");
    label.append(element("span", title));
    label.append(control);
    return label;
  }

  function showIndexingDefault(mode) {
    showDefaultOption(mode.options[0], "library-settings", "indexing_mode", indexingLabels);
  }

  function appendIndexingMode(form, noteId, currentMode = "") {
    const mode = element("select");
    for (const [value, label] of Object.entries({ "": "Use collection default", ...indexingLabels })) {
      const option = element("option", msg(label));
      option.value = value;
      option.selected = value === currentMode;
      mode.append(option);
    }
    const note = element("p", msg("Light skips generative AI during indexing. Embeddings and speech recognition may still incur fees."), "form-note");
    note.id = noteId;
    mode.setAttribute("aria-describedby", noteId);
    form.append(field(msg("Indexing mode"), mode), note);
    showIndexingDefault(mode);
    return mode;
  }

  function showArchiveForm() {
    const panel = byId("resource-batch-upload");
    panel.hidden = !panel.hidden;
    byId("batch-upload").setAttribute("aria-expanded", String(!panel.hidden));
    if (panel.hidden) return;
    if (panel.firstChild) return showIndexingDefault(panel.querySelector("select"));
    const form = element("form", undefined, "resource-form");
    const file = element("input");
    file.type = "file";
    file.accept = ".zip,application/zip";
    file.required = true;
    const submit = element("button", msg("Upload ZIP"));
    submit.type = "submit";
    const results = element("div");
    const notice = element("p", undefined, "form-note");
    notice.setAttribute("aria-live", "polite");
    let uploadKey;
    form.addEventListener("change", () => { uploadKey = undefined; });
    form.append(field(msg("ZIP archive"), file));
    const mode = appendIndexingMode(form, "archive-indexing-note");
    form.append(submit);

    async function refreshImport(operationId, detailRequest = state.detailRequest) {
      const listRequest = state.listRequest;
      const refresh = button(msg("Refresh import status"), () => refreshImport(operationId));
      refresh.disabled = true;
      const summary = element("p", msg("Loading details…"));
      summary.setAttribute("role", "status");
      results.replaceChildren(labelValue(msg("Operation ID"), operationId), refresh, summary);
      try {
        const data = await json(route(`resource-collection-imports/${encodeURIComponent(operationId)}`));
        if (!form.isConnected || !results.contains(summary)) return;
        invalidateLibrary(true);
        const label = data.status === "accepted" ? "pending" : operationFailureLabels[data.status] || data.status;
        setText(summary, msg("Operation {status}.", { status: msg(label) }));
        const members = element("ul", undefined, "archive-members");
        for (const member of data.members) {
          const row = element("li");
          row.append(element("strong", member.key), " · ", element("span", msg(member.outcome)));
          if (member.error) row.append(" · ", element("span", member.error));
          members.append(row);
        }
        results.append(members);
        if (state.view === "resources" && listRequest === state.listRequest &&
            detailRequest === state.detailRequest && !state.resourceExport) {
          await loadList(false, false, { background: true }).catch(showError);
        }
      } catch (error) {
        if (form.isConnected) setText(summary, errorMessage(error));
      } finally {
        refresh.disabled = false;
      }
    }

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (submit.disabled || !file.files.length) return;
      const detailRequest = state.detailRequest;
      const archive = file.files[0];
      if (!archive.name.toLowerCase().endsWith(".zip")) {
        setText(notice, msg("Select a ZIP archive."));
        return;
      }
      uploadKey ??= crypto.randomUUID();
      file.disabled = mode.disabled = submit.disabled = true;
      setText(notice, msg("Uploading ZIP…"));
      try {
        const query = mode.value ? `?indexing_mode=${encodeURIComponent(mode.value)}` : "";
        const receipt = await json(route(`resource-collections/${uploadKey}/imports${query}`), {
          method: "POST",
          headers: { "Content-Type": "application/zip", "Idempotency-Key": uploadKey },
          body: archive,
        });
        if (!form.isConnected) return;
        if (state.directory) state.directory.timesAt = 0;
        invalidateLibrary(true);
        form.reset();
        uploadKey = undefined;
        setText(notice, msg("ZIP accepted for processing."));
        await refreshImport(receipt.operation_id, detailRequest);
      } catch (error) {
        if (form.isConnected) setText(notice, errorMessage(error));
      } finally {
        file.disabled = mode.disabled = submit.disabled = false;
      }
    });
    const close = button(msg("Close"), () => {
      showArchiveForm();
      byId("upload-options").focus();
    });
    const heading = element("div", undefined, "panel-heading");
    heading.append(element("strong", msg("Batch upload")), close);
    panel.append(heading, form, notice, results);
    file.focus();
  }

  async function isImageUpload(file) {
    if (file.type.startsWith("image/") || /\.(png|jpe?g|gif|bmp|webp|svg|tiff?|ico|dib|icns|sgi|jp2)$/i.test(file.name)) return true;
    if (file.type && file.type !== "application/octet-stream") return false;
    // Match the upload API's PNG/JPEG fallback for files without a recognized type.
    const header = await file.slice(0, 8).arrayBuffer();
    const signature = String.fromCharCode(...new Uint8Array(header));
    return signature === "\x89PNG\r\n\x1a\n" || signature.startsWith("\xff\xd8\xff");
  }

  async function showResourceForm(existing = null, input = "file", dropped = null) {
    if (state.view === "resources" && !existing) {
      state.selectedItemKey = null;
      byId("item-list").querySelector('[aria-current="true"]')?.setAttribute("aria-current", "false");
      openLibraryDetail(byId("new-resource"));
    }
    state.draftKey = null;
    const requestId = ++state.detailRequest;
    const generation = state.generation;
    const view = state.view;
    const profileData = view === "profile-data";
    let original = {};
    if (profileData && existing) {
      try { original = await json(route(`${resourcePath(existing)}/original`)); }
      catch (error) { if (currentDetail(generation, view, requestId)) showError(error); return; }
      if (!currentDetail(generation, view, requestId)) return;
    }
    const detail = byId("detail");
    const form = element("form", undefined, "resource-form");
    const name = element("input");
    name.required = profileData;
    name.readOnly = profileData && !!existing;
    name.value = (profileData ? existing?.profile_data_id : existing?.title) || "";
    const initialName = name.value;
    const labels = element("input"); labels.value = (existing?.labels || []).join(", ");
    const evidenceInputs = element("div", undefined, "resource-inputs");
    const method = element("select");
    const methods = existing ? ["text", "url", "file"] : ["file", "text", "url"];
    for (const value of methods) {
      const option = element("option", value === "url" ? msg("HTTPS URL") : value === "file" ? msg("Upload file") : msg("Text"));
      option.value = value; method.append(option);
    }
    const text = element("textarea"); text.rows = 7;
    const url = element("input"); url.type = "url"; url.placeholder = "https://example.org/report.pdf";
    const media = element("input"); media.value = "text/html"; media.placeholder = "application/pdf";
    const file = element("input"); file.type = "file";
    const textField = field(msg("Original text"), text);
    const urlField = field(msg("HTTPS URL"), url);
    const mediaField = field(msg("Declared media type"), media);
    const fileField = field(msg("Original file"), file);
    const images = element("input");
    images.type = "file";
    images.multiple = true;
    images.accept = "image/png,image/jpeg,image/gif,image/webp";
    const imagesField = field(msg("Markdown images (optional)"), images);
    evidenceInputs.append(field(msg("Input"), method), textField, urlField, mediaField, fileField, imagesField);

    const structured = element("div"); structured.hidden = !profileData;
    const subtype = element("select");
    for (const value of ["basic-profile/v1", "preferences/v1"]) {
      const option = element("option", value); option.value = value; subtype.append(option);
    }
    subtype.value = original.subtype || "basic-profile/v1";
    const values = element("textarea"); values.rows = 7;
    values.value = JSON.stringify(original.content || { date_of_birth: "1990-05-10" }, null, 2);
    const revision = element("input"); revision.value = original.source_revision || "";
    const asOf = element("input"); asOf.value = original.as_of || "";
    structured.append(field(msg("Subtype"), subtype), field(msg("Structured values (JSON)"), values),
      element("p", msg('Examples: basic-profile/v1 {"date_of_birth":"1990-05-10"}; preferences/v1 {"example_language":"English","domain":"coding"}.'), "form-note"),
      field(msg("Source revision"), revision), field(msg("As of"), asOf),
      element("p", msg("Optional As of uses a timezone-aware ISO timestamp. Profile Data changes require an explicit User Profile refresh."), "form-note"));
    evidenceInputs.hidden = profileData;
    const update = () => {
      textField.hidden = method.value !== "text";
      urlField.hidden = method.value !== "url";
      mediaField.hidden = method.value !== "url";
      fileField.hidden = method.value !== "file";
      imagesField.hidden = !state.libraryImages || fileField.hidden || !/\.(md|markdown|mdown|mkd)$/i.test(file.files[0]?.name || "");
    };
    file.addEventListener("change", () => { images.value = ""; update(); });
    method.addEventListener("change", update);
    form.addEventListener("input", () => { state.draftKey = null; });
    form.append(
      element("h3", existing ? msg("Revise {id} (expected version {version})", { id: resourceTitle(existing), version: existing.active_version }) : msg(profileData ? "Add Profile Data" : "Add Resource")),
      field(msg(profileData ? "Profile Data ID" : "Title (optional)"), name), profileData ? structured : evidenceInputs,
    );
    let mode;
    if (!profileData) {
      if (!existing) setAttribute(labels, "placeholder", msg("Use , or ， between labels"));
      form.append(field(msg("Labels (optional, comma-separated)"), labels));
      mode = appendIndexingMode(form, "resource-indexing-note", existing?.metadata?.indexing_mode);
    }
    if (!existing) method.value = input;
    if (dropped) file.files = dropped;
    update();
    const submit = element("button", existing ? msg("Create immutable revision") : msg(profileData ? "Create Profile Data" : "Create Resource"));
    submit.type = "submit";
    form.append(submit);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const generation = state.generation;
      const view = state.view;
      const requestId = state.detailRequest;
      const listRequest = state.listRequest;
      if (!state.draftKey) state.draftKey = crypto.randomUUID();
      const headers = { "Idempotency-Key": state.draftKey };
      if (existing) headers["If-Match"] = String(existing.active_version);
      let body;
      const metadata = { input_type: "document", update_mode: "replace" };
      if (mode?.value) metadata.indexing_mode = mode.value;
      const title = name.value.trim();
      if (!profileData && title && title !== initialName) metadata.title = title;
      if (!profileData && labels.value !== (existing?.labels || []).join(", ")) {
        metadata.labels = parseLabels(existing ? labels.value : labels.value.replaceAll("，", ","));
      }
      if (existing) metadata.user_id = state.user;
      if (profileData) {
        let content;
        try { content = JSON.parse(values.value); }
        catch (_) { status(msg("Enter a JSON object for the structured values."), true); return; }
        if (!content || typeof content !== "object" || Array.isArray(content)) { status(msg("Enter a JSON object for the structured values."), true); return; }
        headers["Content-Type"] = "application/json";
        body = JSON.stringify({ profile_data_id: name.value.trim(), subtype: subtype.value, content,
          source_revision: revision.value.trim() || null, as_of: asOf.value.trim() || null });
      } else if (method.value === "file") {
        const selected = file.files[0];
        if (!selected) { status(msg("Select an original file."), true); return; }
        if (!state.libraryImages) {
          let image;
          try { image = await isImageUpload(selected); }
          catch (error) { if (form.isConnected) showError(error); return; }
          if (!form.isConnected || state.draftKey !== headers["Idempotency-Key"]) return;
          if (image) { status(msg("Image uploads are disabled for this Library."), true); return; }
        }
        body = new FormData();
        body.append("metadata", JSON.stringify(metadata));
        body.append("original", selected);
        if (!imagesField.hidden) for (const image of images.files) body.append("image", image);
      } else if (method.value === "url") {
        if (!state.libraryImages && /^image\//i.test(media.value.trim())) {
          status(msg("Image uploads are disabled for this Library."), true);
          return;
        }
        headers["Content-Type"] = "application/json";
        body = JSON.stringify({ ...metadata, input_type: "document_url", media_type: media.value, url: url.value });
      } else {
        headers["Content-Type"] = "application/json";
        body = JSON.stringify({ ...metadata, text: text.value });
      }
      const path = existing ? route(resourcePath(existing)) : route(profileData ? "profile-data" : "resources");
      const verb = existing ? "PUT" : "POST";
      try {
        const receipt = await json(path, { method: verb, headers, body });
        if (!current(generation)) return;
        if (state.directory) state.directory.timesAt = 0;
        if (!profileData) invalidateLibrary(!existing);
        state.draftKey = null;
        status(msg("Accepted version {version}; operation {id}.", { version: receipt.revision, id: receipt.operation_id }));
        if (currentDetail(generation, view, requestId)) showReceipt(receipt.operation_id, receipt);
        if (listRequest === state.listRequest) await loadList(false, false);
      } catch (error) { if (current(generation)) showError(error); }
    });
    clearPdfReader();
    clearResourceReads();
    detail.replaceChildren(form);
    name.focus();
  }

  function showReceipt(operationId, receipt) {
    if (isMemoryCollection()) document.querySelector(".detail-panel").hidden = false;
    clearSourceMessages();
    state.detailRequest += 1;
    const detail = byId("detail");
    detail.replaceChildren(
      element("h3", msg("Durable operation")),
      labelValue(msg("Operation ID"), operationId),
      element("pre", JSON.stringify(receipt, null, 2), "source-text"),
      button(msg("Refresh operation status"), () => showOperation(operationId)),
    );
  }

  async function showOperation(operationId) {
    const generation = state.generation;
    const view = state.view;
    const requestId = view === "profiles" ? ++state.profileRequest : ++state.detailRequest;
    try {
      const operation = await json(route(`operations/${encodeURIComponent(operationId)}`));
      if (!current(generation) || state.view !== view || (view === "profiles" ? requestId !== state.profileRequest : requestId !== state.detailRequest)) return;
      clearPdfReader();
      clearResourceReads();
      byId("detail").replaceChildren(
        element("h3", msg("Operation {id}", { id: operationId })),
        labelValue(msg("Status"), enumLabel(operation.status)),
        element("pre", JSON.stringify(operation.readiness || operation, null, 2), "source-text"),
        button(msg("Refresh status"), () => showOperation(operationId)),
      );
      if (state.view === "profiles") {
        byId("detail").append(button(msg("View User Profile"), loadProfile));
        if (["pending", "processing"].includes(operation.status)) {
          trackProfileRefresh(operationId, generation, requestId);
        }
      }
      status(msg("Operation {status}.", { status: enumLabel(operation.status) }));
    } catch (error) {
      if (current(generation) && state.view === view && (view === "profiles" ? requestId === state.profileRequest : requestId === state.detailRequest)) showError(error);
    }
  }

  async function deleteSource(sourceId, collection, displayName = sourceId, { fromRow = false } = {}) {
    const type = collection === "profile-data" ? msg("Profile Data") : collection ? msg("Resource") : msg("chat source");
    const target = msg("{type} {id}", { type, id: displayName });
    const prompt = collection === "profile-data" ? "Delete {target}? All versions and dependent User Profile fields become unavailable immediately. Cleanup is tracked separately."
      : collection === "resources" ? "Delete {target}? All versions and dependent Evidence become unavailable immediately. Cleanup is tracked separately."
      : "Delete {target}? All versions and dependent passages, memories, Insights, and User Profile fields become unavailable immediately. Cleanup is tracked separately.";
    if (!window.confirm(translate(msg(prompt, { target })))) return;
    const generation = state.generation;
    const view = state.view;
    const requestId = state.detailRequest;
    try {
      const endpoint = `${collection || "evidence"}/${encodeURIComponent(sourceId)}`;
      const receipt = await json(route(endpoint), { method: "DELETE" });
      if (!current(generation)) return;
      invalidateAfterRemoval();
      if (state.view !== view || (!fromRow && requestId !== state.detailRequest)) return;
      if (fromRow) {
        // A row action can finish while a different document or draft is open.
        if (state.selectedItemKey === itemKey({ resource_id: sourceId })) closeLibraryDetail(false);
        state.resourceExport = null;
        renderResourceExport();
      } else state.generation += 1;
      const deletionGeneration = state.generation;
      state.items = [];
      state.nextAfter = null;
      byId("item-list").replaceChildren();
      byId("load-more").hidden = true;
      const excluded = msg("{target} excluded. Cleanup operation {id} is {status}.", { target, id: receipt.cleanup_operation_id, status: enumLabel(receipt.cleanup_status) });
      if (!fromRow) {
        showReceipt(receipt.cleanup_operation_id, receipt);
        status(excluded);
      }
      const receiptRequest = state.detailRequest;
      try {
        await loadList(false, false);
        if (fromRow && currentDetail(deletionGeneration, view, receiptRequest)) status(excluded);
      } catch (error) {
        if (currentDetail(deletionGeneration, view, receiptRequest)) status(msg("{target} excluded; list refresh failed: {error}", { target, error: errorMessage(error) }), true);
        return;
      }
    } catch (error) { if (current(generation)) showError(error); }
  }

  async function search(event) {
    event.preventDefault();
    const generation = state.generation;
    const view = state.view;
    const query = byId("query").value.trim();
    if (!query) return;
    // Keep the last successful search inspectable until a new result replaces it.
    const requestId = view === "retrieve" ? null : ++state.detailRequest;
    const listRequest = ++state.listRequest;
    const retrievalRequest = view === "retrieve" ? ++state.retrievalRequest : null;
    const isLatestRequest = () => retrievalRequest === null
      ? requestId === state.detailRequest && listRequest === state.listRequest
      : retrievalRequest === state.retrievalRequest;
    openCollectionReader();
    if (view !== "retrieve" || !state.latestRetrieval) clearSourceMessages();
    if (view === "retrieve" && !state.latestRetrieval) {
      byId("detail").replaceChildren(element("h3", msg("Retrieving evidence…")), element("p", msg("Searching current evidence…")));
    }
    const mode = view === "retrieve" ? byId("recall-level").value : "fast";
    const started = performance.now();
    try {
      status(msg("Searching current evidence…"));
      const result = await json("/v1/recall", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ user_id: state.user, query, ...(mode ? { recall_level: mode } : {}), allow_partial: true }),
      });
      if (!current(generation) || !isLatestRequest()) return;
      const retrieval = { result, query, requestedMode: mode, mode: result.diagnostics?.recall_level || mode, duration: ((performance.now() - started) / 1000).toFixed(2) };
      if (retrievalRequest !== null) {
        if (!Array.isArray(result.items)) throw new Error("Invalid retrieval response");
        state.latestRetrieval = retrieval;
        if (state.retrievalStorageKey) {
          try {
            localStorage.setItem(state.retrievalStorageKey, JSON.stringify(retrieval));
          } catch (_) {
            // Keep the new result in this page and avoid restoring the older snapshot.
            try { localStorage.removeItem(state.retrievalStorageKey); } catch (_) { /* Storage may be blocked. */ }
          }
        }
      }
      if (state.view !== view) return;
      if (retrievalRequest !== null) {
        state.detailRequest += 1;
        state.selectedItemKey = null;
        clearSourceMessages();
        showRetrievedEvidence(retrieval, listRequest !== state.listRequest);
      } else {
        showRetrieval(retrieval);
      }
      status(msg("{count} cited items returned.", { count: result.items.length }));
    } catch (error) {
      if (!current(generation) || state.view !== view || !isLatestRequest()) return;
      showError(error);
      if (view !== "retrieve" || !state.latestRetrieval) {
        byId("detail").replaceChildren(element("h3", msg("Retrieval failed")), element("p", errorMessage(error)), element("p", msg("Try retrieving again after the service is available.")));
      }
    }
  }

  async function reflect(event) {
    event.preventDefault();
    const instruction = byId("reflect-instruction").value.trim();
    if (!instruction) return;
    const generation = state.generation;
    const requestId = ++state.detailRequest;
    clearSourceMessages();
    byId("detail").replaceChildren(element("h3", msg("Reflecting…")), element("p", msg("Selecting evidence and generating a response…")));
    try {
      status(msg("Generating a cited response…"));
      const result = await json(route("profile/generate"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ instruction }),
      });
      if (!currentDetail(generation, "reflect", requestId)) return;
      showReflection(result, instruction);
      status(msg("Reflection complete. The generated result was not saved."));
    } catch (error) {
      if (!currentDetail(generation, "reflect", requestId)) return;
      showError(error);
      byId("detail").replaceChildren(element("h3", msg("Reflection failed")), element("p", errorMessage(error)));
    }
  }

  function showReflection(result, instruction) {
    const detail = byId("detail");
    detail.replaceChildren(
      element("h3", msg("Reflection")),
      labelValue(msg("Question"), instruction),
      element("pre", result.content || msg("No response was returned."), "source-text"),
    );
    const references = result.references || [];
    if (references.length) {
      const section = element("section", undefined, "profile-references");
      section.append(element("h4", msg("Supporting evidence ({count})", { count: references.length })));
      const list = element("ol");
      for (const reference of references) {
        const origin = reference.kind === "profile_data"
          ? msg("Profile Data {id}", { id: reference.profile_data_id })
          : reference.kind === "insight"
            ? msg("Insight {id}", { id: reference.insight_id })
            : msg("Conversation {id}", { id: reference.source_id });
        list.append(element("li", () => translate(origin) + (reference.event_time ? " · " + displayTime(reference.event_time) : "")));
      }
      section.append(list);
      detail.append(section);
    }
    const coverage = result.selection_coverage;
    if (coverage) detail.append(
      labelValue(msg("Memories selected"), coverage.selected),
      labelValue(msg("Memories unexamined"), coverage.unexamined),
      labelValue(msg("Memories omitted by budget"), coverage.budget_omitted),
    );
    if (result.usage?.total_tokens != null) detail.append(labelValue(msg("Generation tokens"), result.usage.total_tokens));
  }

  function showRetrievedEvidence(retrieval, restoreForm) {
    const { query, requestedMode } = retrieval;
    if (restoreForm) {
      byId("query").value = query;
      byId("recall-level").value = requestedMode;
    }
    renderRetrievedList(retrieval);
    showRetrieval(retrieval);
  }

  function renderRetrievedList({ result, duration }, limit = 10) {
    const total = result.items.length;
    const count = Math.min(limit, total);
    applyList({ items: result.items.slice(0, count), next_after: null }, false);
    byId("load-more").hidden = count === total;
    setText(byId("list-summary"), msg(count === total ? "{count} shown{support}" : "{count} of {total} shown{support}", {
      count, total, support: () => ` · ${translate(msg("{seconds}s", { seconds: duration }))}`,
    }));
  }

  function searchStatus(degraded) {
    if (!Array.isArray(degraded)) return msg("Status unknown");
    return degraded.length ? msg("Degraded ({stages})", { stages: degraded.join(", ") }) : msg("Completed");
  }

  function showRetrieval({ result, query, mode, duration }) {
    const detail = byId("detail");
    detail.replaceChildren(
      element("h3", msg("Last search context")),
      element("p", query),
      labelValue(msg("Mode"), mode ? enumLabel(mode) : msg("Unavailable")),
      labelValue(msg("Elapsed"), msg("{seconds}s", { seconds: duration })),
      labelValue(msg("Estimated context tokens"), result.context_tokens),
      labelValue(msg("Search status"), searchStatus(result.diagnostics?.degraded)),
      element("pre", result.context || msg("No matching current evidence."), "source-text"),
    );
    byId("retrieval-views").hidden = state.view !== "retrieve" || !result.trace_id;
    selectRetrievalView("context");
    if (isMemoryCollection() && result.trace_id) {
      detail.append(button(msg("Explain this search"), () => showRecording({ result, query }, "json")));
    }
  }

  function selectRetrievalView(view) {
    for (const control of byId("retrieval-views").children) {
      control.setAttribute("aria-pressed", String(control.dataset.retrieval === view));
    }
  }

  byId("retrieval-views").addEventListener("click", event => {
    const view = event.target.dataset.retrieval;
    const retrieval = state.latestRetrieval;
    if (!view || !retrieval || state.view !== "retrieve") return;
    selectRetrievalView(view);
    clearSourceMessages();
    state.selectedItemKey = null;
    for (const item of byId("item-list").querySelectorAll('[aria-current="true"]')) item.setAttribute("aria-current", "false");
    if (view === "context") {
      state.detailRequest += 1;
      showRetrieval(retrieval);
      return;
    }
    showRecording(retrieval, view);
  });

  async function showRecording(retrieval, view) {
    const detail = byId("detail");
    const owner = state.view;
    // Keep the two representations together only while inspecting this recording.
    const existing = detail.querySelector(".trace-record");
    if (existing) {
      existing.dataset.view = view;
      return;
    }
    const generation = state.generation;
    const requestId = ++state.detailRequest;
    const active = () => currentDetail(generation, owner, requestId);
    const traceId = retrieval.result.trace_id;
    const record = element("section", undefined, "trace-record");
    record.dataset.view = view;
    record.append(element("p", msg("Loading details…")));
    detail.replaceChildren(record);
    try {
      const trace = await json(route(`debug/traces/${encodeURIComponent(traceId)}`), { shouldHandleUnauthorized: active });
      if (!active()) return;
      if (trace.status !== "recorded" || !trace.decisions) {
        const reason = trace.status === "policy_redacted" ? msg("Hidden by current policy")
          : trace.status === "artifacts_expired" ? msg("Trace expired") : msg("Unavailable");
        detail.replaceChildren(labelValue(msg("Recorded status"), reason));
        return;
      }
      record.replaceChildren(
        element("h3", retrieval.query),
        ...(owner === "retrieve" ? [renderTrace(retrieval, trace)] : []),
        element("pre", JSON.stringify(owner === "retrieve" ? trace : trace.decisions, null, 2), "source-text"),
        element("small", msg("Trace {id}", { id: traceId }), "form-note"),
      );
    } catch (error) {
      if (active()) detail.replaceChildren(element("p", errorMessage(error), "form-note"));
    }
  }

  function renderTrace({ result, mode }, { decisions, candidate_previews: previews = {} }) {
    const diagnostic = decisions.diagnostics || result.diagnostics || {};
    const timing = diagnostic.timing_ms || {};
    const budget = decisions.packing?.context_budget || diagnostic.context_budget || {};
    const recorded = decisions.arms || {};
    const itemHint = msg("Ranks facts, insights, conversation passages and Library passages individually.");
    const pageHint = msg("Ranks whole Library pages. The passage shown for each page may also appear in Memories.");
    const retrievalMethods = {
      dense: { label: "Semantic · Memories", hint: itemHint },
      lexical: { label: "Keyword · Memories", hint: itemHint },
      graph: { label: rankingLabels.graph },
      temporal: { label: rankingLabels.temporal },
      resource_page_dense: { label: "Semantic · Library", hint: pageHint },
      resource_page_lexical: { label: "Keyword · Library", hint: pageHint },
    };
    const arms = Object.keys(retrievalMethods).filter(name => Object.hasOwn(recorded, name))
      .map(name => [name, recorded[name]]);
    // An experimental pass can run without adding any new candidates.
    if (recorded.personal_evidence || timing.personal_evidence != null) {
      arms.push(["personal_evidence", recorded.personal_evidence || []]);
    }
    const hits = arms.flatMap(([, ids]) => ids);
    const selected = new Map(result.items.map((item, index) => [item.unit_id, { item, rank: index + 1 }]));
    const fusion = new Map((decisions.fusion || []).map(row => [row.unit_id, row]));
    const reasons = {
      context_or_result_limit: "Context or result limit",
      missing_or_invalid_source_support: "Missing source support",
      missing_or_ineligible_support: "Missing source support",
      complete_group_exceeds_hard_limit: "Context or result limit",
      partial_match_without_local_witness: "Insufficient local evidence",
      insight_not_primary_seed: "Secondary insight",
    };
    const method = name => msg(retrievalMethods[name]?.label || name);
    const score = value => Number(value.toPrecision(5));
    const ms = value => `${Number(value.toFixed(1))} ms`;
    const flow = element("div", undefined, "trace-flow");
    const stats = element("div", undefined, "trace-stats");
    if (mode) stats.append(element("strong", enumLabel(mode)));
    if (timing.total != null) stats.append(element("span", msg("Server time {time}", { time: ms(timing.total) })));
    stats.append(element("span", msg("{count} unique candidates", { count: new Set(hits).size })));
    stats.append(element("strong", searchStatus(diagnostic.degraded), diagnostic.degraded?.length ? "trace-warning" : ""));
    flow.append(stats);
    if (diagnostic.search_config?.personal_evidence_candidates > 0 && !recorded.personal_evidence && timing.personal_evidence == null) {
      flow.append(labelValue("personal_evidence", msg("Not run")));
    }
    const filter = element("input");
    filter.type = "search";
    setAttribute(filter, "placeholder", msg("Find by text or unit ID"));
    setAttribute(filter, "aria-label", msg("Find by text or unit ID"));
    flow.append(filter);

    function stage(parent, title, count, subtitle, expanded = false, hint) {
      const section = element("details");
      section.open = expanded;
      const summary = element("summary");
      if (hint) setAttribute(summary, "title", hint);
      const heading = element("span");
      heading.append(element("strong", title));
      if (subtitle != null) heading.append(element("small", subtitle));
      summary.append(heading, element("strong", count, "trace-count"));
      section.append(summary);
      parent.append(section);
      return section;
    }

    const lists = [];
    function candidates(parent, ids, metric, ranked = true) {
      const list = element("div", undefined, "trace-candidates");
      parent.append(list);
      const rows = ids.map((id, i) => {
        const hit = selected.get(id);
        const text = hit?.item.text || previews[id] || id;
        const row = hit ? button("", event => openItem(hit.item, event.currentTarget), "trace-row") : element("div", undefined, "trace-row");
        row.title = id;
        if (ranked) row.append(element("span", i + 1, "trace-rank"));
        const body = element("span");
        body.append(element("span", text, "trace-preview"));
        const detail = metric?.(id);
        if (detail != null) body.append(element("small", detail));
        const reason = budget.omission_reasons?.[id];
        if (hit) body.append(element("small", msg("Result #{rank}", { rank: hit.rank }), "trace-selected"));
        else if (reason) body.append(element("small", msg(reasons[reason] || reason), "trace-warning"));
        row.append(body);
        list.append(row);
        return { row, search: `${id} ${text}`.toLowerCase() };
      });
      const empty = element("p", msg("No matching items."), "form-note");
      empty.hidden = rows.length > 0;
      list.append(empty);
      lists.push(term => {
        for (const entry of rows) entry.row.hidden = !entry.search.includes(term);
        empty.hidden = rows.some(entry => !entry.row.hidden);
      });
    }

    const search = stage(flow, msg("Retrieval methods"), hits.length, msg("Hits across methods, including duplicates"), true);
    const methods = element("div", undefined, "trace-methods");
    search.append(methods);
    for (const [name, ids] of arms) {
      const duration = timing[name] != null ? ms(timing[name])
        : name === "lexical" && timing.fts != null ? `FTS ${ms(timing.fts)}` : null;
      const lane = stage(methods, method(name), ids.length, duration, true, retrievalMethods[name]?.hint);
      candidates(lane, ids, id => {
        const contribution = fusion.get(id)?.contributions?.find(vote => vote.arm === name);
        return contribution?.score == null ? null : `RRF +${score(contribution.score)}`;
      });
    }
    if (decisions.fusion) {
      const merged = stage(flow, msg("Rank fusion (RRF)"), fusion.size, msg("Combines ranks across methods"));
      candidates(merged, [...fusion.keys()], id => () => {
        const row = fusion.get(id);
        const votes = (row.contributions || []).map(vote => `${translate(method(vote.arm))} #${vote.rank}`);
        return [`RRF ${score(row.score)}`, ...votes].join(" · ");
      });
    }
    if (decisions.rerank_scores) {
      const scores = decisions.rerank_scores;
      const ids = Object.keys(scores).sort((a, b) => scores[b] - scores[a]);
      const rerank = stage(flow, msg("Reranker scores"), ids.length, timing.rerank == null ? null : ms(timing.rerank));
      candidates(rerank, ids, id => score(scores[id]), false);
    }
    // A rejected root can still reach context as support for an Insight.
    const exclusions = new Set([...(budget.omitted_ids || []), ...Object.keys(budget.omission_reasons || {})]);
    const omitted = [...exclusions].filter(id => !selected.has(id));
    if (omitted.length) candidates(stage(flow, msg("Omitted candidates"), omitted.length), omitted, null, false);
    const tokens = budget.limit == null ? result.context_tokens : `${budget.used} / ${budget.limit}`;
    const output = stage(flow, msg("Final results"), result.items.length, msg("{count} context tokens", { count: tokens }));
    candidates(output, result.items.map(item => item.unit_id), null, false);
    filter.addEventListener("input", () => {
      const term = filter.value.trim().toLowerCase();
      for (const apply of lists) apply(term);
    });
    return flow;
  }

  byId("original-search").addEventListener("submit", event => {
    event.preventDefault();
    state.originalQuery = byId("original-query").value.trim();
    loadOriginals(false);
  });
  byId("clear-originals").addEventListener("click", () => {
    byId("original-query").value = "";
    byId("original-query").focus();
    byId("original-search").requestSubmit();
  });
  byId("back-originals").addEventListener("click", () => setView("originals"));
  byId("query").addEventListener("keydown", event => {
    if (isMemoryCollection() && event.key === "Enter" && !event.isComposing) event.preventDefault();
  });
  byId("query").addEventListener("input", () => { if (isMemoryCollection()) renderCollection(); });
  byId("memory-categories").addEventListener("click", event => {
    const control = event.target.closest("[data-category]");
    if (control && control.dataset.category !== state.collectionCategory) {
      setView("memories", "push", { category: control.dataset.category, sourceRole: state.collectionRole });
    }
  });
  byId("memory-source-role").addEventListener("change", event => {
    setView("memories", "push", { category: state.collectionCategory, sourceRole: event.target.value });
  });
  byId("memory-id-filter").addEventListener("submit", event => {
    event.preventDefault();
    const id = byId("memory-id").value.trim();
    // Indexed memories have a memory_ prefix; interaction sources use src_.
    if (id.startsWith("memory_")) {
      setView("memories", "push", { sourceId: "", memoryId: id });
      return;
    }
    setView("memories", "push", {
      category: state.collectionCategory,
      sourceRole: state.collectionRole,
      sourceId: id, refresh: true,
    });
  });
  byId("memory-link-types").addEventListener("click", event => {
    const control = event.target.closest("button:enabled");
    if (!control) return;
    control.setAttribute("aria-pressed", String(control.getAttribute("aria-pressed") !== "true"));
    applyLinkVisibility(byId("item-list"));
  });
  byId("memory-layouts").addEventListener("click", event => {
    const control = event.target.closest("[data-layout-view]");
    if (!control) return;
    state.collectionLayout = control.dataset.layoutView;
    renderCollection();
  });
  function backToList() {
    if (state.view === "resources") closeLibraryDetail();
    else if (isMemoryCollection()) closeCollectionDetail(true);
  }
  byId("close-memory").addEventListener("click", backToList);
  document.querySelector(".detail-panel").addEventListener("keydown", event => {
    if (event.key === "Escape" && !event.defaultPrevented && !event.isComposing) backToList();
  });

  initializeLanguage();
  const sharedPage = document.documentElement.dataset.authMode === "shared_key";
  capabilities().then(({ features, limits, auth_mode }) => {
    if (sharedPage && !auth_mode) throw new Error("CapabilityUnavailable");
    state.libraryImages = limits?.resource?.library_modalities?.includes("image") ?? true;
    const causal = byId("memory-link-types").querySelector('[data-link-kind="causal"]');
    causal.disabled = limits?.index?.enable_causal_graph !== true;
    causal.setAttribute("aria-pressed", String(!causal.disabled));
    if (limits?.index?.enable_causal_graph === false) setAttribute(causal, "title", msg("Causal indexing is disabled."));
    applyLinkVisibility(byId("item-list"));
    const signIn = byId("operator-sign-in");
    if (features?.administrator_memory_settings === true) {
      setText(signIn, msg("Administrator sign-in"));
      setText(byId("switcher-operator"), msg("Administrator sign-in"));
      setText(byId("operator-connection-title"), msg("Administrator sign-in"));
      setText(byId("operator-credential-label"), msg("API credential"));
    }
    signIn.hidden = features?.operator_memory_settings !== true;
    state.authMode = auth_mode;
    if (auth_mode === "shared_key") setText(byId("personal-sign-in"), msg("Back"));
    state.webLogin = auth_mode === "shared_key" && features?.inspector_web_login === true;
    if (state.webLogin) {
      const form = byId("shared-connect-form");
      setText(form.querySelector("label span"), msg("Web access key"));
      setText(form.querySelector(".form-note"), msg("This browser stays signed in for up to 24 hours. Sign out on shared devices."));
    }
    showConnection();
    if (state.webLogin) openWebDirectory();
  }).catch(error => {
    if (!sharedPage) return showConnection();
    showError(error);
    byId("status").after(button(msg("Retry"), () => window.location.reload()));
  });

  byId("connect-form").addEventListener("submit", connect);
  byId("shared-connect-form").addEventListener("submit", event => {
    event.preventDefault();
    const input = byId("shared-credential");
    const credential = input.value;
    input.value = "";
    if (state.webLogin) return openWebDirectory(credential);
    openDirectory({ credential, nextOffset: null });
  });
  byId("new-collection").addEventListener("click", () => {
    closeCollectionSwitcher();
    byId("create-collection-form").reset();
    setText(byId("create-collection-error"), "");
    byId("create-collection-dialog").showModal();
  });
  byId("cancel-create-collection").addEventListener("click", () => byId("create-collection-dialog").close());
  byId("create-collection-dialog").addEventListener("cancel", event => {
    if (byId("create-collection").disabled) event.preventDefault();
  });
  byId("create-collection-form").addEventListener("submit", createCollection);
  byId("load-more-collections").addEventListener("click", () => loadDirectory(state.directory, state.directory.nextOffset, true));
  byId("collection-search").addEventListener("input", () => {
    filterCollections();
    const directory = state.directory;
    if (collectionSearch() && directory && directory.nextOffset !== null) loadDirectory(directory, directory.nextOffset);
  });
  byId("collection-switcher").addEventListener("toggle", event => {
    if (event.newState === "closed" && !event.target.matches(":popover-open")) {
      byId("switch-collection").removeAttribute("aria-expanded");
      returnCollectionPicker();
    }
  });
  byId("collection-switcher").addEventListener("keydown", event => {
    if (event.key === "Escape") {
      event.preventDefault();
      closeCollectionSwitcher();
      byId("switch-collection").focus();
    }
  });
  byId("switch-collection").addEventListener("click", switchCollection);
  byId("lock-collections").addEventListener("click", () => signOut());
  for (const id of ["show-credential", "show-operator-credential"]) {
    byId(id).addEventListener("change", event => setCredentialVisibility(event.target, event.target.checked));
  }
  byId("operator-sign-in").addEventListener("click", () => signOut(true));
  byId("switcher-operator").addEventListener("click", () => signOut(true));
  byId("personal-sign-in").addEventListener("click", () => { showConnection(); status(""); });
  byId("operator-connect-form").addEventListener("submit", connectOperator);
  for (const control of document.querySelectorAll("[data-operator-view]")) {
    control.addEventListener("click", () => setOperatorView(control.dataset.operatorView));
  }
  for (const control of document.querySelectorAll("[data-refresh-operator]")) {
    control.addEventListener("click", loadOperatorMonitoring);
  }
  byId("reload-operator-settings").addEventListener("click", () => loadOperatorSettings());
  byId("operator-settings-form").addEventListener("submit", saveOperatorSettings);
  byId("sign-out").addEventListener("click", () => signOut());
  byId("refresh-list").addEventListener("click", () => loadList(false).catch(showError));
  byId("load-more").addEventListener("click", () => {
    if (state.view === "retrieve" && state.latestRetrieval) {
      const firstNew = state.items.length;
      renderRetrievedList(state.latestRetrieval, state.latestRetrieval.result.items.length);
      byId("item-list").children[firstNew]?.querySelector("button")?.focus();
    } else {
      loadList(true).catch(showError);
    }
  });
  byId("new-resource").addEventListener("click", () => showResourceForm());
  byId("resource-options").addEventListener("click", event => {
    const control = event.target.closest("button");
    if (!control) return;
    byId("resource-options").hidePopover();
    if (control.id === "batch-upload") showArchiveForm();
    else showResourceForm(null, control.dataset.input);
  });
  byId("select-originals").addEventListener("click", () => {
    state.resourceExport = state.resourceExport ? null : { selected: new Set(), busy: false };
    renderResourceExport();
    refreshStaleLibrary().catch(showError);
  });
  byId("select-shown-resources").addEventListener("click", () => {
    state.resourceExport.selected = new Set(state.items.map(item => item.resource_id));
    renderResourceExport();
  });
  byId("export-originals").addEventListener("click", exportResourceOriginals);
  byId("search-form").addEventListener("submit", search);
  byId("reflect-form").addEventListener("submit", reflect);
  const resourceFilters = byId("resource-filters");
  let resourceFilterTimer;
  iconControl(resourceFilters.querySelector("button"), "search", "Apply filters");
  iconControl(byId("clear-resource-filters"), "clear", "Clear filters");
  iconControl(byId("upload-options"), "expand", "Upload options");
  for (const [value, label] of Object.entries(libraryStatuses)) {
    const option = element("option", msg(label));
    option.value = value;
    byId("resource-filter-status").append(option);
  }

  function readResourceFilters() {
    state.resourceLabels = parseLabels(byId("resource-filter-labels").value);
    state.resourceQuery = byId("resource-filter-query").value.trim();
    state.resourceType = byId("resource-filter-type").value;
    state.resourceStatus = byId("resource-filter-status").value;
  }

  function scheduleResourceFilter(event) {
    clearTimeout(resourceFilterTimer);
    if (!event.isComposing) resourceFilterTimer = setTimeout(() => resourceFilters.requestSubmit(), 250);
  }
  resourceFilters.addEventListener("input", event => {
    if (event.target.tagName === "SELECT") resourceFilters.requestSubmit();
    else scheduleResourceFilter(event);
  });
  resourceFilters.addEventListener("compositionstart", () => clearTimeout(resourceFilterTimer));
  resourceFilters.addEventListener("compositionend", scheduleResourceFilter);
  byId("clear-resource-filters").addEventListener("click", () => {
    resourceFilters.reset();
    resourceFilters.requestSubmit();
    byId("resource-filter-query").focus();
  });
  resourceFilters.addEventListener("submit", event => {
    event.preventDefault();
    clearTimeout(resourceFilterTimer);
    state.resourceExport = null;
    renderResourceExport();
    // Filtering replaces the list only. A reader or draft may have opened during the debounce.
    readResourceFilters();
    state.nextAfter = null;
    state.items = [];
    byId("item-list").replaceChildren();
    setText(byId("list-summary"), "");
    byId("load-more").hidden = true;
    loadList(false, false).catch(showError);
  });

  const dropTarget = document.querySelector(".list-panel");
  const dropHint = byId("library-drop");
  dropTarget.addEventListener("dragover", event => {
    if (state.view !== "resources" || !event.dataTransfer.types.includes("Files")) return;
    event.preventDefault();
    dropHint.hidden = false;
  });
  dropTarget.addEventListener("dragleave", event => {
    if (!dropTarget.contains(event.relatedTarget)) dropHint.hidden = true;
  });
  dropTarget.addEventListener("drop", event => {
    if (state.view !== "resources" || !event.dataTransfer.types.includes("Files")) return;
    event.preventDefault();
    dropHint.hidden = true;
    const files = event.dataTransfer.files;
    if (files.length !== 1) return status(msg("Drop one file or a ZIP archive at a time."), true);
    if (!files[0].name.toLowerCase().endsWith(".zip")) {
      showResourceForm(null, "file", files);
      return;
    }
    const panel = byId("resource-batch-upload");
    if (panel.hidden) showArchiveForm();
    const archive = panel.querySelector('input[type="file"]');
    if (archive.disabled) return;
    archive.files = files;
    archive.dispatchEvent(new Event("change", { bubbles: true }));
    archive.focus();
  });
  for (const id of ["entity-search-form", "log-filter-form"]) {
    byId(id).addEventListener("submit", event => {
      event.preventDefault();
      state.detailRequest += 1;
      state.logOffset = 0;
      byId("detail").replaceChildren();
      if (state.view === "entities") disposeEntityGraph();
      loadList(false).catch(showError);
    });
  }
  for (const [id, errorsOnly] of [["log-all", false], ["log-errors", true]]) {
    byId(id).addEventListener("click", () => {
      setLogScope(errorsOnly);
      state.detailRequest += 1;
      state.logOffset = 0;
      byId("detail").replaceChildren();
      if (state.view === "entities") disposeEntityGraph();
      loadList(false).catch(showError);
    });
  }
  byId("close-entity").addEventListener("click", closeEntity);
  byId("entity-drawer").addEventListener("beforetoggle", clearEntityDetails);
  for (const [id, layout] of [["entity-relations", "relationships"], ["entity-list", "list"]]) {
    byId(id).addEventListener("click", () => {
      state.entityLayout = layout;
      for (const [key, value] of [["entity-relations", "relationships"], ["entity-list", "list"]]) byId(key).setAttribute("aria-pressed", String(value === layout));
      setView("entities");
    });
  }
  byId("log-page-size").addEventListener("change", () => { state.logOffset = 0; loadList(false).catch(showError); });
  byId("reset-logs").addEventListener("click", () => {
    byId("log-filter-form").reset(); setLogScope(false); state.logOffset = 0; loadList(false).catch(showError);
  });
  byId("refresh-logs").addEventListener("click", () => loadList(false).catch(showError));
  byId("profile-instruction-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const instruction = byId("profile-instruction").value.trim();
    if (!instruction) {
      status(msg("Enter custom instructions before applying them."), true);
      return;
    }
    refreshProfile({ instruction });
  });
  byId("add-profile").addEventListener("click", () => {
    byId("create-profile-form").reset();
    setText(byId("create-profile-error"), "");
    byId("create-profile-dialog").showModal();
  });
  byId("cancel-create-profile").addEventListener("click", () => byId("create-profile-dialog").close());
  byId("remove-profile").addEventListener("click", removeSavedProfile);
  byId("create-profile-dialog").addEventListener("cancel", event => {
    if (byId("create-saved-profile").disabled) event.preventDefault();
  });
  byId("new-profile-name").addEventListener("input", () => setText(byId("create-profile-error"), ""));
  byId("create-profile-form").addEventListener("submit", event => { event.preventDefault(); createSavedProfile(); });
  byId("load-profile-policy").addEventListener("click", () => profilePolicy());
  byId("profile-policy-settings").addEventListener("toggle", event => {
    if (event.target.open && state.view === "profiles" && !byId("profile-policy-fields").childElementCount) profilePolicy();
  });
  byId("profile-policy-form").addEventListener("submit", event => { event.preventDefault(); profilePolicy(true); });
  byId("profile-policy-scope").addEventListener("change", () => profilePolicy());
  byId("refresh-profile").addEventListener("click", () => refreshProfile());
  byId("refresh-home").addEventListener("click", () => loadHome(true));
  document.addEventListener("visibilitychange", () => {
    if (document.hidden || byId("workspace").hidden) return;
    if (state.view === "home") {
      if (![basicPage, insightPage, statsPath].every(path => fresh(browseCache.get(path)))) loadHome();
    } else if (state.browsePath && !state.resourceExport && !fresh(browseCache.get(state.browsePath))) {
      loadList(false, false, { background: true, navigate: true }).catch(showError);
    }
  });
  byId("profile-use-default").addEventListener("click", () => refreshProfile({ reset_instruction: true }));
  window.addEventListener("popstate", () => {
    const user = userFromURLPath();
    // A previous view can belong to the collection we left before creating another.
    if (state.directory && state.user && byId("connection").hidden && user && user !== state.user) {
      selectCollection(user, state.directory, false);
    } else if (!byId("workspace").hidden) {
      setView(personalViewFromURL(), "replace");
    }
  });
  for (const tab of document.querySelectorAll("[data-collection]")) {
    tab.addEventListener("click", () => setView(tab.dataset.collection));
  }
  for (const tab of document.querySelectorAll("[data-view]")) {
    tab.addEventListener("click", () => setView(tab.dataset.view));
  }
})();
