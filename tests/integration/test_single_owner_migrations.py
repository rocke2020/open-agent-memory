"""Managed PostgreSQL with no cluster role management by OAM."""

import psycopg
import pytest

from oam.config import load_config
from oam.db.migrations import MigrationError, apply_migrations, migrate_from_environment
from oam.paths import default_config_path, default_migration_directory

pytestmark = pytest.mark.integration


def test_owner_install_upgrade_and_replay(managed_database, tmp_path):
    url = managed_database
    config = load_config(default_config_path()).config
    assert config.database.migration_dsn_env == "OAM_DATABASE_URL"
    directory = default_migration_directory()
    for path in directory.glob("*.sql"):
        if int(path.name[:4]) <= 39:
            (tmp_path / path.name).write_bytes(path.read_bytes())
    assert apply_migrations(url, tmp_path, single_owner=True) == 39
    with psycopg.connect(url) as conn:
        assert conn.execute(
            "SELECT rolsuper,rolcreaterole,rolbypassrls,rolcreatedb FROM pg_roles "
            "WHERE rolname=current_user"
        ).fetchone() == (False, False, False, False)
        conn.execute("INSERT INTO tenants(tenant_id,state) VALUES ('t','active')")
        conn.execute(
            "INSERT INTO users(tenant_id,user_id,subject,namespace,lifetime) "
            "VALUES ('t','u','test','test','persistent')"
        )
        conn.execute(
            "INSERT INTO sources(tenant_id,user_id,source_id,input_role,resource_type,status) "
            "VALUES ('t','u','Legacy title','evidence_resource','evidence','active')"
        )
    assert migrate_from_environment(default_config_path()) == 0
    assert apply_migrations(url, directory, single_owner=True) == 0
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT title FROM sources").fetchall() == [("Legacy title",)]
        assert conn.execute(
            "SELECT last_insight_review_check_at FROM users WHERE user_id='u'"
        ).fetchone() == (None,)
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone() == (71,)
        assert conn.execute(
            "SELECT count(*) FROM pg_proc WHERE pronamespace='public'::regnamespace "
            "AND proname LIKE 'oam_%' AND prosecdef"
        ).fetchone() == (0,)
    with pytest.raises(MigrationError, match="checksum|mode"):
        apply_migrations(url, directory)


def test_role_migration_reports_permission_failure_without_secrets(
    managed_database, monkeypatch, capsys
):
    monkeypatch.delenv("OAM_DATABASE_URL")
    monkeypatch.setenv("OAM_MIGRATION_DSN", managed_database)
    assert migrate_from_environment(default_config_path()) == 1
    error = capsys.readouterr().err
    assert "0001" in error and "42501" in error
    assert "password" not in error and "managed_" not in error
    with psycopg.connect(managed_database) as conn:
        assert conn.execute("SELECT to_regclass('public.schema_migrations')").fetchone() == (None,)
