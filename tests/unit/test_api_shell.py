import json
import shutil
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from bs4 import BeautifulSoup

from oam.api.app import create_app
from oam.operations.repository import OperationRecord
from oam.operations.state import OperationStatus
from oam.retrieval.service import RecallUnavailable

REPOSITORY_ROOT = Path(__file__).parents[2]


@pytest.mark.parametrize("invalid", [False, True])
async def test_recall_preset_overrides_are_validated_before_runtime_dispatch(invalid):
    from test_query_time_recall import CONFIG, DatedService, EmbeddingOnly

    calls = []

    class Runtime:
        def search(self, actor, user_id, request):
            calls.append(request)
            return DatedService(CONFIG, None, EmbeddingOnly(), generation_id="generation").search(
                object(), request
            )

    app = create_app(REPOSITORY_ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/v1/recall",
            headers={"Authorization": "Bearer synthetic"},
            json={
                "user_id": "alice",
                "query": "Apple harvest",
                "recall_level": "fast",
                "overrides": {"temporal_nodes": 0 if invalid else 300},
            },
        )

    assert response.status_code == (422 if invalid else 200)
    assert len(calls) == (0 if invalid else 1)
    if not invalid:
        body = response.json()
        assert body["diagnostics"]["search_config"]["temporal_nodes"] == 300
        assert body["diagnostics"]["search_config"]["max_results"] == 88
        assert body["context"]


@pytest.fixture
def unbound_config(tmp_path):
    config = tmp_path / "unbound.yaml"
    config.write_text(
        "models:\n  embedding: null\n  reasoning_effort:\n"
        + "".join(
            f"    {role}: null\n" for role in ("abstract", "extraction", "insights", "profile")
        )
    )
    return config


@pytest.fixture
async def client(unbound_config):
    transport = httpx.ASGITransport(app=create_app(unbound_config))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as value:
        yield value


async def test_liveness_only_claims_process_health(client) -> None:
    response = await client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "alive", "contract_version": "0.0.1"}
    assert response.headers["oam-contract-version"] == "0.0.1"
    assert response.headers["x-request-id"]


async def test_inspector_serves_a_same_origin_script_under_its_csp(client) -> None:
    page = await client.get("/ui/")
    user_page = await client.get("/ui/dsh?view=memories")
    assert page.status_code == 200
    assert user_page.status_code == 200
    assert user_page.headers["content-security-policy"] == page.headers["content-security-policy"]
    assert "no-store" in user_page.headers["cache-control"]
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert "no-store" in page.headers["cache-control"]
    scripts = BeautifulSoup(page.text, "html.parser").select("script[defer]")
    urls = [str(script["src"]) for script in scripts]
    paths = [urlsplit(url).path for url in urls]
    assert paths.index("/ui/locales.js") < paths.index("/ui/app.js")
    for url in urls:
        assert url.startswith("/ui/")
        script = await client.get(url)
        assert script.status_code == 200
        assert script.headers["content-type"].startswith("text/javascript")


async def test_inspector_identifies_shared_mode_before_capability_discovery(unbound_config):
    app = create_app(unbound_config)
    app.state.auth_mode = "shared_key"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path in ("/ui/", "/ui/dsh"):
            page = await client.get(path)
            assert BeautifulSoup(page.text, "html.parser").select_one(
                'html[data-auth-mode="shared_key"]'
            )


async def test_inspector_replaces_cached_assets_after_an_in_place_update(
    client, tmp_path, monkeypatch
) -> None:
    web = shutil.copytree(REPOSITORY_ROOT / "src/oam/web", tmp_path / "web")
    monkeypatch.setattr("oam.api.app.files", lambda package: web)

    async def assets():
        page = await client.get("/ui/")
        tags = BeautifulSoup(page.text, "html.parser").select('script[src], link[rel="stylesheet"]')
        urls = [str(tag.get("src") or tag["href"]) for tag in tags]
        return {urlsplit(url).path: url for url in urls}

    changed = ("/ui/app.js", "/ui/locales.js", "/ui/styles.css")
    before = await assets()
    for path in changed:
        web.joinpath(Path(path).name).write_text("/* updated */")
    after = await assets()
    for path in changed:
        assert after[path] not in (path, before[path])
        assert (await client.get(after[path])).text == "/* updated */"


