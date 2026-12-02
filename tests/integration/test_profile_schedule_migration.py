"""Real upgrade coverage for config-owned profile scheduling state."""

import os
import shutil
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from oam.db.migrations import apply_migrations

pytestmark = pytest.mark.integration
MIGRATIONS = Path(__file__).parents[2] / "migrations"


def test_profile_schedule_upgrade_preserves_clocks_and_discovers_all_users(tmp_path):
    dsn = os.environ.get("OAM_TEST_POSTGRES_DSN")
    if not dsn or os.environ.get("OAM_TEST_POSTGRES_ISOLATED") != "1":
        pytest.skip("requires an explicitly isolated PostgreSQL database")
    name = f"oam_profile_upgrade_{uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    dsn = make_conninfo(dsn, dbname=name)
    previous = tmp_path / "previous"
    previous.mkdir()
    for migration in MIGRATIONS.glob("*.sql"):
        if int(migration.name[:4]) <= 43:
            shutil.copy2(migration, previous / migration.name)
    assert apply_migrations(dsn, previous, embedding_dimensions=8) == 43
    with psycopg.connect(dsn) as connection:
        connection.execute(
            "INSERT INTO tenants(tenant_id,state) VALUES ('a','active'),('b','active')"
        )
        for tenant, user in (
            ("a", "legacy"),
            ("a", "missing"),
            ("b", "paused"),
            ("b", "deleted"),
        ):
            connection.execute(
                "INSERT INTO users(tenant_id,user_id,subject,namespace,lifetime) "
                "VALUES (%s,%s,%s,'personal','persistent')",
                (tenant, user, user),
            )
        connection.execute("UPDATE users SET state='deleted' WHERE user_id='deleted'")
        connection.execute(
            "INSERT INTO profile_refresh_policies(tenant_id,user_id,policy,pending_mode,"
            "last_success_at,last_full_at,last_admitted_at,next_check_at,paused) VALUES "
            "('a','legacy','{\"refresh_cron\":\"* * * * *\"}','full',"
            "'2026-01-01','2026-01-02','2026-01-03','2026-01-04',false),"
            "('b','paused','{}','incremental',NULL,NULL,NULL,'2026-01-05',true)"
        )
        # The pre-hierarchy API persisted a complete policy, including nullable cron fields.
        connection.execute(
            "UPDATE profile_refresh_policies SET policy=%s::jsonb WHERE user_id='paused'",
            (
                '{"refresh_after_consolidation":false,"refresh_cron":null,"full_refresh_cron":null,'
                '"mode":"full","min_refresh_interval_seconds":0}',
            ),
        )
    assert apply_migrations(dsn, MIGRATIONS, embedding_dimensions=8) >= 1
    with psycopg.connect(dsn) as connection:
        inherited = dict(
            connection.execute("SELECT user_id,profile_refresh_overrides FROM users").fetchall()
        )
        assert inherited["legacy"] == {"refresh_cron": "* * * * *"}
        assert inherited["missing"] == {}
        assert inherited["paused"] == {
            "refresh_after_consolidation": False,
            "refresh_cron": "",
            "full_refresh_cron": "",
            "mode": "full",
            "min_refresh_interval_seconds": 0,
        }
        assert connection.execute("SELECT count(*) FROM profile_refresh_policies").fetchone() == (
            4,
        )
        assert connection.execute(
            "SELECT pending_mode,last_success_at::date::text,last_full_at::date::text,"
            "last_admitted_at::date::text,next_check_at::date::text,paused "
            "FROM profile_refresh_policies WHERE user_id='legacy'"
        ).fetchone() == (None, "2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04", False)
        assert connection.execute(
            "SELECT pending_mode,paused,next_check_at::date::text "
            "FROM profile_refresh_policies WHERE user_id='paused'"
        ).fetchone() == (None, True, "2026-01-05")
        connection.execute("SET LOCAL ROLE oam_auth_owner")
        connection.execute(
            "INSERT INTO users(tenant_id,user_id,subject,namespace,lifetime) "
            "VALUES ('b','future','future','personal','persistent')"
        )
        connection.execute("RESET ROLE")
        assert connection.execute(
            "SELECT paused,policy FROM profile_refresh_policies WHERE user_id='future'"
        ).fetchone() == (False, {})
        assert connection.execute(
            "SELECT policy FROM profile_refresh_policies WHERE user_id='legacy'"
        ).fetchone() == ({"refresh_cron": "* * * * *"},)
        assert connection.execute(
            "SELECT relrowsecurity,relforcerowsecurity FROM pg_class "
            "WHERE oid='profile_refresh_policies'::regclass"
        ).fetchone() == (True, True)
        connection.execute("SET LOCAL ROLE oam_content")
        connection.execute("SELECT set_config('oam.tenant_id','a',true)")
        connection.execute("SELECT set_config('oam.user_id','legacy',true)")
        assert connection.execute("SELECT user_id FROM profile_refresh_policies").fetchall() == [
            ("legacy",)
        ]
        connection.execute("RESET ROLE")
        connection.execute("SET LOCAL ROLE oam_queue")
        rows = connection.execute("SELECT * FROM oam_due_profile_instances(1,60,true)").fetchall()
        assert rows == [("a", "legacy", "user")]
        assert set(
            connection.execute("SELECT * FROM oam_due_profile_instances(10,60,true)").fetchall()
        ) == {
            ("a", "missing", "user"),
            ("b", "future", "user"),
        }
        assert (
            connection.execute("SELECT * FROM oam_due_profile_instances(10,60,true)").fetchall()
            == []
        )
    assert apply_migrations(dsn, MIGRATIONS, embedding_dimensions=8) == 0
    for limit, poll in ((0, 60), (1001, 60), (1, 0), (1, 3601), (None, 60), (1, None)):
        with psycopg.connect(dsn) as connection:
            connection.execute("SET LOCAL ROLE oam_queue")
            with pytest.raises(psycopg.errors.InvalidParameterValue):
                connection.execute(
                    "SELECT * FROM oam_due_profile_instances(%s,%s,true)", (limit, poll)
                )
    with psycopg.connect(dsn) as connection:
        connection.execute("SET LOCAL ROLE oam_queue")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("SELECT * FROM profile_refresh_policies")
    with psycopg.connect(dsn) as connection:
        connection.execute(
            "UPDATE profile_refresh_policies SET next_check_at='2026-01-01' WHERE NOT paused"
        )
    with psycopg.connect(dsn) as locked, psycopg.connect(dsn) as contender:
        locked.execute("SELECT * FROM profile_refresh_policies WHERE user_id='legacy' FOR UPDATE")
        contender.execute("SET LOCAL ROLE oam_queue")
        contender.execute("SET LOCAL statement_timeout='2s'")
        rows = contender.execute("SELECT * FROM oam_due_profile_instances(10,60,true)").fetchall()
        assert set(rows) == {("a", "missing", "user"), ("b", "future", "user")}
