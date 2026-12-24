"""Archive import receipt through the actual durable worker with synthetic models."""

import io
import zipfile

import httpx
import psycopg
import pytest
from api_test_app import create_api_only_app as create_app
from psycopg.conninfo import make_conninfo
from test_core_http import ROOT, SyntheticIndexModels, core_database  # noqa: F401

from oam.config import load_config
from oam.workers.index_source import process_one

pytestmark = pytest.mark.integration
# ruff: noqa: F811


async def test_archive_refresh_skips_only_matching_indexing_modes(core_database):
    dsn, tenant, headers = core_database
    config = load_config(ROOT / "configs/oam.yaml").config
    app = create_app(ROOT / "configs/oam.yaml")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("member.txt", "The ferry runs on Sunday.")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        created = await client.post("/v1/users", json={"user_id": "modes"})
        client.headers["Authorization"] = "Bearer " + created.json()["secret"]

        async def submit(mode, key):
            return await client.post(
                "/v1/users/modes/resource-collections/ferry/imports",
                params={"indexing_mode": mode} if mode else {},
                content=output.getvalue(),
                headers={"Content-Type": "application/zip", "Idempotency-Key": key},
            )

        assert (await submit("default", "invalid")).status_code == 422
        for key, mode, expected_mode, expected, version in [
            ("first", None, "light", "indexed", 1),
            ("same", "light", "light", "skipped", 1),
            ("enrich", "generative", "generative", "indexed", 2),
            ("existing", "generative", "generative", "skipped", 2),
            ("simplify", "light", "light", "indexed", 3),
        ]:
            uploaded = await submit(mode, key)
            assert uploaded.status_code == 202, uploaded.text
            operation = uploaded.json()["operation_id"]
            for _ in range(8):
                with psycopg.connect(dsn) as connection:
                    connection.execute(
                        "UPDATE work_units SET available_at=clock_timestamp() "
                        "WHERE operation_id=%s AND stage='schedule_collection'",
                        (operation,),
                    )
                process_one(
                    config,
                    make_conninfo(dsn, options="-c role=oam_queue"),
                    make_conninfo(dsn, options="-c role=oam_content"),
                    models=SyntheticIndexModels(),
                    worker_id="mode-test",
                )
                status = await client.get(
                    "/v1/users/modes/resource-collection-imports/" + operation
                )
                if status.json()["status"] == "succeeded":
                    break
            assert status.json()["status"] == "succeeded", status.text
            (member,) = status.json()["members"]
            assert member["outcome"] == expected
            detail = await client.get("/v1/users/modes/resources/" + member["source_id"])
            assert detail.json()["active_version"] == version, detail.text
            assert detail.json()["metadata"]["indexing_mode"] == expected_mode
            if key == "enrich":
                # Model an archived revision accepted before the mode was renamed.
                with psycopg.connect(dsn) as connection:
                    updated = connection.execute(
                        "UPDATE evidence SET content_text=jsonb_set("
                        "content_text::jsonb, '{indexing_mode}', '\"default\"')::text "
                        "WHERE tenant_id=%s AND source_id=%s AND source_version=%s "
                        "AND evidence_id LIKE 'envelope_%%'",
                        (tenant, member["source_id"], version),
                    )
                    assert updated.rowcount == 1
        assert (await submit("light", "first")).status_code == 409


