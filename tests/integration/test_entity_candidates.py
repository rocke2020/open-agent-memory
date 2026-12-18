"""Eligible per-name candidates offer identity context without resolving it."""

from pathlib import Path

import pytest
from test_recall_repository import add_fact
from test_recall_repository import recall_database as _recall_database

from oam.config import load_config
from oam.indexing.entities import EntityRepository

pytestmark = pytest.mark.integration
recall_database = _recall_database


def candidate_history(connection, authority):
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    definition = "Nova Research, also called NR, opened a laboratory."
    add_fact(connection, authority, "definition", definition, direction=-1.0)
    repository = EntityRepository(
        connection, config, generation_id="generation", key=(authority.tenant_id, authority.user_id)
    )
    identity = repository.publish_fact(
        "definition",
        ("Nova Research",),
        definition,
        aliases=(
            {
                "canonical_name": "Nova Research",
                "alias": "NR",
                "quote": "Nova Research, also called NR",
            },
        ),
    )[0]
    return config, repository, identity


def test_alias_name_can_propose_its_supporting_fact_without_semantic_similarity(recall_database):
    from oam.indexing.entity_candidates import eligible_entity_name_candidates

    connection, authority = recall_database
    config, _, identity = candidate_history(connection, authority)

    rows = eligible_entity_name_candidates(
        connection,
        config,
        generation_id="generation",
        text="I joined NR in June.",
        excluded_source_id="new-source",
    )

    assert [row["entity_id"] for row in rows] == [identity]
    assert rows[0]["names"][0]["name"] == "NR"
    assert rows[0]["names"][0]["memory_id"] == "definition"
    assert rows[0]["names"][0]["quote"] == "Nova Research, also called NR"


def extraction_store(connection, authority, config, text, *, max_facts=2):
    from contextlib import contextmanager
    from datetime import UTC, datetime, timedelta

    from oam.db.context import bind_user
    from oam.indexing.store import IndexStore
    from oam.workers.claims import ClaimedWork

    add_fact(connection, authority, "new-source", text)
    key = (authority.tenant_id, authority.user_id)
    connection.execute(
        "INSERT INTO principals(tenant_id,principal_id,role,state) "
        "VALUES (%s,'worker','reader','active')",
        (authority.tenant_id,),
    )
    connection.execute(
        "INSERT INTO operations(tenant_id,user_id,operation_id,principal_id,source_id,"
        "source_version,kind,schema_version,status) "
        "VALUES (%s,%s,'op','worker','new-source',1,'retain',1,'running')",
        key,
    )
    connection.execute(
        "INSERT INTO work_units(tenant_id,user_id,work_unit_id,operation_id,stage,input_digest,"
        "generation_id,status,owner_id,fence,lease_expires_at,attempts_remaining) "
        "VALUES (%s,%s,'work','op','index_source',%s,'generation','running','worker',1,"
        "clock_timestamp()+interval '1 hour',1)",
        (*key, b"d" * 32),
    )
    connection.execute(
        "INSERT INTO attempts(tenant_id,user_id,work_unit_id,attempt_id,"
        "ordinal,owner_id,fence,disposition) "
        "VALUES (%s,%s,'work','attempt',1,'worker',1,'claimed')",
        key,
    )

    class RollbackStore(IndexStore):
        @contextmanager
        def transaction(self):
            bind_user(connection, authority)
            yield connection

    store = object.__new__(RollbackStore)
    store.key = key
    store.authority = authority
    store.worker_id = "worker"
    store.generation_id = "generation"
    store.claim = ClaimedWork(
        *key, "work", "op", "index_source", "attempt", 1, datetime.now(UTC) + timedelta(hours=1)
    )
    store.source = {
        "source_id": "new-source",
        "source_version": 1,
        "input_digest": b"d" * 32,
        "policy_epoch": 0,
    }
    store.config = config.model_copy(
        update={
            "extraction": config.extraction.model_copy(update={"reference_max_facts": max_facts})
        }
    )
    return store