async def test_inspector_serves_its_logo_and_uses_it_as_the_favicon(client) -> None:
    page = await client.get("/ui/")
    logo = await client.get("/ui/oam-logo.svg")

    assert page.status_code == 200
    assert '<link rel="icon" type="image/svg+xml" href="/ui/oam-logo.svg">' in page.text
    assert '<img class="brand-logo" src="/ui/oam-logo.svg"' in page.text
    assert logo.status_code == 200
    assert logo.headers["content-type"].startswith("image/svg+xml")
    assert "<svg" in logo.text and 'viewBox="0 0 64 64"' in logo.text
    assert "Open Agent Memory" in logo.text


async def test_inspector_sidebar_displays_the_installed_product_version(client) -> None:
    page = await client.get("/ui/")

    assert page.status_code == 200
    sidebar = page.text.split('<nav class="tabs"', 1)[1].split("</nav>", 1)[0]
    assert f"v{version('open-agent-memory')}</p>" in sidebar


@pytest.mark.parametrize("enable_features", [False, True], ids=["disabled", "enabled"])
async def test_readiness_fails_when_required_model_roles_are_unbound(
    tmp_path, enable_features
) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "index:\n  insights_enabled: " + str(enable_features).lower() + "\n"
        "profile:\n  enabled: " + str(enable_features).lower() + "\n"
        "models:\n  embedding: null\n  reasoning_effort:\n"
        + "".join(
            f"    {role}: null\n" for role in ("abstract", "extraction", "insights", "profile")
        )
    )
    transport = httpx.ASGITransport(app=create_app(config_path))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["missing_required_roles"] == [
        "abstract",
        "embedding",
        "extraction",
    ] + (["insights", "profile"] if enable_features else [])


async def test_binding_names_alone_cannot_make_the_foundation_ready(tmp_path) -> None:
    config = tmp_path / "oam.yaml"
    config.write_text(
        "models:\n  reasoning_effort:\n"
        + "".join(
            f"    {role}: none\n"
            for role in (
                "extraction",
                "insights",
                "abstract",
                "profile",
            )
        )
        + "  vlm:\n    protocol: openai_chat\n"
        "    model: synthetic\n    model_env: null\n"
        "    endpoint_env: UNSET_SYNTHETIC_ENDPOINT\n    api_key_env: null\n"
        "    capabilities: [text, vision]\n"
        "  embedding:\n    protocol: openai_compatible\n"
        "    model: synthetic\n    model_env: null\n"
        "    endpoint_env: UNSET_SYNTHETIC_ENDPOINT\n    api_key_env: null\n"
        "    capabilities: [embeddings]\n",
        encoding="utf-8",
    )
    transport = httpx.ASGITransport(app=create_app(config))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["ready"] is False
    assert response.json()["missing_required_roles"] == []


