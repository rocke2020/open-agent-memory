"""Deployment-wide retrieval defaults through the public HTTP API."""

import asyncio
from contextlib import asynccontextmanager
from secrets import token_hex
from threading import Event

import httpx
import psycopg
import pytest
from api_test_app import create_api_only_app
from fastapi import FastAPI
from starlette._utils import get_route_path
from test_auth_modes_http import fresh_rootless_database as fresh_rootless_database
from test_auth_modes_http import isolated_auth_database as isolated_auth_database
from test_core_http import ROOT, SyntheticIndexModels
from test_core_http import core_database as core_database
from test_memory_removal import SURVIVING_MEMORY, USER
from test_memory_removal import removal_database as removal_database

from oam.api.runtime import DatabaseRuntime
from oam.auth.credentials import digest_secret
from oam.capacity import PostgresCapacity
from oam.db.migrations import migrate_from_environment
from oam.models.runtime import ModelResult, Usage


async def test_indexing_edits_preserve_completed_and_queued_sources(
    core_database, operator_settings
):
    from psycopg.conninfo import make_conninfo

    from oam.config import load_config
    from oam.workers.index_source import process_one

    dsn, tenant, administrator = core_database
    operator, config_path = operator_settings
    config = load_config(config_path).config
    models = SyntheticIndexModels()
    text = "The original report describes a durable indexing setting. " * 40
    receipts = {}
    sources = {}
    async with _client(config_path, models=models) as client:
        created = await client.post("/v1/users", headers=administrator, json={"user_id": "scope"})
        assert created.status_code == 201, created.text
        user = {"Authorization": f"Bearer {created.json()['secret']}"}

        async def retain(name):
            result = await client.post(
                "/v1/users/scope/resources",
                headers={**user, "Idempotency-Key": name},
                json={
                    "input_type": "document",
                    "title": name,
                    "update_mode": "replace",
                    "text": text,
                },
            )
            assert result.status_code == 202, result.text
            receipts[name] = result.json()["operation_id"]
            sources[name] = result.json()["source_id"]

        def work():
            assert process_one(
                config,
                make_conninfo(dsn, options="-c role=oam_queue"),
                make_conninfo(dsn, options="-c role=oam_content"),
                models=models,
                worker_id="settings-worker",
            )

        await retain("completed")
        work()
        await retain("queued")
        await retain("retry")
        cancelled = await client.post(
            f"/v1/users/scope/operations/{receipts['retry']}/cancel", headers=user
        )
        assert cancelled.status_code == 200, cancelled.text
        saved = await client.patch(
            SETTINGS,
            headers=operator,
            json={
                "expected_revision": 0,
                "chunk_ingestion_target_estimated_tokens": 80,
                "chunk_ingestion_max_estimated_tokens": 100,
                "index_generation_token_budget": 200000,
            },
        )
        assert saved.status_code == 200, saved.text
        retried = await client.post(
            f"/v1/users/scope/operations/{receipts['retry']}/retry",
            headers={**user, "Idempotency-Key": "retry-with-accepted-settings"},
        )
        assert retried.status_code == 201, retried.text
        receipts["retry"] = retried.json()["operation_id"]
        await retain("new")
        work()
        work()
        work()
        with psycopg.connect(dsn) as connection:
            snapshots = dict(
                connection.execute(
                    "SELECT source_id,stage_state->'indexing_settings' FROM operations "
                    "WHERE tenant_id=%s AND user_id='scope' AND source_id IS NOT NULL "
                    "ORDER BY accepted_seq,created_at",
                    (tenant,),
                ).fetchall()
            )
            assert snapshots[sources["completed"]]["revision"] == 0
            assert snapshots[sources["queued"]]["chunk_ingestion_max_estimated_tokens"] == 4096
            assert snapshots[sources["queued"]]["index_generation_token_budget"] is None
            assert snapshots[sources["retry"]]["revision"] == 0
            assert snapshots[sources["retry"]]["index_generation_token_budget"] is None
            assert snapshots[sources["new"]]["revision"] == 1
            assert snapshots[sources["new"]]["index_generation_token_budget"] == 200000
            counts = dict(
                connection.execute(
                    "SELECT e.source_id,count(*) FROM passages p JOIN evidence e "
                    "USING(tenant_id,user_id,evidence_id) WHERE p.tenant_id=%s "
                    "AND p.user_id='scope' GROUP BY e.source_id",
                    (tenant,),
                ).fetchall()
            )
            assert (
                counts[sources["completed"]]
                == counts[sources["queued"]]
                == counts[sources["retry"]]
                == 1
            )
            assert counts[sources["new"]] > counts[sources["queued"]]
        for name in receipts:
            document = await client.get(f"/v1/users/scope/resources/{sources[name]}", headers=user)
            assert document.status_code == 200, document.text
            assert document.json()["operation_status"] == "succeeded"
            assert document.json()["source_searchable"] is True


pytestmark = pytest.mark.integration
SETTINGS = "/v1/operator/memory-settings"
QUERY = f"Synthetic claim {SURVIVING_MEMORY}"
BASELINE = {
    "profile_enabled": True,
    "profile_max_input_tokens": 1_000_000,
    "profile_max_memory_tokens": 32768,
    "profile_max_response_tokens": 18000,
    "profile_max_content_bytes": 16384,
    "profile_max_output_tokens": 4096,
    "profile_attempt_timeout_seconds": 180,
    "profile_refresh_mode": "incremental",
    "profile_evidence_packing": "compact",
    "profile_refresh_cron": None,
    "profile_full_refresh_cron": None,
    "profile_refresh_after_consolidation": True,
    "profile_min_refresh_interval_seconds": 86400,
    "profile_schedule_poll_seconds": 30,
    "profile_schedule_batch_size": 100,
    "default_recall_level": "fast",
    "fast_context_max_tokens": 512,
    "normal_context_max_tokens": 1000,
    "deep_context_max_tokens": 1500,
    "chunk_ingestion_target_estimated_tokens": 2048,
    "chunk_ingestion_max_estimated_tokens": 4096,
    "index_generation_token_budget": None,
    "conversation_batching_enabled": False,
    "conversation_batching_window_seconds": 180,
    "conversation_batching_max_turns": 30,
    "conversation_batching_idle_seconds": 1800,
    "conversation_batching_max_estimated_tokens": 100_000,
}


