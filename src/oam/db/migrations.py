"""Versioned migration discovery."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

import psycopg

from oam.config import (
    MAX_EMBEDDING_DIMENSIONS,
    SINGLE_OWNER_URL,
    ConfigurationError,
    OAMConfig,
    load_config,
)
from oam.db.ann import HALFVEC_HNSW_MAX, VECTOR_HNSW_MAX
from oam.db.single_owner import single_owner_sql
from oam.paths import default_config_path, default_migration_directory
from oam.startup import validate_startup_environment

_MIGRATION_NAME = re.compile(r"^(?P<version>\d{4})_(?P<name>[a-z0-9][a-z0-9_-]*)\.sql$")
_LEGACY_ASSERTED_USER_V12_SHA256 = (
    "faa9644764132e555bfb2af50dd72f59e3ef187b451ebe34e2885bf5ac6bc93f"
)
_CANONICAL_ASSERTED_RESOURCE_V12_SHA256 = (
    "5e80a5aab6f9309f5df201357d30df1a6cd75af0ceda6a5e1f678fcb9bbba31c"
)


class MigrationError(ValueError):
    """A migration directory does not define one deterministic version sequence."""


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    path: Path
    sha256: str


def load_migrations(directory: str | Path) -> tuple[Migration, ...]:
    """Load named SQL migrations in ascending version order."""
    discovered: list[Migration] = []
    seen_versions: set[int] = set()
    for path in sorted(Path(directory).glob("*.sql")):
        match = _MIGRATION_NAME.fullmatch(path.name)
        if match is None:
            raise MigrationError(f"invalid migration filename: {path.name}")
        version = int(match.group("version"))
        if version in seen_versions:
            raise MigrationError(f"duplicate migration version {version}")
        seen_versions.add(version)
        discovered.append(
            Migration(
                version=version,
                name=match.group("name"),
                path=path,
                sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            )
        )
    return tuple(sorted(discovered, key=lambda migration: migration.version))


def _refresh_script_terms(connection: psycopg.Connection, pattern: str) -> None:
    """Refresh derived fields only. Existing triggers replace each unit's postings."""
    from oam.retrieval.fts import index_streams

    for table, key, source in (
        ("search_units", "unit_id", "content_text"),
        ("entity_names", "name_id", "name_text"),
    ):
        with connection.cursor(name="lexical_backfill") as rows:
            rows.execute(
                f"SELECT tenant_id,user_id,{key},{source} FROM {table} "
                f'WHERE normalize({source}, NFKC) COLLATE "C" ~ %s',
                (pattern,),
            )
            for tenant, user, identifier, text in rows:
                streams = index_streams(text)
                connection.execute(
                    f"UPDATE {table} SET lexical_english=%s,lexical_simple=%s "
                    f"WHERE tenant_id=%s AND user_id=%s AND {key}=%s",
                    (streams.english, streams.simple, tenant, user, identifier),
                )


def _check_dimensions(cursor, dimensions: int) -> None:
    cursor.execute("SELECT embedding_dimensions FROM index_settings WHERE singleton")
    if cursor.fetchone()[0] != dimensions:
        raise MigrationError("initialized embedding dimension differs from configuration")


