# Run OAM with Docker

[Documentation](../../docs/README.md) · [简体中文](README_CN.md)

## Overview

The standard `open-agent-memory` image runs the API, Memory Inspector, worker and operator commands as a non-root user. It installs the locked Python dependencies and packaged configuration and migrations. The standard image uses per-user API keys. The default Compose port mapping publishes the API on host loopback. The standalone image built from this checkout defaults to no API authentication on a fresh database and remains loopback-bound in the examples. The replica setup adds a local reverse proxy, two APIs and two workers over the same database to simulate local application recovery.

For a first installation, [Your first useful memory](../../docs/start-here.md) connects this deployment sequence to user-key creation, cited recall and a fresh agent session. This page covers deployment and operator details.

For Kubernetes, use the [native manifests with API startup migration](../k8s/README.md), or the [Helm guide](../k8s/kubernetes.md) with a separate migration Job.

## API and worker roles

- **API** (`oam api`) serves HTTP requests and Memory Inspector. It saves incoming data, queues background work in PostgreSQL and searches existing indexes.
- **Worker** (`oam worker`) claims jobs from PostgreSQL to build indexes, generate Insights and refresh Profiles.

The standard image starts `oam api` by default. With the packaged setting `worker.embedded_enabled: true`, the API starts a worker in the same process. The standalone image also uses an embedded worker by default. The Compose API sets `OAM_WORKER_EMBEDDED_ENABLED=false` and runs the worker in a separate container using the same image.

## Docker Image Variants

