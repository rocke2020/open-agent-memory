# Preparing and publishing a release

English · [简体中文](zh/releasing.md)

## Overview

Product releases version the Python distribution, CLI, server image and GitHub source tag together. `pyproject.toml` defines the product version and `uv.lock` records the resolved distribution. The procedure uses 0.3.0 as the example. Its release notes summarize changes, list upgrade steps and link to published artifacts and verification. Prepare and verify the current code and artifacts before publishing the version the maintainer authorizes. [v0.3.0 release notes](releases/0.3.0.md)

Integration packages have independent versions. Build new versioned archives for changed clients and reuse the existing archives for unchanged clients. GitHub Release archives can be installed directly. npm publication is a separate channel. Preserve earlier product tags, images and release records.

## 1. Review release notes and documentation

Write one release record at `docs/releases/<version>.md` for each new product version in `pyproject.toml`. Describe user-visible changes and known limitations under `## Changes`. Add `## Upgrade` when users need migration, configuration or compatibility steps. Use **Changes** and any **Upgrade** section as the GitHub Release description. [Initial release notes](releases/0.0.1.md)

Compare the release with the previous product tag and update affected documentation and translations. Before building or publishing, check the notes against the previous product version. For example, to check the 0.3.0 notes against v0.2.1, run the following command.

```bash
python tools/check_release_docs.py --base v0.2.1 --require-version-change
```

The checker requires a populated `## Changes` section when the product version changes. Pull requests use their base commit. Checks on `main` and candidate builds use the latest reachable product tag. A product tag must match the version in `pyproject.toml` and use a new version relative to the previous release. The maintainer reviews the notes and the affected documentation. Plugin releases use their own versions and release notes.

## 2. Verify the current source and upgrade

Run the repository checks and every integration package's tests:

```bash
uv sync --locked
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run mypy src tests
npm --prefix integrations/openclaw ci
npm --prefix integrations/openclaw test
npm --prefix integrations/mcp ci
npm --prefix integrations/mcp test
npm --prefix integrations/dsh test
```

