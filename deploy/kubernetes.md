# Run OAM on Kubernetes with Helm

## Overview

Deploy the standard OAM image as two API pods and two worker pods. The API serves Memory Inspector, saves incoming data, queues jobs and searches existing indexes. Workers claim jobs to build indexes, generate Insights and refresh Profiles. All pods share one managed PostgreSQL database with pgvector, including original evidence, indexes and the work queue. The pods use external embedding and generation endpoints over HTTPS.

**API and worker pods can start in either order or in parallel** once PostgreSQL is ready, migrations have completed and runtime roles are configured. The chart disables the embedded worker, so queued jobs wait until a worker pod is available.

For a console deployment with automatic migration during API startup, use the [0.3.9 native Kubernetes manifests](oam/README.md). The Helm procedure below keeps migration credentials in a separate Job.

For one API and one worker on the same node with a shared API key and separate Inspector sign-in, use the [single-node deployment example](kubernetes-single-node.md).

The chart at `deploy/helm/oam` follows Hindsight’s separate API and worker workloads and support for existing Kubernetes Secrets. OAM workers use a Deployment because they can reclaim work through PostgreSQL under a new worker identity. OAM uses a separate migration Job and database credentials for each runtime role. [Hindsight Helm chart](https://github.com/vectorize-io/hindsight/tree/605f5a9b51ca84a01efe8785b1323ee8170b7ba4/helm/hindsight)

## 1. Prepare PostgreSQL and the namespace

Use Helm and `kubectl` configured for Kubernetes 1.27 or later with pod topology spread label matching enabled. The examples use release `oam`, namespace `oam`, and run from the repository root. Start with a separate staging PostgreSQL cluster and provider credentials. PostgreSQL roles are cluster-wide. If environments share a PostgreSQL cluster, have the DBA provision distinct login names and restrict `CONNECT` on each database, including default `PUBLIC` grants, before applying the OAM role grants. Use a dedicated UTF-8 database on PostgreSQL 16 or later with the `vector` extension and HNSW support. Vectors from 2,001 to 4,000 dimensions also require `halfvec` HNSW support. Keep access private and enable backups and point-in-time recovery on the managed service. [Kubernetes topology spread](https://kubernetes.io/docs/concepts/scheduling-eviction/topology-spread-constraints/) · [OAM vector index policy](../docs/operations.md#vector-index-policy)

1. Use a direct writable endpoint for the migration and runtime roles. OAM uses session advisory locks, so a transaction-mode pooler is unsuitable. Use `sslmode=verify-full` with the provider’s CA and the hostname in the server certificate. [PostgreSQL TLS verification](https://www.postgresql.org/docs/current/libpq-ssl.html)
2. Verify the migration login can create extensions, or ask the DBA to enable `vector` in the `public` schema first. The migration login also needs authority to create and grant roles, own or change schema objects, and transfer function ownership to the OAM roles. It needs effective `BYPASSRLS` or superuser privileges for migrations that backfill forced row-level security tables. Check `current_user` against `pg_roles` for `rolbypassrls` and `rolsuper`. If the managed service cannot supply the necessary migration authority, resolve that with the provider before proceeding. Runtime logins must remain non-owner, non-superuser and `NOBYPASSRLS`. [PostgreSQL row security](https://www.postgresql.org/docs/current/ddl-rowsecurity.html) · [Example OAM backfill](../migrations/0057_resource_titles.sql)
3. Reserve connections for both worker pools and the API pool. With two replicas of each and default settings, the pool ceilings total 60 connections. Allow another 10 for admitted API requests and additional headroom for pending admission, probes, rollout surge and DBA sessions. API and worker counts can change independently, but the deployment-wide model and indexing limits are shared in PostgreSQL.

```bash
kubectl config current-context
kubectl create namespace oam
kubectl -n oam create configmap oam-db-ca --from-file=ca.crt=/path/to/provider-ca.pem
```

If the namespace and CA ConfigMap are managed by your platform team, use those existing objects. Allow egress to the PostgreSQL primary, DNS and the selected model endpoints through the company’s network policies. Apply your provider’s settings for private routes and firewall rules.

## 2. Configure external services and values

Have your secret manager create these Secrets in the same namespace. Helm values contain the object names. Keep passwords, DSNs and keys in the Secrets.

| Secret | Required keys | Consumer |
| --- | --- | --- |
| `oam-migration` | `OAM_MIGRATION_DSN`, `OAM_ROOT_API_KEY` | Explicit migration Job |
| `oam-api-db` | `OAM_API_DSN` | API pods |
| `oam-worker-db` | `OAM_WORKER_QUEUE_DSN`, `OAM_WORKER_CONTENT_DSN` | Worker pods |
| `oam-models` | `OAM_EMBEDDING_URL`, `OAM_EMBEDDING_MODEL`, `OAM_EMBEDDING_KEY`, `VLM_BASE_URL`, `VLM_MODEL`, `VLM_API_KEY` | API and worker pods |

Use separate database logins for API, worker queue and worker content. With the CA ConfigMap, each DSN uses the form `postgresql://LOGIN:URI_ENCODED_PASSWORD@DB_HOST:5432/oam?sslmode=verify-full&sslrootcert=/etc/oam/db-ca/ca.crt`. Generate a random root API key, for example with `openssl rand -hex 24`, and keep it in the company’s administrator vault to manage users and run later migrations. Put only model settings in `oam-models` because all its entries are passed to both runtime workloads.

Set `OAM_EMBEDDING_URL` to your provider’s protocol base URL, for example `https://embed.example.com/v1`. The default protocol appends `/embeddings`. Supply the provider’s exact model ID and configure the vector width the provider actually returns. Use `VLM_BASE_URL`, `VLM_MODEL` and `VLM_API_KEY` for the generation endpoint used to learn from source material. A text-only embedding endpoint can work with an image-capable generation endpoint. Enable image embeddings only if the configured embedding protocol and model support image inputs in the same vector space. [Model and vector configuration](../docs/operations.md#1-configuration)

Save the following as `oam-values.yaml` in your deployment configuration. The example uses a 1,024-dimension text embedding model. Replace the dimension before first migration if your provider returns a different width. Change the image reference to your approved image digest or mirror if required. The default selects the chart’s app version.

```yaml
database:
  caConfigMap: oam-db-ca
api:
  replicas: 2
worker:
  replicas: 2
oamConfig:
  index:
    embedding_dimensions: 1024
  resource:
    library_modalities: [text]
```

In the 0.3.8 image, `oamConfig.resource.library_modalities: [text]` restricts local image uploads only in the Inspector. An image built from this checkout also enforces the policy in the API. For an embedding endpoint with no authentication, set `oamConfig.models.embedding.api_key_env: null` and omit `OAM_EMBEDDING_KEY`. For multimodal providers, configure the binding with `capabilities: [embeddings, image_embeddings]` and set `oamConfig.resource.library_modalities: [text, image]` to allow image uploads. Validate image/PDF indexing against that endpoint. Use the same values and image for migration, API and workers. Keep the embedding model, prefixes and dimensions consistent for an existing database. To change dimensions, create a new database and reindex the originals there. A model change can also require re-embedding when the dimensions match.

## 3. Migrate, then grant runtime roles

Run the migration separately so an operator can inspect its result before any workload starts. Pick a unique `migration_job` name for each attempt. The same command works for a new database and an upgrade of an already keyed database.

```bash
set -o pipefail
migration_job=oam-migrate-038-1
helm template oam deploy/helm/oam --namespace oam -f oam-values.yaml \
  --set-string migration.jobName="$migration_job" --show-only templates/migration.yaml \
  | kubectl -n oam create -f -
kubectl -n oam wait --for=condition=complete --timeout=30m "job/$migration_job"
kubectl -n oam logs "job/$migration_job"
```

If the Job fails, correct the cause and use a new Job name. If the wait times out, inspect the existing Job and logs before doing anything else. A timeout leaves the Job running. Wait for successful completion before granting runtime privileges or starting the API and workers.

After the first migration, have the DBA run the repository’s [runtime role script](runtime-roles.sql) against this database with `OAM_API_DB_PASSWORD`, `OAM_QUEUE_DB_PASSWORD` and `OAM_CONTENT_DB_PASSWORD` supplied securely to `psql`. The script creates `oam_api_login`, `oam_queue_login` and `oam_content_login` if absent and grants `oam_api`, `oam_queue` and `oam_content` respectively. If the DBA provisions the logins externally, grant those same roles separately and use the matching logins in the DSNs. Repeating the script leaves existing passwords in place. [Credential bootstrap and recovery](../docs/operations.md#3-bootstrap-and-credentials)

Use a password-free `OAM_DBA_DSN` with the CA path on the DBA host. Supply the DBA password through a protected `PGPASSFILE` or the interactive `psql` prompt. [PostgreSQL password file](https://www.postgresql.org/docs/current/libpq-pgpass.html)

```bash
psql -X "$OAM_DBA_DSN" -f deploy/runtime-roles.sql
```

## 4. Install and connect

Install the API and worker workloads after migration and grants. The API Service starts as a `ClusterIP`, reachable only through the cluster network. For a company HTTPS endpoint, route your internal Gateway or load balancer to `oam-api:17333`. The chart can create an Ingress if you set `ingress.enabled`, `ingress.className`, `ingress.host` and `ingress.tlsSecretName`. Set controller-specific ingress annotations through `ingress.annotations`. Route `/` so `/ui/`, its assets and `/v1/*` share a hostname. Preserve the original `Authorization` header, use a trusted certificate, and match proxy body and timeout limits to your expected uploads and API requests.

```bash
helm lint --strict deploy/helm/oam -f oam-values.yaml
helm upgrade --install oam deploy/helm/oam --namespace oam -f oam-values.yaml \
  --wait --timeout 10m
kubectl -n oam rollout status deployment/oam-api --timeout=5m
kubectl -n oam rollout status deployment/oam-worker --timeout=5m
kubectl -n oam get deployments,pods,svc -l app.kubernetes.io/instance=oam
```

For an initial operator-only check, run `kubectl -n oam port-forward svc/oam-api 17333:17333` and use `http://127.0.0.1:17333` in a separate shell. Repeat the checks against your actual company HTTPS URL before onboarding users.

The chart defaults to `api_key` mode. An administrator creates each collection and issues its personal key by sending `POST /v1/users` with `Authorization: Bearer <root-key>` and JSON such as `{"user_id":"oam-smoke"}`. Store the returned `secret` securely. Users open `/ui/` and enter their user ID and personal key. Agents use that same user ID and key for API calls. Company SSO at the gateway can control who reaches the service. OAM still checks collection access with its own credentials. [Authentication](../docs/authentication.md) · [User administration API](../docs/api.md#2-administration)

## 5. Verify before opening access

Run the following with the expected HTTPS address in `OAM_BASE_URL`. Confirm the ready payload reports a live database and the current schema. The API’s readiness check covers its own database path. Worker rollouts wait for 30 seconds of Kubernetes pod readiness to catch fast startup failures. Confirm that workers can claim work and that providers respond by indexing and recalling a synthetic source.

```bash
set -o pipefail
curl -fsS --connect-timeout 5 --max-time 15 "$OAM_BASE_URL/health/ready" \
  | jq -e '.ready and .database == "connected" and .schema == "current"'
curl -fsS --connect-timeout 5 --max-time 15 "$OAM_BASE_URL/v1/capabilities" \
  | jq -e '.auth_mode == "api_key"'
```

1. Optionally run `kubectl -n oam exec deployment/oam-api -- oam preflight --json`. The command makes provider requests. Verify it reports the expected models and ready roles. Follow with a real indexing request to validate the worker and the returned embedding width.
2. Use a synthetic user in staging to run the [retain, readiness and cited recall example](../docs/quickstart.md). Require a succeeded operation with `memory_ready` and `links_ready`, then check that a citation opens the expected original. In Inspector, sign in at the company HTTPS address and open the same source. Try a second existing user’s collection with the first user’s key and verify that access is denied.
3. In staging, roll the API and workers while sending authenticated requests. Check that accepted operations remain readable and confirm each workload still has replicas on separate nodes after rollout. The chart spreads each revision across eligible nodes. Leave resource headroom on both nodes so the scheduler can place a replacement during a rollout. Check recovery on your managed database separately by restoring a backup into an isolated database and retrieving a known citation.

## 6. Operate and upgrade

- The API waits five seconds before shutdown to give Kubernetes Service endpoint changes time to propagate. Test this window with the company’s ingress or gateway and reuse the same idempotency key when a write response is ambiguous. [Pod termination flow](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/#pod-termination-flow)
- Track API readiness and latency, worker restarts, queued operation age and failures, database connections and provider errors. Each worker claims durable work through PostgreSQL. A replacement can resume after the old lease expires. A provider may still charge for work sent by an interrupted pod. Keep `worker.terminationGracePeriodSeconds` greater than OAM’s `lease.shutdown_seconds` to allow drains. [Worker leases and recovery](../docs/operations.md#4-limits-and-failure-ownership)
- Size API and worker pods from observed load. Keep separate pools and allow rollout connection headroom. Change database-wide capacity through the documented `oam model-permits configure` procedure with all API and worker processes stopped. Use identical effective shared settings in all replicas. [Deployment capacity and limits](../docs/operations.md#4-limits-and-failure-ownership)
- Rotate database and model credentials in the secret manager, then roll the affected pods so new processes read the updated values. For example, `kubectl -n oam rollout restart deployment/oam-api deployment/oam-worker` reloads model credentials for both roles. For configuration changes, use `helm upgrade`. Operator YAML changes trigger a pod rollout. Verify the same retain and recall flow after rotation.
- Before a schema-changing upgrade, review release notes and rehearse from a restored copy. Block writes, drain accepted work, back up PostgreSQL, and stop both old workloads. You can scale the previous Helm release to zero by applying its previous values with `--set api.replicas=0,worker.replicas=0`. Confirm `kubectl -n oam get pods -l app.kubernetes.io/instance=oam` shows no application pods, including terminating pods. Run the explicit migration Job with the new release image and values, then upgrade without the zero-replica override. Verify readiness and an existing citation before reopening traffic. A Helm rollback only restores Kubernetes resources. Plan a tested database restore or use a compatible application version if you must roll back after a migration. [OAM release notes](../docs/releases/README.md)
