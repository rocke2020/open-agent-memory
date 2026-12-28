"""Bounded, read-only connection probes for required PostgreSQL roles."""

import json
import sys

import psycopg
from psycopg_pool import ConnectionPool

from oam.config import ConfigurationError

DATABASE_READINESS_TIMEOUT_SECONDS = 5.0

# Discover scoped tables from their keys and grants, including direct runtime grants.
_CONTENT_RLS_STATUS_SQL = """
SELECT count(*), count(*) FILTER (WHERE pg_catalog.row_security_active(t.oid)),
       bool_and(t.relforcerowsecurity
                AND pg_catalog.current_setting('row_security') = 'on'
                AND NOT (login.rolsuper OR login.rolbypassrls
                         OR pg_catalog.pg_has_role(login.oid, t.relowner, 'USAGE,SET')))
FROM pg_catalog.pg_class t
JOIN pg_catalog.pg_namespace n ON n.oid=t.relnamespace
JOIN pg_catalog.pg_roles login ON login.rolname=session_user
LEFT JOIN pg_catalog.pg_roles content_role ON content_role.rolname='oam_content'
WHERE n.nspname='public' AND t.relkind IN ('r','p')
  AND (pg_catalog.has_table_privilege(content_role.oid, t.oid, 'SELECT,INSERT,UPDATE,DELETE')
       OR pg_catalog.has_table_privilege(t.oid, 'SELECT,INSERT,UPDATE,DELETE'))
  AND (SELECT count(*) FROM pg_catalog.pg_attribute a
       WHERE a.attrelid=t.oid AND NOT a.attisdropped
         AND a.attname IN ('tenant_id','user_id')) = 2
"""


def check_content_rls(pool: ConnectionPool, *, required: bool, component: str) -> None:
    with pool.connection(timeout=DATABASE_READINESS_TIMEOUT_SECONDS) as connection:
        connection.execute("SET TRANSACTION READ ONLY")
        connection.execute(
            "SELECT set_config('statement_timeout',%s,true)",
            (str(int(DATABASE_READINESS_TIMEOUT_SECONDS * 1000)),),
        )
        row = connection.execute(_CONTENT_RLS_STATUS_SQL).fetchone()
    assert row is not None  # The aggregate returns a row even before migrations.
    tables, active, forced_for_runtime = row
    print(
        json.dumps(
            {
                "stage": "database_startup",
                "component": component,
                "require_rls": required,
                "rls_active_tables": active,
                "rls_content_tables": tables,
            }
        ),
        file=sys.stderr,
        flush=True,
    )
    if required and (not forced_for_runtime or active != tables):
        raise ConfigurationError(
            f"{component} requires PostgreSQL RLS on content tables "
            "and a non-owner, non-superuser, NOBYPASSRLS runtime login"
        )


def postgres_connection_ready(dsn: str) -> bool:
    try:
        with psycopg.connect(
            dsn, connect_timeout=int(DATABASE_READINESS_TIMEOUT_SECONDS)
        ) as connection:
            connection.execute("SET TRANSACTION READ ONLY")
            connection.execute(
                "SELECT set_config('statement_timeout',%s,true)",
                (str(int(DATABASE_READINESS_TIMEOUT_SECONDS * 1000)),),
            )
            return connection.execute("SELECT 1").fetchone() == (1,)
    except (psycopg.Error, TimeoutError):
        return False