@pytest.mark.parametrize(
    ("config_text", "route", "payload", "expected_status"),
    [
        (
            "resource:\n  max_bytes: 4\n",
            "resources",
            {
                "resource_id": "report",
                "media_type": "text/html",
                "filename": "report.html",
                "byte_length": 5,
                "sha256": "a" * 64,
            },
            422,
        ),
        (
            "ingest:\n  max_bytes: 4\n",
            "evidence",
            {
                "source_id": "source",
                "messages": [
                    {
                        "message_id": "m",
                        "role": "user",
                        "content": "12345",
                        "event_time": "2026-09-21T00:00:00Z",
                    }
                ],
            },
            422,
        ),
        ("search:\n  max_queries: 1\n", "search-many", {"queries": ["one", "two"]}, 422),
        ("search:\n  max_queries: 5\n", "search-many", {"queries": ["q"] * 5}, 200),
        (
            "search:\n  normal:\n    context_max_tokens: 16\n",
            "search",
            {
                "query": "q",
                "max_tokens": 33,
            },
            422,
        ),
        (
            "search:\n  normal:\n    context_max_tokens: 16\n",
            "decompose-and-search",
            {
                "query": "q",
                "include": {"chunks": {"max_tokens": 33}},
            },
            422,
        ),
    ],
)
async def test_http_admission_uses_selected_config_limits(
    tmp_path, config_text, route, payload, expected_status
) -> None:
    class AuthenticatedRuntime:
        def authenticate(self, secret):
            pass

        def search_many(self, actor, user_id, body):
            return {"queries": body.queries}

        def search(self, actor, user_id, body):
            return {"chunks": body.include.chunks}

        def decompose_and_search(self, actor, user_id, body):
            return {"chunks": body.include.chunks}

    config = tmp_path / "oam.yaml"
    config.write_text(config_text, encoding="utf-8")
    transport = httpx.ASGITransport(app=create_app(config, runtime=AuthenticatedRuntime()))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        if route == "evidence":
            payload = {
                "user_id": "scope",
                "input_type": "interaction",
                "messages": [
                    {key: value for key, value in message.items() if key != "message_id"}
                    | {"learning_eligible": True}
                    for message in payload["messages"]
                ],
            }
        elif route == "resources":
            payload = {
                "input_type": "document",
                "document_id": "report",
                "update_mode": "replace",
                "text": "12345",
            }
        elif route == "search":
            payload = {"user_id": "scope", **payload}
        path = (
            "/v1/retain"
            if route == "evidence"
            else (
                "/v1/users/scope/resources"
                if route == "resources"
                else ("/v1/recall" if route == "search" else f"/v1/users/scope/{route}")
            )
        )
        response = await client.post(
            path,
            json=payload,
            headers={"Authorization": "Bearer synthetic-key", "Idempotency-Key": "limit-test"},
        )
    assert response.status_code == expected_status


async def test_openapi_search_contracts_exclude_profile_selection(client) -> None:
    schemas = (await client.get("/openapi.json")).json()["components"]["schemas"]
    assert schemas["RecallLevel"]["enum"] == ["fast", "normal", "deep"]
    for name in ("RecallRequest", "SearchRequest", "SearchManyRequest"):
        assert schemas[name]["properties"]["recall_level"]["default"] == "fast"
        assert "include_profile" not in schemas[name]["properties"]
        assert "max_context_tokens" not in schemas[name]["properties"]
        assert "max_tokens" not in schemas[name]["properties"]
        assert schemas[name]["additionalProperties"] is False
    assert schemas["SearchIncludeOptions"]["properties"]["chunks"] == {
        "default": True,
        "title": "Chunks",
        "type": "boolean",
    }
    assert "RecalledChunkOptions" not in schemas


