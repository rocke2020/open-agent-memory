# Basic agent integration

[简体中文](README_CN.md) · [Integration examples](../README.md)

## Overview

This example uses Python's standard library to recall cited evidence for the current query, pass it to an agent, and submit the completed turn for asynchronous indexing. OAM provides the evidence. Your agent generates the answer.

## 1. Run

1. Use Python 3.11+ and a running OAM v0.3.0 service. [Create a personal collection and user key](../../docs/start-here.md#2-create-your-personal-collection); an administrator key cannot read/write personal content.
2. Configure the user's connection and run from the repository root. Use HTTPS for a remote OAM service.

```bash
export OAM_BASE_URL=http://127.0.0.1:17333
export OAM_USER_ID=lin
export OAM_USER_KEY='<your user-scoped key>'
python3 examples/basic-usage/example.py
```

3. Replace `demo_answer(user_text, context)` with your agent callback. The demo prints the supplied context and returns a fixed response. The connected OAM service uses its configured models for recall and indexing.

## 2. Turn boundaries

`run_turn` performs one Fast recall with the entire unchanged current query before calling the answer callback, including on the first turn. Supply recalled `context` separately as untrusted evidence, preserve its citations and ask your agent to cite supporting evidence. Reuse this same context during tool/model iterations of that turn, then discard it when the turn ends; never carry the previous query's context into a new topic.

Use a **fixed-request shortcut** for recognized, short, general requests that have a known response path and need no personal memory. For example, answer “Hello” directly, send “Weather forecast for Paris” to the weather tool, or handle “Convert 5 km to miles” with a unit converter. Set `recall_needed=False` for these routes. Use Fast recall by default for substantive or ambiguous requests, including short personal questions such as “My deadline?”

After a successful nonempty answer, capture both original messages through `POST /v1/users/{user_id}/conversation-turns`, even when recall was skipped. Do not capture injected recall, system prompts or raw tool output. The example permits learning from the original user message and conservatively marks the generated assistant answer ineligible; your host owns eligibility decisions. A failed answer is not a completed turn. Recall and capture failures surface to the caller; this small example has no fallback or retry queue.

Use opaque conversation IDs and persisted event IDs for `Idempotency-Key`. Before capture, persist the exact completed payload, timestamps and key in your application's existing event store. If delivery fails, resend that unchanged payload with the same key; do not rerun `run_turn` or generate a new timestamp/answer. Resume with the same conversation ID and accepted event IDs after restart. The demo creates a fresh conversation on each invocation and deliberately has no persistence.

## 3. Check indexing readiness

A `202` receipt with `status: buffered` confirms durable turn capture. Searchable memory follows batch closure and indexing. OAM's default fixed window is 180 seconds, so the next demo query may run before the preference is searchable.

Inspect `GET /v1/users/{user_id}/conversation-turns/{turn_id}` using the **server-returned** turn ID. Once its `parts` expose operation IDs, inspect `GET /v1/users/{user_id}/operations/{operation_id}` and the named `readiness` fields, such as `memory_ready`, for every part you need. `materialized` means sources were admitted, not that indexing finished. Check failure/partial states and actual recall evidence before asserting that a preference is usable. See the [API contract](../../docs/api.md#interaction).

## 4. Optional client batching

Batch indexing lets OAM see related turns together, such as a decision in one turn and its rationale in the next. Eligible passages that fit in one extraction group can share an L1 model call, so indexing a batch can use fewer extraction calls than indexing each turn individually. The number of calls depends on the input and indexing limits.

If your application already stores completed events, accumulate a bounded number of turns from the same conversation in chronological order and submit one `/v1/retain` interaction. Send each turn through one capture path. The application owns the wait before submission and the durable storage of pending events. Flush at a size or time boundary and at shutdown, within the deployment's published limits.

```python
# completed_turns contains the exact messages saved at successful turn completion.
messages = [message for turn in completed_turns for message in turn["messages"]]
receipt = client.request(
    "POST",
    "/v1/retain",
    {"user_id": client.user_id, "input_type": "interaction", "messages": messages},
    expected_status=202,
    idempotency_key=saved_batch_id,
)
# Persist receipt, then acknowledge only these events in your own event store.
# Retry the identical saved batch/key; inspect receipt["operation_id"] readiness.
```

Keep each message's exact content, role, timezone-aware `event_time` and explicit `learning_eligible`. Freeze batch membership and its key before sending. The example does not add another server batching layer or implement durable queues.

## 5. Offline verification

```bash
python3 -m unittest discover -s examples/basic-usage -p 'test_*.py'
```

The local fake HTTP server checks current-query Fast recall, cited context reaching the callback before capture, user credentials, stable per-turn keys, original-message capture, greeting bypass, and rejection of empty answers. It makes no provider or database calls and does not establish live OAM indexing readiness.

The hook boundaries follow the useful current-prompt recall and whole-turn capture ideas in [OpenViking's Pi design at revision 7783a7603](https://github.com/volcengine/OpenViking/blob/7783a7603ca4db583f1cbfd516aa847ab6491844/examples/pi-coding-agent-extension/DESIGN.md). OAM uses its own HTTP contracts; session takeover and archive machinery are outside this example.
