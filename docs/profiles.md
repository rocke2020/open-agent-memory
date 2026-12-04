# Personal and custom Profiles

[Documentation](README.md) · [简体中文](zh/profiles.md)

## Overview

OAM stores a default personal Profile and optional named saved Profiles per user. It can be refreshed explicitly or through inherited automatic-refresh settings. A separate API generates a custom view, such as a work profile, and returns it without saving its instruction or generated content. Ordinary recall remains non-generative and separate from both Profile APIs.

## 1. Stored personal Profile

`GET /v1/users/{user_id}/profile` reads the stored supported document without generating. `POST /v1/users/{user_id}/profile/refresh` accepts the existing optional instruction and `mode` (`incremental`, the default, or `full`). An unchanged incremental request returns `200` with zero generation calls; accepted work returns `202` with an operation ID. Follow that operation and read the Profile after successful publication.

Profile reads include `refresh_operation` when a refresh has been recorded. It gives the operation ID and stored status, with the error and validation detail when available. The Inspector tracks pending refreshes while the Profile is open and shows the result.

Each user owns a built-in Profile with ID `user` and can register additional saved Profiles with distinct IDs and their own instructions. All Profiles use the same eligible user evidence; each Profile can draw only on its user's evidence. The singular `/profile` and `/profile/refresh` routes continue to address the saved `user` Profile. Transient `/profile/generate` remains separate and saves no Profile.

Without a custom instruction, a saved Profile summarizes the user's durable context. With an instruction, the worker uses its full text to rank evidence and uses the [focused generation prompt](../src/oam/profiles/reflect-prompt.txt) to follow the requested topic and format. References list the evidence selected to support the response.

| HTTP route under `/v1/users/{user_id}` | Purpose |
| --- | --- |
| `POST /profiles` | Register a saved Profile by `name` and optional `instruction`, or supply an explicit `profile_id` |
| `GET /profiles` | List this user's saved Profiles with their IDs and any explicit names |
| `GET /profiles/{profile_id}` | Read one saved Profile without generation |
| `DELETE /profiles/{profile_id}` | Remove a named Profile and its saved revisions |
| `POST /profiles/{profile_id}/refresh` | Refresh that Profile, with the existing explicit refresh behavior |
| `GET /profile/policy` | Read user-level policy and effective settings |
| `PATCH /profile/policy` | Partially update user-level overrides |
| `GET /profiles/{profile_id}/policy` | Read effective settings, explicit overrides and that Profile's status |
| `PATCH /profiles/{profile_id}/policy` | Partially update Profile-level overrides |

A name can contain 1–128 Unicode characters. OAM trims surrounding whitespace and assigns a stable `profile_id` when you register by name. Names are case-sensitive and unique within a user, including canonically equivalent spellings and IDs used as labels by existing Profiles. A duplicate returns `409 ProfileAlreadyExists`. Use the ID returned by registration for subsequent reads, refreshes and policy changes.

In the Inspector, select a named Profile under **User Profile**, click **Remove Profile**, and confirm. Removal cancels any active refresh, clears the Profile's schedule and saved revisions, and withdraws retained exports that may contain it. The source evidence and built-in Default Profile remain available. The API requires `source:delete` and `memory:append` and returns `204` for removal or a repeated request. To try a named Profile refresh again, call its `/refresh` route.

Automatic settings inherit from global `profile` configuration to user-level overrides to Profile-level overrides. Global ordinary mode is `profile.refresh_mode`, default `incremental`; the policy API uses `mode`. The packaged defaults enable settled-indexing refresh with `refresh_after_consolidation: true`, `refresh_mode: incremental` and `min_refresh_interval_seconds: 86400` (24 hours). User and Profile policies inherit these settings unless explicitly overridden. Both cron schedules default to `null`. Policy responses include effective `policy` and explicit `overrides`, plus applicable refresh status. Reading requires `memory:read`; updates require read and append authority.

PATCH fields omitted from the request retain their explicit values; `null` clears an override and resumes inheritance. `false` and `0` are explicit values. An empty cron string disables an inherited schedule. Ordinary `refresh_cron` and `refresh_after_consolidation` are mutually exclusive: activating one at a narrower level takes precedence over the inherited alternative. The independent `full_refresh_cron` may accompany either ordinary trigger.

The packaged configuration refreshes changed, ready inputs incrementally, with a minimum 24-hour automatic interval for inheriting Profiles:

```yaml
profile:
  refresh_mode: incremental
  refresh_after_consolidation: true
  refresh_cron: null
  full_refresh_cron: null
  min_refresh_interval_seconds: 86400
```

To disable the default consolidation trigger for a user or one Profile, PATCH the corresponding policy with `{"refresh_after_consolidation":false}`. Set `min_refresh_interval_seconds` to `0` only to remove the automatic interval; this does not disable an enabled trigger. Explicit refresh bypasses the automatic interval.

