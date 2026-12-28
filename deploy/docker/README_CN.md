# 使用 Docker 运行 OAM

[中文文档](../../docs/zh/README.md) · [English](README.md)

## 概述

标准镜像 `open-agent-memory` 以非 root 用户运行 API、Memory Inspector、工作进程和运维命令。镜像内置锁定的 Python 依赖、默认配置与数据库迁移。标准镜像使用用户级 API 密钥。默认 Compose 端口映射只在宿主机的环回地址发布 API。当前源码构建的独立镜像默认对新数据库关闭 API 认证，示例同样只发布环回端口。多副本部署使用一个本地反向代理、两个 API 和两个工作进程，共用同一个数据库，用于模拟本地应用恢复。

首次安装可跟随[第一条有用的记忆](../../docs/zh/start-here.md)完成部署、创建用户密钥、带引用召回及新 Agent 会话验证。本页说明部署与运维细节。

在 Kubernetes 上按 [原生 YAML 部署指南](../k8s/deploy_CN.md) 部署时，API 会在启动时自动迁移数据库。需要单独运行迁移 Job 时，参阅 [Helm 指南（英文）](../k8s/kubernetes.md)。

## API 和工作进程的分工

- **API**（`oam api`）处理 HTTP 请求，提供 Memory Inspector 界面，保存提交的数据，将后台任务写入 PostgreSQL 队列，并查询已有索引。
- **工作进程**（`oam worker`）从 PostgreSQL 领取任务，构建索引、生成洞察（Insights）和刷新用户画像（Profiles）。

标准镜像默认运行 `oam api`。内置配置为 `worker.embedded_enabled: true`，API 启动时会在同一进程内启动 worker。独立镜像（standalone）默认也使用内嵌 worker。Compose 示例在 API 容器中设置 `OAM_WORKER_EMBEDDED_ENABLED=false`，并用同一镜像在独立容器中运行 worker。

## Docker 镜像类型