def test_lexical_alias_reference_survives_full_dense_pool_in_frozen_input(recall_database):
    from oam.indexing.references import freeze_extraction_references

    connection, authority = recall_database
    config, _, _ = candidate_history(connection, authority)
    for memory_id, direction in (("a_distractor", 0.8), ("b_distractor", 0.4)):
        add_fact(
            connection,
            authority,
            memory_id,
            "An unrelated nearby semantic fact.",
            direction=direction,
        )
    text = "I joined NR in June."
    store = extraction_store(connection, authority, config, text)
    vector = (0.8, 0.6) + (0.0,) * (config.index.embedding_dimensions - 2)

    references = freeze_extraction_references(store, "new-source", vector, {"text": text})

    assert [reference["id"] for reference in references] == ["definition", "a_distractor"]
    assert any(name["name"] == "NR" for name in references[0]["entities"])


def test_matching_homonyms_remain_distinct_candidate_identities(recall_database):
    from oam.indexing.entity_candidates import eligible_entity_name_candidates

    connection, authority = recall_database
    config, entities, _ = candidate_history(connection, authority)
    ids = set()
    for memory_id, text in (
        ("coworker", "Alex is my coworker."),
        ("teacher", "Another Alex teaches swimming."),
    ):
        add_fact(connection, authority, memory_id, text)
        ids.update(entities.publish_fact(memory_id, ("Alex",), text))

    candidates = eligible_entity_name_candidates(
        connection,
        config,
        generation_id="generation",
        text="I met Alex again.",
        excluded_source_id="new-source",
    )

    assert {row["entity_id"] for row in candidates} == ids
    assert {row["names"][0]["memory_id"] for row in candidates} == {"coworker", "teacher"}


def test_more_matched_aliases_do_not_inflate_entity_rank_or_crowd_other_identity(recall_database):
    from oam.indexing.entity_candidates import eligible_entity_name_candidates

    connection, authority = recall_database
    config, entities, identity = candidate_history(connection, authority)
    config = config.model_copy(
        update={
            "index": config.index.model_copy(
                update={"entity_resolution_candidates": 2, "entity_search_names_per_entity": 2}
            )
        }
    )
    add_fact(connection, authority, "other", "NR Operations hired a technician.")
    other = entities.publish_fact("other", ("NR Operations",), "NR Operations hired a technician.")[
        0
    ]
    before = eligible_entity_name_candidates(
        connection, config, generation_id="generation", text="NR", excluded_source_id="new-source"
    )
    initial_rank = next(row["rank"] for row in before if row["entity_id"] == identity)
    aliases = tuple(
        {
            "canonical_name": "Nova Research",
            "alias": name,
            "quote": f"Nova Research is also called {name}.",
        }
        for name in ("NR lab", "NR institute", "NR workshop", "NR research")
    )
    text = " ".join(assertion["quote"] for assertion in aliases)
    add_fact(connection, authority, "more-names", text)
    entities.publish_fact(
        "more-names",
        ("Nova Research",),
        text,
        aliases=aliases,
        references=({"name": "Nova Research", "reference_id": "definition", "quote": text},),
    )

    after = eligible_entity_name_candidates(
        connection, config, generation_id="generation", text="NR", excluded_source_id="new-source"
    )

    assert {row["entity_id"] for row in after} == {identity, other}
    assert next(row["rank"] for row in after if row["entity_id"] == identity) == initial_rank
    assert all(len(row["names"]) <= 2 for row in after)


def test_revoked_alias_support_is_excluded_before_entity_candidate_cap(recall_database):
    from oam.indexing.entity_candidates import eligible_entity_name_candidates

    connection, authority = recall_database
    config, entities, _ = candidate_history(connection, authority)
    config = config.model_copy(
        update={"index": config.index.model_copy(update={"entity_resolution_candidates": 1})}
    )
    add_fact(connection, authority, "visible", "NR Operations hired a technician.")
    visible = entities.publish_fact(
        "visible", ("NR Operations",), "NR Operations hired a technician."
    )[0]
    connection.execute(
        "UPDATE evidence SET learning_eligible=false WHERE tenant_id=%s AND user_id=%s "
        "AND evidence_id='definition'",
        (authority.tenant_id, authority.user_id),
    )

    rows = eligible_entity_name_candidates(
        connection,
        config,
        generation_id="generation",
        text="NR Nova Research",
        excluded_source_id="new-source",
    )

    assert [row["entity_id"] for row in rows] == [visible]