async def test_archive_receipt_runs_children_and_preserves_them_on_refresh(core_database):
    dsn, _, headers = core_database
    config = load_config(ROOT / "configs/oam.yaml").config
    app = create_app(ROOT / "configs/oam.yaml")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("readme.md", "The durable schedule runs every Tuesday.")
        archive.writestr("unknown.bin", b"\x00\x01\x02")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        created = await client.post("/v1/users", json={"user_id": "collection-owner"})
        assert created.status_code == 201, created.text
        client.headers["Authorization"] = "Bearer " + created.json()["secret"]
        uploaded = await client.post(
            "/v1/users/collection-owner/resource-collections/work/imports",
            content=output.getvalue(),
            headers={"Content-Type": "application/zip", "Idempotency-Key": "first"},
        )
        assert uploaded.status_code == 202, uploaded.text
        operation = uploaded.json()["operation_id"]
        for _ in range(8):
            with psycopg.connect(dsn) as connection:
                connection.execute(
                    "UPDATE work_units SET available_at=clock_timestamp() "
                    "WHERE stage='schedule_collection'"
                )
            ran = process_one(
                config,
                make_conninfo(dsn, options="-c role=oam_queue"),
                make_conninfo(dsn, options="-c role=oam_content"),
                models=SyntheticIndexModels(),
                worker_id="archive-test",
            )
            status = await client.get(
                "/v1/users/collection-owner/resource-collection-imports/" + operation
            )
            assert status.status_code == 200, status.text
            if status.json()["status"] in ("succeeded", "partial_failed"):
                break
            assert ran
        assert status.json()["status"] == "succeeded", status.text
        assert {member["outcome"] for member in status.json()["members"]} == {"indexed", "skipped"}
        resources = await client.get("/v1/users/collection-owner/resources")
        assert resources.status_code == 200, resources.text
        assert [item["resource_id"] for item in resources.json()["items"]] == [
            member["source_id"]
            for member in status.json()["members"]
            if member["outcome"] == "indexed"
        ]
        stats = await client.get("/v1/users/collection-owner/memory-stats")
        assert stats.status_code == 200, stats.text
        assert stats.json()["resource_count"] == 1
        app.state.runtime.models = SyntheticIndexModels()
        recalled = await client.post(
            "/v1/recall",
            json={"user_id": "collection-owner", "query": "When does the durable schedule run?"},
        )
        assert recalled.status_code == 200, recalled.text
        assert "Tuesday" in recalled.json()["context"]
        replay = await client.post(
            "/v1/users/collection-owner/resource-collections/work/imports",
            content=output.getvalue(),
            headers={"Content-Type": "application/zip", "Idempotency-Key": "first"},
        )
        assert replay.json()["operation_id"] == operation
        assert replay.json()["reused"] is True
        refresh = await client.post(
            "/v1/users/collection-owner/resource-collections/work/imports",
            content=output.getvalue(),
            headers={"Content-Type": "application/zip", "Idempotency-Key": "refresh"},
        )
        assert refresh.status_code == 202, refresh.text
        assert process_one(
            config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=SyntheticIndexModels(),
            worker_id="refresh-test",
        )
        refreshed = await client.get(
            "/v1/users/collection-owner/resource-collection-imports/"
            + refresh.json()["operation_id"]
        )
        assert refreshed.json()["status"] == "succeeded", refreshed.text
        assert all(member["outcome"] == "skipped" for member in refreshed.json()["members"])
        unknown = await client.get("/v1/users/collection-owner/resource-collection-imports/unknown")
        assert unknown.status_code == 404, unknown.text

        changed = io.BytesIO()
        with zipfile.ZipFile(changed, "w") as archive:
            archive.writestr("readme.md", "The durable schedule runs every Friday.")
        replacing = await client.post(
            "/v1/users/collection-owner/resource-collections/work/imports",
            content=changed.getvalue(),
            headers={"Content-Type": "application/zip", "Idempotency-Key": "cancel-child"},
        )
        assert replacing.status_code == 202, replacing.text
        process_one(
            config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=SyntheticIndexModels(),
            worker_id="prepare-cancel",
        )
        from oam.workers.claims import claim_one

        with psycopg.connect(make_conninfo(dsn, options="-c role=oam_queue")) as connection:
            claim = claim_one(
                connection.cursor(),
                worker_id="held-child",
                attempt_id="held-attempt",
                lease_seconds=120,
                user_concurrency=config.user.concurrency,
            )
        assert claim is not None and claim.stage == "index_source"
        cancelled = await client.post(
            "/v1/users/collection-owner/operations/" + claim.operation_id + "/cancel"
        )
        assert cancelled.status_code == 200, cancelled.text
        direct_retry = await client.post(
            "/v1/users/collection-owner/operations/" + claim.operation_id + "/retry",
            headers={"Idempotency-Key": "unsupported-child-retry"},
        )
        assert direct_retry.status_code == 409, direct_retry.text
        assert "RetryRequiresPlanning" in direct_retry.text
        with psycopg.connect(dsn) as connection:
            connection.execute(
                "UPDATE work_units SET available_at=clock_timestamp() "
                "WHERE stage='schedule_collection'"
            )
        process_one(
            config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=SyntheticIndexModels(),
            worker_id="cancel-parent",
        )
        cancel_status = await client.get(
            "/v1/users/collection-owner/resource-collection-imports/"
            + replacing.json()["operation_id"]
        )
        assert cancel_status.json()["status"] == "partial_failed", cancel_status.text
        assert any(
            m["key"] == "unknown.bin" and m["outcome"] == "absent"
            for m in cancel_status.json()["members"]
        )
        recalled = await client.post(
            "/v1/recall",
            json={"user_id": "collection-owner", "query": "When does the durable schedule run?"},
        )
        assert (
            "Tuesday" in recalled.json()["context"] and "Friday" not in recalled.json()["context"]
        )
        retried = await client.post(
            "/v1/users/collection-owner/operations/" + replacing.json()["operation_id"] + "/retry",
            headers={"Idempotency-Key": "retry-parent"},
        )
        assert retried.status_code == 201, retried.text
        retry_id = retried.json()["operation_id"]
        process_one(
            config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=SyntheticIndexModels(),
            worker_id="retry-parent",
        )
        with psycopg.connect(make_conninfo(dsn, options="-c role=oam_queue")) as connection:
            held = claim_one(
                connection.cursor(),
                worker_id="held-retry",
                attempt_id="held-retry-attempt",
                lease_seconds=120,
                user_concurrency=config.user.concurrency,
            )
        assert held is not None and held.stage == "index_source"
        parent_cancel = await client.post(
            "/v1/users/collection-owner/operations/" + retry_id + "/cancel"
        )
        assert parent_cancel.status_code == 200, parent_cancel.text
        with psycopg.connect(dsn) as connection:
            assert connection.execute(
                "SELECT status FROM operations WHERE operation_id=%s", (held.operation_id,)
            ).fetchone() == ("cancelled",)
        resumed = await client.post(
            "/v1/users/collection-owner/operations/" + retry_id + "/retry",
            headers={"Idempotency-Key": "resume-parent"},
        )
        assert resumed.status_code == 201, resumed.text
        for _ in range(8):
            with psycopg.connect(dsn) as connection:
                connection.execute("UPDATE work_units SET available_at=clock_timestamp()")
            process_one(
                config,
                make_conninfo(dsn, options="-c role=oam_queue"),
                make_conninfo(dsn, options="-c role=oam_content"),
                models=SyntheticIndexModels(),
                worker_id="resumed-parent",
            )
        resumed_status = await client.get(
            "/v1/users/collection-owner/resource-collection-imports/"
            + resumed.json()["operation_id"]
        )
        assert resumed_status.json()["status"] == "succeeded", resumed_status.text
        recalled = await client.post(
            "/v1/recall",
            json={"user_id": "collection-owner", "query": "When does the durable schedule run?"},
        )
        assert "Friday" in recalled.json()["context"], recalled.text
        member_id = next(
            m["source_id"] for m in status.json()["members"] if m["outcome"] == "indexed"
        )
        deleted = await client.delete("/v1/users/collection-owner/resources/" + member_id)
        assert deleted.status_code == 202, deleted.text
        process_one(
            config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=SyntheticIndexModels(),
            worker_id="delete-test",
        )
        with psycopg.connect(dsn) as connection:
            assert connection.execute(
                "SELECT count(*) FROM resource_collection_members WHERE source_id=%s", (member_id,)
            ).fetchone() == (0,)
            assert not any(
                b"Tuesday" in bytes(row[0])
                for row in connection.execute(
                    "SELECT original_bytes FROM resource_collection_members"
                ).fetchall()
            )
        after_delete = await client.post(
            "/v1/users/collection-owner/resource-collections/work/imports",
            content=output.getvalue(),
            headers={"Content-Type": "application/zip", "Idempotency-Key": "after-delete"},
        )
        assert after_delete.status_code == 202, after_delete.text
        process_one(
            config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=SyntheticIndexModels(),
            worker_id="deleted-refresh",
        )
        deleted_refresh = await client.get(
            "/v1/users/collection-owner/resource-collection-imports/"
            + after_delete.json()["operation_id"]
        )
        assert deleted_refresh.json()["status"] == "partial_failed", deleted_refresh.text


