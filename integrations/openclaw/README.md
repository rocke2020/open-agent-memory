# Open Agent Memory for OpenClaw

[简体中文](https://cdn.jsdelivr.net/npm/@rocke-dong/oam-openclaw@latest/README_CN.md)（最新发布版）· 仅在 OpenClaw 控制台中打开[离线手册](oam-openclaw-zh.md)。

## Overview

This plugin connects one OAM user to owner-authorized local WebChat sessions of one selected OpenClaw agent and explicitly approved direct conversations for that agent. `targetAgentId` defaults to `main` and is separate from OAM's `userId`. Start your OAM service before installing the plugin. For keyless standalone OAM, supply the OAM URL and a user ID. For authenticated OAM, including keyed standalone, use the personal key issued for that OAM user. Keep the root key out of the Gateway. The plugin adds fast automatic recall, capture of a completed keyed human turn, and the `memory_search` and `memory_remove` tools.

## Install or upgrade the OpenClaw plugin

Before changing the API key or removing a legacy tenant setting (`plugins.entries.oam-openclaw.config.tenantId`), pause new conversations. Keep the plugin and server running with the old settings until all queued turns reach the original collection. The new settings use a different queue. Verify the destination collection before switching.

For a first installation from a registry, choose one command below. Review the plugin and its declared tools, including `memory_present_file`, before accepting capabilities.

```bash
openclaw plugins install clawhub:@rocke2020/oam-openclaw@0.3.10 --force --accept-capabilities
```

```bash
openclaw plugins install npm:@rocke-dong/oam-openclaw@0.3.10 --force --accept-capabilities
```

**Upgrading a pinned ClawHub install?** `openclaw plugins update oam-openclaw` keeps an exact version pin. Replace it explicitly and preserve the current activation settings.

```bash
openclaw plugins install clawhub:@rocke2020/oam-openclaw@0.3.10 --force --no-enable --accept-capabilities
```

For an existing npm install, append `--no-enable` to the npm command above. If your settings are unchanged, skip setup. Check that the running Gateway shows version 0.3.10 under **Plugins → Installed**, then test `memory_search` with a known fact and check its citation.

You can also open **Plugins** in the dashboard (by default, [http://127.0.0.1:18789/plugins](http://127.0.0.1:18789/plugins)), search for `open-agent-memory`, and install **Open Agent Memory** by **@rocke2020**. A green dot on the card means the plugin is enabled.

For first setup, replace the placeholders with the installed directory reported by OpenClaw and your OAM user ID. This example connects to keyless OAM at `http://127.0.0.1:17333`. For authenticated OAM, add `--key-env OAM_USER_API_KEY` to the setup command and supply the key to the Gateway through that variable.

```bash
node '<installed-plugin-directory>/setup.mjs' --user-id '<oam-user-id>'
openclaw gateway restart --safe
```

See [setup and session admission](#source-installation) for other flags and how to switch an existing installation to standalone mode. Check that **Open Agent Memory** appears under **Installed**.

## Source installation

Start OAM first. From this directory, install the local 0.3.10 plugin and configure your OAM address and user ID. The example connects to standalone OAM without a bearer key.

```bash
npm ci
npm run build
openclaw plugins install . --force --accept-capabilities
npm run setup -- --user-id '<oam-user-id>'
```

Setup defaults to `http://127.0.0.1:17333`. Pass `--url` for another address. For an authenticated deployment, pass `--key-env OAM_USER_API_KEY` and supply that user’s personal key to the Gateway through this variable. Rerunning setup without `--key-env` preserves the configured key or SecretRef. If you switch an existing OpenClaw profile to a keyless deployment, remove its `plugins.entries.oam-openclaw.config.apiKey` setting to stop sending that credential. Pass `--agent-id <id>` to select an agent other than `main`; omitting it preserves an existing selection or uses the plugin's `main` default. It writes one validated OpenClaw config batch, selecting OAM as the memory plugin, disabling the built-in `memory-core` entry to prevent a competing `memory_search` tool, and enabling owner-authorized local WebChat sessions for the selected agent. When a key is configured, setup stores its SecretRef. Apply the updated configuration with `openclaw gateway restart --safe`. The setup does not start OAM or the Gateway and does not send model requests.

Setup refuses an existing nonempty direct-conversation allowlist rather than silently rebind those chats to another user. To use approved direct conversations, review the user scope and set `plugins.entries.oam-openclaw.config.allowedDirectConversations` manually with an explicit channel, chat ID and sender ID. The script also refuses to override an explicitly disabled conversation hook. Keep a copy of the previous memory slot and `memory-core` enablement for rollback. Check the live Gateway plugin state after startup; offline inspection can register schemas without resolving a SecretRef, but only the running Gateway uses the resolved key.

For keyless standalone OAM, omit `--key-env` on first setup. Use a user ID that fits in one URL path segment.

The local route accepts the selected agent's default WebChat session, Dashboard and Responses sessions, and other owner WebChat session keys. OpenClaw must identify the caller as an owner before exposing either memory tool; automatic recall requires the turn-bound tool grant, and capture rechecks owner admission and the exact completed plain-text user prompt. Incognito, scheduled, internal, subagent, channel-origin, other-agent, and nonowner turns are excluded from this local route. Other channels require an explicitly approved direct-conversation tuple. Keep the Gateway loopback-bound with token authentication for a personal installation, and include a `user` value in each Responses request to create a separate session.

## Conversation batching

Since version 0.3.2, the OpenClaw plugin has sent completed turns to compatible OAM servers by default. OAM groups them in a fixed 180-second window from the first accepted turn unless an administrator selects the threshold policy. On OAM 0.2.1, the plugin uses immediate retain by default. To batch on the client, set `plugins.entries.oam-openclaw.config.conversationBatching`. Client mode defaults to 30 completed turns, 30 minutes idle, or 100,000 estimated tokens. Customize those values with `maxTurns`, `idleSeconds`, and `maxEstimatedTokens`.

```bash
openclaw config set plugins.entries.oam-openclaw.config.conversationBatching '{"mode":"client"}' --strict-json
openclaw gateway restart --safe
```

Use `"mode":"server"` to require the server conversation endpoint, or `"mode":"immediate"` to send directly to `/v1/retain`. OAM can process accepted server turns while the Gateway is offline. The Gateway keeps an outbox in its private state directory and resumes delivery on startup with the same destination, OAM user, key, and agent. Conversation batching uses the existing capture authorization and learning eligibility rules.

For either batching mode, each request has up to three retries, with delays of 5, 10, and 20 seconds after failures. An interrupted attempt counts toward the limit. When the limit is reached without acceptance, delivery for that conversation pauses and the pending data survives restart. The plugin logs recovery guidance and asks the assistant to alert you on the next eligible automatic recall in the same conversation. Each paused batch triggers one such notice per plugin instance. To resume after fixing the delivery error, stop all Gateways using the matching outbox SQLite file under `oam-openclaw/conversation-batching` in the state directory, run `UPDATE windows SET retry_count=0, retry_at=0 WHERE retry_count=4;` on that file, then restart the Gateway.

## Scheduled output Evidence Resources

Set `plugins.entries.oam-openclaw.config.captureCronJobs` to `true` to save the selected agent's completed recurring generated stories, news and other final text as Evidence Resources. Capture is disabled by default and separate from conversational admission. When using a user-scoped OAM key, it needs `resource:write`.

```bash
openclaw config set plugins.entries.oam-openclaw.config.captureCronJobs true
openclaw gateway restart
```

The setup command enables conversation access for the plugin. With that access, the plugin matches the complete final reply from `agent_end` to the `cron_changed` outcome for the same isolated recurring run. A completed reply still qualifies if required channel delivery fails.

With plugin 0.3.10, successful runs can save the full document in the Library even when the final reply is just a receipt. No per-job paths are needed. For a non-sandboxed agent, the plugin checks local files saved by OpenClaw’s built-in `write` during that agent run. It accepts absolute and workspace-relative paths and selects documents in this order.

1. Files explicitly marked with `memory_present_file`.
2. Confirmed document writes linked in the final reply using local Markdown links.
3. A single confirmed document created in this run when there are no local document links. The supported extensions for automatic selection are `.md`, `.markdown`, `.mdx`, `.txt`, `.rst` and `.adoc`.

The plugin saves each selected file with its write time only if the bytes still match the recorded SHA-256 fingerprint. It skips missing or changed files and leaves the receipt in OpenClaw. If no file is selected, it saves the final reply. The plugin never scans directories or selects a document from shell commands. If a job also writes drafts, mark the deliverables explicitly to distinguish them.

For scheduled Markdown files (`.md`, `.markdown`, `.mdx`), the Library title comes from the first level-one heading outside code blocks. If that heading is empty or missing, the plugin uses the filename including its extension. Other file types use the filename. The title stays the same with or without images.

For a selected `.md` or `.markdown` document, OAM 0.3.5 and later can display relative images such as `![Chart](figures/chart.png)` inline in the Library. The plugin includes referenced images already in the document directory or its subdirectories, including copies with older timestamps. Use a dedicated report folder to keep private images out of reach. The plugin skips absolute paths, parent traversal, remote URLs and file links. It sends the original and up to 20 PNG, JPEG, GIF or WebP files together, up to 100 MiB including the text. Server limits also apply. If no image qualifies, the document is still saved as text. If the server rejects the image upload with HTTP 400, 413, 415 or 422, the plugin logs a warning and retries with the Markdown text and the same idempotency key.

To mark a file, request `write` followed by `memory_present_file` with the same absolute path, either in one tool batch or in successive steps. A rewrite needs a new marker. If the host reports an agent error before the final reply or a scheduler timeout with the execution phase, only successfully written, marked files can be recovered.

Skipped or cancelled jobs, silent replies and failures without a conclusive host outcome are excluded. Prompts, execution logs, bounded scheduler summaries and error messages stay in OpenClaw. Evidence Resources do not feed Learned Memory or Profiles.

The host must expose both hooks and matching isolated session identities. Automatic document selection also requires write results and the agent workspace, as verified with OpenClaw 2026.12.10. The plugin skips shared or unidentifiable sessions. Unpaired observations expire after ten idle minutes. A marked file can remain eligible through a longer running job. The plugin tracks up to 128 sessions and clears them on shutdown. Startup reconciliation cannot recover missed content. Scheduled uploads use stable idempotency keys. There is no durable queue or retry after a network failure. Acceptance does not establish recall readiness. Capture grants no personal recall or removal access and leaves previously stored data unchanged.

## Recall and context limits

Automatic recall and `memory_search` calls that omit `recall_level` use `fast`. The plugin supports `fast`, `normal`, and `deep`. OAM 0.3.8 defaults to 8,000 tokens for Fast, 12,000 for Normal and 16,000 for Deep.

The host limit defaults to 1,024 and has a maximum of 32,768. If the host has room for full Deep results, run `openclaw config set plugins.entries.oam-openclaw.config.maxContextTokens 16000 --strict-json`. Automatic recall and explicit search spend up to one second of their existing deadline reading the user’s retrieval settings. When the host limit is smaller, the plugin asks OAM to fit the context to that limit. If settings are unavailable, OAM chooses its usual budget. The plugin always checks the complete `context_tokens` and never cuts a citation.

An empty result adds nothing to the prompt. If recall fails, exceeds the limit or returns text without valid source items, the assistant gets a short unavailability notice. Explicit search returns an error. The assistant’s reply to a turn with a recall or delivery warning is excluded from learning. OpenClaw must supply a run ID for the plugin to track this exclusion and show the notice.

The plugin removes inline base64 data URLs from queries, new chat captures and tool argument summaries. Captions and Markdown image alt text remain. A data URL alone triggers no lookup or capture. The host transcript and scheduled documents stay intact.

## Optional memory citation reports

To try citation feedback on a server that supports it, set `plugins.entries.oam-openclaw.config.reportMemoryCitations` to `true`. It defaults to `false`. A user key needs both `memory:read` and `memory:append`. The plugin asks the assistant to use a visible marker such as `[OAM:2]` when the final answer relies on the fact or Insight labeled `[2]` in automatic recall. Plain `[2]`, source labels, passages and Resources receive no credit.

For a successful authorized turn with one unambiguous automatic recall, the plugin sends the trace ID and distinct cited unit IDs to `POST /v1/users/{user_id}/memory-citations`. It skips repeated prompt builds and turns with an additional `memory_search`. Reporting runs independently of normal conversation capture and has no retry queue. A report neither refreshes the Profile nor adds it to a prompt.

## Response and evidence boundaries

The plugin limits decoded JSON responses to 1,048,576 JavaScript characters while reading the response stream, with a separate byte ceiling of four times that size. Oversized, rejected and cancelled responses close their readers. Recall evidence escapes `&`, `<` and `>` before entering the shared untrusted-memory wrapper used by automatic recall and explicit search. This prevents recalled text from closing that wrapper; it does not make a language model immune to instructions inside evidence.

## Memory removal

For an explicit user removal request, call `memory_remove` with exactly one nonblank `memory_id` or `insight_id`. Resolve the exact ID from dialogue or ordinary search; clarify ambiguous targets before calling. Identity always comes from the plugin configuration. Removal uses `DELETE /v1/users/{user_id}/memories/{memory_id}` or `DELETE /v1/users/{user_id}/insights/{insight_id}` for the configured user. A user-scoped key requires OAM's `source:delete` grant. Recall and capture continue to use POST. A validated `202` receipt confirms serving exclusion. The tool confirms only the item type and ID. Storage cleanup runs separately. The plugin keeps the server’s cleanup status and operation ID out of the tool result.

When the final reply is eligible for learning, the plugin matches calls to host results by ID and tool name. It inserts one tool-role message before the reply, with a line per attempt for the first 20 matched calls in order, including repeats. For example, `Tool called: shipment_lookup {"tracking_id":"P42"}` identifies what was checked. For dispatched calls, the matching host result identifies the target and the nested call arguments supply its inputs. Each line can include up to eight ordinary fields, with up to 120 characters per value and 2 KiB per line. The plugin omits recognized credential fields such as `api_key` and `password`, including nested fields. Secrets embedded in free text or URLs can still be retained. Tool output and execution status stay in OpenClaw. If the optional record exceeds an ingest limit, capture prioritizes the original messages.

Capture retains the latest completed plain-text user turn with `learning_eligible: false` when it is marked `command: true` or `learning_eligible: false`, is an exact typed request such as `memory_remove(memory_id=mem_42)` or `memory_remove(insight_id="ins_7")`, or contains a removal tool call/result, including a failed removal attempt. The complete user text and timestamp are preserved with the same turn-derived idempotency key; the final visible assistant reply is retained alongside it with its own role and timestamp and the turn’s learning eligibility. The plugin always respects a host prohibition on learning from a reply. When final visible text or its timestamp is unavailable, capture retains only the user message; tool output is excluded. Ordinary later messages remain eligible. Failed or aborted agent runs still do not capture.

Automatic recall is omitted for a known current control or typed removal request; explicit `memory_search` remains available for resolving an unknown target. Current-message text must match the latest history user message before that message's control metadata affects recall, so an older control turn does not suppress a new ordinary request. Owner admission and exact-prompt checks still apply when local automatic recall is omitted.

The host must supply control/eligibility metadata for removal candidate and confirmation turns without a removal call. The plugin does not infer removal intent from arbitrary natural-language prose. OpenClaw's prompt-hook contract does not guarantee this metadata or a completed-turn callback for commands handled outside the agent loop; verify those paths on the installed host. Local hook/HTTP tests do not prove real-host intent classification, command delivery, or persistence in OAM.

## Document evidence in conversations

On servers advertising `features.resource_backed_facts: true`, the plugin sends Resource versions and passage IDs from automatic recall and `memory_search` alongside the eligible reply. This includes citations on previously learned facts. The server checks each proposed finding against its evidence. When support is unknown, a document cannot be traced to the turn, or a search fails, the plugin excludes the reply from learning.

An approved direct conversation can also upload original files to the configured user's Library. Only send documents you authorize that server to store and process. A scoped key needs `resource:write`. The inbound event and final user message must agree on the account, channel, conversation, sender and message ID. The plugin uses OpenClaw’s media reader for files in the inbound media directory. WebChat, quoted media, remote URLs, chat paths and MIME hints alone cannot authorize an upload.

Capture requires a text prompt and a completed reply. The plugin accepts UTF-8 TXT, Markdown and HTML, PDF, PNG, JPEG, GIF and WebP files within 100 MiB and host and server limits. It waits for upload acceptance and retries a lost receipt once with the same key and bytes. On failure it logs a warning and excludes the reply from learning. Indexing and fact verification proceed asynchronously after acceptance.

## Verification

Run `npm test` and `npm pack --dry-run` here. Package validation alone does not prove the route is supported: send a real approved direct message or owner-authorized local WebChat request to the selected agent, check an OAM retain receipt and source readiness, then start a fresh session and confirm cited context reaches the model. In immediate capture mode, a Gateway crash before OAM accepts a retain request can lose that capture.