def test_candidate_names_preserve_owner_scope_across_generations_and_sources(recall_database):
    from oam.auth.credentials import AuthorizedUser
    from oam.db.context import bind_user
    from oam.indexing.entity_candidates import eligible_entity_name_candidates

    connection, authority = recall_database
    config, _, identity = candidate_history(connection, authority)
    config = config.model_copy(
        update={"index": config.index.model_copy(update={"entity_resolution_candidates": 1})}
    )
    for tenant, user in (
        (authority.tenant_id + "-foreign", "scope"),
        (authority.tenant_id, "foreign"),
    ):
        if tenant != authority.tenant_id:
            connection.execute(
                "INSERT INTO tenants(tenant_id,state) VALUES (%s,'active')", (tenant,)
            )
        connection.execute(
            "INSERT INTO users(tenant_id,user_id,subject,namespace,lifetime,index_generation_id) "
            "VALUES (%s,%s,'synthetic','test','persistent','generation')",
            (tenant, user),
        )
        foreign = AuthorizedUser("key", tenant, "reader", user, frozenset({"memory:read"}))
        candidate_history(connection, foreign)
    bind_user(connection, authority)

    rows = eligible_entity_name_candidates(
        connection, config, generation_id="generation", text="NR", excluded_source_id="new-source"
    )

    assert [row["entity_id"] for row in rows] == [identity]
    assert [
        row["entity_id"]
        for row in eligible_entity_name_candidates(
            connection,
            config,
            generation_id="old-generation",
            text="NR",
            excluded_source_id="new-source",
        )
    ] == [identity]
    assert [
        row["entity_id"]
        for row in eligible_entity_name_candidates(
            connection,
            config,
            generation_id="generation",
            text="NR",
            excluded_source_id="definition",
        )
    ] == [identity]


def test_unfinished_freeze_removes_revoked_alias_metadata_without_reselecting(recall_database):
    from oam.indexing.references import freeze_extraction_references

    connection, authority = recall_database
    config, entities, _ = candidate_history(connection, authority)
    seed = "Nova Research, the organization I mentioned, moved its laboratory."
    add_fact(connection, authority, "a_seed", seed)
    entities.publish_fact(
        "a_seed",
        ("Nova Research",),
        seed,
        references=({"name": "Nova Research", "reference_id": "definition", "quote": seed},),
    )
    text = "I joined NR."
    store = extraction_store(connection, authority, config, text)
    vector = (1.0,) + (0.0,) * (config.index.embedding_dimensions - 1)
    references = freeze_extraction_references(store, "new-source", vector, {"text": text})
    assert [ref["id"] for ref in references] == ["definition", "a_seed"]
    assert any(name["name"] == "NR" for name in references[1]["entities"])
    connection.execute(
        "UPDATE evidence SET learning_eligible=false WHERE tenant_id=%s AND user_id=%s "
        "AND evidence_id='definition'",
        store.key,
    )

    retried = freeze_extraction_references(store, "new-source", vector, {"text": text})

    assert [ref["id"] for ref in retried] == ["a_seed"]
    assert {name["name"] for name in retried[0]["entities"]} == {"Nova Research"}