@pytest.mark.parametrize("mode", ["git", "web"])
async def test_remote_entrypoint_packs_native_version_and_provenance(
    core_database, monkeypatch, mode
):
    from oam.resources.remote_collection import RemoteChild, RemoteDiscovery

    dsn, _, headers = core_database
    config = load_config(ROOT / "configs/oam.yaml").config
    app = create_app(ROOT / "configs/oam.yaml")
    provenance = (
        {
            "repository_url": "https://github.com/example/repo",
            "commit": "a" * 40,
            "path": "jobs/task.py",
        }
        if mode == "git"
        else {"source_url": "https://example.org/page"}
    )
    child = RemoteChild(
        "jobs/task.py" if mode == "git" else "private-url-digest",
        b"The durable schedule runs every Tuesday.\n",
        "task.py" if mode == "git" else "page.txt",
        "text/plain",
        provenance,
    )
    discovery = RemoteDiscovery()
    discovery.append(child)
    if mode == "web":
        discovery.failures.append(
            {
                "key": "f" * 64,
                "source_url": "https://example.org/unavailable",
                "reason": "fetch_unavailable",
            }
        )
        discovery.mark_limited("one or more discovered members failed")
    acquisition_calls = []

    def acquire(*args, **kwargs):
        acquisition_calls.append(args[0])
        with psycopg.connect(dsn) as observer:
            assert observer.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                "AND state='idle in transaction'"
            ).fetchone() == (0,)
        return discovery

    monkeypatch.setattr("oam.resources.remote_collection.discover_remote", acquire)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        created = await client.post("/v1/users", json={"user_id": "remote-owner"})
        client.headers["Authorization"] = "Bearer " + created.json()["secret"]
        imported = await client.post(
            "/v1/users/remote-owner/resource-collections/remote/imports",
            json={"source_url": "https://example.org/page", "mode": mode},
            headers={"Idempotency-Key": "remote"},
        )
        assert imported.status_code == 202, imported.text
        assert acquisition_calls == []
        pending_status = await client.get(
            "/v1/users/remote-owner/resource-collection-imports/" + imported.json()["operation_id"]
        )
        assert pending_status.json()["status"] == "accepted"
        assert pending_status.json()["members"] == []
        for _ in range(6):
            with psycopg.connect(dsn) as connection:
                connection.execute(
                    "UPDATE work_units SET available_at=clock_timestamp() "
                    "WHERE stage='schedule_collection'"
                )
            process_one(
                config,
                make_conninfo(dsn, options="-c role=oam_queue"),
                make_conninfo(dsn, options="-c role=oam_content"),
                models=SyntheticIndexModels(),
                worker_id="remote-test",
            )
        receipt_status = await client.get(
            "/v1/users/remote-owner/resource-collection-imports/" + imported.json()["operation_id"]
        )
        assert receipt_status.json()["status"] == (
            "partial_failed" if mode == "web" else "succeeded"
        )
        if mode == "web":
            assert receipt_status.json()["limited"] is True
            assert any(
                m["outcome"] == "failed" and m["error"] == "fetch_unavailable"
                for m in receipt_status.json()["members"]
            )
        app.state.runtime.models = SyntheticIndexModels()
        recalled = await client.post(
            "/v1/recall",
            json={"user_id": "remote-owner", "query": "When does the durable schedule run?"},
        )
        assert recalled.status_code == 200, recalled.text
        citation = recalled.json()["items"][0]["citations"][0]
        assert citation["source_version"] == 1
        assert citation["collection_source"]["fetched_at"]
        assert citation["collection_source"].items() >= provenance.items()
        assert citation["line_start"] == 1
        from dataclasses import replace

        refreshed_provenance = {**provenance, **({"commit": "b" * 40} if mode == "git" else {})}
        discovery.clear()
        discovery.append(replace(child, provenance=refreshed_provenance))
        discovery.failures.clear()
        discovery.limited = False
        discovery.reason = ""
        refreshed = await client.post(
            "/v1/users/remote-owner/resource-collections/remote/imports",
            json={"source_url": "https://example.org/page", "mode": mode},
            headers={"Idempotency-Key": "new-revision"},
        )
        assert refreshed.status_code == 202, refreshed.text
        process_one(
            config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=SyntheticIndexModels(),
            worker_id="new-revision",
        )
        process_one(
            config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=SyntheticIndexModels(),
            worker_id="new-revision-schedule",
        )
        refreshed_status = await client.get(
            "/v1/users/remote-owner/resource-collection-imports/" + refreshed.json()["operation_id"]
        )
        member = next(m for m in refreshed_status.json()["members"] if m["outcome"] == "skipped")
        assert member["source_version"] == 1
        assert member["provenance"]["fetched_at"] >= citation["collection_source"]["fetched_at"]
        if mode == "git":
            assert member["provenance"]["commit"] == "b" * 40
            assert citation["collection_source"]["commit"] == "a" * 40
        again = await client.post(
            "/v1/recall",
            json={"user_id": "remote-owner", "query": "When does the durable schedule run?"},
        )
        assert (
            again.json()["items"][0]["citations"][0]["collection_source"]
            == citation["collection_source"]
        )


