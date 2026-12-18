"""Historical name lookup and current labels share eligible fact support."""

import pytest
from psycopg.types.json import Jsonb
from test_core_http import core_database as core_database
from test_entity_graph import alias_history
from test_recall_repository import add_fact
from test_recall_repository import recall_database as recall_database

from oam.db.inspection import SourceInspector
from oam.db.inspection_entities import entity_graph, get_entity_memories, list_entities
from oam.indexing.entities import EntityRepository

pytestmark = pytest.mark.integration


def test_names_follow_source_order_and_keep_former_evidence(recall_database):
    connection, authority = recall_database
    recall, _, entity_id = alias_history(connection, authority)
    key = authority.tenant_id, authority.user_id
    repository = EntityRepository(connection, recall.config, generation_id="generation", key=key)
    add_fact(connection, authority, "other", "Nova Research is another company.")
    (other,) = repository.publish_fact(
        "other", ("Nova Research",), "Nova Research is another company."
    )

    def change(memory_id, seq, kind, prior, old, new):
        quote = f"{kind} from {old} to {new}"
        add_fact(connection, authority, memory_id, quote)
        old_id = connection.execute(
            "SELECT name_id FROM unit_entities WHERE entity_id=%s AND unit_id=%s",
            (entity_id, prior),
        ).fetchone()[0]
        new_id = repository._add_name(entity_id, new, "canonical")
        repository._support(new_id, memory_id, quote)
        mentions = Jsonb(
            [
                {"name": old, "name_id": old_id, "kind": "canonical", "quote": old},
                {"name": new, "name_id": new_id, "kind": "canonical", "quote": new},
            ]
        )
        connection.execute(
            "INSERT INTO unit_entities(tenant_id,user_id,unit_id,entity_key,entity_id,name_id,"
            "observed_mention,mention_quote,generation_id,source_mentions) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'generation',%s)",
            (*key, memory_id, new, entity_id, new_id, new, quote, mentions),
        )
        locator = {
            "name_change": dict(
                kind=kind,
                entity_id=entity_id,
                old_name_id=old_id,
                new_name_id=new_id,
                prior_memory_id=prior,
                old=old,
                new=new,
            )
        }
        connection.execute(
            "UPDATE search_units SET locator=locator || %s WHERE unit_id=%s",
            (Jsonb(locator), memory_id),
        )
        connection.execute(
            "UPDATE evidence SET accepted_seq=%s WHERE evidence_id=%s", (seq, memory_id)
        )
        connection.execute(
            "INSERT INTO unit_links VALUES (%s,%s,%s,%s,'updates',1)", (*key, memory_id, prior)
        )

    change("z", 2, "correction", "definition", "Nova Research", "Zenith Research")
    change("a", 3, "rename", "z", "Zenith Research", "Vega Research")
    page = list_entities(connection, authority, query="Nova Research")
    assert {row["entity_id"]: row["name"] for row in page["items"]} == {
        entity_id: "Vega Research",
        other: "Nova Research",
    }
    assert (
        entity_graph(connection, authority, query="Zenith")["nodes"][0]["name"] == "Vega Research"
    )
    detail = get_entity_memories(connection, authority, entity_id)
    assert detail["original_names"] == ["Vega Research"]
    assert detail["aliases"] == ["NR"]
    assert {item["memory_id"] for item in detail["items"]} == {
        "definition",
        "seed",
        "continuation",
        "z",
        "a",
    }
    assert all("name_change" not in item["locator"] for item in detail["items"])
    inspector = SourceInspector()
    memory = inspector.get_memory(connection, authority, "z", kind="fact")
    assert memory["entities"][0]["name"] == "Vega Research"
    assert {r["entity_name"] for r in memory["relationships"] if r["kind"] == "shared_entity"} == {
        "Vega Research"
    }
    page = inspector.list_memories(
        connection, authority, after=None, source_id="definition", limit=1
    )
    assert page["items"][0]["entities"][0]["name"] == "Vega Research"
    connection.execute("UPDATE evidence SET learning_eligible=false WHERE evidence_id='a'")
    assert list_entities(connection, authority, query="Vega")["total"] == 0
    detail = get_entity_memories(connection, authority, entity_id)
    assert detail["name"] == "Zenith Research"
    assert detail["original_names"] == ["Zenith Research"]
    connection.execute("UPDATE evidence SET learning_eligible=false WHERE evidence_id='definition'")
    detail = get_entity_memories(connection, authority, entity_id)
    assert detail["name"] == "Zenith Research"
    assert detail["aliases"] == []
    assert detail["original_names"] == ["Zenith Research"]
    connection.execute("UPDATE evidence SET learning_eligible=true WHERE evidence_id='definition'")
    connection.execute("UPDATE sources SET status='deleted' WHERE source_id='z'")
    detail = get_entity_memories(connection, authority, entity_id)
    assert detail["name"] == "Nova Research"
    assert detail["original_names"] == ["Nova Research"]
    assert detail["aliases"] == ["NR"]
