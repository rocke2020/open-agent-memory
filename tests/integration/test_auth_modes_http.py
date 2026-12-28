import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
import pytest
import yaml
from api_test_app import create_api_only_app as create_app
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from test_core_http import SyntheticIndexModels

from oam.auth.credentials import digest_secret
from oam.config import ConfigurationError, load_config
from oam.db.migrations import apply_migrations, migrate_from_environment
from oam.workers.runner import WorkerRunner, run_worker_from_environment

ROOT = Path(__file__).parents[2]
pytestmark = pytest.mark.integration


def _empty_auth_database():
    dsn = os.environ.get("OAM_TEST_POSTGRES_DSN")
    if not dsn or os.environ.get("OAM_TEST_POSTGRES_ISOLATED") != "1":
        pytest.skip("requires an explicitly isolated PostgreSQL test database")
    database_name = "oam_auth_modes_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as administrator:
        administrator.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name)))
    return make_conninfo(dsn, dbname=database_name)


@pytest.fixture
def isolated_auth_database(synthetic_model_environment):
    empty_auth_database = _empty_auth_database()
    apply_migrations(empty_auth_database, ROOT / "migrations")
    return empty_auth_database


@pytest.mark.parametrize("single_owner", [False, True])
async def test_api_migrates_empty_database_before_capacity_and_preserves_root_on_restart(
    synthetic_model_environment, monkeypatch, tmp_path, single_owner, request
):
    empty_auth_database = (
        request.getfixturevalue("managed_database") if single_owner else _empty_auth_database()
    )
    path = tmp_path / "operator.yaml"
    path.write_text(
        "auth: {mode: standalone}\n"
        "database: {migrate_on_startup: true, migration_dsn_env: TEST_OPERATOR_DSN}\n"
        "index: {embedding_dimensions: 2048}\n"
    )
    root = f"test-root-{uuid4().hex}"
    monkeypatch.setenv("OAM_ROOT_API_KEY", root)
    monkeypatch.setenv("OAM_WEB_ACCESS_KEY", uuid4().hex)
    monkeypatch.delenv("OAM_BOOTSTRAP_OUTPUT", raising=False)
    if not single_owner:
        monkeypatch.setenv("TEST_OPERATOR_DSN", empty_auth_database)
        monkeypatch.setenv(
            "OAM_API_DSN", make_conninfo(empty_auth_database, options="-c role=oam_api")
        )
    for _ in range(2):
        app = create_app(path, bind_host="0.0.0.0")
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            ready = (await client.get("/health/ready")).json()
            assert ready["ready"] and ready["schema"] == "current"
            assert (await client.get("/v1/capabilities")).json()["auth_mode"] == "shared_key"
            assert (await client.get("/v1/users")).status_code == 401
            response = await client.get("/v1/users", headers={"Authorization": f"Bearer {root}"})
            assert response.status_code == 200 and response.json()["items"] == []
    with psycopg.connect(empty_auth_database) as db:
        assert db.execute("SELECT count(*) FROM credentials").fetchone() == (1,)
        assert db.execute("SELECT embedding_dimensions FROM index_settings").fetchone() == (2048,)


@pytest.fixture
def auth_database(isolated_auth_database, monkeypatch):
    dsn = isolated_auth_database
    monkeypatch.delenv("OAM_ROOT_API_KEY", raising=False)
    tenant, root_secret = _create_tenant(dsn)
    monkeypatch.setenv("OAM_API_DSN", make_conninfo(dsn, options="-c role=oam_api"))
    return dsn, tenant, root_secret


def _create_tenant(dsn):
    tenant = f"auth-modes-{uuid4().hex}"
    root_secret = f"synthetic-root-{uuid4().hex}"
    with psycopg.connect(dsn) as connection:
        connection.execute("INSERT INTO tenants(tenant_id,state) VALUES (%s,'active')", (tenant,))
        connection.execute(
            "INSERT INTO principals(tenant_id,principal_id,role,state) "
            "VALUES (%s,'root','administrator','active')",
            (tenant,),
        )
        connection.execute(
            "INSERT INTO credentials(tenant_id,credential_id,principal_id,secret_digest,state) "
            "VALUES (%s,'root','root',%s,'active')",
            (tenant, digest_secret(root_secret)),
        )
    return tenant, root_secret


async def test_shared_keys_isolate_same_user_across_tenants_despite_identity_headers(
    auth_database, tmp_path
):
    dsn, tenant_a, key_a = auth_database
    tenant_b, key_b = _create_tenant(dsn)
    config = tmp_path / "auth.yaml"
    config.write_text("auth:\n  mode: standalone\n")
    app = create_app(config, bind_host="0.0.0.0")
    route = "/v1/users/1001/resources"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        for key, title in [(key_a, "Alice A"), (key_b, "Carol B")]:
            response = await client.post(
                route,
                headers={"Authorization": f"Bearer {key}", "Idempotency-Key": "same-id"},
                json={
                    "input_type": "document",
                    "title": title,
                    "text": title,
                    "update_mode": "replace",
                },
            )
            assert response.status_code == 202, response.text
        for key, other, title in [(key_a, tenant_b, "Alice A"), (key_b, tenant_a, "Carol B")]:
            headers = {"X-OAM-Tenant": other, "X-OAM-User": "1002", "X-OAM-Role": "admin"}
            assert (await client.get(route, headers=headers)).status_code == 401
            response = await client.get(
                route, headers={**headers, "Authorization": f"Bearer {key}"}
            )
            assert response.status_code == 200
            assert [item["title"] for item in response.json()["items"]] == [title]