async def test_library_defaults_apply_only_to_the_selected_user(core_database, operator_settings):
    from psycopg.conninfo import make_conninfo

    from oam.config import load_config
    from oam.workers.index_source import process_one

    dsn, tenant, administrator = core_database
    _, config_path = operator_settings
    with config_path.open("a", encoding="utf-8") as settings:
        settings.write("resource: {indexing_mode: generative}\n")
    config = load_config(config_path).config
    models = SyntheticIndexModels()
    fetching, fetched = Event(), Event()

    def fetch(*args, **kwargs):
        fetching.set()
        assert fetched.wait(timeout=5)
        return b"Library evidence loaded from a URL."

    async with _client(config_path, models=models, url_fetcher=fetch) as client:
        created = await client.post("/v1/users", headers=administrator, json={"user_id": "library"})
        assert created.status_code == 201, created.text
        headers = {"Authorization": f"Bearer {created.json()['secret']}"}
        other = await client.post("/v1/users", headers=administrator, json={"user_id": "other"})
        assert other.status_code == 201, other.text
        other_headers = {"Authorization": f"Bearer {other.json()['secret']}"}
        preferences = "/v1/users/library/library-settings"
        path = "/v1/users/library/resources"
        assert (await client.get(preferences, headers=other_headers)).status_code == 404
        assert (
            await client.patch(preferences, headers=other_headers, json={"expected_revision": 0})
        ).status_code == 404
        assert (
            _ok(await client.get(preferences, headers=headers))["effective"]["indexing_mode"]
            == "generative"
        )

        async def retain(key, **settings):
            result = await client.post(
                path,
                headers={**headers, "Idempotency-Key": key},
                json={
                    "input_type": "document",
                    "text": f"Library evidence about {key}.",
                    **settings,
                },
            )
            assert result.status_code == 202, result.text
            return result.json()

        old = await retain("old-default")
        downloading = asyncio.create_task(
            client.post(
                path,
                headers={**headers, "Idempotency-Key": "url-in-flight"},
                json={
                    "input_type": "document_url",
                    "media_type": "text/plain",
                    "url": "https://example.test/file.txt",
                },
            )
        )
        try:
            assert await asyncio.to_thread(fetching.wait, 5)
            saved = _ok(
                await client.patch(
                    preferences,
                    headers=headers,
                    json={
                        "expected_revision": 0,
                        "indexing_mode": "light",
                        "generate_abstract": False,
                        "pdf_markdown_method": "mineru",
                    },
                )
            )
        finally:
            fetched.set()
            downloaded = await downloading
        assert downloaded.status_code == 202, downloaded.text
        assert _ok(await client.get(preferences, headers=headers))["effective"] == {
            "indexing_mode": "light",
            "generate_abstract": False,
            "pdf_markdown_method": "mineru",
        }
        other_settings = _ok(
            await client.get("/v1/users/other/library-settings", headers=other_headers)
        )
        assert other_settings["effective"]["indexing_mode"] == "generative"
        assert saved["can_write"] is True and other_settings["can_write"] is True
        with psycopg.connect(dsn) as connection:
            connection.execute(
                "UPDATE grants SET capabilities=ARRAY['memory:read'] "
                "WHERE tenant_id=%s AND user_id='other'",
                (tenant,),
            )
        other_settings_path = "/v1/users/other/library-settings"
        assert (
            _ok(await client.get(other_settings_path, headers=other_headers))["can_write"] is False
        )
        assert (
            await client.patch(
                other_settings_path,
                headers=other_headers,
                json={"expected_revision": 0, "indexing_mode": "light"},
            )
        ).status_code == 404
        assert (
            await client.patch(
                preferences,
                headers=headers,
                json={"expected_revision": 0, "indexing_mode": "generative"},
            )
        ).status_code == 409
        assert (await retain("old-default"))["operation_id"] == old["operation_id"]
        inherited = await retain("new-default")
        explicit = await retain("explicit", indexing_mode="generative")
        _ok(
            await client.patch(
                preferences,
                headers=headers,
                json={
                    "expected_revision": saved["revision"],
                    "indexing_mode": None,
                    "generate_abstract": None,
                    "pdf_markdown_method": None,
                },
            )
        )
        for receipt, mode, abstract in (
            (old, "generative", "current"),
            (downloaded.json(), "light", "skipped"),
            (inherited, "light", "skipped"),
            (explicit, "generative", "skipped"),
        ):
            assert process_one(
                config,
                make_conninfo(dsn, options="-c role=oam_queue"),
                make_conninfo(dsn, options="-c role=oam_content"),
                models=models,
                worker_id="library-settings",
            )
            document = _ok(await client.get(f"{path}/{receipt['source_id']}", headers=headers))
            assert document["metadata"]["indexing_mode"] == mode
            if receipt == downloaded.json():
                assert document["title"] == "file.txt"
            operation = _ok(
                await client.get(
                    f"/v1/users/library/operations/{receipt['operation_id']}",
                    headers=headers,
                )
            )
            assert operation["stage_state"]["abstract_state"] == abstract


