# Run OAM on one Kubernetes node with separate API and web keys

## Overview

Run one API pod and one worker pod on a single schedulable Kubernetes node. Both use an external PostgreSQL database with pgvector, an external vision-language model (VLM) endpoint for generation, and an external text embedding endpoint. PostgreSQL stores originals, indexes and queued work. The Kubernetes node runs the OAM application pods without a persistent volume. A node outage interrupts both pods, and they can resume using the same database.

The effective authentication mode is `shared_key`. A trusted backend keeps `OAM_ROOT_API_KEY` and uses it as a bearer key to access the collections it authorizes. Trusted staff open Memory Inspector with the independent `OAM_WEB_ACCESS_KEY`. The Inspector key opens existing collections in the tenant and permits content changes within each collection's grants. User creation, credential management and deployment administration require their respective API credentials. [OAM authentication](../../docs/authentication.md#separate-inspector-sign-in)

## 1. Prepare external services

Use Bash, Helm, `kubectl`, `openssl`, `curl` and `jq`, and use `psql` on the DBA host. Run from the repository root on a machine with access to the intended cluster. Use Kubernetes 1.27 or later with pod topology spread label matching enabled, one Ready schedulable node, and enough capacity for replacement pods during rollout. Allow the node to reach the image registry and the pods to reach PostgreSQL, both model endpoints and DNS. [Kubernetes topology spread](https://kubernetes.io/docs/concepts/scheduling-eviction/topology-spread-constraints/)

Prepare a dedicated UTF-8 database named `oam` on external PostgreSQL 16 or later with `vector` and HNSW support. Use a direct writable endpoint and a migration login with the required schema and role privileges. Reserve separate runtime logins for the API, worker queue and worker content. Roles are cluster-wide, so coordinate login names and database access with the DBA if the PostgreSQL server is shared. [PostgreSQL requirements](kubernetes.md#1-prepare-postgresql-and-the-namespace)

Use an OpenAI-compatible Chat Completions endpoint with text and image input for `VLM_BASE_URL`, and an OpenAI-compatible text embedding endpoint for `OAM_EMBEDDING_URL`. Supply each provider's base URL, exact model ID and key as a set. For example, `https://vlm.example.com/v1` serves `/chat/completions` under that base, and `https://embed.example.com/v1` serves `/embeddings`. This example uses a 1,024-dimensional embedding model. Set the width your embedding model returns before first migration, and keep the model and width consistent for an existing database. [OAM model configuration](../../docs/operations.md#1-configuration)

```bash
kubectl config current-context
kubectl get nodes
kubectl create namespace oam-single
```

## 2. Create the Secret and set Helm values

Use one `oam-secrets` Secret when the API and worker can both hold all credentials. Both receive the entire Secret through `envFrom`, including the migration login and root and web keys. If those credentials must stay out of workers, use [separate Secrets](../helm/README.md#3-configure-the-chart) with `secrets.inspector` pointing to a dedicated Secret for the root and web keys.

Keep the file outside the repository and disable shell tracing. Prepare the private directory first.

```bash
config_dir="$HOME/.config/oam-single-node"
umask 077
mkdir -p "$config_dir"
```

**For a fresh database only**, generate independent keys with the following command. For an existing keyed database, skip generation and put the active `OAM_ROOT_API_KEY` and independent `OAM_WEB_ACCESS_KEY` in `$config_dir/oam-secrets.env` as two `NAME=value` lines with file mode `600`.

```bash
(
  set -e
  set -o noclobber
  root_key=$(openssl rand -hex 24)
  web_key=$(openssl rand -hex 24)
  printf 'OAM_ROOT_API_KEY=%s\nOAM_WEB_ACCESS_KEY=%s\n' "$root_key" "$web_key" \
    > "$config_dir/oam-secrets.env"
)
```

Append the database and model fields below to the private `oam-secrets.env` file. Replace sample hosts, model IDs and credential placeholders. Use URI-encoded passwords in PostgreSQL DSNs. The three runtime passwords must match those the DBA supplies to the grant step.

```dotenv
OAM_MIGRATION_DSN=postgresql://oam_migrate:MIGRATION_PASSWORD@pg.example.com:5432/oam?sslmode=require
OAM_API_DSN=postgresql://oam_api_login:API_PASSWORD@pg.example.com:5432/oam?sslmode=require
OAM_WORKER_QUEUE_DSN=postgresql://oam_queue_login:QUEUE_PASSWORD@pg.example.com:5432/oam?sslmode=require
OAM_WORKER_CONTENT_DSN=postgresql://oam_content_login:CONTENT_PASSWORD@pg.example.com:5432/oam?sslmode=require
VLM_BASE_URL=https://vlm.example.com/v1
VLM_MODEL=YOUR_VLM_MODEL
VLM_API_KEY=YOUR_VLM_API_KEY
OAM_EMBEDDING_URL=https://embed.example.com/v1
OAM_EMBEDDING_MODEL=YOUR_EMBEDDING_MODEL
OAM_EMBEDDING_KEY=YOUR_EMBEDDING_API_KEY
```

`oamConfig.resource.library_modalities: [text]` restricts image uploads in both the Inspector and API without changing the embedding capabilities. For multimodal indexing, set `oamConfig.models.embedding.capabilities: [embeddings, image_embeddings]`. To allow image uploads too, use `[text, image]` for the upload policy. Leave `OAM_LIBRARY_MODALITIES` unset to inherit YAML. To use native Gemini, set the protocol fields under `oamConfig.models` and use the corresponding endpoints, models and keys in `oam-secrets.env`. [Gemini protocol settings](../../configs/README.md#model-protocols-and-reasoning)

For Tencent TokenHub's `kinfra-vl-embedding-2b`, use the base URL and key for your TokenHub host in `oam-secrets.env`. Set `oamConfig.models.embedding.protocol` to `kinfra_multimodal`, set `oamConfig.index.embedding_dimensions` to `2048` for a fresh database, and enable image embeddings using the linked settings. [TokenHub configuration](../../docs/operations.md#vector-index-policy)

```bash
(
  set -e
  kubectl -n oam-single create secret generic oam-secrets \
    --from-env-file="$config_dir/oam-secrets.env"
)
```

Save this as `oam-single-node.yaml` inside `$config_dir`. Setting `secrets.inspector` selects `auth.mode: standalone`. With the active root key, the API uses shared-key access and resolves the tenant for Inspector sessions. The migration Job receives only the migration DSN, root key and web key.

```yaml
image:
  reference: ghcr.io/rocke2020/open-agent-memory:0.3.11
secrets:
  migration: oam-secrets
  apiDatabase: oam-secrets
  workerDatabase: oam-secrets
  models: oam-secrets
  inspector: oam-secrets
api:
  replicas: 1
worker:
  replicas: 1
oamConfig:
  index:
    embedding_dimensions: 1024
  models:
    vlm:
      reasoning_mode: provider_default
  resource:
    library_modalities: [text]
  retry:
    max_attempts: 4
```

## 3. Migrate and start OAM

Remove the obsolete `database.caConfigMap` value. To keep `sslmode=verify-full`, supply a custom CA mount at the `sslrootcert` path for the API, worker and any migration Job or hook. Only switch the DSNs to `sslmode=require` and remove `sslrootcert` if you accept connections without hostname verification. Use a new unused `migration_job` name for every migration attempt; an existing Job or ConfigMap makes `kubectl create` fail with `AlreadyExists`. These commands use the manual Job. If the DBA has already granted the runtime roles, you can instead enable [automatic Helm migration](../helm/README.md#1-install-with-an-automatic-migration-job) in the single-node values and go straight to the installation command. For the manual path, run one migration Job and wait for completion before granting the runtime roles. Reuse the same values for migration and runtime. If the Job fails or times out, follow the [manual Job recovery steps](kubernetes.md#3-migrate-then-grant-runtime-roles) in namespace `oam-single`. Confirm the previous attempt has stopped before retrying with a new Job name.

```bash
(
  set -euo pipefail
  values="$config_dir/oam-single-node.yaml"
  migration_job=oam-single-migrate-0311-1
  helm lint --strict deploy/helm -f "$values"
  helm template oam deploy/helm --namespace oam-single -f "$values" \
    --set-string migration.jobName="$migration_job" --show-only templates/migration.yaml \
    | kubectl -n oam-single create -f -
  kubectl -n oam-single wait --for=condition=complete --timeout=10m "job/$migration_job"
)
```

After migration, have the DBA run `psql -X "$OAM_DBA_DSN" -f deploy/runtime-roles.sql` with `OAM_API_DB_PASSWORD`, `OAM_QUEUE_DB_PASSWORD` and `OAM_CONTENT_DB_PASSWORD` set securely. Use a DBA DSN on the DBA host, for example with `sslmode=require`, and supply the DBA password through a protected password file or the `psql` prompt. The script creates the three logins if needed and grants their OAM roles. For DBA-managed login names, grant `oam_api`, `oam_queue` and `oam_content` to the matching logins and use those names in the Secret. Existing login passwords stay in place when the script runs again. [Runtime role script](../runtime-roles.sql)

```bash
(
  set -euo pipefail
  values="$config_dir/oam-single-node.yaml"
  helm upgrade --install oam deploy/helm --namespace oam-single -f "$values" \
    --wait --timeout 32m
  kubectl -n oam-single rollout status deployment/oam-worker --timeout=5m
  kubectl -n oam-single get pods -l app.kubernetes.io/instance=oam -o wide
  kubectl -n oam-single port-forward --address 127.0.0.1 svc/oam-api 17333:17333
)
```

## 4. Verify the API and Inspector

In another terminal, confirm the API has the current schema and both authentication features. Create the synthetic `oam-smoke` collection with the root key from `oam-secrets.env`. Save its personal key in the private configuration directory for the indexing check.

```bash
export OAM_BASE_URL=http://127.0.0.1:17333
config_dir="$HOME/.config/oam-single-node"
(
  set -euo pipefail
  set -o noclobber
  umask 077
  curl -fsS --max-time 15 "$OAM_BASE_URL/health/ready" \
    | jq -e '.ready and .database == "connected" and .schema == "current"'
  curl -fsS --max-time 15 "$OAM_BASE_URL/v1/capabilities" \
    | jq -e '.auth_mode == "shared_key" and .features.inspector_web_login == true'
  root_key=$(sed -n 's/^OAM_ROOT_API_KEY=//p' "$config_dir/oam-secrets.env")
  : "${root_key:?Set OAM_ROOT_API_KEY in oam-secrets.env}"
  test ! -e "$config_dir/oam-smoke.key"
  issued=$(printf 'Authorization: Bearer %s\n' "$root_key" \
    | curl -fsS --max-time 15 -H @- -H 'Content-Type: application/json' \
      --data '{"user_id":"oam-smoke"}' "$OAM_BASE_URL/v1/users")
  personal_key=$(printf '%s\n' "$issued" \
    | jq -er 'select(.user_id == "oam-smoke") | .secret | strings | select(length > 0)')
  printf '%s\n' "$personal_key" > "$config_dir/oam-smoke.key"
)
```

Open `http://127.0.0.1:17333/ui/`, enter `OAM_WEB_ACCESS_KEY` and choose **Unlock collections**. Check that `oam-smoke` appears and opens. A `GET /v1/users` request with the web key as its bearer must receive `401`.

To verify the worker and both model endpoints, load the smoke user's personal key and run [step 2 of the retain and cited recall example](../../docs/quickstart.md#2-run-the-complete-example). Wait for memory and links to be ready, then check the cited source in Inspector.

```bash
export OAM_USER_ID=oam-smoke
OAM_USER_API_KEY=$(cat "$config_dir/oam-smoke.key")
export OAM_USER_API_KEY
```

For a gateway terminating HTTPS, preserve `Host`, `Authorization` and the original HTTPS scheme. In chart 0.3.0 set `api.forwardedAllowIPs` to the trusted proxy addresses or networks, separated by commas. With chart 0.1.0, configure `FORWARDED_ALLOW_IPS` on the API container through your deployment platform. Test web sign-in through the gateway.

Applications inside the cluster can connect to `http://oam-api.oam-single.svc:17333`. The example uses a loopback port-forward for browser access. To rotate the web key, update `OAM_WEB_ACCESS_KEY` in both `oam-secrets.env` and the Kubernetes Secret, then roll the API and worker deployments. Once every API replica uses the new key, it rejects sessions signed with the old key. Keep the root key in the Secret synchronized with the active credential stored in PostgreSQL. [Root credential lifecycle](../../docs/authentication.md#2-configure-the-server)