@pytest.mark.parametrize("stage_key", ["extract:new-source", "extract:new-source:recipe=old"])
def test_completed_extraction_reuses_exact_frozen_context_after_support_changes(
    recall_database, stage_key
):
    from psycopg.types.json import Jsonb

    from oam.indexing.references import freeze_extraction_references
    from oam.indexing.store import input_digest

    connection, authority = recall_database
    config, _, _ = candidate_history(connection, authority)
    text = "I joined NR."
    inputs = {"text": text}
    store = extraction_store(connection, authority, config, text)
    vector = (1.0,) + (0.0,) * (config.index.embedding_dimensions - 1)
    references = freeze_extraction_references(store, "new-source", vector, inputs)
    connection.execute(
        "INSERT INTO index_stage_results(tenant_id,user_id,source_id,source_version,"
        "generation_id,stage_key,input_digest,output,work_unit_id,attempt_id) "
        "VALUES (%s,%s,'new-source',1,'generation',%s,%s,%s,'work','attempt')",
        (
            *store.key,
            stage_key,
            input_digest({**inputs, "reference_facts": references}),
            Jsonb({"outcome": "facts"}),
        ),
    )
    connection.execute(
        "UPDATE evidence SET learning_eligible=false WHERE tenant_id=%s AND user_id=%s "
        "AND evidence_id='definition'",
        store.key,
    )

    assert freeze_extraction_references(store, "new-source", vector, inputs) == references


def test_unchanged_unfinished_freeze_keeps_selected_name_preference(recall_database):
    from oam.indexing.references import freeze_extraction_references

    connection, authority = recall_database
    config, _, _ = candidate_history(connection, authority)
    config = config.model_copy(
        update={"index": config.index.model_copy(update={"entity_search_names_per_entity": 1})}
    )
    chosen = connection.execute(
        "SELECT name_text FROM entity_names WHERE tenant_id=%s AND user_id=%s "
        "ORDER BY name_id DESC LIMIT 1",
        (authority.tenant_id, authority.user_id),
    ).fetchone()[0]
    text = f"I joined {chosen}."
    store = extraction_store(connection, authority, config, text, max_facts=1)
    vector = (1.0,) + (0.0,) * (config.index.embedding_dimensions - 1)
    inputs = {"text": text}
    original = freeze_extraction_references(store, "new-source", vector, inputs)
    assert original[0]["entities"][0]["name"] == chosen

    assert freeze_extraction_references(store, "new-source", vector, inputs) == original


@pytest.mark.parametrize("name", ["Alex", "小满"])
def test_homonyms_offer_first_user_witness_without_changing_unique_latest(recall_database, name):
    from oam.indexing.entity_candidates import eligible_entity_name_candidates
    from oam.indexing.extraction import pack_reference_facts
    from oam.indexing.references import freeze_extraction_references

    connection, authority = recall_database
    config, entities, _ = candidate_history(connection, authority)
    objects = {}

    def witnesses():
        rows = eligible_entity_name_candidates(
            connection,
            config,
            generation_id="generation",
            text=name,
            excluded_source_id="new-source",
        )
        return {row["entity_id"]: row["names"][0]["memory_id"] for row in rows}

    for day, (memory, owner, detail) in enumerate(
        (
            ("guess", "one", "might visit"),
            ("teacher", "one", "teaches swimming"),
            ("visit", "one", "visited yesterday"),
            ("chef", "two", "is the new chef"),
            *((f"call-{i}", "two", f"called at {i}") for i in range(20)),
        ),
        1,
    ):
        text = f"{name} {detail}."
        add_fact(
            connection,
            authority,
            memory,
            text,
            direction=-1.0 if memory in {"teacher", "chef"} else 1.0,
        )
        connection.execute(
            "UPDATE search_units SET mentioned_at=%s, "
            "locator=locator || jsonb_build_object('role',%s::text) WHERE unit_id=%s",
            (f"2026-01-{day:02d}", "assistant" if day == 1 else "user", memory),
        )
        [identity] = entities.publish_fact(
            memory,
            (),
            text,
            entity_mentions=(
                {
                    "name": name,
                    "quote": text,
                    "object": owner,
                    "span": [0, len(name)],
                    "decision": "different" if memory == "chef" else "new",
                    "different_from": ["one"] if memory == "chef" else [],
                },
            ),
            objects=objects,
        )
        if memory == "visit":
            first = identity
            assert witnesses() == {first: "visit"}
    assert first != identity
    expected = {first: "teacher", identity: "chef"}
    assert witnesses() == expected

    # Saturate dense proposals with plausible recent activity, including each
    # name's latest witness. Both older introductions must still reach the model.
    text = "Ａｌｅｘ called." if name == "Alex" else "小满来电了。"
    store = extraction_store(connection, authority, config, text, max_facts=3)
    inputs = {"center": {"text": text}}
    vector = (1.0,) + (0.0,) * (config.index.embedding_dimensions - 1)
    references = freeze_extraction_references(store, "new-source", vector, inputs)
    packed = pack_reference_facts(tuple(references), inputs, store.config)
    assert len(packed) == 3
    introductions = [r for r in packed if r["id"] in {"teacher", "chef"}]
    assert [r["id"] for r in introductions] == [expected[key] for key in sorted(expected)]
    assert len({r["entities"][0]["name_id"] for r in introductions}) == 2
    assert sum(len(r.get("entities", ())) for r in packed) == 2
    retry = freeze_extraction_references(store, "new-source", vector, inputs)
    assert pack_reference_facts(tuple(retry), inputs, store.config) == packed