@pytest.fixture
def operator_settings(monkeypatch, tmp_path):
    secret = token_hex(32)
    monkeypatch.setenv("OAM_OPERATOR_API_KEY", secret)
    config_path = tmp_path / "oam.yaml"
    config_path.write_text(
        "search:\n"
        "  default_recall_level: fast\n"
        "  fast: {context_max_tokens: 512}\n"
        "  normal: {context_max_tokens: 1000}\n"
        "  deep: {context_max_tokens: 1500}\n"
        "models:\n"
        "  reasoning_effort: {planner: low}\n"
        "request:\n"
        "  delegated_deadline_seconds: 30\n",
        encoding="utf-8",
    )
    return {"Authorization": f"Bearer {secret}"}, config_path


@asynccontextmanager
async def _client(config_path, *, models=None, url_fetcher=None):
    app = create_api_only_app(config_path)
    app.state.runtime.models = models if models is not None else SyntheticIndexModels()
    if url_fetcher is not None:
        app.state.runtime.url_fetcher = url_fetcher
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


async def test_operator_settings_require_explicit_provisioning(
    monkeypatch, synthetic_model_environment
):
    monkeypatch.delenv("OAM_OPERATOR_API_KEY", raising=False)
    monkeypatch.delenv("OAM_API_DSN", raising=False)
    app = create_api_only_app(ROOT / "configs/oam.yaml")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(SETTINGS, headers={"Authorization": "Bearer invalid"})
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "CapabilityUnavailable"
        capabilities = (await client.get("/v1/capabilities")).json()
        assert capabilities["features"]["operator_memory_settings"] is False


async def test_rootless_operator_settings_require_their_own_credential(
    fresh_rootless_database, operator_settings, monkeypatch
):
    operator, config_path = operator_settings
    config_path.write_text(
        config_path.read_text() + "auth:\n  mode: standalone\n", encoding="utf-8"
    )
    assert migrate_from_environment(config_path) == 0
    identity = {"X-OAM-Tenant": "default", "X-OAM-User": "local-user"}
    with monkeypatch.context() as without_operator_key:
        without_operator_key.delenv("OAM_OPERATOR_API_KEY")
        async with _client(config_path) as disabled:
            assert (await disabled.get(SETTINGS, headers=identity)).status_code == 503
            assert (
                _ok(await disabled.get("/v1/capabilities"))["features"]["operator_memory_settings"]
                is False
            )

    async with _client(config_path) as client:
        assert (await client.get(SETTINGS, headers=identity)).status_code == 401
        updated = _ok(
            await client.patch(
                SETTINGS,
                headers=operator,
                json={"expected_revision": 0, "default_recall_level": "normal"},
            )
        )
        assert updated["effective"]["default_recall_level"] == "normal"
        assert _ok(await client.get(SETTINGS, headers=operator)) == updated
        memories = "/v1/users/local-user/memories"
        unknown = await client.get(memories, headers=identity)
        assert unknown.status_code == 404
        assert unknown.json()["detail"]["code"] == "UserUnavailable"
        denied = await client.get(memories, headers={**identity, **operator})
        assert denied.status_code == 401, denied.text


async def test_only_operator_can_manage_valid_settings(removal_database, operator_settings):
    operator, config_path = operator_settings
    async with _client(config_path) as client:
        for headers in (
            {},
            {"Authorization": "Bearer invalid", "X-OAM-Role": "admin"},
            removal_database.headers,
            removal_database.root_headers,
        ):
            assert (await client.get(SETTINGS, headers=headers)).status_code == 401
            denied = await client.patch(
                SETTINGS,
                headers=headers,
                json={"expected_revision": 0, "default_recall_level": "normal"},
            )
            assert denied.status_code == 401, denied.text
        assert (await client.get(f"/v1/users/{USER}/memories", headers=operator)).status_code == 401
        assert (await client.get("/v1/users", headers=operator)).status_code == 401
        initial = _ok(await client.get(SETTINGS, headers=operator))
        assert initial == {
            "revision": 0,
            "baseline": BASELINE,
            "overrides": {},
            "effective": BASELINE,
        }
        for invalid in (
            {"default_recall_level": "medium"},
            {"fast_context_max_tokens": 0},
            {"normal_context_max_tokens": "200"},
            {"normal_context_max_tokens": 2**53},
            {"deep_context_max_tokens": True},
            {"conversation_batching_enabled": "true"},
            {"conversation_batching_max_turns": 0},
            {"api_key": "invalid field"},
        ):
            response = await client.patch(
                SETTINGS, headers=operator, json={"expected_revision": 0, **invalid}
            )
            assert response.status_code == 422, response.text
        assert _ok(await client.get(SETTINGS, headers=operator)) == initial


