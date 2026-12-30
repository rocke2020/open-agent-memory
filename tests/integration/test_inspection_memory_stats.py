"""Full graph statistics on explicitly isolated PostgreSQL, using temporary tables only."""

import os
from types import SimpleNamespace

import psycopg
import pytest
from psycopg import sql

from oam.auth.credentials import AuthorizedUser
from oam.db import inspection_memory_links
from oam.db.inspection import SourcePolicyChanged

pytestmark = pytest.mark.integration


@pytest.fixture
def stats_db():
    dsn = os.environ.get("OAM_TEST_POSTGRES_DSN")
    if not dsn or os.environ.get("OAM_TEST_POSTGRES_ISOLATED") != "1":
        pytest.skip("requires explicitly isolated PostgreSQL")
    authority = AuthorizedUser("credential", "t", "principal", "u", frozenset({"memory:read"}))
    with psycopg.connect(dsn) as connection:
        # Temporary tables shadow product tables and disappear on connection close.
        tables = {
            "users": "tenant_id text, user_id text, state text, policy_epoch bigint",
            "sources": """
                tenant_id text, user_id text, source_id text, status text,
                active_version int, input_role text
            """,
            "source_versions": """
                tenant_id text, user_id text, source_id text, source_version int, status text
            """,
            "operations": """
                tenant_id text, user_id text, source_id text, source_version int, kind text
            """,
            "evidence": """
                tenant_id text, user_id text, evidence_id text, source_id text,
                source_version int, status text, learning_eligible bool, event_time timestamptz
            """,
            "passages": """
                tenant_id text, user_id text, passage_id text, evidence_id text,
                generation_id text, visible_to bigint, parse_revision integer DEFAULT 1,
                normalized_text text DEFAULT 'Alice', locator jsonb DEFAULT '{}'
            """,
            "memories": """
                tenant_id text, user_id text, memory_id text, generation_id text,
                lifecycle_state text, visible_to bigint, category text
            """,
            "support": """
                tenant_id text, user_id text, memory_id text, evidence_id text, passage_id text,
                support_kind text DEFAULT 'source', span jsonb DEFAULT '{}'
            """,
            "search_units": """
                tenant_id text, user_id text, unit_id text, kind text, memory_id text,
                generation_id text, locator jsonb, origin text, passage_id text,
                insight_id text, insight_revision int, source_id text, source_version int
            """,
            "insights": """
                tenant_id text, user_id text, insight_id text, revision int,
                generation_id text, visible_to bigint
            """,
            "insight_support": """
                tenant_id text, user_id text, insight_id text, insight_revision int,
                memory_id text, support_revision int
            """,
            "entity_units": "tenant_id text, user_id text, entity_id text",
            "entity_names": """
                tenant_id text, user_id text, name_id text, entity_id text,
                name_text text, name_key text, name_kind text
            """,
            "entity_name_support": """
                tenant_id text, user_id text, name_id text, memory_id text, passage_id text,
                quote text, support_kind text, anchor_name_id text
            """,
            "unit_entities": """
                tenant_id text, user_id text, unit_id text, entity_key text, entity_id text,
                name_id text, observed_mention text, mention_quote text, generation_id text
            """,
            "unit_links": """
                tenant_id text, user_id text, source_id text, target_id text, kind text
            """,
            "temporal_links": "tenant_id text, user_id text, left_id text, right_id text",
        }
        for table, columns in tables.items():
            connection.execute(
                sql.SQL("CREATE TEMP TABLE {} ({})").format(sql.Identifier(table), sql.SQL(columns))
            )
        connection.execute("SET LOCAL jit=off")
        connection.execute("INSERT INTO users VALUES ('t','u','active',1)")
        connection.execute("""
            INSERT INTO sources VALUES
                ('t','u','s','active',1,'interaction'),
                ('t','u','r','active',1,'evidence_resource'),
                ('t','u','old','deleted',1,'evidence_resource'),
                ('t','other','r','active',1,'evidence_resource'),
                ('t','u','profile','active',1,'profile_resource')
        """)
        connection.execute("""
            INSERT INTO source_versions
            SELECT tenant_id,user_id,source_id,1,'active' FROM sources
        """)
        connection.execute("INSERT INTO evidence VALUES ('t','u','e','s',1,'active',true,now())")
        connection.execute("INSERT INTO passages VALUES ('t','u','p','e','g',NULL)")
        connection.execute("""
            INSERT INTO memories
            SELECT 't','u','m'||n,'g','active',NULL,
                   CASE n WHEN 1 THEN 'preference' WHEN 2 THEN 'experience' ELSE 'fact' END
            FROM generate_series(1,67) n
        """)
        connection.execute("INSERT INTO support SELECT 't','u',memory_id,'e','p' FROM memories")
        connection.execute("""
            INSERT INTO search_units (
                tenant_id,user_id,unit_id,kind,memory_id,generation_id,
                locator,origin,passage_id,insight_id,insight_revision
            )
            SELECT 't','u','u'||substring(memory_id from 2),'fact',memory_id,'g',
                   '{"passage_id":"p","quote":"Alice"}'::jsonb,'memory','p',NULL,NULL
            FROM memories
        """)
        connection.execute("INSERT INTO insights VALUES ('t','u','i',1,'g',NULL)")
        connection.execute("""
            INSERT INTO insight_support VALUES
                ('t','u','i',1,'m1',1),('t','u','i',1,'m2',1)
        """)
        connection.execute("""
            INSERT INTO search_units (
                tenant_id,user_id,unit_id,kind,memory_id,generation_id,
                locator,origin,passage_id,insight_id,insight_revision
            ) VALUES ('t','u','i','insight',NULL,'g','{}','memory',NULL,'i',1)
        """)
        connection.execute("INSERT INTO entity_units VALUES ('t','u','alice')")
        connection.execute("""
            INSERT INTO entity_names
            VALUES ('t','u','name','alice','Alice','alice','canonical')
        """)
        connection.execute("""
            INSERT INTO entity_name_support
            VALUES ('t','u','name','m1','p','Alice','canonical',NULL)
        """)
        connection.execute("""
            INSERT INTO unit_entities
            SELECT 't','u',unit_id,'alice','alice','name','Alice','Alice','g'
            FROM search_units WHERE kind='fact'
        """)
        connection.execute("""
            INSERT INTO unit_links VALUES
                ('t','u','u1','u2','semantic'),
                ('t','u','u1','u2','semantic'),
                ('t','u','u2','u1','semantic'),
                ('t','u','u1','u1','semantic'),
                ('t','u','u1','i','semantic'),
                ('t','u','u1','missing','semantic'),
                ('t','u','u1','u2','caused_by'),
                ('t','u','u1','u1','caused_by'),
                ('t','other','u1','u2','semantic')
        """)
        connection.execute("""
            INSERT INTO temporal_links VALUES
                ('t','u','u1','u2'),('t','u','u2','u1'),('t','u','u1','u1')
        """)
        yield SimpleNamespace(connection=connection, authority=authority)
        connection.rollback()


