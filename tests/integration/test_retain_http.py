"""Public tenant/user admission and server-owned document revisions."""

import asyncio
import json
from contextlib import ExitStack, closing

import httpx
import psycopg
import pytest
from api_test_app import create_api_only_app as create_app
from psycopg.conninfo import make_conninfo
from test_core_http import ROOT, SyntheticIndexModels, use_created_user_key
from test_core_http import core_database as core_database

from oam.config import load_config
from oam.db.pools import create_worker_pools, worker_content_transaction
from oam.workers.index_source import process_one

pytestmark = pytest.mark.integration


@pytest.fixture
async def retain_client(core_database):
    dsn, tenant, headers = core_database
    app = create_app(ROOT / "configs/oam.yaml")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers=headers,
        ) as client,
    ):
        await use_created_user_key(client, "lin")
        yield client, dsn, tenant


async def test_retain_interaction_assigns_identity_and_reuses_exact_logical_request(retain_client):
    client, dsn, tenant = retain_client
    body = {
        "user_id": "lin",
        "input_type": "interaction",
        "messages": [
            {
                "role": "user",
                "content": "Concise summaries, please.",
                "event_time": "2026-09-23T10:00:00+08:00",
                "learning_eligible": True,
            },
            {
                "role": "assistant",
                "content": "Report glucose is 99.",
                "event_time": "2026-09-23T10:00:02+08:00",
                "learning_eligible": False,
            },
        ],
    }
    first = await client.post("/v1/retain", json=body, headers={"Idempotency-Key": "chat"})
    assert first.status_code == 202, first.text
    second = await client.post("/v1/retain", json=body, headers={"Idempotency-Key": "chat"})
    assert second.json()["source_id"] == first.json()["source_id"]
    assert second.json()["operation_id"] == first.json()["operation_id"]
    operation = await client.get(f"/v1/users/lin/operations/{first.json()['operation_id']}")
    assert operation.status_code == 200
    assert operation.json()["source_id"] == first.json()["source_id"]
    with psycopg.connect(dsn) as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM sources WHERE tenant_id=%s", (tenant,)
            ).fetchone()[0]
            == 1
        )
    body["messages"][0]["content"] = "Changed."
    assert (
        await client.post("/v1/retain", json=body, headers={"Idempotency-Key": "chat"})
    ).status_code == 409


def test_healthy_worker_content_checkout_sends_no_probe(core_database):
    dsn, _, _ = core_database
    config = load_config(ROOT / "configs/oam.yaml").config
    queue = make_conninfo(dsn, options="-c role=oam_queue")
    content = make_conninfo(dsn, options="-c role=oam_content")
    with (
        closing(create_worker_pools(config, queue, content)) as pools,
        psycopg.connect(dsn, autocommit=True) as observer,
    ):
        with pools.content.connection() as conn:
            pid = conn.info.backend_pid
            conn.execute("SELECT 1")
        activity = "SELECT query_start, query FROM pg_stat_activity WHERE pid = %s"
        before = observer.execute(activity, (pid,)).fetchone()
        assert before is not None
        with pools.content.connection() as conn:
            assert conn.info.backend_pid == pid
            assert observer.execute(activity, (pid,)).fetchone() == before


def test_explicit_worker_rollback_does_not_reenter_the_transaction(core_database):
    dsn, _, _ = core_database
    config = load_config(ROOT / "configs/oam.yaml").config
    queue = make_conninfo(dsn, options="-c role=oam_queue")
    content = make_conninfo(dsn, options="-c role=oam_content")
    with closing(create_worker_pools(config, queue, content)) as pools:
        with worker_content_transaction(pools.content) as conn:
            conn.execute("SELECT 1")
            raise psycopg.Rollback()
        with worker_content_transaction(pools.content) as conn:
            assert conn.execute("SELECT current_user").fetchone() == ("oam_content",)


