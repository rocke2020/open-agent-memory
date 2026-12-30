# Open Agent Memory Helm Chart

[English](README.md) · [默认配置](values.yaml) · [Kubernetes 原生 YAML](../k8s/deploy_CN.md)

## 概述

Chart 0.3.3 部署 OAM 0.3.14，使用独立的 API 和工作进程 Deployment、监听 `17333` 端口的集群内 Service、外部 PostgreSQL 和模型服务。由独立 Job 执行迁移。原始 OAM `v0.3.9` 标签内的 Chart 为 0.1.0，支持手动迁移流程。

| 迁移方式 | 适用条件 | 启动方式 |
| --- | --- | --- |
| [Helm 自动迁移](#1-使用自动迁移-job-安装) | DBA 可在安装前完成运行期授权。 | 设置 `migration.hooks: true`，每次安装和升级前自动运行迁移 Job。 |
| [手动迁移 Job（英文）](../k8s/kubernetes.md#3-migrate-then-grant-runtime-roles) | DBA 需要在迁移后授权，或迁移需单独审批。 | 保持 hooks 关闭，单独渲染 Job，待其成功且 DBA 授权后安装工作负载。 |

## 1. 使用自动迁移 Job 安装

使用 Helm 3 和 kubectl，集群要求 Kubernetes 1.27 及以上并启用拓扑分布标签匹配。命令在仓库根目录执行，示例的发布名和命名空间均为 `oam`。

1. 准备 [PostgreSQL 和命名空间（英文）](../k8s/kubernetes.md#1-prepare-postgresql-and-the-namespace)。数据库使用 PostgreSQL 16 及以上和 pgvector 0.8.x。四个 DSN 通过直连或会话级连接池连接同一可写库。
2. 安装前请 DBA [创建缺失的组角色并完成运行期授权](../k8s/deploy_CN.md#1-dba-准备-postgresql)。迁移账号保持独立，需具备管理组成员关系的权限。Helm 创建应用资源前会先运行迁移 Job。
3. 若 API 和工作进程均可持有全部凭据，推荐在发布命名空间创建一份 `oam-secrets`，填入[第 3 节](#3-chart-配置)列出的四个 DSN、根密钥和模型字段。已有数据库须沿用有效根密钥。两个工作负载通过 `envFrom` 获取全部字段，包括迁移凭据和根密钥。若仅允许 Job 持有迁移凭据，请按表中默认名称分别创建 Secret，模型 Secret 只放模型字段，并跳过下方 `secrets` 配置。

将 [values-example.yaml](values-example.yaml) 复制到 Chart 目录外，保存为 `$HOME/oam-values.yaml`。在文件顶层添加以下配置。示例启用自动迁移，保留个人密钥登录，使用 1024 维文本向量。首次迁移前按实际服务调整向量维数。[单节点示例](../k8s/kubernetes-single-node.md)使用共享密钥和独立的 Inspector 网页密钥。

```yaml
secrets:
  migration: oam-secrets
  apiDatabase: oam-secrets
  workerDatabase: oam-secrets
  models: oam-secrets
  inspector: ""
```

```bash
(
  set -euo pipefail
  helm lint --strict deploy/helm -f "$HOME/oam-values.yaml"
  helm upgrade --install oam deploy/helm --namespace oam -f "$HOME/oam-values.yaml" --wait --timeout 32m
  kubectl -n oam rollout status deployment/oam-api --timeout=5m
  kubectl -n oam rollout status deployment/oam-worker --timeout=5m
)
```

Helm 先创建临时 ConfigMap，运行 `oam migrate`，等待 Job 成功后再部署工作负载。请将 `migration.jobName` 留空并关闭 `oamConfig.database.migrate_on_startup`。为迁移 Job 和 ConfigMap 预留名称 `<发布名>-migrate`，本例均为 `oam-migrate`。

## 2. 验证部署

```bash
helm status oam --namespace oam
kubectl -n oam get pods -l app.kubernetes.io/instance=oam -o wide
kubectl -n oam port-forward svc/oam-api 17333:17333
```

在另一终端检查 `http://127.0.0.1:17333/health/ready` 返回 `ready=true`、`database=connected` 和 `schema=current`。打开 `/ui/`，按示例[保存并召回一条测试记忆](../../docs/zh/quickstart.md)。打开引用原文，验证工作进程和模型服务。索引可能产生模型费用。

## 3. Chart 配置

凭据保存在 Kubernetes 中。使用一份 Secret 时，Chart 仍要求提供全部四个 DSN。使用个人密钥模式 `api_key` 时，将 `secrets.inspector` 留空，省略 `OAM_WEB_ACCESS_KEY`。填写 Secret 名称会启用共享密钥和独立网页密钥。Job 只接收迁移 DSN、根密钥和启用时的网页密钥。

| 配置项 | 默认值 | 运维操作 |
| --- | --- | --- |
| `image.reference` | Chart 的应用版本 | 使用镜像站或固定摘要时填写完整镜像地址。 |
| `secrets.migration` | `oam-migration` | 提供 `OAM_MIGRATION_DSN`。若 `secrets.inspector` 为空，还要在此提供 `OAM_ROOT_API_KEY`。 |
| `secrets.inspector` | 空 | 使用共享密钥时填写含 `OAM_ROOT_API_KEY` 和 `OAM_WEB_ACCESS_KEY` 的 Secret 名。迁移 Job 和 API 均会读取。 |
| `secrets.apiDatabase` | `oam-api-db` | 提供 `OAM_API_DSN`。 |
| `secrets.workerDatabase` | `oam-worker-db` | 提供 `OAM_WORKER_QUEUE_DSN` 和 `OAM_WORKER_CONTENT_DSN`。 |
| `secrets.models` | `oam-models` | 设置 `VLM_BASE_URL`、`VLM_MODEL`、`VLM_API_KEY`、`OAM_EMBEDDING_URL`、`OAM_EMBEDDING_MODEL` 和 `OAM_EMBEDDING_KEY`。两个工作负载都会读取全部字段。 |
| `oamConfig` | `{}` | 设置 [OAM 配置](../../configs/README_CN.md)。Chart 设置 `auth.mode` 并关闭内嵌工作进程。RLS 强制校验需显式开启。 |
| `api.replicas`、`worker.replicas` | 各 `2` | 按需分别扩缩容，并为滚动替换预留资源。 |
| `api.forwardedAllowIPs` | 空 | 可选，用逗号分隔 Uvicorn 可信代理地址或网段。只有 API 会收到 `FORWARDED_ALLOW_IPS`。Inspector 直接读取 `X-Forwarded-Proto` 的首个值，网关应使用原始协议覆盖该请求头。 |
| `worker.terminationGracePeriodSeconds` | `120` | 应大于工作进程排空时间，后者默认为 90 秒。 |
| `migration.hooks` | `false` | 设为布尔值 `true` 可启用 Helm 自动迁移。 |
| `migration.jobName` | 空 | 仅在单独渲染手动迁移 Job 时指定唯一名称。 |

## 4. 升级和恢复

- **升级** — 每次升级都传入同一份配置文件。从 values 中移除已废弃的 `database.caConfigMap`。如需保留 `sslmode=verify-full`，请为 API、工作进程和所有迁移 Job 或钩子自行在 `sslrootcert` 路径挂载 CA 证书。仅在接受不校验主机名的连接时，才将 DSN 改为 `sslmode=require` 并移除 `sslrootcert`。即使只调整副本数，Helm 也会先执行已启用的迁移钩子。如需变更数据库结构，请先停止写入、排空任务、备份 PostgreSQL，并按[升级步骤（英文）](../k8s/kubernetes.md#6-operate-and-upgrade)停止旧 Pod。Helm 回滚无法撤销数据库迁移。
- **迁移失败或超时** — 等待超时不会停止 Job。执行 `kubectl -n oam describe job oam-migrate`，查看 Pod 事件和 `kubectl -n oam logs job/oam-migrate` 可获取的日志。请 DBA 核对迁移活动。正在执行的迁移应等它结束。若 Pod 因 `ImagePullBackOff` 等原因一直无法启动，核对发布名和命名空间后，删除本次 Job 以取消该次尝试。重试前确认没有 Pod 或数据库会话仍在执行迁移，核对数据库版本，仅清理本次遗留的钩子 Job 和 ConfigMap（本例均名为 `oam-migrate`）。修正问题后重新执行安装命令。Helm 通常会自动清理成功的钩子。
- **配置变更** — 运维 YAML 变化会触发滚动更新。轮换外部 Secret 后请重启受影响的工作负载，再次验证就绪状态和已有引用。