| 镜像 | PostgreSQL | 语义向量 | 适用场景 | 安装方式 |
| --- | --- | --- | --- | --- |
| `open-agent-memory` | 单独运行的 PostgreSQL（含 pgvector，Compose 使用 PostgreSQL 18） | 单独配置向量服务 | 自行管理配套服务的部署 | [拉取镜像并用 Docker Compose 运行](#1-准备配置) |
| `open-agent-memory-standalone` | 内置 PostgreSQL 18（含 pgvector） | 内置 EmbeddingGemma 2 文本与图像模型（4.40 亿参数，768 维，CPU 运行 4 位 ONNX 模型） | 本地单容器安装 | [从源码构建](#5-运行独立镜像) |

本仓库的 Compose 数据库和从当前源码构建的独立镜像均以 `-c jit=off` 启动 PostgreSQL，避免 Memory Inspector 首次打开集合等短查询产生即时编译（JIT）开销。已有部署需保留原数据卷，重新创建 Compose 的 PostgreSQL 容器，或用重新构建的独立镜像替换原容器。可在新数据库会话中执行 `SHOW jit;` 核对设置。外部数据库由运维人员管理此选项。

两种镜像都使用你配置的生成模型端点，该端点需支持文本和图片输入。

## 1. 准备配置

在仓库根目录执行命令。已有部署请[保留原凭据和数据卷](#升级现有部署)。首次安装先拉取运行镜像，再复制配置模板。

```bash
docker pull ghcr.io/rocke2020/open-agent-memory:0.3.12
cp -n deploy/docker/.env.example deploy/docker/.env
```

Compose 默认使用 `ghcr.io/rocke2020/open-agent-memory:0.3.12`。也可通过 `OAM_IMAGE` 指定镜像站地址或其他支持[部署环境变量覆盖](../../configs/README_CN.md#部署环境变量覆盖)的镜像。使用 0.3.9 时请参阅[对应版本的 Compose 指南](https://github.com/rocke2020/open-agent-memory/tree/v0.3.9/deploy)。

编辑 `deploy/docker/.env`，分别设置独立的随机十六进制数据库密码、随机的管理员 API 密钥，以及生成和向量端点各自的端点地址、访问凭据和模型名称。可逐个用 `openssl rand -hex 24` 生成密钥。十六进制密码无需在示例 DSN 中额外转义。该文件由 Git 忽略，请妥善保管。管理员密钥负责用户管理。个人记忆使用独立的用户授权。运行期的 API、队列和内容各使用单独的非超级用户数据库凭据。

标准镜像使用 API 密钥认证。需要高级设置时，可通过额外的 Compose 文件给 `api`、`worker` 和 `migrate` 只读挂载同一份运维 YAML，并将 `OAM_CONFIG` 设为容器内的文件路径。在下文每条 Compose 命令的基础文件参数后追加 `-f /path/to/compose.override.yaml`。进程环境变量优先。Mac 宿主机上的模型端点应通过 `host.docker.internal` 等地址允许来自 Docker 网络的请求。

使用支持 Jev 的源码构建镜像时，可在运维 YAML 中设置 `models.decision.enabled: true`，并在 `deploy/docker/.env` 中填入 `DECISION_MODEL`、`DECISION_BASE_URL` 和 `DECISION_API_KEY`。Compose 会将这些变量传给 API 和工作进程。 [决策模型配置（英文）](../../docs/operations.md#optional-decision-model)

### 首次迁移前

1. 默认使用 OpenAI 兼容的 `/embeddings` 和 1024 维文本向量。使用其他端点时，请在首次迁移前按需设置 `OAM_EMBEDDING_DIMENSIONS`、`OAM_EMBEDDING_PROTOCOL` 和 `OAM_EMBEDDING_CAPABILITIES`。
2. 在 [.env.example](.env.example) 的私有副本中填写生成和向量服务的基础地址、模型名称和密钥。可选的 `OAM_LIBRARY_MODALITIES=text` 只限制图片上传，向量模型能力单独配置。
3. 执行以下检查，确认 Compose 能加载所有必需变量。该命令不会连接数据库或调用模型，也不会打印解析后的密钥。检查失败时先修复配置。

```bash
docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml --profile tools config --quiet
```

## 2. 初始化和启动

首先启动 PostgreSQL，执行一次迁移，再授予运行期角色。完成这三步后，API 和工作进程可以并行启动。任一步失败都应暂停。

```bash
(
  set -euo pipefail
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml up -d --wait postgres
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml run migrate
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml exec -T postgres psql -U postgres -d oam -f /bootstrap/runtime-roles.sql
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml up -d --wait api worker
)
```

迁移使用数据库运维权限并初始化管理员凭据。角色脚本仅在相应登录不存在时创建三个运行期登录，并授予迁移已建立的角色。重复执行脚本会沿用现有密码。轮换密码时需同步更新所有副本。如需诊断模型配置，可运行 `docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml run api preflight --json`。预检可能产生服务商费用。命名的 PostgreSQL 卷在应用重启后保留。一次性命令容器也保留，供检查结果。

打开 `http://127.0.0.1:17333/ui/`。使用管理员密钥通过 `POST /v1/users` 创建用户，再用首次返回的用户密钥连接 Inspector。参见[管理 API](../../docs/zh/api.md#2-管理)和[运维](../../docs/zh/operations.md)。运行 [保存、就绪、召回示例](../../docs/zh/quickstart.md)验证第一条带引用的记忆。如果端口已占用，请在启动前修改 `OAM_HTTP_PORT`。

停止或重建容器时，工作进程先停止领取任务，最多等待 90 秒让在途任务结束。Compose 为工作进程预留 120 秒。如果延长 `lease.shutdown_seconds`，也要相应增加工作进程的 `stop_grace_period`。

### 升级现有部署

保留原有 PostgreSQL 卷和 Compose 项目名。如果私有配置仍在 `deploy/.env`，将该文件移至 `deploy/docker/.env`，或用 `--env-file` 指定原路径。将私有环境文件中的 `OAM_IMAGE` 设为 `ghcr.io/rocke2020/open-agent-memory:0.3.12`，或移除原有的 `OAM_IMAGE` 覆盖以使用新默认值。如已自定义 `oam.yaml`，可用环境变量保留相关设置，或通过 Compose 覆盖文件挂载该文件。保留数据库现有的向量维数。从 v0.2.0 升级时，还需按[配置升级](../../docs/zh/operations.md#升级运维-yaml)调整共享召回设置。

升级前请备份数据库。外部数据库需使用 PostgreSQL 16 或更新版本及 pgvector。若曾使用身份请求头、`dev` 或 `trusted` 模式，请先按[认证升级说明](../../docs/zh/operations.md#3-初始化与凭据)确认集合归属。在旧插件和服务中发送完队列中按租户保存的对话，再移除租户配置。

安排写入维护窗口，等待已接收的任务完成，再停止旧版 API 和工作进程。从 v0.3.6 升级时，执行迁移 0068–0070，支持文档引用、资料库设置和画像输出结构。从 v0.3.5 升级时，保持嵌入模型和维度不变，另需执行迁移 0067。如需更改维度，请在新数据库中重新索引。从 v0.3.4 升级时还会执行迁移 0063–0066，增加集合检索设置、Markdown 图片存储、中断推理恢复和姓名变更索引。原有向量仍可使用。从 v0.3.2 或 v0.3.3 升级还会执行迁移 0061 和 0062，刷新正文和实体名称的中日韩词法索引。请在仓库根目录运行以下命令。迁移失败时先解决报错并重新执行迁移，成功后再启动新版本。[迁移详情](../../docs/zh/operations.md#升级运维-yaml)

```bash
(
  set -euo pipefail
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml --profile tools pull migrate api worker
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml stop api worker
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml run migrate
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml up -d --wait api worker
)
```

多副本部署的每个命令都添加 `-f deploy/docker/compose.replicas.yaml`，最后的 `up` 命令加上 `gateway`。新 API 副本就绪后，[重载 nginx](#3-模拟多副本) 以解析最新的副本地址。用已授权用户召回一条已有索引的来源，并核对其引用。

## 3. 模拟多副本

按前面的步骤初始化数据库，再同时使用两个 Compose 文件。

```bash
docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml -f deploy/docker/compose.replicas.yaml up -d --wait api worker gateway
```

只有网关在宿主机的环回地址发布端口。API 副本通过网关访问，`X-OAM-Replica` 标识本次选中的上游。示例网关转发原始授权请求头，OAM 继续执行 `api_key` 认证。确认每个用户密钥只能访问其所属集合。

滚动替换时至少保留一个就绪的 API 和一个就绪的工作进程。先启动新 API，等待就绪，再重载网关后停止旧 API，最后再次重载。上游设置 `max_fails=0`，避免短暂连接错误导致所有已解析的副本地址被临时移除。建立连接时，符合条件的请求可以尝试其他副本。模拟检查读取可用性。已发送的 POST/PATCH 和已经开始向客户端发送的响应没有透明重放。写入接收结果不明确时，客户端应复用原幂等键。用 `docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml -f deploy/docker/compose.replicas.yaml exec gateway nginx -s reload` 重载网关。故障模拟仅停止和启动本次测试的应用进程，保留持久卷。正常 `stop` 会保留容器和数据以供检查。

## 4. 构建并验证发布产物

Dockerfile 通过摘要固定多架构 Python 基础镜像。更新摘要后要重新检查两个架构。Mac 启用 Docker 模拟时可运行以下命令。

```bash
docker buildx build --platform linux/arm64 --load -t oam:0.3.12-arm64 .
docker buildx build --platform linux/amd64 --load -t oam:0.3.12-amd64 .
```

记录每项检查运行于原生架构还是模拟环境。手动候选版本工作流导出 OCI 归档，发布是之后的独立操作。记录实际测试的产物标识，区分本地镜像 ID、OCI 清单摘要和已发布的仓库摘要。[候选版本验证记录（英文）](../../docs/release-evidence.md)介绍证据和可选的公开 HTTP 探测。源码可见性变更、发布文件上传、镜像发布和触发发布的推送都在审查后手动执行。

## 5. 运行独立镜像

独立镜像 `open-agent-memory-standalone` 在同一容器中提供 PostgreSQL 18（含 pgvector）、EmbeddingGemma 2 文本和图像向量、API、Memory Inspector 和内嵌工作进程，并在启动时初始化数据库和执行迁移。PostgreSQL 使用容器内的 Unix 套接字，向量服务仅在容器内监听。容器替换后数据保留在 Docker 命名卷中。每个卷只运行一个容器。

本地构建需要 Docker 和本仓库的源码。从同一源码检出构建标准基础镜像和独立镜像，然后复制配置模板。

```bash
docker build --target runtime -t open-agent-memory:0.3.12 .
docker build --build-arg OAM_IMAGE=open-agent-memory:0.3.12 -f deploy/standalone/Dockerfile -t open-agent-memory-standalone:0.3.12 .
cp deploy/standalone/.env.example deploy/standalone/.env
```

源码构建选用配置的软件包仓库中可用的 PostgreSQL 18 小版本。构建参数 `DEBIAN_MIRROR` 和 `POSTGRESQL_APT_MIRROR` 可选择同一签名仓库的镜像地址，`GEMMA_ONNX` 可选择使用校验和固定的模型文件镜像。

填写生成模型服务的配置。默认本地部署不设 `OAM_ROOT_API_KEY`。如需启用认证，请在新数据库首次启动前用 `openssl rand -hex 24` 生成密钥并设为 `OAM_ROOT_API_KEY`。此密钥可访问租户内的任意集合，只应由管理员或核验集合访问权限的可信应用保管。请为个人 Agent [签发用户密钥](../../docs/zh/api.md#2-管理)。新用户使用 `POST /v1/users`，已有用户使用 `POST /v1/credentials` 并指定 `user_id`。已有密钥的数据库继续进行 API 认证。还可[单独设置 Inspector 网页访问密钥](../../docs/zh/authentication.md#单独设置-inspector-登录密钥)，让可信用户访问租户内的所有集合，无需共享根密钥。使用当前源码构建的镜像时，网页用户还可以创建空集合。

内置服务 `embeddinggemma-2-onnx-q4` 通过 ONNX Runtime 在 CPU 上离线运行 4 位文本和视觉模型图，为文本和 PNG 输入返回归一化的 768 维向量。首次收到图像时加载视觉模型图。图像资源和 PDF 页面索引需要 `image_embeddings` 能力。生成端点继续负责内容生成和所配置的视觉提取。[固定版本的 ONNX 模型](https://huggingface.co/onnx-community/embeddinggemma-2-ONNX/tree/daa72c51243991dfcaf9f9137d2c573d8f7790c0)

```bash
docker run -d --name oam-standalone --stop-timeout 120 \
  --env-file deploy/standalone/.env \
  -p 127.0.0.1:17333:17333 -v oam-standalone-data:/var/lib/postgresql \
  open-agent-memory-standalone:0.3.12
```

Docker 的 120 秒停止超时覆盖整个容器。独立镜像的入口脚本最多等待 90 秒让 API 和内嵌工作进程一起退出，再停止其余服务。替换容器前请排空任务。

容器通过健康检查后，给 Agent 配置 `http://127.0.0.1:17333` 和用户 ID。首次保存会话或资源后，在 `http://127.0.0.1:17333/ui/` 查看对应集合。替换容器时继续使用同一个卷，并妥善保管已配置的密钥。

如果原安装使用外部向量模型服务，替换容器时保留 `OAM_EMBEDDING_URL`、`OAM_EMBEDDING_MODEL`、`OAM_EMBEDDING_KEY` 和配置原有向量维度的运维 YAML。设置端点后会使用外部向量模型服务。数据库继续使用初始化时选择的向量空间。

若数据卷由早期 384 维的 E5 独立构建初始化，请继续使用原镜像，或将其 E5 编码器作为外部端点并保留原索引设置。请在原 Compose 部署中继续使用 DSH 个人版数据卷。切换至内置 Gemma 模型时，请初始化新卷并重新索引原件。使用内置模型和自定义 `OAM_CONFIG` 时，请以[独立镜像配置](../standalone/embedding.yaml)为基础，保留内置向量绑定和维度。使用内置或外部向量端点时，独立镜像都采用相同的默认认证方式。若要限制个人内容只能通过用户密钥访问，连管理员也必须使用用户密钥，请在自定义运维配置文件中设置 `auth.mode: api_key`，并按[初始化与凭据](../../docs/zh/operations.md#3-初始化与凭据)一节操作。该绑定使用 `OAM_EMBEDDING_URL` 和 `OAM_EMBEDDING_MODEL`，启动脚本会为内置服务设置这两个变量。

## 发布验证配置

运行 `tests/release/verify_candidate.py` 时，使用单独的演示部署并应用下列显式运维覆盖。常规洞察延迟为 24 小时，与四分钟探测的时间范围不同。覆盖将演示任务的输出预留限制在 300,000 生成 tokens 预算内。这些限制仅针对演示任务；生产环境的调优需要单独考虑。保存演示数据前，把合并后的同一运维文件挂载到 API 和工作进程。将 `OAM_RELEASE_BASE_URL`、`OAM_RELEASE_ROOT_KEY` 和 `OAM_RELEASE_OUTPUT` 指向该隔离部署及私有产物目录，然后运行 `uv run python tests/release/verify_candidate.py`。只有演示输入字节和索引代次相同时才复用产物目录。

以下示例假定 Chat 服务端保证每次最多输出 64,000 个 token。请按实际服务上限设置 `provider_output_token_bound`，并确认总预算足以覆盖各次预留。该值只用于预算计算，OAM 不向 Chat 接口发送输出上限。

```yaml
models:
  vlm:
    provider_output_token_bound: 64000
extraction:
  max_output_tokens: 16384
index:
  insight_consolidation_delay_hours: 0.00001
  generation_token_budget: 300000
  insight_seed_policy: source
  insight_max_output_tokens: 8192
  insight_source_batch:
    seed_max: 32
    input_max_tokens: 32768
    target_max: 64
```
