# Personal and custom Profiles

[Documentation](README.md) · [简体中文](zh/profiles.md)

## Overview

OAM supports multiple saved Profiles per user. The built-in Default Profile summarizes durable personal context for personalization. Additional named Profiles can each answer a question you want to keep up to date. Each saved Profile has its own revisions and can refresh on demand or through inherited automatic refresh settings. The Reflect API returns a one-time answer, and ordinary recall returns evidence without generation.

## 1. Saved Profiles

`GET /v1/users/{user_id}/profile` reads the stored supported document without generating. `POST /v1/users/{user_id}/profile/refresh` accepts the existing optional instruction and `mode` (`incremental`, the default, or `full`). If nothing changed and no Insight retry starts, an incremental request returns `200` with zero generation calls. Accepted work returns `202` with an operation ID, including when a retry starts on otherwise unchanged inputs. Follow that operation and read the Profile after successful publication.

**Compact** is the default evidence packing for both incremental and full refreshes. To save a preference, open **Profiles → Default Profile → Automatic refresh settings**. Under **Selected Profile**, choose **Standard** or **Compact** beside **Refresh mode**, then select **Apply settings**. **Reset** followed by **Apply settings** restores inheritance.

**Configs → Profile defaults** shows the deployment default. An authorized operator can change **Evidence packing** in the administration panel. A preference under **All user Profiles** overrides the deployment default for that user. **Selected Profile** takes precedence over both. Only the built-in Profile with default instructions uses this preference.

For one refresh, choose **Incremental refresh** or **Full refresh** beside the **Default Profile** heading. Leave **Evidence packing** on **Inherited** to use the saved choice, or select **Standard** or **Compact** for this run. Compact groups facts under an Insight only when the same request includes that Insight and it supplies all their passages. Each fact keeps its text and citation ID. The worker uses Standard if there is no eligible overlap or if the complete request would save no tokens. Open **Generation details** to see what was applied.

Send `{"mode":"incremental","evidence_packing":"standard"}` to `/profile/refresh` or `/profiles/user/refresh` to use Standard once. Both modes accept `standard` and `compact`. Omit the field to inherit the saved preference. Changing packing alone does not trigger generation on unchanged incremental inputs. For a comparison on identical inputs, run two full refreshes, one with each choice. Specifying packing on a named Profile or a Profile with a custom instruction returns `422`.

For model-generated revisions of the built-in Profile with default instructions, the current read and history return `packing` with `requested`, `applied`, `grouped_facts`, locally counted `memory_tokens`, provider-reported `input_tokens` when available, and `fallback_reason`. Other revisions or withheld content can have null packing details.

Profile reads include `refresh_operation` when a refresh has been recorded. It gives the operation ID and stored status, with the error and validation detail when available. The Inspector tracks pending refreshes while the Profile is open and shows the result.

Create and Refresh prepare unfinished source indexing and advance queued Insights. Each eligible failed Insight operation can receive one linked retry under the principal that requested the refresh. A shared batch retries its failed inputs together. If the retry cannot fit alongside the Profile in the queue, refresh skips it. Eligible failed source indexing can also be retried once. The Profile can publish from ready facts, eligible Insights and Profile Data when Insight inputs remain unavailable. The API reports partial coverage and the Inspector lists failed inputs under Generation details. Insight processing can continue after a Profile failure. Linked removal repairs use their original removal operation's recovery route. [Removal recovery](api.md#4-source-control-debugging-and-export)

