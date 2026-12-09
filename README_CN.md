# Open Agent Memory
[English](README.md) | [简体中文](README_CN.md) | [日本語](README_JA.md)

[快速开始](#快速开始) · [性能](#性能与准确率) · [接入 Agent](#接入你的-agent) · [文档](docs/zh/README.md) · [版本发布](https://github.com/rocke2020/open-agent-memory/releases)

Open Agent Memory（OAM）是一款可自行部署的开源 AI Agent 记忆引擎。你和 Agent 一起工作时，它会记住有用的事实和偏好，把你的文档作为外部知识来源，从中检索相关信息，还会生成便于查看和复用的洞察与画像。

## OAM 是什么？

- **OAM 不卖云服务。** 你可以用内置的多模态嵌入模型和数据库，在自己的机器上为个人 Agent 运行 OAM，也可以接入外部嵌入服务和数据库，为商业应用部署多个节点。数据和模型都由你掌控。
- **召回快，成本低。** 我做 OAM 看重实用，不想为了展示功能把系统做复杂。根据日常使用和基准评测的结果，我选择默认关闭因果图，以控制召回的上下文大小和延迟。
- **支持多种文档格式。** Agent 可以把这些文档作为知识资源，从中检索需要的信息。
- **开源。** 源码采用 Apache-2.0 许可证。

## 我为什么做 OAM

小时候，我很爱看《哆啦A梦》。现在有了 AI，也许我们每个人都能做一个自己的哆啦A梦。我希望它能分辨哪些事值得长期记住，也希望它足够了解我，能给我意想不到又确实有用的提醒。它现在是个数字伙伴，说不定有一天还会有自己的身体。

2026 年 3 月，我开始用 OpenClaw 当个人 Agent。我先试了它自带的记忆功能，后来又试了 TencentDB Agent Memory、OpenViking、Mem0 和 Hindsight。我对这些系统的工作原理很好奇，于是开始给这些项目提 issue、交 PR。

2026 年 8 月到 9 月间，我花了一个月的业余时间，对 Hindsight、Mem0 和 OpenViking 做了一次小规模评测，希望能公平地比较它们。Hindsight 的检索准确率让我很惊喜。我也很欣赏 OpenViking 和其他 Agent 记忆系统的设计。[Open Agent Memory Benchmark](https://github.com/rocke2020/open-agent-memory-benchmark)

这次评测促使我动手做了 OAM。2026 年 9 月，我开始每天在 OpenClaw 里用 OAM，后来换到了 DeepSeek Harness。有时，翻看 OAM 里的记忆、实体和洞察，我会发现自己以前没留意到的一面。我还发现，OAM 提取的一条事实往往已经说清了发生了什么、为什么会发生，所以我选择默认关闭因果链接。

我刻意控制记忆系统和 Agent的边界。OAM 负责检索证据和实体，生成洞察和画像。要不要再查一次，由 Agent 自己决定。如果第一次检索没能回答一个关键的“为什么”，Agent 可以在 ReAct 循环中判断还缺哪些信息，再带着更具体的问题查一次记忆。

## 等等，你这是要卖我什么？

什么都不卖。我做 OAM，是想让 Agent 用上尽可能好用的记忆插件。我用过 OpenClaw 自带的记忆功能、Hindsight、OpenViking、Mem0 和 TencentDB Agent Memory，也读过其他 Agent 记忆项目的文档。它们和 gbrain 都给了我不少启发。我试过的系统里，没有一个能满足我的需求。

我想要的是一个完全开源的记忆引擎，能快速召回，也能自己部署。所以我给它取名叫 Open Agent Memory。如果有一天你觉得我把 OAM 带偏了，可以 fork 源码，用自己的名字和品牌发布你想要的版本。

## 性能与准确率

![LongMemEval S 的通过率和上下文大小、BEAM-10M 的得分和通过题数，以及 ViDoRe V3 Finance English 的 PDF 检索得分](docs/assets/memory-performance.svg)

为了控制评测成本，我用 DeepSeek Flash 提取记忆，并在 LongMemEval S 和 BEAM-10M 上用 MiniMax M3.1 Flash 作答和评分。

### LongMemEval S（LME-500）

OAM 在 **8,000 tokens** 上限下获得 **476/500（95.2%）**。OAM 的 Fast 全文搜索（FTS）与 BM25 评测平均使用 **7,990** tokens 的已保存上下文，Hindsight 公布的 **473/500（94.6%）** 对应 **43,125** tokens。OAM 的 18k Normal FTS 评测得分为 **478/500（95.6%）**。8k 评测通过适配器复用已有 L1 索引，平均上下文比 18k 评测**少 29.8%**。[LME-500 方法及结果（英文）](docs/benchmarks/lme500-20261122.md) · [OAMB 日期归档](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/lme500-20261122)

### BEAM-10M

召回上下文上限为 **12,000 个 token** 时，OAM 按评分细则计算的平均得分为 **84.49%**，通过了 **178/200 题**。评测覆盖十段千万 token 规模会话的全部 200 道题。[BEAM-10M 方法及结果（英文）](docs/benchmarks/beam10m-20261127.md) · [OAMB 日期归档](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/beam10m-20261127)

这次评测沿用了 Past.dev 的提示词和评分规则。为了节省成本，我用 MiniMax M3.1 Flash 作答和评分。Past.dev 公布的平均得分是 **85.03%**，在这组公开的 BEAM-10M 结果中排名第一。选用的模型确实会影响得分！用同样的提示词，让 MiniMax M3.1 Flash 在自适应模式下根据 Past.dev 保存的检索结果重新作答并评分，得到的平均分是 **80.54%（通过 172/200 题）**。这次比较使用了相同的模型，OAM 高出 **3.95 个百分点**。OAM 和 Past.dev 的平均上下文长度分别为 **11,973** 和 **10,142** 个 token。[Past.dev 成绩表](https://past.dev/benchmarks/beam) · [OAMB 对比方法](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/beam10m-20261127/README.md) · [重放详情（英文）](docs/benchmarks/beam10m-20261127.md#beam-10m-matched-replay)

### ViDoRe V3 Finance English

这项评测包含 **309 条查询**，检索范围是 **2,942 页 PDF**。在 8,000 个 token 的证据上限下，OAM 的 **nDCG@10 为 74.77%**，**Recall@10 为 79.10%**。Hindsight 公布的 PDF 检索成绩分别为 **74.78%** 和 **78.56%**。OAM 和 Hindsight 的第 95 百分位检索耗时分别为 **4.63 秒**和 **6.21 秒**。[ViDoRe PDF 结果与评测方法（英文）](docs/benchmarks/vidore-v3-finance-en-20261129.md) · [OAMB 日期归档](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/vidore-v3-finance-en-20261129)

## 快速开始

使用 DSH 网页版？先从源码安装插件，并构建一次 OAM 个人版 Docker 镜像。然后打开 **设置 → 个人记忆**，输入 DeepSeek API 密钥并选择 **连接**。嵌入模型在本地运行。[DSH 设置指南](integrations/dsh/README_CN.md#在-dsh-网页中设置个人记忆)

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

1. 确认已安装 `curl` 和 `jq`，然后在 Bash 中[创建用户](docs/zh/start-here.md#2-创建个人记忆集合)。按提示输入 `deploy/.env` 中的根密钥。命令会把用户密钥保存在 `OAM_USER_API_KEY` 变量中。
2. 在同一个 Bash 会话中[运行偏好示例](docs/zh/quickstart.md#2-运行完整示例)。示例会保存一条消息，等待索引完成，再召回这条记忆。看看结果中是否包含素食和乘火车出行这两项偏好。
3. 打开 [Memory Inspector](http://127.0.0.1:17333/ui/)，用租户 `default`、你的用户 ID 和用户密钥连接。在 **检索** 中输入示例问题“What are my travel and food preferences?”（我的出行和饮食偏好是什么？）。选中一条结果，在 **来源消息** 中查看原文。

## 接入你的 Agent

用相同的用户 ID 和密钥将客户端连接到运行中的 OAM 服务。新开一段对话，让 Agent 回忆你的出行和饮食偏好。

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

OAM 保留原始会话（**L0**），抽取有来源支撑的事实（**L1**），再根据相关事实构建有证据支持的洞察（**L2**）。已保存的 **画像（L3）** 记录长期个人信息，并持续更新特定问题的答案。文档、代码和图片等 **资源（Resources）** 作为独立证据保留，可与学习记忆一起检索。

召回默认使用 **Fast**，并将带引用的上下文返回给 Agent。Fast、Normal 和 Deep 的默认上下文上限分别为 **8,000**、**16,000** 和 **24,000** tokens。可在 YAML 中将 `search.default_recall_level` 设为 `fast`、`normal` 或 `deep`，用于未指定 `recall_level` 的 API 请求。显式指定的模式优先。

[记忆与检索设计](docs/zh/indexing-retrieval.md) · [架构](docs/zh/architecture.md) · [配置](configs/README_CN.md)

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

[![Open Agent Memory MCP 服务](https://glama.ai/mcp/servers/rocke2020/open-agent-memory/badges/score.svg)](https://glama.ai/mcp/servers/rocke2020/open-agent-memory)

## 许可证

[Apache License 2.0](LICENSE)。