@pytest.mark.parametrize(
    "configured,explicit,expected,budget",
    [
        (None, None, "fast", 8000),
        ("deep", None, "deep", 16000),
        ("normal", "fast", "fast", 8000),
        ("fast", "normal", "normal", 12000),
    ],
)
@pytest.mark.parametrize(
    "path,payload",
    [
        ("/v1/recall", {"user_id": "scope", "query": "Apple harvest"}),
        ("/v1/users/scope/search-many", {"queries": ["Apple harvest"]}),
        ("/v1/users/scope/decompose-and-search", {"query": "Apple harvest"}),
    ],
)
async def test_http_resolves_default_recall_level(
    tmp_path, path, payload, configured, explicit, expected, budget
):
    from oam.config import load_config

    config_path = tmp_path / "default-mode.yaml"
    config_path.write_text(
        "{}\n" if configured is None else f"search:\n  default_recall_level: {configured}\n"
    )
    config = load_config(config_path).config

    class Runtime:
        def search(self, actor, user_id, request):
            return {"mode": request.recall_level.value, "budget": request.context_limit(config)}

        search_many = search
        decompose_and_search = search

    app = create_app(config_path, runtime=Runtime())
    if explicit is not None:
        payload = {**payload, "recall_level": explicit}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        response = await http.post(
            path, json=payload, headers={"Authorization": "Bearer synthetic"}
        )

    assert response.status_code == 200
    assert response.json() == {"mode": expected, "budget": budget}


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/v1/recall", {"user_id": "scope", "query": "q"}),
        ("/v1/users/scope/search-many", {"queries": ["q"]}),
        ("/v1/users/scope/decompose-and-search", {"query": "q"}),
    ],
)
@pytest.mark.parametrize("level", ["mid"])
async def test_http_rejects_removed_modes_before_retrieval(tmp_path, path, payload, level) -> None:
    class AdmissionRuntime:
        def authenticate(self, secret):
            pass

        def search(self, actor, user_id, body):
            return {}

        def search_many(self, actor, user_id, body):
            return {}

        def decompose_and_search(self, actor, user_id, body):
            return {}

    config = tmp_path / "oam.yaml"
    config.write_text("{}\n")
    transport = httpx.ASGITransport(app=create_app(config, runtime=AdmissionRuntime()))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            path,
            json={**payload, "recall_level": level},
            headers={"Authorization": "Bearer synthetic-key"},
        )

    assert response.status_code == 422
    assert any(
        error["loc"] == ["body", "recall_level"] and error["type"] == "enum"
        for error in response.json()["detail"]
    )


async def test_capabilities_publish_limits_without_secrets(client) -> None:
    response = await client.get("/v1/capabilities")

    assert response.status_code == 200
    payload = response.json()
    assert payload["contract_version"] == "0.0.1"
    assert payload["limits"]["resource"]["max_bytes"] == 100 * 1024 * 1024
    assert payload["limits"]["chunk"]["ingestion"]["max_estimated_tokens"] == 4096
    assert "recall" not in payload["limits"]["chunk"]
    assert "context" not in payload["limits"]
    search = payload["limits"]["search"]
    assert search["partial_match_gate"] == "user_fact_exchange"
    assert search["causal_graph"] is False
    assert search["fact_source_bodies"] == "required"
    for mode, budget, candidates, graph in (
        ("fast", 8000, 64, "off"),
        ("normal", 12000, 96, "corroborated"),
        ("deep", 16000, 96, "corroborated"),
    ):
        assert {"causal_graph", "fact_source_bodies"}.isdisjoint(search[mode])
        assert search[mode]["context_max_tokens"] == budget
        assert search[mode]["channel_candidates"] == candidates
        assert search[mode]["entity_semantic_graph"] == graph
        assert payload["features"][f"{mode}_recall"] is True
    assert payload["features"]["source_lifecycle"] is True
    assert payload["features"]["recorded_debug"] is True
    assert payload["features"]["portable_export"] is True
    assert payload["features"]["profiles"] is False
    assert payload["export_format_versions"] == [1]
    assert payload["limits"]["model"]["attempt_timeout_seconds"] == 600
    assert payload["limits"]["user"]["max_chats"] == 1000
    assert payload["features"]["python_sdk"] is False
    assert payload["features"]["batch_recall"] is True
    assert payload["features"]["planner"] is False
    assert payload.pop("auth_mode") == "api_key"
    assert payload["models"] == {"vlm": None, "embedding": None}
    assert "api_key" not in json.dumps(payload).lower()


