# Open Agent Memory
[English](README.md) | [简体中文](README_CN.md) | [日本語](README_JA.md)

[安装 OAM](#安装-oam) · [快速开始](#快速开始) · [性能](#性能与准确率) · [接入 Agent](#接入你的-agent) · [文档](docs/zh/README.md) · [版本发布](https://github.com/rocke2020/open-agent-memory/releases)

Open Agent Memory（OAM）是一款可自行部署的开源 AI Agent 记忆引擎。你和 Agent 一起工作时，它会记住有用的事实和偏好，把你的文档作为外部知识来源，从中检索相关信息，还会生成便于查看和复用的洞察与画像。

## OAM 是什么？

- **OAM 不卖云服务。** 你可以用内置的多模态嵌入模型和数据库，在自己的机器上为个人 Agent 运行 OAM，也可以接入外部嵌入服务和数据库，为商业应用部署多个节点。数据和模型都由你掌控。
- **准确、快速、省成本。** 在 LongMemEval S 上，每道题的检索上下文上限为 8,000 个 token，OAM 用 DeepSeek 4.1 Flash 提取记忆，用 MiniMax M3.1 Flash 作答和评分，获得了 95.2%（476/500）。我做 OAM 看重实用。比如，根据日常使用和基准评测的结果，我选择默认关闭因果链接，让检索上下文更短、召回更快。
- **支持多种文档格式。** OAM 可以将各种格式的文档作为知识资源。
- **开源。** 源码采用 MIT 许可证。

## 我为什么做 OAM

小时候，我很爱看《哆啦A梦》。现在有了 AI，也许我们每个人都能做一个自己的哆啦A梦。我希望它能分辨哪些事值得长期记住，也希望它足够了解我，能给我意想不到又确实有用的提醒。它现在是个数字伙伴，说不定有一天还会有自己的身体。

2026 年 3 月，我开始用 OpenClaw 当个人 Agent。我先试了它自带的记忆功能，后来又试了 TencentDB Agent Memory、OpenViking、Mem0 和 Hindsight。我对这些系统的工作原理很好奇，于是开始给这些项目提 issue、交 PR。

2026 年 8 月到 9 月间，我花了一个月的业余时间，对 Hindsight、Mem0 和 OpenViking 做了一次小规模评测，希望能公平地比较它们。Hindsight 的检索准确率让我很惊喜。我也很欣赏 OpenViking 和其他 Agent 记忆系统的设计。[Open Agent Memory Benchmark](https://github.com/rocke2020/open-agent-memory-benchmark)

这次评测促使我动手做了 OAM。2026 年 9 月，我开始每天在 OpenClaw 里用 OAM，后来换到了 DeepSeek Harness。有时，翻看 OAM 里的记忆、实体和洞察，我会发现自己以前没留意到的一面。我还发现，OAM 提取的一条事实往往已经说清了发生了什么、为什么会发生，所以我选择默认关闭因果链接。

我刻意控制记忆系统和 Agent 的边界。OAM 负责检索证据和实体，生成洞察和画像。要不要再查一次，由 Agent 自己决定。如果第一次检索没能回答一个关键的“为什么”，Agent 可以在 ReAct 循环中判断还缺哪些信息，再带着更具体的问题查一次记忆。

## 等等，你这是要卖我什么？

什么都不卖。我做 OAM，是因为我想使用可能是最好的 Agent 记忆插件。我用过 OpenClaw 自带的记忆功能、Hindsight、OpenViking、Mem0 和 TencentDB Agent Memory，也读过其他 Agent 记忆项目的文档。它们和 gbrain 都给了我不少启发。我试过的系统里，没有一个能满足我的需求。

我想要的是一个完全开源的记忆引擎，能快速召回，也能自己部署。所以我给它取名叫 Open Agent Memory。如果有一天你觉得我把 OAM 带偏了，可以 fork 源码，用自己的名字和品牌发布你想要的版本。

## 性能与准确率

![LongMemEval S 的通过率和上下文大小、BEAM-10M 的得分和通过题数，以及 ViDoRe V3 Finance English 的 PDF 检索得分和第 95 百分位检索耗时](docs/assets/memory-performance.svg)

为了控制评测成本，我用 DeepSeek Flash 提取记忆，并在 LongMemEval S 和 BEAM-10M 上用 MiniMax M3.1 Flash 作答和评分。

### LongMemEval S（LME-500）

OAM 在 **8,000 个 token** 上限下获得 **476/500（95.2%）**。OAM 的 Fast 全文搜索（FTS）与 BM25 评测平均使用 **7,990** 个 token 的已保存上下文，Hindsight 公布的 **473/500（94.6%）** 对应 **43,125** 个 token。OAM 的 18k Normal FTS 评测得分为 **478/500（95.6%）**。8k 评测通过适配器复用已有 L1 索引，平均上下文比 18k 评测**少 29.8%**。[LME-500 方法及结果（英文）](docs/benchmarks/lme500-20261122.md) · [OAMB 日期归档](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/lme500-20261122)

### BEAM-10M

召回上下文上限为 **12,000 个 token** 时，OAM 的普通 Normal 检索按评分细则计算的平均得分为 **84.49%**，通过了 **178/200 题**。评测覆盖十段千万 token 规模会话历史的全部 200 道题。[BEAM-10M 方法及结果（英文）](docs/benchmarks/beam10m-20261127.md) · [OAMB 日期归档](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/beam10m-20261127)

Past.dev 使用 GPT-5.6 Luna 公布的平均得分为 **85.03%**。为了在相同条件下比较检索结果，我们重放了全部 200 道题，两组都使用相同的提示词、评分规则和 12,000 token 的上下文上限，并用自适应模式的 MiniMax M3.1 Flash 作答和评分。OAM 实验版 Normal 检索的得分为 **85.49%（通过 180/200 题）**，Past.dev 已保存的检索结果在同一上限下得分为 **80.54%（通过 172/200 题）**。OAM 领先 **4.95 个百分点**，两者的平均上下文分别为 **11,973** 和 **10,142** 个 token。 [Past.dev 成绩表](https://past.dev/benchmarks/beam) · [OAMB 对比方法](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/beam10m-20261127/README.md) · [重放详情（英文）](docs/benchmarks/beam10m-20261127.md#beam-10m-matched-replay)

### ViDoRe V3 Finance English

这项评测包含 **309 条查询**，检索范围是 **2,942 页 PDF**。OAM 的 **nDCG@10 为 74.77%**，**Recall@10 为 79.10%**。Hindsight 公布的 PDF 检索成绩分别为 **74.78%** 和 **78.56%**。OAM 和 Hindsight 的第 95 百分位检索耗时分别为 **4.63 秒**和 **6.21 秒**。[ViDoRe PDF 结果与评测方法（英文）](docs/benchmarks/vidore-v3-finance-en-20261129.md) · [OAMB 日期归档](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/vidore-v3-finance-en-20261129)

## 安装 OAM

在本机全新安装时，从当前检出的源码构建 OAM。这种安装方式计划在 v0.3.2 提供。Docker 将 OAM 端口映射到本机环回地址。连接 Agent 时，选择一个用户 ID，例如 `dsh-personal`。首次为该用户保存会话或资源时，OAM 会创建对应的记忆集合。未启用 API 认证的实例只应在可信机器上运行，且端口应保持绑定到环回地址。

### Docker 镜像类型

| 镜像 | PostgreSQL | 语义嵌入 | 默认 API 认证 | 安装方式 |
| --- | --- | --- | --- | --- |
| `open-agent-memory-standalone` | 内置 PostgreSQL 和 pgvector | 内置 EmbeddingGemma 2 或外部端点 | 全新安装时无认证 | [按下文构建并运行](#1-准备配置) |
| `open-agent-memory` | 独立 PostgreSQL 和 pgvector | 单独配置嵌入服务 | 每用户 API 密钥 | [Docker Compose](deploy/README_CN.md#1-准备配置) |

### 1. 准备配置

在包含本指南的源码目录中复制配置模板，为支持文本和图像输入的生成端点设置 URL、模型名和密钥。单机镜像默认在本地生成嵌入向量。要使用自己的嵌入端点，请参阅[单机部署指南](deploy/README_CN.md#5-运行独立镜像)。

```bash
cp deploy/standalone/.env.example deploy/standalone/.env
```

本地使用时请留空 `OAM_ROOT_API_KEY`。如果需要共享 Bearer 密钥，请在初始化新数据库之前将其设为私有随机值，并在每个客户端使用同一密钥。模型服务商要求的密钥仍需提供，索引也可能产生服务商费用。

### 2. 启动 OAM

在源码仓库的根目录运行以下命令。

```bash
docker build --target runtime -t open-agent-memory:local .
docker build --build-arg OAM_IMAGE=open-agent-memory:local -f deploy/standalone/Dockerfile -t open-agent-memory-standalone:local .
docker run -d --name oam --restart unless-stopped --stop-timeout 120 \
  --env-file deploy/standalone/.env -p 127.0.0.1:17333:17333 \
  -v oam-data:/var/lib/postgresql open-agent-memory-standalone:local
```

等 `docker ps` 显示 `oam` 为 healthy 后继续。`oam-data` 卷用于保存你的记忆。

## 快速开始

### 1. 选择用户 ID

使用 `dsh-personal` 作为第一个记忆集合的用户 ID。需要共享同一份记忆的会话或客户端应使用相同的服务地址和用户 ID。

### 2. 安装 DSH 插件

在 DeepSeek Harness（DSH）的插件管理器中，从当前检出的源码安装本地 `integrations/dsh` 目录中的插件，并在你的私有配置中启用它。在运行 DSH 的主机上设置以下环境变量。如果启用了共享密钥认证，也将 `OAM_DSH_API_KEY` 设为该密钥。设置完成后重启该配置档。 [DSH 连接设置](integrations/dsh/README_CN.md#连接现有-oam-服务)

```dotenv
OAM_DSH_URL=http://127.0.0.1:17333
OAM_DSH_USER_ID=dsh-personal
```

DSH 自行选择用于对话的模型。在中国大陆使用时，可以在 **设置 → 模型** 中打开 **DeepSeek API** 卡片，并填写你的 DeepSeek API 密钥。

### 3. 保存并召回记忆

告诉 DSH：“记住我喜欢素食和坐火车旅行。”等本轮对话结束，预留约三分钟等待批处理，再等索引完成。打开一个**新会话**，问“我对饮食和旅行有什么偏好？”确认回答包含这两项偏好，以及对之前对话的引用。打开 [Memory Inspector](http://127.0.0.1:17333/ui/)，选择 `dsh-personal` 集合查看原始消息，也可以运行 [HTTP 示例](docs/zh/quickstart.md)。

## 已发布的 0.3.1 镜像与插件

以下步骤使用已发布的 `oam-standalone:0.3.1` 镜像和 0.3.2 版 DSH 插件。使用它们时，需要按下文创建用户密钥。

### 准备已发布镜像的配置

在运行 Docker 和 Agent 的计算机上，将以下设置保存为私有目录中的 `oam.env`。用 `openssl rand -hex 24` 生成 `OAM_ROOT_API_KEY`。在中国大陆使用时，把腾讯 TokenHub API 密钥填入两个服务商密钥字段。[腾讯模型目录](https://cloud.tencent.com/document/product/1823/130051)

```dotenv
OAM_ROOT_API_KEY=your-generated-administrator-key
VLM_BASE_URL=https://tokenhub.tencentmaas.com/v1
VLM_MODEL=deepseek/deepseek-flash
VLM_API_KEY=your-tokenhub-key
OAM_EMBEDDING_URL=https://tokenhub.tencentmaas.com/v1
OAM_EMBEDDING_MODEL=kinfra-text-embedding-0.6b
OAM_EMBEDDING_KEY=your-tokenhub-key
```

如使用腾讯云国际站（新加坡），请将两个 URL 都设为 `https://tokenhub-intl.tencentcloudmaas.com/v1`，并使用你的新加坡 API 密钥。你也可以提供自己的 OpenAI 兼容端点，分别用于支持文本和图像输入的生成服务，以及输出 1,024 维向量的嵌入服务。[国际站端点](https://www.tencentcloud.com/document/product/1300/78941) · [模型配置](docs/zh/operations.md#1-配置)

### 启动已发布的镜像

在 Bash 中选择一种下载方式，安装 DSH 插件时继续使用同一个 Shell 会话。

**中国大陆** · [Docker Proxy](https://dockerproxy.net/docs) · [npmmirror](https://npmmirror.com/)

```bash
OAM_IMAGE=ghcr.dockerproxy.net/rocke2020/oam-standalone:0.3.1
OAM_NPM_REGISTRY=https://registry.npmmirror.com
```

如果镜像下载超时，设置 `OAM_IMAGE=ghcr.1ms.run/rocke2020/oam-standalone:0.3.1` 后重试。[1ms 镜像站](https://1ms.run/guide/temp)

**全球**

```bash
OAM_IMAGE=ghcr.io/rocke2020/oam-standalone:0.3.1
OAM_NPM_REGISTRY=https://registry.npmjs.org
```

在包含 `oam.env` 的目录中，运行以下命令拉取镜像并启动服务。

```bash
docker run -d --name oam --restart unless-stopped --stop-timeout 120 \
  --env-file oam.env -p 127.0.0.1:17333:17333 \
  -v oam-data:/var/lib/postgresql "${OAM_IMAGE}@sha256:319969d5f90fd1b37155f7e6d6ba0a19ef6c25db08205a947216db820e1ea261"
```

等 `docker ps` 显示 `oam` 为 healthy 后，继续[创建用户密钥](#创建用户密钥)。`oam-data` 卷用于保存你的记忆。索引使用你配置的模型，可能产生服务商费用。

### 创建用户密钥

OAM 就绪后，在同一目录中用 Bash、`curl` 和 Node.js 运行一次以下命令，创建 `dsh-personal` 用户，并将密钥保存到私有文件中，供以后启动时使用。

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

### 安装已发布的 DSH 插件

将插件添加到你的私有 DeepSeek Harness（DSH）Web 配置中。如果需要安装 `pnpm`，先运行 `npm install -g pnpm@10 --registry="$OAM_NPM_REGISTRY"`。如果该配置已在运行，请先停止，再从当前 Shell 重新启动。

```bash
dsh plugin --profile web add --save-exact @rocke-dong/oam-dsh@0.3.2 --registry="$OAM_NPM_REGISTRY"
. ./dsh.env
dsh web
```

以后每次启动 DSH 前，都要重新加载 `dsh.env`。如果 DSH 作为服务运行，请为该服务设置文件中的三个变量，然后重启服务。

DSH 自行选择用于对话的模型。在中国大陆使用时，可以在 **设置 → 模型** 中打开 **DeepSeek API** 卡片，并填写你的 DeepSeek API 密钥。

## 接入你的 Agent

使用相同的用户 ID 将客户端连接到正在运行的 OAM 地址。首次从源码在本地安装时，请使用下表中的源码插件。如果启用了共享 Bearer 密钥，请将其用作客户端的 API 密钥。连接已有的密钥认证部署时，请使用对应用户的密钥。打开一个新会话，让 Agent 回忆你的旅行和饮食偏好。

| Agent 或应用 | 接入方式 |
| --- | --- |
| Claude Code 或 Cursor | [MCP 服务和客户端配置](integrations/mcp/README_CN.md#从源码安装)，需要 Node.js 22+ |
| OpenClaw | [安装插件](integrations/openclaw/README_CN.md#从源码安装)，支持自动召回及符合条件的内容采集 |
| DeepSeek Harness（DSH） | [安装插件](#2-安装-dsh-插件) |
| 自定义应用 | [可复制的 HTTP 示例](docs/zh/quickstart.md)和 [API 参考](docs/zh/api.md) |

如果需要从源码构建，并由 DSH 网页版启动使用本地嵌入模型的 OAM，请参阅 [DSH 个人设置指南](integrations/dsh/README_CN.md#在-dsh-网页中设置个人记忆)。

## 查看 Agent 记住了什么

![Memory Inspector 展示召回证据及其原始来源](docs/assets/inspect-memory.png)

Inspector 可用于浏览已保存的来源、检查召回的记忆和引用、管理资源，以及创建和刷新具名画像。截图使用合成演示数据。[Inspector 指南](docs/zh/memory-web-ui.md)

## 记忆如何工作

OAM 保留原始会话（**L0**），抽取有来源支撑的事实（**L1**），再根据相关事实构建有证据支持的洞察（**L2**）。已保存的 **画像（L3）** 记录长期个人信息，并持续更新特定问题的答案。文档、代码和图片等 **资源（Resources）** 作为独立证据保留，可与学习记忆一起检索。

召回默认使用 **Fast**，并将带引用的上下文返回给 Agent。Fast、Normal 和 Deep 的默认上下文上限分别为 **8,000**、**16,000** 和 **24,000** 个 token。可在 YAML 中将 `search.default_recall_level` 设为 `fast`、`normal` 或 `deep`，用于未指定 `recall_level` 的 API 请求。显式指定的模式优先。

[记忆与检索设计](docs/zh/indexing-retrieval.md) · [架构](docs/zh/architecture.md) · [配置](configs/README_CN.md)

## v0.3.2

v0.3.2 改善了 Inspector 中的引用导航和召回结果回看，新增逐页 Markdown PDF 阅读器和带时间戳的音频证据，并提供自带 PostgreSQL 和本地文本、图像嵌入的独立 Docker 镜像。

升级步骤和验证范围见[版本说明（英文）](docs/releases/0.3.2.md)。[DSH 和 OpenClaw 0.3.2 插件](https://github.com/rocke2020/open-agent-memory/releases/tag/plugins-v0.3.2)独立发布。

## 文档与开发

浏览[英文文档](docs/README.md)或[简体中文文档](docs/zh/README.md)。

| 目标 | 指南 |
| --- | --- |
| 部署或升级 OAM | [Docker Compose](deploy/README_CN.md) |
| 通过 HTTP 保存与召回 | [快速入门](docs/zh/quickstart.md) · [API 参考](docs/zh/api.md) |
| 为 Agent 接入记忆 | [接入示例](examples/README_CN.md) |
| 配置服务商并运维服务 | [运维](docs/zh/operations.md) |
| 了解已验证的行为与限制 | [验收](docs/zh/acceptance.md) · [版本说明（英文）](docs/releases/0.3.2.md) |
| 构建、测试或贡献 | [参与贡献（英文）](CONTRIBUTING.md) · [发布流程](docs/zh/releasing.md) |

后续工作包括更顺畅的入门体验、减少索引和回答上下文的 token 用量，以及共享资源所有权。Python SDK、托管服务、数据库高可用和 OIDC/LDAP 支持仍属于未来工作。欢迎在 [Discussions](https://github.com/rocke2020/open-agent-memory/discussions/1) 中分享配置和检索反馈。

## 致谢

OAM 参考了 [Hindsight](https://github.com/vectorize-io/hindsight)、[OpenViking](https://github.com/volcengine/OpenViking)、[Mem0](https://github.com/mem0ai/mem0)、[MemOS](https://github.com/MemTensor/MemOS)、[TencentDB Agent Memory](https://github.com/TencentCloud/TencentDB-Agent-Memory) 和 [gbrain](https://github.com/garrytan/gbrain) 的开源工作。感谢 [LongMemEval](https://github.com/xiaowu0162/LongMemEval) 和 [BEAM](https://github.com/mohammadtavakoli78/BEAM) 的作者与贡献者。详见[完整致谢](ACKNOWLEDGMENTS.md)和[第三方声明](THIRD_PARTY.md)。

## 许可证

[MIT License](LICENSE)。
