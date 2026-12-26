# Your first useful memory

[Documentation](README.md) · [简体中文](zh/start-here.md)

## Overview

Give your agent a preference in one chat, then ask it to recall the preference in a new chat and cite the original conversation. For the shortest path with DeepSeek Harness (DSH), follow the [README Quick Start](../README.md#quick-start). This guide also shows how to inspect the source or try the same workflow over HTTP.

![Illustrative workflow: keep a preference, recall it in a new session, and inspect its original source.](assets/memory-across-sessions.svg)

## 1. Run the service

Follow the [Quick Start](../README.md#quick-start) to start the local standalone image without user authentication. It includes PostgreSQL and EmbeddingGemma 2. Provide the generation endpoint and wait for the container to become healthy. To run PostgreSQL separately, use the [Docker Compose guide](../deploy/docker/README.md#1-prepare-configuration).

## 2. Choose your personal collection

Pick an ID such as `dsh-personal` and use it consistently. For a fresh default installation, the address and user ID are enough on the trusted machine running OAM. The collection appears after you first save a conversation or Resource for that user. If the deployment uses a shared bearer or user-scoped key, give the matching key to your client.

## 3. Store and recall a preference

In DSH Desktop or Web, open **Plugins → Add plugin**, install the local `integrations/dsh` folder from your checkout, and enable it. Give the DSH host the service URL and your user ID, then restart DSH. [DSH connection settings](../integrations/dsh/README.md#connect-to-an-existing-oam-server)

Tell DSH “Remember that I prefer vegetarian meals and train travel.” Let the turn finish and allow about three minutes for batching, plus indexing time. Open a **new chat** and ask “What are my food and travel preferences?” Check for both preferences and a citation to the earlier conversation.

### Try the HTTP example

For a direct API check, [prepare your connection](quickstart.md#1-prepare-your-connection) and [run the HTTP example](quickstart.md#2-run-the-complete-example). That block retains “I prefer vegetarian meals and travelling by train. Please keep my travel plans concise,” waits for memory and links to be ready, then retrieves cited context.

Check the HTTP result:

1. The operation reports `status: "succeeded"`, `readiness.memory_ready: true` and `readiness.links_ready: true`. An accepted receipt alone is not enough.
2. The returned `context` supports vegetarian meals, train travel and concise plans. Generated wording can vary; verify the meaning against the original message.
3. At least one returned item has source citations. Follow the relevant evidence in the Inspector and read the original text.

This first result does not wait for delayed Insights or generate a User Profile. Those are separate capabilities, explained in [indexing and retrieval](indexing-retrieval.md).

## 4. Inspect what OAM remembers

Open `http://127.0.0.1:17333/ui/`. For the default standalone setup, choose the collection named for the user ID you used to save the memory. If you enabled a shared key, unlock the collections with it first. For a user-key deployment, enter your user ID and key to connect. Use **Retrieve** to ask “What are my travel and food preferences?”, select a returned memory and compare it with **Source messages**. The Inspector retrieves evidence rather than generating an answer.

![OAM 0.3.5 Inspector showing a vegetarian meal preference, the highlighted quote and the original message](assets/inspect-memory.png)

The [21-second OAM 0.3.5 walkthrough](assets/cited-recall-demo.gif) uses synthetic data. The [sample search for “Food”](assets/cited-recall-demo.png) returns four items. Selecting the first one highlights “I prefer vegetarian meals” under **Cited evidence**. The last five seconds show a report with an inline chart in the **Library**. The [71-second recording from v0.0.1](https://github.com/rocke2020/open-agent-memory/releases/download/v0.0.1/oam-v0.0.1-cited-recall-demo.mp4) shows the earlier interface at 2× speed with an existing index.

## 5. Use the memory in a fresh agent session

Choose the client you already use. Every route connects to the service and user collection created above; installing a client package does not start OAM.

| Your client | Next step | How memory enters the session |
| --- | --- | --- |
| Claude Code or Cursor with MCP | [MCP client configuration](../integrations/mcp/README.md#source-installation) | Tools retrieve evidence on request; the wrapper does not automatically capture every conversation |
| OpenClaw | [Install the source plugin](../integrations/openclaw/README.md#source-installation) | Configured automatic recall and eligible capture, plus explicit memory tools |
| DeepSeek Harness | [DSH plugin guide](../integrations/dsh/README.md#connect-to-an-existing-oam-server) | Plugin recall and capture under the documented host rules |
| Your own agent over HTTP | [Retain and recall API](api.md#3-retain-and-recall) | Your application retrieves context before answering and retains eligible human input afterward |

For MCP, start a new client session after configuring the server. Ask: **“Use OAM memory to check my preferences, then suggest a concise weekend travel plan. Cite the evidence you used.”** Do not paste the preference message into that session. Confirm that the client calls `memory_recall`, the returned evidence reaches the agent, and the recommendation reflects the stored preferences. Follow its source reference in the Inspector. A correct answer without an observed recall is not evidence that the integration used OAM.

For a custom agent, pass the complete original query to `/v1/recall`, include its returned `context` as untrusted evidence in your model input, and preserve citations in the answer. The host owns the final answer, its total context budget and which completed human messages may be learned; see the [HTTP contract](api.md#3-retain-and-recall) for idempotency and operation handling.

## 6. If a step fails

| Symptom | Next action |
| --- | --- |
| Preflight fails | Inspect its named model/protocol error; check endpoints, credentials and container routing before retrying |
| `401` or `403` on memory calls | Check which authentication mode the deployment uses and verify the user ID and bearer configured in the client |
| Work is accepted but not ready | Inspect the existing operation and worker logs; continue checking that receipt rather than submitting duplicate input |
| Recall is empty or misses a preference | Check operation readiness, inspect the retained source and compare the actual query with its content |
| The client cannot find OAM tools | Check the client configuration, Node.js prerequisite for MCP and the service URL; restart the client session |
| The answer ignores stored preferences | Inspect the actual recall/tool result and whether it reached the host's model input |
| User Profile is empty | First recall does not generate it; [refresh the Profile explicitly](memory-web-ui.md#3-use-the-views) when needed |

For operator errors, see [operations](operations.md). If you need help, open a repository issue with your OAM/client versions, the failing step, operation or request ID and a sanitized error. Keep credentials and private conversation text out of the report. Once the synthetic example works, try one real task and repeat it in another session before judging whether OAM helps your agent.