async def test_capabilities_publish_configured_model_names_without_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("VLM_MODEL", "gpt-5.6-luna")
    monkeypatch.setenv("VLM_BASE_URL", "https://vlm.example/v1")
    monkeypatch.setenv("VLM_API_KEY", "vlm-secret")
    monkeypatch.setenv("OAM_EMBEDDING_MODEL", "google/embeddinggemma-2")
    monkeypatch.setenv("OAM_EMBEDDING_URL", "https://embed.example/v1")
    monkeypatch.setenv("OAM_EMBEDDING_KEY", "embedding-secret")
    config = tmp_path / "oam.yaml"
    config.write_text("{}\n")
    app = create_app(config)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/v1/capabilities")

    assert response.status_code == 200
    payload = response.json()
    assert payload["models"] == {
        "vlm": {"model": "gpt-5.6-luna", "protocol": "openai_chat"},
        "embedding": {
            "model": "google/embeddinggemma-2",
            "protocol": "openai_compatible",
            "modalities": ["text"],
        },
    }
    body = json.dumps(payload)
    for private in (
        "vlm-secret",
        "embedding-secret",
        "vlm.example",
        "embed.example",
        "VLM_MODEL",
        "OAM_EMBEDDING_MODEL",
    ):
        assert private not in body


async def test_text_retrieval_route_survives_profile_and_recipe_changes(tmp_path, monkeypatch):
    from oam.indexing import identity

    monkeypatch.setenv("VLM_MODEL", "text-model")
    monkeypatch.setenv("VLM_BASE_URL", "https://vlm.example/v1")
    monkeypatch.setenv("VLM_API_KEY", "vlm-secret")
    monkeypatch.setenv("OAM_EMBEDDING_MODEL", "embedding-model")
    monkeypatch.setenv("OAM_EMBEDDING_URL", "https://embed.example/v1/")
    monkeypatch.setenv("OAM_EMBEDDING_KEY", "embedding-secret")
    monkeypatch.setenv("RANK_URL", "https://rank.example/v1")
    monkeypatch.setenv("DECISION_MODEL", "page-judge")
    monkeypatch.setenv("DECISION_BASE_URL", "https://decision.example/v1")
    monkeypatch.setenv("DECISION_API_KEY", "decision-secret")
    config = tmp_path / "oam.yaml"

    async def capabilities(packing, *, page_ranking=True, page_embeddings=True):
        capabilities = "embeddings, image_embeddings" if page_embeddings else "embeddings"
        config.write_text(
            "auth: {mode: standalone}\n"
            f"profile: {{evidence_packing: {packing}}}\n"
            f"resource: {{page_decision_enabled: {page_ranking}}}\n"
            "models:\n"
            f"  embedding: {{capabilities: [{capabilities}]}}\n"
            "  decision: {enabled: true}\n"
            "  reranker: {protocol: openai_compatible, model: test, endpoint_env: RANK_URL}\n"
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(config)), base_url="http://test"
        ) as client:
            response = await client.get("/v1/capabilities")
        assert response.status_code == 200
        assert ".example" not in response.text and "-secret" not in response.text
        return response.json()

    original = await capabilities("standard")
    route = original["text_retrieval_route_sha256"]
    assert len(route) == 64
    monkeypatch.setattr(identity, "INDEX_RECIPE", "updated-recipe")
    monkeypatch.setenv("OAM_EMBEDDING_URL", "https://embed.example/v1")
    monkeypatch.setenv("OAM_EMBEDDING_KEY", "rotated-secret")
    upgraded = await capabilities("compact")
    assert upgraded["config_sha256"] != original["config_sha256"]
    assert upgraded["index_generation_id"] != original["index_generation_id"]
    assert upgraded["text_retrieval_route_sha256"] == route

    for variable in ("OAM_EMBEDDING_URL", "RANK_URL", "DECISION_BASE_URL"):
        with monkeypatch.context() as changed:
            changed.setenv(variable, "https://different.example/v1")
            moved = await capabilities("compact")
            assert moved["text_retrieval_route_sha256"] != route

    # Normal recall can rank short Markdown notes even when the API defaults to Fast.
    disabled = await capabilities("compact", page_ranking=False)
    text_only = await capabilities("compact", page_embeddings=False)
    assert disabled["text_retrieval_route_sha256"] == text_only["text_retrieval_route_sha256"]
    assert disabled["text_retrieval_route_sha256"] != route
    monkeypatch.delenv("DECISION_MODEL")
    inactive = await capabilities("compact")
    assert inactive["text_retrieval_route_sha256"] == disabled["text_retrieval_route_sha256"]