@pytest.mark.parametrize(
    "mode,url,needle",
    [
        ("web", "https://example.com/", "documentation examples"),
        ("git", "https://github.com/octocat/Hello-World", "Hello World"),
    ],
)
async def test_live_public_remote_import_entrypoint(core_database, mode, url, needle):
    import os

    if os.environ.get("OAM_TEST_LIVE_COLLECTION") != "1":
        pytest.skip("explicit live public acquisition probe only")
    dsn, _, headers = core_database
    config = load_config(ROOT / "configs/oam.yaml").config
    app = create_app(ROOT / "configs/oam.yaml")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        created = await client.post("/v1/users", json={"user_id": "live-remote-owner"})
        client.headers["Authorization"] = "Bearer " + created.json()["secret"]
        imported = await client.post(
            "/v1/users/live-remote-owner/resource-collections/live/imports",
            json={
                "source_url": url,
                "mode": mode,
                "options": {"max_pages": 3, "max_total_bytes": 100000},
            },
            headers={"Idempotency-Key": "live-public"},
        )
        assert imported.status_code == 202, imported.text
        for _ in range(8):
            with psycopg.connect(dsn) as connection:
                connection.execute("UPDATE work_units SET available_at=clock_timestamp()")
            process_one(
                config,
                make_conninfo(dsn, options="-c role=oam_queue"),
                make_conninfo(dsn, options="-c role=oam_content"),
                models=SyntheticIndexModels(),
                worker_id="live-remote-test",
            )
        app.state.runtime.models = SyntheticIndexModels()
        recalled = await client.post(
            "/v1/recall", json={"user_id": "live-remote-owner", "query": needle}
        )
        assert recalled.status_code == 200, recalled.text
        assert needle.lower() in recalled.json()["context"].lower(), recalled.text
        citation = recalled.json()["items"][0]["citations"][0]
        assert citation["collection_source"]["fetched_at"]
        if mode == "git":
            assert len(citation["collection_source"]["commit"]) == 40
            assert citation["collection_source"]["path"] == "README"
            assert citation["line_start"] == 1


