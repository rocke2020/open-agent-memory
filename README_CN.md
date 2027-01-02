# Open Agent Memory
[English](README.md) | [简体中文](README_CN.md)

[快速开始](#快速开始) · [安装 OAM](#安装-oam) · [接入 Agent](#接入你的-agent) · [性能](#性能与准确率) · [文档](docs/zh/README.md) · [v0.4.0](docs/releases/0.4.0.md) · [版本发布](https://github.com/rocke2020/open-agent-memory/releases)

Open Agent Memory（OAM）是一款可自行部署的开源 AI Agent 记忆引擎。它从对话中学习有用的事实和偏好，从资料库的文档中检索相关信息，还会生成便于查看和复用的洞察与画像。

**Agent 怎么知道我喜欢吃素？** 这段 21 秒的演示使用 OAM 0.3.5 的示例数据，展示如何在 Memory Inspector 中搜索 `Food`，从搜到的记忆找到当时说的原话。[查看静态截图](docs/assets/cited-recall-demo.png)

![在 Memory Inspector 中搜索饮食偏好，对照高亮的引用和原始消息](docs/assets/cited-recall-demo.gif)

## 快速开始

在可信的本机上使用 Docker 和新的数据卷运行 OAM。独立版自带 PostgreSQL 和本地嵌入模型，默认不启用 OAM 身份认证。你仍需提供模型服务商的 API 密钥。

首次安装请先下载源码。已有对应版本的源码时，直接在仓库根目录执行第 1 步。

```bash
git clone --depth 1 --branch v0.4.0 https://github.com/rocke2020/open-agent-memory.git
cd open-agent-memory
```

### 1. 准备配置

在仓库根目录创建 `deploy/standalone/.env`，填写支持文本和图像输入的模型服务地址、模型名和服务商 API 密钥。

```dotenv
VLM_BASE_URL=https://your-provider.example/v1
VLM_MODEL=your-model-name
VLM_API_KEY=your-provider-api-key
```

### 2. 启动 OAM

在仓库根目录运行以下命令，优先拉取官方独立镜像。如果拉取失败，将从本地源码构建同一版本。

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

等 `docker ps` 显示 `oam` 为 healthy 后，继续安装 DeepSeek Harness（DSH）插件，也可以直接[试用 HTTP 示例](docs/zh/quickstart.md)或[接入其他 Agent](#接入你的-agent)。

### 3. 安装 DSH 插件

1. 在运行 OAM 的机器上打开 DSH，点击 **插件 → 添加插件**。
2. 输入 `@rocke-dong/oam-dsh@0.4.0`，在 **安装源** 中选择 **npm 官方源**。已有安装请参见 [DSH 升级步骤](integrations/dsh/README_CN.md#在-dsh-中安装插件)。
3. 点击 **安装**，然后在私有配置档中点击 **立即启用**。

在 `~/.dsh/.env` 中设置以下两项，保持 `OAM_DSH_API_KEY` 未设置，然后重启 DSH。

```dotenv
OAM_DSH_URL=http://127.0.0.1:17333
OAM_DSH_USER_ID=dsh-personal
```

### 4. 保存并召回记忆

告诉 DSH：“记住我喜欢素食和坐火车旅行。”收到回复后，预留三分钟等待组批，再等待索引完成。打开新会话，问“我对饮食和旅行有什么偏好？”检查回答是否提到了素食和火车。打开 [Memory Inspector](http://127.0.0.1:17333/ui/)，选择 `dsh-personal`，将召回的记忆与原始消息对照。

## 安装 OAM

### Docker 镜像类型

| 镜像 | PostgreSQL | 语义嵌入 | 默认 API 认证 | 安装方式 |
| --- | --- | --- | --- | --- |
| `open-agent-memory-standalone` | 内置 PostgreSQL 和 pgvector | 内置 EmbeddingGemma 2 或外部端点 | 全新安装时无认证 | [快速开始](#1-准备配置) |
| `open-agent-memory` | 独立 PostgreSQL 和 pgvector | 单独配置嵌入服务 | 默认使用个人 API 密钥，原生 YAML 示例使用共享密钥 | [Kubernetes YAML](deploy/k8s/deploy_CN.md) · [Helm](deploy/helm/README_CN.md) · [Docker Compose](deploy/docker/README_CN.md#1-准备配置) |

参阅[认证模式](docs/zh/authentication.md)，了解如何选择无密钥访问、共享密钥或每用户密钥，以及如何查看服务当前使用的模式。

## 使用 0.4.0 仓库镜像并启用认证

以下步骤使用新数据卷，为 0.4.0 仓库镜像和 0.4.0 版 DSH 插件配置认证。若镜像标签尚不可用，请[从源码构建独立镜像](deploy/docker/README_CN.md#5-运行独立镜像)，并在启动命令中使用 `open-agent-memory-standalone:0.4.0`。

从 GitHub Container Registry 拉取镜像。

```bash
docker pull ghcr.io/rocke2020/oam-standalone:0.4.0
```

在中国大陆也可以从 1ms 镜像站拉取镜像，再为它添加下文 0.4.0 启动命令使用的标签。

```bash
docker pull ghcr.1ms.run/rocke2020/oam-standalone:0.4.0
docker tag ghcr.1ms.run/rocke2020/oam-standalone:0.4.0 ghcr.io/rocke2020/oam-standalone:0.4.0
```

### 准备启用密钥认证的配置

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

### 启动已下载的镜像

在同一个 Shell 中选择 DSH 插件的 npm 源。

```bash
OAM_NPM_REGISTRY=https://registry.npmjs.org
# 镜像同步 0.4.0 后可用：OAM_NPM_REGISTRY=https://registry.npmmirror.com
```

在保存 `oam.env` 的私有目录中启动启用密钥认证的实例。

```bash
docker run -d --name oam-040 --restart unless-stopped --stop-timeout 120 \
  --env-file oam.env -p 127.0.0.1:17334:17333 \
  -v oam-040-data:/var/lib/postgresql ghcr.io/rocke2020/oam-standalone:0.4.0
```

等 `docker ps` 显示 `oam-040` 为 healthy 后，继续[创建用户密钥](#创建用户密钥)。`oam-040-data` 卷用于保存你的记忆。索引使用你配置的模型，可能产生服务商费用。

### 创建用户密钥

OAM 就绪后，在同一目录中用 Bash、`curl` 和 Node.js 运行一次以下命令，创建 `dsh-personal` 用户，并将密钥保存到私有文件中，供以后启动时使用。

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

### 为已启用认证的服务安装 DSH 插件

将插件添加到你的私有 DeepSeek Harness（DSH）Web 配置中。如果需要安装 `pnpm`，先运行 `npm install -g pnpm@10 --registry="$OAM_NPM_REGISTRY"`。如果该配置已在运行，请先停止，再从当前 Shell 重新启动。

```bash
dsh plugin --profile web add --save-exact @rocke-dong/oam-dsh@0.4.0 --registry="$OAM_NPM_REGISTRY"
. ./dsh-040.env
dsh web
```

以后每次启动 DSH 前，都要重新加载 `dsh-040.env`。如果 DSH 作为服务运行，请为该服务设置文件中的三个变量，然后重启服务。

DSH 自行选择用于对话的模型。在中国大陆使用时，可以在 **设置 → 模型** 中打开 **DeepSeek API** 卡片，并填写你的 DeepSeek API 密钥。

## 接入你的 Agent

保存和召回时请使用相同的 OAM 地址和用户 ID。本地免密部署无需填写 API 密钥。启用认证时，请为 Agent 配置对应用户的密钥。打开一个新会话，让 Agent 回忆你的旅行和饮食偏好。

| Agent 或应用 | 接入方式 |
| --- | --- |
| Codex 和 Claude Code | 通过本地 OAM 服务[在两个编程助手之间共享已授权的笔记](skills/oam-cross-memory/README.md) |
| Claude Code 或 Cursor | [MCP 服务和客户端配置](integrations/mcp/README_CN.md#从源码安装)，需要 Node.js 22+ |
| OpenClaw | [安装插件](integrations/openclaw/README_CN.md#安装或升级-openclaw-插件)，支持自动召回及符合条件的内容采集 |
| DeepSeek Harness（DSH） | [安装插件](#3-安装-dsh-插件) |
| Hermes Agent | [从 GitHub 安装插件](integrations/hermes/README_CN.md)，在个人终端对话中自动召回带引用的记忆并保存已完成的对话轮次 |
| 自定义应用 | [可复制的 HTTP 示例](docs/zh/quickstart.md)和 [API 参考](docs/zh/api.md) |

如果需要从源码构建，并由 DSH 网页版启动使用本地嵌入模型的 OAM，请参阅 [DSH 个人设置指南](integrations/dsh/README_CN.md#在-dsh-网页中设置个人记忆)。

## OAM 是什么？

- **OAM 不卖云服务。** 你可以用内置的多模态嵌入模型和数据库，在自己的机器上为个人 Agent 运行 OAM，也可以接入外部嵌入服务和数据库，为商业应用部署多个节点。数据和模型都由你掌控。
- **设计从简。** OAM 明确区分 Agent 和记忆系统的职责。OAM 负责检索相关证据，Agent 负责推理，并决定是否需要再查、接下来查什么。
- **准确、快速、省成本。** 在 LongMemEval S 上，每道题的检索上下文上限为 8,000 个 token，OAM 用 DeepSeek Flash 提取记忆，用 MiniMax M3.1 Flash 作答和评分，获得了 95.2%（476/500）。
- **多模态。** OAM 为资料库中的文档、图像和录音建立索引。可选用决策模型，按相关性对文档页面排序。
- **开源。** 源码采用 MIT 许可证。

## 查看 Agent 记住了什么

### 资料库里的定时任务报告

我现在用得最多的是 OAM 的资料库。我的定时任务会生成每日科技摘要之类的报告，OAM 插件会保存完成的产物。OAM 为原文建立索引，并自动提供内容摘要。我可以在 Inspector 里快速浏览摘要，需要时再让 Agent 找出原来的报告。

![OAM 0.3.5 资料库中的科技简报、摘要和召回预算图表](docs/assets/inspect-resources.png)

在 OAM 0.3.5 的资料库里，打开这份 Markdown 示例报告就能看到正文中的图表。

### 来自对话的记忆

![OAM 0.3.5 Inspector 高亮显示“I prefer vegetarian meals”，右侧是完整的原始消息](docs/assets/inspect-memory.png)

Inspector 可用于浏览已保存的来源、检查召回的记忆和引用、管理资料库，以及创建和刷新具名画像。截图使用合成演示数据。[Inspector 指南](docs/zh/memory-web-ui.md)

## 记忆如何工作

OAM 保留原始会话（**L0**），抽取有来源支撑的事实（**L1**），再根据相关事实构建有证据支持的洞察（**L2**）。已保存的 **画像（L3）** 记录长期个人信息，并持续更新特定问题的答案。**资料库** 中的文档、代码和图片等 **资料（Resource）** 作为独立证据保留，可与学习记忆一起检索。

召回将带引用的上下文返回给 Agent。Fast、Normal 和 Deep 的默认上下文上限分别为 **8,000**、**12,000** 和 **16,000** 个 token。请求未指定 `recall_level` 时，OAM 使用集合保存的模式，未设置时继承服务端的 `search.default_recall_level`（默认为 Fast）。请求显式指定的模式优先。[集合设置](docs/zh/memory-web-ui.md)

[记忆与检索设计](docs/zh/indexing-retrieval.md) · [架构](docs/zh/architecture.md) · [配置](configs/README_CN.md)

## 性能与准确率

![LongMemEval S 的通过率与上下文用量、中文 Chat Memory Benchmark 1.0 的准确率与检索耗时、BEAM-10M 的得分与通过题数，以及 ViDoRe V3 Finance English 的 PDF 检索得分与耗时](docs/assets/memory-performance.svg)

为了控制评测成本，我用 DeepSeek Flash 提取记忆，并在 LongMemEval S 和 BEAM-10M 上用 MiniMax M3.1 Flash 作答和评分。

### LongMemEval S（LME-500）

OAM 在 **8,000 个 token** 上限下获得 **476/500（95.2%）**。OAM 的 Fast 全文搜索（FTS）与 BM25 评测平均使用 **7,990** 个 token 的已保存上下文，Hindsight 公布的 **473/500（94.6%）** 对应 **43,125** 个 token。OAM 的 18k Normal FTS 评测得分为 **478/500（95.6%）**。8k 评测通过适配器复用已有 L1 索引，平均上下文比 18k 评测**少 29.8%**。[LME-500 方法及结果（英文）](docs/benchmarks/lme500-20261122.md) · [OAMB 日期归档](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/lme500-20261122)

### Chat Memory Benchmark 1.0（中文）

这套评测围绕六名模拟用户的中文对话设计了 714 道题。[12 月 18 日的原始答卷](docs/benchmarks/chat-memory-20261218.md)补齐两题判分后，OAM 的整题通过率为 **93.00%（664/714）**。同一套题上，OpenViking 0.5.2.1 的公开成绩为 **77.73%**，Hindsight 1.2.0 为 **71.85%**。OAM 的回答由 DeepSeek Flash 判分，另外两组由 Codex 初判。[评测方法（英文）](docs/benchmarks/chat-memory-20261218.md#5-evaluation-method) · [公开成绩](https://github.com/Ornn8/chat-memory-benchmark/blob/bf16944da69146644d87984f2772f1256a974354/results/2026-11-04.md) · [版本与配置](https://github.com/Ornn8/chat-memory-benchmark/blob/bf16944da69146644d87984f2772f1256a974354/docs/tested-configurations.md)

评测期间，我们修复了 4 个检索问题。为节省成本，修复后只对部分题目重新作答和判分，增量统计结果为 **668/714（93.56%）**。由于没有全量重跑 714 题，我们仍采用原始答卷的成绩 **664/714（93.00%）**。

### BEAM-10M

召回上下文上限为 **12,000 个 token** 时，OAM 按评分细则计算的平均得分为 **84.49%**，通过了 **178/200 题**。评测覆盖十段千万 token 规模会话历史的全部 200 道题。[BEAM-10M 方法及结果（英文）](docs/benchmarks/beam10m-20261127.md) · [OAMB 日期归档](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/beam10m-20261127)

Past.dev 使用 GPT-5.6 Luna 公布的平均得分为 **85.03%**。模型选择确实会影响得分！为了公平比较，我们另行重放了全部 200 道题，使用 Past.dev 保存的检索结果，将上下文上限设为 12,000 个 token，并用 MiniMax M3.1 Flash 的自适应模式作答和评分。按评分细则计算，平均得分为 **80.54%**，通过了 **172/200 题**。OAM 的得分比 Past.dev 此次重放的得分高 **3.95 个百分点**。 [Past.dev 成绩表](https://past.dev/benchmarks/beam) · [OAMB 对比方法](https://github.com/rocke2020/open-agent-memory-benchmark/blob/main/eval_results/beam10m-20261127/README.md) · [重放详情（英文）](docs/benchmarks/beam10m-20261127.md#beam-10m-matched-replay)

### ViDoRe V3 Finance English

这项评测包含 **309 条查询**，检索范围是 **2,942 页 PDF**。OAM 的 **nDCG@10 为 74.77%**，**Recall@10 为 79.10%**。Hindsight 公布的 PDF 检索成绩分别为 **74.78%** 和 **78.56%**。OAM 和 Hindsight 的第 95 百分位检索耗时分别为 **4.63 秒**和 **6.21 秒**。[ViDoRe PDF 结果与评测方法（英文）](docs/benchmarks/vidore-v3-finance-en-20261129.md) · [OAMB 日期归档](https://github.com/rocke2020/open-agent-memory-benchmark/tree/main/eval_results/vidore-v3-finance-en-20261129)

## 我为什么做 OAM

小时候，我很爱看《哆啦A梦》。现在有了 AI，也许我们每个人都能做一个自己的哆啦A梦。我希望它能分辨哪些事值得长期记住，也希望它足够了解我，能给我意想不到又确实有用的提醒。它现在是个数字伙伴，说不定有一天还会有自己的身体。

2026 年 3 月，我开始用 OpenClaw 当个人 Agent。我先试了它自带的记忆功能，后来又试了 TencentDB Agent Memory、OpenViking、Mem0 和 Hindsight。起初，我只是想帮忙把自己在用的这些系统做得更好。

**我是从提 PR 开始的。** 我花了很多时间读代码、提 issue，给好几个项目贡献代码。有些 PR 被合并了。可我慢慢发现，我对这些项目未来走向的影响很有限。我开始想，如果由我自己来做决定，我会做出一个什么样的记忆系统？

2026 年 8 月到 9 月间，我花了一个月的业余时间，在 [Open Agent Memory Benchmark](https://github.com/rocke2020/open-agent-memory-benchmark) 里对比评测了 Hindsight、Mem0 和 OpenViking。Hindsight 的检索准确率让我很惊喜。我也很欣赏 OpenViking 和其他 Agent 记忆系统的设计。这次评测让我下定决心自己做 OAM。9 月，我开始每天在 OpenClaw 里用 OAM，后来换到了 DeepSeek Harness。

有时，翻看 OAM 里的记忆、实体和洞察，我会发现自己以前没留意到的一面。我还发现，OAM 提取的一条事实往往已经说清了发生了什么、为什么会发生，所以我选择默认关闭因果链接。

## 等等，你这是要卖我什么？

什么都不卖。我做 OAM，是因为我想使用可能是最好的 Agent 记忆插件。我用过 OpenClaw 自带的记忆功能、Hindsight、OpenViking、Mem0、gbrain 和 TencentDB Agent Memory，也读过其他 Agent 记忆项目的文档。它们给了我不少启发。我试过的系统里，没有一个真正满足我的需求。

我想要一个完全开源的记忆引擎，能用较少的 token 快速找到需要的记忆。所以我给它取名叫 Open Agent Memory。如果有一天你觉得我把 OAM 带偏了，可以 fork 源码，用自己的名字和品牌发布你想要的版本。

## 文档与开发

浏览[英文文档](docs/README.md)或[简体中文文档](docs/zh/README.md)。

| 目标 | 指南 |
| --- | --- |
| 部署或升级 OAM | [Kubernetes YAML](deploy/k8s/deploy_CN.md) · [Helm](deploy/helm/README_CN.md) · [Docker Compose](deploy/docker/README_CN.md) |
| 通过 HTTP 保存与召回 | [快速入门](docs/zh/quickstart.md) · [API 参考](docs/zh/api.md) |
| 为 Agent 接入记忆 | [接入示例](examples/README_CN.md) |
| 配置服务商并运维服务 | [运维](docs/zh/operations.md) |
| 了解已验证的行为与限制 | [验收](docs/zh/acceptance.md) · [版本说明（英文）](docs/releases/0.4.0.md) |
| 构建、测试或贡献 | [参与贡献（英文）](CONTRIBUTING.md) · [发布流程](docs/zh/releasing.md) |

多个无状态 API 副本和 Worker 可以共享同一个 PostgreSQL 数据库，存储原始数据、索引和队列中的任务。数据库高可用取决于 PostgreSQL 部署中的复制和故障切换配置。OAM 的多副本测试在单台主机上进行。多主机运行和数据库故障切换仍待验证。

后续工作包括更顺畅的入门体验、减少索引和回答上下文的 token 用量、共享资源所有权、Python SDK、托管服务及 OIDC/LDAP 支持。欢迎在 [Discussions](https://github.com/rocke2020/open-agent-memory/discussions/1) 中分享配置和检索反馈。

## 致谢

OAM 参考了 [Hindsight](https://github.com/vectorize-io/hindsight)、[OpenViking](https://github.com/volcengine/OpenViking)、[Mem0](https://github.com/mem0ai/mem0)、[MemOS](https://github.com/MemTensor/MemOS)、[TencentDB Agent Memory](https://github.com/TencentCloud/TencentDB-Agent-Memory) 和 [gbrain](https://github.com/garrytan/gbrain) 的开源工作。感谢 [Chat Memory Benchmark](https://github.com/Ornn8/chat-memory-benchmark)、[LongMemEval](https://github.com/xiaowu0162/LongMemEval)、[BEAM](https://github.com/mohammadtavakoli78/BEAM) 和 [ViDoRe V3](https://huggingface.co/collections/vidore/vidore-benchmark-v3) 的作者与贡献者。详见[完整致谢](ACKNOWLEDGMENTS.md)和[第三方声明](THIRD_PARTY.md)。

## 许可证

[MIT License](LICENSE)。