async def test_capabilities_publish_embedding_modalities(tmp_path, monkeypatch):
    monkeypatch.setenv("VLM_MODEL", "gpt-5.6-luna")
    monkeypatch.setenv("VLM_BASE_URL", "https://vlm.example/v1")
    monkeypatch.setenv("VLM_API_KEY", "vlm-secret")
    monkeypatch.setenv("OAM_EMBEDDING_MODEL", "google/embeddinggemma-2")
    monkeypatch.setenv("OAM_EMBEDDING_URL", "https://embed.example/v1")
    monkeypatch.setenv("OAM_EMBEDDING_KEY", "embedding-secret")
    monkeypatch.setenv("OAM_LIBRARY_MODALITIES", "text")
    config = tmp_path / "oam.yaml"
    config.write_text("models: {embedding: {capabilities: [embeddings, image_embeddings]}}")
    app = create_app(config)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/v1/capabilities")

    assert response.status_code == 200
    assert response.json()["limits"]["resource"]["library_modalities"] == ["text"]
    assert response.json()["models"]["embedding"] == {
        "model": "google/embeddinggemma-2",
        "protocol": "openai_compatible",
        "modalities": ["text", "image"],
    }


@pytest.mark.parametrize(
    ("error", "expected_status", "code"),
    [
        (RecallUnavailable("internal model details"), 503, "RecallUnavailable"),
        (TimeoutError("internal connection details"), 504, "RecallDeadlineExceeded"),
        (NotImplementedError("later-stage role"), 503, "CapabilityUnavailable"),
        (PermissionError("private scope"), 404, "UserUnavailable"),
    ],
)
async def test_search_reports_unavailable_deadline_and_authority_without_internal_details(
    error, expected_status, code
):
    class Runtime:
        def search(self, *args):
            raise error

    app = create_app(REPOSITORY_ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/v1/recall",
            json={"user_id": "test", "query": "test"},
            headers={"Authorization": "Bearer synthetic"},
        )
    assert response.status_code == expected_status
    assert response.json()["detail"]["code"] == code
    assert str(error) not in response.text


async def test_search_many_http_returns_ordered_query_outcomes() -> None:
    class Runtime:
        def search_many(self, actor, user_id, body):
            assert user_id == "lin"
            assert body.queries == ["current city", "preferred style"]
            return {
                "status": "ok",
                "results": [
                    {"index": 0, "query": "current city", "status": "ok", "result": {"items": []}},
                    {
                        "index": 1,
                        "query": "preferred style",
                        "status": "ok",
                        "result": {"items": []},
                    },
                ],
            }

    app = create_app(REPOSITORY_ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/v1/users/lin/search-many",
            json={"queries": ["current city", "preferred style"]},
            headers={"Authorization": "Bearer synthetic"},
        )

    assert response.status_code == 200
    assert [row["query"] for row in response.json()["results"]] == [
        "current city",
        "preferred style",
    ]


@pytest.mark.parametrize("level", ["normal", "deep"])
async def test_decompose_http_returns_plan_and_fallback_state(level) -> None:
    class Runtime:
        def decompose_and_search(self, actor, user_id, body):
            assert user_id == "lin"
            assert body.query == "city and style"
            assert body.recall_level == level
            return {
                "status": "ok",
                "plan": {"queries": ["city", "style"]},
                "planner": {"calls": 1, "status": "used"},
                "fallback": None,
                "results": [],
            }

    app = create_app(REPOSITORY_ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/v1/users/lin/decompose-and-search",
            json={"query": "city and style", "recall_level": level},
            headers={"Authorization": "Bearer synthetic"},
        )

    assert response.status_code == 200
    assert response.json()["plan"] == {"queries": ["city", "style"]}
    assert response.json()["planner"]["calls"] == 1