async def test_designated_administrator_can_edit_until_key_is_revoked(
    core_database, operator_settings, monkeypatch
):
    dsn, tenant, root = core_database
    _, config_path = operator_settings
    monkeypatch.delenv("OAM_OPERATOR_API_KEY")
    async with _client(config_path) as client:
        issue = await client.post("/v1/credentials", headers=root, json={"principal_id": "admin"})
        assert issue.status_code == 201
        designated = issue.json()
        created = await client.post("/v1/users", headers=root, json={"user_id": "alice"})
        assert created.status_code == 201
        user = created.json()

    base = config_path.read_text(encoding="utf-8")

    def nominate(credential_id):
        config_path.write_text(
            base + "auth:\n  memory_settings_administrator:\n"
            f"    tenant_id: {tenant}\n    credential_id: {credential_id}\n",
            encoding="utf-8",
        )

    nominate(designated["credential_id"])
    headers = {"Authorization": f"Bearer {designated['secret']}"}
    user_headers = {"Authorization": f"Bearer {user['secret']}"}
    other_secret = token_hex(32)
    with psycopg.connect(dsn) as connection:
        connection.execute("INSERT INTO tenants (tenant_id, state) VALUES ('other', 'active')")
        connection.execute(
            "INSERT INTO principals (tenant_id, principal_id, role, state) "
            "VALUES ('other', 'admin', 'administrator', 'active')"
        )
        connection.execute(
            "INSERT INTO credentials "
            "(tenant_id, credential_id, principal_id, secret_digest, state) "
            "VALUES ('other', %s, 'admin', %s, 'active')",
            (designated["credential_id"], digest_secret(other_secret)),
        )
    patch = {"expected_revision": 0, "default_recall_level": "normal"}
    async with _client(config_path) as client:
        capabilities = _ok(await client.get("/v1/capabilities"))
        assert capabilities["features"]["administrator_memory_settings"] is True
        assert designated["credential_id"] not in str(capabilities)
        for denied in ({}, root, user_headers, {"Authorization": f"Bearer {other_secret}"}):
            assert (await client.get(SETTINGS, headers=denied)).status_code == 401
            assert (await client.patch(SETTINGS, headers=denied, json=patch)).status_code == 401
        assert _ok(await client.get(SETTINGS, headers=headers))["revision"] == 0
        saved = _ok(await client.patch(SETTINGS, headers=headers, json=patch))
        assert saved["revision"] == 1 and saved["effective"]["default_recall_level"] == "normal"
        assert _ok(await client.get(SETTINGS, headers=headers)) == saved
        assert (await client.get("/v1/users", headers=headers)).status_code == 200
        assert (await client.get("/v1/users/alice/memories", headers=headers)).status_code == 404
        revoked = await client.delete(
            f"/v1/credentials/{designated['credential_id']}", headers=root
        )
        assert revoked.status_code == 200
        assert (await client.get(SETTINGS, headers=headers)).status_code == 401
        assert (
            await client.patch(SETTINGS, headers=headers, json=patch | {"expected_revision": 1})
        ).status_code == 401

    nominate(user["credential_id"])
    async with _client(config_path) as client:
        assert (await client.get(SETTINGS, headers=user_headers)).status_code == 401


async def test_settings_admit_request_before_looking_up_administrator(
    core_database, operator_settings, monkeypatch
):
    _, tenant, root = core_database
    _, config_path = operator_settings
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + f"auth:\n  memory_settings_administrator: {{tenant_id: {tenant}, credential_id: key}}\n",
        encoding="utf-8",
    )
    async with _client(config_path) as client:
        invalid = {"Authorization": "Bearer invalid", "Content-Type": "application/json"}
        with monkeypatch.context() as blocked:
            blocked.setattr(PostgresCapacity, "try_http", lambda *_args, **_kwargs: None)
            full = await client.patch(SETTINGS, headers=invalid, content="malformed JSON")
        assert full.status_code == 429
        assert full.json()["detail"]["code"] == "CapacityExceeded"
        assert (
            await client.patch(SETTINGS, headers=invalid, content="malformed JSON")
        ).status_code == 401

        def unavailable(*_args):
            raise psycopg.OperationalError("synthetic credential database failure")

        with monkeypatch.context() as failed_lookup:
            failed_lookup.setattr(DatabaseRuntime, "has_active_administrator", unavailable)
            response = await client.get(SETTINGS, headers=root)
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "CapacityUnavailable"
        assert response.headers["cache-control"] == "no-store"


async def test_settings_handler_authorizes_independently(
    core_database, operator_settings, monkeypatch
):
    operator, config_path = operator_settings

    def unrecognized_by_middleware(scope):
        path = get_route_path(scope)
        return "/v1/capabilities" if path == SETTINGS else path

    async with _client(config_path) as client:
        monkeypatch.setattr("oam.api.app.get_route_path", unrecognized_by_middleware)
        for headers in ({}, operator):
            response = await client.get(SETTINGS, headers=headers)
            assert response.status_code == 404
            assert response.headers["cache-control"] == "no-store"


async def test_mounted_operator_settings_keep_the_same_request_boundary(
    removal_database, operator_settings
):
    operator, config_path = operator_settings
    api = create_api_only_app(config_path)
    server = FastAPI()
    server.mount("/oam", api)
    async with (
        api.router.lifespan_context(api),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server), base_url="http://test"
        ) as client,
    ):
        response = await client.get("/oam" + SETTINGS, headers=operator)
        assert _ok(response)["effective"] == BASELINE
        assert response.headers.get("Cache-Control") == "no-store"
        denied = await client.get("/oam" + SETTINGS, headers=removal_database.headers)
        assert denied.status_code == 401
        denied_write = await client.patch(
            "/oam" + SETTINGS,
            headers=removal_database.headers,
            json={"expected_revision": 0, "default_recall_level": "normal"},
        )
        assert denied_write.status_code == 401
        assert _ok(await client.get("/oam" + SETTINGS, headers=operator))["revision"] == 0


class BlockingPlanner(SyntheticIndexModels):
    def __init__(self):
        super().__init__()
        self.started = Event()
        self.release = Event()

    def generate(self, role, **kwargs):
        if role != "planner":
            return super().generate(role, **kwargs)
        self.started.set()
        assert self.release.wait(15), "operator change never released the planned request"
        return ModelResult(
            content='{"queries":["Synthetic learned preferences"]}',
            usage=Usage(input_tokens=20, output_tokens=10, total_tokens=30, coverage="complete"),
        )


def _assert_recall(payload, *, mode, limit, contains_claim=False):
    assert payload["diagnostics"]["recall_level"] == mode
    assert payload["diagnostics"]["context_budget"]["limit"] == limit
    assert payload["context_tokens"] <= limit
    if contains_claim:
        assert QUERY in payload["context"]
    else:
        assert payload["context_tokens"] == 0
        assert payload["items"] == []


