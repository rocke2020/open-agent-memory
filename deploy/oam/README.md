# Open Agent Memory on Kubernetes

[English deployment guide](deploy.md) · [简体中文部署指南](deploy_CN.md)

## Overview

For a first installation, start **one API replica, then one worker**. Import the two YAML files in your Kubernetes console or use kubectl. The API initializes the OAM schema in PostgreSQL on startup and serves HTTP and Memory Inspector on port `17333`. The worker processes queued indexing jobs.

Both manifests target `ghcr.io/rocke2020/open-agent-memory:0.3.9`. Confirm your cluster can pull this version before you start. If you use a mirror, change both image references to the same mirrored digest.

## 1. Prepare the deployment

1. **Database administrator** — [Prepare PostgreSQL and runtime grants](deploy.md#1-prepare-postgresql) before starting the API. The example uses PostgreSQL 16+, pgvector 0.8.x and separate migration and runtime credentials.
2. **Cluster operator** — [Create the Secrets and database CA ConfigMap](deploy.md#2-create-secrets-and-configuration) in the target namespace. Point all database connections at the same writable database. Keep credentials in Secrets.
3. **Deployment owner** — Check the embedding model and vector width in [api.yaml](api.yaml). The example uses KinFRA multimodal embeddings with 2,048 dimensions. The first migration fixes the vector width in PostgreSQL.

## 2. Start in order

| Import | What starts | Check before continuing |
| --- | --- | --- |
| [api.yaml](api.yaml) | ConfigMap, API Deployment and internal Service | The API logs `database_migration` with outcome `complete`. Wait for `GET /health/ready` to report `ready=true`, `database=connected` and `schema=current`. |
| [worker.yaml](worker.yaml) | Worker Deployment | The worker logs `database_startup` with `component=worker`. Confirm `rls_active_tables` equals `rls_content_tables` and both are positive. |

The API manifest enables automatic migration and disables the embedded worker. If migration fails, leave the worker stopped and [check the database and credentials](deploy.md#4-verify-and-troubleshoot). The worker never runs migrations. If your policy keeps migration credentials out of API pods, use the [separate migration Job](../kubernetes.md#3-migrate-then-grant-runtime-roles).

## 3. Verify before routing traffic

1. Open `/ui/` through the internal gateway with the Inspector web key. Confirm that anonymous requests to `GET /v1/users` return 401 and the root bearer key returns 200.
2. [Run the HTTP example](../../docs/quickstart.md) with the gateway URL and a dedicated test user ID. Wait for `memory_ready` and `links_ready`, then open the cited source. This checks the worker, model endpoints and stored evidence together.
3. Scale replicas as needed. OAM assigns each worker a new ID at startup and recovers expired claims through PostgreSQL. Keep the worker’s 120-second termination grace period above the default 90-second shutdown window.
