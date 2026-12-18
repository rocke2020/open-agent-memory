import time

import pytest
from psycopg.types.json import Jsonb
from test_recall_repository import FixedModels, TransactionPool, add_fact
from test_recall_repository import recall_database as recall_database

from oam.config import load_config
from oam.contracts.search import SearchRequest
from oam.paths import default_config_path
from oam.retrieval.repository import RecallRepository
from oam.retrieval.service import RecallService

pytestmark = pytest.mark.integration
pytest_plugins = ["test_core_http"]


def _change(connection, authority, node, prior, text, seq, *, direction=-1.0):
    add_fact(connection, authority, node, text, with_original=True, direction=direction)
    change = {
        "entity_id": "one",
        "kind": "correction",
        "prior_memory_id": prior,
        "old_name_id": prior,
        "new_name_id": node,
        "old": prior,
        "new": node,
    }
    connection.execute(
        "UPDATE search_units SET locator=locator || %s WHERE tenant_id=%s AND unit_id=%s",
        (Jsonb({"name_change": change}), authority.tenant_id, node),
    )
    connection.execute(
        "UPDATE evidence SET accepted_seq=%s WHERE tenant_id=%s AND evidence_id=%s",
        (seq, authority.tenant_id, node),
    )
    connection.execute(
        "INSERT INTO unit_links VALUES (%s,%s,%s,%s,'updates',1)",
        (authority.tenant_id, authority.user_id, node, prior),
    )


def _search(connection, authority, mode, query, **overrides):
    config = load_config(default_config_path()).config
    service = RecallService(
        config,
        TransactionPool(connection),
        FixedModels(config.index.embedding_dimensions),
        generation_id="generation",
    )
    return service.search(
        authority,
        SearchRequest(
            query=query,
            recall_level=mode,
            overrides={
                "entity_semantic_graph": "off",
                "channel_candidates": 1,
                "personal_evidence_candidates": 0,
                "max_results": 2,
                "context_max_tokens": 1200,
                **overrides,
            },
        ),
    )


@pytest.mark.parametrize("mode", ["fast", "normal"])
def test_change_precedes_stale_fact_even_without_graph(recall_database, mode):
    connection, authority = recall_database
    add_fact(
        connection, authority, "Kit", "The violinist is Kit, sister of Leo.", with_original=True
    )
    _change(connection, authority, "Pia", "Kit", "I was mistaken about Kit. Her name is Pia.", 2)
    connection.execute("SET LOCAL ROLE oam_api")
    result = _search(connection, authority, mode, "violinist")
    assert "Her name is Pia" in result["context"]
    assert "sister of Leo" in result["context"]
    assert "name_change" not in str(result["items"])
    narrow = _search(connection, authority, mode, "violinist", max_results=1)
    assert {item["unit_id"] for item in narrow["items"]} == {"Pia", "Pia_passage"}
    cap = narrow["context_tokens"]
    bounded = _search(connection, authority, mode, "violinist", context_max_tokens=cap)
    assert bounded["context_tokens"] <= cap
    assert "Her name is Pia" in bounded["context"] and "sister of Leo" not in bounded["context"]


@pytest.mark.parametrize("mode", ["fast", "normal"])
def test_matched_passage_and_reverse_history(recall_database, mode):
    connection, authority = recall_database
    add_fact(
        connection,
        authority,
        "Kit",
        "The violinist is Kit, sister of Leo.",
        with_original=True,
        direction=-0.9,
    )
    _change(
        connection,
        authority,
        "Pia",
        "Kit",
        "I was mistaken about Kit. Her name is Pia.",
        2,
        direction=0.5,
    )
    reverse = _search(connection, authority, mode, "mistaken")
    assert "Her name is Pia" in reverse["context"]
    assert "sister of Leo" in reverse["context"]
    dimensions = connection.execute("SELECT embedding_dimensions FROM index_settings").fetchone()[0]
    connection.execute(
        "UPDATE search_units SET embedding=%s WHERE tenant_id=%s AND unit_id='Kit_passage'",
        (str([1.0] + [0.0] * (dimensions - 1)), authority.tenant_id),
    )
    result = _search(connection, authority, mode, "unmatched")
    assert "Her name is Pia" in result["context"]
    assert "sister of Leo" in result["context"]


