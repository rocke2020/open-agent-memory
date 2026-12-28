# 部署 Open Agent Memory

[中文文档](../docs/zh/README.md) · [English](README.md)

## 概述

选择一种部署方式，按对应指南准备 PostgreSQL、启动 OAM 并验证第一次请求。

| 部署方式 | 适用场景 | 数据库迁移 |
| --- | --- | --- |
| [Kubernetes 原生清单](k8s/deploy_CN.md) | 在集群控制台导入 YAML 或使用 kubectl。 | 先启动 API，由 API 自动迁移，就绪后再启动工作进程。 |
| [Kubernetes 与 Helm](helm/README_CN.md) | 使用独立 Job 迁移。若仅允许 Job 持有迁移凭据，请保留默认的分离式 Secret 配置。可选[多节点（英文）](k8s/kubernetes.md)或[单节点（英文）](k8s/kubernetes-single-node.md)。 | 默认手动执行独立迁移 Job，也可启用 Helm 在安装和升级前自动执行。 |
| [Docker Compose](docker/README_CN.md#1-准备配置) | 在一台主机上分别运行 PostgreSQL、API 和工作进程。 | 运行 Compose 迁移服务。 |
| [Docker 独立镜像](docker/README_CN.md#5-运行独立镜像) | 在一个容器中运行 OAM、内置 PostgreSQL 和向量服务。 | 容器启动时自动迁移。 |

请在仓库根目录执行各指南中的命令。不要将凭据提交到 Git。
