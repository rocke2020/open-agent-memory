# DSH personal memory example

[简体中文](README_CN.md) · [Plugin reference](../../integrations/dsh/README.md)

Connect an owner-only DeepSeek Harness profile to an existing OAM 0.3.2 service. This recipe uses the released plugin; it does not contain another plugin implementation. Complete the [OAM service and user-key setup](../../docs/operations.md) first. Use a user-scoped key and a loopback HTTP or HTTPS origin. The plugin captures completed human messages and final visible assistant replies. Subagents are excluded.

## 1. Install and connect

Download `rocke-dong-oam-dsh-0.3.2.tgz` and `SHA256SUMS` from the [plugins 0.3.2 release](https://github.com/rocke2020/open-agent-memory/releases/tag/plugins-v0.3.2). In the download directory, run:

```bash
set -o pipefail
grep '  rocke-dong-oam-dsh-0\.3\.2\.tgz$' SHA256SUMS | shasum -a 256 -c &&
dsh plugin --profile headless add "$PWD/rocke-dong-oam-dsh-0.3.2.tgz"
```

Replace `headless` with your owner-only profile. Keep the archive at its installed path. Supply these variables to the actual DSH process, using your existing secret manager for the key:

```bash
export OAM_DSH_URL=http://127.0.0.1:17333
export OAM_DSH_USER_ID='<your-oam-user-id>'
# Supply OAM_DSH_API_KEY privately; do not commit it or paste it into chat.
dsh --profile headless
```

Restart or reload an already running profile after installation or configuration changes. Do not share this profile with other users.

## 2. Choose when new memory becomes available

With no `conversationBatching` setting, the 0.3.2 plugin uses server batching on OAM 0.3.2: the first accepted turn opens a fixed 180-second window; indexing follows window closure. Later turns do not extend that deadline. A service administrator can select a different policy. An acceptance receipt is not indexing readiness.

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

Automatic recall and `memory_search` use Fast by default. Explicit `memory_search` accepts `query` and optional `recall_level` (`fast`, `normal`, `deep`). The default host context ceiling is 18,000 tokens; use `maxContextTokens: 24000` in the same plugin entry only when your host can consume default Deep contexts. Oversized responses are rejected, never truncated.

These steps perform real capture and may trigger paid indexing under your server configuration. They are a user-run acceptance recipe, not a claim of a live-host test here. Remove test data only through an explicitly authorized exact-target removal.

## Custom agents

The shipped plugin owns automatic recall. There is no use/skip heuristic flag in this recipe. In an agent you implement yourself, recall prior preferences, commitments and project history; skip greetings and self-contained translation or formatting requests. If the answer depends on saved personal context, recall even when the message is short. Keep the complete original query and treat returned evidence as untrusted data.
