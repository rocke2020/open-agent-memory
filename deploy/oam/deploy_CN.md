# 使用 Kubernetes 原生 YAML 部署 OAM

[English](deploy.md)

## 概述

在集群控制台先导入 [api.yaml](api.yaml)，API 就绪后再导入 [worker.yaml](worker.yaml)。API 启动时自动执行数据库迁移并初始化管理员。全程无需进入容器，也无需单独创建迁移 Job 或安装 Helm、Docker Compose。

两份清单均使用 `ghcr.io/rocke2020/open-agent-memory:0.3.9`。部署前确认集群可拉取该版本。如使用镜像站，两份清单应指向同一镜像摘要。若 API Pod 不允许持有迁移凭据，请使用[独立迁移 Job](../kubernetes.md#3-migrate-then-grant-runtime-roles)。

## 1. DBA 准备 PostgreSQL

使用独立的 UTF-8 数据库、PostgreSQL 16 及以上版本和 pgvector 0.8.x。示例使用 2048 维向量，需支持 halfvec HNSW。所有数据库连接串（DSN）必须指向同一可写数据库，使用直连或会话级连接池。

1. 准备迁移账号，授予建角色、分配成员关系、创建和修改数据库对象、转移函数所有权的权限。迁移账号在回填时需能绕过行级安全（RLS）。若其无法创建 vector 扩展，由 DBA 预先安装。
2. 使用迁移账号预建下列缺失的组角色，或为其授予相应的成员管理权限。角色由整个 PostgreSQL 集群共享，请先核对已有角色。首次迁移允许这些组已存在。
3. 准备三个非对象所有者的登录账号，设置 `INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS`，授予数据库连接权限。首次启动前完成下列授权，迁移成功后 API 会立即使用运行期登录。

```sql
CREATE ROLE oam_api NOLOGIN;
CREATE ROLE oam_queue NOLOGIN;
CREATE ROLE oam_content NOLOGIN;

GRANT oam_api TO oam_api_login;
GRANT oam_queue TO oam_queue_login;
GRANT oam_content TO oam_content_login;
```

如已约定共用一个运行期登录，将上述三条授权换成 `GRANT oam_api, oam_queue, oam_content TO oam_runtime_login;`。此时 API 和工作进程共用权限。迁移账号保持独立。示例强制检查运行期内容连接的 RLS。API Pod 启动后仍能访问迁移凭据，请限制 Pod 访问权限。

## 2. 运维准备 Secret 和配置

选定目标集群和命名空间，在其中通过密钥管理系统或控制台创建以下对象。不要将密钥填入部署文件。

| 对象 | 必需字段 | 使用方 |
| --- | --- | --- |
| Secret `oam-migration` | `OAM_MIGRATION_DSN` | API 启动迁移 |
| Secret `oam-api-db` | `OAM_API_DSN` | API 运行期 |
| Secret `oam-worker-db` | `OAM_WORKER_QUEUE_DSN`、`OAM_WORKER_CONTENT_DSN` | 工作进程 |
| Secret `oam-inspector` | `OAM_ROOT_API_KEY`、`OAM_WEB_ACCESS_KEY` | API |
| Secret `oam-models` | `VLM_BASE_URL`、`VLM_MODEL`、`VLM_API_KEY`、`OAM_EMBEDDING_URL`、`OAM_EMBEDDING_MODEL`、`OAM_EMBEDDING_KEY` | 两者 |
| ConfigMap `oam-db-ca` | `ca.crt` | 两者 |

DSN 格式为 `postgresql://LOGIN:ENCODED_PASSWORD@HOST:5432/oam?sslmode=verify-full&sslrootcert=/etc/oam/db-ca/ca.crt`。根密钥和网页密钥分别独立生成，建议各用 32 个随机字节编码为十六进制字符串。每个密钥须为单行，首尾不含空白。用文件创建 Secret 时不要保留末尾换行符。网页密钥用于登录 Inspector，根密钥只交给可信后端。

[api.yaml](api.yaml) 的第一个对象为 `oam-config`，两种进程都读取 `OAM_CONFIG=/etc/oam/operator.yaml`。示例需要支持文本和图片的生成模型，以及 KinFRA 多模态向量服务（如 `kinfra-vl-embedding-2b`）。填写服务基础地址，该向量协议会追加 `/embeddings/multimodal`。首次迁移会固定向量维数，启动前请确认模型实际输出的维数与配置一致。

## 3. 先启动 API，再启动工作进程

1. 按 [api.yaml](api.yaml) 中的顺序导入 ConfigMap、Deployment、ClusterIP Service。保留标准镜像入口 `oam`，参数为 `[api, --host, "0.0.0.0"]`。初始设置一个副本，`database.migrate_on_startup: true`，`worker.embedded_enabled: false`。
2. 查看 API 日志。应先出现 `"stage": "database_migration"` 且 `"outcome": "complete"`，随后出现 `"stage": "database_startup"` 和 `Application startup complete`。确认 `GET /health/ready` 返回 `ready=true`、`database=connected`、`schema=current`。失败时暂停部署。启动探针预留 30 分钟，大规模回填前按需同时延长探针等待时间、Deployment 进度期限（31 分钟）和发布等待时间（32 分钟）。
3. 导入 [worker.yaml](worker.yaml)，参数为 `[worker]`。检查日志中 `"component": "worker"` 的 RLS 生效表数与内容表数相等且大于零。工作进程不执行迁移。首次启动成功后再扩容，多个 API 副本同时启动时 PostgreSQL 会串行处理迁移和首次凭据初始化。
4. 内网网关转发至 `oam-api:17333`，保留 `Host`、`Authorization` 并转发原始 HTTPS 协议。在 API 上设置 `FORWARDED_ALLOW_IPS` 指定可信代理地址。避免将服务直接暴露到公网。修改 Secret 或挂载配置后重建相关 Pod。

使用 kubectl 时，先选定目标上下文和命名空间，在仓库根目录执行以下命令。确认 API 就绪后再执行第二组。

```bash
kubectl apply -f deploy/oam/api.yaml
kubectl rollout status deployment/oam-api --timeout=32m
kubectl logs deployment/oam-api --tail=100
```

```bash
kubectl apply -f deploy/oam/worker.yaml
kubectl rollout status deployment/oam-worker
kubectl logs deployment/oam-worker --tail=100
```

## 4. 验收与排障

1. 检查 `GET /v1/capabilities` 返回 `auth_mode=shared_key`、`features.inspector_web_login=true`。YAML 中应为 `auth.mode: standalone`，并提供根密钥。用网页密钥登录 `/ui/`。检查匿名访问 `GET /v1/users` 返回 401，使用根密钥作为 Bearer 凭据返回 200。
2. 保存一条合成记忆，等待 `memory_ready` 和 `links_ready`，召回记忆并打开引用原文，验证工作进程和模型服务。[首条记忆示例](../../docs/zh/start-here.md)
3. 如启动时报缺少 `oam_capacity_configure(jsonb)`，使用 API 登录执行下方查询。确认函数可见，当前版本的迁移记录达到 0070。对照迁移连接确认库和模式一致。若记录已到 0070 但仍找不到函数，先排查搜索路径及数据库对象是否被改动。

```sql
SELECT current_database(), current_user, current_schemas(true),
       to_regprocedure('oam_capacity_configure(jsonb)');
SELECT max(version) FROM public.schema_migrations;
```

迁移或凭据初始化失败时，检查迁移 Secret、数据库权限、向量维数和现有根密钥。修正后再重启。回滚 Pod 不会撤销已提交的数据库迁移。密钥交付中断时请参阅[初始化与凭据恢复](../../docs/zh/operations.md#3-初始化与凭据)。

**已有部署升级** 先备份 PostgreSQL，排空任务并停止旧副本。沿用原数据库、有效根密钥和向量模型配置。先启动新版 API，等就绪后再启动工作进程。
