# Deploy OAM with native Kubernetes YAML

[简体中文](deploy_CN.md)

## Overview

Use [api.yaml](api.yaml) first and [worker.yaml](worker.yaml) after the API is ready. You can import these files directly in a Kubernetes console. The API runs the database migrations and initializes the first administrator on startup. No separate migration Job, shell inside a container, Helm or Docker Compose is required.

Both manifests target `ghcr.io/rocke2020/open-agent-memory:0.3.9`. Confirm the image is available in your registry. If you use a mirror, update both files to the same mirrored digest. If API pods cannot hold migration credentials, use the [separate migration Job](../kubernetes.md#3-migrate-then-grant-runtime-roles).

## 1. Prepare PostgreSQL

Use a dedicated UTF-8 database on PostgreSQL 16+ with pgvector 0.8.x. The example uses 2,048 dimensions and needs halfvec HNSW support. All connection strings (DSNs) must reach the same writable database through direct or session-pooled connections.

1. Provision a migration login with authority to create the vector extension or have the DBA install it first. It must manage roles and memberships, create and alter schema objects, transfer function ownership and bypass row-level security (RLS) for backfills.
2. Create the following groups once if missing, using the migration login or giving it membership administration rights. PostgreSQL roles are cluster-wide. Verify existing roles before reusing them. The first migration accepts pre-existing groups.
3. Provision three non-owner logins with `INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS` and database access. Grant the roles below before the first start. The API opens its runtime pool immediately after migration.

```sql
CREATE ROLE oam_api NOLOGIN;
CREATE ROLE oam_queue NOLOGIN;
CREATE ROLE oam_content NOLOGIN;

GRANT oam_api TO oam_api_login;
GRANT oam_queue TO oam_queue_login;
GRANT oam_content TO oam_content_login;
```

For a single existing runtime login, use `GRANT oam_api, oam_queue, oam_content TO oam_runtime_login;` instead of the three grants. This combines API and worker permissions. Keep the migration login separate. The example enforces RLS on runtime content connections. The API pod has access to the migration credential even after startup, so restrict pod access accordingly.

## 2. Create Secrets and configuration

Select the target cluster and namespace. Create these objects there using your secret manager or console. Keep credentials out of the manifests.

| Object | Keys | Used by |
| --- | --- | --- |
| Secret `oam-migration` | `OAM_MIGRATION_DSN` | API startup |
| Secret `oam-api-db` | `OAM_API_DSN` | API runtime |
| Secret `oam-worker-db` | `OAM_WORKER_QUEUE_DSN`, `OAM_WORKER_CONTENT_DSN` | Worker |
| Secret `oam-inspector` | `OAM_ROOT_API_KEY`, `OAM_WEB_ACCESS_KEY` | API |
| Secret `oam-models` | `VLM_BASE_URL`, `VLM_MODEL`, `VLM_API_KEY`, `OAM_EMBEDDING_URL`, `OAM_EMBEDDING_MODEL`, `OAM_EMBEDDING_KEY` | Both |
| ConfigMap `oam-db-ca` | `ca.crt` | Both |

Use DSNs of the form `postgresql://LOGIN:ENCODED_PASSWORD@HOST:5432/oam?sslmode=verify-full&sslrootcert=/etc/oam/db-ca/ca.crt`. Generate the root and web keys independently, for example as hex strings from 32 random bytes each. Store each as a single line with no leading or trailing whitespace. When importing a file as a Secret, omit the final newline. The web key unlocks Inspector and the root key belongs only on trusted backends.

The first object in [api.yaml](api.yaml) provides `oam-config`. Both processes read `OAM_CONFIG=/etc/oam/operator.yaml`. The example selects a text-and-image VLM and a KinFRA multimodal embedding endpoint such as `kinfra-vl-embedding-2b`. Supply the provider base URLs. OAM appends `/embeddings/multimodal` for this embedding protocol. Confirm your provider returns the configured vector width before starting. The first migration fixes the vector width.

## 3. Start the API, then the worker

1. Import [api.yaml](api.yaml) in order as ConfigMap, Deployment and ClusterIP Service. Keep the standard image entrypoint `oam` and arguments `[api, --host, "0.0.0.0"]`. The example starts one API replica with `database.migrate_on_startup: true` and `worker.embedded_enabled: false`.
2. Check the API logs for `"stage": "database_migration"` with `"outcome": "complete"`, followed by `"stage": "database_startup"` and `Application startup complete`. Confirm `GET /health/ready` reports `ready=true`, `database=connected` and `schema=current`. On failure, keep workers stopped. The startup probe allows 30 minutes. For longer backfills, increase the probe budget, Deployment progress deadline (31 minutes) and rollout timeout (32 minutes) together.
3. Import [worker.yaml](worker.yaml) with arguments `[worker]`. Confirm the worker logs report `"component": "worker"` with active RLS on all content tables. The worker never runs migrations. Scale replicas after the first successful startup. PostgreSQL serializes concurrent API migrations and first-credential initialization.
4. Route the internal gateway to `oam-api:17333`. Preserve `Host` and `Authorization`, forward the HTTPS scheme and configure `FORWARDED_ALLOW_IPS` on the API for trusted proxy addresses. Keep the service private. Restart affected pods after changing Secrets or the mounted operator file.

If you use kubectl, run from the repository root with the intended context and namespace selected. Inspect readiness before issuing the worker command.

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

## 4. Verify and troubleshoot

1. Check `GET /v1/capabilities` for `auth_mode=shared_key` and `features.inspector_web_login=true`. The YAML uses `auth.mode: standalone` with the supplied root key. Open `/ui/` with the web key. Verify `GET /v1/users` returns 401 anonymously and 200 with the root bearer key.
2. Save a synthetic memory, wait for `memory_ready` and `links_ready`, then recall it and open the cited source. This exercises the worker and model endpoints. [First memory walkthrough](../../docs/start-here.md)
3. If startup reports a missing `oam_capacity_configure(jsonb)`, run the following with the API login. Check that the function resolves and the migration registry reaches 0070 for this schema. Compare the database and schema with the migration target. If the registry is current but the function is missing, investigate the search path or schema drift before retrying.

```sql
SELECT current_database(), current_user, current_schemas(true),
       to_regprocedure('oam_capacity_configure(jsonb)');
SELECT max(version) FROM public.schema_migrations;
```

For a failed migration or credential bootstrap, check the migration Secret, database privileges, embedding width and active root credential. Fix the underlying issue before restarting. A pod rollback does not undo committed migrations. For interrupted credential delivery, use [bootstrap recovery](../../docs/operations.md#3-bootstrap-and-credentials).

**Upgrading an existing installation?** Back up PostgreSQL, drain work and stop the old replicas. Keep the database, active root key and embedding settings. Start the new API, wait for readiness, then start the worker.