async def test_collection_authority_is_checked_before_consuming_body(core_database):
    dsn, _, headers = core_database
    app = create_app(ROOT / "configs/oam.yaml")

    class UnreadBody(httpx.AsyncByteStream):
        def __init__(self):
            self.reads = 0

        async def __aiter__(self):
            self.reads += 1
            yield b"body must not be read"

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        schema = (await client.get("/openapi.json")).json()
        collection_path = "/v1/users/{user_id}/resource-collections/{collection_id}/imports"
        operation = schema["paths"][collection_path]["post"]
        assert set(operation["requestBody"]["content"]) == {
            "application/zip",
            "application/json",
            "application/vnd.oam.cloud-collection+zip",
        }
        assert (
            "source_url"
            in operation["requestBody"]["content"]["application/json"]["schema"]["required"]
        )
        assert any(
            p["name"] == "Idempotency-Key" and p["required"] for p in operation["parameters"]
        )
        assert "/v1/users/{user_id}/resource-collection-imports/{operation_id}" in schema["paths"]
        created = await client.post("/v1/users", json={"user_id": "body-owner"})
        secret = created.json()["secret"]
        other = await client.post("/v1/users", json={"user_id": "other-owner"})
        assert other.status_code == 201
        for token, user in [("invalid", "body-owner"), (secret, "other-owner")]:
            body = UnreadBody()
            response = await client.post(
                f"/v1/users/{user}/resource-collections/test/imports",
                content=body,
                headers={
                    "Content-Type": "application/zip",
                    "Idempotency-Key": "unread",
                    "Authorization": "Bearer " + token,
                },
            )
            assert response.status_code in (401, 404), response.text
            assert body.reads == 0
        with psycopg.connect(dsn) as connection:
            credential_id = connection.execute(
                "SELECT credential_id FROM credentials WHERE principal_id='user:body-owner'"
            ).fetchone()[0]
        revoked = await client.delete("/v1/credentials/" + credential_id)
        assert revoked.status_code == 200, revoked.text
        body = UnreadBody()
        stale = await client.post(
            "/v1/users/body-owner/resource-collections/test/imports",
            content=body,
            headers={
                "Content-Type": "application/zip",
                "Idempotency-Key": "stale",
                "Authorization": "Bearer " + secret,
            },
        )
        assert stale.status_code in (401, 404), stale.text
        assert body.reads == 0