async def test_openapi_reserves_public_step_four_routes(client) -> None:
    paths = (await client.get("/openapi.json")).json()["paths"]

    assert {
        "/v1/users",
        "/v1/users/{user_id}/grants/{principal_id}",
        "/v1/credentials",
        "/v1/credentials/{credential_id}",
        "/v1/retain",
        "/v1/users/{user_id}/resources",
        "/v1/users/{user_id}/resources/{resource_id}",
        "/v1/users/{user_id}/resources/{resource_id}/original",
        "/v1/users/{user_id}/evidence/{source_id}",
        "/v1/users/{user_id}/memories",
        "/v1/recall",
        "/v1/users/{user_id}/search-many",
        "/v1/users/{user_id}/decompose-and-search",
        "/v1/users/{user_id}/profile",
        "/v1/users/{user_id}/profile/refresh",
        "/v1/users/{user_id}/operations/{operation_id}",
        "/v1/users/{user_id}/operations/{operation_id}/cancel",
        "/v1/users/{user_id}/operations/{operation_id}/retry",
        "/v1/users/{user_id}/operations/{operation_id}/reconcile-attempt",
        "/v1/users/{user_id}/debug/traces/{trace_id}",
        "/v1/users/{user_id}/debug/diff",
        "/v1/users/{user_id}/profile/diff",
        "/v1/users/{user_id}/replays",
        "/v1/users/{user_id}/exports",
        "/v1/users/{user_id}/exports/{export_id}",
        "/v1/users/{user_id}/exports/{export_id}/records/{index}",
        "/v1/users/{user_id}/exports/{export_id}/originals/{index}",
    } <= set(paths)


async def test_openapi_separates_profile_data_from_documents(client) -> None:
    schema = (await client.get("/openapi.json")).json()
    request = schema["paths"]["/v1/users/{user_id}/resources"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]

    assert {item["$ref"] for item in request["oneOf"]} == {
        "#/components/schemas/EvidenceTextResourceRequest",
        "#/components/schemas/EvidenceURLResourceRequest",
    }
    profile = schema["paths"]["/v1/users/{user_id}/profile-data"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert profile["$ref"] == "#/components/schemas/ProfileDataRequest"
    assert (
        "resource_type" not in schema["components"]["schemas"]["ProfileDataRequest"]["properties"]
    )
    assert set(schema["components"]["schemas"]["EvidenceURLResourceRequest"]["properties"]) >= {
        "url",
        "media_type",
        "document_id",
    }


async def test_evidence_route_rejects_body_owned_identity_before_capability_check(client) -> None:
    response = await client.post(
        "/v1/retain",
        headers={"Authorization": "Bearer synthetic-key"},
        json={
            "tenant_id": "tenant-1",
            "user_id": "scope-1",
            "input_type": "interaction",
            "messages": [
                {
                    "learning_eligible": True,
                    "role": "user",
                    "content": "Hello",
                    "event_time": "2026-09-21T00:00:00Z",
                }
            ],
        },
    )

    assert response.status_code == 422


async def test_valid_unwired_evidence_route_fails_closed(client) -> None:
    response = await client.post(
        "/v1/retain",
        headers={"Authorization": "Bearer synthetic-key", "Idempotency-Key": "synthetic-input"},
        json={
            "user_id": "scope-1",
            "input_type": "interaction",
            "messages": [
                {
                    "learning_eligible": True,
                    "role": "user",
                    "content": "Hello",
                    "event_time": "2026-09-21T00:00:00Z",
                }
            ],
        },
    )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "CapabilityUnavailable"


async def test_scoped_routes_require_bearer_before_parsing_content(client) -> None:
    response = await client.post("/v1/retain", content=b"not-json")

    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "AuthenticationRequired"


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/v1/users"), ("GET", "/v1/credentials")],
)
async def test_administration_routes_require_bearer(client, method: str, path: str) -> None:
    response = await client.request(method, path, content=b"not-json")

    assert response.status_code == 401


