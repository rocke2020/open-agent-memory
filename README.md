# Open Agent Memory
[English](README.md) | [简体中文](README_CN.md)

[Quick Start](#quick-start) · [Install OAM](#install-oam) · [Integrations](#connect-your-agent) · [Performance](#performance--accuracy) · [Documentation](docs/README.md) · [v0.4.0](docs/releases/0.4.0.md) · [Releases](https://github.com/rocke2020/open-agent-memory/releases)

Open Agent Memory (OAM) is a self-hosted, open-source memory engine for AI agents. It learns useful facts and preferences from your conversations, retrieves relevant information from documents in your Library, and builds insights and profiles you can review and reuse.

**How does my agent know I prefer vegetarian meals?** Watch the Memory Inspector trace a search for `Food` back to the original message in this 21-second demo with sample data from OAM 0.3.5. [View a still image](docs/assets/cited-recall-demo.png)

![The Memory Inspector highlights the vegetarian meal preference beside the original message](docs/assets/cited-recall-demo.gif)

## Quick Start

Use Docker on a trusted local machine with a fresh volume. The standalone image includes PostgreSQL and local embeddings. OAM authentication is off by default. You still need a model provider API key.

For a fresh install, clone the release. If you already have the source, start at step 1 from the repository root.

```bash
git clone --depth 1 --branch v0.4.0 https://github.com/rocke2020/open-agent-memory.git
cd open-agent-memory
```

### 1. Prepare your settings

From the repository root, create `deploy/standalone/.env` with the URL, model name, and API key for your text-and-image model provider.

```dotenv
VLM_BASE_URL=https://your-provider.example/v1
VLM_MODEL=your-model-name
VLM_API_KEY=your-provider-api-key
```

### 2. Start OAM

From the repository root, pull the official standalone image. If the pull fails, the commands below build the same version locally.

```bash
image=ghcr.io/rocke2020/oam-standalone:0.4.0
if ! docker pull "$image"; then
  image=open-agent-memory-standalone:0.4.0
  docker build --target runtime -t open-agent-memory:0.4.0 . &&
    docker build -f deploy/standalone/Dockerfile -t "$image" .
fi && docker run -d --name oam --restart unless-stopped --stop-timeout 120 \
  --env-file deploy/standalone/.env -p 127.0.0.1:17333:17333 \
  -v oam-quickstart-data:/var/lib/postgresql "$image"
```

Once `docker ps` shows `oam` as healthy, continue with DeepSeek Harness (DSH) below, [try the HTTP example](docs/quickstart.md) or [connect another agent](#connect-your-agent).

### 3. Install the DSH plugin

1. On the machine running OAM, open **Plugins → Add plugin** in DSH.
2. Enter `@rocke-dong/oam-dsh@0.4.0` and choose **Official npm registry**. For an existing installation, follow the [DSH upgrade instructions](integrations/dsh/README.md#install-the-dsh-plugin).
3. Click **Install**, then **Enable now** in your private profile.

Set these values in `~/.dsh/.env`, leave `OAM_DSH_API_KEY` unset, and restart DSH.

```dotenv
OAM_DSH_URL=http://127.0.0.1:17333
OAM_DSH_USER_ID=dsh-personal
```

### 4. Save and recall a memory

Tell DSH “Remember that I prefer vegetarian meals and train travel.” After the reply, allow three minutes for batching plus indexing time. In a new chat, ask “What are my food and travel preferences?” Check that the answer mentions both vegetarian meals and train travel. Open the [Memory Inspector](http://127.0.0.1:17333/ui/), select `dsh-personal` and compare the recalled memory with the original message.

## Install OAM

### Docker Image Variants

| Image | PostgreSQL | Semantic embeddings | Default API authentication | Setup |
| --- | --- | --- | --- | --- |
| `open-agent-memory-standalone` | Bundled PostgreSQL with pgvector | Bundled EmbeddingGemma 2 or an external endpoint | None on a fresh installation | [Quick Start](#1-prepare-your-settings) |
| `open-agent-memory` | Separate PostgreSQL with pgvector | Separately configured embedding service | Per-user API key by default, shared key in the native YAML example | [Kubernetes YAML](deploy/k8s/README.md) · [Helm](deploy/helm/README.md) · [Docker Compose](deploy/docker/README.md#1-prepare-configuration) |

See [Authentication modes](docs/authentication.md) to choose between keyless access, a shared key and per-user keys, or check which mode your server uses.

## Run the 0.4.0 registry image with authentication

Use a fresh volume and the settings below for an authenticated setup with the 0.4.0 registry image and DSH plugin 0.4.0. If the image tag is unavailable, [build the standalone image from source](deploy/docker/README.md#5-run-the-standalone-image) and use `open-agent-memory-standalone:0.4.0` in the startup command.

Pull the image from GitHub Container Registry.

```bash
docker pull ghcr.io/rocke2020/oam-standalone:0.4.0
```

In mainland China, you can use the 1ms mirror instead. Tag the downloaded image with the name used by the 0.4.0 startup command.

```bash
docker pull ghcr.1ms.run/rocke2020/oam-standalone:0.4.0
docker tag ghcr.1ms.run/rocke2020/oam-standalone:0.4.0 ghcr.io/rocke2020/oam-standalone:0.4.0
```

### Prepare settings for a keyed installation

On the computer running Docker and your agent, save these settings as `oam.env` in a private directory. Generate `OAM_ROOT_API_KEY` with `openssl rand -hex 24`. For mainland China, paste your Tencent TokenHub API key into both provider key fields. [Tencent model catalog](https://cloud.tencent.com/document/product/1823/130051)

```dotenv
OAM_ROOT_API_KEY=your-generated-administrator-key
VLM_BASE_URL=https://tokenhub.tencentmaas.com/v1
VLM_MODEL=deepseek/deepseek-flash
VLM_API_KEY=your-tokenhub-key
OAM_EMBEDDING_URL=https://tokenhub.tencentmaas.com/v1
OAM_EMBEDDING_MODEL=kinfra-text-embedding-0.6b
OAM_EMBEDDING_KEY=your-tokenhub-key
```

For Tencent Cloud International (Singapore), set both URLs to `https://tokenhub-intl.tencentcloudmaas.com/v1` and use your Singapore API key. You can also supply your own OpenAI-compatible endpoints for text-and-image generation and 1,024-dimensional embeddings. [International endpoints](https://www.tencentcloud.com/document/product/1300/78941) · [Model configuration](docs/operations.md#1-configuration)

### Start the downloaded image

Choose the npm registry for the DSH plugin in the same shell.

```bash
OAM_NPM_REGISTRY=https://registry.npmjs.org
# Once the mirror has synced 0.4.0: OAM_NPM_REGISTRY=https://registry.npmmirror.com
```

From the private directory containing `oam.env`, start the keyed instance.

```bash
docker run -d --name oam-040 --restart unless-stopped --stop-timeout 120 \
  --env-file oam.env -p 127.0.0.1:17334:17333 \
  -v oam-040-data:/var/lib/postgresql ghcr.io/rocke2020/oam-standalone:0.4.0
```

When `docker ps` shows `oam-040` as healthy, continue to [Create a user key](#create-a-user-key). The `oam-040-data` volume stores your memories. Indexing uses your configured models and may incur provider charges.

### Create a user key

With OAM healthy, run this once in the same directory using Bash, `curl` and Node.js. It creates the `dsh-personal` user and saves its key in a private file for future launches.

```bash
(
  set -euo pipefail
  umask 077
  test ! -e dsh-040.env || exit 0
  url=http://127.0.0.1:17334
  admin=$(sed -n 's/^OAM_ROOT_API_KEY=//p' oam.env)
  key=$(curl -fsS "$url/v1/users" -H "Authorization: Bearer $admin" \
    -H 'Content-Type: application/json' -d '{"user_id":"dsh-personal"}' |
    node -p 'JSON.parse(require("node:fs").readFileSync(0, "utf8")).secret.trim()')
  test -n "$key"
  printf 'export OAM_DSH_URL=%s\nexport OAM_DSH_USER_ID=dsh-personal\nexport OAM_DSH_API_KEY=%s\n' "$url" "$key" > dsh-040.env
)
```

### Install the DSH plugin for the authenticated service

Add the plugin to your private DeepSeek Harness (DSH) Web profile. If you need `pnpm`, run `npm install -g pnpm@10 --registry="$OAM_NPM_REGISTRY"` first. Stop any running instance of this profile before relaunching it from this shell.

```bash
dsh plugin --profile web add --save-exact @rocke-dong/oam-dsh@0.4.0 --registry="$OAM_NPM_REGISTRY"
. ./dsh-040.env
dsh web
```

On later launches, load `dsh-040.env` again before starting DSH. If you run DSH as a service, give it the three variables in that file and restart it.

DSH selects its own chat model. For a mainland setup, you can use the **DeepSeek API** card in **Settings → Models** with your DeepSeek API key.

## Connect Your Agent

Use the same OAM address and user ID for capture and recall. For a keyless local installation, omit the API key. For a keyed deployment, use a user-scoped key for your agent. In a fresh chat, ask your agent to recall your travel and food preferences.

| Agent or application | Integration |
| --- | --- |
| Codex and Claude Code | [Share approved notes between agents](skills/oam-cross-memory/README.md) through a local OAM server |
| Claude Code or Cursor | [MCP server and client configuration](integrations/mcp/README.md#source-installation), Node.js 22+ |
| OpenClaw | [Plugin installation](integrations/openclaw/README.md#install-or-upgrade-the-openclaw-plugin), with automatic recall and eligible capture |
| DeepSeek Harness (DSH) | [Install the plugin](#3-install-the-dsh-plugin) |
| Hermes Agent | [Install from GitHub](integrations/hermes/README.md) for cited recall and automatic capture of personal terminal chats |
| Your own application | [Copyable HTTP example](docs/quickstart.md) and [API reference](docs/api.md) |

For a source build where DSH Web starts OAM with local embeddings, see the [DSH personal setup guide](integrations/dsh/README.md#personal-setup-in-dsh-web).

## What's OAM

- **OAM does not sell cloud services.** For a personal agent, run OAM on your own machine with the built-in multimodal embedding model and database. For a multi-node deployment, connect an external embedding service and database. You own your data and models.
- **Simple by design.** OAM keeps a clear boundary between the agent and its memory system. OAM retrieves relevant evidence. The agent reasons over that evidence and decides whether to search again and what to ask next.
- **Accurate, fast, and economical.** OAM scored 95.2% (476/500) on LongMemEval S with an 8,000-token cap on retrieved context per question. DeepSeek Flash extracted memories, and MiniMax M3.1 Flash answered and judged the questions.
- **Multimodal.** OAM indexes documents, images, and audio recordings in the Library. An optional decision model can rank document pages by relevance.
- **Open.** Source code is MIT licensed.

## See What Your Agent Remembers

### Scheduled reports in the Library

I mostly use OAM’s Library these days. My cron jobs produce reports such as daily technology digests, and the OAM integration saves the finished output. OAM indexes the original and prepares an abstract automatically. I can skim the abstract in the Inspector and ask my agent to find the report later.

![OAM 0.3.5 Library showing a technology digest, its abstract and a chart of recall budgets](docs/assets/inspect-resources.png)

In OAM 0.3.5, the Library shows the chart right where it appears in the sample Markdown report.

### Memories from conversations

![OAM 0.3.5 Inspector highlighting the words “I prefer vegetarian meals” beside the original message](docs/assets/inspect-memory.png)

The Inspector lets you browse retained sources, inspect recalled memories and citations, manage Resources in the Library, and create and refresh named Profiles. This screenshot uses synthetic demonstration data. [Inspector guide](docs/memory-web-ui.md)

## How Memory Works

OAM preserves original conversations (**L0**), extracts source-backed facts (**L1**), and builds supported Insights across related facts (**L2**). Saved **Profiles (L3)** capture durable personal context and keep answers to specific questions current. The **Library** stores documents, code and images as individual **Resources**. OAM keeps them as separate evidence and can retrieve them alongside learned memory.

Recall returns cited context for your agent. Fast, Normal and Deep default to **8,000**, **12,000** and **16,000** tokens. For requests that omit `recall_level`, OAM uses the collection’s saved mode or inherits `search.default_recall_level` from the server (Fast by default). An explicit request takes precedence. [Collection settings](docs/memory-web-ui.md)

[Memory and retrieval design](docs/indexing-retrieval.md) · [Architecture](docs/architecture.md) · [Configuration](configs/README.md)

## Performance & Accuracy

![LongMemEval S pass rates and context sizes, Chinese Chat Memory Benchmark 1.0 accuracy and retrieval times, BEAM-10M scores and passes, and ViDoRe V3 Finance English PDF scores and retrieval times](docs/assets/memory-performance.svg)

To keep evaluation costs down, I used DeepSeek Flash to extract memories and MiniMax M3.1 Flash to answer and judge questions on LongMemEval S and BEAM-10M.

### LongMemEval S (LME-500)

OAM scored **476/500 (95.2%)** at an **8,000-token cap**. OAM's Fast full-text search (FTS) and BM25 run averaged **7,990** saved context tokens versus Hindsight's published **43,125** at **473/500 (94.6%)**. OAM's 18k Normal FTS run scored **478/500 (95.6%)**. The 8k run used a benchmark adapter over retained L1 indexes and **29.8% less context** than the 18k run on average. [LME-500 method and results](docs/benchmarks/lme500-20261122.md) · [Dated OAMB run](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/lme500-20261122)

### Chat Memory Benchmark 1.0 (Chinese)

OAM passed **93.00% (664/714)** of the questions about six simulated users’ Chinese conversations. The [December 18 evaluation](docs/benchmarks/chat-memory-20261218.md) now includes grades for all 714 original answers. On the same questions, OpenViking 0.5.2.1 scored **77.73%** and Hindsight 1.2.0 scored **71.85%**. DeepSeek Flash graded OAM’s answers. Codex provided the initial grades for the other two systems. [Scoring details](docs/benchmarks/chat-memory-20261218.md#5-evaluation-method) · [Published scores](https://github.com/Ornn8/chat-memory-benchmark/blob/bf16944da69146644d87984f2772f1256a974354/results/2026-11-04.md) · [Versions and settings](https://github.com/Ornn8/chat-memory-benchmark/blob/bf16944da69146644d87984f2772f1256a974354/docs/tested-configurations.md)

During the evaluation, we fixed four retrieval bugs. Targeted rechecks raised the incremental score to **668/714 (93.56%)**. To limit costs, we did not rerun all 714 questions, so we report **664/714 (93.00%)** from the original answers.

### BEAM-10M

OAM earned **84.49% mean rubric credit** and **178/200 passes** with a **12,000-token retrieval context cap**. The evaluation covers all 200 questions across ten histories at the 10-million-token scale. [BEAM-10M method and results](docs/benchmarks/beam10m-20261127.md) · [Dated OAMB run](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/beam10m-20261127)

Past.dev published **85.03%** using GPT-5.6 Luna. But models do affect the scores! For a fair comparison, we replayed all 200 questions using Past.dev’s saved retrieval. It earned **80.54% mean rubric credit** and **172/200 passes** with a 12,000-token context cap and adaptive MiniMax M3.1 Flash for answering and judging. OAM’s score was **3.95 percentage points** higher than this Past.dev replay score. [Past.dev leaderboard](https://past.dev/benchmarks/beam) · [OAMB comparison methodology](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/beam10m-20261127/README.md) · [Matched replay details](docs/benchmarks/beam10m-20261127.md#beam-10m-matched-replay)

### ViDoRe V3 Finance English

On **309 queries** over **2,942 PDF pages**, OAM scored **74.77% nDCG@10** and **79.10% Recall@10**. Hindsight’s published PDF scores were **74.78%** and **78.56%**, respectively. The 95th-percentile retrieval time was **4.63 s** for OAM and **6.21 s** for Hindsight. [ViDoRe PDF results and methodology](docs/benchmarks/vidore-v3-finance-en-20261129.md) · [Dated OAMB run](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/vidore-v3-finance-en-20261129)

## Why I started OAM

I loved watching Doraemon as a kid. These days, AI might help each of us build a Doraemon of our own. I’d like mine to pick out what’s worth remembering for the long term. I want it to know me well enough to give me surprising and useful reminders. It is a digital companion now, though maybe one day it could have a body, too.

In March 2026, I began using OpenClaw as my personal agent. I tried its built-in memory, then TencentDB Agent Memory, OpenViking, Mem0, and Hindsight. At first, I just wanted to help improve the systems I was using.

**I started by sending pull requests.** I spent many hours reading code, opening issues, and working on changes for several of those projects. Some of my pull requests were merged. Over time, though, I realized how little say I had in where those projects were headed. I began to wonder what I’d build if I could make those decisions myself.

In August and September 2026, I spent a month of my spare time comparing Hindsight, Mem0, and OpenViking for [Open Agent Memory Benchmark](https://github.com/rocke2020/open-agent-memory-benchmark). Hindsight surprised me with its retrieval accuracy. I also admired the design of OpenViking and other agent memory systems. That evaluation convinced me to build OAM. I began using it daily with OpenClaw in September and later switched to DeepSeek Harness.

Sometimes, looking through OAM’s memories, entities, and insights helps me notice things about myself that I’d missed. I also found that a single extracted fact often captures both what happened and why, so I leave causal links off by default.

## Wait, what are you selling me?

Nothing. I built OAM because I wanted the best possible memory plugin with agents. I used OpenClaw’s built-in memory, Hindsight, OpenViking, Mem0, gbrain and TencentDB Agent Memory. I also read the docs for other agent memory projects. I learned a lot from them. None of the systems I tried really met my needs.

I wanted a fully open-source memory engine that could find the right memories quickly while keeping token use low. That’s why I called it Open Agent Memory. If I take OAM in a direction you disagree with, you can fork it and release the version you want under your own name and branding.

## Documentation & Development

Browse the [English documentation](docs/README.md) or [Simplified Chinese documentation](docs/zh/README.md).

| Goal | Guide |
| --- | --- |
| Deploy or upgrade OAM | [Kubernetes YAML](deploy/k8s/README.md) · [Helm](deploy/helm/README.md) · [Docker Compose](deploy/docker/README.md) |
| Store and recall through HTTP | [Quickstart](docs/quickstart.md) · [API reference](docs/api.md) |
| Add memory to an agent | [Integration examples](examples/README.md) |
| Configure providers and operate the service | [Operations](docs/operations.md) |
| Understand verified behavior and limits | [Acceptance](docs/acceptance.md) · [Release notes](docs/releases/0.4.0.md) |
| Build, test or contribute | [Contributing](CONTRIBUTING.md) · [Release procedure](docs/releasing.md) |

Multiple stateless API replicas and workers can share one PostgreSQL database for source data, indexes and queued work. Database high availability depends on how you configure replication and failover in PostgreSQL. OAM’s replica tests ran on a single host. Multi-host operation and database failover remain unverified.

Future work includes smoother onboarding, lower indexing and answer-context token usage, shared Resource ownership, the Python SDK, a hosted service and OIDC/LDAP support. Share setup and retrieval feedback in [Discussions](https://github.com/rocke2020/open-agent-memory/discussions/1).

## Acknowledgments

OAM is informed by open-source work from [Hindsight](https://github.com/vectorize-io/hindsight), [OpenViking](https://github.com/volcengine/OpenViking), [Mem0](https://github.com/mem0ai/mem0), [MemOS](https://github.com/MemTensor/MemOS), [TencentDB Agent Memory](https://github.com/TencentCloud/TencentDB-Agent-Memory) and [gbrain](https://github.com/garrytan/gbrain). We thank the [Chat Memory Benchmark](https://github.com/Ornn8/chat-memory-benchmark), [LongMemEval](https://github.com/xiaowu0162/LongMemEval), [BEAM](https://github.com/mohammadtavakoli78/BEAM), and [ViDoRe V3](https://huggingface.co/collections/vidore/vidore-benchmark-v3) authors and contributors. See [full acknowledgments](ACKNOWLEDGMENTS.md) and [third-party notices](THIRD_PARTY.md).

## License

[MIT License](LICENSE).