async def test_cloud_package_indexes_owner_snapshots_and_reports_denied_and_limited(core_database):
    import json

    from oam.resources.collection_package import CLOUD_COLLECTION_MEDIA_TYPE

    dsn, _, headers = core_database
    config = load_config(ROOT / "configs/oam.yaml").config
    app = create_app(ROOT / "configs/oam.yaml")
    source = {
        "provider": "feishu",
        "source_url": "https://tenant.feishu.cn/docx/object",
        "object_id": "object",
        "fetched_at": "2026-12-06T08:00:00Z",
    }
    children = [
        {"key": "object", "file": "files/1.md", "cloud_source": source, "outcome": "pending"}
    ]
    for outcome in ("denied", "limited"):
        children.append(
            {"key": outcome, "cloud_source": {**source, "object_id": outcome}, "outcome": outcome}
        )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("oam-collection.json", json.dumps({"version": 1, "children": children}))
        archive.writestr("files/1.md", "Cloud schedule runs every Thursday.")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        created = await client.post("/v1/users", json={"user_id": "cloud-package-owner"})
        client.headers["Authorization"] = "Bearer " + created.json()["secret"]
        uploaded = await client.post(
            "/v1/users/cloud-package-owner/resource-collections/cloud/imports",
            params={"indexing_mode": "light"},
            content=output.getvalue(),
            headers={
                "Content-Type": CLOUD_COLLECTION_MEDIA_TYPE,
                "Idempotency-Key": "cloud-package",
            },
        )
        assert uploaded.status_code == 202, uploaded.text
        for _ in range(6):
            with psycopg.connect(dsn) as connection:
                connection.execute("UPDATE work_units SET available_at=clock_timestamp()")
            process_one(
                config,
                make_conninfo(dsn, options="-c role=oam_queue"),
                make_conninfo(dsn, options="-c role=oam_content"),
                models=SyntheticIndexModels(),
                worker_id="cloud-package",
            )
        status = await client.get(
            "/v1/users/cloud-package-owner/resource-collection-imports/"
            + uploaded.json()["operation_id"]
        )
        assert status.json()["status"] == "partial_failed", status.text
        assert status.json()["limited"] is True
        assert {m["outcome"] for m in status.json()["members"]} == {"indexed", "denied", "limited"}
        indexed = next(m for m in status.json()["members"] if m["outcome"] == "indexed")
        detail = await client.get("/v1/users/cloud-package-owner/resources/" + indexed["source_id"])
        assert detail.json()["metadata"]["indexing_mode"] == "light"
        app.state.runtime.models = SyntheticIndexModels()
        recalled = await client.post(
            "/v1/recall",
            json={"user_id": "cloud-package-owner", "query": "When does the cloud schedule run?"},
        )
        assert recalled.status_code == 200, recalled.text
        citation = recalled.json()["items"][0]["citations"][0]
        assert citation["cloud_source"]["object_id"] == "object"
        assert citation["cloud_source"]["fetched_at"].startswith("2026-12-06T08:00:00")
        assert "Thursday" in recalled.json()["context"]


