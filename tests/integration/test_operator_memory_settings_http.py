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
async def _client(config_path, *, models=None):
    app = create_api_only_app(config_path)
    app.state.runtime.models = models if models is not None else SyntheticIndexModels()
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
