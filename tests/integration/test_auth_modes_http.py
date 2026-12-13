import os
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
import pytest
from api_test_app import create_api_only_app as create_app
from psycopg import sql
from psycopg.conninfo import make_conninfo

from oam.auth.credentials import digest_secret
from oam.config import ConfigurationError
from oam.db.migrations import apply_migrations, migrate_from_environment

ROOT = Path(__file__).parents[2]
pytestmark = pytest.mark.integration


@pytest.fixture
def isolated_auth_database(synthetic_model_environment):
    dsn = os.environ.get("OAM_TEST_POSTGRES_DSN")
    if not dsn or os.environ.get("OAM_TEST_POSTGRES_ISOLATED") != "1":
        pytest.skip("requires an explicitly isolated PostgreSQL test database")
    database_name = "oam_auth_modes_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as administrator:
        administrator.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name)))
    selected_dsn = make_conninfo(dsn, dbname=database_name)
    apply_migrations(selected_dsn, ROOT / "migrations")
    return selected_dsn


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