@pytest.mark.parametrize("component", ["api", "worker"])
async def test_required_rls_rejects_bypassing_runtime_connection(
    isolated_auth_database, monkeypatch, tmp_path, capsys, component
):
    path = tmp_path / "oam.yaml"
    path.write_text("database:\n  require_rls: true\n", encoding="utf-8")
    for name in ("OAM_API_DSN", "OAM_WORKER_QUEUE_DSN", "OAM_WORKER_CONTENT_DSN"):
        monkeypatch.setenv(name, isolated_auth_database)
    if component == "api":
        app = create_app(path)
        with pytest.raises(ConfigurationError, match="requires PostgreSQL RLS"):
            async with app.router.lifespan_context(app):
                pass
    else:
        assert run_worker_from_environment(path, once=True) == 2
        assert "requires PostgreSQL RLS" in capsys.readouterr().err


def _runtime_login(dsn):
    name = f"oam_test_runtime_{uuid4().hex}"
    password = uuid4().hex
    role = sql.Identifier(name)
    with psycopg.connect(dsn) as connection:
        connection.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(role, sql.Literal(password))
        )
        connection.execute(sql.SQL("GRANT oam_api, oam_queue, oam_content TO {}").format(role))
    return make_conninfo(dsn, user=name, password=password)


@pytest.mark.parametrize("change", ["disabled", "not-forced", "policy-removed", "direct-grant"])
def test_required_rls_rejects_one_unprotected_table(
    isolated_auth_database, monkeypatch, tmp_path, change
):
    dsn = _runtime_login(isolated_auth_database)
    monkeypatch.setenv("OAM_WORKER_QUEUE_DSN", dsn)
    monkeypatch.setenv("OAM_WORKER_CONTENT_DSN", dsn)
    with psycopg.connect(isolated_auth_database) as connection:
        if change != "not-forced":
            connection.execute("ALTER TABLE bm25_postings DISABLE ROW LEVEL SECURITY")
        if change in {"not-forced", "policy-removed"}:
            connection.execute("ALTER TABLE bm25_postings NO FORCE ROW LEVEL SECURITY")
        if change == "policy-removed":
            connection.execute("DROP POLICY bm25_postings_user_policy ON bm25_postings")
        if change == "direct-grant":
            login = sql.Identifier(conninfo_to_dict(dsn)["user"])
            connection.execute("REVOKE ALL ON bm25_postings FROM oam_content")
            connection.execute(sql.SQL("GRANT SELECT ON bm25_postings TO {}").format(login))
    path = tmp_path / "oam.yaml"
    path.write_text("database:\n  require_rls: true\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="requires PostgreSQL RLS"):
        worker = WorkerRunner.from_environment(load_config(path).config)
        worker.shutdown()


@asynccontextmanager
async def _indexing_worker(config, models):
    with patch("oam.workers.runner.RuntimeModels", return_value=models):
        worker = WorkerRunner.from_environment(config)
    worker.start()
    try:
        yield
    finally:
        assert await asyncio.to_thread(worker.shutdown)


@pytest.mark.parametrize("mode", ["none", "shared_key", "api_key"])
@pytest.mark.parametrize("deployment", ["root-dsn", "restricted-dsn", "single-owner"])
async def test_runtime_isolation_with_and_without_rls(
    request, synthetic_model_environment, monkeypatch, tmp_path, mode, deployment
):
    require_rls = deployment == "restricted-dsn"
    single_owner = deployment == "single-owner"
    dsn = request.getfixturevalue("managed_database" if single_owner else "isolated_auth_database")
    path = tmp_path / "oam.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "auth": {"mode": "api_key" if mode == "api_key" else "standalone"},
                "database": {"require_rls": require_rls, "api_pool_max": 1, "worker_pool_max": 1},
                "worker": {"embedded_enabled": False, "max_tasks": 1},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("OAM_BOOTSTRAP_OUTPUT", raising=False)
    monkeypatch.delenv("OAM_ROOT_API_KEY", raising=False)
    roots: list[str | None] = [None]
    if mode != "none":
        root = f"test-root-{uuid4().hex}"
        roots = [root]
        monkeypatch.setenv("OAM_ROOT_API_KEY", root)
    if not single_owner:
        monkeypatch.setenv("OAM_MIGRATION_DSN", dsn)
    assert migrate_from_environment(path) == 0
    if mode != "none":
        roots.append(_create_tenant(dsn)[1])
    runtime_dsn = _runtime_login(dsn) if require_rls else dsn
    if not single_owner:
        for name in ("OAM_API_DSN", "OAM_WORKER_QUEUE_DSN", "OAM_WORKER_CONTENT_DSN"):
            monkeypatch.setenv(name, runtime_dsn)
    with psycopg.connect(runtime_dsn) as connection:
        assert connection.execute("SELECT row_security_active('public.memories')").fetchone() == (
            require_rls,
        )

    app = create_app(path)
    models = SyntheticIndexModels()
    app.state.runtime.models = models
    pending = []
    personal = []
    marks = iter(("cobalt", "amber", "emerald", "violet"))
    async with (
        app.router.lifespan_context(app),
        _indexing_worker(load_config(path).config, models),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.get("/v1/capabilities")).json()["auth_mode"] == mode
        for root in roots:
            admin = {"Authorization": f"Bearer {root}"} if root else {}
            for user in ("alice", "bob"):
                headers = admin.copy()
                if root:
                    created = await client.post("/v1/users", headers=admin, json={"user_id": user})
                    assert created.status_code == 201, created.text
                    key = {"Authorization": f"Bearer {created.json()['secret']}"}
                    personal.append((user, key))
                    if mode == "api_key":
                        headers = key
                marker = next(marks)
                sentence = f"I prefer {marker} notebooks for work."
                receipt = await client.post(
                    "/v1/retain",
                    headers={**headers, "Idempotency-Key": "same-id"},
                    json={
                        "user_id": user,
                        "input_type": "interaction",
                        "messages": [
                            {
                                "role": "user",
                                "content": sentence,
                                "learning_eligible": True,
                                "event_time": "2026-09-01T09:00:00Z",
                            }
                        ],
                    },
                )
                assert receipt.status_code == 202, receipt.text
                pending.append((user, headers, marker, sentence, receipt.json()))
        for user, headers, _, _, receipt in pending:
            async with asyncio.timeout(15):
                while True:
                    status = await client.get(
                        f"/v1/users/{user}/operations/{receipt['operation_id']}", headers=headers
                    )
                    assert status.status_code == 200, status.text
                    operation = status.json()
                    assert operation["status"] not in {"failed", "partial"}, operation
                    if operation["status"] == "succeeded":
                        break
                    await asyncio.sleep(0.05)
        for user, headers, marker, sentence, receipt in pending:
            recalled = await client.post(
                "/v1/recall",
                headers={**headers, "X-OAM-Tenant": "ignored-tenant"},
                json={
                    "user_id": user,
                    "query": "I prefer notebooks for work",
                    "recall_level": "fast",
                },
            )
            assert recalled.status_code == 200, recalled.text
            facts = [item for item in recalled.json()["items"] if item["kind"] == "fact"]
            assert {fact["text"] for fact in facts} == {sentence}
            assert {fact["citations"][0]["source_id"] for fact in facts} == {receipt["source_id"]}
            for _, _, other_marker, _, other_receipt in pending:
                if other_marker != marker:
                    assert other_marker not in recalled.text
                    assert other_receipt["source_id"] not in recalled.text
        for user, headers in personal:
            other = "bob" if user == "alice" else "alice"
            denied = await client.post(
                "/v1/recall", headers=headers, json={"user_id": other, "query": "notebooks"}
            )
            assert denied.status_code == 404, denied.text
        if len(roots) == 2:
            for own, foreign in ((pending[0], pending[2]), (pending[2], pending[0])):
                user, headers, _, _, _ = own
                foreign_receipt = foreign[-1]
                denied = await client.get(
                    f"/v1/users/{user}/operations/{foreign_receipt['operation_id']}",
                    headers=headers,
                )
                assert denied.status_code == 404, denied.text


async def test_standalone_user_can_manage_profile_resource(fresh_rootless_database, tmp_path):
    selected = tmp_path / "auth.yaml"
    selected.write_text("auth:\n  mode: standalone\n", encoding="utf-8")
    assert migrate_from_environment(selected) == 0
    app = create_app(selected)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        created = await client.post(
            "/v1/users/alice/profile-data",
            headers={"Idempotency-Key": "standalone-profile"},
            json={
                "profile_data_id": "basic",
                "subtype": "basic-profile/v1",
                "content": {"date_of_birth": "1990-05-10"},
            },
        )
        assert created.status_code == 202, created.text
        assert (await client.get("/v1/users/alice/profile-data/basic")).status_code == 200
        deleted = await client.delete("/v1/users/alice/profile-data/basic")
        assert deleted.status_code == 202, deleted.text


def test_asserted_grant_migration_preserves_existing_restricted_grant(auth_database):
    dsn, tenant, _ = auth_database
    restricted = ["memory:read", "memory:append", "operation:reconcile"]
    with psycopg.connect(dsn) as connection:
        assert connection.execute(
            "SELECT oam_register_asserted_user(%s, 'restricted')", (tenant,)
        ).fetchone() == (True,)
        connection.execute(
            "UPDATE grants SET capabilities = %s WHERE tenant_id = %s AND user_id = 'restricted'",
            (restricted, tenant),
        )
        connection.execute(
            (ROOT / "migrations" / "0012_asserted_resource_grants.sql").read_text(encoding="utf-8")
        )
        capabilities = connection.execute(
            "SELECT capabilities FROM grants WHERE tenant_id = %s AND user_id = 'restricted'",
            (tenant,),
        ).fetchone()[0]
    assert capabilities == restricted


@pytest.fixture
def fresh_rootless_database(isolated_auth_database, monkeypatch):
    rootless_dsn = isolated_auth_database
    monkeypatch.delenv("OAM_ROOT_API_KEY", raising=False)
    monkeypatch.setenv("OAM_API_DSN", make_conninfo(rootless_dsn, options="-c role=oam_api"))
    monkeypatch.setenv("OAM_MIGRATION_DSN", rootless_dsn)
    monkeypatch.delenv("OAM_BOOTSTRAP_OUTPUT", raising=False)
    return rootless_dsn


async def test_automatic_keyless_access_refuses_nonlocal_bind(fresh_rootless_database) -> None:
    assert migrate_from_environment(ROOT / "configs/oam.yaml") == 0
    app = create_app(ROOT / "configs/oam.yaml", bind_host="0.0.0.0")

    with pytest.raises(ConfigurationError, match="loopback"):
        async with app.router.lifespan_context(app):
            pass


async def test_omitted_mode_is_keyless_on_fresh_database_and_restart(fresh_rootless_database):
    assert migrate_from_environment(ROOT / "configs/oam.yaml") == 0
    for _ in range(2):
        app = create_app(ROOT / "configs/oam.yaml")
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            assert (await client.get("/v1/capabilities")).json()["auth_mode"] == "none"
            unknown = await client.get("/v1/users/default/operations/missing")
            assert unknown.status_code == 404
            assert unknown.json()["detail"]["code"] == "OperationNotFound"
            assert (await client.get("/v1/users")).json()["items"] == []


async def test_existing_keyed_database_keeps_per_user_access_when_mode_omitted(auth_database):
    _, tenant, root = auth_database
    app = create_app(ROOT / "configs/oam.yaml")
    admin = {"Authorization": f"Bearer {root}"}
    identity = {"X-OAM-Tenant": tenant, "X-OAM-User": "alice", "X-OAM-Role": "admin"}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.get("/v1/capabilities")).json()["auth_mode"] == "api_key"
        created = await client.post("/v1/users", headers=admin, json={"user_id": "alice"})
        assert created.status_code == 201
        user = {"Authorization": f"Bearer {created.json()['secret']}"}
        route = "/v1/users/alice/resources"
        assert (await client.get(route, headers=identity)).status_code == 401
        assert (await client.get(route, headers={**admin, **identity})).status_code == 404
        assert (await client.get(route, headers=user)).status_code == 200
        spoofed = {**user, **identity, "X-OAM-User": "bob"}
        assert (await client.get("/v1/users/bob/resources", headers=spoofed)).status_code == 404
        assert (await client.get("/v1/users", headers=spoofed)).status_code == 403
        for headers in (admin, user):
            denied = await client.post("/v1/collections", headers=headers, json={"user_id": "bob"})
            assert denied.status_code == 403


