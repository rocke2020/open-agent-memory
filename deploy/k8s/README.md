# Open Agent Memory on Kubernetes

[Native YAML guide](deploy.md) · [原生 YAML 中文指南](deploy_CN.md) · [Helm chart](../helm/README.md)

## Overview

Choose the deployment method by deciding which process runs migrations. Both methods use external PostgreSQL, external model services and a dedicated worker. Use one method per installation. With one Secret, both workloads receive all credentials. To keep the migration login out of runtime pods, use Helm with its default split Secrets.

| Method | Migration owner | First deployment |
| --- | --- | --- |
| [Native YAML](deploy.md) | API at startup | Import [api.yaml](api.yaml), wait for readiness, then import [worker.yaml](worker.yaml). |
| [Helm, multiple nodes](kubernetes.md) | Separate Job | [Let Helm migrate](../helm/README.md#1-install-with-an-automatic-migration-job) with pre-granted roles, or run a manual Job and grant roles before installing workloads. |
| [Helm, single node](kubernetes-single-node.md) | Separate Job | Use one API and one worker with a shared backend key and separate Inspector web key. |

## 1. First installation with native YAML

1. [Prepare PostgreSQL for a single login or separate roles](deploy.md#1-prepare-postgresql). The example uses PostgreSQL 16+, pgvector 0.8.x and a 2,048-dimensional KinFRA embedding service. Confirm the vector width before migration.
2. In the target namespace, [create one `oam-secrets` Secret and edit both manifests](deploy.md#2-create-secrets-and-configuration). The unmodified manifests reference five Secrets. Both manifests use `ghcr.io/rocke2020/open-agent-memory:0.3.13`. Set application options in the shared ConfigMap in `api.yaml`.
3. Import `api.yaml`. Wait for `database_migration` with `outcome=complete` and `GET /health/ready` with `ready=true`, `database=connected` and `schema=current`. If any check fails, leave the worker stopped and [diagnose startup](deploy.md#4-verify-and-troubleshoot).
4. Import `worker.yaml`. Look for `database_startup` with `component=worker`. The API readiness endpoint checks the API's own dependencies. [Save and recall a test memory](../../docs/quickstart.md) and open its citation to check the worker and providers.

## 2. Scaling and restarts

The API serves HTTP and Inspector on port `17333`. Scale the API for request traffic and workers for indexing backlog. OAM creates a new worker ID on each start. Another worker can reclaim unfinished work after its PostgreSQL lease expires. No fixed pod name or worker ID is required.

On shutdown a worker stops claiming jobs and waits up to `lease.shutdown_seconds` for active work. Keep the pod termination grace period above this window. The examples allow 120 seconds for a 90-second drain.
