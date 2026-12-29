# Deploy OAM with native Kubernetes YAML

[简体中文](deploy_CN.md)

## Overview

For one Secret, edit [api.yaml](api.yaml) and [worker.yaml](worker.yaml) as shown in section 2 before importing them in the cluster console. The API runs the database migrations and initializes the first administrator on startup. No separate migration Job, shell inside a container, Helm or Docker Compose is required.

Both manifests pull `ghcr.io/rocke2020/open-agent-memory:0.3.13`. If you use a mirror, set both manifests to the same mirrored image. For 0.3.9, use the [versioned native manifests](https://github.com/rocke2020/open-agent-memory/tree/v0.3.9/deploy/oam). If API pods cannot hold migration credentials, use the [Helm migration Job with separate Secrets](kubernetes.md#2-configure-external-services-and-values).

## 1. Prepare PostgreSQL

Use a dedicated UTF-8 database with PostgreSQL 16+ and pgvector 0.8.x. The sample uses 2,048 dimensions and requires halfvec HNSW. Use direct or session-pooled connections to a writable database.

**Single login for a new managed database.** Follow the [single-login requirements](../../configs/README.md#database-fields) for a fresh, dedicated database. Have the DBA install pgvector in the current schema `public` and grant a normal login `USAGE, CREATE` there. Keep `OAM_DATABASE_REQUIRE_RLS: "false"`, skip the grants below and use `OAM_DATABASE_URL` in section 2. Anyone with this database credential can access every tenant directly. Existing role-based databases must keep their layout.

**Role-separated installation (supplied manifests).**

Point all four connection strings (DSNs) at that database.

1. **Migration login** — Use it only for `OAM_MIGRATION_DSN`. It must manage roles and memberships, create and alter database objects, transfer function ownership and bypass row-level security (RLS) during backfills. Have the DBA install `vector` if this login cannot.
2. **Group roles** — Check existing cluster-wide roles and create only the missing groups below. Use the migration login or give it membership administration rights.
3. **Runtime login** — Grant database access to a non-owner with `INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS`. Complete the grants before starting the API. It opens the runtime pool immediately after migration.

```sql
CREATE ROLE oam_api NOLOGIN;
CREATE ROLE oam_queue NOLOGIN;
CREATE ROLE oam_content NOLOGIN;
```

Choose one grant scheme. For a shared runtime login, use the same login in `OAM_API_DSN`, `OAM_WORKER_QUEUE_DSN` and `OAM_WORKER_CONTENT_DSN`. Both workloads receive all three permissions.

```sql
GRANT oam_api, oam_queue, oam_content TO oam_runtime_login;
```

For separate logins, grant each account its own role and use it in the corresponding DSN.

```sql
GRANT oam_api TO oam_api_login;
GRANT oam_queue TO oam_queue_login;
GRANT oam_content TO oam_content_login;
```

Keep the migration login separate. The API pod retains access to it after startup.

## 2. Create Secrets and configuration

We recommend one `oam-secrets` Secret in the target namespace **when both the API and worker can hold every credential**. Both receive the root and web keys and all database credentials through `envFrom`, including the migration login in a role-based installation. Restrict access to the Secret and both pods. Enter credentials only in your console or secret manager.

For role-based PostgreSQL, put the keys from all five rows in the same Secret. For a single login, keep the Inspector and model keys and replace all four DSNs with `OAM_DATABASE_URL`. The two database options are mutually exclusive.

| Original Secret | Keys | Purpose |
| --- | --- | --- |
| `oam-migration` | `OAM_MIGRATION_DSN` | API startup |
| `oam-api-db` | `OAM_API_DSN` | API runtime |
| `oam-worker-db` | `OAM_WORKER_QUEUE_DSN`, `OAM_WORKER_CONTENT_DSN` | Worker |
| `oam-inspector` | `OAM_ROOT_API_KEY`, `OAM_WEB_ACCESS_KEY` | API |
| `oam-models` | `VLM_BASE_URL`, `VLM_MODEL`, `VLM_API_KEY`, `OAM_EMBEDDING_URL`, `OAM_EMBEDDING_MODEL`, `OAM_EMBEDDING_KEY` | Both |

**Edit both manifests before import**

1. In the API container's `env` in `api.yaml`, set `secretKeyRef.name` to `oam-secrets` for the root and web keys. For role-based PostgreSQL, do the same for both DSNs. For a single login, remove the entire `OAM_MIGRATION_DSN` and `OAM_API_DSN` entries.
2. Replace the entire `envFrom` block in each container in `api.yaml` and `worker.yaml` with the following block, aligned with `args`. This also supplies `OAM_DATABASE_URL` for a single login.

```yaml
envFrom:
  - secretRef: {name: oam-secrets}
  - configMapRef: {name: oam-config}
```

If the worker must never receive the root key or migration login, use role-based PostgreSQL, leave the original references intact and create the five named Secrets separately. Put only model settings in `oam-models`.

Use DSNs of the form `postgresql://LOGIN:ENCODED_PASSWORD@HOST:5432/oam?sslmode=require` by default (encrypts the connection without verifying the hostname; this deployment does not provide a CA file). For an existing installation, reuse the active root and web keys. For a fresh installation, generate them independently, for example as hex strings from 32 random bytes each. Store each as a single line with no leading or trailing whitespace. When importing a file as a Secret, omit the final newline. The web key unlocks Inspector and the root key belongs only on trusted backends.

### Settings to review before import

Edit the environment variables under `data` in the `oam-config` ConfigMap at the top of [api.yaml](api.yaml). Both workloads read that ConfigMap. Quote boolean and numeric values because ConfigMap entries are strings. For advanced settings, mount the same optional operator YAML in both workloads and set `OAM_CONFIG` to its container path. Entries supplied by the shared environment take precedence.

| Setting | Native example | What to check |
| --- | --- | --- |
| `OAM_AUTH_MODE` | `standalone` | Inspector uses a separate web key and trusted backends use the root key. |
| `OAM_DATABASE_MIGRATE_ON_STARTUP` | `true` | Only the API migrates and initializes credentials. |
| `OAM_DATABASE_REQUIRE_RLS` | `false` | Sets `database.require_rls: false`. Only role-separated installations can set it to `true` to [require forced RLS at startup](../../docs/authentication.md#runtime-row-level-security). PostgreSQL applies its policies according to the runtime role. |
| `OAM_WORKER_EMBEDDED_ENABLED` | `false` | Deploy the dedicated worker after the API is ready. |
| `OAM_EMBEDDING_DIMENSIONS` | `2048` | Confirm the actual output width before the first migration fixes it in the database. |
| `OAM_EMBEDDING_PROTOCOL` | `kinfra_multimodal` | Supply the base URL in `OAM_EMBEDDING_URL`. OAM appends `/embeddings/multimodal`. |
| `OAM_EMBEDDING_CAPABILITIES` | `embeddings,image_embeddings` | The embedding model must accept text and images in the same vector space. |
| `OAM_LIBRARY_MODALITIES` | Unset (`text,image`) | Set to `text` to restrict image uploads while keeping visual document indexing. |

Use a generation model that accepts text and images. The example embedding model is `kinfra-vl-embedding-2b`. For a different embedding service, review [model configuration](../../configs/README.md#model-protocols-and-reasoning) before changing the protocol, capabilities and width.

## 3. Start the API, then the worker

1. Import [api.yaml](api.yaml) in order as ConfigMap, Deployment and ClusterIP Service. Keep the standard image entrypoint `oam` and arguments `[api, --host, "0.0.0.0"]`. The example starts one API replica with `database.migrate_on_startup: true` and `worker.embedded_enabled: false`.
2. Check the API logs for `"stage": "database_migration"` with `"outcome": "complete"`, followed by `"stage": "database_startup"` and `Application startup complete`. Confirm `GET /health/ready` reports `ready=true`, `database=connected` and `schema=current`. On failure, keep workers stopped. The startup probe allows 30 minutes. For longer backfills, increase the probe budget, Deployment progress deadline (31 minutes) and rollout timeout (32 minutes) together.
3. Import [worker.yaml](worker.yaml) with arguments `[worker]`. Check the API and worker `database_startup` logs for `require_rls=false` by default. If you enabled the check, verify `require_rls=true` and `rls_active_tables = rls_content_tables > 0` for both processes. The worker never runs migrations. Scale replicas after the first successful startup. PostgreSQL serializes concurrent API migrations and first-credential initialization.
4. Route the internal gateway to `oam-api:17333`. Preserve `Host` and `Authorization`, and overwrite `X-Forwarded-Proto` with the original scheme. Inspector sign-in does not require `FORWARDED_ALLOW_IPS`. Keep the service private. Restart affected pods after changing the ConfigMap, Secrets or a custom operator file.

Run these Bash commands from the repository root. Check the context and set `NS` to your existing namespace. The commands use the manifests edited in section 2. For split Secrets, check the five names in the table instead. Stop on any error.

```bash
NS=oam
(
  set -euo pipefail
  kubectl config current-context
  kubectl -n "$NS" get secret oam-secrets -o name
)
```

Start the API and check the migration log and readiness probe.

```bash
(
  set -euo pipefail
  kubectl -n "$NS" apply -f deploy/k8s/api.yaml
  kubectl -n "$NS" rollout status deployment/oam-api --timeout=32m
  kubectl -n "$NS" logs deployment/oam-api --tail=100
)
```

After API readiness, start the worker in the same shell. The manifest waits for 30 seconds of continuous pod readiness to catch early exits. Verify indexing separately.

```bash
(
  set -euo pipefail
  kubectl -n "$NS" apply -f deploy/k8s/worker.yaml
  kubectl -n "$NS" rollout status deployment/oam-worker --timeout=5m
  kubectl -n "$NS" logs deployment/oam-worker --tail=100
)
```

## 4. Verify and troubleshoot

With the internal gateway URL in `OAM_BASE_URL`, use Bash, curl and jq to check what the API loaded. For a local check, run `kubectl -n "$NS" port-forward svc/oam-api 17333:17333` and use `http://127.0.0.1:17333` in another terminal.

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

1. With the example settings, both modality lists include `image`. Check the model ID and protocol against your endpoint. Sign in at `/ui/` with the web key. Verify `GET /v1/users` returns 401 anonymously and 200 with the root bearer key.
2. API readiness does not test the dedicated worker or providers. [Save and recall a test memory](../../docs/quickstart.md) with a dedicated test user. Wait for `memory_ready` and `links_ready`, then open the citation. Indexing can incur provider charges.
3. If startup reports a missing `oam_capacity_configure(jsonb)`, run the following with the API login. Check that the function resolves and the migration registry reaches 0070 for this schema. Compare the database and schema with the migration target. If the registry is current but the function is missing, investigate the search path or schema drift before retrying.

```sql
SELECT current_database(), current_user, current_schemas(true),
       to_regprocedure('oam_capacity_configure(jsonb)');
SELECT max(version) FROM public.schema_migrations;
```

For a failed migration or credential bootstrap, check the migration connection string, database privileges, embedding width and active root credential. Fix the underlying issue before restarting. A pod rollback does not undo committed migrations. For interrupted credential delivery, use [bootstrap recovery](../../docs/operations.md#3-bootstrap-and-credentials).

**Upgrading an existing installation?** To keep `sslmode=verify-full`, supply a custom CA mount at the `sslrootcert` path for the API, worker and any migration Job or hook. Only switch the DSNs to `sslmode=require` and remove `sslrootcert` if you accept connections without hostname verification. Back up PostgreSQL, drain work and stop the old replicas. Keep the database, active root key and embedding settings. Start the new API, wait for readiness, then start the worker.