async def test_api_key_requires_active_root(fresh_rootless_database, tmp_path: Path) -> None:
    config = tmp_path / "auth.yaml"
    config.write_text("auth:\n  mode: api_key\n", encoding="utf-8")
    app = create_app(config)
    with pytest.raises(ConfigurationError, match="root key"):
        async with app.router.lifespan_context(app):
            pass


async def test_incomplete_key_bootstrap_cannot_become_keyless(
    fresh_rootless_database, tmp_path: Path
) -> None:
    with psycopg.connect(fresh_rootless_database) as connection:
        connection.execute("INSERT INTO tenants(tenant_id,state) VALUES ('t','active')")
        connection.execute(
            "INSERT INTO principals(tenant_id,principal_id,role,state) "
            "VALUES ('t','root','administrator','active')"
        )
        connection.execute(
            "INSERT INTO credentials(tenant_id,credential_id,principal_id,secret_digest,state) "
            "VALUES ('t','root','root',%s,'active')",
            (digest_secret("synthetic-unhanded-root"),),
        )
        connection.execute(
            "UPDATE bootstrap_state SET phase='committed', winner_id='interrupted', "
            "tenant_id='t', principal_id='root', credential_id='root' WHERE singleton=true"
        )

    assert migrate_from_environment(ROOT / "configs/oam.yaml") == 1
    config = tmp_path / "keyed.yaml"
    config.write_text("auth:\n  mode: api_key\n", encoding="utf-8")
    app = create_app(config)
    with pytest.raises(ConfigurationError, match="root key"):
        async with app.router.lifespan_context(app):
            pass