def _namesake_history(connection, authority, name, statements):
    config, entities, _ = candidate_history(connection, authority)
    objects = {}
    for day, (memory, owner, text) in enumerate(statements, 1):
        add_fact(connection, authority, memory, text, direction=-1.0)
        connection.execute(
            "UPDATE search_units SET mentioned_at=%s, "
            "locator=locator || jsonb_build_object('role','user') WHERE unit_id=%s",
            (f"2026-04-{day:02d}", memory),
        )
        decision = "same" if owner in objects else "different" if objects else "new"
        offset = text.index(name)
        [identity] = entities.publish_fact(
            memory,
            (),
            text,
            objects=objects,
            entity_mentions=(
                dict(
                    name=name,
                    quote=name,
                    object=owner,
                    decision=decision,
                    span=[offset, offset + len(name)],
                ),
            ),
        )
        assert objects[owner]["entity_id"] == identity
    return config, entities, objects


@pytest.mark.parametrize(
    "name,detail",
    [
        ("Rory", "Rory is my architect, not my physician."),
        ("小满", "小满是我妹妹，不是我的同事。"),
    ],
)
def test_distinguishing_source_precedes_earlier_vague_and_later_mislinked_activity(
    recall_database, name, detail
):
    from oam.indexing.extraction import pack_reference_facts
    from oam.indexing.references import freeze_extraction_references

    connection, authority = recall_database
    config, _, owners = _namesake_history(
        connection,
        authority,
        name,
        [
            ("early", "a", f"{name} called."),
            ("other", "b", f"{name} works at the clinic."),
            ("distinction", "a", detail),
            ("mistake", "a", f"{name} visited the clinic."),
        ],
    )
    text = f"{name} called again."
    store = extraction_store(connection, authority, config, text, max_facts=2)
    vector = (1.0,) + (0.0,) * (config.index.embedding_dimensions - 1)
    inputs = {"center": {"text": text}}

    def select():
        refs = freeze_extraction_references(store, "group", vector, inputs)
        return pack_reference_facts(tuple(refs), inputs, store.config)

    offers = select()
    assert {ref["id"]: ref["entities"][0]["name_id"] for ref in offers} == {
        "distinction": owners["a"]["name_id"],
        "other": owners["b"]["name_id"],
    }
    assert next(ref["text"] for ref in offers if ref["id"] == "distinction") == detail
    assert select() == offers