async def test_durable_remote_failure_can_retry_without_losing_private_request(
    core_database, monkeypatch
):
    from oam.resources.remote_collection import RemoteChild, RemoteDiscovery
    from oam.resources.url_fetch import ResourceFetchUnavailable

    dsn, _, headers = core_database
    config = load_config(ROOT / "configs/oam.yaml").config
    app = create_app(ROOT / "configs/oam.yaml")
    calls = []

    def acquire(url, *args, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise ResourceFetchUnavailable("bounded fetch failed")
        children = RemoteDiscovery()
        children.append(
            RemoteChild(
                "private-key",
                b"Remote original survives restart.",
                "original.txt",
                "text/plain",
                {"source_url": "https://example.org/original"},
            )
        )
        return children

    monkeypatch.setattr("oam.resources.remote_collection.discover_remote", acquire)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        created = await client.post("/v1/users", json={"user_id": "durable-remote"})
        client.headers["Authorization"] = "Bearer " + created.json()["secret"]
        uploaded = await client.post(
            "/v1/users/durable-remote/resource-collections/private/imports",
            params={"indexing_mode": "light"},
            json={"source_url": "https://example.org/original?private=identity", "mode": "web"},
            headers={"Idempotency-Key": "durable"},
        )
        assert uploaded.status_code == 202 and calls == [], uploaded.text
        operation = uploaded.json()["operation_id"]
        with pytest.raises(ResourceFetchUnavailable):
            process_one(
                config,
                make_conninfo(dsn, options="-c role=oam_queue"),
                make_conninfo(dsn, options="-c role=oam_content"),
                models=SyntheticIndexModels(),
                worker_id="failed-remote",
            )
        failed = await client.get(
            "/v1/users/durable-remote/resource-collection-imports/" + operation
        )
        assert failed.json()["status"] in ("failed_terminal", "partial_failed"), failed.text
        assert "private=identity" not in failed.text
        retry = await client.post(
            "/v1/users/durable-remote/operations/" + operation + "/retry",
            headers={"Idempotency-Key": "retry-private"},
        )
        assert retry.status_code == 201, retry.text
        for _ in range(6):
            with psycopg.connect(dsn) as connection:
                connection.execute("UPDATE work_units SET available_at=clock_timestamp()")
            process_one(
                config,
                make_conninfo(dsn, options="-c role=oam_queue"),
                make_conninfo(dsn, options="-c role=oam_content"),
                models=SyntheticIndexModels(),
                worker_id="resumed-remote",
            )
        done = await client.get(
            "/v1/users/durable-remote/resource-collection-imports/" + retry.json()["operation_id"]
        )
        assert done.json()["status"] == "succeeded", done.text
        detail = await client.get(
            "/v1/users/durable-remote/resources/" + done.json()["members"][0]["source_id"]
        )
        assert detail.json()["metadata"]["indexing_mode"] == "light"
        assert calls == ["https://example.org/original?private=identity"] * 2
        with psycopg.connect(dsn) as connection:
            assert not any(
                b"private=identity" in bytes(row[0])
                for row in connection.execute(
                    "SELECT original_bytes FROM source_versions"
                ).fetchall()
            )


@pytest.mark.parametrize("action", ["schedule", "retry"])
async def test_revoked_collection_writer_cannot_start_new_child_writes(core_database, action):
    dsn, _, headers = core_database
    app = create_app(ROOT / "configs/oam.yaml")
    config = load_config(ROOT / "configs/oam.yaml").config
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("member.txt", "A member")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        created = await client.post("/v1/users", json={"user_id": "owner"})
        client.headers["Authorization"] = "Bearer " + created.json()["secret"]
        accepted = await client.post(
            "/v1/users/owner/resource-collections/work/imports",
            headers={"Content-Type": "application/zip", "Idempotency-Key": "first"},
            content=archive.getvalue(),
        )
        assert accepted.status_code == 202
        operation_path = "/v1/users/owner/operations/" + accepted.json()["operation_id"]
        if action == "retry":
            assert (await client.post(operation_path + "/cancel")).is_success
        with psycopg.connect(dsn) as connection:
            connection.execute(
                "UPDATE grants SET capabilities=array_remove(capabilities,'resource:write') "
                "WHERE user_id='owner'"
            )
        if action == "retry":
            response = await client.post(
                operation_path + "/retry", headers={"Idempotency-Key": "retry"}
            )
            assert response.status_code in (403, 404), response.text
        else:
            with pytest.raises(PermissionError):
                process_one(
                    config,
                    make_conninfo(dsn, options="-c role=oam_queue"),
                    make_conninfo(dsn, options="-c role=oam_content"),
                    models=SyntheticIndexModels(),
                    worker_id="revoked",
                )
            with psycopg.connect(dsn) as connection:
                assert connection.execute(
                    "SELECT count(*) FROM resource_collection_members "
                    "WHERE child_operation_id IS NOT NULL"
                ).fetchone() == (0,)