@pytest.mark.parametrize("sessions", [1, 4])
async def test_expired_idle_content_sessions_do_not_strand_a_source_claim(retain_client, sessions):
    client, dsn, _ = retain_client
    receipt = await client.post(
        "/v1/retain",
        headers={"Idempotency-Key": "idle-disconnect"},
        json={
            "user_id": "lin",
            "input_type": "interaction",
            "messages": [
                {
                    "role": "user",
                    "content": "I prefer concise summaries.",
                    "event_time": "2026-09-23T10:00:00+08:00",
                    "learning_eligible": True,
                }
            ],
        },
    )
    assert receipt.status_code == 202, receipt.text
    config = load_config(ROOT / "configs/oam.yaml").config
    queue = make_conninfo(dsn, options="-c role=oam_queue")
    content = make_conninfo(dsn, options="-c role=oam_content")
    with closing(create_worker_pools(config, queue, content)) as pools:
        # Expire only this test's content sessions. The queue can still commit a claim.
        with ExitStack() as stack:
            connections = [stack.enter_context(pools.content.connection()) for _ in range(sessions)]
            pids = [conn.info.backend_pid for conn in connections]
            for conn in connections:
                conn.execute("SET idle_session_timeout = '50ms'")
        with psycopg.connect(dsn, autocommit=True) as observer:
            async with asyncio.timeout(5):
                while observer.execute(
                    "SELECT 1 FROM pg_stat_activity WHERE pid = ANY(%s)", (pids,)
                ).fetchone():
                    await asyncio.sleep(0.01)
        assert process_one(
            config,
            queue,
            content,
            models=SyntheticIndexModels(),
            worker_id="recovery",
            queue_pool=pools.queue,
            content_pool=pools.content,
        )
    operation = await client.get(f"/v1/users/lin/operations/{receipt.json()['operation_id']}")
    assert operation.status_code == 200, operation.text
    assert operation.json()["readiness"]["memory_ready"]


async def test_concurrent_document_appends_and_retry_do_not_lose_or_duplicate_text(retain_client):
    client, dsn, tenant = retain_client
    base = {"input_type": "document"}
    first = await client.post(
        "/v1/users/lin/resources",
        json={**base, "title": "Report", "update_mode": "replace", "text": "First."},
        headers={"Idempotency-Key": "base"},
    )
    assert first.status_code == 202, first.text

    base["document_id"] = first.json()["source_id"]

    async def append(text, key):
        return await client.post(
            "/v1/users/lin/resources",
            json={**base, "update_mode": "append", "text": text},
            headers={"Idempotency-Key": key},
        )

    responses = await asyncio.gather(append("\nSecond.", "second"), append("\nThird.", "third"))
    assert all(response.status_code == 202 for response in responses), [r.text for r in responses]
    assert sorted(r.json()["revision"] for r in responses) == [2, 3]
    retry = await append("\nSecond.", "second")
    assert retry.json()["operation_id"] == responses[0].json()["operation_id"]
    with psycopg.connect(dsn) as connection:
        rows = connection.execute(
            "SELECT original_bytes FROM source_versions WHERE tenant_id=%s AND status='active'",
            (tenant,),
        ).fetchall()
        assert len(rows) == 1
        assert bytes(rows[0][0]) in (b"First.\nSecond.\nThird.", b"First.\nThird.\nSecond.")


@pytest.mark.parametrize(
    "filename,override,configured,expected",
    [
        ("folder/annual-report_2026.md", None, None, "title: annual report 2026 | text: "),
        ("IMG_4821.md", None, None, "title: # Policy Retention schedule. | text: "),
        ("annual-report.md", "", None, ""),
        ("annual-report.md", "title: none | text: ", None, "title: none | text: "),
        ("annual-report.md", None, "p: ", "p: "),
    ],
)
async def test_light_upload_embeds_document_context_without_rewriting_evidence(
    core_database, monkeypatch, tmp_path, filename, override, configured, expected
):
    dsn, _, headers = core_database
    monkeypatch.setenv("OAM_EMBEDDING_MODEL", "google/embeddinggemma-2")
    path = tmp_path / "light.yaml"
    path.write_text(json.dumps({"models": {"embedding": {"passage_prefix": configured}}}))
    app = create_app(path)
    models = SyntheticIndexModels()
    opening = "# Policy\nRetention schedule.\n"
    tail = "# Exceptions\nKeep the sealed backup for seven years."
    content = (opening + tail).encode()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "hints")
        route = "/v1/users/hints/resources"
        response = await client.post(
            route,
            headers={"Idempotency-Key": "upload"},
            data={"metadata": json.dumps({"input_type": "document", "passage_prefix": override})},
            files={"original": (filename, content, "text/markdown")},
        )
        assert response.status_code == 202, response.text
        resource = f"{route}/{response.json()['source_id']}"
        assert process_one(
            load_config(path).config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=models,
            worker_id="hint-worker",
        )
        assert models.embedding_batches == [(expected + opening, expected + tail)]
        assert models.generation_calls == []
        detail = (await client.get(resource)).json()
        assert detail["title"] == filename.split("/")[-1]
        assert detail["labels"] == []
        assert (await client.get(resource + "/original")).content == content
        app.state.runtime.models = models
        for level in ("fast", "normal"):
            recalled = await client.post(
                "/v1/recall",
                json={"user_id": "hints", "query": "sealed backup", "recall_level": level},
            )
            assert recalled.status_code == 200, recalled.text
            assert "Keep the sealed backup for seven years." in recalled.json()["context"]
            assert " | text: " not in recalled.json()["context"]


