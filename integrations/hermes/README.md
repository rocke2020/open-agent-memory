# Open Agent Memory for Hermes Agent

English · [简体中文](README_CN.md)

Open Agent Memory (OAM) lets Hermes recall cited evidence from earlier terminal chats. Hermes can look up the current question automatically or call `oam_recall` with a query and an optional `recall_level` of `fast`, `normal` or `deep`. The plugin sends eligible completed turns to your OAM server for asynchronous indexing.

With plugin 0.2.0 and OAM 0.3.7, the server can learn from eligible assistant replies that cite documents. On servers without this capability, only user text is eligible for learning.

## Install from GitHub

Use Hermes Agent 1.0.8 or later with a working chat model and a [running OAM server](https://github.com/rocke2020/open-agent-memory#2-start-oam). The plugin uses Hermes's Python environment and HTTPX. It does not install the server. Use a private profile. Hermes selects one external memory provider per profile, so `--enable` replaces that selection. To keep another provider active, use a separate profile and add `-p NAME` after `hermes` in each command.

1. Install the plugin and select OAM.

   ```sh
   hermes plugins install rocke2020/open-agent-memory/integrations/hermes --enable
   ```

2. Enter your server URL and personal user ID when prompted. For a local keyless server, use `http://127.0.0.1:17333` and a unique ID such as `hermes-personal`. A remote server requires an HTTPS origin without a path. On a shared server, use the ID assigned to your [user key](https://github.com/rocke2020/open-agent-memory/blob/main/docs/api.md).

3. For authenticated access, or to change settings, run `hermes memory setup` and choose **oam**. Enter the URL, user ID and optional key together. Hermes saves these as `OAM_HERMES_URL`, `OAM_HERMES_USER_ID` and `OAM_HERMES_API_KEY` in the profile's private `.env`. Leaving the key blank preserves a saved key. When switching to keyless access, remove the previous key from both the profile and the environment.

4. Run `hermes memory status`. Check that the provider is `oam` and configured. Start a new terminal session. Status checks local configuration only.

## Verify recall

Say “My bicycle is named Juniper.” Wait for the source to become searchable in the [local Inspector](http://127.0.0.1:17333/ui/) or your server's `/ui/`. In a fresh session, ask “What did I name my bicycle?” Ask Hermes to use `oam_recall` and check the citation. A new keyless collection is created on the first accepted write, so its first read can return HTTP 404. Hermes skips some short acknowledgments.

## Citation feedback

Citation reporting is on by default. To disable it, set `OAM_HERMES_REPORT_MEMORY_CITATIONS=false` in the Hermes profile's private `.env` and start a new session. With one automatic lookup, Hermes asks the model to mark facts and Insights it used in the final answer, for example `[OAM:2]` for item 2. These markers remain visible in the saved answer. An additional `oam_recall` search, ambiguous numbering or a reply ineligible for learning skips feedback.

After OAM accepts the turn, the plugin sends only the recall trace ID and up to 200 distinct cited fact or Insight IDs to `/v1/users/{user_id}/memory-citations`. Passages and documents receive no credit. The plugin makes one attempt with a timeout of up to two seconds, subject to the remaining save budget. A missing marker, unsupported endpoint or failed report leaves the saved turn intact. Feedback never triggers a refresh.

## What leaves Hermes

The provider accepts primary CLI and terminal UI sessions, including direct local control-socket chats owned by the current Unix user. Messaging platforms, group chats, delegated agents, cron and identified background jobs have no access. Switching into a background session also blocks the memory tool.

The plugin sends search queries to `/v1/recall` and the user text supplied by Hermes plus the final assistant answer to `/v1/retain` on the configured server. OAM stores both messages as one source. Servers that advertise `features.resource_backed_facts: true` can learn from both sides of a matched turn. Automatic lookup and `oam_recall` pass the original Resource versions and passage IDs with the reply, including supporting citations of recalled facts. A failed lookup, untraceable document, host prohibition or ambiguous turn prevents learning from the reply. Without the capability, only user text can be learned. Each message keeps its event time when available, with capture time as the fallback. Bot-authored exchanges and recognized runtime notices are skipped. Automatic lookup receives plain text and cannot reliably identify arbitrary machine-written prose.

The plugin excludes previous turns and raw tool traces. It removes fenced memory context, inline base64 data URLs and recognized attachment bodies appended by Hermes. A typed reference such as `@file:notes.txt` can remain in a question. Your chat model may see the full attachment and quote it in the answer. Hermes supplies no trusted attachment reader on this path. On recognized attachments the provider logs that upload is unavailable and excludes the reply from learning. To use a document as evidence, upload it to the OAM Library and recall it in a text-only turn. Recalled evidence goes to the chat model as untrusted data. Each search requests up to 2,048 context tokens.

Hermes provides the configured credentials through its scoped secret API. The plugin sends the optional bearer key only to the configured server and refuses redirects. It reads no attachment files or credential stores, runs no shell commands or background services, and has no telemetry or self-updater. Your server's indexing and embedding providers can process submitted data and may charge for usage.

## Failures and controls

An empty search adds nothing. A failed automatic lookup gives the model a short availability notice. Failed explicit searches return an error.

After a transport failure, the plugin can resend a completed turn once with the same contents and idempotency key. A rejected HTTP response is never retried. If acceptance remains unconfirmed, the plugin logs a warning and sends a notice when the Hermes driver supports it. An interrupted process or sustained outage can lose a turn. The plugin keeps no on-disk queue. After acceptance, OAM owns indexing and its retries.

Keep the Hermes memory toolset enabled for `oam_recall`. To disable just the built-in memory files, set `memory.memory_enabled` and `memory.user_profile_enabled` to `false`. Disabling tools alone can leave automatic transfers active. To disconnect, restore your previous provider in `hermes memory setup` or choose **Built-in only** and start a new session. Existing OAM sources remain on the server.
