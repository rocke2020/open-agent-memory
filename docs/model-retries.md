# Model failures during indexing

## Overview

By default, OAM gives each durable indexing work item **four attempts in total** (`retry.max_attempts: 4`). The first attempt leaves up to three automatic retries. The worker reuses compatible saved results. One attempt can make several model calls.

This policy covers failures handled by the [indexing worker](../src/oam/indexing/store.py), including generation, embedding and audio transcription. A schema-bound Profile refresh also retries a generated document that fails structured-output validation within the same `retry.max_attempts` budget (four total attempts by default) without adding a second extraction call. Profile refresh can start one linked retry for an eligible failed Insight operation. Each new work item gets its own `retry.max_attempts` budget (four attempts by default). Subsequent refreshes do not extend the retry chain. The [Profile worker](../src/oam/profiles/worker.py) marks other model failures terminal for that refresh. Deterministic document failures, cancellation, stale work and one-time `/profile/generate` are not retried. A separate [PDF conversion job](../src/oam/workers/pdf_conversion.py) stops on failure. Search, reranking and preflight checks have no indexing attempt budget.

## 1. Will the worker retry?

“Yes” means the worker queues another attempt if any remain. OAM checks the provider response first, then validates the visible answer for the task.

| What happened | Automatic retry? |
| --- | --- |
| HTTP 429 or any HTTP 500–599 | **Yes** |
| Any other HTTP status error, including 400, 401, 403, 404, **408**, 409 and 422 | **No** |
| Any `httpx.TransportError`, including connection errors, pool, connect, read and write timeouts, and `ModelDispatchUnavailable` | **Yes**. A read timeout can occur after the provider processed the call. |
| Normal stop with null, empty or whitespace-only content, including reasoning without a visible answer (`ModelEmptyContentError`) | **Yes**. If the normalized message omits `content`, it must contain nonblank `reasoning_content`. |
| The model endpoint returns HTTP success but the body is invalid JSON or is not an object, such as an HTML gateway page | **Yes**. OAM records `ModelEnvelopeError` and leaves unreported usage unknown. |
| Malformed generation envelope, such as missing or empty Chat `choices`, a missing `message` or finish reason, a wrong content type, or a missing `content` key without reasoning | **Yes**. OAM records `ModelEnvelopeError` and preserves valid reported usage. |
| Explicit provider error, refusal, content filtering, tool call, unsupported finish reason or invalid usage data | **No**. These have separate handling. |
| Valid provider envelope, but the model's visible answer fails to parse as a JSON object for facts, Insights or a Resource abstract | **Yes** |
| Missing fact outcome, missing or non-list `facts`, inconsistent outcome and list, or too many records | **Yes**. This includes `{"outcome":"facts","facts":[]}`. |
| Valid `{"outcome":"no_facts","facts":[]}` or valid no-Insight decision | **No**. This is a successful result. |
| Individual fact or metadata problems recorded as `partial` | **No**. OAM keeps accepted facts and diagnostics. |
| Invalid Insight schema, actions, targets or supporting evidence IDs | **Yes** |
| Missing, non-string or blank abstract, or a detected language mismatch | **Yes**. An invalid title alone uses a fallback. |
| Invalid embedding vectors, malformed transcription, rejected generation budget or embedding input limit exceeded | **No** |
| Fact extraction input too long or generation ended with `length` | **Split if possible**. OAM processes smaller groups or chunks within the same attempt. Overflow alone does not requeue unsplittable input or other roles. |

For concurrent calls, every outstanding failure must be known and eligible. A non-retryable failure, an unresolved sibling call or an unsaved result blocks automatic replay. The worker also stops when attempts run out.

See [response normalization](../src/oam/models/protocols.py), [model validation](../src/oam/models/runtime.py), [fact and Insight validation](../src/oam/indexing/extraction.py), [group splitting](../src/oam/indexing/grouping.py) and [Resource abstracts](../src/oam/workers/index_source.py).

## 2. Which JSON failed?

For a Chat Completions request, the **provider envelope** is the whole HTTP response body. The **model answer** is the text in `choices[0].message.content`. Check the HTTP status first. All examples below return HTTP 200 for a single fact extraction with attempts remaining.

| Response body | What OAM sees | Automatic retry? |
| --- | --- | --- |
| `<html>Gateway failure</html>` | The body cannot be parsed as JSON. OAM raises `ModelEnvelopeError`. | **Yes** |
| `{"choices":[]}` | Valid JSON, but the envelope has no choice to read. OAM raises `ModelEnvelopeError`. | **Yes** |
| `{"choices":[{"finish_reason":"content_filter"}]}` | The provider explicitly filtered the output. This takes precedence over the missing `message`. | **No** |
| `{"choices":[{"finish_reason":"stop","message":{"content":"No facts found"}}]}` | The envelope is valid. The answer is plain text, so extraction raises `ExtractionError` with `retryable=True`. | **Yes** |
| `{"choices":[{"finish_reason":"stop","message":{"content":null,"reasoning_content":"Thinking"}}]}` | The model stopped after reasoning without a visible answer. OAM raises `ModelEmptyContentError`. | **Yes** |
| `{"choices":[{"finish_reason":"stop","message":{"content":"{\"outcome\":\"no_facts\",\"facts\":[]}"}}]}` | The answer explicitly reports no facts in the required format. Extraction succeeded. | **No** |

## 3. How to read the operation

For source indexing, the operation API shows `processing` while the worker requeues work and records `stage_state.last_retry_error`. After terminal failure it shows `partial`. The corresponding internal operation states are `running` and `partial_failed`.

A schema-bound Profile refresh shows `processing` while it requeues an invalid structured document. Its `stage_state` records `retry_count` and `last_retry_error`, including the failed attempt's reported usage. After the attempt budget is exhausted, the operation shows `partial` with the final failure in `error_detail`. Each failed attempt retains its usage on its attempt record, the operation `usage` reports the successful or final attempt, and the previous eligible Profile revision remains readable. The operation's `stage_state.usage` describes one attempt; add `retry_count` to find additional generation calls, and internal attempt records retain each attempt's usage.

The diagnostic `model_failure.retryable` describes replay eligibility separately from automatic scheduling. A read timeout can trigger an automatic retry with this flag set to `false`. A generic `ModelOutputError` with recorded usage can set it to `true` without triggering an automatic retry.

A [manual operation retry](api.md) creates a linked operation for eligible failed or cancelled work. If the API returns `409 RetryRequiresReconciliation`, verify and reconcile the outstanding attempt first.
