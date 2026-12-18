"""Exercise entity name revisions against distinct, eligible user facts."""

import pytest
from test_core_http import core_database as core_database
from test_recall_repository import add_fact
from test_recall_repository import recall_database as recall_database

from oam.config import load_config
from oam.indexing.entities import EntityRepository
from oam.paths import default_config_path

pytestmark = pytest.mark.integration


def position(connection, memory_id, seq, role="user"):
    connection.execute("UPDATE evidence SET accepted_seq=%s WHERE evidence_id=%s", (seq, memory_id))
    connection.execute(
        "UPDATE search_units SET locator=locator||jsonb_build_object('role',%s::text) "
        "WHERE unit_id=%s",
        (role, memory_id),
    )


def initial(connection, authority):
    repo = EntityRepository(
        connection,
        load_config(default_config_path()).config,
        generation_id="generation",
        key=(authority.tenant_id, authority.user_id),
    )
    quote = "The violinist is called Mira."
    add_fact(connection, authority, "first", quote)
    position(connection, "first", 1)
    repo.publish_fact(
        "first",
        ("violinist", "Mira"),
        quote,
        aliases=({"canonical_name": "violinist", "alias": "Mira", "quote": quote},),
    )
    return repo


def change(repo, connection, authority, prior="first", role="user", offered=None):
    source = "I was wrong about Mira. The violinist is actually called Mika."
    add_fact(connection, authority, "corrected", source)
    position(connection, "corrected", 51, role)
    name = offered or repo._rows("SELECT name_id FROM entity_names WHERE name_text='Mira'")[0]
    mentions = tuple(
        dict(
            name=spelling,
            object="music",
            quote=spelling,
            span=(source.index(spelling), source.index(spelling) + len(spelling)),
            **fields,
        )
        for spelling, fields in (
            ("Mira", dict(decision="same", reference_id=prior, reference_name_id=name["name_id"])),
            ("Mika", dict(decision="new")),
        )
    )
    return repo.publish_fact(
        "corrected",
        (),
        source,
        entity_mentions=mentions,
        candidates=({"name": "Mira", "name_id": name["name_id"], "reference_id": prior},),
        name_change=dict(kind="correction", old="Mira", new="Mika", object="music", quote=source),
    )


def test_correct_registered_alias_without_reasserting_mistake(recall_database):
    connection, authority = recall_database
    repo = initial(connection, authority)
    who = repo._exact("Mira")[0]["entity_id"]
    connection.execute("SET LOCAL ROLE oam_content")
    assert change(repo, connection, authority) == (who,)
    assert repo.diagnostics == []
    assert repo._exact("Mika")[0]["entity_id"] == who
    assert connection.execute(
        "SELECT name_text FROM entity_name_support "
        "JOIN entity_names USING(tenant_id,user_id,name_id) "
        "WHERE memory_id='corrected'"
    ).fetchall() == [("Mika",)]
    assert connection.execute(
        "SELECT locator->'name_change'->>'prior_memory_id', locator->'name_change'->>'new' "
        "FROM search_units WHERE unit_id='corrected'"
    ).fetchone() == ("first", "Mika")
    assert connection.execute(
        "SELECT target_id FROM unit_links WHERE source_id='corrected' AND kind='updates'"
    ).fetchall() == [("first",)]
    names = repo.reference_entities(
        ["first"], preferred_name_ids=(repo._exact("Mira")[0]["name_id"],)
    )
    old = next(n for n in names["first"] if n["name"] == "Mira")
    assert old["corrected_to"] == "Mika"
    connection.execute("RESET ROLE")
    connection.execute("UPDATE evidence SET learning_eligible=false WHERE evidence_id='corrected'")
    assert not repo._exact("Mika")
    assert all("corrected_to" not in n for n in repo.reference_entities(["first"])["first"])


@pytest.mark.parametrize("case", ["collision", "assistant", "withdrawn", "wrong_owner"])
def test_no_name_change_without_exclusive_live_binding(recall_database, case):
    connection, authority = recall_database
    repo = initial(connection, authority)
    if case in ("collision", "wrong_owner"):
        name = "Mika" if case == "collision" else "Another"
        add_fact(connection, authority, "other", name)
        position(connection, "other", 2)
        repo.publish_fact("other", (name,), name)
    elif case == "withdrawn":
        connection.execute("UPDATE evidence SET learning_eligible=false WHERE evidence_id='first'")
    before = repo._exact("Mika")
    assert not change(
        repo,
        connection,
        authority,
        prior="other" if case == "wrong_owner" else "first",
        role="assistant" if case == "assistant" else "user",
    )
    assert repo._exact("Mika") == before
    assert repo.diagnostics
    assert not connection.execute(
        "SELECT 1 FROM unit_entities WHERE unit_id='corrected'"
    ).fetchall()
    assert not connection.execute("SELECT 1 FROM unit_links WHERE source_id='corrected'").fetchall()


def test_namesake_after_reference_freeze_blocks_correction(recall_database):
    connection, authority = recall_database
    repo = initial(connection, authority)
    (offered,) = repo._exact("Mira")
    add_fact(connection, authority, "newcomer", "Another Mira arrived.")
    position(connection, "newcomer", 12)
    repo._new_identity("newcomer", "Mira", "Mira", object_key="other")
    assert len(repo._exact("Mira")) == 2
    assert not change(repo, connection, authority, offered=offered)
    assert not repo._exact("Mika")
    assert repo.diagnostics == ["unresolved_name_change"]
    assert not connection.execute("SELECT 1 FROM unit_links WHERE source_id='corrected'").fetchall()