def test_latest_eligible_name_follows_old_membership_only(recall_database):
    connection, authority = recall_database
    add_fact(
        connection, authority, "Kit", "The violinist is Kit.", with_original=True, direction=-1
    )
    add_fact(connection, authority, "friend", "Kit likes sailing.", with_original=True)
    _change(connection, authority, "Pia", "Kit", "I was mistaken about Kit. Her name is Pia.", 2)
    _change(connection, authority, "Ada", "Pia", "Pia is now called Ada.", 3)
    key = (authority.tenant_id, authority.user_id)
    for entity in ("one", "other"):
        connection.execute(
            "INSERT INTO entity_units(tenant_id,user_id,entity_id,generation_id,canonical_name)"
            " VALUES (%s,%s,%s,'generation','Kit')",
            (*key, entity),
        )
        connection.execute(
            "INSERT INTO entity_names(tenant_id,user_id,name_id,entity_id,name_text,"
            "name_key,name_kind,lexical_english,lexical_simple)"
            " VALUES (%s,%s,%s,%s,'Kit','kit','canonical','kit','kit')",
            (*key, "Kit" if entity == "one" else "Kit2", entity),
        )
    connection.execute(
        "INSERT INTO unit_entities(tenant_id,user_id,unit_id,entity_key,entity_id,"
        "name_id,observed_mention,mention_quote,generation_id) VALUES "
        "(%s,%s,'friend','kit','one','Kit','Kit','Kit','generation')",
        key,
    )

    def read():
        return _search(connection, authority, "fast", "sailing", max_results=1)["context"]

    assert "Ada" in read()
    paired = _search(connection, authority, "fast", "sailing")["context"]
    assert "Ada" in paired and "sailing" in paired
    connection.execute(
        "UPDATE evidence SET learning_eligible=false WHERE tenant_id=%s AND evidence_id='Kit'",
        (authority.tenant_id,),
    )
    assert "Ada" in read()
    connection.execute(
        "UPDATE evidence SET learning_eligible=false WHERE tenant_id=%s AND evidence_id='Ada'",
        (authority.tenant_id,),
    )
    assert "Pia" in read()
    connection.execute(
        "UPDATE unit_entities SET entity_id='other',name_id='Kit2' WHERE tenant_id=%s",
        (authority.tenant_id,),
    )
    assert "sailing" in read()


def test_name_pair_preserves_generation_time_filter_and_locator_privacy(recall_database):
    connection, authority = recall_database
    add_fact(connection, authority, "Kit", "The violinist is Kit.", with_original=True)
    _change(connection, authority, "Pia", "Kit", "I was mistaken about Kit. Her name is Pia.", 2)
    connection.execute(
        "UPDATE search_units SET mentioned_at='2026-01-06' WHERE tenant_id=%s AND unit_id='Kit'",
        (authority.tenant_id,),
    )
    connection.execute("SET LOCAL ROLE oam_api")
    config = load_config(default_config_path()).config
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)
    assert "name_change" not in repository.hydrate(["Pia"])[0]["locator"]
    assert repository.name_change_pairs(["Kit"], "generation")
    assert not repository.name_change_pairs(["Kit"], "another")
    request = SearchRequest(
        query="Kit",
        time_basis="mentioned",
        time_window={"start": "2026-01-01T00:00:00Z", "end": "2026-01-08T00:00:00Z"},
    )
    scoped = RecallRepository(
        connection, authority, config, deadline=time.monotonic() + 5, request=request
    )
    assert not scoped.name_change_pairs(["Kit"], "generation")


@pytest.mark.parametrize("mode", ["fast", "normal"])
def test_oversized_correction_cannot_leave_only_old_name(recall_database, mode):
    connection, authority = recall_database
    add_fact(connection, authority, "Kit", "The violinist is Kit.", with_original=True)
    _change(
        connection,
        authority,
        "Pia",
        "Kit",
        "I was mistaken about Kit. Her name is Pia." + " More detail." * 200,
        2,
    )
    connection.execute("SET LOCAL ROLE oam_api")
    result = _search(connection, authority, mode, "violinist", context_max_tokens=200)
    assert result["context_tokens"] <= 200
    assert "The violinist is Kit" not in result["context"]