async def test_operator_updates_reach_another_api_and_preserve_inflight_recall(
    removal_database, operator_settings
):
    operator, config_path = operator_settings
    models = BlockingPlanner()
    user = removal_database.headers
    recall = {"user_id": USER, "query": QUERY}
    initial_overrides = {
        "default_recall_level": "normal",
        "fast_context_max_tokens": 500,
        "normal_context_max_tokens": 2,
        "deep_context_max_tokens": 1100,
    }
    async with _client(config_path) as writer, _client(config_path, models=models) as reader:
        baseline = _ok(await reader.post("/v1/recall", headers=user, json=recall))
        _assert_recall(baseline, mode="fast", limit=512, contains_claim=True)

        saved = _ok(
            await writer.patch(
                SETTINGS, headers=operator, json={"expected_revision": 0, **initial_overrides}
            )
        )
        assert saved == {
            "revision": 1,
            "baseline": BASELINE,
            "overrides": initial_overrides,
            "effective": BASELINE | initial_overrides,
        }
        stale = await reader.patch(
            SETTINGS,
            headers=operator,
            json={"expected_revision": 0, "normal_context_max_tokens": 9},
        )
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"]["code"] == "MemorySettingsConflict"
        capabilities = _ok(await reader.get("/v1/capabilities"))
        assert capabilities["features"]["operator_memory_settings"] is True
        search = capabilities["limits"]["search"]
        assert search["default_recall_level"] == "normal"
        assert [search[mode]["context_max_tokens"] for mode in ("fast", "normal", "deep")] == [
            500,
            2,
            1100,
        ]
        inherited = _ok(await reader.post("/v1/recall", headers=user, json=recall))
        _assert_recall(inherited, mode="normal", limit=2)
        for options, expected_mode, expected_limit in (
            ({"recall_level": "fast"}, "fast", 500),
            ({"overrides": {"context_max_tokens": 4000}}, "normal", 4000),
        ):
            explicit = _ok(
                await reader.post("/v1/recall", headers=user, json={**recall, **options})
            )
            _assert_recall(explicit, mode=expected_mode, limit=expected_limit, contains_claim=True)

        batch = _ok(
            await reader.post(
                f"/v1/users/{USER}/search-many",
                headers=user,
                json={"queries": [QUERY, "Synthetic learned preferences"]},
            )
        )
        assert batch["status"] == "ok"
        assert len(batch["results"]) == 2
        for row in batch["results"]:
            _assert_recall(row["result"], mode="normal", limit=1)

        planned = asyncio.create_task(
            reader.post(
                f"/v1/users/{USER}/decompose-and-search", headers=user, json={"query": QUERY}
            )
        )
        try:
            assert await asyncio.to_thread(models.started.wait, 10), "planner never started"
            updated = _ok(
                await writer.patch(
                    SETTINGS,
                    headers=operator,
                    json={
                        "expected_revision": 1,
                        "default_recall_level": "deep",
                        "normal_context_max_tokens": None,
                    },
                )
            )
        finally:
            models.release.set()
            planned_response = await planned
        plan_result = _ok(planned_response)
        assert plan_result["status"] == "ok"
        assert plan_result["planner"]["status"] == "used"
        assert plan_result["plan"] == {"queries": [QUERY, "Synthetic learned preferences"]}
        for row in plan_result["results"]:
            _assert_recall(row["result"], mode="normal", limit=1)
        assert updated["revision"] == 2
        assert "normal_context_max_tokens" not in updated["overrides"]
        assert updated["effective"]["normal_context_max_tokens"] == 1000

    async with _client(config_path) as reopened:
        assert _ok(await reopened.get(SETTINGS, headers=operator)) == updated
        after_restart = _ok(await reopened.post("/v1/recall", headers=user, json=recall))
        _assert_recall(after_restart, mode="deep", limit=1100, contains_claim=True)


