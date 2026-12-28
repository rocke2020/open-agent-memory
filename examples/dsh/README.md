# DSH personal memory example

[简体中文](README_CN.md) · [Plugin reference](../../integrations/dsh/README.md)

Connect an owner-only DeepSeek Harness profile to an existing OAM 0.3.9 service. Set up [standalone OAM](../../deploy/docker/README.md#5-run-the-standalone-image) or an [authenticated OAM service](../../docs/operations.md) first. Use a loopback HTTP or HTTPS origin. The plugin captures completed human messages and final visible assistant replies. Subagents are excluded.

## 1. Install and connect

Run the following command to install the DSH plugin from npm. For local source, Desktop or Web installation, see the [plugin installation guide](../../integrations/dsh/README.md#install-the-dsh-plugin).

```bash
dsh plugin --profile headless add --save-exact @rocke-dong/oam-dsh@0.3.10
```

Replace `headless` with your owner-only profile. Supply these variables to the DSH process. For keyless standalone OAM, leave `OAM_DSH_API_KEY` unset. For authenticated OAM, including keyed standalone, use your secret manager to set `OAM_DSH_API_KEY` to the personal key issued for the configured user.

```bash
export OAM_DSH_URL=http://127.0.0.1:17333
export OAM_DSH_USER_ID='<your-oam-user-id>'
# For authenticated OAM, supply OAM_DSH_API_KEY privately.
dsh --profile headless
```

Restart or reload an already running profile after installation or configuration changes. Do not share this profile with other users.

## 2. Choose when new memory becomes available

If you omit `conversationBatching` on OAM 0.3.9, the first accepted turn opens a fixed 180-second server window. Indexing starts after the window closes. Later turns do not extend that deadline. A service administrator can select a different policy. An acceptance receipt is not indexing readiness.

For optional client-side thresholds, merge this into the existing `oam-memory` entry in `${DSH_HOME:-$HOME/.dsh}/profiles/headless/cordis.patch.yml`, preserve its other values, and restart the profile:

```yaml
- id: oam-memory
  config:
    conversationBatching:
      mode: client
      maxTurns: 30
      idleSeconds: 1800
      maxEstimatedTokens: 100000
```

The first threshold sends the batch; each completed turn resets the idle timer. Pending turns survive restart in the private outbox. Keep the destination, identity and credential stable until it drains. Use `mode: server` to require server support or `mode: immediate` for direct retain. See [batching and recovery](../../docs/conversation-batch-indexing.md).

## 3. Verify fresh-session recall

1. In this profile, send: “For this memory test, my project Copper Finch uses a Thursday review at 15:20.” Let the turn finish.
2. Wait for your selected batching policy, then check the source and operation in the OAM Inspector (`/ui/`). Require `memory_ready`; a buffered receipt or elapsed time alone is insufficient. For a buffered turn, inspect its [turn status and resulting operation](../../docs/api.md#3-retain-and-recall).
3. Start a new owner session in the same profile, without the first session's history. Ask: “When is my Copper Finch project review? Cite the saved evidence.”
4. Inspect the recalled context and follow its citation to the original human message. Pass only if the correct Thursday/15:20 detail and its source reach this fresh session. An unsupported correct guess is not a pass.

Automatic recall and `memory_search` use Fast by default. Explicit `memory_search` accepts `query` and optional `recall_level` (`fast`, `normal`, `deep`). The default `maxContextTokens` of 18,000 covers the 16,000-token Deep preset in OAM 0.3.9.

When the plugin can read the OAM retrieval settings, it requests a smaller context if the configured budget exceeds the host limit. If the result is still too large, automatic recall gives the assistant an unavailability notice and explicit search returns an error. The plugin never truncates the context.

These steps perform real capture and may trigger paid indexing under your server configuration. They are a user-run acceptance recipe, not a claim of a live-host test here. Remove test data only through an explicitly authorized exact-target removal.

## Custom agents

The shipped plugin owns automatic recall. There is no use/skip heuristic flag in this recipe. In an agent you implement yourself, recall prior preferences, commitments and project history; skip greetings and self-contained translation or formatting requests. If the answer depends on saved personal context, recall even when the message is short. Keep the complete original query and treat returned evidence as untrusted data.