def test_existing_user_key_without_active_root_cannot_auto_select_keyed_mode(
    fresh_rootless_database,
) -> None:
    with psycopg.connect(fresh_rootless_database) as connection:
        connection.execute("INSERT INTO tenants(tenant_id,state) VALUES ('t','active')")
        connection.execute(
            "INSERT INTO principals(tenant_id,principal_id,role,state) "
            "VALUES ('t','user:alice','user','active')"
        )
        connection.execute(
            "INSERT INTO credentials(tenant_id,credential_id,principal_id,secret_digest,state) "
            "VALUES ('t','user-key','user:alice',%s,'active')",
            (digest_secret("synthetic-user-only-key"),),
        )

    assert migrate_from_environment(ROOT / "configs/oam.yaml") == 1


async def test_operator_supplied_root_secret_selects_keyed_mode_without_handoff_file(
    fresh_rootless_database, monkeypatch
) -> None:
    root_secret = "synthetic-operator-root-" + uuid4().hex
    monkeypatch.setenv("OAM_ROOT_API_KEY", root_secret)
    assert migrate_from_environment(ROOT / "configs/oam.yaml") == 0
    with psycopg.connect(fresh_rootless_database) as connection:
        assert connection.execute(
            "SELECT phase FROM bootstrap_state WHERE singleton=true"
        ).fetchone() == ("handed_off",)
        assert (
            connection.execute(
                "SELECT count(*) FROM credentials WHERE secret_digest=%s AND state='active'",
                (digest_secret(root_secret),),
            ).fetchone()[0]
            == 1
        )
    app = create_app(ROOT / "configs/oam.yaml")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.post("/v1/users", json={"user_id": "alice"})).status_code == 401
        created = await client.post(
            "/v1/users",
            headers={"Authorization": f"Bearer {root_secret}"},
            json={"user_id": "alice"},
        )
        assert created.status_code == 201, created.text