Register a saved technology news Profile with `POST /profiles` and `{"name":"科技新闻小结","instruction":"Summarize recent technology news from memory."}`. To use a daily UTC schedule, PATCH `/profiles/{profile_id}/policy` with `{"refresh_cron":"0 3 * * *"}` using the returned ID. To restore inheritance, PATCH that field to `null`.

The full schedule uses the last successful full publication rather than the last incremental refresh. It skips when no refresh has occurred since the last full rebuild. When both schedules are due, one full refresh covers both. A first full schedule may rebuild an existing Profile whose historical full clock is unknown.

The worker polls at `profile.schedule_poll_seconds` (30 seconds by default), discovering at most `profile.schedule_batch_size` Profiles per batch (100 by default). Discovery includes users without prior policy or Profile state and advances fairly through bounded batches, skipping paused Profiles and inactive users. Creating a first Profile requires eligible memory or Profile Data. A schedule is an eligibility time, not a completion deadline. Active explicit work is never cancelled by a timer. `pending_mode` is informational: admission recomputes due work from current effective policy and current inputs, so old pending state cannot override a changed or disabled policy.

The automatic interval uses the most recent admission or successful publication. Explicit refresh bypasses it. A terminal Profile failure pauses automatic refresh; a successful explicit refresh resumes it. Configuration changes do not clear this pause or an unresolved provider outcome. Pending/failed prerequisite inputs remain visible and prevent automatic generation until ready; explicit Create/Refresh retains its bounded prerequisite recovery behavior. A failed refresh preserves prior content while its support remains eligible. Disabling the Profile feature stops automatic scanning and rejects Profile API actions.

## 2. Custom generation without persistence

`POST /v1/users/{user_id}/profile/generate` requires `memory:read` and a nonblank `instruction` of at most 4,000 characters. It returns a synchronous `200` response with `Cache-Control: no-store`.

```json
{"instruction":"Summarize the user's professional background, work preferences, and current projects."}
```

The response contains `content`, `references`, `selection_coverage` (`selected`, `unexamined`, `budget_omitted`), `usage`, `embedding_usage`, and `generation_calls`. Generation usage includes reported reasoning tokens as a subset of output tokens; embedding usage is separate. Missing provider usage remains unknown. The existing model adapter validates completion termination but does not expose a finish-reason field in this response.

The full instruction selects eligible L1 facts and L2 Insights directly, with exact Profile Data available as grounded input. The answer focuses on the requested topic, cites relevant evidence, and identifies limits when the evidence only partly answers the request. Evidence Resources remain outside generation. References identify supporting facts, Insights and exact Profile Data. Any numeric inline citation markers must match the returned references. Custom JSON presentation may use the separate reference list without inline markers. Coverage counts eligible L1/L2 evidence: `selected` counts units packed into generation input, `unexamined` counts units outside the bounded ranking selection, and `budget_omitted` counts ranked units omitted by input budgets. These counts exclude exact Profile Data and do not establish answer completeness or source-indexing readiness.

Custom generation does not save a Profile, custom instruction, generated body, operation result or content cache, and does not change the personal Profile. Request/model accounting may retain identifiers, statuses, counts, timing and usage; it does not retain custom content. Provider-side retention follows the configured provider and operator policy. The caller owns storage of the returned result.

One request shares `profile.attempt_timeout_seconds` across selection, generation and validation, and uses the existing Profile input/output limits. Transactions end before remote model calls. Generation uses currently eligible evidence while other inputs are still processing or have failed. If no evidence is eligible, the request returns `409 ProfileInputsNotReady` when there are unfinished inputs and `422 InvalidRequest` when there are none. Indexing and retries are handled separately. Current evidence, generation and policy are rechecked before returning, followed by credential/grant reauthorization. Provider/output failures return `502 ProfileGenerationUnavailable`, evidence changes return `409 ProfileGenerationChanged`, and exhausted model/request deadlines return `504 ProfileGenerationDeadlineExceeded`. Failure or timeout saves no partial custom output. An already dispatched synchronous provider request can run until its bounded timeout after the caller disconnects.

## 3. Deployment

Apply all pending migrations before starting the upgraded API and workers. Migration 0045 makes scheduling state and publication clocks independent for each saved Profile. On direct upgrades from v0.2.1, migration 0046 carries configured user refresh policies into user overrides, including opt-outs and cron schedules. Users without a saved policy inherit the server defaults. Installations already using migration 0044 or later keep their effective hierarchy. Workers share database admission and the existing user lock.

See [API reference](api.md), [indexing and retrieval](indexing-retrieval.md), [policy admission](../src/oam/profiles/scheduling.py), [custom generation](../src/oam/profiles/generation.py), and [Profile publication](../src/oam/profiles/worker.py).
