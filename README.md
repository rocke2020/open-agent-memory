# Open Agent Memory

**Useful memory for everyday AI agents.**

[English](README.md) | [简体中文](README_CN.md) | [日本語](README_JA.md)

[![Open Agent Memory MCP server](https://glama.ai/mcp/servers/rocke2020/open-agent-memory/badges/score.svg)](https://glama.ai/mcp/servers/rocke2020/open-agent-memory)

[Get started](#quick-start) · [Performance](#performance--accuracy) · [Integrations](#connect-your-agent) · [Documentation](docs/README.md) · [Releases](https://github.com/rocke2020/open-agent-memory/releases)

Open Agent Memory (OAM) is a fully open-source memory engine for AI agents. It remembers useful facts, preferences and experiences across conversations, then retrieves relevant evidence with citations when your agent needs it.

## Why I started OAM

I loved watching Doraemon as a kid. These days, AI might help each of us build a Doraemon of our own. I’d like mine to pick out what’s worth remembering for the long term. I want it to know me well enough to give me surpursing and useful reminds. It is a digital companion now, though maybe one day it could have a body, too.

In March 2026, I started using OpenClaw as my personal agent. I tried OpenClaw’s built-in memory first, then TencentDB Agent Memory, OpenViking, Mem0, and Hindsight. Curiosity about how these systems worked led me to open issues and contribute pull requests.

In August and September 2026, I spent a month of my spare time to make a small evaluation on Hindsight, Mem0, and OpenViking to give each system a fair test. Hindsight surprised me with its retrieval accuracy. I also admired the design of OpenViking and other agent memory systems. [Open Agent Memory Benchmark](https://github.com/rocke2020/open-agent-memory-benchmark)

This evaluation let me build OAM, an open-source memory engine for personal agents. I began using OAM daily with OpenClaw in September 2026 and later switched to DeepSeek Harness. Sometimes, looking through the memories, entities, and insights in OAM helps me notice things about myself that I’d missed.

I keep in mind the boundary of agent and agent memories. OAM retrieves the evidences and entities, generate insights and profiles; the agent decides whether to search again and what to ask. For example, watching the memories OAM extracted, I found that mostly one fact already captured both an event and the reason. “I joined Beta in 2024 because Acme closed its lab” tells what happened and why. Splitting it into two records and linking them back together would give the agent the same evidence in a more complicated and scattered form. If the first search leaves an important “why” unanswered, the agent can decide what it needs to know and search memory again by generating a more focused question in its ReAct loop. Those observations, my daily use of OAM, and my evaluations on LongMemEval S and BEAM-10M led me to leave causal link extraction and retrieval off by default.

## Wait, what are you selling me?

Nothing. I built OAM for my own agents and shared it with the community. I used OpenClaw’s built-in memory, Hindsight, OpenViking, Mem0, and TencentDB Agent Memory. I also read the docs for other agent memory projects. I learned a lot from them and from gbrain. None of the systems I tried met my needs.

I wanted a fully open-source memory engine with fast recall and multi-node self-hosting. That’s why I called it Open Agent Memory. If I take OAM in a direction you disagree with, you can fork it and release the version you want under your own name and branding.

## Performance & Accuracy

![ViDoRe V3 Finance English and retrieval benchmarks: relevance scores, pass rate, rubric credit, and mean context tokens](docs/assets/memory-performance.svg)

OAM outscored the baselines shown on LongMemEval S and BEAM-10M on the same benchmark questions and metrics, using two of the lowest-priced vision-language models. **DeepSeek Flash** extracted memory facts for the LongMemEval S and BEAM-10M indexes. **MiniMax M3.1 Flash** answered and judged both OAM runs.

### LongMemEval S (LME-500)

OAM scored **476/500 (95.2%)** at an **8,000-token cap**. OAM's Fast full-text search (FTS) and BM25 run averaged **7,990** saved context tokens versus Hindsight's published **43,125** at **473/500 (94.6%)**. OAM's 18k Normal FTS run scored **478/500 (95.6%)**. The 8k run used a benchmark adapter over retained L1 indexes and **29.8% less context** than the 18k run on average. [LME-500 method and results](docs/benchmarks/lme500-20261122.md) · [Dated OAMB run](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/lme500-20261122)

### BEAM-10M

OAM earned **85.24% mean rubric credit** and **179/200 passes** with a **12,000-token retrieval context cap**. The November 27 evaluation covers all 200 questions across ten histories at the 10-million-token scale. It used OAM Normal recall with an experimental source recovery step in the evaluation harness. [BEAM-10M method and results](docs/benchmarks/beam10m-20261127.md) · [Dated OAMB run](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/beam10m-20261127)

OAM exceeded Past.dev's published **85.03%**, the highest score in its public BEAM-10M comparison, and led Hindsight's published **64.08%** by **21.16 percentage points and 32 passes**. OAM averaged **11,973** retrieved tokens versus Hindsight's **27,373**, or **56.26% fewer**. All three runs cover the full 200-question split. OAM used Past.dev's prompts and scoring rules. [Past.dev leaderboard](https://past.dev/benchmarks/beam) · [OAMB comparison methodology](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/beam10m-20261127/README.md)

**Matched Past.dev replay:** With the same 12,000-token cap, prompts, and MiniMax M3.1 Flash adaptive model for answering and judging, OAM scored **85.49% (180/200 passes)** versus **80.54% (172/200)** on Past.dev's saved retrieval. OAM led by **4.95 points** and used **11,973** mean context tokens versus **10,142**. [Matched replay details](docs/benchmarks/beam10m-20261127.md#beam-10m-matched-replay)

Scores can vary when answer and judge models are rerun. In a [same-input MiniMax example](docs/benchmarks/lme500-20261122.md#answer-and-judge-variability), one answer was correct and another was incorrect; this illustrates observed variability, not its frequency.

### ViDoRe V3 Finance English

On all **309 queries per format** across **2,942 pages**, OAM scored **72.61% nDCG@10 / 75.66% Recall@10** on Markdown and **74.77% / 79.10%** on PDF. The sum of the two scores led the published Hindsight result by **0.609 percentage points** on Markdown and **0.526** on PDF. Caller p95 was **2.205 vs 5.005 s** on Markdown and **4.631 vs 6.206 s** on PDF. OAM used native ranked Resource recall with an **8,000-token evidence cap**. [ViDoRe V3 Finance English method and results](docs/benchmarks/vidore-v3-finance-en-20261129.md) · [Dated OAMB run](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/vidore-v3-finance-en-20261129)

### LegalBench-RAG mini

OAM's document retrieval reached **88.45% character Recall@5**, compared with Hindsight's published **87.22%**. The score averages the share of annotated evidence characters recovered in the top five hits across **776 queries** over **714 documents**. The Agent Memory Benchmark formatter counted **3,702** mean context tokens for OAM and **3,821** for Hindsight. OAM used document-guided Normal recall with a **4,096-token native cap**. [LegalBench-RAG mini method and results](docs/benchmarks/legalbench-ragmini-20261125.md) · [Dated OAMB run](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/legalbench-ragmini-20261125)

[Benchmark results and methodology](docs/benchmarks.md) · [OAMB results index](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/README.md)

## What you can do with OAM

- **Remember across sessions.** Retain useful preferences, decisions and experiences so your agent can use them in a new conversation.
- **Check the evidence.** Recalled memories link back to original source messages. Browse and remove memory through the Memory Inspector.
- **Search conversations and documents together.** Recall relevant learned memory alongside cited source files, Office documents, PDFs, images and web snapshots. [Resource formats and imports](docs/api.md#3-retain-and-recall)
- **Keep multiple saved Profiles.** Use the Default Profile for personalization and add named Profiles that answer ongoing questions from memory. Refresh them manually or automatically. [Profiles guide](docs/profiles.md)
- **Own your data and models.** Self-host with PostgreSQL/pgvector, configure your own endpoints, and control the recall context budget.

## Quick Start

Using DSH Web? The personal setup in the source build asks for only your DeepSeek API key and runs embeddings locally. [Set up personal memory in DSH](integrations/dsh/README.md#personal-setup-in-dsh-web)

### Docker Image Variants

| Image | PostgreSQL | Semantic embeddings | Use it for | Setup |
| --- | --- | --- | --- | --- |
| `open-agent-memory` | Separate PostgreSQL with pgvector | Separately configured embedding service | Deployments where you manage the supporting services | [Docker Compose](#1-prepare-your-settings) |
| `open-agent-memory-standalone` | Bundled PostgreSQL 18.7 with pgvector | Bundled EmbeddingGemma 2 Text-Vision (440M parameters, 768 dimensions, 4-bit ONNX on CPU) | Single-container local installation | [Build from source](deploy/README.md#5-run-the-standalone-image) |

For either image, configure a generation endpoint that accepts text and image inputs. The Compose setup below also requires **Docker with Compose**, **Git**, and an OpenAI-compatible embedding endpoint. Indexing uses the configured models and may incur provider charges.

### 1. Prepare your settings

```bash
git clone https://github.com/rocke2020/open-agent-memory.git
cd open-agent-memory
cp deploy/.env.example deploy/.env
```

Edit `deploy/.env`:

- Set `VLM_BASE_URL`, `VLM_API_KEY`, `VLM_MODEL` and `OAM_EMBEDDING_URL`, `OAM_EMBEDDING_KEY`, `OAM_EMBEDDING_MODEL` to your provider settings.
- Set each database password and `OAM_ROOT_API_KEY` to a separate random value; generate each with `openssl rand -hex 24`.
- The default embedding dimension is **1024**. If your endpoint returns a different supported size, set `index.embedding_dimensions` in `deploy/oam.yaml` **before initialization**. See [model configuration](docs/operations.md#1-configuration).

### 2. Start OAM

```bash
docker compose --env-file deploy/.env -f deploy/compose.yaml up -d --wait postgres
docker compose --env-file deploy/.env -f deploy/compose.yaml run migrate
docker compose --env-file deploy/.env -f deploy/compose.yaml exec -T postgres psql -U postgres -d oam -f /bootstrap/runtime-roles.sql
docker compose --env-file deploy/.env -f deploy/compose.yaml up -d --wait api worker
```

Stop if a command fails and resolve the reported error before continuing. The Compose file selects the **v0.3.1** image for Linux AMD64 or ARM64. See the [deployment guide](deploy/README.md) for ports, model servers on your host, source builds and replica setup.

### 3. Store and recall your first memory

Open the **Memory Inspector at <http://127.0.0.1:17333/ui/>**. Follow [Create your personal collection](docs/start-here.md#2-create-your-personal-collection), then [Store and recall a preference](docs/start-here.md#3-store-and-recall-a-preference): create a user key, retain a small preference, wait for indexing, and retrieve it with citations.

Your first success is a recalled preference whose citation leads to the original message. Then connect your agent and ask it to use that preference in a fresh session.

**[Complete first-memory walkthrough →](docs/start-here.md)**

## Connect Your Agent

Start the service and create a user key first. Client packages connect to OAM; they do not start the server.

| Agent or application | Integration |
| --- | --- |
| Claude Code or Cursor | [MCP server and client configuration](integrations/mcp/README.md#release-archive-installation), Node.js 22+ |
| OpenClaw | [Plugin installation](integrations/openclaw/README.md#release-archive-installation), with automatic recall and eligible capture |
| DeepSeek Harness (DSH) | [DSH plugin](integrations/dsh/README.md#release-archive-installation) |
| Your own application | [Copyable HTTP example](docs/quickstart.md) and [API reference](docs/api.md) |

## See What Your Agent Remembers

![Memory Inspector showing recalled evidence and its original source](docs/assets/inspect-memory.png)

The Inspector lets you browse retained sources, inspect recalled memories and citations, manage Resources, and create and refresh named Profiles. This screenshot uses synthetic demonstration data. [Inspector guide](docs/memory-web-ui.md)

## How Memory Works

OAM preserves original conversations (**L0**), extracts source-backed facts (**L1**), and builds supported Insights across related facts (**L2**). Saved **Profiles (L3)** capture durable personal context and keep answers to specific questions current. Document, code and image **Resources** remain separate evidence and can be retrieved alongside learned memory.

Recall defaults to **Fast** and returns cited context for your agent to use. Fast, Normal and Deep have default context limits of **8,000**, **16,000** and **24,000** tokens. Set `search.default_recall_level` in YAML to `fast`, `normal` or `deep` for API requests that omit `recall_level`. An explicit request mode takes precedence.

[Memory and retrieval design](docs/indexing-retrieval.md) · [Architecture](docs/architecture.md) · [Configuration](configs/README.md)

## v0.3.1

v0.3.1 adds document collections, richer Resource formats and citations, and dedicated Inspector views for memories, Insights and documents. DSH and OpenClaw can preserve final assistant replies with completed human turns and save eligible scheduled output as separate Evidence Resources.

See the [release notes](docs/releases/0.3.1.md) for the upgrade and verification scope. The [DSH and OpenClaw 0.3.2 plugins](https://github.com/rocke2020/open-agent-memory/releases/tag/plugins-v0.3.2) have their own release.

## Documentation & Development

Browse the [English documentation](docs/README.md) or [Simplified Chinese documentation](docs/zh/README.md).

| Goal | Guide |
| --- | --- |
| Deploy or upgrade OAM | [Docker Compose](deploy/README.md) |
| Store and recall through HTTP | [Quickstart](docs/quickstart.md) · [API reference](docs/api.md) |
| Add memory to an agent | [Integration examples](examples/README.md) |
| Configure providers and operate the service | [Operations](docs/operations.md) |
| Understand verified behavior and limits | [Acceptance](docs/acceptance.md) · [Release notes](docs/releases/0.3.1.md) |
| Build, test or contribute | [Contributing](CONTRIBUTING.md) · [Release procedure](docs/releasing.md) |

Future work includes smoother onboarding, lower indexing and answer-context token usage, and shared Resource ownership. The Python SDK, hosted service, database high availability and OIDC/LDAP support remain future work. Share setup and retrieval feedback in [Discussions](https://github.com/rocke2020/open-agent-memory/discussions/1).

## Acknowledgments

OAM is informed by open-source work from [Hindsight](https://github.com/vectorize-io/hindsight), [OpenViking](https://github.com/volcengine/OpenViking), [Mem0](https://github.com/mem0ai/mem0), [MemOS](https://github.com/MemTensor/MemOS), [TencentDB Agent Memory](https://github.com/TencentCloud/TencentDB-Agent-Memory) and [gbrain](https://github.com/garrytan/gbrain). We thank the [LongMemEval](https://github.com/xiaowu0162/LongMemEval) and [BEAM](https://github.com/mohammadtavakoli78/BEAM) authors and contributors. See [full acknowledgments](ACKNOWLEDGMENTS.md) and [third-party notices](THIRD_PARTY.md).

## License

[Apache License 2.0](LICENSE).
