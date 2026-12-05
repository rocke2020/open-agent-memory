# Open Agent Memory for OpenClaw

[Documentation](../../docs/README.md) · [简体中文](README_CN.md)

## Overview

This plugin connects one OAM user to owner-authorized local WebChat sessions of one selected OpenClaw agent and explicitly approved direct conversations for that agent. `targetAgentId` defaults to `main`; it is separate from OAM's `userId`. OAM must already be running in `api_key` mode with a user-scoped key. The plugin adds fast automatic recall, capture of a completed keyed human turn, and the `memory_search` and `memory_remove` tools.

## Release archive installation

Download the OpenClaw plugin 0.3.1 archive `rocke-dong-oam-openclaw-0.3.1.tgz` and `SHA256SUMS` from the [OAM plugins 0.3.1 release](https://github.com/rocke2020/open-agent-memory/releases/tag/plugins-v0.3.1). Verify the archive in the download directory before installing.

```bash
grep '  rocke-dong-oam-openclaw-0\.3\.1\.tgz$' SHA256SUMS | shasum -a 256 -c &&
openclaw plugins install ./rocke-dong-oam-openclaw-0.3.1.tgz --force --accept-capabilities
```

The install command reports the plugin directory. Use that path to configure your existing OAM user.

```bash
node '<installed-plugin-directory>/setup.mjs' --user-id '<oam-user-id>'
```

Read the setup and admission rules below before starting the Gateway. To remove the package, use `openclaw plugins uninstall oam-openclaw` and restore the previous memory slot.

## npm installation

When 0.3.1 is available on npm, use the version-pinned install command below. Use the installation directory reported by OpenClaw for setup.

```bash
openclaw plugins install npm:@rocke-dong/oam-openclaw@0.3.1 --force --accept-capabilities
node '<installed-plugin-directory>/setup.mjs' --user-id '<oam-user-id>'
```

## ClawHub installation

The OpenClaw community registry publishes this plugin as `@rocke2020/oam-openclaw`. The host plugin ID is `oam-openclaw`, and the npm package name is `@rocke-dong/oam-openclaw`. Check the community package page for its version and security-scan status before installing. For the 0.3.1 package covered here, use the release archive.

```bash
openclaw plugins install clawhub:@rocke2020/oam-openclaw --force --accept-capabilities
node '<installed-plugin-directory>/setup.mjs' --user-id '<oam-user-id>'
```

## Source installation

Start OAM and create a user-scoped key first; see [operations](../../docs/operations.md). From this directory, install the plugin, then run the one-path setup for an existing OAM API:

```bash
npm ci
npm run build
openclaw plugins install . --force --accept-capabilities
npm run setup -- --user-id '<oam-user-id>'
```

The setup prompts for missing values in a terminal. Its defaults are `http://127.0.0.1:17333` and the key environment variable `OAM_USER_API_KEY`; pass `--url` and `--key-env` to override them or all three flags for non-interactive use. Pass `--agent-id <id>` to select an agent other than `main`; omitting it preserves an existing selection or uses the plugin's `main` default. It writes one validated OpenClaw config batch, selecting OAM as the memory plugin, disabling the built-in `memory-core` entry to prevent a competing `memory_search` tool, and enabling owner-authorized local WebChat sessions for the selected agent. It stores a SecretRef, never the credential value. Supply the variable to the Gateway (for example through its private environment file), then run `openclaw gateway restart --safe`. The setup does not start OAM or the Gateway and does not send model requests.

Setup refuses an existing nonempty direct-conversation allowlist rather than silently rebind those chats to another user. To use approved direct conversations, review the user scope and set `plugins.entries.oam-openclaw.config.allowedDirectConversations` manually with an explicit channel, chat ID and sender ID. The script also refuses to override an explicitly disabled conversation hook. Keep a copy of the previous memory slot and `memory-core` enablement for rollback. Check the live Gateway plugin state after startup; offline inspection can register schemas without resolving a SecretRef, but only the running Gateway uses the resolved key.

The local route accepts the selected agent's default WebChat session, Dashboard and Responses sessions, and other owner WebChat session keys. OpenClaw must identify the caller as an owner before exposing either memory tool; automatic recall requires the turn-bound tool grant, and capture rechecks owner admission and the exact completed plain-text user prompt. Incognito, scheduled, internal, subagent, channel-origin, other-agent, and nonowner turns are excluded from this local route. Other channels require an explicitly approved direct-conversation tuple. Keep the Gateway loopback-bound with token authentication for a personal installation, and include a `user` value in each Responses request to create a separate session.

## Conversation batching

See the [conversation batch indexing guide](../../docs/conversation-batch-indexing.md) for both plugin and service setup.

OpenClaw plugin 0.3.1 sends completed turns to compatible OAM servers by default. OAM groups them in a fixed 180-second window from the first accepted turn unless an administrator selects the threshold policy. On OAM 0.2.1, the plugin uses immediate retain by default. To batch on the client, set `plugins.entries.oam-openclaw.config.conversationBatching`. Client mode defaults to 30 completed turns, 30 minutes idle, or 100,000 estimated tokens. Customize those values with `maxTurns`, `idleSeconds`, and `maxEstimatedTokens`.

```bash
openclaw config set plugins.entries.oam-openclaw.config.conversationBatching '{"mode":"client"}' --strict-json
openclaw gateway restart --safe
```

Use `"mode":"server"` to require the server conversation endpoint, or `"mode":"immediate"` to send directly to `/v1/retain`. OAM can process accepted server turns while the Gateway is offline. The Gateway keeps an outbox in its private state directory and resumes delivery on startup with the same destination, OAM user, key, and agent. Conversation batching uses the existing capture authorization and learning eligibility rules.

For either batching mode, each request has up to three retries, with delays of 5, 10, and 20 seconds after failures. An interrupted attempt counts toward the limit. When the limit is reached without acceptance, delivery for that conversation pauses and the pending data survives restart. To resume after fixing the delivery error, stop all Gateways using the matching outbox SQLite file under `oam-openclaw/conversation-batching` in the state directory, run `UPDATE windows SET retry_count=0, retry_at=0 WHERE retry_count=4;` on that file, then restart the Gateway.

## Cron task and action memory

Set `plugins.entries.oam-openclaw.config.captureCronJobs` to `true` to capture the selected agent's recurring routines and observed execution status. This option defaults to disabled and is separate from conversational route admission. It requires a host that dispatches `cron_reconciled` and `cron_changed` with the documented job snapshots; it does not read legacy JSON files or SQLite directly. Your OAM user key needs `memory:append` in addition to its recall permissions.

```bash
openclaw config set plugins.entries.oam-openclaw.config.captureCronJobs true --strict-json
openclaw gateway restart --safe
```

After scheduler startup or reload, the plugin reads existing jobs and learns only enabled, recurring user tasks with an explicit `agentId` matching `targetAgentId`. Gateway heartbeat jobs, disabled startup snapshots, unknown payload types and jobs without a meaningful name or description are skipped before any OAM request. Supported user-task payload types are `agentTurn`, `systemEvent`, `command` and `script`; classification uses the host type, not task-name keywords. Only `cron` and `every` schedules qualify as routine definitions. One-time reminders, process-exit watchers and stream triggers do not become lasting routine memories. Definitions retain the job ID, name, optional human description, cron expression/time zone or interval. Full task prompts, executable payloads, session routes, wake policy, interval anchors, jitter and model/tool settings are excluded. Without a description, only the name and timing are retained; add a task description when its purpose needs more detail.

Explicit live additions, updates and removals preserve the user task's enabled, disabled or removed state as dated historical snapshots. Disabling a task does not discard its explicit state change or an already running task's result. The host supplies no separate removal timestamp, so a removed snapshot records the removal without claiming when it occurred; it does not delete OAM history or control the scheduler. Filtering is prospective and leaves previously stored sources and memories unchanged.

For each recurring job, a host-reported run status (`ok`, `error`, or `skipped`) is retained with the job ID and run time. The ID joins it to the definition and keeps an old run stable when the job is renamed. This reports execution, not downstream delivery. Successful substantive agent reports are retained separately with the assistant role and run timestamp. Empty reports, reports from failed or skipped runs, raw errors, delivery diagnostics and tool output are excluded. One-time tasks are excluded. Reconciliation can observe the most recent run but does not reconstruct every run missed while the plugin was stopped.

Each request has a stable content-derived idempotency key and validates its OAM acceptance receipt. Reconciliation stops when its host snapshot is cancelled. There is no local queue or automatic retry. Capture and skip logs identify the job and outcome without credentials or content. Acceptance does not prove indexing or recall readiness. Enabling capture does not grant cron sessions access to personal recall or removal tools, and it does not delete previously stored reports.

## Recall and context limits

Automatic recall and `memory_search` calls that omit `recall_level` use `fast`. The plugin supports `fast`, `normal`, and `deep`. Deep requires OAM 0.2.1 or another server version with Deep support. OAM 0.3.0 defaults to 8,000 context tokens for Fast, 16,000 for Normal, and 24,000 for Deep.

Set `maxContextTokens` to at least 24,000 to consume complete Deep results at the default service limit when the agent can accommodate them. This host limit defaults to 1,024 and has a maximum of 32,768. The plugin checks the complete returned `context_tokens`, including citations, metadata and originals, against this limit. A response above the host limit is omitted during automatic recall and returned as an error during explicit search. The host limit validates responses after retrieval.

## Response and evidence boundaries

The plugin limits decoded JSON responses to 1,048,576 JavaScript characters while reading the response stream, with a separate byte ceiling of four times that size. Oversized, rejected and cancelled responses close their readers. Recall evidence escapes `&`, `<` and `>` before entering the shared untrusted-memory wrapper used by automatic recall and explicit search. This prevents recalled text from closing that wrapper; it does not make a language model immune to instructions inside evidence.

## Memory removal

For an explicit user removal request, call `memory_remove` with exactly one nonblank `memory_id` or `insight_id`. Resolve the exact ID from dialogue or ordinary search; clarify ambiguous targets before calling. Identity always comes from the plugin configuration. Removal uses `DELETE /v1/users/{user_id}/memories/{memory_id}` or `DELETE /v1/users/{user_id}/insights/{insight_id}` with the user-scoped key and requires OAM's `source:delete` grant. Recall and capture continue to use POST. A validated `202` receipt confirms serving exclusion; the reported cleanup status and operation ID describe separate storage cleanup.

Capture retains the latest completed plain-text user turn with `learning_eligible: false` when it is marked `command: true` or `learning_eligible: false`, is an exact typed request such as `memory_remove(memory_id=mem_42)` or `memory_remove(insight_id="ins_7")`, or contains a removal tool call/result, including a failed removal attempt. The complete user text and timestamp are preserved with the same turn-derived idempotency key; the final visible assistant reply is retained alongside it with its own role and timestamp and the turn’s learning eligibility. An explicit ineligible assistant message or an answer following OAM document evidence is saved with learning disabled. When final visible text or its timestamp is unavailable, capture retains only the user message; tool output is excluded. Ordinary later messages remain eligible. Failed or aborted agent runs still do not capture.

Automatic recall is omitted for a known current control or typed removal request; explicit `memory_search` remains available for resolving an unknown target. Current-message text must match the latest history user message before that message's control metadata affects recall, so an older control turn does not suppress a new ordinary request. Owner admission and exact-prompt checks still apply when local automatic recall is omitted.

The host must supply control/eligibility metadata for removal candidate and confirmation turns without a removal call. The plugin does not infer removal intent from arbitrary natural-language prose. OpenClaw's prompt-hook contract does not guarantee this metadata or a completed-turn callback for commands handled outside the agent loop; verify those paths on the installed host. Local hook/HTTP tests do not prove real-host intent classification, command delivery, or persistence in OAM.

## Verification

Run `npm test` and `npm pack --dry-run` here. Package validation alone does not prove the route is supported: send a real approved direct message or owner-authorized local WebChat request to the selected agent, check an OAM retain receipt and source readiness, then start a fresh session and confirm cited context reaches the model. In immediate capture mode, a Gateway crash before OAM accepts a retain request can lose that capture.