@pytest.mark.parametrize(
    ("passage_override", "expected"),
    [(None, "title: none | text: "), ("chunk: ", "chunk: "), ("", "")],
)
async def test_gemma_text_embedding_formats_reach_worker_and_recall(
    core_database, monkeypatch, tmp_path, passage_override, expected
):
    dsn, _, headers = core_database
    monkeypatch.setenv("OAM_EMBEDDING_MODEL", "google/embeddinggemma-2")
    path = tmp_path / "resource.yaml"
    path.write_text("resource:\n  generate_abstract: false\n")
    config = load_config(path).config
    binding = config.models.embedding
    assert binding is not None
    worker_config = config.model_copy(
        update={
            "models": config.models.model_copy(
                update={"embedding": binding.model_copy(update={"passage_prefix": "new default: "})}
            )
        }
    )
    app = create_app(path)
    models = SyntheticIndexModels()
    text = "The sealed backup must be retained for seven years."
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "prefix-test")
        route = "/v1/users/prefix-test/resources"
        body = {"input_type": "document", "text": text, "passage_prefix": passage_override}
        key = {"Idempotency-Key": "prefix-retain"}
        accepted = await client.post(route, json=body, headers=key)
        assert accepted.status_code == 202, accepted.text
        retry = await client.post(route, json=body, headers=key)
        assert retry.json()["operation_id"] == accepted.json()["operation_id"]
        conflict = await client.post(route, json={**body, "passage_prefix": "other: "}, headers=key)
        assert conflict.status_code == 409, conflict.text
        assert process_one(
            worker_config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=models,
            worker_id="prefix-test-worker",
        )
        assert models.embedding_batches == [(expected + text,)]
        app.state.runtime.models = models
        for override, query_prefix in [
            (None, "task: search result | query: "),
            ("lookup: ", "lookup: "),
            ("", ""),
        ]:
            result = await client.post(
                "/v1/recall",
                json={"user_id": "prefix-test", "query": text, "query_prefix": override},
            )
            assert result.status_code == 200, result.text
            assert text in result.json()["context"]
            assert models.embedding_batches[-1] == (query_prefix + text,)
        original = await client.get(
            f"/v1/users/prefix-test/resources/{accepted.json()['source_id']}/original"
        )
        assert original.status_code == 200, original.text
        assert original.content == text.encode()


async def test_user_without_a_grant_cannot_retain_or_recall(retain_client):
    client, _, _ = retain_client
    denied = await client.post(
        "/v1/users/ungranted/resources",
        json={
            "input_type": "document",
            "document_id": "report",
            "update_mode": "replace",
            "text": "Private.",
        },
        headers={"Idempotency-Key": "private"},
    )
    assert denied.status_code == 404
    assert (
        await client.post("/v1/recall", json={"user_id": "ungranted", "query": "Private"})
    ).status_code == 404


async def test_invalid_database_credential_is_rejected_before_upload(retain_client):
    client, _, _ = retain_client
    consumed = False

    async def body():
        nonlocal consumed
        consumed = True
        yield b'{"user_id":"lin","input_type":"document"}'

    response = await client.post(
        "/v1/users/lin/resources",
        content=body(),
        headers={
            "Authorization": "Bearer invalid-credential",
            "Content-Type": "application/json",
            "Idempotency-Key": "invalid-credential",
        },
    )
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "AuthenticationFailed"
    assert not consumed


@pytest.mark.parametrize("mode", ["light", "generative"])
async def test_resource_title_distinguishes_real_and_synthetic_document_names(core_database, mode):
    _, _, headers = core_database
    app = create_app(ROOT / "configs/oam.yaml")
    app.state.runtime.url_fetcher = lambda *args, **kwargs: b"<p>Example</p>"
    path = "/v1/users/lin/resources"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "lin")
        invalid = await client.post(
            path,
            headers={"Idempotency-Key": "invalid-filename"},
            json={
                "input_type": "document_url",
                "media_type": "text/html",
                "url": "https://example.test/report%00.html",
                "indexing_mode": mode,
            },
        )
        assert invalid.status_code == 422, invalid.text
        for suffix in (None, "document", ""):
            if suffix is None:
                upload = {
                    "data": {
                        "metadata": json.dumps({"input_type": "document", "indexing_mode": mode})
                    },
                    "files": {"original": ("document", b"<p>Example</p>", "text/html")},
                }
            else:
                upload = {
                    "json": {
                        "input_type": "document_url",
                        "media_type": "text/html",
                        "url": f"https://example.test/{suffix}",
                        "indexing_mode": mode,
                    }
                }
            response = await client.post(
                path, headers={"Idempotency-Key": f"url-{suffix}"}, **upload
            )
            assert response.status_code == 202, response.text
            resource_id = response.json()["source_id"]
            expected = resource_id if suffix == "" else "document"
            assert (await client.get(f"{path}/{resource_id}")).json()["title"] == expected
            assert (await client.get(path)).json()["items"][0]["title"] == expected


