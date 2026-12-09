# Open Agent Memory

**让日常 AI Agent 用好记忆。**

[English](README.md) | [简体中文](README_CN.md) | [日本語](README_JA.md)

[![Open Agent Memory MCP 服务](https://glama.ai/mcp/servers/rocke2020/open-agent-memory/badges/score.svg)](https://glama.ai/mcp/servers/rocke2020/open-agent-memory)

[快速开始](#快速开始) · [性能](#性能与准确率) · [接入 Agent](#接入你的-agent) · [文档](docs/zh/README.md) · [版本发布](https://github.com/rocke2020/open-agent-memory/releases)

Open Agent Memory（OAM）是完全开源的 AI Agent 记忆引擎。它跨会话记住有用的事实、偏好和经历，在 Agent 需要时召回相关证据并附上引用。

## 我为什么做 OAM

小时候，我很爱看《哆啦A梦》。现在有了 AI，也许我们每个人都能做一个自己的哆啦A梦。我希望它能分辨哪些事值得长期记住，也希望它足够了解我，能给我意想不到又确实有用的提醒。它现在是个数字伙伴，说不定有一天还会有自己的身体。

2026 年 3 月，我开始用 OpenClaw 当个人 Agent。我先试了它自带的记忆功能，后来又试了 TencentDB Agent Memory、OpenViking、Mem0 和 Hindsight。我对这些系统的工作原理很好奇，于是开始给这些项目提 issue、交 PR。

2026 年 8 月到 9 月间，我花了一个月的业余时间，对 Hindsight、Mem0 和 OpenViking 做了一次小规模评测，希望能公平地比较它们。Hindsight 的检索准确率让我很惊喜。我也很欣赏 OpenViking 和其他 Agent 记忆系统的设计。[Open Agent Memory Benchmark](https://github.com/rocke2020/open-agent-memory-benchmark)

这次评测促使我开始开发 OAM 这个面向个人 Agent 的开源记忆引擎。2026 年 9 月，我开始每天在 OpenClaw 里用 OAM，后来换到了 DeepSeek Harness。有时，翻看 OAM 里的记忆、实体和洞察，我会发现自己以前没留意到的一面。

我一直留意 Agent 和记忆系统各自该做什么。OAM 负责检索证据和实体，生成洞察和画像。要不要再查一次、接下来问什么，由 Agent 自己决定。审查 OAM 提取的记忆时，我发现，绝大部分情况一条事实就包含了事情的经过和原因。比如，“因为 Acme 关闭了实验室，我在 2024 年加入了 Beta。”这一条就说清了发生了什么，也交代了原因。把它拆成两条记录再连起来，Agent 看到的还是同一份证据，信息却更零散，理解起来也更费劲。如果第一次检索没能回答一个关键的“为什么”，Agent 可以在 ReAct 循环中判断还缺哪些信息，再带着更具体的问题查一次记忆。结合这些观察、我日常使用 OAM 的体验，以及在 LongMemEval S 和 BEAM-10M 上的评测，我决定默认关闭因果链接的提取和检索。

## 等等，你这是要卖我什么？

什么都不卖。我为自己的 Agent 做了 OAM，也把它开源给大家用。我用过 OpenClaw 自带的记忆功能、Hindsight、OpenViking、Mem0 和 TencentDB Agent Memory，也读过其他 Agent 记忆项目的文档。它们和 gbrain 都给了我不少启发。我试过的系统里，没有一个达到我的需求。

我想要的是一个完全开源的记忆引擎，能快速召回，也能在自己的多台机器上部署。所以我给它取名叫 Open Agent Memory。如果有一天你觉得我把 OAM 带偏了，可以 fork 源码，用自己的名字和品牌发布你想要的版本。

## 性能与准确率

![ViDoRe V3 Finance English 与其他检索基准：相关性得分、通过率、平均评分及平均上下文 tokens](docs/assets/memory-performance.svg)

在相同的基准题目和计分指标下，OAM 在 LongMemEval S 与 BEAM-10M 上的得分超过图中的对照结果，使用的是两款处于最低价位的视觉语言模型。**DeepSeek Flash** 负责 LongMemEval S 和 BEAM-10M 构建索引时的记忆事实提取，**MiniMax M3.1 Flash** 负责两项评测的回答和评判。

### LongMemEval S（LME-500）

OAM 在 **8,000 tokens** 上限下获得 **476/500（95.2%）**。OAM 的 Fast 全文搜索（FTS）与 BM25 评测平均使用 **7,990** tokens 的已保存上下文，Hindsight 公布的 **473/500（94.6%）** 对应 **43,125** tokens。OAM 的 18k Normal FTS 评测得分为 **478/500（95.6%）**。8k 评测通过适配器复用已有 L1 索引，平均上下文比 18k 评测**少 29.8%**。[LME-500 方法及结果（英文）](docs/benchmarks/lme500-20261122.md) · [OAMB 日期归档](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/lme500-20261122)

### BEAM-10M

OAM 在 **12,000 tokens** 的召回上下文上限下获得 **85.24% 的平均评分**，通过 **179/200 题**。11 月 27 日的评测覆盖十段千万 token 规模会话的全部 200 道题，使用 OAM Normal 召回，并在评测程序中加入实验性的原文恢复步骤。[BEAM-10M 方法及结果（英文）](docs/benchmarks/beam10m-20261127.md) · [OAMB 日期归档](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/beam10m-20261127)

OAM 超过了 Past.dev 在其公开 BEAM-10M 对照表中列出的最高分 **85.03%**，也比 Hindsight 公布的 **64.08%** 高 **21.16 个百分点**，多通过 **32 道题**。OAM 的召回上下文平均为 **11,973** tokens，Hindsight 为 **27,373**，减少 **56.26%**。三项评测都覆盖同样的 200 道题。OAM 使用 Past.dev 的提示词与计分规则。[Past.dev 成绩表](https://past.dev/benchmarks/beam) · [OAMB 对比方法](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/beam10m-20261127/README.md)

**与 Past.dev 的配对重放**采用同样的 12,000 tokens 上限、提示词和 MiniMax M3.1 Flash adaptive 回答与评判配置。OAM 为 **85.49%（通过 180/200 题）**，Past.dev 已保存的召回结果为 **80.54%（通过 172/200 题）**。OAM 高 **4.95 个百分点**，双方平均上下文分别为 **11,973** 和 **10,142** tokens。[配对重放详情](docs/zh/benchmarks.md#beam-10m-matched-replay)

重新运行回答与评判模型时，评分可能变化。在一个[输入相同的 MiniMax 实例](docs/zh/benchmarks.md#回答和评判的波动)中，一次回答正确，另一次回答错误；这展示了已观察到的波动，而非其发生频率。

### ViDoRe V3 Finance English

评测覆盖 **2,942 页**，每种格式均使用全部 **309 条查询**。OAM 在 Markdown 上的 nDCG@10 / Recall@10 为 **72.61% / 75.66%**，在 PDF 上为 **74.77% / 79.10%**。两项指标之和较 Hindsight 公布的结果分别高 **0.609 个百分点**和 **0.526 个百分点**。Markdown 的调用端 p95 延迟为 **2.205 秒对 5.005 秒**，PDF 为 **4.631 秒对 6.206 秒**。OAM 使用原生 Resource 排序召回，返回证据的上限为 **8,000 tokens**。[ViDoRe V3 Finance English 评测方法与结果](docs/benchmarks/vidore-v3-finance-en-20261129.md) · [OAMB 日期归档](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/vidore-v3-finance-en-20261129)

### LegalBench-RAG mini

OAM 文档检索的字符级 Recall@5 为 **88.45%**，Hindsight 公布的结果为 **87.22%**。评测覆盖全部 **776 条查询**和 **714 份文档**，按前五条结果平均召回的标注证据字符比例计分。按 Agent Memory Benchmark 的格式统计，OAM 和 Hindsight 的平均上下文分别为 **3,702** 和 **3,821** tokens。OAM 使用文档引导的 Normal 召回，原生上下文上限为 **4,096 tokens**。[LegalBench-RAG mini 方法及结果（英文）](docs/benchmarks/legalbench-ragmini-20261125.md) · [OAMB 日期归档](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/legalbench-ragmini-20261125)

[评测结果与方法](docs/zh/benchmarks.md) · [OAMB 评测结果索引](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/README.md)

## 用 OAM 能做什么

- **跨会话记忆。** 保存有用的偏好、决定和经历，让 Agent 在新会话中继续使用。
- **核对原始证据。** 召回的记忆可以追溯到原始消息。在 Memory Inspector 中浏览和删除记忆。
- **一起搜索会话与文档。** 同时召回相关的学习记忆、源代码、Office 文档、PDF、图片和网页快照，并打开对应的原始引文。[资源格式及导入方式](docs/zh/api.md)
- **保存多份画像。** 默认画像用于个性化，额外的具名画像根据记忆回答需要持续更新的问题。每份画像可手动或自动刷新。[画像指南](docs/zh/profiles.md)
- **掌控数据与模型。** 使用 PostgreSQL/pgvector 自托管，配置自己的模型端点，并控制召回上下文预算。

## 快速开始

使用 DSH 网页版时，可以选择源码版的个人记忆设置。只需填写 DeepSeek API 密钥，嵌入模型会在本地运行。[在 DSH 中设置个人记忆](integrations/dsh/README_CN.md#在-dsh-网页中设置个人记忆)

### Docker 镜像类型

| 镜像 | PostgreSQL | 语义向量 | 适用场景 | 安装方式 |
| --- | --- | --- | --- | --- |
| `open-agent-memory` | 单独运行的 PostgreSQL（含 pgvector） | 单独配置向量服务 | 自行管理配套服务的部署 | [Docker Compose](#1-准备配置) |
| `open-agent-memory-standalone` | 内置 PostgreSQL 18.7（含 pgvector） | 内置 EmbeddingGemma 2 文本与图像模型（4.40 亿参数，768 维，CPU 运行 4 位 ONNX 模型） | 本地单容器安装 | [从源码构建](deploy/README_CN.md#5-运行独立镜像) |

两种镜像都使用你配置的生成模型端点，该端点需支持文本和图片输入。下面的 Compose 部署还需要 **Docker 与 Compose**、**Git** 和兼容 OpenAI 的向量端点。索引会使用已配置的模型，可能产生服务商费用。

### 1. 准备配置

```bash
git clone https://github.com/rocke2020/open-agent-memory.git
cd open-agent-memory
cp deploy/.env.example deploy/.env
```

编辑 `deploy/.env`：

- 将 `VLM_BASE_URL`、`VLM_API_KEY`、`VLM_MODEL` 和 `OAM_EMBEDDING_URL`、`OAM_EMBEDDING_KEY`、`OAM_EMBEDDING_MODEL` 设为你的服务商配置。
- 为每个数据库密码和 `OAM_ROOT_API_KEY` 分别设置独立的随机值；每个值都可用 `openssl rand -hex 24` 生成。
- 默认 embedding 维度为 **1024**。如果端点返回其他受支持的维度，请在**初始化前**设置 `deploy/oam.yaml` 中的 `index.embedding_dimensions`。参见[模型配置](docs/zh/operations.md#1-配置)。

### 2. 启动 OAM

```bash
docker compose --env-file deploy/.env -f deploy/compose.yaml up -d --wait postgres
docker compose --env-file deploy/.env -f deploy/compose.yaml run migrate
docker compose --env-file deploy/.env -f deploy/compose.yaml exec -T postgres psql -U postgres -d oam -f /bootstrap/runtime-roles.sql
docker compose --env-file deploy/.env -f deploy/compose.yaml up -d --wait api worker
```

任何命令失败时，请先停止并解决报错，再继续下一步。Compose 文件选用 Linux AMD64 或 ARM64 的 **v0.3.1** 镜像。端口、宿主机上的模型服务、源码构建和副本配置见[部署指南](deploy/README_CN.md)。

### 3. 保存并召回第一条记忆

打开 **Memory Inspector：<http://127.0.0.1:17333/ui/>**。按照[创建个人记忆集合](docs/zh/start-here.md#2-创建个人记忆集合)和[保存并召回一项偏好](docs/zh/start-here.md#3-保存并召回一项偏好)操作：创建用户密钥、保存一条简单偏好、等待索引完成，再召回带引用的记忆。

第一次成功的标志是：召回了一项偏好，而且引用可以追溯到原始消息。随后接入 Agent，在新会话中请它使用这项偏好。

**[首次记忆完整指南 →](docs/zh/start-here.md)**

## 接入你的 Agent

先启动服务并创建用户密钥。客户端包用于连接 OAM，不会启动服务端。

| Agent 或应用 | 接入方式 |
| --- | --- |
| Claude Code 或 Cursor | [MCP 服务与客户端配置](integrations/mcp/README_CN.md#通过发布归档安装)，需要 Node.js 22+ |
| OpenClaw | [插件安装](integrations/openclaw/README_CN.md#通过发布归档安装)，支持自动召回和符合条件的内容采集 |
| DeepSeek Harness（DSH） | [DSH 插件](integrations/dsh/README_CN.md#通过发布归档安装) |
| 自定义应用 | [可复制的 HTTP 示例](docs/zh/quickstart.md)和 [API 参考](docs/zh/api.md) |

## 查看 Agent 记住了什么

![Memory Inspector 展示召回证据及其原始来源](docs/assets/inspect-memory.png)

Inspector 可用于浏览已保存的来源、检查召回的记忆和引用、管理资源，以及创建和刷新具名画像。截图使用合成演示数据。[Inspector 指南](docs/zh/memory-web-ui.md)

## 记忆如何工作

OAM 保留原始会话（**L0**），抽取有来源支撑的事实（**L1**），再根据相关事实构建有证据支持的洞察（**L2**）。已保存的**画像（L3）**记录长期个人信息，并持续更新特定问题的答案。文档、代码和图片**资源（Resources）**作为独立证据保留，可与学习记忆一起检索。

召回默认使用 **Fast**，并将带引用的上下文返回给 Agent。Fast、Normal 和 Deep 的默认上下文上限分别为 **8,000**、**16,000** 和 **24,000** tokens。可在 YAML 中将 `search.default_recall_level` 设为 `fast`、`normal` 或 `deep`，用于未指定 `recall_level` 的 API 请求。显式指定的模式优先。

[记忆与检索设计](docs/zh/indexing-retrieval.md) · [架构](docs/zh/architecture.md) · [配置](configs/README_CN.md)

## v0.3.1

v0.3.1 新增文档集合、更丰富的资源格式与引用，以及 Inspector 中独立的记忆、洞察和文档视图。DSH 和 OpenClaw 可随已完成的用户轮次保留助手的最终回复，并将符合条件的定时任务输出单独保存为证据资源。

升级步骤和验证范围见[版本说明（英文）](docs/releases/0.3.1.md)。[DSH 和 OpenClaw 0.3.2 插件](https://github.com/rocke2020/open-agent-memory/releases/tag/plugins-v0.3.2)独立发布。

## 文档与开发

浏览[简体中文文档](docs/zh/README.md)或[英文文档](docs/README.md)。

| 目标 | 指南 |
| --- | --- |
| 部署或升级 OAM | [Docker Compose](deploy/README_CN.md) |
| 通过 HTTP 保存与召回 | [快速入门](docs/zh/quickstart.md) · [API 参考](docs/zh/api.md) |
| 为 Agent 接入记忆 | [接入示例](examples/README_CN.md) |
| 配置服务商并运维服务 | [运维](docs/zh/operations.md) |
| 了解已验证的行为与限制 | [验收](docs/zh/acceptance.md) · [版本说明（英文）](docs/releases/0.3.1.md) |
| 构建、测试或贡献 | [参与贡献（英文）](CONTRIBUTING.md) · [发布流程](docs/zh/releasing.md) |

后续工作包括更顺畅的入门体验、减少索引和回答上下文的 token 用量，以及共享资源所有权。Python SDK、托管服务、数据库高可用和 OIDC/LDAP 支持仍属于未来工作。欢迎在 [Discussions](https://github.com/rocke2020/open-agent-memory/discussions/1) 中分享配置和检索反馈。

## 致谢

OAM 参考了 [Hindsight](https://github.com/vectorize-io/hindsight)、[OpenViking](https://github.com/volcengine/OpenViking)、[Mem0](https://github.com/mem0ai/mem0)、[MemOS](https://github.com/MemTensor/MemOS)、[TencentDB Agent Memory](https://github.com/TencentCloud/TencentDB-Agent-Memory) 和 [gbrain](https://github.com/garrytan/gbrain) 的开源工作。感谢 [LongMemEval](https://github.com/xiaowu0162/LongMemEval) 和 [BEAM](https://github.com/mohammadtavakoli78/BEAM) 的作者与贡献者。详见[完整致谢](ACKNOWLEDGMENTS.md)和[第三方声明](THIRD_PARTY.md)。

## 许可证

[Apache License 2.0](LICENSE)。
