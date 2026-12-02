"""Upgrade and queue-role coverage for independently scheduled Profile instances."""

import os
import shutil
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from oam.db.migrations import apply_migrations

pytestmark = pytest.mark.integration
MIGRATIONS = Path(__file__).parents[2] / "migrations"


def test_named_profile_upgrade_keeps_default_clocks_and_discovers_child_triggers(tmp_path):
    dsn = os.environ.get("OAM_TEST_POSTGRES_DSN")
    if not dsn or os.environ.get("OAM_TEST_POSTGRES_ISOLATED") != "1":
        pytest.skip("requires an explicitly isolated PostgreSQL database")
    name = f"oam_named_upgrade_{uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    dsn = make_conninfo(dsn, dbname=name)
    previous = tmp_path / "previous"
    previous.mkdir()
    for migration in MIGRATIONS.glob("*.sql"):
        if int(migration.name[:4]) <= 44:
            shutil.copy2(migration, previous / migration.name)
    assert apply_migrations(dsn, previous, embedding_dimensions=8) == 44
    with psycopg.connect(dsn) as connection:
        connection.execute("INSERT INTO tenants(tenant_id,state) VALUES ('a','active')")
        for user in ("legacy", "disabled", "parent"):
            connection.execute(
                "INSERT INTO users(tenant_id,user_id,subject,namespace,lifetime) "
                "VALUES ('a',%s,%s,'personal','persistent')",
                (user, user),
            )
        connection.execute(
            "UPDATE profile_refresh_policies SET last_success_at='2026-01-01',"
            "last_full_at='2026-01-02',last_admitted_at='2026-01-03',"
            "next_check_at='2026-01-04',policy='{\"refresh_after_consolidation\":true}' "
            "WHERE user_id='legacy'"
        )
        connection.execute(
            "INSERT INTO profiles(tenant_id,user_id,profile_id,profile_revision,sections,"
            "input_identity,policy_epoch,generation_id,visible_from,visible_to,instruction) "
            "VALUES ('a','legacy','user',1,'{}',%s,0,'old',1,2,'old prompt'),"
            "('a','legacy','user',2,'{}',%s,0,'old',2,3,'latest closed prompt')",
            (bytes(32), bytes(32)),
        )
    assert apply_migrations(dsn, MIGRATIONS, embedding_dimensions=8) >= 1
    with psycopg.connect(dsn) as connection:
        assert connection.execute(
            "SELECT profile_id,overrides,instruction,last_success_at::date::text,"
            "last_full_at::date::text,last_admitted_at::date::text FROM profile_refresh_policies "
            "WHERE user_id='legacy'"
        ).fetchone() == (
            "user",
            {},
            "latest closed prompt",
            "2026-01-01",
            "2026-01-02",
            "2026-01-03",
        )
        connection.execute("SET LOCAL ROLE oam_auth_owner")
        connection.execute(
            "INSERT INTO users(tenant_id,user_id,subject,namespace,lifetime) "
            "VALUES ('a','future','future','personal','persistent')"
        )
        connection.execute("RESET ROLE")
        connection.execute(
            "UPDATE users SET profile_refresh_overrides=%s WHERE user_id='parent'",
            (Jsonb({"refresh_after_consolidation": True}),),
        )
        connection.execute(
            "INSERT INTO profile_refresh_policies"
            "(tenant_id,user_id,profile_id,overrides,instruction) "
            "VALUES ('a','legacy','work',%s,'Focus on work'),"
            "('a','disabled','work',%s,NULL)",
            (Jsonb({"refresh_cron": "0 3 * * *"}), Jsonb({"mode": "full"})),
        )
        connection.execute("SET LOCAL ROLE oam_queue")
        assert set(
            connection.execute("SELECT * FROM oam_due_profile_instances(10,60,false)").fetchall()
        ) == {("a", "legacy", "work"), ("a", "parent", "user")}
        assert (
            connection.execute("SELECT * FROM oam_due_profile_instances(10,60,false)").fetchall()
            == []
        )
        assert set(
            connection.execute("SELECT * FROM oam_due_profile_instances(10,60,true)").fetchall()
        ) == {
            ("a", "legacy", "user"),
            ("a", "disabled", "user"),
            ("a", "disabled", "work"),
            ("a", "future", "user"),
        }
        connection.execute("RESET ROLE")
        connection.execute("UPDATE profile_refresh_policies SET next_check_at='2026-01-01'")
    with psycopg.connect(dsn) as locked, psycopg.connect(dsn) as contender:
        locked.execute(
            "SELECT 1 FROM profile_refresh_policies "
            "WHERE user_id='legacy' AND profile_id='work' FOR UPDATE"
        )
        contender.execute("SET LOCAL ROLE oam_queue")
        contender.execute("SET LOCAL statement_timeout='2s'")
        assert contender.execute(
            "SELECT * FROM oam_due_profile_instances(1,60,false)"
        ).fetchall() == [("a", "parent", "user")]
    with psycopg.connect(dsn) as connection:
        connection.execute("SET LOCAL ROLE oam_content")
        connection.execute("SELECT set_config('oam.tenant_id','a',true)")
        connection.execute("SELECT set_config('oam.user_id','legacy',true)")
        assert set(
            connection.execute("SELECT user_id,profile_id FROM profile_refresh_policies").fetchall()
        ) == {("legacy", "user"), ("legacy", "work")}
    for limit, poll, enabled in ((0, 60, False), (1, 0, True), (1, 60, None)):
        with psycopg.connect(dsn) as connection:
            connection.execute("SET LOCAL ROLE oam_queue")
            with pytest.raises(psycopg.errors.InvalidParameterValue):
                connection.execute(
                    "SELECT * FROM oam_due_profile_instances(%s,%s,%s)", (limit, poll, enabled)
                )
    with psycopg.connect(dsn) as connection:
        connection.execute("SET LOCAL ROLE oam_queue")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("SELECT profile_refresh_overrides FROM users")


