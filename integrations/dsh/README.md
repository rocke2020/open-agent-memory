# OAM for DeepSeek Harness

[Documentation](../../docs/README.md) · [简体中文](README_CN.md)

## Overview

This personal memory plugin uses the OAM HTTP API to recall cited context for human turns and retain human text after completed turns. Use it only in a DSH profile accessible to the owner of the configured OAM user. It excludes subagents. OAM must already be running and processing operations.

When the DSH schedule service is available, the plugin observes named recurring jobs and retains concise definitions, changes, removals, and the latest acknowledged delivery. It excludes prompts, generated output and one-time tasks. A delivery means the scheduler persisted a message to the session; it does not prove the job completed. The profile is the ownership boundary because the catalog has no owner or maintenance classification. A private file under `DSH_HOME` (default `~/.dsh`) preserves each job's current definition observation and timestamp so unchanged snapshots reuse their idempotency key after restart. The catalog exposes only the latest receipt; intermediate deliveries missed while stopped are not recovered. Failed captures are logged, not queued.

Set `OAM_DSH_URL`, `OAM_DSH_USER_ID` and `OAM_DSH_API_KEY` in the DSH process environment. Use an HTTPS origin or a loopback HTTP origin and a user-scoped key. Install this package in the desired DSH profile using the host's plugin manager and restart or reload that profile. The model can use `memory_remove` for explicit user removal requests.

## Conversation batching

In the current source version, DSH sends completed turns to compatible OAM servers by default. OAM groups them in a fixed 180-second window from the first accepted turn unless an administrator selects the threshold policy. Older servers receive immediate retain requests. To batch on the client, update the `oam-memory` entry in `$DSH_HOME/profiles/<profile>/cordis.patch.yml` and preserve its other values. The example shows the client defaults.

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

For either batching mode, each request has up to three retries, with delays of 5, 10, and 20 seconds after failures. An interrupted attempt counts toward the limit. When the limit is reached without acceptance, delivery for that conversation pauses and the pending data survives restart. To resume after fixing the delivery error, stop all DSH instances using the matching outbox SQLite file, run `UPDATE windows SET retry_count=0, retry_at=0 WHERE retry_count=4;` on that file, then restart DSH.

Set `mode: server` to require the server conversation endpoint, or `mode: immediate` to send directly to `/v1/retain`. OAM can process accepted server turns while DSH is stopped. Scheduled job observations use their regular capture path.

## Recall and context limits

Automatic recall selects `fast`. When a call to `memory_search` omits `recall_level`, plugin 0.0.3 sends `fast` and the npm package 0.0.2 sends `normal`. Plugin 0.0.3 accepts `fast`, `normal`, and `deep`. Deep requires OAM 0.2.1 or another server version with Deep support. OAM 0.2.1 presets Fast, Normal and Deep default to 8,000, 16,000 and 24,000 context tokens respectively.

Set `maxContextTokens` to at least 24,000 to consume complete Deep responses at the default service limit when the host can accommodate them. The server's complete context must fit the plugin's `maxContextTokens` configuration (default 18,000). Oversized automatic recall results are omitted with a warning, and explicit searches return an error. The plugin never truncates a returned context.

## Verification

Run `npm test` for local HTTP-boundary tests. A live integration requires a separate completed turn, OAM operation readiness, and cited recall in a fresh DSH session; installation or local tests do not prove that path.

## Memory removal

For an explicit user removal request, call `memory_remove` with exactly one `memory_id` or `insight_id`, for example `{"memory_id":"mem_42"}` or `{"insight_id":"ins_7"}`. Resolve the exact ID from dialogue or `memory_search`, which appends each removable item's exact ID alongside its numbered context reference; citation numbers alone are not removal IDs. Clarify ambiguous targets before calling. The tool always uses the configured user and user-scoped key, requires OAM's `source:delete` grant, and is unavailable to subagents. It sends `DELETE /v1/users/{user_id}/memories/{memory_id}` or `DELETE /v1/users/{user_id}/insights/{insight_id}`. A validated `202` receipt confirms exclusion from serving; the reported cleanup status and operation ID describe separate storage cleanup. Invalid requests, failed requests and invalid receipts surface as tool errors.

Completed turns containing a native `memory_remove` tool call or an invocation of this plugin's removal tool retain the original human text and timestamp with `learning_eligible: false`, including failed attempts. Assistant and tool output remain outside capture; later ordinary turns remain eligible. Candidate and confirmation turns without a removal invocation are not classified by this plugin. It does not infer removal intent from arbitrary natural-language text.

## Release archive installation

Install DSH plugin 0.0.3 from the [OAM v0.2.1 release](https://github.com/rocke2020/open-agent-memory/releases/tag/v0.2.1) to use Fast, Normal, and Deep with OAM 0.2.1. Download `rocke-dong-oam-dsh-0.0.3.tgz` and `SHA256SUMS` from that release. In the download directory, verify the archive before installing. DSH may need network access for its own profile dependencies.

```bash
grep '  rocke-dong-oam-dsh-0\.0\.3\.tgz$' SHA256SUMS | shasum -a 256 -c &&
dsh plugin --profile headless add /absolute/path/rocke-dong-oam-dsh-0.0.3.tgz
```

Select the owner-only profile you intend to use, supply the three environment variables above to that DSH process, and restart the profile. Keep the archive available because the profile's package manager may reference its local path. Use `dsh plugin --profile headless remove @rocke-dong/oam-dsh` to remove it. The package contains the plugin entrypoint and profile patch. Provide a separate running OAM service.

## npm installation

The public npm package remains at 0.0.2 with Fast and Normal support and exact memory and Insight removal. It uses Normal when an explicit search omits the mode. Install it in the owner-only DSH profile.

```bash
dsh plugin --profile headless add @rocke-dong/oam-dsh@0.0.2
```

No npm login is required to install the public package. Supply the OAM environment variables above, then restart or reload that profile. If an earlier local `@rocke2020/oam-dsh` package is installed, remove that package through the same profile's plugin manager before adding the renamed package.