async def test_personal_retrieval_inherits_and_overrides_only_for_its_owner(
    removal_database, operator_settings
):
    operator, config_path = operator_settings
    user = removal_database.headers
    other = removal_database.other_headers
    path = f"/v1/users/{USER}/retrieval-settings"
    changes = {
        "default_recall_level": "normal",
        "normal.context_max_tokens": 2,
        "normal.entity_semantic_graph": "off",
        "normal_arm_weights.graph": 0.25,
        "query_entity_boost": 0,
        "adjacent_user_context": False,
        "fts_rank_weights": [0.1, 0.3, 0.5, 1],
    }
    patch = {"expected_revision": 0, "overrides": changes}
    planner = BlockingPlanner()
    planner.release.set()
    async with _client(config_path) as writer, _client(config_path, models=planner) as reader:
        initial = _ok(await reader.get(path, headers=user))
        assert initial["revision"] == 0 and initial["overrides"] == {}
        assert initial["baseline"] == initial["effective"]
        assert initial["baseline"]["normal.context_max_tokens"] == 1000
        for headers in (other, removal_database.root_headers):
            assert (await reader.get(path, headers=headers)).status_code == 404
            assert (await writer.patch(path, headers=headers, json=patch)).status_code == 404
        for invalid in (
            {"max_queries": 99},
            {"index_generation_token_budget": 1},
            {"normal": {"max_results": 5}},
            {"normal.fused_candidates": 1},
            {"fast.context_max_tokens": True},
            {"query_entity_boost": 1.5},
            {"fts_rank_weights": [0.1]},
        ):
            response = await writer.patch(path, headers=user, json={**patch, "overrides": invalid})
            assert response.status_code == 422, response.text
        overflow = await writer.patch(
            path,
            headers={**user, "Content-Type": "application/json"},
            content='{"expected_revision":0,"overrides":{"normal_arm_weights.graph":1e400}}',
        )
        assert overflow.status_code == 422
        saved = _ok(await writer.patch(path, headers=user, json=patch))
        assert saved["revision"] == 1 and saved["overrides"] == changes
        assert saved["effective"] == initial["baseline"] | changes
        assert (await reader.patch(path, headers=user, json=patch)).status_code == 409
        assert _ok(await reader.get(path, headers=user)) == saved
        assert (
            _ok(await reader.get("/v1/capabilities"))["limits"]["search"]["default_recall_level"]
            == "fast"
        )

        async def recall(headers, owner, **options):
            return _ok(
                await reader.post(
                    "/v1/recall",
                    headers=headers,
                    json={"user_id": owner, "query": QUERY, **options},
                )
            )

        personal = await recall(user, USER)
        _assert_recall(personal, mode="normal", limit=2)
        assert personal["diagnostics"]["search_config"]["entity_semantic_graph"] == "off"
        assert personal["diagnostics"]["local_context"]["query_entity_boost"] == 0
        independent = await recall(other, "other")
        assert independent["diagnostics"]["recall_level"] == "fast"
        assert independent["diagnostics"]["context_budget"]["limit"] == 512
        assert (
            "other-synthetic-chat" in independent["context"] and QUERY not in independent["context"]
        )
        _assert_recall(
            await recall(user, USER, overrides={"context_max_tokens": 600}),
            mode="normal",
            limit=600,
            contains_claim=True,
        )
        batch = _ok(
            await reader.post(
                f"/v1/users/{USER}/search-many", headers=user, json={"queries": [QUERY, "Other"]}
            )
        )
        planned = _ok(
            await reader.post(
                f"/v1/users/{USER}/decompose-and-search", headers=user, json={"query": QUERY}
            )
        )
        assert planned["planner"]["status"] == "used"
        assert len(batch["results"]) == len(planned["results"]) == 2
        for row in batch["results"] + planned["results"]:
            _assert_recall(row["result"], mode="normal", limit=1)
        _ok(
            await writer.patch(
                SETTINGS,
                headers=operator,
                json={
                    "expected_revision": 0,
                    "normal_context_max_tokens": 800,
                    "fast_context_max_tokens": 700,
                },
            )
        )
        _assert_recall(
            await recall(user, USER, recall_level="fast"),
            mode="fast",
            limit=700,
            contains_claim=True,
        )
        changed = _ok(await reader.get(path, headers=user))
        assert changed["baseline"]["normal.context_max_tokens"] == 800
        assert changed["effective"]["normal.context_max_tokens"] == 2
        reset = _ok(
            await writer.patch(
                path,
                headers=user,
                json={
                    "expected_revision": 1,
                    "overrides": {"normal.context_max_tokens": None},
                },
            )
        )
        assert "normal.context_max_tokens" not in reset["overrides"]
        _assert_recall(await recall(user, USER), mode="normal", limit=800, contains_claim=True)


async def test_read_only_user_cannot_change_collection_settings(
    removal_database, operator_settings
):
    with psycopg.connect(removal_database.dsn) as connection:
        connection.execute(
            "UPDATE grants SET capabilities=ARRAY['memory:read'] WHERE tenant_id=%s AND user_id=%s",
            (removal_database.tenant, USER),
        )
    path = f"/v1/users/{USER}/retrieval-settings"
    async with _client(operator_settings[1]) as client:
        response = await client.patch(
            path,
            headers=removal_database.headers,
            json={"expected_revision": 0, "overrides": {"normal.max_results": 1}},
        )
        assert response.status_code == 404
        assert _ok(await client.get(path, headers=removal_database.headers))["overrides"] == {}


async def test_changed_server_candidate_limits_preserve_saved_preferences_and_recall(
    removal_database, operator_settings
):
    _, config_path = operator_settings
    user = removal_database.headers
    path = f"/v1/users/{USER}/retrieval-settings"
    saved = {"fast.max_results": 120, "normal.rerank_candidates": 100}
    async with _client(config_path) as client:
        _ok(
            await client.patch(
                path, headers=user, json={"expected_revision": 0, "overrides": saved}
            )
        )

    original = config_path.read_text()
    config_path.write_text(
        original.replace(
            "fast: {context_max_tokens: 512}",
            "fast: {context_max_tokens: 512, fused_candidates: 100}",
        ).replace(
            "normal: {context_max_tokens: 1000}",
            "normal: {context_max_tokens: 1000, fused_candidates: 80, max_results: 80}",
        )
    )
    async with _client(config_path) as client:
        for mode, key, limit in (
            ("deep", "context_max_tokens", 1500),
            ("fast", "max_results", 100),
            ("normal", "rerank_candidates", 80),
        ):
            result = _ok(
                await client.post(
                    "/v1/recall",
                    headers=user,
                    json={"user_id": USER, "query": QUERY, "recall_level": mode},
                )
            )
            assert result["diagnostics"]["search_config"][key] == limit
            assert QUERY in result["context"]
        settings = _ok(await client.get(path, headers=user))
        assert settings["overrides"] == saved
        assert settings["effective"]["fast.max_results"] == 100
        assert settings["effective"]["normal.rerank_candidates"] == 80
        invalid = await client.patch(
            path,
            headers=user,
            json={
                "expected_revision": 1,
                "overrides": {"fast.max_results": 101},
            },
        )
        assert invalid.status_code == 422
        _ok(
            await client.patch(
                path,
                headers=user,
                json={
                    "expected_revision": 1,
                    "overrides": {"normal.rerank_candidates": None},
                },
            )
        )
    config_path.write_text(original)
    async with _client(config_path) as client:
        restored = _ok(await client.get(path, headers=user))
        assert restored["effective"]["fast.max_results"] == 120
        assert restored["overrides"] == {"fast.max_results": 120}


