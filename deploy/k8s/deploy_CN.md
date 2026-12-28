# 使用 Kubernetes 原生 YAML 部署 OAM

[English](deploy.md)

## 概述

在集群控制台先导入 [api.yaml](api.yaml)，API 就绪后再导入 [worker.yaml](worker.yaml)。API 启动时自动执行数据库迁移并初始化管理员。全程无需进入容器，也无需单独创建迁移 Job 或安装 Helm、Docker Compose。

两份清单均从仓库拉取 `ghcr.io/rocke2020/open-agent-memory:0.3.10`。如使用镜像站，请在两份清单中指定同一镜像。使用 0.3.9 时请参阅[对应版本的原生清单](https://github.com/rocke2020/open-agent-memory/tree/v0.3.9/deploy/oam)。若 API Pod 不允许持有迁移凭据，请使用[独立迁移 Job](kubernetes.md#3-migrate-then-grant-runtime-roles)。

## 1. DBA 准备 PostgreSQL

使用独立的 UTF-8 数据库、PostgreSQL 16 及以上版本和 pgvector 0.8.x。示例采用 2048 维向量，需支持 halfvec HNSW。使用直连或会话级连接池连接可写数据库。

**托管新库使用单账号（源码构建）。** 两个工作负载都使用当前源码构建的镜像。已发布的 0.3.10 镜像尚不支持此选项。按[单账号要求](../../configs/README_CN.md#database-字段)准备数据库，创建只含 `OAM_DATABASE_URL` 的 Secret `oam-db`。在 `api.yaml` 删除 `OAM_MIGRATION_DSN` 和 `OAM_API_DSN` 两项，在 `envFrom` 下增加 `- secretRef: {name: oam-db}`。在 `worker.yaml` 将 `oam-worker-db` 换成 `oam-db`。保留模型和 Inspector 密钥，跳过下方角色授权和三个数据库 Secret。API 启动时自动迁移。直接使用数据库凭据访问时没有租户隔离。

**分角色部署（随附清单）。**

四个连接串（DSN）都指向该数据库。

1. **迁移账号**仅用于 `OAM_MIGRATION_DSN`。该账号需要创建角色、分配成员关系、建改数据库对象、转移函数所有权以及回填时绕过行级安全（RLS）的权限。若无法创建 `vector` 扩展，请 DBA 预装。
2. **组角色**由整个 PostgreSQL 集群共享。先核对已有角色，再用迁移账号创建下方缺失的组，或授予迁移账号相应的成员管理权限。
3. **运行期账号**不得拥有应用表。设置 `INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS` 并授予数据库连接权限。首次启动 API 前完成授权，迁移结束后 API 会立即打开运行期连接池。

```sql
CREATE ROLE oam_api NOLOGIN;
CREATE ROLE oam_queue NOLOGIN;
CREATE ROLE oam_content NOLOGIN;
```

以下两种授权方式任选一种。共用一个运行期账号时，`OAM_API_DSN`、`OAM_WORKER_QUEUE_DSN` 和 `OAM_WORKER_CONTENT_DSN` 填同一账号，API 和工作进程都获得三组权限。

```sql
GRANT oam_api, oam_queue, oam_content TO oam_runtime_login;
```

分账号部署时，分别为 API、工作队列和内容访问授权，在各自的 DSN 中使用对应账号。

```sql
GRANT oam_api TO oam_api_login;
GRANT oam_queue TO oam_queue_login;
GRANT oam_content TO oam_content_login;
```

保持迁移账号独立。API Pod 启动后仍可使用迁移凭据，请限制读取 Secret 和进入 Pod 的权限。

## 2. 运维准备 Secret 和配置

选定目标集群和命名空间，在其中通过密钥管理系统或控制台创建以下对象。不要将密钥填入部署文件。API 和工作进程都会读取 `oam-models` 的全部字段，其中只放模型设置。

| 对象 | 必需字段 | 使用方 |
| --- | --- | --- |
| Secret `oam-migration` | `OAM_MIGRATION_DSN` | API 启动迁移 |
| Secret `oam-api-db` | `OAM_API_DSN` | API 运行期 |
| Secret `oam-worker-db` | `OAM_WORKER_QUEUE_DSN`、`OAM_WORKER_CONTENT_DSN` | 工作进程 |
| Secret `oam-inspector` | `OAM_ROOT_API_KEY`、`OAM_WEB_ACCESS_KEY` | API |
| Secret `oam-models` | `VLM_BASE_URL`、`VLM_MODEL`、`VLM_API_KEY`、`OAM_EMBEDDING_URL`、`OAM_EMBEDDING_MODEL`、`OAM_EMBEDDING_KEY` | 两者 |

DSN 默认格式为 `postgresql://LOGIN:ENCODED_PASSWORD@HOST:5432/oam?sslmode=require`（强制加密，不校验主机名；本部署不提供 CA 文件）。根密钥和网页密钥分别独立生成，建议各用 32 个随机字节编码为十六进制字符串。每个密钥须为单行，首尾不含空白。用文件创建 Secret 时不要保留末尾换行符。网页密钥用于登录 Inspector，根密钥只交给可信后端。

### 导入前核对配置

在 [api.yaml](api.yaml) 顶部的 `oam-config` ConfigMap 中编辑 `data` 下的环境变量。API 和工作进程都读取此 ConfigMap。布尔值和数字需加引号，因为 ConfigMap 的值必须为字符串。需要高级设置时，可在两个工作负载中挂载同一份运维 YAML，并用 `OAM_CONFIG` 选择该文件。共享环境变量优先。

| 配置项 | 原生清单示例值 | 核对事项 |
| --- | --- | --- |
| `OAM_AUTH_MODE` | `standalone` | Inspector 使用独立网页密钥，可信后端使用管理员密钥。 |
| `OAM_DATABASE_MIGRATE_ON_STARTUP` | `true` | 仅 API 执行迁移并初始化凭据。 |
| `OAM_DATABASE_REQUIRE_RLS` | `false` | 对应 `database.require_rls: false`。仅分角色部署可设为 `true`，在启动时[强制检查 RLS](../../docs/zh/authentication.md#运行期行级安全)。PostgreSQL 按运行期角色执行已有策略。 |
| `OAM_WORKER_EMBEDDED_ENABLED` | `false` | API 就绪后启动独立工作进程。 |
| `OAM_EMBEDDING_DIMENSIONS` | `2048` | 首次迁移会固定数据库中的向量维数，请事先确认服务实际输出的维数。 |
| `OAM_EMBEDDING_PROTOCOL` | `kinfra_multimodal` | `OAM_EMBEDDING_URL` 填基础地址，OAM 追加 `/embeddings/multimodal`。 |
| `OAM_EMBEDDING_CAPABILITIES` | `embeddings,image_embeddings` | 向量模型需支持把文本和图片映射到同一向量空间。 |
| `OAM_LIBRARY_MODALITIES` | 未设置（`text,image`） | 设为 `text` 可限制图片上传，同时保留文档页面的视觉索引。 |

生成模型需支持文本和图片输入。示例向量模型为 `kinfra-vl-embedding-2b`。使用其他向量服务时，请按[模型配置](../../configs/README_CN.md)核对协议、模型能力和维数。

## 3. 先启动 API，再启动工作进程

1. 按 [api.yaml](api.yaml) 中的顺序导入 ConfigMap、Deployment、ClusterIP Service。保留标准镜像入口 `oam`，参数为 `[api, --host, "0.0.0.0"]`。初始设置一个副本，`database.migrate_on_startup: true`，`worker.embedded_enabled: false`。
2. 查看 API 日志。应先出现 `"stage": "database_migration"` 且 `"outcome": "complete"`，随后出现 `"stage": "database_startup"` 和 `Application startup complete`。确认 `GET /health/ready` 返回 `ready=true`、`database=connected`、`schema=current`。失败时暂停部署。启动探针预留 30 分钟，大规模回填前按需同时延长探针等待时间、Deployment 进度期限（31 分钟）和发布等待时间（32 分钟）。
3. 导入 [worker.yaml](worker.yaml)，参数为 `[worker]`。检查 API 和工作进程的 `database_startup` 日志，默认均应显示 `require_rls=false`。若启用强制检查，确认两者均为 `require_rls=true` 且 `rls_active_tables = rls_content_tables > 0`。工作进程不执行迁移。首次启动成功后再扩容，多个 API 副本同时启动时 PostgreSQL 会串行处理迁移和首次凭据初始化。
4. 内网网关转发至 `oam-api:17333`，保留 `Host`、`Authorization` 并转发原始 HTTPS 协议。在 API 上设置 `FORWARDED_ALLOW_IPS` 指定可信代理地址。避免将服务直接暴露到公网。修改 ConfigMap、Secret 或自定义运维文件后重建相关 Pod。

使用 kubectl 时，在仓库根目录用 Bash 执行以下命令。先确认集群上下文，将 `NS` 设为已有命名空间。单账号部署时将 `db_secrets` 一行替换为 `db_secrets=(oam-db)`。确认所列 Secret 都已存在后再导入 API。任一步失败都应暂停。

```bash
NS=oam
db_secrets=(oam-migration oam-api-db oam-worker-db)
(
  set -euo pipefail
  kubectl config current-context
  kubectl -n "$NS" get secret "${db_secrets[@]}" oam-inspector oam-models -o name
)
```

启动 API，检查迁移日志和就绪探针。

```bash
(
  set -euo pipefail
  kubectl -n "$NS" apply -f deploy/k8s/api.yaml
  kubectl -n "$NS" rollout status deployment/oam-api --timeout=32m
  kubectl -n "$NS" logs deployment/oam-api --tail=100
)
```

API 就绪后，在同一个终端启动工作进程。清单要求 Pod 持续就绪 30 秒，有助于发现启动后立即退出的问题。实际索引能力仍需单独验收。

```bash
(
  set -euo pipefail
  kubectl -n "$NS" apply -f deploy/k8s/worker.yaml
  kubectl -n "$NS" rollout status deployment/oam-worker --timeout=5m
  kubectl -n "$NS" logs deployment/oam-worker --tail=100
)
```

## 4. 验收与排障

将内网网关地址设为 `OAM_BASE_URL`，用 Bash、curl 和 jq 核对 API 生效配置。也可执行 `kubectl -n "$NS" port-forward svc/oam-api 17333:17333`，在另一终端使用 `http://127.0.0.1:17333`。

```bash
(
  set -euo pipefail
  curl -fsS --connect-timeout 5 --max-time 15 "$OAM_BASE_URL/health/ready" \
    | jq -e '.ready and .database == "connected" and .schema == "current"'
  curl -fsS --connect-timeout 5 --max-time 15 "$OAM_BASE_URL/v1/capabilities" \
    | jq -e 'select(.auth_mode == "shared_key" and .features.inspector_web_login) |
             {uploads: .limits.resource.library_modalities, embedding: .models.embedding}'
)
```

1. 按示例配置部署时，上传策略和向量能力都应包含 `image`。核对模型名称和协议。用网页密钥登录 `/ui/`。确认匿名访问 `GET /v1/users` 返回 401，使用根密钥作为 Bearer 凭据返回 200。
2. API 就绪不代表独立工作进程和模型服务可用。用测试用户[保存并召回一条合成记忆](../../docs/zh/quickstart.md)，等待 `memory_ready` 和 `links_ready` 均为真，再打开引用原文。索引可能产生模型费用。
3. 如启动时报缺少 `oam_capacity_configure(jsonb)`，使用 API 登录执行下方查询。确认函数可见，当前版本的迁移记录达到 0070。对照迁移连接确认库和模式一致。若记录已到 0070 但仍找不到函数，先排查搜索路径及数据库对象是否被改动。

```sql
SELECT current_database(), current_user, current_schemas(true),
       to_regprocedure('oam_capacity_configure(jsonb)');
SELECT max(version) FROM public.schema_migrations;
```

迁移或凭据初始化失败时，检查迁移 Secret、数据库权限、向量维数和现有根密钥。修正后再重启。回滚 Pod 不会撤销已提交的数据库迁移。密钥交付中断时请参阅[初始化与凭据恢复](../../docs/zh/operations.md#3-初始化与凭据)。

**已有部署升级** 如旧环境仍使用 `verify-full`/`sslrootcert` 或 `caConfigMap`，先将四个 DSN 更新为 `sslmode=require`、移除 `sslrootcert` 和 CA ConfigMap 配置。先备份 PostgreSQL，排空任务并停止旧副本。沿用原数据库、有效根密钥和向量模型配置。先启动新版 API，等就绪后再启动工作进程。