def test_existing_active_root_accepts_matching_operator_secret_without_rebootstrap(
    fresh_rootless_database, monkeypatch
) -> None:
    root_secret = "synthetic-existing-root-" + uuid4().hex
    with psycopg.connect(fresh_rootless_database) as connection:
        connection.execute("INSERT INTO tenants(tenant_id,state) VALUES ('t','active')")
        connection.execute(
            "INSERT INTO principals(tenant_id,principal_id,role,state) "
            "VALUES ('t','root','administrator','active')"
        )
        connection.execute(
            "INSERT INTO credentials(tenant_id,credential_id,principal_id,secret_digest,state) "
            "VALUES ('t','root','root',%s,'active')",
            (digest_secret(root_secret),),
        )
    monkeypatch.setenv("OAM_ROOT_API_KEY", root_secret)

    assert migrate_from_environment(ROOT / "configs/oam.yaml") == 0
    with psycopg.connect(fresh_rootless_database) as connection:
        assert connection.execute("SELECT count(*) FROM credentials").fetchone()[0] == 1


async def test_configured_root_secret_must_match_active_database_key(
    auth_database, monkeypatch
) -> None:
    monkeypatch.setenv("OAM_ROOT_API_KEY", "synthetic-wrong-root")
    app = create_app(ROOT / "configs/oam.yaml")

    with pytest.raises(ConfigurationError, match="configured root key"):
        async with app.router.lifespan_context(app):
            pass


@pytest.mark.parametrize("keyed", [False, True], ids=["no-key", "one-key"])
async def test_standalone_lists_and_opens_separate_user_collections(
    fresh_rootless_database, tmp_path, monkeypatch, keyed
):
    config = tmp_path / "standalone.yaml"
    config.write_text("auth:\n  mode: standalone\n")
    headers = {}
    if keyed:
        secret = "synthetic-shared-owner"
        monkeypatch.setenv("OAM_ROOT_API_KEY", secret)
        headers["Authorization"] = f"Bearer {secret}"
    assert migrate_from_environment(config) == 0
    # The container passes the root to migration only.
    monkeypatch.delenv("OAM_ROOT_API_KEY", raising=False)
    app = create_app(config, bind_host="0.0.0.0")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        caps = await client.get("/v1/capabilities")
        assert caps.json().get("auth_mode") == ("shared_key" if keyed else "none")
        if keyed:
            assert (await client.get("/v1/users")).status_code == 401
            invalid = {"Authorization": "Bearer invalid"}
            assert (
                await client.get("/v1/users/alice/resources", headers=invalid)
            ).status_code == 401
        else:
            for unavailable in (
                await client.get("/v1/credentials"),
                await client.post("/v1/users", json={"user_id": "unregistered"}),
            ):
                assert unavailable.status_code == 503
                assert unavailable.json()["detail"]["code"] == "CapabilityUnavailable"
        listed = await client.get("/v1/users", headers=headers)
        assert listed.status_code == 200, listed.text
        assert listed.json()["items"] == []
        first_recall = await client.post(
            "/v1/recall", headers=headers, json={"user_id": "unknown", "query": "travel"}
        )
        assert first_recall.status_code == 404
        assert first_recall.json()["detail"]["code"] == "UserUnavailable"
        assert (await client.get("/v1/users", headers=headers)).json()["total"] == 0
        for user in ("alice", "bob"):
            request_headers = {**headers, "Idempotency-Key": f"doc-{user}", "X-OAM-Tenant": "other"}
            accepted = await client.post(
                f"/v1/users/{user}/resources",
                headers=request_headers,
                json={
                    "input_type": "document",
                    "title": f"Document for {user}",
                    "update_mode": "replace",
                    "text": f"Evidence for {user}",
                },
            )
            assert accepted.status_code == 202, accepted.text
            op = await client.get(
                f"/v1/users/{user}/operations/{accepted.json()['operation_id']}", headers=headers
            )
            assert op.status_code == 200, op.text
        listed = await client.get("/v1/users?limit=1&offset=1", headers=headers)
        assert listed.json()["total"] == 2
        assert [x["user_id"] for x in listed.json()["items"]] == ["bob"]
        for user in ("alice", "bob"):
            resources = await client.get(f"/v1/users/{user}/resources", headers=headers)
            assert resources.status_code == 200, resources.text
            assert [item["title"] for item in resources.json()["items"]] == [f"Document for {user}"]
        if keyed:
            created = await client.post("/v1/users", headers=headers, json={"user_id": "carol"})
            scoped = {"Authorization": f"Bearer {created.json()['secret']}"}
            assert (
                await client.get("/v1/users/carol/resources", headers=scoped)
            ).status_code == 200
            assert (
                await client.get("/v1/users/alice/resources", headers=scoped)
            ).status_code == 404
            assert (await client.get("/v1/users", headers=scoped)).status_code == 403


