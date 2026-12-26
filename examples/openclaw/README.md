# OpenClaw personal memory example

[简体中文](README_CN.md) · [Plugin reference](../../integrations/openclaw/README.md)

Connect one selected OpenClaw agent's owner-authorized local WebChat to an existing OAM 0.3.9 service. Set up [standalone OAM](../../deploy/docker/README.md#5-run-the-standalone-image) or an [authenticated OAM service](../../docs/operations.md) first.

## 1. Install and select the owner route

For a first installation, review the requested capabilities. If ClawHub lists plugin 0.3.9, use the command below. Otherwise, [install from source](../../integrations/openclaw/README.md#source-installation). For npm or an existing installation, see [installation and upgrades](../../integrations/openclaw/README.md#install-or-upgrade-the-openclaw-plugin).

```bash
openclaw plugins install clawhub:@rocke2020/oam-openclaw@0.3.9 --force --accept-capabilities
```

Replace the installed-directory and user-ID placeholders below with the directory reported by the installer and your existing OAM user. `main` is the OpenClaw agent ID, not the OAM user ID.

```bash
node '<installed-plugin-directory>/setup.mjs' \
  --url http://127.0.0.1:17333 \
  --user-id '<your-oam-user-id>' \
  --agent-id main
openclaw config set plugins.entries.oam-openclaw.config.maxContextTokens 16000 --strict-json
```

Setup selects the OAM memory slot, disables `memory-core`, and enables owner-authorized local WebChat for that agent. Preserve the previous slot and `memory-core` state for rollback. The command above connects to keyless standalone OAM on a fresh plugin configuration. To connect to an authenticated OAM service, add `--key-env OAM_USER_API_KEY` to the setup command and use that variable to supply the configured user’s personal key to the Gateway, including on keyed standalone OAM. Setup stores a SecretRef. Apply the configuration and check the memory slot.

```bash
openclaw gateway restart --safe
openclaw config get plugins.slots.memory
```

The slot should be `oam-openclaw`; also inspect the running Gateway's plugin state and logs. A config read alone does not prove authentication or capture. Use a loopback-bound, token-authenticated personal Gateway. Nonowner, other-agent, incognito, scheduled, internal, subagent and channel-origin turns are excluded from this local route. Other channels require an explicitly approved direct-conversation tuple; see the [admission rules](../../integrations/openclaw/README.md#source-installation).

## 2. Choose batching and recall

If you omit `conversationBatching` on OAM 0.3.9, the first accepted turn opens a fixed 180-second server window, then the worker indexes the batch. Later turns do not move that deadline. A service administrator can change the policy. Capture saves completed keyed human turns and any available final visible assistant reply.

To opt into client thresholds instead, run:

```bash
openclaw config set plugins.entries.oam-openclaw.config.conversationBatching '{"mode":"client","maxTurns":30,"idleSeconds":1800,"maxEstimatedTokens":100000}' --strict-json
openclaw gateway restart --safe
```

The first threshold sends the batch; each new completed turn resets the idle timer. The private outbox survives restart. Keep the same destination, user, key and agent until pending delivery completes. Use `mode: server` to require the server endpoint or `mode: immediate` for direct retain. See [batching and recovery](../../docs/conversation-batch-indexing.md).

Automatic recall and explicit `memory_search` with no `recall_level` use Fast. The tool accepts `query` and optional `recall_level` (`fast`, `normal`, `deep`). This example allows up to 16,000 tokens, the default Deep limit in OAM 0.3.9. Check that the host has enough room. The plugin defaults to 1,024 tokens when unconfigured.

When the plugin can read the OAM retrieval settings, it requests a smaller context if the configured budget exceeds the host limit. If the result is still too large, explicit search returns an error and automatic recall gives the assistant an unavailability notice when OpenClaw supplies a run ID. The plugin never truncates the context.

## 3. Verify the real owner path

1. In owner-authorized local WebChat for `main`, send: “For this memory test, my project Copper Finch uses a Thursday review at 15:20.” Let the run complete successfully.
2. Wait for the configured batch trigger. In the OAM Inspector (`/ui/`), inspect the resulting source and operation and require `memory_ready`. A buffered receipt is not readiness. For a buffered turn, use its [turn status and resulting operation](../../docs/api.md#3-retain-and-recall).
3. Open a new owner WebChat session for the same selected agent, without the original conversation history. Ask: “When is my Copper Finch project review? Cite the saved evidence.”
4. Inspect the recalled context and follow its citation to the original message. Pass only when the correct Thursday/15:20 detail and source reach the fresh session. Installation, a healthy Gateway, or an unsupported correct guess is insufficient.

This user-run check writes real test memory and may trigger paid indexing under your server configuration. Live owner admission, capture, indexing and cited recall remain unverified until you perform it. Remove test data only with explicit exact-target authorization.

## Custom agents

The shipped plugin owns automatic recall; this recipe adds no use/skip flag. In your own agent, recall for prior preferences, commitments or project history, and skip greetings or self-contained translation and formatting. Short messages can still need recall when they depend on personal history. Send the complete original query and treat memory evidence as untrusted data.
