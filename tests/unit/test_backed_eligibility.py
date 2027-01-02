"""Exercise the production support conjunction without a persistent database."""

import json
import sqlite3

import pytest

from oam.db.eligibility import _ELIGIBLE_MEMORIES
from oam.profiles.inputs import ELIGIBLE_PROFILE_UNITS_SQL


def configure_sqlite(connection):
    connection.create_function("strpos", 2, lambda s, sub: s.find(sub) + 1 if sub else 0)
    connection.create_function(
        "contains_locator",
        2,
        lambda span, locator: json.loads(span).items() >= json.loads(locator).items(),
    )


@pytest.fixture
def db():
    with sqlite3.connect(":memory:") as connection:
        connection.create_function("current_setting", 2, lambda key, _: key[4])
        configure_sqlite(connection)
        connection.executescript("""
        CREATE TABLE sources(tenant_id,user_id,source_id,active_version,status,input_role);
        CREATE TABLE source_versions(tenant_id,user_id,source_id,source_version,status);
        CREATE TABLE evidence(tenant_id,user_id,evidence_id,source_id,source_version,
            status,learning_eligible,event_time);
        CREATE TABLE passages(tenant_id,user_id,passage_id,evidence_id,generation_id,
            visible_to,parse_revision,normalized_text,locator);
        CREATE TABLE memories(tenant_id,user_id,memory_id,generation_id,visible_to,lifecycle_state);
        CREATE TABLE support(tenant_id,user_id,memory_id,passage_id,evidence_id,support_kind,span);
        INSERT INTO memories VALUES ('t','u','linked','gen',NULL,'active'),
            ('t','u','independent','gen',NULL,'active');
        INSERT INTO sources VALUES ('t','u','turn',1,'active','interaction'),
            ('t','u','report',3,'active','evidence_resource');
        INSERT INTO source_versions
            SELECT tenant_id,user_id,source_id,active_version,status FROM sources;
        INSERT INTO evidence VALUES ('t','u','user','turn',1,'active',1,NULL),
            ('t','u','assistant','turn',1,'active',1,NULL),
            ('t','u','original','report',3,'active',0,NULL);
        INSERT INTO passages VALUES ('t','u','plain','user','gen',NULL,1,'I know','{}');
        INSERT INTO support VALUES ('t','u','independent','plain','user','source','{}');
        """)
        for kind, role, quote in [
            ("source", "assistant", "Your father qualified."),
            ("subject", "user", "This concerns my father."),
            ("resource", "original", "Qualified."),
        ]:
            locator = (
                {"source_id": "report", "source_version": 3, "page": 3}
                if kind == "resource"
                else {
                    "role": role,
                    "support_only": True,
                    "subject_scope": "other",
                    "message_id": role,
                    "source_id": "turn",
                    "source_version": 1,
                }
            )
            span = {**locator, "passage_id": kind, "quote": quote, "parse_revision": 1}
            connection.execute(
                "INSERT INTO passages VALUES ('t','u',?,?,'gen',NULL,1,?,?)",
                (kind, role, quote, json.dumps(locator)),
            )
            connection.execute(
                "INSERT INTO support VALUES ('t','u','linked',?,?,?,?)",
                (kind, role, kind, json.dumps(span)),
            )
        yield connection


def sqlite_sql(query):
    sql = query.replace("OFFSET 0", "LIMIT -1 OFFSET 0")
    sql = sql.replace("HAVING count(*)", "GROUP BY sp.memory_id HAVING count(*)")
    sql = sql.replace("bool_and(", "min(").replace("bool_or(", "max(")
    # SQLite extracts JSON integers and booleans as numbers, PostgreSQL as text.
    sql = sql.replace("='true'", "=1")
    sql = sql.replace("sp.span @> p.locator", "contains_locator(sp.span,p.locator)")
    for column in ("source_version", "parse_revision"):
        sql = sql.replace(f"sp.span->>'{column}'", f"CAST(sp.span->>'{column}' AS text)")
    return sql


def readable(db):
    return {row[2] for row in db.execute(sqlite_sql(_ELIGIBLE_MEMORIES))}


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE sources SET active_version=4 WHERE source_id='report'",
        "UPDATE source_versions SET status='excluded' WHERE source_id='report'",
        "UPDATE passages SET parse_revision=2 WHERE passage_id='resource'",
        """UPDATE passages SET locator='{"page":4}' WHERE passage_id='resource'""",
        "UPDATE passages SET normalized_text='Unverified' WHERE passage_id='resource'",
        "UPDATE passages SET visible_to=1 WHERE passage_id='subject'",
        "UPDATE evidence SET learning_eligible=0 WHERE evidence_id='assistant'",
        "UPDATE evidence SET status='excluded' WHERE evidence_id='original'",
        "UPDATE support SET user_id='other' WHERE support_kind='resource'",
        "UPDATE support SET user_id='other' WHERE support_kind='subject'",
        "UPDATE support SET user_id='other' WHERE evidence_id='assistant'",
    ],
)
def test_every_dependency_is_required_without_hiding_independent_memory(db, change):
    assert readable(db) == {"independent", "linked"}
    db.execute(change)
    assert readable(db) == {"independent"}


