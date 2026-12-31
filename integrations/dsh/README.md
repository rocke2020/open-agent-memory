# OAM for DeepSeek Harness

[简体中文](https://cdn.jsdelivr.net/npm/@rocke-dong/oam-dsh@latest/README_CN.md)（最新发布版）· 离线阅读已安装版本的手册，请将 DSH 界面语言切换为简体中文。

## Overview

This personal memory plugin uses the OAM HTTP API to recall cited context for human turns and retain the original human text and final visible assistant reply together after completed turns, with their roles and timestamps. Ordinary messages are eligible for learning by default. Reasoning, interrupted prefixes and failed turns are excluded. Use it only in a DSH profile accessible to the owner of the configured OAM user. It excludes subagents. Choose the personal setup below or connect to an existing OAM server.

For a completed human turn with an eligible final reply, OAM retains one tool-role message with the first 20 calls in order, including repeat calls. Each tool name comes from DSH and uses up to 128 ASCII letters, digits, underscores or hyphens. Each line records an attempt and can include shortened arguments, for example `Tool called: shipment_lookup {"tracking_id":"ZX-001"}`. OAM omits recognized credential fields such as `api_key`, `password`, and `authorization` by field name. Values are capped at 120 characters and each line carries up to eight fields and 2 KiB. Secrets embedded in ordinary fields such as `query` may still be captured. Tool results and execution status stay in DSH. The message uses the first captured call’s timestamp and appears before the final reply. If the user sends another message before the turn ends, only calls after that input are included. Scheduled turns and turns without an eligible final reply omit the tool message.

## Install the DSH plugin

Before changing the API key or removing a legacy tenant setting (`OAM_DSH_TENANT_ID` or `tenantId`), pause new conversations. Keep the plugin and server running with the old settings until all queued turns reach the original collection. The new settings use a different queue. Verify the destination collection before switching.

1. In Desktop or Web, open **Plugins** (插件) → **Add plugin** (添加插件) from the main sidebar.
2. Enter `@rocke-dong/oam-dsh@0.3.10` and select **Official npm registry** or **Mainland China mirror** (中国大陆镜像源, `registry.npmmirror.com`) under **Registry** (安装源).
3. Click **Install** (安装), then **Enable now** (立即启用).

**Upgrade from npm.** Open **Plugins**, refresh the list and select the installed OAM plugin. If DSH offers **Update to 0.3.10**, confirm the target version and restart if prompted. Check **Current version** and the enablement switch.

To install an exact version by CLI, stop the Web profile, run `dsh plugin --profile web add --save-exact @rocke-dong/oam-dsh@0.3.10`, then restart the profile. For Desktop, install or repair the bundled CLI from **Manage dsh Command…** in the application menu. Quit Desktop, use that CLI with `--profile desktop`, then reopen the app.

**Local source.** Run `realpath integrations/dsh` from the OAM repository root on the DSH host. Enter the resulting path in **Add plugin** for a first installation. To upgrade from source, replace the package name and version in the CLI command with `"file:$(realpath integrations/dsh)"`.

## Connect to an existing OAM server

Install the plugin as described above, enable it in your private DSH profile, and start your OAM service. For keyless standalone OAM, set the address and user ID in the DSH host's environment file (by default `~/.dsh/.env` on macOS) and leave `OAM_DSH_API_KEY` unset. For DSH Web, use the machine running the Web service. Restart that profile after editing its environment.

```dotenv
OAM_DSH_URL=http://127.0.0.1:17333
OAM_DSH_USER_ID=dsh-personal
```

Use a user ID that fits in one URL path segment and an HTTPS origin or a loopback HTTP origin. For authenticated OAM, including keyed standalone, set `OAM_DSH_API_KEY` to the personal key issued for `OAM_DSH_USER_ID`. Keep the root key out of DSH. The model can call `memory_remove` for explicit user removal requests.

To check recall, open a new chat and ask DSH to use `memory_search` for a fact you previously saved. Look for the expected fact and its source citation in the tool result.

## Scheduled documents

A single scheduled job can save a finished local document to the Library without a job ID or filename rule. The plugin sends the original UTF-8 text to OAM as an Evidence Resource for indexing and summarization. A user-scoped key needs `resource:write`. Scheduling instructions, tool logs and the accompanying completion message stay in DSH.

1. Use DSH’s `present` tool after the last edit to identify the finished documents, especially if you produce several files. The plugin requests this automatically. Each verified document becomes one Resource.
2. Without a verified presentation, a Markdown link to an absolute local document in the final reply can identify the result. The plugin checks for a successful local tool operation on the same file during this turn. A link alone cannot authorize reading a file.
3. When the job neither presents nor links a document, the plugin can use a single newly created document from a successful local `write`. It recognizes `.md`, `.markdown`, `.mdx`, `.txt`, `.rst` and `.adoc`. If several files could be the output, it leaves the choice to the final reply. Jobs that only reply still save that text.

The plugin checks the bytes against the write. For a file created or revised by shell or patch tools, it needs corroborating path and time evidence from the local calls. A shell-only job should present its result or link it explicitly. A presented reference without a matching local operation still allows a linked report or the final reply. If a selected file has changed outside the verified operations, the plugin skips it. It rejects binary files, links, unstable reads and files above 16 MiB. It does not scan the workspace.

For scheduled Markdown files (`.md`, `.markdown`, `.mdx`), the Library title comes from the first level-one heading outside code blocks. If that heading is empty or missing, the plugin uses the filename including its extension. Other file types use the filename. The title stays the same with or without images.

For `.md` and `.markdown` reports, the plugin can send relative images such as `![Chart](figures/chart.png)` with the original in one upload to OAM 0.3.5 or later. The plugin includes referenced images already in the document directory or its subdirectories, including copies with older timestamps. Use a dedicated report folder to keep private images out of reach. The plugin skips absolute paths, parent traversal, remote URLs and file links. The 16 MiB limit applies to the text. The plugin sends up to 20 PNG, JPEG, GIF or WebP files within 100 MiB including the Markdown. The server also checks its configured limits. The Library displays these images inline. Search uses the original Markdown, including alt text. If the server rejects the image upload with HTTP 400, 413, 415 or 422, the plugin logs a warning and retries with the Markdown text and the same idempotency key.

### Interrupted jobs

If an error prevents a final reply, a presented file can be recovered when its bytes still match a successful local `write`. A full rewrite requires a fresh presentation. If the job never presented a document and the model exhausts its rate-limit retries, a single new document with a verified unchanged write can also qualify automatically. This inference can include a draft if it is the only document. Keep scratch work separate and present the final version. Aborted turns, mixed human input and multi-job deliveries are excluded from file capture.

Existing `scheduledOutputFiles` rules with an absolute `path` remain optional for error recovery. A dated path such as `/srv/reports/report-{date}.md` uses the scheduled occurrence in the rule’s `timeZone`. A configured path takes precedence over inference on error.

## Personal setup in DSH Web

These instructions apply to the source build. Use a private DSH profile on a computer you control. Run Docker with Compose on that computer. In the DSH plugin manager, choose the option to install a local directory and select this plugin folder. For this source-only DSH setup, build its local runtime once from the OAM repository root with `docker build --target personal -t ghcr.io/rocke2020/open-agent-memory:0.3.2-personal .`.

1. In DSH, open **Settings → Personal memory**, enter your DeepSeek API key, and select **Connect**. The plugin checks the key and starts OAM. Your data lives in a Docker volume dedicated to this profile.
2. Say “My bicycle is named Juniper.” After the chat turn completes, open **Personal memory** again. OAM normally collects turns for three minutes before indexing. Wait for **Ready to recall**.
3. In a new chat, ask “What did I name my bicycle?” Check that the reply recalls Juniper and cites the earlier conversation.

The default DeepSeek URL is `https://api.deepseek.com`. You can enter a custom URL under **Advanced settings**. The default generation model is `deepseek-flash`. The image includes multilingual E5-small and runs embeddings locally on the CPU. Under **Advanced settings** you can supply a different generation model or an external embedding URL on first setup. For an embedding server that needs a model ID or its own key, enter those there. The DeepSeek key is used for generation only. The DSH chat model is configured by DSH.

## Conversation batching

Since version 0.3.2, the DSH plugin has sent completed turns to compatible OAM servers by default. OAM groups them in a fixed 180-second window from the first accepted turn unless an administrator selects the threshold policy. On OAM 0.2.1, the plugin uses immediate retain by default. To batch on the client, update the `oam-memory` entry in `$DSH_HOME/profiles/<profile>/cordis.patch.yml` and preserve its other values. The example shows the client defaults.

```yaml
- id: oam-memory
  config:
    conversationBatching:
      mode: client
      maxTurns: 30
      idleSeconds: 1800
      maxEstimatedTokens: 100000
```

The first client trigger sends the conversation batch. Idle time starts again with each new completed turn. The private outbox under `DSH_HOME/oam-conversations` saves pending turns and retries interrupted submissions. If DSH is stopped when a batch is due, delivery resumes on startup. Keep the destination and credential stable until pending delivery completes.

For either batching mode, each request has up to three retries, with delays of 5, 10, and 20 seconds after failures. An interrupted attempt counts toward the limit. When the limit is reached without acceptance, delivery for that conversation pauses and the pending data survives restart. The plugin logs recovery guidance and asks the assistant to alert you on the next eligible automatic recall in the same conversation. Each paused batch triggers one such notice per plugin instance. To resume after fixing the delivery error, stop all DSH instances using the matching outbox SQLite file, run `UPDATE windows SET retry_count=0, retry_at=0 WHERE retry_count=4;` on that file, then restart DSH.

Set `mode: server` to require the server conversation endpoint, or `mode: immediate` to send directly to `/v1/retain`. OAM can process accepted server turns while DSH is stopped. Scheduled job observations use their regular capture path.

## Recall and context limits

Automatic recall and `memory_search` calls that omit `recall_level` use `fast`. The plugin supports `fast`, `normal`, and `deep`. OAM 0.3.8 defaults to 8,000 tokens for Fast, 12,000 for Normal and 16,000 for Deep.

The default `maxContextTokens` is 18,000. Automatic recall and explicit search spend up to one second of their existing deadline reading the user’s retrieval settings. When the host limit is smaller, the plugin asks OAM to fit the context to that limit. If settings are unavailable, OAM chooses its usual budget. The plugin always checks the complete `context_tokens` and never cuts a citation.

An empty result adds nothing to the prompt. If recall fails, exceeds the limit or returns text without valid source items, the assistant gets a short unavailability notice. Explicit search returns an error. The assistant’s reply to a turn with a recall or delivery warning is excluded from learning. The plugin escapes `&`, `<` and `>` in recalled text so it cannot close the evidence wrapper.

The plugin removes inline base64 data URLs from queries, new chat captures and tool argument summaries. Captions and Markdown image alt text remain. A data URL alone triggers no lookup or capture. The host transcript and scheduled documents stay intact.

## Memory citation reports

Citation reporting is on by default. To disable it, set `OAM_DSH_REPORT_MEMORY_CITATIONS=false` in the DSH host environment and restart the profile. The boolean plugin option `reportMemoryCitations` takes precedence over the environment. A user key needs both `memory:read` and `memory:append`.

DSH asks the assistant to add a visible marker such as `[OAM:2]` when its final answer uses the fact or Insight labeled `[2]` in automatic recall. Plain numbers, passages and Resources receive no credit. For a completed personal turn eligible for learning, the plugin sends only the recall trace ID and distinct cited unit IDs to `POST /v1/users/{user_id}/memory-citations`. It skips ambiguous turns, repeated recalls and turns with an additional `memory_search`. Reporting runs independently of conversation capture, has a two-second timeout and never triggers a Profile refresh or a retry.

## Verification

Run `npm test` for local HTTP-boundary tests. A live integration requires a separate completed turn, OAM operation readiness, and cited recall in a fresh DSH session; installation or local tests do not prove that path.

## Memory removal

For an explicit user removal request, call `memory_remove` with exactly one `memory_id` or `insight_id`, for example `{"memory_id":"mem_42"}` or `{"insight_id":"ins_7"}`. Resolve the exact ID from dialogue or `memory_search`, which appends each removable item's exact ID alongside its numbered context reference; citation numbers alone are not removal IDs. Clarify ambiguous targets before calling. The tool uses the configured OAM user and is unavailable to subagents. A user-scoped key requires OAM's `source:delete` grant. It sends `DELETE /v1/users/{user_id}/memories/{memory_id}` or `DELETE /v1/users/{user_id}/insights/{insight_id}`. A validated `202` receipt confirms exclusion from serving. The tool confirms only the item type and ID. Storage cleanup runs separately. The plugin keeps the server’s cleanup status and operation ID out of the tool result. Invalid requests, failed requests and invalid receipts surface as tool errors.

Completed turns containing a native `memory_remove` tool call or an invocation of this plugin's removal tool retain the original human text and final visible assistant reply with their roles and timestamps and `learning_eligible: false`, including failed removal attempts. Explicit host `command: true` turns are also ineligible; an explicit user `learning_eligible: false` flag also excludes the whole turn, while an assistant-only flag excludes that reply. Later ordinary turns remain eligible. Tool output is excluded; if no final visible assistant text exists, only the human messages are retained. Candidate and confirmation turns without a removal invocation are not classified by this plugin. It does not infer removal intent from arbitrary natural-language text.

## Document evidence in conversations

When the server advertises `features.resource_backed_facts: true`, the plugin submits the Resource versions and passage IDs used by automatic recall or `memory_search` with the eligible assistant reply. Citations on previously learned facts count too. The server checks each proposed finding against its evidence before learning it. If support is unavailable, a reference is incomplete, or the reply cannot be paired with the original user message, the plugin excludes the reply from learning. The host must flag replies based on documents retrieved through other tools.

On a supporting server, a typed DSH file attachment can also go to the configured user's Library. Only attach documents you authorize that server to store and process. A scoped key needs `resource:write`. The plugin reads the original through DSH, verifies its size and SHA-256, and uploads it independently of reply generation. It accepts UTF-8 TXT, Markdown and HTML, PDF, PNG, JPEG, GIF and WebP files within 100 MiB and server limits. Inline image parts and paths in chat text do not authorize file reads.

Conversation capture waits for upload acceptance, then includes the accepted Resource version. A lost receipt permits one replay with the same key and bytes. A failed upload logs a warning and leaves the reply ineligible. The upload itself can survive an interrupted conversation. Acceptance starts asynchronous indexing and does not guarantee that a fact will be learned.

## npm installation

To install 0.3.10 from npm using the CLI, select your owner-only DSH profile. This example uses `headless`.

```bash
dsh plugin --profile headless add --save-exact @rocke-dong/oam-dsh@0.3.10
```

No npm login is required to install the public package. Supply the OAM environment variables above, then restart or reload that profile. If an earlier local `@rocke2020/oam-dsh` package is installed, remove that package through the same profile's plugin manager before adding the renamed package.