async def test_collection_patch_authenticates_and_bounds_json_before_saving(
    removal_database, operator_settings
):
    _, config_path = operator_settings
    config_path.write_text(config_path.read_text() + "api:\n  max_request_bytes: 128\n")
    path = f"/v1/users/{USER}/retrieval-settings"
    body = b'{"expected_revision":0,"overrides":{"default_recall_level":"normal"}}'.ljust(128)
    headers = {**removal_database.headers, "Content-Type": "application/json"}

    async def oversized():
        yield body
        yield b" "

    async with _client(config_path) as client:
        invalid = await client.patch(
            path, headers={**headers, "Authorization": "Bearer invalid"}, content=b"{"
        )
        declared = await client.patch(path, headers=headers, content=body + b" ")
        streamed = await client.patch(path, headers=headers, content=oversized())
        assert [r.status_code for r in (invalid, declared, streamed)] == [401, 413, 413]
        assert _ok(await client.get(path, headers=headers))["revision"] == 0
        saved = _ok(await client.patch(path, headers=headers, content=body))
        assert saved["effective"]["default_recall_level"] == "normal"
        spec = _ok(await client.get("/openapi.json"))
        route = spec["paths"]["/v1/users/{user_id}/retrieval-settings"]["patch"]
        schema = route["requestBody"]["content"]["application/json"]["schema"]
        assert schema["$ref"] == "#/components/schemas/RetrievalSettingsPatch"
        assert "overrides" in spec["components"]["schemas"]["RetrievalSettingsPatch"]["required"]


async def test_collection_overrides_reset_and_reach_recall(removal_database, operator_settings):
    operator, config_path = operator_settings
    path = f"/v1/users/{USER}/retrieval-settings"
    user = removal_database.headers
    saved = {
        "fast.fused_candidates": 64,
        "fast.max_results": 60,
        "fast.personal_evidence_candidates": 3,
        "fast.context_max_tokens": 700,
    }
    async with _client(config_path) as client:
        baseline = _ok(await client.get(path, headers=user))
        assert baseline["effective"]["fast.max_results"] == 88
        body = {"expected_revision": 0, "overrides": saved}
        for denied in (removal_database.other_headers, removal_database.root_headers):
            assert (await client.get(path, headers=denied)).status_code == 404
            assert (await client.patch(path, headers=denied, json=body)).status_code == 404
        for bad in ({"fast.fused_candidates": 64}, {"fast.max_results": True}, {"max_queries": 1}):
            rejected = await client.patch(path, headers=user, json={**body, "overrides": bad})
            assert rejected.status_code == 422, rejected.text
        assert _ok(await client.get(path, headers=user)) == baseline
        assert _ok(await client.patch(path, headers=user, json=body))["overrides"] == saved
        assert (await client.patch(path, headers=user, json=body)).status_code == 409
        reset = _ok(
            await client.patch(
                path,
                headers=user,
                json={"expected_revision": 1, "overrides": {"fast.max_results": None}},
            )
        )
        assert "fast.max_results" not in reset["overrides"]
        assert reset["effective"]["fast.max_results"] == 64
        assert reset["effective"]["fast.personal_evidence_candidates"] == 3
        _ok(
            await client.patch(
                SETTINGS,
                headers=operator,
                json={"expected_revision": 0, "fast_context_max_tokens": 500},
            )
        )

    async with _client(config_path) as client:
        restored = _ok(await client.get(path, headers=user))
        assert restored["baseline"]["fast.context_max_tokens"] == 500
        assert restored["effective"]["fast.context_max_tokens"] == 700
        for overrides, limit, candidates in [
            ({}, 700, 3),
            ({"context_max_tokens": 600, "personal_evidence_candidates": 0}, 600, 0),
        ]:
            response = _ok(
                await client.post(
                    "/v1/recall",
                    headers=user,
                    json={"user_id": USER, "query": QUERY, "overrides": overrides},
                )
            )
            _assert_recall(response, mode="fast", limit=limit, contains_claim=True)
            trace = _ok(
                await client.get(
                    f"/v1/users/{USER}/debug/traces/{response['trace_id']}", headers=user
                )
            )
            diagnostic = trace["decisions"]["diagnostics"]
            assert diagnostic["search_config"]["max_results"] == 64
            assert diagnostic["search_config"]["personal_evidence_candidates"] == candidates
            assert ("personal_evidence" in diagnostic["timing_ms"]) == bool(candidates)
        assert _ok(await client.get(path, headers=user)) == restored