@pytest.mark.parametrize(
    "mode,filename,initial,expected",
    [
        (None, "folder/Annual report.txt", "Annual report.txt", "Annual report.txt"),
        ("light", "document", "document", "document"),
        ("generative", "report.txt", "report.txt", "Synthetic medical measurements."),
    ],
)
async def test_blank_upload_title_uses_filename_until_generated(
    retain_client, mode, filename, initial, expected
):
    client, dsn, _ = retain_client
    path = "/v1/users/lin/resources"
    metadata = {"input_type": "document", "title": "  "}
    if mode:
        metadata["indexing_mode"] = mode
    response = await client.post(
        path,
        headers={"Idempotency-Key": "upload"},
        data={"metadata": json.dumps(metadata)},
        files={"original": (filename, b"Annual measurements.", "text/plain")},
    )
    assert response.status_code == 202, response.text
    resource = f"{path}/{response.json()['source_id']}"
    assert (await client.get(path)).json()["items"][0]["title"] == initial
    assert (await client.get(resource)).json()["title"] == initial

    models = SyntheticIndexModels()
    assert process_one(
        load_config(ROOT / "configs/oam.yaml").config,
        make_conninfo(dsn, options="-c role=oam_queue"),
        make_conninfo(dsn, options="-c role=oam_content"),
        models=models,
        worker_id="upload-title",
    )
    detail = (await client.get(resource)).json()
    assert detail["operation_status"] == "succeeded"
    assert detail["title"] == expected
    assert (await client.get(path)).json()["items"][0]["title"] == expected
    assert models.generation_calls == (["abstract"] if mode == "generative" else [])


@pytest.mark.parametrize(
    "title,expected",
    [("  Trip   notes  ", "Trip   notes"), ("   ", "Train schedule"), (None, "Train schedule")],
)
async def test_resource_title_and_generated_identity(retain_client, title, expected):
    client, _, _ = retain_client
    path = "/v1/users/lin/resources"
    body = {"input_type": "document", "text": "  \nTrain schedule  \nMonday"}
    if title is not None:
        body["title"] = title
    first, retry, duplicate = [
        await client.post(path, json=body, headers={"Idempotency-Key": key})
        for key in ("first", "first", "duplicate")
    ]
    assert first.status_code == 202, first.text
    assert retry.status_code == duplicate.status_code == 202
    identifier = first.json()["source_id"]
    assert identifier and identifier != expected
    assert retry.json()["source_id"] == identifier
    assert retry.json()["operation_id"] == first.json()["operation_id"]
    assert duplicate.json()["source_id"] != identifier
    listing = (await client.get(path)).json()["items"]
    assert {row["resource_id"]: row["title"] for row in listing} == {
        identifier: expected,
        duplicate.json()["source_id"]: expected,
    }
    detail = await client.get(f"{path}/{identifier}")
    assert detail.json()["title"] == expected
    updated = await client.put(
        f"{path}/{identifier}",
        json={"input_type": "document", "user_id": "lin", "text": "Later train"},
        headers={"Idempotency-Key": "revision", "If-Match": "1"},
    )
    assert updated.status_code == 202, updated.text
    assert updated.json()["source_id"] == identifier
    assert (await client.get(f"{path}/{identifier}")).json()["title"] == expected


async def test_create_cannot_allocate_client_selected_id(retain_client):
    client, _, _ = retain_client
    response = await client.post(
        "/v1/users/lin/resources",
        json={
            "input_type": "document",
            "text": "Train",
            "document_id": "chosen",
            "update_mode": "replace",
        },
        headers={"Idempotency-Key": "custom-id"},
    )
    assert response.status_code == 404, response.text