Default pytest can skip database/browser cases when their explicitly isolated infrastructure is absent. Record enabled and skipped checks separately. For 0.2.0, apply migrations 0038 and 0039 to an isolated v0.1.0 database and verify that existing indexes remain usable. Exercise Profile policy and custom generation, shared Insight windows, and recall overrides against the [changed-surface criteria](acceptance.md#11-v020-changed-surface-checks).

For v0.3.0, apply migrations 0041–0051 to an isolated populated v0.2.1 database before starting upgraded API and worker replicas. Follow the [v0.3.0 changed-surface checks](acceptance.md#13-v030-changed-surface-checks), including both conversation-window policies, named Profiles, Reflect, Resource/PDF retrieval, recovery and administration. Confirm old evidence, indexes and default Profiles remain readable without reindexing. Record migration and live-path results separately from default tests.

For v0.3.1, apply migrations 0052–0057 to an isolated populated v0.3.0 database and follow the [v0.3.1 changed-surface checks](acceptance.md#14-v031-changed-surface-checks). Record client archive and live integration results separately.

For v0.3.2, apply migrations 0058–0060 to an isolated populated v0.3.1 database and run the [changed-surface checks](acceptance.md#15-v032-changed-surface-checks). Verify standard user-key access and both standalone startup modes.

For v0.3.3, keep the populated v0.3.2 database at schema 0060 and use the [changed-surface checks](acceptance.md#16-v033-changed-surface-checks).

For v0.3.5, review authentication and drain the old plugin queues. Stop old writers and apply migrations 0063–0066 to an isolated populated v0.3.4 database. Follow the [changed-surface checks](acceptance.md#18-v035-changed-surface-checks) for existing citations, collection settings and scheduled reports.

For v0.3.9, keep a populated v0.3.8 database at schema 0070 and run the [changed-surface checks](acceptance.md#22-v039-changed-surface-checks). Publish the server before the separate DSH and OpenClaw release.

For v0.3.8, retain schema 0070 on a populated v0.3.7 volume and run the [changed-surface checks](acceptance.md#21-v038-changed-surface-checks). Publish the server before DSH and OpenClaw.

For v0.3.7, apply migrations 0068–0070 to an isolated populated v0.3.6 database. Follow the [changed-surface checks](acceptance.md#20-v037-changed-surface-checks) for document references, Library defaults, Profile output and the Inspector. Publish the server before the companion plugins.

For v0.3.6, apply migration 0067 to an isolated populated v0.3.5 database with its original embedding dimensions. Follow the [changed-surface checks](acceptance.md#19-v036-changed-surface-checks) for citations, Light indexing, vector search, Inspector access and plugin delivery.

For v0.3.4, stop old writers and run the candidate’s `oam migrate` on an isolated populated v0.3.3 database. Follow the [changed-surface checks](acceptance.md#17-v034-changed-surface-checks) for migrations 0061 and 0062, multilingual recall and the Inspector.

For v0.2.1, apply the [changed-surface criteria](acceptance.md#12-v021-changed-surface-checks) and verify the [migration 0040 upgrade](operations.md#3-bootstrap-and-credentials) on existing indexed data. For the historical v0.1.0 release, use its [tagged acceptance criteria](https://github.com/rocke2020/open-agent-memory/blob/v0.1.0/docs/acceptance.md#10-v010-changed-surface-checks) and [upgrade instructions](releases/0.1.0.md#upgrade).

Use a task-owned PostgreSQL/pgvector instance and synthetic users for release checks. Never select persistent personal/evaluation databases. Keep historical benchmark evidence unchanged; a release smoke test is not a fresh LME-500 or BEAM-10M evaluation. [Acceptance](acceptance.md) and the version's release record define the measured scope and outstanding limits.

## 3. Prepare artifacts

Build the Python distribution and both supported container architectures from the verified source. For a new release, substitute its intended version for the example `0.3.0` image tags.

```bash
uv build
mkdir -p dist/plugins
docker buildx build --platform linux/arm64 --load -t oam:0.3.0-arm64 .
docker buildx build --platform linux/amd64 --load -t oam:0.3.0-amd64 .
```

After installing the integration build dependencies, package changed clients from the verified source. For v0.3.0, package the changed OpenClaw and DSH clients at 0.3.0; reuse and verify the unchanged MCP archive at its own published version.

```bash
npm pack ./integrations/openclaw --pack-destination dist/plugins
npm pack ./integrations/dsh --pack-destination dist/plugins
```

Record source commit, archive checksums, native versus emulated checks and immutable image identities. A local image ID does not prove a published registry digest. Verify installed Python/CLI metadata, packaged configuration/migrations and Inspector assets. Against an isolated candidate image, exercise authorized API input, readiness and cited recall, the changed Profile, Insight and recall surfaces, and the relevant native integration paths. Bound any provider calls and retain actual usage and failures separately from deterministic tests.

The opt-in `tests/release/verify_candidate.py` command uses the bounded synthetic overlay documented in [deployment](../deploy/docker/README.md#release-verification-overlay). Configure its isolated endpoint, root key and private output directory explicitly. Never place credentials, raw model responses or private user content in public artifacts.

## 4. Publish the verified product

After committing the verified source, create a new annotated product tag at that exact commit and run the release notes check against the previous product release. Keep existing tags in place. Create a source archive from the new tag and checksums for the reviewed distribution, source and plugin archives. Attach those artifacts and sanitized verification evidence to the GitHub Release and use the notes prepared in step 1 as its description.

Publish the multi-architecture image from that same source. The example shows the 0.3.0 tags. For a new release, use its corresponding exact version tags and moving aliases.

```bash
docker buildx build --platform linux/amd64,linux/arm64 \
  -t ghcr.io/rocke2020/open-agent-memory:0.3.0 \
  -t ghcr.io/rocke2020/open-agent-memory:v0.3.0 \
  -t ghcr.io/rocke2020/open-agent-memory:0.3 \
  -t ghcr.io/rocke2020/open-agent-memory:0 \
  -t ghcr.io/rocke2020/open-agent-memory:latest --push .
```

Verify that the version tags and moving aliases resolve to the published reviewed manifest. For unchanged clients, fetch and verify their existing archives. Keep existing npm versions immutable. GitHub source/image publication and any separate package publication have distinct results and must be reported separately.

Build `open-agent-memory-standalone` from the verified `open-agent-memory` multi-architecture image digest. Pass its image reference as `--build-arg OAM_IMAGE=...` to `deploy/standalone/Dockerfile`. For each architecture, test the candidate in both modes. Run `uv run python tests/release/verify_standalone.py IMAGE --no-auth` to verify the fresh standalone default and `uv run python tests/release/verify_standalone.py IMAGE` to verify a keyed deployment. Publish the verified image as `ghcr.io/rocke2020/oam-standalone` with the same version tag and verify its public digest separately.

## 5. Check public downloads

Pull the published image by digest anonymously on both supported architectures, then verify startup, migrations, authorized reads/writes, cited recall and Inspector assets using an isolated deployment. Download the GitHub source/distribution/plugin archives and checksums without credentials; compare them with the reviewed bytes. Verify the source archive against the tagged tree and integration archives against their published versions. Preserve still-unrun native host or recovery checks as explicit limitations; neither a successful upload nor a local build proves public-download acceptance.