def test_statistics_count_full_graph_without_page_or_edge_limits(stats_db):
    assert hasattr(inspection_memory_links, "memory_stats"), "global statistics are missing"
    result = inspection_memory_links.memory_stats(
        stats_db.connection, stats_db.authority, enable_causal=True
    )
    assert result == {
        "resource_count": 1,
        "memory_categories": {"fact": 65, "preference": 1, "experience": 1},
        "link_types": {"semantic": 3, "temporal": 1, "entity": 2211, "causal": 1},
    }
    result = inspection_memory_links.memory_stats(
        stats_db.connection, stats_db.authority, enable_causal=False
    )
    assert result["link_types"] == {"semantic": 3, "temporal": 1, "entity": 2211, "causal": 0}


def test_statistics_reject_stale_memories_and_invalid_memberships(stats_db):
    connection = stats_db.connection
    connection.execute("UPDATE memories SET lifecycle_state='excluded' WHERE memory_id='m67'")
    connection.execute("UPDATE unit_entities SET generation_id='stale' WHERE unit_id='u66'")
    connection.execute("UPDATE unit_entities SET name_id='unbound' WHERE unit_id='u65'")
    result = inspection_memory_links.memory_stats(
        connection, stats_db.authority, enable_causal=True
    )
    assert result["memory_categories"] == {"fact": 64, "preference": 1, "experience": 1}
    assert result["link_types"]["entity"] == 2016  # 64 eligible memberships, 64 choose 2.
    connection.execute("UPDATE sources SET status='deleted' WHERE source_id='s'")
    result = inspection_memory_links.memory_stats(
        connection, stats_db.authority, enable_causal=True
    )
    assert result["memory_categories"] == {"fact": 0, "preference": 0, "experience": 0}
    assert result["link_types"] == {"semantic": 0, "temporal": 0, "entity": 0, "causal": 0}