@pytest.mark.parametrize("resume", [False, True])
def test_same_revision_reference_cutoff_includes_earlier_chunk_only(recall_database, resume):
    from oam.indexing.references import freeze_extraction_references

    connection, authority = recall_database
    config, entities, _ = candidate_history(connection, authority)
    for memory, text in (
        ("earlier", "Nova Research moved."),
        ("current", "Pilot called."),
        ("future", "Pilot moved."),
    ):
        add_fact(connection, authority, memory, text)
        if memory == "earlier":
            entities.publish_fact(
                memory,
                ("Nova Research",),
                text,
                references=(
                    {"name": "Nova Research", "reference_id": "definition", "quote": text},
                ),
            )
        else:
            entities.publish_fact(memory, ("Pilot",), text)
    store = extraction_store(connection, authority, config, "Pilot met NR.", max_facts=8)
    for mid, msg, chunk in [
        ("earlier", 2, 0),
        ("current", 2, 1),
        ("future", 3, 0),
        ("definition", 4, 0),
    ]:
        connection.execute(
            "UPDATE search_units SET source_id='new-source',locator=locator || "
            "jsonb_build_object('message_index',%s::int,'passage_index',%s::int) WHERE unit_id=%s",
            (msg, chunk, mid),
        )
    inputs = {"text": "Pilot met NR."}
    vector = (1.0,) + (0.0,) * (config.index.embedding_dimensions - 1)
    if resume:
        old = freeze_extraction_references(store, "group", vector, inputs)
        assert "future" in {ref["id"] for ref in old}
    for _ in range(2):
        refs = freeze_extraction_references(store, "group", vector, inputs, before=(2, 1))
        assert [r["id"] for r in refs] == ["earlier"]
        assert [n["name"] for n in refs[0]["entities"]] == ["Nova Research"]


@pytest.mark.parametrize("cap", ["entity", "fact", "neither"])
def test_only_complete_identity_choices_are_exposed_even_on_dense_activity(recall_database, cap):
    from oam.indexing.extraction import pack_reference_facts
    from oam.indexing.references import freeze_extraction_references

    connection, authority = recall_database
    detail = "Robin is the surgeon, not my landlord."
    config, _, owners = _namesake_history(
        connection,
        authority,
        "Robin",
        [
            ("early", "a", "Robin called."),
            ("landlord", "b", "Robin owns my flat."),
            ("clarified", "a", detail),
            ("mislinked", "a", "Robin collected my rent."),
        ],
    )
    if cap == "entity":
        config = config.model_copy(
            update={"index": config.index.model_copy(update={"entity_resolution_candidates": 1})}
        )
    inputs = {"text": "Robin visited the flat."}
    store = extraction_store(
        connection, authority, config, inputs["text"], max_facts=1 if cap == "fact" else 8
    )
    vector = (-1.0,) + (0.0,) * (config.index.embedding_dimensions - 1)
    for _ in range(2):
        refs = freeze_extraction_references(store, "group", vector, inputs)
        packed = pack_reference_facts(tuple(refs), {"center": inputs}, store.config)
        observed = {
            r["id"]: n["name_id"]
            for r in packed
            for n in r.get("entities", ())
            if n["name"] == "Robin"
        }
        if cap == "neither":
            assert {"mislinked", "early"} <= {r["id"] for r in packed}
            assert observed == {
                "landlord": owners["b"]["name_id"],
                "clarified": owners["a"]["name_id"],
            }
        else:
            assert not observed


@pytest.mark.parametrize(
    "detail,expected",
    [
        ("Kim is my partner, not my agent.", "later"),
        ("Kim is not visiting today.", "intro"),
        ("Kim is my sister.", "later"),
        ("小河是我弟弟。", "later"),
        ("小河今天不是来开会的。", "intro"),
    ],
)
def test_rank_identifying_quote_even_when_summary_omits_it(recall_database, detail, expected):
    from oam.indexing.extraction import pack_reference_facts
    from oam.indexing.references import freeze_extraction_references

    connection, authority = recall_database
    name = "Kim" if detail.startswith("Kim") else "小河"
    first = f"{name} called."
    config, _, owners = _namesake_history(
        connection,
        authority,
        name,
        [("intro", "a", first), ("other", "b", f"{name} collects stamps."), ("later", "a", detail)],
    )
    connection.execute(
        "UPDATE search_units SET content_text=%s WHERE unit_id='later'", (name + " called again.",)
    )
    store = extraction_store(connection, authority, config, name, max_facts=2)
    inputs = {"center": {"text": name}}
    refs = freeze_extraction_references(store, "group", None, inputs, vectors=())
    offers = pack_reference_facts(tuple(refs), inputs, store.config)
    pair = [
        (r["id"], n["quote"])
        for r in offers
        for n in r.get("entities", ())
        if n["name_id"] == owners["a"]["name_id"]
    ]
    assert pair == [(expected, detail if expected == "later" else first)]