WEB_KEY = "synthetic-inspector-" + "w" * 32
STANDALONE = ROOT / "deploy/standalone/oam.yaml"


@pytest.mark.parametrize("mode", ["none", "shared_key", "web"])
async def test_create_empty_collection_is_tenant_scoped_and_issues_no_key(
    mode, fresh_rootless_database, monkeypatch
):
    dsn = fresh_rootless_database
    headers = {}
    if mode == "none":
        assert migrate_from_environment(STANDALONE) == 0
    else:
        _, root = _create_tenant(dsn)
        other, other_root = _create_tenant(dsn)
        headers["X-OAM-Tenant"] = other
        if mode == "web":
            monkeypatch.setenv("OAM_ROOT_API_KEY", root)
            monkeypatch.setenv("OAM_WEB_ACCESS_KEY", WEB_KEY)
        else:
            headers["Authorization"] = f"Bearer {root}"
    app = create_app(STANDALONE)
    path = "/v1/collections"
    body = {"user_id": " test-bank "}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test"
        ) as client,
    ):
        if mode != "none":
            assert (await client.post(path, json=body)).status_code == 401
        if mode == "web":
            assert (await client.post("/ui/session", json={"key": WEB_KEY})).status_code == 200
        results = await asyncio.gather(
            *(client.post(path, headers=headers, json=body) for _ in range(2))
        )
        created, duplicate = sorted(results, key=lambda response: response.status_code)
        assert created.status_code == 201, created.text
        assert created.json() == {"user_id": "test-bank"}
        assert duplicate.status_code == 409, duplicate.text
        assert duplicate.json()["detail"]["code"] == "CollectionAlreadyExists"
        for invalid in (" ", "a/b", ".", "..", "app.js", "x" * 257):
            rejected = await client.post(path, headers=headers, json={"user_id": invalid})
            assert rejected.status_code == 422
        listed = await client.get("/v1/users", headers=headers)
        assert listed.json()["items"] == [{"user_id": "test-bank", "last_write_at": None}]
        for view in ("memories", "resources"):
            page = await client.get(f"/v1/users/test-bank/{view}", headers=headers)
            assert page.json()["items"] == []
        with psycopg.connect(dsn) as db:
            assert db.execute("SELECT count(*) FROM credentials").fetchone() == (
                0 if mode == "none" else 2,
            )
            assert db.execute("SELECT count(*) FROM operations").fetchone() == (0,)
        if mode != "none":
            other_admin = {"Authorization": f"Bearer {other_root}"}
            assert (await client.get("/v1/users", headers=other_admin)).json()["total"] == 0
            issued = await client.post("/v1/users", headers=other_admin, json={"user_id": "person"})
            personal = {"Authorization": f"Bearer {issued.json()['secret']}"}
            denied = await client.post(path, headers=personal, json={"user_id": "forbidden"})
            assert denied.status_code == 403
            assert (await client.get("/v1/users", headers=other_admin)).json()["total"] == 1