async def test_profile_defaults_apply_to_reads_policies_and_worker(
    core_database, operator_settings
):
    from psycopg.conninfo import make_conninfo
    from psycopg_pool import ConnectionPool

    from oam.config import load_config
    from oam.profiles.scheduling import run_profile_schedule_tick
    from oam.workers.index_source import process_one

    dsn, _, admin = core_database
    operator, path = operator_settings
    config = load_config(path).config
    queue = make_conninfo(dsn, options="-c role=oam_queue")
    content = make_conninfo(dsn, options="-c role=oam_content")
    base = "/v1/users/demo"
    async with _client(path) as client:
        created = await client.post("/v1/users", headers=admin, json={"user_id": "demo"})
        user = {"Authorization": f"Bearer {created.json()['secret']}"}

        async def edit(revision, **values):
            return await client.patch(
                SETTINGS, headers=operator, json={"expected_revision": revision, **values}
            )

        initial = _ok(await client.get(SETTINGS, headers=operator))
        assert initial["baseline"]["profile_max_input_tokens"] == 1_000_000
        assert initial["baseline"]["profile_evidence_packing"] == "compact"
        invalid_packing = await edit(0, profile_evidence_packing="compact_refill")
        assert invalid_packing.status_code == 422 and "compact_refill" not in invalid_packing.text
        for invalid in [
            {"profile_max_input_tokens": True},
            {"profile_max_output_tokens": 1023},
            {"profile_attempt_timeout_seconds": 2147483.648},
            {"profile_refresh_cron": "bad"},
            {"profile_schedule_batch_size": 1001},
            {"profile_refresh_cron": "0 3 * * *", "profile_refresh_after_consolidation": True},
        ]:
            assert (await edit(0, **invalid)).status_code == 422
        result = _ok(await edit(0, profile_enabled=False))
        assert not result["effective"]["profile_enabled"]
        assert not _ok(await client.get("/v1/capabilities"))["features"]["profiles"]
        assert (await client.get(base + "/profile", headers=user)).status_code == 503
        assert (await edit(0, profile_enabled=True)).status_code == 409
        _ok(
            await edit(
                1,
                profile_enabled=None,
                profile_max_response_tokens=12,
                profile_max_input_tokens=900000,
                profile_schedule_poll_seconds=45,
                profile_attempt_timeout_seconds=2147483.647,
                profile_refresh_mode="full",
                profile_evidence_packing="standard",
                profile_min_refresh_interval_seconds=0,
            )
        )
        for suffix in ["/profile", "/profiles/user"]:
            assert (
                await client.get(base + suffix + "?max_tokens=13", headers=user)
            ).status_code == 422
            _ok(await client.get(base + suffix + "?max_tokens=12", headers=user))
        policy = _ok(await client.get(base + "/profile/policy", headers=user))
        assert policy["policy"]["mode"] == "full"
        assert policy["policy"]["evidence_packing"] == "standard"
        caps = _ok(await client.get("/v1/capabilities"))
        assert caps["limits"]["profile"]["evidence_packing"] == "standard"
        child = base + "/profiles/user/policy"
        saved = _ok(await client.patch(child, headers=user, json={"evidence_packing": "compact"}))
        assert saved["baseline"]["evidence_packing"] == "standard"
        assert saved["policy"]["evidence_packing"] == "compact"
        assert policy["policy"]["min_refresh_interval_seconds"] == 0
        submitted = await client.post(
            base + "/profile-data",
            headers={**user, "Idempotency-Key": "sample"},
            json={
                "profile_data_id": "basic",
                "subtype": "basic-profile/v1",
                "content": {"date_of_birth": "1990-05-10"},
            },
        )
        assert submitted.status_code == 202
        assert process_one(config, queue, content, models=object(), worker_id="input")
        with ConnectionPool(queue) as q, ConnectionPool(content) as pool:
            intervals: list[int] = []
            assert (
                run_profile_schedule_tick(config, q, pool, on_poll_interval=intervals.append) == 1
            )
            assert intervals == [45]
        _ok(await client.patch(child, headers=user, json={"evidence_packing": None}))
        op = _ok(await client.get(base + "/profile", headers=user))["refresh_operation"]
        state = _ok(await client.get(base + "/operations/" + op["operation_id"], headers=user))[
            "stage_state"
        ]
        assert state["mode"] == "full"
        assert state["profile_settings"]["evidence_packing"] == "standard"
        assert state["evidence_packing"] == "compact"
        # Reset the server to Compact too. The queued selection is already Compact.
        _ok(await edit(2, profile_evidence_packing=None))
        repeated = await client.post(base + "/profile/refresh", headers=user, json={"mode": "full"})
        assert repeated.status_code == 202
        assert repeated.json()["operation_id"] == op["operation_id"]
        _ok(await edit(3, profile_max_input_tokens=None, profile_max_response_tokens=None))
        assert process_one(config, queue, content, models=object(), worker_id="profile")
    async with _client(path) as client:
        view = _ok(await client.get(base + "/profile", headers=user))
        assert "1990-05-10" in view["content"]
        assert view["freshness"] == "dirty"
        _ok(
            await client.patch(
                SETTINGS,
                headers=operator,
                json={
                    "expected_revision": 4,
                    "profile_max_input_tokens": 900000,
                },
            )
        )
        assert _ok(await client.get(base + "/profile", headers=user))["freshness"] == "current"


async def test_personal_packing_survives_incremental_retry_without_exposing_private_yaml(
    core_database, operator_settings
):
    _, _, admin = core_database
    operator, path = operator_settings
    path.write_text(path.read_text() + "profile: {evidence_packing: compact_refill}\n")
    base = "/v1/users/demo"
    async with _client(path) as client:
        created = await client.post("/v1/users", headers=admin, json={"user_id": "demo"})
        user = {"Authorization": f"Bearer {created.json()['secret']}"}
        settings = _ok(await client.get(SETTINGS, headers=operator))
        assert "profile_evidence_packing" not in settings["baseline"]
        assert "profile_evidence_packing" not in settings["effective"]
        for policy in ("/profile/policy", "/profiles/user/policy"):
            response = await client.get(base + policy, headers=user)
            assert response.status_code == 200 and "compact_refill" not in response.text
        uri = base + "/profile/policy"
        _ok(await client.patch(uri, headers=user, json={"evidence_packing": "compact"}))
        receipt = await client.post(base + "/profile/refresh", headers=user, json={})
        assert receipt.status_code == 202
        op = base + "/operations/" + receipt.json()["operation_id"]
        _ok(await client.post(op + "/cancel", headers=user))
        _ok(await client.patch(uri, headers=user, json={"evidence_packing": None}))
        retry = await client.post(op + "/retry", headers={**user, "Idempotency-Key": "retry"})
        assert retry.status_code == 201 and "compact_refill" not in retry.text
        assert retry.json()["stage_state"]["evidence_packing"] == "compact"