| Image | PostgreSQL | Semantic embeddings | Use it for | Setup |
| --- | --- | --- | --- | --- |
| `open-agent-memory` | Separate PostgreSQL with pgvector (PostgreSQL 18 in Compose) | Separately configured embedding service | Deployments where you manage the supporting services | [Pull and run with Docker Compose](#1-prepare-configuration) |
| `open-agent-memory-standalone` | Bundled PostgreSQL 18 with pgvector | Bundled EmbeddingGemma 2 Text-Vision (440M parameters, 768 dimensions, 4-bit ONNX on CPU) | Single-container local installation | [Build from source](#5-run-the-standalone-image) |

The Compose database and standalone images built from this checkout start PostgreSQL with `-c jit=off`. This avoids just-in-time (JIT) compilation overhead on short queries such as the initial Inspector collection reads. To apply the default to an existing deployment, recreate the Compose PostgreSQL container or replace the standalone container with a rebuilt image, keeping the same data volume. Check `SHOW jit;` in a new database session. For an external database, the operator controls this setting.

For either image, configure a generation endpoint that accepts text and image inputs.

## 1. Prepare configuration

Run from the repository root. For an existing installation, [keep your credentials and data volume](#upgrade-an-existing-deployment). For a first installation, pull the runtime image and copy the settings template.

```bash
docker pull ghcr.io/rocke2020/open-agent-memory:0.3.12
cp -n deploy/docker/.env.example deploy/docker/.env
```

Compose uses `ghcr.io/rocke2020/open-agent-memory:0.3.12` by default. Set `OAM_IMAGE` to use a mirror or another image that supports [deployment environment overrides](../../configs/README.md#deployment-environment-overrides). For 0.3.9, use the [versioned Compose guide](https://github.com/rocke2020/open-agent-memory/tree/v0.3.9/deploy).

Fill `deploy/docker/.env` with independent random hexadecimal database passwords, a random root API key, and the configured generation/embedding endpoint, credential and model triplets. Generate each secret separately, for example with `openssl rand -hex 24`. Hexadecimal passwords avoid URI-escaping ambiguity in the example DSNs. The file is ignored by Git; keep it private. The root key manages users and cannot directly access their personal memory. Runtime services receive separate non-superuser API, queue and content credentials, not the database administrator password.

The standard image uses keyed authentication. For advanced settings, use an additional Compose file to mount your operator YAML read-only and set `OAM_CONFIG` to its container path on `api`, `worker` and `migrate`. Add `-f /path/to/compose.override.yaml` after the base file in every Compose command below. Settings provided by the process environment take precedence. On macOS, a model endpoint on the host must accept connections from the Docker network at an address such as `host.docker.internal`.

On a source-built image with Jev support, opt in with `models.decision.enabled: true` in operator YAML and set `DECISION_MODEL`, `DECISION_BASE_URL` and `DECISION_API_KEY` in `deploy/docker/.env`. Compose passes these settings to the API and worker. [Decision model setup](../../docs/operations.md#optional-decision-model)

### Before the first migration

1. The defaults expect an OpenAI-compatible `/embeddings` endpoint with 1,024-dimensional text vectors. For a different endpoint, set `OAM_EMBEDDING_DIMENSIONS`, `OAM_EMBEDDING_PROTOCOL` and `OAM_EMBEDDING_CAPABILITIES` as needed before migration.
2. In your private copy of [.env.example](.env.example), supply generation and embedding base URLs, model IDs and keys. Optional `OAM_LIBRARY_MODALITIES=text` restricts image uploads independently of embedding support.
3. Check that Compose can resolve every required variable. The command below makes no provider or database requests and keeps resolved secrets out of the output. Fix any error before starting.

```bash
docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml --profile tools config --quiet
```

## 2. Initialize and start

Start PostgreSQL, migrate once and grant the runtime roles. The API and worker can then start together. Stop at the first failed command.

```bash
(
  set -euo pipefail
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml up -d --wait postgres
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml run migrate
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml exec -T postgres psql -U postgres -d oam -f /bootstrap/runtime-roles.sql
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml up -d --wait api worker
)
```

Migration uses operator authority and initializes the root credential. The role script creates the three runtime logins only when absent and grants the corresponding roles created by migrations. Repeating it does not rotate existing passwords; coordinate any intentional rotation with all replicas. Run `docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml run api preflight --json` for optional model diagnostics. Preflight may incur provider charges. Named PostgreSQL storage survives application restarts. The one-off command containers are retained for inspection.

Open `http://127.0.0.1:17333/ui/`. Use an administrator/root key to create a user through `POST /v1/users`, then connect the Inspector using the returned user key; see [administration](../../docs/api.md#2-administration) and [operations](../../docs/operations.md). Run the [retain → readiness → recall example](../../docs/quickstart.md) to check your first cited memory. Change `OAM_HTTP_PORT` before starting if the port is occupied.

When a container stops, the worker stops claiming jobs and waits up to 90 seconds for running tasks. Compose allows 120 seconds for the worker to exit. If you increase `lease.shutdown_seconds`, keep the worker’s `stop_grace_period` above it.

### Upgrade an existing deployment

Keep the existing PostgreSQL volume and Compose project name. If your private settings are still in `deploy/.env`, move that file to `deploy/docker/.env` or pass its existing path to `--env-file`. Set `OAM_IMAGE=ghcr.io/rocke2020/open-agent-memory:0.3.12` in your private environment file, or remove a previous `OAM_IMAGE` override to use the new default. If you previously customized `oam.yaml`, carry those settings over as environment variables or mount the operator file through a Compose override. Preserve your existing embedding dimensions. If upgrading from v0.2.0, also apply the [shared recall configuration changes](../../docs/operations.md#upgrading-an-operator-yaml).

Back up the database before upgrading. Use PostgreSQL 16 or later with pgvector for external databases. If you used identity headers, `dev` or `trusted`, verify collection ownership using the [authentication upgrade instructions](../../docs/operations.md#3-bootstrap-and-credentials). Let the old plugins and service finish delivering tenant-specific queued turns before removing tenant settings.

Schedule a write maintenance window. Drain accepted work and stop old API and worker replicas. From v0.3.6, apply migrations 0068–0070 for document references, Library settings and Profile schemas. From v0.3.5, also apply migration 0067 with the existing embedding model and dimensions. To change dimensions, reindex in a fresh database. Upgrades from v0.3.4 also apply migrations 0063–0066, which add collection retrieval settings, Markdown image storage, interrupted inference recovery and a name-change index. Existing embeddings remain usable. Upgrades from v0.3.2 or v0.3.3 also run 0061 and 0062 to refresh Chinese, Japanese and Korean lexical terms in bodies and entity names. Run the following from the repository root. If migration fails, resolve the error and rerun it before starting the new version. [Migration details](../../docs/operations.md#upgrading-an-operator-yaml)

```bash
(
  set -euo pipefail
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml --profile tools pull migrate api worker
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml stop api worker
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml run migrate
  docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml up -d --wait api worker
)
```

For a replica deployment, include `-f deploy/docker/compose.replicas.yaml` in each command and include `gateway` in the final `up` command. When the new API replicas are healthy, [reload nginx](#3-simulate-replicas) so the gateway resolves their current addresses. Check authorized recall and its citation against a previously indexed source.

## 3. Simulate replicas

Initialize the database as above, then use both Compose files consistently:

```bash
docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml -f deploy/docker/compose.replicas.yaml up -d --wait api worker gateway
```

Only the gateway publishes a loopback host port; neither API replica publishes a separate port. `X-OAM-Replica` identifies the selected upstream for local verification. Caller authentication remains OAM's `api_key` mode; this sample is not an identity-asserting trusted gateway. The gateway forwards the original authorization header. Verify that each user key can access only its own collection.

Keep at least one healthy API and worker available during rolling replacement. Start each replacement API, wait for its readiness, reload the gateway before stopping the old API, then reload again after stopping it. The upstream uses `max_fails=0` so a transient connection failure does not temporarily remove all resolved replica addresses; eligible requests can still retry another replica during connection establishment. This is a read-availability check: already-sent POST/PATCH requests are not transparently replayed, and a response already sent to the client cannot fail over. Clients reuse their idempotency key when resolving an ambiguous accepted write. Reload the gateway with `docker compose --env-file deploy/docker/.env -f deploy/docker/compose.yaml -f deploy/docker/compose.replicas.yaml exec gateway nginx -s reload`. Stop/start only selected task-owned application instances for fault simulation; do not delete persistent volumes. A graceful `stop` preserves the containers and data for inspection.

## 4. Build and verify release artifacts

The Dockerfile pins its multi-architecture Python base by digest. Update that digest deliberately and rerun both architecture checks when changing the base. On a Mac with Docker emulation enabled:

```bash
docker buildx build --platform linux/arm64 --load -t oam:0.3.12-arm64 .
docker buildx build --platform linux/amd64 --load -t oam:0.3.12-amd64 .
```

Record which checks ran natively or under emulation. The manual candidate workflow exports an OCI archive without publishing it. A local image ID, an OCI manifest digest and a published registry digest are different identities; record the one actually tested. Candidate evidence and the opt-in public HTTP probe are described in [release evidence](../../docs/release-evidence.md). Source visibility, release uploads, registry publication and release-triggering pushes remain manual release actions after content review.

## 5. Run the standalone image

The `open-agent-memory-standalone` build bundles PostgreSQL 18 with pgvector, EmbeddingGemma 2 text and image embeddings, the API, Memory Inspector and the embedded worker. It initializes and migrates the database on startup. PostgreSQL uses a private Unix socket and the embedding service listens only inside the container. The named volume keeps data when the container is replaced. Run one container per volume.

To build locally, you need Docker and a checkout of this repository. Build the standard base and standalone image from the same checkout, then copy the settings template.

```bash
docker build --target runtime -t open-agent-memory:0.3.12 .
docker build --build-arg OAM_IMAGE=open-agent-memory:0.3.12 -f deploy/standalone/Dockerfile -t open-agent-memory-standalone:0.3.12 .
cp deploy/standalone/.env.example deploy/standalone/.env
```

Source builds select the PostgreSQL 18 minor version available from the configured package repository. The build accepts `DEBIAN_MIRROR` and `POSTGRESQL_APT_MIRROR` for mirrors of the same signed repositories and `GEMMA_ONNX` for a mirror of the checksum-pinned model files.

Fill in your generation provider settings. For the default local setup, leave `OAM_ROOT_API_KEY` unset. To enable authentication on a fresh database, generate `OAM_ROOT_API_KEY` with `openssl rand -hex 24` before the first startup. Keep this key with the administrator or a trusted application that enforces collection access. It can open any collection in its tenant. For each personal agent, [issue a user key](../../docs/api.md#2-administration) with `POST /v1/users` for a new user or `POST /v1/credentials` with `user_id` for an existing user. Existing keyed databases retain API authentication. You can also set [a separate Inspector web key](../../docs/authentication.md#separate-inspector-sign-in) to let trusted users open all collections in the tenant without sharing the root key. Images built from the current source also let them create empty collections.

The bundled endpoint `embeddinggemma-2-onnx-q4` runs the 4-bit text and vision graphs offline with ONNX Runtime on CPU. It returns normalized 768-dimensional vectors for text and PNG inputs and loads the vision graph when it first receives an image. Image Resource and PDF page indexing require the `image_embeddings` capability. The generation endpoint still handles generation and any configured vision extraction. [Pinned ONNX export](https://huggingface.co/onnx-community/embeddinggemma-2-ONNX/tree/daa72c51243991dfcaf9f9137d2c573d8f7790c0)

```bash
docker run -d --name oam-standalone --stop-timeout 120 \
  --env-file deploy/standalone/.env \
  -p 127.0.0.1:17333:17333 -v oam-standalone-data:/var/lib/postgresql \
  open-agent-memory-standalone:0.3.12
```

The 120-second Docker timeout covers the entire container. The standalone entrypoint waits up to 90 seconds for the API and embedded worker together before stopping the remaining services. Drain work before replacing the container.

Once the container is healthy, configure your agent with `http://127.0.0.1:17333` and a user ID. Open the Inspector at `http://127.0.0.1:17333/ui/` to inspect that collection after saving its first conversation or Resource. Keep the same volume and retain any configured key privately when replacing the container.

When replacing an installation that uses external embeddings, keep its `OAM_EMBEDDING_URL`, `OAM_EMBEDDING_MODEL`, `OAM_EMBEDDING_KEY` and any operator YAML that sets the existing vector dimensions. Setting the endpoint selects external embeddings. The database keeps the vector space selected at initialization.

For a volume initialized with the earlier standalone 384-dimensional E5 build, keep that image or run its E5 encoder as an external endpoint with the original index settings. Keep DSH personal volumes with their Compose deployment. To switch to the built-in Gemma model, initialize a fresh volume and re-index the originals. For custom `OAM_CONFIG` with bundled embeddings, start with the [standalone embedding configuration](../standalone/embedding.yaml) and keep the bundled embedding binding and dimensions. The standalone image supplies its authentication default to both bundled and external embedding paths. To restrict personal content access to user keys even for administrators, select `auth.mode: api_key` in the custom operator file and follow [bootstrap and credentials](../../docs/operations.md#3-bootstrap-and-credentials). The binding uses `OAM_EMBEDDING_URL` and `OAM_EMBEDDING_MODEL`, which the entrypoint sets for the bundled service.

## Release verification overlay

For `tests/release/verify_candidate.py`, use a separate synthetic deployment with the following explicit operator overlay. The normal 24-hour Insight delay is unsuitable for a four-minute probe. These settings bound the fixture's output reservations within its 300,000 generation-token budget; they are not production tuning advice. Mount the merged operator file into both API and worker roles before retaining the fixture. Set `OAM_RELEASE_BASE_URL`, `OAM_RELEASE_ROOT_KEY` and `OAM_RELEASE_OUTPUT` to that isolated deployment and a private output directory, then run `uv run python tests/release/verify_candidate.py`. Reuse the output directory only with unchanged fixture bytes and index generation.

This example assumes the Chat provider guarantees at most 64,000 output tokens per request. Set `provider_output_token_bound` to the provider’s actual bound and make sure the total budget covers the reservations. OAM uses this value for accounting and sends no output limit to Chat.

```yaml
models:
  vlm:
    provider_output_token_bound: 64000
extraction:
  max_output_tokens: 16384
index:
  insight_consolidation_delay_hours: 0.00001
  generation_token_budget: 300000
  insight_seed_policy: source
  insight_max_output_tokens: 8192
  insight_source_batch:
    seed_max: 32
    input_max_tokens: 32768
    target_max: 64
```