@pytest.mark.parametrize("pending_instruction", ["new in-flight prompt", None])
def test_named_upgrade_keeps_latest_active_legacy_instruction_including_null(
    tmp_path, pending_instruction
):
    dsn = os.environ.get("OAM_TEST_POSTGRES_DSN")
    if not dsn or os.environ.get("OAM_TEST_POSTGRES_ISOLATED") != "1":
        pytest.skip("requires an explicitly isolated PostgreSQL database")
    name = f"oam_pending_upgrade_{uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    dsn = make_conninfo(dsn, dbname=name)
    previous = tmp_path / "previous"
    previous.mkdir()
    for migration in MIGRATIONS.glob("*.sql"):
        if int(migration.name[:4]) <= 44:
            shutil.copy2(migration, previous / migration.name)
    assert apply_migrations(dsn, previous, embedding_dimensions=8) == 44
    with psycopg.connect(dsn) as connection:
        connection.execute("INSERT INTO tenants(tenant_id,state) VALUES ('a','active')")
        connection.execute(
            "INSERT INTO users(tenant_id,user_id,subject,namespace,lifetime) "
            "VALUES ('a','legacy','legacy','personal','persistent')"
        )
        connection.execute(
            "INSERT INTO principals(tenant_id,principal_id,role,state) "
            "VALUES ('a','user:legacy','user','active')"
        )
        connection.execute(
            "INSERT INTO profiles(tenant_id,user_id,profile_id,profile_revision,sections,"
            "input_identity,policy_epoch,generation_id,visible_from,instruction) "
            "VALUES ('a','legacy','user',1,'{}',%s,0,'old',1,'saved prompt')",
            (bytes(32),),
        )
        # Old durable refresh payloads have instruction but no profile_id key.
        for operation_id, created, state, cancelled, payload in (
            ("older-active", 1, "accepted", 0, {"instruction": "older pending prompt"}),
            ("latest-active", 2, "running", 0, {"instruction": pending_instruction}),
            ("cancelled", 3, "accepted", 1, {"instruction": "cancelled prompt"}),
            ("finished", 4, "succeeded", 0, {"instruction": "finished prompt"}),
            ("named", 5, "accepted", 0, {"profile_id": "work", "instruction": "named prompt"}),
        ):
            connection.execute(
                "INSERT INTO operations(tenant_id,user_id,operation_id,principal_id,kind,"
                "schema_version,status,cancellation_revision,created_at,stage_state) "
                "VALUES ('a','legacy',%s,'user:legacy','refresh_profile',1,%s,%s,"
                "'2026-01-01'::timestamptz + %s * interval '1 hour',%s)",
                (operation_id, state, cancelled, created, Jsonb(payload)),
            )
    assert apply_migrations(dsn, MIGRATIONS, embedding_dimensions=8) >= 1
    with psycopg.connect(dsn) as connection:
        assert connection.execute(
            "SELECT instruction FROM profile_refresh_policies "
            "WHERE tenant_id='a' AND user_id='legacy' AND profile_id='user'"
        ).fetchone() == (pending_instruction,)
