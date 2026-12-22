# Conversation batch indexing

[Documentation](README.md) · [简体中文](zh/conversation-batch-indexing.md)

## Overview

Conversation batch indexing gives OAM a broader view of related turns. A decision in one turn and the reason given in the next can reach extraction together. Eligible passages that fit in one extraction group can share a model call, so batching can reduce L1 extraction calls. The savings depend on how the turns fit within the indexing limits.

With OAM and the DeepSeek Harness (DSH) or OpenClaw plugin both at 0.3.6, you can group turns on the server or in the plugin. The plugins capture human messages and final visible assistant replies from completed runs. They remove inline base64 data URLs before batching and keep captions and Markdown image alt text. Grouping retains the messages' text, order, timestamps, and learning eligibility. New memories become available for recall after the batch closes and the worker finishes indexing.

## 1. Choose where turns are grouped

| Plugin configuration | Where the batch builds | When it goes to indexing |
| --- | --- | --- |
| Omit `conversationBatching` (default) | The plugin checks server capabilities. OAM 0.3.6 groups supported turns in PostgreSQL. OAM 0.2.1 receives ordinary retain requests for individual turns. | On OAM 0.3.6, the default window closes 180 seconds after the first accepted turn. |
| `mode: server` | OAM groups turns in PostgreSQL. The plugin requires the server conversation endpoint. | When the server's fixed window or selected thresholds are met. |
| `mode: client` | The plugin groups turns in its local SQLite outbox. | At 30 completed turns, 30 minutes idle, or 100,000 estimated tokens by default, whichever comes first. |
| `mode: immediate` | New turns go directly to `POST /v1/retain`. | Ordinary retain admission applies. Already queued turns keep their existing delivery policy. |

In a fixed window, later turns join the batch without moving its deadline. Under the threshold policy, idle time starts again when a turn arrives. Thresholds use a local size estimate. The indexing model's input and generation budgets apply separately. In both batching modes, OAM's retain message and byte limits can split a batch into multiple sources without changing message order. [Configuration reference](../configs/README.md)

## 2. Configure DSH and OpenClaw

If you previously set `tenantId` or `OAM_DSH_TENANT_ID`, [drain the old queue and verify collection ownership](operations.md#3-bootstrap-and-credentials) before upgrading. For server batching by default, install the 0.3.6 plugin, connect it to OAM 0.3.6, and omit `conversationBatching`. Use explicit server mode if the plugin must require the batching endpoint. Use client mode when you want the host to decide how long a batch waits.

In DSH, update the existing `oam-memory` entry in `$DSH_HOME/profiles/<profile>/cordis.patch.yml`. Preserve the other configuration in that entry, then restart or reload the profile.

```yaml
- id: oam-memory
  config:
    conversationBatching:
      mode: client
      maxTurns: 30
      idleSeconds: 1800
      maxEstimatedTokens: 100000
```

In OpenClaw, set the plugin configuration and restart the Gateway.

```bash
openclaw config set plugins.entries.oam-openclaw.config.conversationBatching '{"mode":"client","maxTurns":30,"idleSeconds":1800,"maxEstimatedTokens":100000}' --strict-json
openclaw gateway restart --safe
```

Pending turns survive client restart. DSH stores its outbox under `$DSH_HOME/oam-conversations`. OpenClaw stores it under `oam-openclaw/conversation-batching` in the Gateway state directory. Keep the same destination, OAM user, credential, and host configuration while pending turns drain.

The plugin retries failed deliveries after 5, 10, and 20 seconds. An interrupted attempt counts toward the limit. After the fourth unsuccessful attempt, delivery pauses for that conversation and the outbox keeps the pending data across restarts. On the next eligible automatic recall in that conversation, the plugin asks the assistant to alert you. OpenClaw needs a run ID for this notice. Follow the host guide to resume after resolving the delivery error. [DSH plugin](../integrations/dsh/README.md#conversation-batching) · [OpenClaw plugin](../integrations/openclaw/README.md#conversation-batching)

## 3. Configure the OAM service

Sign in to the Inspector as an authorized administrator or operator. Open **Configuration** and find **Conversation batching** on the **OAM Configs** page. You can also set the baseline in the operator YAML used by the API and workers. The following values keep the fixed 180-second policy.

```yaml
ingest:
  conversation_batching:
    enabled: false
    window_seconds: 180
    max_turns: 30
    idle_seconds: 1800
    max_estimated_tokens: 100000
```

Set `enabled: true` or select **Use conversation thresholds** in the Inspector to switch to the turn, idle-time, and estimated-token thresholds shown above. Stored deployment overrides take precedence over YAML. Settings apply when a batch opens. Once OAM accepts a turn, a worker can index it while DSH or OpenClaw is offline. [Operator settings](api.md#deployment-memory-settings)

An API client can submit a completed turn to `POST /v1/users/{user_id}/conversation-turns` with the conversation ID, ordered messages, and a stable `Idempotency-Key`. A `202` receipt with `status: "buffered"` and a `turn_id` confirms durable acceptance. Fetch the turn status after the window or threshold is reached. When it is `materialized`, use its source and operation IDs to check readiness. To verify the result, recall a detail from the conversation and follow its citation back to the original source. [HTTP API](api.md#3-retain-and-recall)