async def test_resource_title_with_nul_rejected_before_storage(retain_client):
    client, _, _ = retain_client
    response = await client.post(
        "/v1/users/lin/resources",
        json={"input_type": "document", "title": "bad\x00title", "text": "Train schedule"},
        headers={"Idempotency-Key": "invalid-title"},
    )
    assert response.status_code == 422, response.text


async def test_multipart_resource_requires_owner_write_access_before_probing(
    retain_client, monkeypatch
):
    client, _, _ = retain_client
    probes = []
    monkeypatch.setattr("oam.resources.formats.validate_audio", lambda *_: probes.append(True))
    response = await client.post(
        "/v1/users/other-user/resources",
        files={
            "metadata": (None, '{"input_type":"document","update_mode":"replace"}'),
            "original": ("recording.wav", b"recording", "audio/wav"),
        },
        headers={"Idempotency-Key": "wrong-owner"},
    )
    assert response.status_code == 404
    assert not probes


async def test_markdown_images_follow_resource_identity_and_lifecycle(retain_client):
    from io import BytesIO

    from PIL import Image

    client, dsn, _ = retain_client
    resources = "/v1/users/lin/resources"
    text = b"# Report\n\nAnnual yield. ![Chart](figs/chart.png)"
    path = "figs/chart.png"
    asset = {"asset": f"markdown:{path}"}

    def upload(color, *, revision=False):
        data = BytesIO()
        Image.new("RGB", (4, 3), color).save(data, format="PNG")
        metadata = (
            '{"input_type":"document","user_id":"lin"}' if revision else '{"input_type":"document"}'
        )
        return {
            "metadata": (None, metadata),
            "original": ("report.md", text, "text/markdown"),
            "image": (path, data.getvalue(), "image/png"),
        }

    key = {"Idempotency-Key": "create"}
    first = upload("blue")
    created = await client.post(resources, headers=key, files=first)
    assert created.status_code == 202, created.text
    receipt = created.json()
    source = receipt["source_id"]
    detail = f"{resources}/{source}"
    original = f"{detail}/original"
    replay = await client.post(resources, headers=key, files=first)
    assert replay.json()["operation_id"] == receipt["operation_id"]
    assert (await client.post(resources, headers=key, files=upload("red"))).status_code == 409
    assert (await client.get(detail)).json()["markdown_images"] == [path]
    assert (await client.get(original)).content == text
    assert (await client.get(original, params=asset)).status_code == 422
    invalid = await client.get(original, params={"asset": "markdown:a\x00.png", "version": 1})
    assert invalid.status_code == 422
    version_one = {**asset, "version": 1}
    response = await client.get(original, params=version_one)
    assert response.headers["content-type"] == "image/png"
    assert response.content == first["image"][1]
    denied = await client.get(original.replace("/lin/", "/other/"), params=version_one)
    assert denied.status_code == 404

    config = load_config(ROOT / "configs/oam.yaml").config
    queue = make_conninfo(dsn, options="-c role=oam_queue")
    content = make_conninfo(dsn, options="-c role=oam_content")
    assert process_one(config, queue, content, models=SyntheticIndexModels(), worker_id="index")
    indexed = (await client.get(detail)).json()
    assert indexed["operation_status"] == "succeeded"
    assert any("Annual yield" in p["text"] for p in indexed["passages"])

    appended = await client.post(
        resources,
        headers={"Idempotency-Key": "append"},
        json={
            "input_type": "document",
            "document_id": source,
            "update_mode": "append",
            "text": "\nEnd.",
        },
    )
    assert appended.json()["revision"] == 2
    assert (await client.get(original)).content == text + b"\nEnd."
    assert (await client.get(original, params=version_one)).status_code == 404
    assert (await client.get(original, params={**asset, "version": 2})).content == response.content
    replacement = upload("red", revision=True)
    changed = await client.put(
        detail, headers={"If-Match": "2", "Idempotency-Key": "revise"}, files=replacement
    )
    assert changed.status_code == 202, changed.text
    assert changed.json()["revision"] == 3
    current = {**asset, "version": 3}
    assert (await client.get(original, params=current)).content == replacement["image"][1]
    assert (await client.get(original, params={**asset, "version": 2})).status_code == 404
    deleted = await client.delete(detail)
    assert deleted.status_code == 202
    assert (await client.get(original, params=current)).status_code == 404
    assert process_one(config, queue, content, models=object(), worker_id="cleanup")
    operation = await client.get(
        f"/v1/users/lin/operations/{deleted.json()['cleanup_operation_id']}"
    )
    assert operation.json()["status"] == "succeeded"
    with psycopg.connect(dsn) as connection:
        assert not connection.execute("SELECT 1 FROM resource_markdown_images").fetchall()