def test_picker_counts_basic_memories_and_library_items_without_reading_graph_tables(stats_db):
    connection = stats_db.connection

    def count():
        return inspection_memory_links.memory_stats(
            connection, stats_db.authority, enable_causal=True, count_only=True
        )

    connection.execute("ALTER TABLE pg_temp.unit_links RENAME TO inaccessible_links")
    connection.execute("UPDATE memories SET lifecycle_state='excluded' WHERE memory_id='m67'")
    assert count() == {"memory_count": 66, "resource_count": 1}
    connection.execute("UPDATE sources SET status='deleted' WHERE source_id='s'")
    assert count() == {"memory_count": 0, "resource_count": 1}
    connection.execute("INSERT INTO operations VALUES ('t','u','r',1,'import_collection')")
    assert count() == {"memory_count": 0, "resource_count": 0}


@pytest.mark.parametrize("count_only", [False, True])
def test_statistics_enforce_authority_and_policy_epoch(stats_db, monkeypatch, count_only):
    reader = AuthorizedUser("credential", "t", "principal", "u", frozenset())
    with pytest.raises(PermissionError):
        inspection_memory_links.memory_stats(
            stats_db.connection, reader, enable_causal=True, count_only=count_only
        )
    admit = inspection_memory_links.SourceInspector._admit

    def change_policy(connection, authority):
        epoch = admit(connection, authority)
        connection.execute("UPDATE users SET policy_epoch=policy_epoch+1")
        return epoch

    monkeypatch.setattr(inspection_memory_links.SourceInspector, "_admit", change_policy)
    with pytest.raises(SourcePolicyChanged):
        inspection_memory_links.memory_stats(
            stats_db.connection, stats_db.authority, enable_causal=True, count_only=count_only
        )


def test_statistics_ignore_unsupported_entity_names_and_deduplicate_shared_entities(stats_db):
    connection = stats_db.connection
    connection.execute("INSERT INTO entity_units VALUES ('t','u','second')")
    connection.execute(
        "INSERT INTO entity_names VALUES ('t','u','name2','second','Alice','alice','canonical')"
    )
    connection.execute(
        "INSERT INTO entity_name_support VALUES ('t','u','name2','m1','p','Alice','canonical',NULL)"
    )
    connection.execute(
        "INSERT INTO unit_entities SELECT tenant_id,user_id,unit_id,'second',"
        "'second','name2','Alice','Alice',generation_id FROM unit_entities "
        "WHERE unit_id IN ('u1','u2')"
    )
    result = inspection_memory_links.memory_stats(
        connection, stats_db.authority, enable_causal=True
    )
    assert result["link_types"]["entity"] == 2211
    connection.execute("UPDATE entity_name_support SET quote='unsupported'")
    result = inspection_memory_links.memory_stats(
        connection, stats_db.authority, enable_causal=True
    )
    assert result["link_types"]["entity"] == 0


def test_statistics_count_dense_shared_entity_without_exhausting_query_budget(stats_db):
    connection = stats_db.connection
    connection.execute(
        "INSERT INTO memories SELECT 't','u','m'||n,'g','active',NULL,'fact' "
        "FROM generate_series(68,4000) n"
    )
    connection.execute(
        "INSERT INTO support SELECT 't','u',memory_id,'e','p' FROM memories "
        "WHERE substring(memory_id from 2)::int>=68"
    )
    connection.execute(
        "INSERT INTO search_units (tenant_id,user_id,unit_id,kind,memory_id,"
        "generation_id,locator,origin,passage_id) SELECT 't','u',"
        "'u'||substring(memory_id from 2),'fact',memory_id,'g','{}','memory','p' "
        "FROM memories WHERE substring(memory_id from 2)::int>=68"
    )
    connection.execute(
        "INSERT INTO unit_entities SELECT 't','u',unit_id,'alice','alice','name',"
        "'Alice','Alice','g' FROM search_units WHERE kind='fact' AND "
        "substring(unit_id from 2)::int>=68"
    )
    connection.execute("CREATE INDEX ON support (tenant_id,user_id,memory_id)")
    connection.execute("ANALYZE support, search_units, memories, unit_entities")
    connection.execute("SET LOCAL statement_timeout='5s'")
    result = inspection_memory_links.memory_stats(
        connection, stats_db.authority, enable_causal=True
    )
    assert result["memory_categories"] == {"fact": 3998, "preference": 1, "experience": 1}
    assert result["link_types"]["entity"] == 7_998_000