def apply_migrations(
    dsn: str,
    directory: str | Path,
    *,
    embedding_dimensions: int | None = None,
    single_owner: bool = False,
) -> int:
    """Apply each new migration and reject checksum drift in applied versions."""
    planned = load_migrations(directory)
    if embedding_dimensions is None:
        embedding_dimensions = load_config(default_config_path()).config.index.embedding_dimensions
    if (
        type(embedding_dimensions) is not int
        or not 1 <= embedding_dimensions <= MAX_EMBEDDING_DIMENSIONS
    ):
        raise MigrationError(
            f"embedding dimension must be between 1 and {MAX_EMBEDDING_DIMENSIONS}"
        )
    applied_count = 0
    with (
        psycopg.connect(dsn, autocommit=True) as connection,
        connection.transaction(),
        connection.cursor() as cursor,
    ):
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext('open-agent-memory:migrations'))")
        if single_owner:
            cursor.execute("SELECT current_schema()")
            if cursor.fetchone() != ("public",):
                raise MigrationError("OAM_DATABASE_URL requires public as the current schema")
        cursor.execute("SELECT to_regclass('public.schema_migrations')")
        registry_exists = cursor.fetchone()[0] is not None
        applied: dict[int, str] = {}
        if registry_exists:
            cursor.execute("SELECT version, sha256 FROM schema_migrations")
            applied = {int(version): str(sha256) for version, sha256 in cursor.fetchall()}

        has_vectors = any(item.name == "indexing_recall" for item in planned)
        if 2 in applied:
            # A wide bootstrap must never reinterpret a previously initialized database.
            _check_dimensions(cursor, embedding_dimensions)

        for migration in planned:
            source = None
            checksum = migration.sha256
            if single_owner:
                source = single_owner_sql(
                    migration.version, migration.path.read_text(encoding="utf-8")
                )
                checksum = hashlib.sha256(source.encode()).hexdigest()
            recorded = applied.get(migration.version)
            if recorded is not None:
                if recorded != checksum:
                    legacy_v12 = (
                        migration.version == 12
                        and migration.name == "asserted_resource_grants"
                        and migration.sha256 == _CANONICAL_ASSERTED_RESOURCE_V12_SHA256
                        and recorded == _LEGACY_ASSERTED_USER_V12_SHA256
                        and any(
                            item.version == 13
                            and item.name == "asserted_user_resource_grants"
                            and item.sha256 == _LEGACY_ASSERTED_USER_V12_SHA256
                            for item in planned
                        )
                        and any(
                            item.version == 14 and item.name == "asserted_user_function_permissions"
                            for item in planned
                        )
                    )
                    if not legacy_v12:
                        raise MigrationError(
                            f"applied migration {migration.version} checksum changed"
                        )
                continue
            # 0002 always builds a float32 HNSW index. Keep its SQL and checksum
            # intact. 0067 installs the final width before this transaction commits.
            dimensions = embedding_dimensions
            if (migration.version, migration.name) == (2, "indexing_recall"):
                dimensions = min(dimensions, VECTOR_HNSW_MAX)
            if source is None:
                source = migration.path.read_text(encoding="utf-8")
            statement = source.replace("__OAM_EMBEDDING_DIMENSIONS__", str(dimensions))
            try:
                if (migration.version, migration.name) in {
                    (61, "japanese_korean_lexical"),
                    (62, "chinese_lexical"),
                }:
                    from oam.retrieval.fts import HAN, KANA_OR_HANGUL

                    cursor.execute(statement.rstrip().removesuffix("__OAM_REFRESH_SCRIPT_TERMS__"))
                    script = KANA_OR_HANGUL if migration.version == 61 else HAN
                    _refresh_script_terms(connection, script.pattern)
                else:
                    cursor.execute(statement)
                cursor.execute(
                    "INSERT INTO schema_migrations (version, name, sha256) VALUES (%s, %s, %s)",
                    (migration.version, migration.name, checksum),
                )
            except psycopg.Error as error:
                print(
                    f"migration={migration.version:04d} sqlstate={error.sqlstate or 'unknown'} "
                    f"error={type(error).__name__}",
                    file=sys.stderr,
                )
                raise
            applied_count += 1
        if has_vectors and 2 not in applied:
            _check_dimensions(cursor, embedding_dimensions)
    if has_vectors and embedding_dimensions > HALFVEC_HNSW_MAX:
        logging.getLogger(__name__).warning(
            "Using exact vector search at %d dimensions. HNSW supports up to %d.",
            embedding_dimensions,
            HALFVEC_HNSW_MAX,
        )
    return applied_count


def migrate_from_environment(config_path: str | Path) -> int:
    """CLI boundary for applying migrations with the configured operator DSN."""
    try:
        resolved = load_config(config_path)
    except ConfigurationError:
        print("invalid OAM configuration", file=sys.stderr)
        return 2
    return _migrate(resolved.config)


