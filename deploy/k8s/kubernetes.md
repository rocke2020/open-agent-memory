# Run OAM on Kubernetes with Helm

## Overview

Deploy the standard OAM image as two API pods and two worker pods. The API serves Memory Inspector, saves incoming data, queues jobs and searches existing indexes. Workers claim jobs to build indexes, generate Insights and refresh Profiles. All pods share one managed PostgreSQL database with pgvector, including original evidence, indexes and the work queue. The pods use external embedding and generation endpoints over HTTPS.

**API and worker pods can start in either order or in parallel** once PostgreSQL is ready, migrations have completed and runtime roles are configured. The chart disables the embedded worker, so queued jobs wait until a worker pod is available.

For a console deployment with automatic migration during API startup, use the [0.3.14 native Kubernetes manifests](README.md). Helm runs migrations in a separate Job.

For one API and one worker on the same node with a shared API key and separate Inspector sign-in, use the [single-node deployment example](kubernetes-single-node.md).

This guide uses a manual Job so the DBA can grant roles after migration. If the DBA can pre-grant the runtime roles, follow [automatic migration with Helm](../helm/README.md#1-install-with-an-automatic-migration-job) instead of the manual Job in section 3.

## 1. Prepare PostgreSQL and the namespace

Use Bash, Helm 3 and `kubectl` configured for Kubernetes 1.27 or later with pod topology spread label matching enabled. The examples use release `oam`, namespace `oam`, and run from the repository root. Start with a separate staging PostgreSQL cluster and provider credentials. PostgreSQL roles are cluster-wide. If environments share a PostgreSQL cluster, have the DBA provision distinct login names and restrict `CONNECT` on each database, including default `PUBLIC` grants, before applying the OAM role grants. Use a dedicated UTF-8 database on PostgreSQL 16 or later with the `vector` extension and HNSW support. Vectors from 2,001 to 4,000 dimensions also require `halfvec` HNSW support. Keep access private and enable backups and point-in-time recovery on the managed service. [Kubernetes topology spread](https://kubernetes.io/docs/concepts/scheduling-eviction/topology-spread-constraints/) · [OAM vector index policy](../../docs/operations.md#vector-index-policy)

1. Use a direct writable endpoint for the migration and runtime roles. OAM uses session advisory locks, so a transaction-mode pooler is unsuitable. Use `sslmode=require` by default to encrypt the connection without verifying the hostname. These deployments do not provide a CA file.
2. Verify the migration login can create extensions, or ask the DBA to enable `vector` in the `public` schema first. The migration login also needs authority to create and grant roles, own or change schema objects, and transfer function ownership to the OAM roles. It needs effective `BYPASSRLS` or superuser privileges for migrations that backfill forced row-level security tables. Check `current_user` against `pg_roles` for `rolbypassrls` and `rolsuper`. If the managed service cannot supply the necessary migration authority, resolve that with the provider before proceeding. Runtime logins must remain non-owner, non-superuser and `NOBYPASSRLS`. [PostgreSQL row security](https://www.postgresql.org/docs/current/ddl-rowsecurity.html) · [Example OAM backfill](../../migrations/0057_resource_titles.sql)
3. Reserve connections for both worker pools and the API pool. With two replicas of each and default settings, the pool ceilings total 60 connections. Allow another 10 for admitted API requests and additional headroom for pending admission, probes, rollout surge and DBA sessions. API and worker counts can change independently, but the deployment-wide model and indexing limits are shared in PostgreSQL.

```bash
kubectl config current-context
kubectl create namespace oam
```

If the namespace is managed by your platform team, use that existing object. Allow egress to the PostgreSQL primary, DNS and the selected model endpoints through the company’s network policies. Apply your provider’s settings for private routes and firewall rules.

## 2. Configure external services and values

For the simplest setup, create one `oam-secrets` Secret in the release namespace **only if both runtime workloads can hold every credential**. The API and worker receive the entire Secret through `envFrom`, including the migration login and root key. The manual Job receives only the migration DSN and root key in this example. Keep credentials out of Helm values.

| Purpose | Keys in `oam-secrets` |
| --- | --- |
| Migration and bootstrap | `OAM_MIGRATION_DSN`, `OAM_ROOT_API_KEY` |
| API and worker | `OAM_API_DSN`, `OAM_WORKER_QUEUE_DSN`, `OAM_WORKER_CONTENT_DSN` |
| Models | `OAM_EMBEDDING_URL`, `OAM_EMBEDDING_MODEL`, `OAM_EMBEDDING_KEY`, `VLM_BASE_URL`, `VLM_MODEL`, `VLM_API_KEY` |

Use separate database logins for migration, API, worker queue and worker content. Each DSN uses the form `postgresql://LOGIN:URI_ENCODED_PASSWORD@DB_HOST:5432/oam?sslmode=require`. Generate a root key for a fresh database with `openssl rand -hex 24` and store it securely. Reuse the active root key for an existing database.

Copy [values-example.yaml](../helm/values-example.yaml) to `$HOME/oam-values.yaml`. Add this top-level block to keep per-user authentication. Leave out `OAM_WEB_ACCESS_KEY`. If only the Job may receive the migration login, skip this block and use the [default split Secrets](../helm/README.md#3-configure-the-chart) with only model settings in `oam-models`.

```yaml
secrets:
  migration: oam-secrets
  apiDatabase: oam-secrets
  workerDatabase: oam-secrets
  models: oam-secrets
  inspector: ""
```

Set `OAM_EMBEDDING_URL` to your provider’s protocol base URL, for example `https://embed.example.com/v1`. The default protocol appends `/embeddings`. Supply the provider’s exact model ID and configure the vector width the provider actually returns. Use `VLM_BASE_URL`, `VLM_MODEL` and `VLM_API_KEY` for the generation endpoint used to learn from source material. A text-only embedding endpoint can work with an image-capable generation endpoint. Enable image embeddings only if the configured embedding protocol and model support image inputs in the same vector space. [Model and vector configuration](../../docs/operations.md#1-configuration)

The example runs two API and two worker replicas with 1,024-dimensional text embeddings. Adjust your copy before the first migration and use it throughout. The commands below disable automatic hooks with `--set migration.hooks=false`.

In 0.3.9, `oamConfig.resource.library_modalities: [text]` restricts image uploads in both the Inspector and API without changing the embedding capabilities. For an embedding endpoint with no authentication, set `oamConfig.models.embedding.api_key_env: null` and omit `OAM_EMBEDDING_KEY`. For multimodal providers, configure the binding with `capabilities: [embeddings, image_embeddings]` and set `oamConfig.resource.library_modalities: [text, image]` to allow image uploads. Validate image/PDF indexing against that endpoint. Use the same values and image for migration, API and workers. Keep the embedding model, prefixes and dimensions consistent for an existing database. To change dimensions, create a new database and reindex the originals there. A model change can also require re-embedding when the dimensions match.

## 3. Migrate, then grant runtime roles

For this manual path, leave `migration.hooks` off. Run the migration separately so an operator can inspect its result before any workload starts. Pick a unique `migration_job` name for each attempt. The same command works for a new database and an upgrade of an already keyed database.

```bash
(
  set -euo pipefail
  migration_job=oam-migrate-0314-1
  helm template oam deploy/helm --namespace oam -f "$HOME/oam-values.yaml" --set migration.hooks=false \
    --set-string migration.jobName="$migration_job" --show-only templates/migration.yaml \
    | kubectl -n oam create -f -
  kubectl -n oam wait --for=condition=complete --timeout=30m "job/$migration_job"
  kubectl -n oam logs "job/$migration_job"
)
```

A timeout does not stop the Job. Check the Job, Pod events, logs and database activity. Let an active migration finish. If the Pod cannot start, for example because the image cannot be pulled, confirm the namespace and Job name, then delete that Job to cancel the attempt. Before retrying a failed or cancelled attempt, verify that no Pod or database session is still migrating, check the schema, fix the cause and use a new Job name. Wait for successful completion before granting runtime privileges or starting workloads.

After the first migration, have the DBA run the repository’s [runtime role script](../runtime-roles.sql) against this database with `OAM_API_DB_PASSWORD`, `OAM_QUEUE_DB_PASSWORD` and `OAM_CONTENT_DB_PASSWORD` supplied securely to `psql`. The script creates `oam_api_login`, `oam_queue_login` and `oam_content_login` if absent and grants `oam_api`, `oam_queue` and `oam_content` respectively. If the DBA provisions the logins externally, grant those same roles separately and use the matching logins in the DSNs. Repeating the script leaves existing passwords in place. [Credential bootstrap and recovery](../../docs/operations.md#3-bootstrap-and-credentials)

Use a password-free `OAM_DBA_DSN` on the DBA host, for example with `sslmode=require`. Supply the DBA password through a protected `PGPASSFILE` or the interactive `psql` prompt. [PostgreSQL password file](https://www.postgresql.org/docs/current/libpq-pgpass.html)

```bash
psql -X "$OAM_DBA_DSN" -f deploy/runtime-roles.sql
```

## 4. Install and connect

Install the API and worker workloads after migration and grants. The API Service starts as a `ClusterIP`, reachable only through the cluster network. For a company HTTPS endpoint, route your internal Gateway or load balancer to `oam-api:17333`. The chart can create an Ingress if you set `ingress.enabled`, `ingress.className`, `ingress.host` and `ingress.tlsSecretName`. Set controller-specific ingress annotations through `ingress.annotations`. Route `/` so `/ui/`, its assets and `/v1/*` share a hostname. Preserve `Host` and `Authorization`, forward the original HTTPS scheme and match proxy body and timeout limits to your expected uploads and API requests. Overwrite client-supplied `X-Forwarded-Proto` with the original scheme. Inspector sign-in works with the default empty `api.forwardedAllowIPs`. Verify sign-in through the gateway.

```bash
(
  set -euo pipefail
  helm lint --strict deploy/helm -f "$HOME/oam-values.yaml" --set migration.hooks=false
  helm upgrade --install oam deploy/helm --namespace oam -f "$HOME/oam-values.yaml" --set migration.hooks=false \
    --wait --timeout 10m
  kubectl -n oam rollout status deployment/oam-api --timeout=5m
  kubectl -n oam rollout status deployment/oam-worker --timeout=5m
  kubectl -n oam get deployments,pods,svc -l app.kubernetes.io/instance=oam
)
```

For an initial operator-only check, run `kubectl -n oam port-forward svc/oam-api 17333:17333` and use `http://127.0.0.1:17333` in a separate shell. Repeat the checks against your actual company HTTPS URL before onboarding users.

The chart defaults to `api_key` mode. An administrator creates each collection and issues its personal key by sending `POST /v1/users` with `Authorization: Bearer <root-key>` and JSON such as `{"user_id":"oam-smoke"}`. Store the returned `secret` securely. Users open `/ui/` and enter their user ID and personal key. Agents use that same user ID and key for API calls. Company SSO at the gateway can control who reaches the service. OAM still checks collection access with its own credentials. [Authentication](../../docs/authentication.md) · [User administration API](../../docs/api.md#2-administration)

## 5. Verify before opening access

Run the following with the expected HTTPS address in `OAM_BASE_URL`. Confirm the ready payload reports a live database and the current schema. The API’s readiness check covers its own database path. Worker rollouts wait for 30 seconds of Kubernetes pod readiness to catch fast startup failures. Confirm that workers can claim work and that providers respond by indexing and recalling a synthetic source.

```bash
(
  set -euo pipefail
  curl -fsS --connect-timeout 5 --max-time 15 "$OAM_BASE_URL/health/ready" \
    | jq -e '.ready and .database == "connected" and .schema == "current"'
  curl -fsS --connect-timeout 5 --max-time 15 "$OAM_BASE_URL/v1/capabilities" \
    | jq -e '.auth_mode == "api_key"'
)
```

1. Optionally run `kubectl -n oam exec deployment/oam-api -- oam preflight --json`. The command makes provider requests. Verify it reports the expected models and ready roles. Follow with a real indexing request to validate the worker and the returned embedding width.
2. Use a synthetic user in staging to run the [retain, readiness and cited recall example](../../docs/quickstart.md). Require a succeeded operation with `memory_ready` and `links_ready`, then check that a citation opens the expected original. In Inspector, sign in at the company HTTPS address and open the same source. Try a second existing user’s collection with the first user’s key and verify that access is denied.
3. In staging, roll the API and workers while sending authenticated requests. Check that accepted operations remain readable and confirm each workload still has replicas on separate nodes after rollout. The chart spreads each revision across eligible nodes. Leave resource headroom on both nodes so the scheduler can place a replacement during a rollout. Check recovery on your managed database separately by restoring a backup into an isolated database and retrieving a known citation.

## 6. Operate and upgrade

- The API waits five seconds before shutdown to give Kubernetes Service endpoint changes time to propagate. Test this window with the company’s ingress or gateway and reuse the same idempotency key when a write response is ambiguous. [Pod termination flow](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/#pod-termination-flow)
- Track API readiness and latency, worker restarts, queued operation age and failures, database connections and provider errors. Each worker claims durable work through PostgreSQL. A replacement can resume after the old lease expires. A provider may still charge for work sent by an interrupted pod. Keep `worker.terminationGracePeriodSeconds` greater than OAM’s `lease.shutdown_seconds` to allow drains. [Worker leases and recovery](../../docs/operations.md#4-limits-and-failure-ownership)
- Size API and worker pods from observed load. Keep separate pools and allow rollout connection headroom. Change database-wide capacity through the documented `oam model-permits configure` procedure with all API and worker processes stopped. Use identical effective shared settings in all replicas. [Deployment capacity and limits](../../docs/operations.md#4-limits-and-failure-ownership)
- After rotating any field in the shared Secret, roll both workloads to refresh their environments. For example, `kubectl -n oam rollout restart deployment/oam-api deployment/oam-worker` reloads model credentials for both roles. For configuration changes, use `helm upgrade`. Operator YAML changes trigger a pod rollout. Verify the same retain and recall flow after rotation.
- Remove the obsolete `database.caConfigMap` value. To keep `sslmode=verify-full`, supply a custom CA mount at the `sslrootcert` path for the API, worker and any migration Job or hook. Only switch the DSNs to `sslmode=require` and remove `sslrootcert` if you accept connections without hostname verification.
- Before a schema-changing upgrade, review release notes and rehearse from a restored copy. Block writes, drain accepted work, back up PostgreSQL, and stop both old workloads. With automatic hooks, use `kubectl -n oam scale deployment/oam-api deployment/oam-worker --replicas=0` to stop the old workloads. A Helm upgrade runs its pre-upgrade Job before applying replica changes. Confirm `kubectl -n oam get pods -l app.kubernetes.io/instance=oam` shows no application pods, including terminating pods. For the manual path, run the explicit Job with the new release image and values before upgrading. For automatic migration, run the [Helm upgrade](../helm/README.md#1-install-with-an-automatic-migration-job) with hooks enabled and the desired replica counts. Verify readiness and an existing citation before reopening traffic. A Helm rollback only restores Kubernetes resources. Plan a tested database restore or use a compatible application version if you must roll back after a migration. [OAM release notes](../../docs/releases/README.md)