def _operation_record(
    *, status: OperationStatus = OperationStatus.RUNNING, operation_id: str = "op-1"
) -> OperationRecord:
    now = datetime(2026, 9, 21, tzinfo=UTC)
    return OperationRecord(
        operation_id=operation_id,
        kind="evidence_append",
        status=status,
        accepted_seq=1,
        plan_sealed=True,
        cancellation_revision=0,
        retry_of_operation_id=None,
        source_id="source-1",
        source_version=1,
        created_at=now,
        updated_at=now,
    )


class RecordingAPIRuntime:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def get(self, bearer_secret: str, user_id: str, operation_id: str) -> OperationRecord:
        self.calls.append(("get", (bearer_secret, user_id, operation_id)))
        return _operation_record(operation_id=operation_id)

    def cancel(self, bearer_secret: str, user_id: str, operation_id: str) -> OperationRecord:
        self.calls.append(("cancel", (bearer_secret, user_id, operation_id)))
        return _operation_record(status=OperationStatus.CANCELLED, operation_id=operation_id)

    def retry(
        self,
        bearer_secret: str,
        user_id: str,
        operation_id: str,
        idempotency_key: str,
    ) -> OperationRecord:
        self.calls.append(("retry", (bearer_secret, user_id, operation_id, idempotency_key)))
        return _operation_record(status=OperationStatus.ACCEPTED, operation_id="op-retry")

    def reconcile(
        self,
        bearer_secret: str,
        user_id: str,
        operation_id: str,
        request,
    ) -> OperationRecord:
        self.calls.append(("reconcile", (bearer_secret, user_id, operation_id, request.attempt_id)))
        return _operation_record(operation_id=operation_id)


@pytest.fixture
async def operation_client():
    runtime = RecordingAPIRuntime()
    transport = httpx.ASGITransport(
        app=create_app(
            REPOSITORY_ROOT / "configs" / "oam.yaml",
            runtime=runtime,
        )
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as value:
        yield value, runtime


async def test_operation_routes_delegate_with_bearer_scope_and_exact_attempt(
    operation_client,
) -> None:
    client, runtime = operation_client
    headers = {"Authorization": "Bearer synthetic-key"}

    fetched = await client.get("/v1/users/scope-1/operations/op-1", headers=headers)
    cancelled = await client.post("/v1/users/scope-1/operations/op-1/cancel", headers=headers)
    retried = await client.post(
        "/v1/users/scope-1/operations/op-1/retry",
        headers={**headers, "Idempotency-Key": "retry-1"},
    )
    reconciled = await client.post(
        "/v1/users/scope-1/operations/op-1/reconcile-attempt",
        headers=headers,
        json={
            "work_unit_id": "work-1",
            "attempt_id": "attempt-1",
            "owner_id": "worker-1",
            "fence": 4,
            "disposition": "failed",
            "response_ref": "provider-receipt-1",
            "usage": {"input_tokens": 12},
        },
    )

    assert [response.status_code for response in (fetched, cancelled, retried, reconciled)] == [
        200,
        200,
        201,
        200,
    ]
    assert fetched.json()["status"] == "processing"
    assert cancelled.json()["status"] == "cancelled"
    assert retried.json()["operation_id"] == "op-retry"
    assert [name for name, _ in runtime.calls] == ["get", "cancel", "retry", "reconcile"]
    assert runtime.calls[-1][1] == ("synthetic-key", "scope-1", "op-1", "attempt-1")


async def test_inspector_shell_has_same_origin_policy_and_no_embedded_memory(client) -> None:
    response = await client.get("/ui/")
    styles = await client.get("/ui/styles.css")

    assert response.status_code == 200
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert "localStorage" not in response.text
    assert "sessionStorage" not in response.text
    assert "Open Agent Memory Inspector" in response.text
    assert '<meta name="color-scheme" content="light dark">' in response.text
    assert BeautifulSoup(response.text, "html.parser").select_one(
        'link[rel="stylesheet"][href^="/ui/styles.css"]'
    )
    assert styles.status_code == 200
    assert "prefers-color-scheme: dark" in styles.text