def migrate_before_api_start(config: OAMConfig) -> None:
    """Finish schema and bootstrap before a runtime connection can use them."""
    started = monotonic()
    result = _migrate(config)
    print(
        json.dumps(
            {
                "stage": "database_migration",
                "component": "api",
                "outcome": "failed" if result else "complete",
                "duration_ms": round((monotonic() - started) * 1000),
            }
        ),
        file=sys.stderr,
        flush=True,
    )
    if result:
        raise ConfigurationError("API startup migration or credential bootstrap failed")


def _migrate(config: OAMConfig) -> int:
    dsn_environment_name = config.database.migration_dsn_env
    dsn = os.environ.get(dsn_environment_name)
    if not dsn:
        print(
            f"missing required environment variable {dsn_environment_name}",
            file=sys.stderr,
        )
        return 2
    try:
        validate_startup_environment(config, os.environ, command="migrate")
    except ConfigurationError as error:
        print(str(error), file=sys.stderr)
        return 2
    configured_root = os.environ.get(config.auth.root_key_env)
    if configured_root == "":
        print(f"{config.auth.root_key_env} cannot be empty", file=sys.stderr)
        return 2
    # Bootstrap hashes the exact value, but a bearer header cannot preserve outer whitespace.
    if configured_root is not None and (
        configured_root != configured_root.strip()
        or "\r" in configured_root
        or "\n" in configured_root
    ):
        print(
            f"{config.auth.root_key_env} must be a single line without surrounding whitespace",
            file=sys.stderr,
        )
        return 2
    if configured_root is not None and os.environ.get("OAM_BOOTSTRAP_OUTPUT"):
        print("choose a supplied root key or an output destination", file=sys.stderr)
        return 2
    try:
        apply_migrations(
            dsn,
            default_migration_directory(),
            embedding_dimensions=config.index.embedding_dimensions,
            single_owner=dsn_environment_name == SINGLE_OWNER_URL,
        )
        return _bootstrap(config, dsn, configured_root)
    except (MigrationError, OSError, psycopg.Error) as error:
        # Never include driver messages, query text, DSNs or credential values.
        detail = str(error) if isinstance(error, MigrationError) else type(error).__name__
        print(f"PostgreSQL migration failed ({detail})", file=sys.stderr)
        return 1


def _bootstrap(config: OAMConfig, dsn: str, configured_root: str | None) -> int:
    from oam.auth.bootstrap import bootstrap_with_dsn

    if (
        configured_root is None
        and config.auth.mode in (None, "standalone")
        and not os.environ.get("OAM_BOOTSTRAP_OUTPUT")
    ):
        with psycopg.connect(dsn) as connection:
            phase = connection.execute(
                "SELECT phase FROM bootstrap_state WHERE singleton = true"
            ).fetchone()[0]
            has_credentials = connection.execute(
                "SELECT EXISTS(SELECT 1 FROM credentials)"
            ).fetchone()[0]
            if phase == "uninitialized" and not has_credentials:
                connection.execute(
                    "INSERT INTO tenants(tenant_id,state) VALUES ('default','active') "
                    "ON CONFLICT (tenant_id) DO NOTHING"
                )
                return 0
            if phase == "handed_off" or (phase == "uninitialized" and has_credentials):
                has_active_root = connection.execute(
                    "SELECT EXISTS(SELECT 1 FROM credentials c JOIN principals p "
                    "ON (p.tenant_id,p.principal_id)=(c.tenant_id,c.principal_id) "
                    "JOIN tenants t ON t.tenant_id=c.tenant_id "
                    "WHERE c.state='active' AND p.state='active' "
                    "AND p.role='administrator' AND t.state='active' "
                    "AND (c.expires_at IS NULL OR c.expires_at > statement_timestamp()))"
                ).fetchone()[0]
                if has_active_root:
                    return 0
                print("keyed database has no active root credential", file=sys.stderr)
                return 1
    return bootstrap_with_dsn(dsn, config.auth.root_key_env)