async def test_web_session_writes_require_existing_collections_in_the_configured_tenant(
    auth_database, monkeypatch
):
    dsn, _, root = auth_database
    other, other_root = _create_tenant(dsn)
    monkeypatch.setenv("OAM_ROOT_API_KEY", root)
    monkeypatch.setenv("OAM_WEB_ACCESS_KEY", WEB_KEY)
    app = create_app(STANDALONE)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test"
        ) as client,
    ):
        caps = await client.get("/v1/capabilities")
        assert caps.json()["features"].get("inspector_web_login") is True
        assert WEB_KEY not in caps.text and root not in caps.text
        admin = {"Authorization": f"Bearer {root}"}
        for owner, users in [(other_root, ["alice", "carol"]), (root, ["bob", "alice"])]:
            for user in users:
                issued = await client.post(
                    "/v1/users",
                    headers={"Authorization": f"Bearer {owner}"},
                    json={"user_id": user},
                )
                assert issued.status_code == 201
        personal = {
            "Authorization": f"Bearer {issued.json()['secret']}",
            "X-OAM-Inspector": "personal",
        }
        assert (await client.get("/v1/users")).status_code == 401
        for wrong in (root, issued.json()["secret"], "wrong"):
            rejected = await client.post("/ui/session", json={"key": wrong})
            assert rejected.status_code == 401
            assert wrong not in rejected.text and not rejected.cookies
        bad = await client.post("/ui/session", content=b"malformed")
        assert bad.status_code == 400 and not bad.cookies
        oversized = await client.post("/ui/session", json={"key": "x" * 8192})
        assert oversized.status_code == 401 and not oversized.cookies
        login = await client.post("/ui/session", json={"key": WEB_KEY})
        assert login.status_code == 200 and login.json() == {"success": True}
        assert len(login.cookies) == 1
        cookie = login.headers["set-cookie"].lower()
        assert all(
            attr in cookie
            for attr in ("httponly", "samesite=lax", "secure", "max-age=86400", "path=/")
        )
        assert WEB_KEY not in cookie and root.lower() not in cookie
        listed = await client.get("/v1/users", headers={"X-OAM-Tenant": other})
        assert [item["user_id"] for item in listed.json()["items"]] == ["alice", "bob"]
        assert "no-store" in listed.headers["cache-control"]
        alice = "/v1/users/alice/resources"
        for user in ("alice", "bob", "carol", "missing"):
            path = f"/v1/users/{user}/resources"
            result = await client.post(
                path,
                headers={"Idempotency-Key": "doc", "X-OAM-Tenant": other},
                json={
                    "input_type": "document",
                    "title": user,
                    "text": user,
                    "update_mode": "replace",
                },
            )
            assert result.status_code == (202 if user in ("alice", "bob") else 404), result.text
        assert (await client.get("/v1/users")).json()["total"] == 2
        assert (await client.get(alice, headers={"Authorization": f"Bearer {other_root}"})).json()[
            "items"
        ] == []
        assert (await client.get(alice)).json()["items"][0]["title"] == "alice"
        assert (await client.get(alice, headers=personal)).status_code == 200
        assert (await client.get("/v1/users/bob/resources", headers=personal)).status_code == 404
        assert (
            await client.get(alice, headers={**admin, "X-OAM-Inspector": "personal"})
        ).status_code == 404
        for method, path in (
            ("POST", "/v1/users"),
            ("GET", "/v1/credentials"),
            ("POST", "/v1/credentials"),
            ("PUT", "/v1/users/alice/grants/user:alice"),
            ("GET", "/v1/operator/memory-settings"),
            ("GET", "/v1/operator/monitoring"),
        ):
            denied = await client.request(method, path, json={"user_id": "eve"})
            assert denied.status_code == 403, (path, denied.text)
        assert (await client.get("/v1/credentials", headers=admin)).status_code == 200
        assert (await client.delete("/ui/session")).json() == {"success": True}
        assert not client.cookies
        assert (await client.get(alice)).status_code == 401


def test_web_key_cannot_bootstrap_as_root(fresh_rootless_database, monkeypatch):
    monkeypatch.setenv("OAM_ROOT_API_KEY", WEB_KEY)
    monkeypatch.setenv("OAM_WEB_ACCESS_KEY", WEB_KEY)
    assert migrate_from_environment(STANDALONE) == 2
    with psycopg.connect(fresh_rootless_database) as connection:
        assert connection.execute("SELECT count(*) FROM credentials").fetchone() == (0,)


