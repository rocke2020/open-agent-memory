import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from test_auth_modes_http import fresh_rootless_database as fresh_rootless_database
from test_auth_modes_http import isolated_auth_database as isolated_auth_database

from oam.auth.bootstrap import initialize_bootstrap
from oam.auth.credentials import digest_secret

pytestmark = pytest.mark.integration


def _initialize_default_tenant(dsn):
    with psycopg.connect(dsn) as connection:
        connection.execute("INSERT INTO tenants(tenant_id,state) VALUES ('default','active')")
        connection.execute("SELECT oam_choose_auto_auth_mode()")


def test_local_directory_lists_only_active_default_tenant_users(fresh_rootless_database):
    dsn = fresh_rootless_database
    _initialize_default_tenant(dsn)
    with psycopg.connect(dsn) as connection:
        connection.execute("INSERT INTO tenants(tenant_id,state) VALUES ('other','active')")
        connection.execute("SELECT oam_register_asserted_user('default','alice')")
        connection.execute("SELECT oam_register_asserted_user('default','bob')")
        connection.execute("SELECT oam_register_asserted_user('default','hidden')")
        connection.execute("SELECT oam_register_asserted_user('other','carol')")
        connection.execute("UPDATE users SET state='deleted' WHERE user_id='hidden'")
    api_dsn = make_conninfo(dsn, options="-c role=oam_api")
    with psycopg.connect(api_dsn) as connection:
        assert connection.execute("SELECT oam_is_unkeyed()").fetchone() == (True,)
        assert connection.execute("SELECT oam_list_local_users(1,1,NULL)").fetchone() == (
            {"items": [{"user_id": "bob", "last_write_at": None}], "total": 2},
        )
        with pytest.raises(psycopg.errors.InsufficientPrivilege), connection.transaction():
            connection.execute("SELECT oam_list_tenant_users('other',10,0,NULL)")


def test_bootstrap_preserves_anonymous_collection_and_closes_local_directory(
    fresh_rootless_database,
):
    dsn = fresh_rootless_database
    _initialize_default_tenant(dsn)
    with psycopg.connect(dsn) as connection:
        connection.execute("SELECT oam_register_asserted_user('default','alice')")
    secret = "synthetic-local-directory-bootstrap-secret"
    assert initialize_bootstrap(dsn, provided_secret=secret) is True
    api_dsn = make_conninfo(dsn, options="-c role=oam_api")
    with psycopg.connect(api_dsn) as connection:
        assert connection.execute(
            "SELECT oam_list_users(%s,10,0,NULL)", (digest_secret(secret),)
        ).fetchone() == ({"items": [{"user_id": "alice", "last_write_at": None}], "total": 1},)
        assert connection.execute("SELECT oam_is_unkeyed()").fetchone() == (False,)
        with pytest.raises(psycopg.errors.InsufficientPrivilege), connection.transaction():
            connection.execute("SELECT oam_list_local_users(10,0,NULL)")