@pytest.fixture
def units(db):
    db.executescript("""
    CREATE TABLE users(tenant_id,user_id,state);
    INSERT INTO users VALUES ('t','u','active');
    CREATE TABLE insights(tenant_id,user_id,insight_id,revision,generation_id,visible_to,subtype);
    INSERT INTO insights VALUES ('t','u','parent',1,'gen',NULL,'experiences');
    CREATE TABLE insight_support(tenant_id,user_id,insight_id,insight_revision,
        memory_id,support_revision);
    INSERT INTO insight_support SELECT 't','u','parent',1,memory_id,1 FROM memories;
    CREATE TABLE search_units(tenant_id,user_id,unit_id,memory_id,generation_id,kind,origin,
        passage_id,insight_id,insight_revision,content_text);
    INSERT INTO search_units
        SELECT 't','u',memory_id,memory_id,'gen','fact','memory',NULL,NULL,NULL,'claim'
        FROM memories;
    INSERT INTO search_units
        VALUES ('t','u','parent',NULL,'gen','insight','memory',NULL,'parent',1,'synthesis');
    """)
    db.execute("ALTER TABLE search_units ADD COLUMN locator DEFAULT '{}'")
    db.execute("""UPDATE search_units SET locator='{"support_only":true}' WHERE unit_id='linked'""")
    return db


def test_profile_includes_only_self_attributions_even_through_insights(units):
    db = units
    query = sqlite_sql(ELIGIBLE_PROFILE_UNITS_SQL)
    assert {row[0] for row in db.execute(query)} == {"independent"}
    db.execute("UPDATE support SET span=replace(span, 'other', 'self')")
    assert {row[0] for row in db.execute(query)} == {"independent"}
    db.execute("UPDATE passages SET locator=replace(locator, 'other', 'self')")
    assert {row[0] for row in db.execute(query)} == {"independent", "linked", "parent"}
    db.execute("UPDATE passages SET parse_revision=2 WHERE passage_id='resource'")
    assert {row[0] for row in db.execute(query)} == {"independent"}


@pytest.mark.parametrize(
    ("quote", "claim", "expected"),
    [
        ("Qualified.", "A qualifying result.", []),
        ("Qualified in 2024.", "He qualified.", []),
        ("Completed.", "He finished.", ["insight"]),
    ],
)
def test_an_echo_of_the_same_original_cannot_create_an_insight(db, quote, claim, expected):
    from types import SimpleNamespace

    from test_memory_repair import RepairStore

    from oam.indexing.consolidation import _publish_group
    from oam.indexing.extraction import InsightAction

    db.execute("ALTER TABLE memories ADD COLUMN canonical_claim DEFAULT 'He qualified.'")
    db.execute("INSERT INTO memories VALUES ('t','u','second','gen',NULL,'active',?)", (claim,))
    db.execute(
        "INSERT INTO support VALUES ('t','u','second','resource','original','resource',?)",
        (json.dumps({"quote": quote}),),
    )
    store = RepairStore({})
    store.key = ("t", "u")
    mids = ["linked", "second"]
    base_execute = store.connection.execute

    def execute(query, parameters=()):
        if "WITH eligible AS" in query:
            return SimpleNamespace(fetchall=lambda: [(mid,) for mid in mids])
        if "FROM support " in query:
            return db.execute(
                query.replace("=ANY(%s)", " IN (?,?)").replace("%s", "?"),
                (*parameters[:2], *parameters[2]),
            )
        return base_execute(query, parameters)

    store.connection.execute = execute
    action = InsightAction(
        action="CREATE",
        target_id=None,
        seed_ids=mids,
        support_ids=mids,
        title="Result",
        retrieval_text=None,
        text="A summary.",
        subtype="general_insights",
    )
    store.source.update(source_id="turn", source_version=1)
    _publish_group(
        store,
        store.connection,
        facts=[SimpleNamespace(id=mid) for mid in mids],
        seeds=mids,
        targets=[],
        prepared=[(action, [0.1])],
        digest=b"test",
    )
    assert [unit["kind"] for unit in store.units] == expected


def test_later_extraction_receives_only_independently_supported_references(units):
    from oam.indexing.references import eligible_reference_ids

    class Read:
        def execute(self, query, params):
            return units.execute(
                sqlite_sql(query).replace("=ANY(%(ids)s)", " IN (?,?)"), params["ids"]
            )

    assert eligible_reference_ids(Read(), "gen", ["independent", "linked"]) == {"independent"}