Named Profiles serve the same purpose as Hindsight Pages. Give a Profile a name and a question to keep up to date. For example, name it **Product priorities** and ask “What are our current priorities, and why?” OAM builds a saved answer from eligible memory and includes references to the supporting evidence. With the packaged defaults, changed inputs can trigger an automatic refresh after required indexing and configured Insight work settle, subject to a minimum 24-hour interval between automatic refreshes. [Hindsight Pages](https://docs.hindsight.ai/enterprise/pages/)

Each user has a built-in Profile with ID `user` and can register additional saved Profiles with distinct IDs and their own instructions. Each Profile draws only on its user's eligible evidence. The singular `/profile` and `/profile/refresh` routes address the built-in Profile.

Without a custom instruction, a saved Profile summarizes the user's durable context. With an instruction, the worker uses its full text to rank evidence and uses the [focused generation prompt](../src/oam/profiles/reflect-prompt.txt) to follow the requested topic and format. References list the evidence selected to support the response.

Saved Profile refresh and one-time generation both use complete Insight bodies when they fit the configured input and memory token budgets. OAM can omit quoted source excerpts while preserving their citation metadata. If a complete Insight still exceeds the remaining budget, OAM counts it as omitted from the generation input. A full refresh can reconsider Insights already examined by a saved Profile.

| HTTP route under `/v1/users/{user_id}` | Purpose |
| --- | --- |
| `POST /profiles` | Register a saved Profile by `name` and optional `instruction`, or supply an explicit `profile_id` |
| `GET /profiles` | List this user's saved Profiles with their IDs and any explicit names |
| `GET /profiles/{profile_id}` | Read one saved Profile without generation |
| `GET /profile/history` or `GET /profiles/{profile_id}/history` | Read previous publications of the default or selected Profile |
| `DELETE /profiles/{profile_id}` | Remove a named Profile and its saved revisions |
| `POST /profiles/{profile_id}/refresh` | Refresh that Profile, with the existing explicit refresh behavior |
| `GET /profile/policy` | Read user-level policy and effective settings |
| `PATCH /profile/policy` | Partially update user-level overrides |
| `GET /profiles/{profile_id}/policy` | Read effective settings, explicit overrides and that Profile's status |
| `PATCH /profiles/{profile_id}/policy` | Save generation settings and schedule overrides for one Profile |

A name can contain 1–128 Unicode characters. OAM trims surrounding whitespace and assigns a stable `profile_id` when you register by name. Names are case-sensitive and unique within a user, including canonically equivalent spellings and IDs used as labels by existing Profiles. A duplicate returns `409 ProfileAlreadyExists`. Use the ID returned by registration for subsequent reads, refreshes and policy changes.

In the Inspector, select a named Profile under **Profiles**, click **Remove Profile**, and confirm. Removal cancels any active refresh, clears the Profile's schedule and saved revisions, and withdraws retained exports that may contain it. The source evidence and built-in Default Profile remain available. The API requires `source:delete` and `memory:append` and returns `204` for removal or a repeated request. To try a named Profile refresh again, call its `/refresh` route.

Automatic settings inherit from global `profile` configuration to user-level overrides to Profile-level overrides. Global ordinary mode is `profile.refresh_mode`, default `incremental`; the policy API uses `mode`. The packaged defaults enable settled-indexing refresh with `refresh_after_consolidation: true`, `refresh_mode: incremental` and `min_refresh_interval_seconds: 86400` (24 hours). User and Profile policies inherit these settings unless explicitly overridden. Both cron schedules default to `null`. Policy responses include effective `policy` and explicit `overrides`, plus applicable refresh status. Reading requires `memory:read`; updates require read and append authority.

To configure the built-in Profile without requesting generation, send `PATCH /profiles/user/policy` with `{"instruction":"List events","response_schema":{"type":"object","required":["events"]},"min_refresh_interval_seconds":43200}`. This sets a 12-hour minimum between automatic refreshes. The next eligible scheduled or explicit refresh uses the saved settings. Saving alone queues no generation and preserves the last successful publication time. With no eligible evidence, automatic generation waits.

Per-Profile policy reads and updates return `instruction` and `response_schema` at the top level. Omitted fields keep their saved values. A schema requires a nonblank instruction. Send `"response_schema":null` to remove only the schema or `"instruction":null` to reset both. Changing the instruction or schema while a refresh is pending or running returns `409 ProfileRefreshInProgress`. Wait for it to finish before changing them.

Save `{"evidence_packing":"compact"}` with `PATCH /profile/policy` for the user or `PATCH /profiles/user/policy` for the Default Profile with default instructions. Send `null` to restore inheritance. The operator field is `profile_evidence_packing` in [deployment settings](api.md#deployment-memory-settings). An accepted job keeps its original choice through retries. Saving a preference alone queues no refresh.

Schedule fields omitted from the request retain their explicit values; `null` clears an override and resumes inheritance. `false` and `0` are explicit values. An empty cron string disables an inherited schedule. Ordinary `refresh_cron` and `refresh_after_consolidation` are mutually exclusive: activating one at a narrower level takes precedence over the inherited alternative. The independent `full_refresh_cron` may accompany either ordinary trigger.

The packaged configuration requests incremental refresh of changed, ready inputs, with a minimum 24-hour automatic interval for inheriting Profiles. Profiles with custom instructions rebuild from the current evidence.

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

The automatic interval uses the most recent admission or successful publication. Explicit refresh bypasses it. A terminal Profile failure pauses automatic refresh; a successful explicit refresh resumes it. Configuration changes do not clear this pause or an unresolved provider outcome. Automatic generation waits for unfinished prerequisites. Terminal Insight failures still appear in coverage and allow the Profile to refresh from eligible evidence. A failed refresh preserves prior content while its support remains eligible. Disabling the Profile feature stops automatic scanning and rejects Profile API actions.

### Citation feedback

Hosts can [report memory citations](api.md#reporting-memory-citations) from completed answers. The next refresh of the built-in `user` Profile with default instructions can replace the last fitting fact or Insight with its immediate semantic successor. That successor must fit the same budgets, be within 0.01 cosine distance of the last selected item, and have at least two distinct live reports. Its count must exceed the selected item's count after capping both at three. A tie preserves the original order. The model still chooses which supported claims to write.

Incremental refresh applies this rule only to new, changed or pending evidence. An otherwise unchanged refresh remains unchanged. Named Profiles, custom instructions, exact Profile Data and one-time generation retain their usual behavior. Ordinary recall and Profile reads never award credit.

OAM automatically uses eligible reports during default User Profile refreshes. All three plugins report citations by default. To turn reporting off, set `reportMemoryCitations: false` in [OpenClaw](../integrations/openclaw/README.md), `OAM_DSH_REPORT_MEMORY_CITATIONS=false` in [DeepSeek Harness](../integrations/dsh/README.md) or `OAM_HERMES_REPORT_MEMORY_CITATIONS=false` in [Hermes](../integrations/hermes/README.md). When reporting is enabled, the plugin asks the assistant to mark cited memories in the visible answer, for example `[OAM:2]` for item 2. The report sends the recall trace ID and cited unit IDs. Conversation capture is separate.

### Structured output

For a machine-readable answer, pass `response_schema` with a custom instruction. Send this body to `POST /v1/users/lin/profiles/events/refresh` for an existing Profile, or to `POST /v1/users/lin/profile/generate` for a one-time answer.

```json
{
  "instruction": "List upcoming events supported by the evidence.",
  "response_schema": {
    "type": "object",
    "required": ["events"],
    "properties": {
      "events": {
        "type": "array",
        "items": {
          "type": "object",
          "required": ["topic"],
          "properties": {"topic": {"type": "string", "minLength": 1}}
        }
      }
    }
  }
}
```

OAM sends the schema in the generation request and checks every item locally before returning or publishing the document. Evidence selection uses the original instruction. The schema counts toward the total input budget. No second extraction call is required. A successful result includes `structured_output` as an object and the same JSON serialized as the `content` string. References stay separate.

1. Register a saved schema through `POST /profiles` with a name or ID and an instruction. Both the named and default refresh routes can set or replace it. Omission keeps the saved schema across manual and scheduled refreshes, even if you change the instruction. Send `"response_schema": null` to clear just the schema. Resetting the instruction clears both. One-time generation saves neither.
2. Follow an accepted refresh operation before reading the result. A schema change invalidates reuse. An unchanged response includes the existing structured result. A failed refresh leaves the previous eligible revision available. Check the operation outcome and any application batch ID before consuming it. If the schema changed, the old body has no `structured_output` under the new schema. Withheld and over-budget bodies also omit this field.
3. A missing `events[0].topic` fails validation of the generated document. A schema-bound refresh automatically retries a malformed or nonconforming generated document within `retry.max_attempts` (four total attempts by default: the first and up to three retries). Each retry is a separate durable attempt of the same operation and rechecks current inputs, lease and policy; each attempt has the existing `profile.attempt_timeout_seconds` call timeout. While retrying, the operation stays in progress with `stage_state.retry_count` and the last failure in `stage_state.last_retry_error`; the previous eligible revision and its structured output remain published. After the attempt budget is exhausted, the refresh fails and the Profile read reports the final missing field path in `refresh_operation.error_detail`. A duplicate JSON key also fails validation, with a duplicate-key message. Submit a fresh refresh to try again. Deterministic failures such as no eligible evidence, cancellation or a stale lease are not retried. One-time generation makes one call and returns `502 ProfileGenerationUnavailable` when its structured output is invalid. The example allows an empty events array. Required strings allow empty text unless you set `minLength`. The caller still checks business rules.

The supported JSON Schema 2020-12 subset requires `"type": "object"` at the root and allows up to 32 schema levels. Supported keywords are `type`, `properties`, `required`, boolean `additionalProperties`, `items`, `minItems`, `maxItems`, `minLength`, `maxLength`, `minimum`, `maximum`, `enum`, `const`, `title` and `description`. Invalid schemas and unsupported keywords such as `$ref` and `pattern` return `422` before generation.

### Profile history

With `memory:read`, use `GET /v1/users/lin/profile/history` for the default Profile or `GET /v1/users/lin/profiles/work/history` for a named Profile. Reads make no model calls. When revision 3 replaces revision 2, history starts with revision 2. Read revision 3 through the ordinary Profile route. Unchanged, failed and one-time generations add no revisions.

Each entry includes `profile_revision`, `previous_content`, the original `instruction` and `references`. The revision was published at `updated_at` and replaced at `changed_at`. Older records may lack either timestamp. If the document exceeds `profile.max_response_tokens`, the entry has null content, no references and a budget reason in `omitted`.

The response contains `items`, `policy_epoch` and `next_after`. Each page examines up to `limit` older revisions (default 20, range 1–50). Pass `next_after` as `after` until it is null, even if a page has no items. OAM skips erased documents and those whose evidence is no longer eligible. Removing a Memory or Insight invalidates all earlier Profile revisions for that user. Removing a named Profile deletes its history.

To download the previous documents from a source checkout, set `OAM_BASE_URL` and, for authenticated access, `OAM_USER_API_KEY` as in the [quickstart](quickstart.md). Run `uv run python tools/get_user_profile_history.py lin` or append `--profile-id work`. The [export tool](../tools/get_user_profile_history.py) creates a fresh directory under `./tmp/` for each run. Files use the replacement timestamp and revision number. The tool saves a standalone JSON object verbatim as `.json`, stripping an optional Markdown heading and code fence and preserving any syntax errors. Other documents are saved as `.md`. Keep downloaded files private. Later removals cannot erase local copies.

## 2. Custom generation without persistence

`POST /v1/users/{user_id}/profile/generate` requires `memory:read` and a nonblank `instruction`. It returns a synchronous `200` response with `Cache-Control: no-store`.

```json
{"instruction":"Summarize the user's professional background, work preferences, and current projects."}
```

The response contains `content`, `references`, `selection_coverage` (`selected`, `unexamined`, `budget_omitted`), `usage`, `embedding_usage`, and `generation_calls`. Generation usage includes reported reasoning tokens as a subset of output tokens; embedding usage is separate. Missing provider usage remains unknown. The existing model adapter validates completion termination but does not expose a finish-reason field in this response.

The full instruction selects eligible L1 facts and L2 Insights directly, with exact Profile Data available as grounded input. The answer focuses on the requested topic, cites relevant evidence, and identifies limits when the evidence only partly answers the request. Evidence Resources remain outside generation. References identify supporting facts, Insights and exact Profile Data. Any numeric inline citation markers must match the returned references. Custom JSON presentation may use the separate reference list without inline markers. Coverage counts eligible L1/L2 evidence: `selected` counts units packed into generation input, `unexamined` counts units outside the bounded ranking selection, and `budget_omitted` counts ranked units omitted by input budgets. These counts exclude exact Profile Data and do not establish answer completeness or source-indexing readiness.

Custom generation does not save a Profile, custom instruction, generated body, operation result or content cache, and does not change the personal Profile. Request/model accounting may retain identifiers, statuses, counts, timing and usage; it does not retain custom content. Provider-side retention follows the configured provider and operator policy. The caller owns storage of the returned result.

One request shares `profile.attempt_timeout_seconds` across selection, generation and validation, and uses the existing Profile input/output limits. Transactions end before remote model calls. Generation uses currently eligible evidence while other inputs are still processing or have failed. If no evidence is eligible, the request returns `409 ProfileInputsNotReady` when there are unfinished inputs and `422 InvalidRequest` when there are none. Indexing and retries are handled separately. Current evidence, generation and policy are rechecked before returning, followed by credential/grant reauthorization. Provider/output failures return `502 ProfileGenerationUnavailable`, evidence changes return `409 ProfileGenerationChanged`, and exhausted model/request deadlines return `504 ProfileGenerationDeadlineExceeded`. Failure or timeout saves no partial custom output. An already dispatched synchronous provider request can run until its bounded timeout after the caller disconnects.

## 3. Deployment

Before using structured output, drain accepted work and stop all old API and worker replicas, including embedded workers. Apply migration 0070 and start the upgraded replicas together. Older workers cannot validate schema-bound refreshes.

Apply all pending migrations before starting the upgraded API and workers. Migration 0045 makes scheduling state and publication clocks independent for each saved Profile. On direct upgrades from v0.2.1, migration 0046 carries configured user refresh policies into user overrides, including opt-outs and cron schedules. Users without a saved policy inherit the server defaults. Installations already using migration 0044 or later keep their effective hierarchy. Workers share database admission and the existing user lock.

See [API reference](api.md), [indexing and retrieval](indexing-retrieval.md), [policy admission](../src/oam/profiles/scheduling.py), [custom generation](../src/oam/profiles/generation.py), and [Profile publication](../src/oam/profiles/worker.py).
