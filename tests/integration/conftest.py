"""Explicit synthetic model identities for isolated database tests."""

import pytest


@pytest.fixture
def synthetic_model_environment(monkeypatch):
    for name, value in {
        "VLM_MODEL": "synthetic-vlm",
        "VLM_BASE_URL": "https://unused.example.test/v1",
        "VLM_API_KEY": "synthetic",
        "OAM_EMBEDDING_MODEL": "synthetic-embedding",
        "OAM_EMBEDDING_URL": "https://unused.example.test/v1",
        "OAM_EMBEDDING_KEY": "synthetic",
    }.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def managed_database(monkeypatch):
    """Ordinary login with CREATE on public, no cluster or database privileges."""
    import os
    from uuid import uuid4

    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    admin = os.getenv("OAM_TEST_POSTGRES_DSN")
    if not admin or os.getenv("OAM_TEST_POSTGRES_ISOLATED") != "1":
        pytest.skip("requires isolated PostgreSQL")
    name = "managed_" + uuid4().hex
    ident = sql.Identifier(name)
    password = uuid4().hex
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(ident, sql.Literal(password))
        )
        conn.execute(sql.SQL("CREATE DATABASE {}").format(ident))
    with psycopg.connect(make_conninfo(admin, dbname=name)) as conn:
        conn.execute("CREATE EXTENSION vector")
        conn.execute(sql.SQL("GRANT CREATE ON SCHEMA public TO {}").format(ident))
    url = make_conninfo(admin, dbname=name, user=name, password=password)
    for key in (
        "OAM_MIGRATION_DSN",
        "OAM_API_DSN",
        "OAM_WORKER_QUEUE_DSN",
        "OAM_WORKER_CONTENT_DSN",
        "OAM_BOOTSTRAP_OUTPUT",
        "OAM_ROOT_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OAM_DATABASE_URL", url)
    return url
