# Open Agent Memory
[English](README.md) | [简体中文](README_CN.md) | [日本語](README_JA.md)

[Install OAM](#install-oam) · [Quick Start](#quick-start) · [Performance](#performance--accuracy) · [Integrations](#connect-your-agent) · [Documentation](docs/README.md) · [Releases](https://github.com/rocke2020/open-agent-memory/releases)

Open Agent Memory (OAM) is a self-hosted, open-source memory engine for AI agents. It learns useful facts, preferences as you work with your agents, retrieve relevant information from your documents as external knowledge resources, and build insights and profiles which are easier to review and reuse.

## What's OAM

- **OAM doest not sell cloud services.** You can use at your hosts for personal agent with built-in VLM embedder and DB locally, or with external embedder and DB for the multi-node deployment for commercial usage. You own your data and models.
- **Accurate, fast, and economical** OAM scored 95.2% (476/500) on LongMemEval S with an 8,000-token context cap of retrieved context per question, with DeepSeek 4.1 Flash to extract memories and MiniMax M3.1 Flash to answer and judge the questions. OAM is practical. For example, daily use and benchmarking led me to leave causal links off by default to keep context small and retrieval fast.
- **Rich support on documents.** OAM support various documents types as knowledge resources.
- **Open.** Source code is MIT licensed.

## Why I started OAM

I loved watching Doraemon as a kid. These days, AI might help each of us build a Doraemon of our own. I’d like mine to pick out what’s worth remembering for the long term. I want it to know me well enough to give me surprising and useful reminders. It is a digital companion now, though maybe one day it could have a body, too.

In March 2026, I started using OpenClaw as my personal agent. I tried OpenClaw’s built-in memory first, then TencentDB Agent Memory, OpenViking, Mem0, and Hindsight. Curiosity about how these systems worked led me to open issues and contribute pull requests.

In August and September 2026, I spent a month of my spare time to make a small evaluation on Hindsight, Mem0, and OpenViking to give each system a fair test. Hindsight surprised me with its retrieval accuracy. I also admired the design of OpenViking and other agent memory systems. [Open Agent Memory Benchmark](https://github.com/rocke2020/open-agent-memory-benchmark)

This evaluation led me to build OAM. I began using OAM daily with OpenClaw in September 2026 and later switched to DeepSeek Harness. Sometimes, looking through the memories, entities, and insights in OAM helps me notice things about myself that I’d missed. I watch that the extracted chunks of facts often already self-contain both the event and its reason, so I leave causal links off by default.

I keep in mind the boundary of agent and agent memories. OAM retrieves the evidences and entities, generate insights and profiles; the agent decides whether to search again. If the first search leaves an important “why” unanswered, the agent can decide what it needs to know and search memory again by generating a more focused question in its ReAct loop.

## Wait, what are you selling me?

Nothing. I built OAM because I wanted the best possible memory plugin with agents. I used OpenClaw’s built-in memory, Hindsight, OpenViking, Mem0, and TencentDB Agent Memory. I also read the docs for other agent memory projects. I learned a lot from them and from gbrain. None of the systems I tried met my needs.

I wanted a fully open-source memory engine with fast recall and self-hosting. That’s why I called it Open Agent Memory. If I take OAM in a direction you disagree with, you can fork it and release the version you want under your own name and branding.

## Performance & Accuracy

![LongMemEval S pass rates and context sizes, BEAM-10M scores and passes, and ViDoRe V3 Finance English PDF scores and 95th-percentile retrieval times](docs/assets/memory-performance.svg)

To keep evaluation costs down, I used DeepSeek Flash to extract memories and MiniMax M3.1 Flash to answer and judge questions on LongMemEval S and BEAM-10M.

### LongMemEval S (LME-500)

OAM scored **476/500 (95.2%)** at an **8,000-token cap**. OAM's Fast full-text search (FTS) and BM25 run averaged **7,990** saved context tokens versus Hindsight's published **43,125** at **473/500 (94.6%)**. OAM's 18k Normal FTS run scored **478/500 (95.6%)**. The 8k run used a benchmark adapter over retained L1 indexes and **29.8% less context** than the 18k run on average. [LME-500 method and results](docs/benchmarks/lme500-20261122.md) · [Dated OAMB run](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/lme500-20261122)

### BEAM-10M

Plain Normal recall earned **84.49% mean rubric credit** and **178/200 passes** with a **12,000-token retrieval context cap**. The evaluation covers all 200 questions across ten histories at the 10-million-token scale. [BEAM-10M method and results](docs/benchmarks/beam10m-20261127.md) · [Dated OAMB run](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/beam10m-20261127)

Past.dev published **85.03%** using GPT-5.6 Luna. To compare retrieval under the same conditions, we replayed all 200 questions with the same prompts, scoring rules, 12,000-token cap and adaptive MiniMax M3.1 Flash for answering and judging. OAM’s experimental Normal retrieval scored **85.49% (180/200)** and Past.dev’s capped saved retrieval scored **80.54% (172/200)**. OAM led by **4.95 percentage points**, averaging **11,973** context tokens versus **10,142**. [Past.dev leaderboard](https://past.dev/benchmarks/beam) · [OAMB comparison methodology](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/beam10m-20261127/README.md) · [Matched replay details](docs/benchmarks/beam10m-20261127.md#beam-10m-matched-replay)

### ViDoRe V3 Finance English

On **309 queries** over **2,942 PDF pages**, OAM scored **74.77% nDCG@10** and **79.10% Recall@10**. Hindsight’s published PDF scores were **74.78%** and **78.56%**, respectively. The 95th-percentile retrieval time was **4.63 s** for OAM and **6.21 s** for Hindsight. [ViDoRe PDF results and methodology](docs/benchmarks/vidore-v3-finance-en-20261129.md) · [Dated OAMB run](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/vidore-v3-finance-en-20261129)

## Install OAM

For a new local installation, build OAM from this checkout. This setup is planned for v0.3.2. Docker publishes OAM on your computer's loopback interface. Choose a user ID such as `dsh-personal` when connecting an agent. OAM creates the collection when you first save a conversation or Resource for that user. Keep an installation without API authentication on a trusted machine and leave the published port on loopback.

### Docker Image Variants

| Image | PostgreSQL | Semantic embeddings | Default API authentication | Setup |
| --- | --- | --- | --- | --- |
| `open-agent-memory-standalone` | Bundled PostgreSQL with pgvector | Bundled EmbeddingGemma 2 or an external endpoint | None on a fresh installation | [Build and run below](#1-prepare-your-settings) |
| `open-agent-memory` | Separate PostgreSQL with pgvector | Separately configured embedding service | Per-user API key | [Docker Compose](deploy/README.md#1-prepare-configuration) |

### 1. Prepare your settings

From the checkout containing this guide, copy the settings template, and set the URL, model and key for a generation endpoint that accepts text and images. The bundled image handles embeddings locally. To use your own embedding endpoint, see the [standalone deployment guide](deploy/README.md#5-run-the-standalone-image).

```bash
cp deploy/standalone/.env.example deploy/standalone/.env
```

Leave `OAM_ROOT_API_KEY` unset for local use. Set it to a private random value before initializing a fresh database if you want a shared bearer. Use the same bearer in each client. Model provider keys are still required by your provider and indexing may incur provider charges.

### 2. Start OAM

Run these commands from the checkout root.

```bash
docker build --target runtime -t open-agent-memory:local .
docker build --build-arg OAM_IMAGE=open-agent-memory:local -f deploy/standalone/Dockerfile -t open-agent-memory-standalone:local .
docker run -d --name oam --restart unless-stopped --stop-timeout 120 \
  --env-file deploy/standalone/.env -p 127.0.0.1:17333:17333 \
  -v oam-data:/var/lib/postgresql open-agent-memory-standalone:local
```

When `docker ps` shows `oam` as healthy, continue below. The `oam-data` volume stores your memories.

## Quick Start

### 1. Choose a user ID

Use `dsh-personal` for your first collection. Reuse the same address and ID across sessions or clients that should draw from the same memory.

### 2. Install the DSH plugin

In the DeepSeek Harness (DSH) plugin manager, install the local `integrations/dsh` folder from this checkout and enable it in your private profile. Set the variables below on the DSH host. If you enabled shared-key access, also set `OAM_DSH_API_KEY` to that key. Restart the profile after setting its environment. [DSH connection settings](integrations/dsh/README.md#connect-to-an-existing-oam-server)

```dotenv
OAM_DSH_URL=http://127.0.0.1:17333
OAM_DSH_USER_ID=dsh-personal
```

DSH selects its own chat model. For a mainland setup, you can use the **DeepSeek API** card in **Settings → Models** with your DeepSeek API key.

### 3. Save and recall a memory

Tell DSH “Remember that I prefer vegetarian meals and train travel.” Let the turn finish and allow about three minutes for batching, plus indexing time. Open a **new chat** and ask “What are my food and travel preferences?” Look for both preferences and a citation to the earlier conversation. Open the [Memory Inspector](http://127.0.0.1:17333/ui/) and choose the `dsh-personal` collection to read the original source, or run the [HTTP example](docs/quickstart.md).

## Released 0.3.1 image and plugins

Use the following steps with the published `oam-standalone:0.3.1` image and DSH plugin 0.3.2. These artifacts require the user-key setup below.

### Prepare the released image settings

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

### Start the released image

Choose one download route in Bash and keep the same shell for the DSH plugin step.

**Mainland China** · [Docker Proxy](https://dockerproxy.net/docs) · [npmmirror](https://npmmirror.com/)

```bash
OAM_IMAGE=ghcr.dockerproxy.net/rocke2020/oam-standalone:0.3.1
OAM_NPM_REGISTRY=https://registry.npmmirror.com
```

If the image download times out, set `OAM_IMAGE=ghcr.1ms.run/rocke2020/oam-standalone:0.3.1` and retry. [1ms mirror](https://1ms.run/guide/temp)

**Global**

```bash
OAM_IMAGE=ghcr.io/rocke2020/oam-standalone:0.3.1
OAM_NPM_REGISTRY=https://registry.npmjs.org
```

From the directory containing `oam.env`, pull the image and start the service with one command.

```bash
docker run -d --name oam --restart unless-stopped --stop-timeout 120 \
  --env-file oam.env -p 127.0.0.1:17333:17333 \
  -v oam-data:/var/lib/postgresql "${OAM_IMAGE}@sha256:319969d5f90fd1b37155f7e6d6ba0a19ef6c25db08205a947216db820e1ea261"
```

When `docker ps` shows `oam` as healthy, continue to [Create a user key](#create-a-user-key). The `oam-data` volume stores your memories. Indexing uses your configured models and may incur provider charges.

### Create a user key

With OAM healthy, run this once in the same directory using Bash, `curl` and Node.js. It creates the `dsh-personal` user and saves its key in a private file for future launches.

```bash
(
  set -euo pipefail
  umask 077
  test ! -e dsh.env || exit 0
  url=http://127.0.0.1:17333
  admin=$(sed -n 's/^OAM_ROOT_API_KEY=//p' oam.env)
  key=$(curl -fsS "$url/v1/users" -H "Authorization: Bearer $admin" \
    -H 'Content-Type: application/json' -d '{"user_id":"dsh-personal"}' |
    node -p 'JSON.parse(require("node:fs").readFileSync(0, "utf8")).secret.trim()')
  test -n "$key"
  printf 'export OAM_DSH_URL=%s\nexport OAM_DSH_USER_ID=dsh-personal\nexport OAM_DSH_API_KEY=%s\n' "$url" "$key" > dsh.env
)
```

### Install the released DSH plugin

Add the plugin to your private DeepSeek Harness (DSH) Web profile. If you need `pnpm`, run `npm install -g pnpm@10 --registry="$OAM_NPM_REGISTRY"` first. Stop any running instance of this profile before relaunching it from this shell.

```bash
dsh plugin --profile web add --save-exact @rocke-dong/oam-dsh@0.3.2 --registry="$OAM_NPM_REGISTRY"
. ./dsh.env
dsh web
```

On later launches, load `dsh.env` again before starting DSH. If you run DSH as a service, give it the three variables in that file and restart it.

DSH selects its own chat model. For a mainland setup, you can use the **DeepSeek API** card in **Settings → Models** with your DeepSeek API key.

## Connect Your Agent

Connect your client to the running OAM address with the same user ID. For a fresh local source installation, use the source plugins below. If you enabled a shared bearer, give it to the client as its API key. For an existing keyed deployment, use its user-scoped key. In a fresh chat, ask your agent to recall your travel and food preferences.

| Agent or application | Integration |
| --- | --- |
| Claude Code or Cursor | [MCP server and client configuration](integrations/mcp/README.md#source-installation), Node.js 22+ |
| OpenClaw | [Plugin installation](integrations/openclaw/README.md#source-installation), with automatic recall and eligible capture |
| DeepSeek Harness (DSH) | [Install the plugin](#2-install-the-dsh-plugin) |
| Your own application | [Copyable HTTP example](docs/quickstart.md) and [API reference](docs/api.md) |

For a source build where DSH Web starts OAM with local embeddings, see the [DSH personal setup guide](integrations/dsh/README.md#personal-setup-in-dsh-web).

## See What Your Agent Remembers

![Memory Inspector showing recalled evidence and its original source](docs/assets/inspect-memory.png)

The Inspector lets you browse retained sources, inspect recalled memories and citations, manage Resources, and create and refresh named Profiles. This screenshot uses synthetic demonstration data. [Inspector guide](docs/memory-web-ui.md)

## How Memory Works

OAM preserves original conversations (**L0**), extracts source-backed facts (**L1**), and builds supported Insights across related facts (**L2**). Saved **Profiles (L3)** capture durable personal context and keep answers to specific questions current. Document, code and image **Resources** remain separate evidence and can be retrieved alongside learned memory.

Recall defaults to **Fast** and returns cited context for your agent to use. Fast, Normal and Deep have default context limits of **8,000**, **16,000** and **24,000** tokens. Set `search.default_recall_level` in YAML to `fast`, `normal` or `deep` for API requests that omit `recall_level`. An explicit request mode takes precedence.

[Memory and retrieval design](docs/indexing-retrieval.md) · [Architecture](docs/architecture.md) · [Configuration](configs/README.md)

## v0.3.2

v0.3.2 makes it easier to follow citations and reopen retrieval results in the Inspector. It adds a PDF reader with page-by-page Markdown, timestamped audio evidence, and a standalone Docker image with PostgreSQL and local text and image embeddings.

See the [release notes](docs/releases/0.3.2.md) for the upgrade and verification scope. The [DSH and OpenClaw 0.3.2 plugins](https://github.com/rocke2020/open-agent-memory/releases/tag/plugins-v0.3.2) have their own release.

## Documentation & Development

Browse the [English documentation](docs/README.md) or [Simplified Chinese documentation](docs/zh/README.md).

| Goal | Guide |
| --- | --- |
| Deploy or upgrade OAM | [Docker Compose](deploy/README.md) |
| Store and recall through HTTP | [Quickstart](docs/quickstart.md) · [API reference](docs/api.md) |
| Add memory to an agent | [Integration examples](examples/README.md) |
| Configure providers and operate the service | [Operations](docs/operations.md) |
| Understand verified behavior and limits | [Acceptance](docs/acceptance.md) · [Release notes](docs/releases/0.3.2.md) |
| Build, test or contribute | [Contributing](CONTRIBUTING.md) · [Release procedure](docs/releasing.md) |

Future work includes smoother onboarding, lower indexing and answer-context token usage, and shared Resource ownership. The Python SDK, hosted service, database high availability and OIDC/LDAP support remain future work. Share setup and retrieval feedback in [Discussions](https://github.com/rocke2020/open-agent-memory/discussions/1).

## Acknowledgments

OAM is informed by open-source work from [Hindsight](https://github.com/vectorize-io/hindsight), [OpenViking](https://github.com/volcengine/OpenViking), [Mem0](https://github.com/mem0ai/mem0), [MemOS](https://github.com/MemTensor/MemOS), [TencentDB Agent Memory](https://github.com/TencentCloud/TencentDB-Agent-Memory) and [gbrain](https://github.com/garrytan/gbrain). We thank the [LongMemEval](https://github.com/xiaowu0162/LongMemEval) and [BEAM](https://github.com/mohammadtavakoli78/BEAM) authors and contributors. See [full acknowledgments](ACKNOWLEDGMENTS.md) and [third-party notices](THIRD_PARTY.md).

## License

[MIT License](LICENSE).
