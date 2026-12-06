# OpenClaw personal memory example

[简体中文](README_CN.md) · [Plugin reference](../../integrations/openclaw/README.md)

Connect one selected OpenClaw agent's owner-authorized local WebChat to an existing OAM 0.3.1 service. Complete the [OAM service and user-key setup](../../docs/operations.md) first. OAM must use `api_key` authentication and a user-scoped key. This recipe installs the released plugin and uses its setup command.

## 1. Install and select the owner route

Download `rocke-dong-oam-openclaw-0.3.2.tgz` and `SHA256SUMS` from the [plugins 0.3.2 release](https://github.com/rocke2020/open-agent-memory/releases/tag/plugins-v0.3.2). In the download directory, run:

```bash
set -o pipefail
grep '  rocke-dong-oam-openclaw-0\.3\.2\.tgz$' SHA256SUMS | shasum -a 256 -c &&
openclaw plugins install ./rocke-dong-oam-openclaw-0.3.2.tgz --force --accept-capabilities
```

Replace the installed-directory and user-ID placeholders below with the directory reported by the installer and your existing OAM user. `main` is the OpenClaw agent ID, not the OAM user ID.

```bash
node '<installed-plugin-directory>/setup.mjs' \
  --url http://127.0.0.1:17333 \
  --user-id '<your-oam-user-id>' \
  --key-env OAM_USER_API_KEY \
  --agent-id main
openclaw config set plugins.entries.oam-openclaw.config.maxContextTokens 24000 --strict-json
```

Setup selects the OAM memory slot, disables `memory-core`, and enables owner-authorized local WebChat for that agent. Preserve the previous slot and `memory-core` state for rollback. It stores a SecretRef, not the secret. Privately supply `OAM_USER_API_KEY` to the Gateway's actual process environment, then run:

```bash
openclaw gateway restart --safe
openclaw config get plugins.slots.memory
```

The slot should be `oam-openclaw`; also inspect the running Gateway's plugin state and logs. A config read alone does not prove authentication or capture. Use a loopback-bound, token-authenticated personal Gateway. Nonowner, other-agent, incognito, scheduled, internal, subagent and channel-origin turns are excluded from this local route. Other channels require an explicitly approved direct-conversation tuple; see the [admission rules](../../integrations/openclaw/README.md#source-installation).

## 2. Choose batching and recall

Omit `conversationBatching` for the default: on OAM 0.3.1, the first accepted turn opens a fixed 180-second server window, then the worker indexes the batch. Later turns do not move that deadline. A service administrator can change the policy. Capture saves completed keyed human turns and any available final visible assistant reply.

To opt into client thresholds instead, run:

```bash
openclaw config set plugins.entries.oam-openclaw.config.conversationBatching '{"mode":"client","maxTurns":30,"idleSeconds":1800,"maxEstimatedTokens":100000}' --strict-json
openclaw gateway restart --safe
```

The first threshold sends the batch; each new completed turn resets the idle timer. The private outbox survives restart. Keep the same destination, user, key and agent until pending delivery completes. Use `mode: server` to require the server endpoint or `mode: immediate` for direct retain. See [batching and recovery](../../docs/conversation-batch-indexing.md).

Automatic recall and explicit `memory_search` with no `recall_level` use Fast. The tool accepts `query` and optional `recall_level` (`fast`, `normal`, `deep`). The configuration above allows the service's default 24,000-token Deep context when the host can accommodate it; the plugin's unconfigured default is only 1,024 tokens. Oversized context is omitted during automatic recall and errors during explicit search; it is never truncated.

## 3. Verify the real owner path

1. In owner-authorized local WebChat for `main`, send: “For this memory test, my project Copper Finch uses a Thursday review at 15:20.” Let the run complete successfully.
2. Wait for the configured batch trigger. In the OAM Inspector (`/ui/`), inspect the resulting source and operation and require `memory_ready`. A buffered receipt is not readiness. For a buffered turn, use its [turn status and resulting operation](../../docs/api.md#3-retain-and-recall).
3. Open a new owner WebChat session for the same selected agent, without the original conversation history. Ask: “When is my Copper Finch project review? Cite the saved evidence.”
4. Inspect the recalled context and follow its citation to the original message. Pass only when the correct Thursday/15:20 detail and source reach the fresh session. Installation, a healthy Gateway, or an unsupported correct guess is insufficient.

This user-run check writes real test memory and may trigger paid indexing under your server configuration. Live owner admission, capture, indexing and cited recall remain unverified until you perform it. Remove test data only with explicit exact-target authorization.

## Custom agents

The shipped plugin owns automatic recall; this recipe adds no use/skip flag. In your own agent, recall for prior preferences, commitments or project history, and skip greetings or self-contained translation and formatting. Short messages can still need recall when they depend on personal history. Send the complete original query and treat memory evidence as untrusted data.
