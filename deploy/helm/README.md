# Open Agent Memory Helm chart

[简体中文](README_CN.md) · [Values](values.yaml) · [Native Kubernetes YAML](../k8s/deploy.md)

## Overview

Chart 0.3.2 runs OAM 0.3.13 with separate API and worker Deployments, an internal Service on port `17333` and external PostgreSQL and model services. A separate Job runs migrations. The chart bundled with the original OAM `v0.3.9` tag is 0.1.0 and supports the manual path.

| Choose a migration method | When to use it | How it starts |
| --- | --- | --- |
| [Automatic Helm Job](#1-install-with-an-automatic-migration-job) | The DBA can grant runtime roles before installation. | `migration.hooks: true` runs a Job before each install and upgrade. |
| [Manual Job](../k8s/kubernetes.md#3-migrate-then-grant-runtime-roles) | The DBA grants roles after migration or you need a separate approval step. | Leave hooks off, render the Job separately, wait for completion and grant roles before installing the workloads. |

## 1. Install with an automatic migration Job

Use Helm 3 and kubectl with Kubernetes 1.27+ and topology spread label matching. Run from the repository root. The example uses release and namespace `oam`.

1. Prepare [PostgreSQL and the namespace](../k8s/kubernetes.md#1-prepare-postgresql-and-the-namespace). Use PostgreSQL 16+ with pgvector 0.8.x. Use a direct or session-pooled connection to the same writable database for all four DSNs.
2. Before installation, have the DBA [create any missing group roles and grant runtime access](../k8s/deploy.md#1-prepare-postgresql). Use a separate migration login with authority to manage group memberships. The Job starts before Helm creates the application resources.
3. When both the API and worker can hold every credential, we recommend one `oam-secrets` Secret in the release namespace. Include the four DSNs, root key and model fields in [section 3](#3-configure-the-chart). Reuse the active root key for an existing database. Both workloads receive every field through `envFrom`, including the migration login and root key. If only the Job may receive the migration login, create the separate Secrets under their default names, put only model settings in the model Secret and skip the `secrets` block below.

Copy [values-example.yaml](values-example.yaml) outside the chart to `$HOME/oam-values.yaml` and add this top-level block. The example enables automatic migration, keeps per-user sign-in and uses 1,024-dimensional text embeddings. Match the embedding width before the first migration. The [single-node example](../k8s/kubernetes-single-node.md) uses shared-key access and a separate Inspector web key.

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

Helm creates a temporary ConfigMap, runs `oam migrate` and waits for the Job to succeed before applying workloads. Leave `migration.jobName` empty and keep `oamConfig.database.migrate_on_startup` off. Reserve the Job and ConfigMap name `<release>-migrate`. For this example both are named `oam-migrate`.

## 2. Verify the release

```bash
helm status oam --namespace oam
kubectl -n oam get pods -l app.kubernetes.io/instance=oam -o wide
kubectl -n oam port-forward svc/oam-api 17333:17333
```

In another terminal, check `http://127.0.0.1:17333/health/ready` for `ready=true`, `database=connected` and `schema=current`. Open `/ui/` and [save and recall a test memory](../../docs/quickstart.md). Open its citation to verify the worker and providers. Indexing may incur provider charges.

## 3. Configure the chart

Keep credential values in Kubernetes. The chart requires all four DSN keys even with one Secret. Leave `secrets.inspector` empty for `api_key` mode and omit `OAM_WEB_ACCESS_KEY`. Setting it to a Secret name selects shared-key access with a separate web key. The Job receives only the migration DSN, root key and, when enabled, web key.

| Value | Default | Operator action |
| --- | --- | --- |
| `image.reference` | Chart app version | Set a full reference for a mirror or pinned digest. |
| `secrets.migration` | `oam-migration` | Supply `OAM_MIGRATION_DSN`. Include `OAM_ROOT_API_KEY` here when `secrets.inspector` is empty. |
| `secrets.inspector` | Empty | For shared-key access, name a Secret with `OAM_ROOT_API_KEY` and `OAM_WEB_ACCESS_KEY`. Both the Job and API read it. |
| `secrets.apiDatabase` | `oam-api-db` | Supply `OAM_API_DSN`. |
| `secrets.workerDatabase` | `oam-worker-db` | Supply `OAM_WORKER_QUEUE_DSN` and `OAM_WORKER_CONTENT_DSN`. |
| `secrets.models` | `oam-models` | Set `VLM_BASE_URL`, `VLM_MODEL`, `VLM_API_KEY`, `OAM_EMBEDDING_URL`, `OAM_EMBEDDING_MODEL` and `OAM_EMBEDDING_KEY`. Both workloads receive every entry. |
| `oamConfig` | `{}` | Set [OAM overrides](../../configs/README.md). The chart sets `auth.mode` and disables the embedded worker. RLS enforcement is opt-in. |
| `api.replicas`, `worker.replicas` | `2` each | Scale independently. Allow extra capacity for replacements. |
| `api.forwardedAllowIPs` | Empty | Optional trusted proxy addresses or networks for Uvicorn, separated by commas. Only the API receives `FORWARDED_ALLOW_IPS`. Inspector reads the first `X-Forwarded-Proto` value directly. Have the gateway overwrite it with the original scheme. |
| `worker.terminationGracePeriodSeconds` | `120` | Keep above the worker drain window, which defaults to 90 seconds. |
| `migration.hooks` | `false` | Set the boolean to `true` for automatic Helm migration. |
| `migration.jobName` | Empty | Supply a unique name only when rendering the manual Job. |

## 4. Upgrade and recover

- **Upgrade** — Pass the same values file on every upgrade. Remove the obsolete `database.caConfigMap` value. To keep `sslmode=verify-full`, supply a custom CA mount at the `sslrootcert` path for the API, worker and any migration Job or hook. Only switch the DSNs to `sslmode=require` and remove `sslrootcert` if you accept connections without hostname verification. Hooks run before workload changes, including replica changes. For schema changes, first block writes, drain work, back up PostgreSQL and stop old pods as described in [upgrade steps](../k8s/kubernetes.md#6-operate-and-upgrade). A Helm rollback cannot undo database migrations.
- **Failed or timed-out hook** — A timeout leaves the Job under Kubernetes control. Check `kubectl -n oam describe job oam-migrate`, Pod events and any logs from `kubectl -n oam logs job/oam-migrate`. Ask the DBA to check migration activity. Let an active migration finish. If the Pod is stuck before startup, for example in `ImagePullBackOff`, confirm the release and namespace, then cancel that attempt by deleting its Job. Before retrying, verify that no Pod or database session is still migrating, check the schema and remove only this attempt’s remaining hook Job and ConfigMap (`oam-migrate` for both). Fix the cause and rerun the install command. Helm normally removes successful hooks.
- **Configuration changes** — Operator YAML changes trigger a rollout. Restart affected workloads after rotating external Secrets. Verify readiness and a known citation again.