async def test_inspector_cookie_is_automatic_and_bound_to_keys(auth_database, monkeypatch):
    dsn, _, root = auth_database
    _, other_root = _create_tenant(dsn)
    monkeypatch.setenv("OAM_ROOT_API_KEY", root)
    monkeypatch.setenv("OAM_WEB_ACCESS_KEY", WEB_KEY)
    app = create_app(STANDALONE)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        for proto, secure in (
            ("https", True),
            (" HTTPS , http", True),
            ("http, https", False),
            (None, False),
        ):
            headers = {"Origin": "https://inspector.example", "Sec-Fetch-Site": "same-site"}
            if proto:
                headers["X-Forwarded-Proto"] = proto
            login = await client.post("/ui/session", headers=headers, json={"key": WEB_KEY})
            assert login.status_code == 200 and login.json() == {"success": True}
            assert ("secure" in login.headers["set-cookie"].lower()) is secure
            session_cookie = login.headers["set-cookie"].split(";", 1)[0]
            # The proxy forwards the browser's HTTPS cookie over the internal HTTP hop.
            result = await client.get("/v1/users", headers={**headers, "Cookie": session_cookie})
            assert result.status_code == 200 and result.json()["items"] == []
            assert (
                await client.get("/v1/users", headers={"Cookie": session_cookie + "x"})
            ).status_code == 401
            for auth in ("Bearer " + WEB_KEY, "invalid"):
                assert (
                    await client.get("/v1/users", headers={"Authorization": auth})
                ).status_code == 401
            client.cookies.set("oam_inspector", "legacy", domain="test.local", path="/v1/")
            logout = await client.delete("/ui/session", headers=headers)
            assert logout.json() == {"success": True}
            assert all(
                ("secure" in item.lower()) is secure
                for item in logout.headers.get_list("set-cookie")
            )
            assert not client.cookies
            assert (await client.get("/v1/users")).status_code == 401
    for api_key, web_key, expected in (
        (root, WEB_KEY, 200),
        (root, "other-" + WEB_KEY, 401),
        (other_root, WEB_KEY, 401),
    ):
        monkeypatch.setenv("OAM_ROOT_API_KEY", api_key)
        monkeypatch.setenv("OAM_WEB_ACCESS_KEY", web_key)
        app = create_app(STANDALONE)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as replica,
        ):
            directory = await replica.get("/v1/users", headers={"Cookie": session_cookie})
            assert directory.status_code == expected


async def test_disabled_web_login_preserves_bearer_auth(auth_database, monkeypatch):
    _, _, root = auth_database
    monkeypatch.setenv("OAM_ROOT_API_KEY", root)
    for cfg in (STANDALONE, ROOT / "deploy/docker/runtime.yaml"):
        if cfg == STANDALONE:
            monkeypatch.delenv("OAM_WEB_ACCESS_KEY", raising=False)
        else:
            monkeypatch.setenv("OAM_WEB_ACCESS_KEY", WEB_KEY)
        app = create_app(cfg)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            caps = (await client.get("/v1/capabilities")).json()
            assert not caps["features"].get("inspector_web_login")
            assert (await client.post("/ui/session", json={"key": WEB_KEY})).status_code == 503
            assert (
                await client.get("/v1/users", headers={"Authorization": f"Bearer {root}"})
            ).status_code == 200


async def test_revoked_binding_closes_existing_web_sessions(auth_database, monkeypatch):
    dsn, tenant, root = auth_database
    monkeypatch.setenv("OAM_ROOT_API_KEY", root)
    monkeypatch.setenv("OAM_WEB_ACCESS_KEY", WEB_KEY)
    app = create_app(STANDALONE)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        created = await client.post(
            "/v1/users", headers={"Authorization": f"Bearer {root}"}, json={"user_id": "alice"}
        )
        assert created.status_code == 201
        login = await client.post("/ui/session", json={"key": WEB_KEY})
        assert login.status_code == 200 and login.json() == {"success": True}
        paths = ("/v1/users", "/v1/users/alice/resources")
        for path in paths:
            assert (await client.get(path)).status_code == 200
        with psycopg.connect(dsn) as connection:
            connection.execute(
                "UPDATE credentials SET state='revoked', revoked_at=now() "
                "WHERE tenant_id=%s AND credential_id='root'",
                (tenant,),
            )
        for path in paths:
            assert (await client.get(path)).status_code == 401
        denied = await client.post("/v1/collections", json={"user_id": "revoked"})
        assert denied.status_code == 401


@pytest.mark.parametrize("padding", ["", " "])
async def test_active_api_key_cannot_also_unlock_inspector(auth_database, monkeypatch, padding):
    dsn, _, root = auth_database
    _, other_root = _create_tenant(dsn)
    monkeypatch.setenv("OAM_ROOT_API_KEY", root)
    monkeypatch.setenv("OAM_WEB_ACCESS_KEY", f"{padding}{other_root}{padding}")
    app = create_app(STANDALONE)
    with pytest.raises(ConfigurationError, match="OAM_WEB_ACCESS_KEY"):
        async with app.router.lifespan_context(app):
            pass


async def test_open_0311_tab_can_sign_in_and_out_after_upgrade(auth_database, monkeypatch):
    _, _, root = auth_database
    monkeypatch.setenv("OAM_ROOT_API_KEY", root)
    monkeypatch.setenv("OAM_WEB_ACCESS_KEY", WEB_KEY)
    app = create_app(STANDALONE)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://test",
            headers={"X-OAM-Inspector": "session"},
        ) as client,
    ):
        login = await client.post("/ui/session", json={"key": WEB_KEY})
        assert login.status_code == 204 and not login.content
        assert (await client.get("/v1/users")).json()["items"] == []
        logout = await client.delete("/ui/session")
        assert logout.status_code == 204 and not logout.content
        assert not client.cookies
        assert (await client.get("/v1/users")).status_code == 401
