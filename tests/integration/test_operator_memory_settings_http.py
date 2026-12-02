"""Deployment-wide retrieval defaults through the public HTTP API."""

import asyncio
from contextlib import asynccontextmanager
from secrets import token_hex
from threading import Event

import httpx
import pytest
from api_test_app import create_api_only_app
from fastapi import FastAPI
from test_auth_modes_http import fresh_rootless_database as fresh_rootless_database
from test_auth_modes_http import isolated_auth_database as isolated_auth_database
from test_core_http import ROOT, SyntheticIndexModels
from test_core_http import core_database as core_database
from test_memory_removal import SURVIVING_MEMORY, USER
from test_memory_removal import removal_database as removal_database

from oam.db.migrations import migrate_from_environment
from oam.models.runtime import ModelResult, Usage

pytestmark = pytest.mark.integration
SETTINGS = "/v1/operator/memory-settings"
QUERY = f"Synthetic claim {SURVIVING_MEMORY}"
BASELINE = {
    "default_recall_level": "fast",
    "fast_context_max_tokens": 512,
    "normal_context_max_tokens": 1000,
    "deep_context_max_tokens": 1500,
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


@pytest.mark.parametrize("mode", ["dev", "trusted"])
async def test_rootless_operator_settings_require_their_own_credential(
    fresh_rootless_database, operator_settings, monkeypatch, mode
):
    operator, config_path = operator_settings
    config_path.write_text(config_path.read_text() + f"auth:\n  mode: {mode}\n", encoding="utf-8")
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
        assert _ok(await client.get(memories, headers=identity))["items"] == []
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
            {"api_key": "invalid field"},
        ):
            response = await client.patch(
                SETTINGS, headers=operator, json={"expected_revision": 0, **invalid}
            )
            assert response.status_code == 422, response.text
        assert _ok(await client.get(SETTINGS, headers=operator)) == initial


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
            "effective": initial_overrides,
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
