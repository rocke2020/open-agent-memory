"""Resolved recurring objects and namesakes through the existing SQL membership path."""

import pytest
from test_core_http import core_database as core_database
from test_extraction_references import reference_client as reference_client
from test_recall_repository import add_fact
from test_recall_repository import recall_database as recall_database

from oam.config import load_config
from oam.db.inspection_entities import get_entity_memories, list_entities
from oam.indexing.entities import EntityRepository
from oam.paths import default_config_path

pytestmark = pytest.mark.integration


def repository(connection, authority):
    return EntityRepository(
        connection,
        load_config(default_config_path()).config,
        generation_id="generation",
        key=(authority.tenant_id, authority.user_id),
    )


def name_support_reads(plan):
    own = (
        plan["Actual Rows"] * plan["Actual Loops"]
        if plan.get("Relation Name") == "entity_name_support"
        else 0
    )
    return own + sum(name_support_reads(child) for child in plan.get("Plans", ()))


@pytest.mark.parametrize("lookup", ("exact", "family", "reference"))
def test_name_lookup_does_not_scan_repeated_support(recall_database, monkeypatch, lookup):
    connection, authority = recall_database
    entities = repository(connection, authority)
    quote = "Nightly maintenance ran successfully."
    add_fact(connection, authority, "initial", quote)
    entities.publish_fact("initial", ("Nightly maintenance",), quote)
    identity = entities._exact("Nightly maintenance")[0]
    for number in range(16):
        memory_id = f"repeat-{number}"
        add_fact(connection, authority, memory_id, quote)
        entities._support(identity["name_id"], memory_id, quote)
    if lookup == "family":
        add_fact(connection, authority, "namesake", quote)

    connection.execute("SET LOCAL ROLE oam_content")
    read = entities._rows
    support_rows = []

    def explain(query, parameters):
        if lookup != "family" or "e.canonical_name,e.canonical_key" in query:
            plan = connection.execute(
                "EXPLAIN (ANALYZE, FORMAT JSON) " + query, parameters
            ).fetchone()
            support_rows.append(name_support_reads(plan[0][0]["Plan"]))
        return read(query, parameters)

    monkeypatch.setattr(entities, "_rows", explain)
    if lookup == "exact":
        assert entities._exact("NIGHTLY maintenance") == [identity]
    elif lookup == "family":
        entities._new_identity("namesake", "Nightly maintenance", quote, object_key="distinct")
        labels = connection.execute(
            "SELECT canonical_name FROM entity_units ORDER BY canonical_name"
        ).fetchall()
        assert labels == [("Nightly maintenance-1",), ("Nightly maintenance-2",)]
    else:
        references = ({"name": "Nightly maintenance", "reference_id": "initial"},)
        assert entities._reference("NIGHTLY maintenance", references) == identity
    expected_support_reads = {"exact": 1, "family": 2, "reference": 4}
    assert 0 < sum(support_rows) <= expected_support_reads[lookup]


def test_legacy_name_lookup_skips_support_for_already_labelled_entity(recall_database, monkeypatch):
    connection, authority = recall_database
    entities = repository(connection, authority)
    quote = "Nightly maintenance-1 ran successfully."
    add_fact(connection, authority, "labelled", quote)
    identity = entities._new_identity(
        "labelled", "Nightly maintenance-1", quote, object_key="existing"
    )
    for number in range(16):
        memory_id = f"repeat-{number}"
        add_fact(connection, authority, memory_id, quote)
        entities._support(identity["name_id"], memory_id, quote)
    for memory_id in ("first", "second"):
        add_fact(connection, authority, memory_id, "Nightly maintenance ran.")

    connection.execute("SET LOCAL ROLE oam_content")
    connection.execute("SET LOCAL join_collapse_limit=1")
    read = entities._rows
    legacy_support_reads = []

    def explain(query, parameters):
        if "e.canonical_key IS NULL" in query:
            plan = connection.execute(
                "EXPLAIN (ANALYZE, FORMAT JSON) " + query, parameters
            ).fetchone()
            legacy_support_reads.append(name_support_reads(plan[0][0]["Plan"]))
        return read(query, parameters)

    monkeypatch.setattr(entities, "_rows", explain)
    for memory_id in ("first", "second"):
        entities._new_identity(
            memory_id, "Nightly maintenance", "Nightly maintenance ran.", object_key=memory_id
        )
    labels = connection.execute(
        "SELECT canonical_name FROM entity_units ORDER BY canonical_name"
    ).fetchall()
    assert labels == [
        ("Nightly maintenance-1",),
        ("Nightly maintenance-2",),
        ("Nightly maintenance-3",),
    ]
    assert legacy_support_reads and sum(legacy_support_reads) == 0


def test_same_group_repeated_job_reuses_one_identity(recall_database):
    connection, authority = recall_database
    entities = repository(connection, authority)
    objects = {}
    identifiers = []
    for memory, quote in (
        ("first", "The daily-digest job ran on Monday."),
        ("second", "The daily-digest job ran on Tuesday."),
    ):
        add_fact(connection, authority, memory, quote, with_original=True)
        identifiers.append(
            entities.publish_fact(
                memory,
                (),
                quote,
                entity_mentions=(
                    {
                        "name": "daily-digest",
                        "quote": quote,
                        "object": "job",
                        "decision": "new",
                        "span": [4, 16],
                    },
                ),
                objects=objects,
            )
        )
    assert identifiers[0] == identifiers[1]
    page = list_entities(connection, authority)
    assert [(row["name"], row["memory_count"]) for row in page["items"]] == [("daily-digest", 2)]


def test_two_alex_in_one_fact_have_distinct_labels_and_original_spans(recall_database):
    connection, authority = recall_database
    quote = "Alex introduced another Alex."
    add_fact(connection, authority, "meeting", quote, with_original=True)
    entities = repository(connection, authority)
    ids = entities.publish_fact(
        "meeting",
        (),
        quote,
        entity_mentions=(
            {"name": "Alex", "quote": quote, "object": "left", "decision": "new", "span": [0, 4]},
            {
                "name": "Alex",
                "quote": quote,
                "object": "right",
                "decision": "different",
                "different_from": ["left"],
                "span": [24, 28],
            },
        ),
        objects={},
    )
    assert len(set(ids)) == 2
    page = list_entities(connection, authority)
    assert {row["name"] for row in page["items"]} == {"Alex-1", "Alex-2"}
    for entity_id, span in zip(ids, ([0, 4], [24, 28]), strict=True):
        detail = get_entity_memories(connection, authority, entity_id)
        assert detail["original_names"] == ["Alex"]
        assert detail["aliases"] == []
        chunk = detail["items"][0]["source_chunks"][0]
        assert chunk["text"] == quote
        assert chunk["mention_spans"] == [span]


@pytest.mark.parametrize("literal_first", [True, False])
def test_literal_suffix_collisions_never_merge_objects(recall_database, literal_first):
    connection, authority = recall_database
    entities, objects = repository(connection, authority), {}
    names = ("Alex-1", "Alex", "Alex") if literal_first else ("Alex", "Alex", "Alex-1")
    ids = []
    for index, name in enumerate(names):
        memory, quote = f"person-{index}", f"{name} is a distinct colleague number {index}."
        add_fact(connection, authority, memory, quote)
        ids.extend(
            entities.publish_fact(
                memory,
                (),
                quote,
                entity_mentions=(
                    {
                        "name": name,
                        "quote": quote,
                        "object": memory,
                        "decision": "different"
                        if name == "Alex" and "Alex" in names[:index]
                        else "new",
                        "different_from": list(objects) if index else [],
                        "span": [0, len(name)],
                    },
                ),
                objects=objects,
            )
        )
    assert len(set(ids)) == 3
    labels = [row["name"] for row in list_entities(connection, authority)["items"]]
    assert len(set(labels)) == 3
    assert set(labels) == (
        {"Alex-1", "Alex-2", "Alex-3"} if literal_first else {"Alex-1", "Alex-2", "Alex-1-1"}
    )


def test_unoffered_namesake_blocks_same_and_keeps_direct_fact(recall_database):
    connection, authority = recall_database
    entities = repository(connection, authority)
    for memory, quote in (("one", "Alex is a surgeon."), ("two", "Alex is a baker.")):
        add_fact(connection, authority, memory, quote)
        entities.publish_fact(memory, ("Alex",), quote)
    name = entities.reference_entities(["one"])["one"][0]
    quote = "Alex bought a bicycle."
    add_fact(connection, authority, "later", quote)
    result = entities.publish_fact(
        "later",
        (),
        quote,
        entity_mentions=(
            {
                "name": "Alex",
                "quote": quote,
                "object": "person",
                "decision": "same",
                "reference_id": "one",
                "reference_name_id": name["name_id"],
                "span": [0, 4],
            },
        ),
        candidates=({"name": "Alex", "reference_id": "one", "name_id": name["name_id"]},),
    )
    assert result == ()
    assert entities.diagnostics == ["incomplete_entity_candidates"]
    assert connection.execute(
        "SELECT content_text FROM search_units WHERE unit_id='later'"
    ).fetchone() == (quote,)


def test_prior_generation_identity_reused_without_relabelling_facts(recall_database):
    connection, authority = recall_database
    entities = repository(connection, authority)
    quote = "The daily-digest job delivers breakfast news."
    add_fact(connection, authority, "old", quote, with_original=True)
    first = entities.publish_fact(
        "old",
        (),
        quote,
        entity_mentions=(
            {
                "name": "daily-digest",
                "quote": quote,
                "object": "job",
                "decision": "new",
                "span": [4, 16],
            },
        ),
    )
    name = entities.reference_entities(["old"])["old"][0]
    quote = "The daily-digest job now delivers at 08:00."
    add_fact(connection, authority, "next", quote, with_original=True)
    for table in ("memories", "passages", "search_units"):
        key = "memory_id" if table == "memories" else "evidence_id"
        connection.execute(f"UPDATE {table} SET generation_id='next-generation' WHERE {key}='next'")
    entities.generation_id = "next-generation"
    second = entities.publish_fact(
        "next",
        (),
        quote,
        entity_mentions=(
            {
                "name": "daily-digest",
                "quote": quote,
                "object": "job",
                "decision": "same",
                "reference_id": "old",
                "reference_name_id": name["name_id"],
                "span": [4, 16],
            },
        ),
        candidates=({"name": "daily-digest", "reference_id": "old", "name_id": name["name_id"]},),
    )
    assert second == first
    assert list_entities(connection, authority)["items"][0]["memory_count"] == 2
    assert {row[0] for row in connection.execute("SELECT generation_id FROM unit_entities")} == {
        "generation",
        "next-generation",
    }


def test_late_registered_mention_anchors_multiple_new_names(recall_database):
    connection, authority = recall_database
    entities = repository(connection, authority)
    add_fact(connection, authority, "original", "星河开业了。")
    original = entities.publish_fact("original", ("星河",), "星河开业了。")
    name_id = entities.reference_entities(["original"])["original"][0]["name_id"]
    quote = "星河也叫银河，又名银湾。"
    add_fact(connection, authority, "names", quote, with_original=True)
    shared = dict(object="studio", quote=quote)
    known = dict(
        shared,
        name="星河",
        span=[0, 2],
        decision="same",
        reference_id="original",
        reference_name_id=name_id,
    )
    resolved = entities.publish_fact(
        "names",
        (),
        quote,
        entity_mentions=(
            dict(shared, name="银河", span=[4, 6], decision="new"),
            dict(shared, name="银湾", span=[9, 11], decision="same"),
            known,
        ),
        aliases=(
            dict(shared, canonical_name="银河", alias="星河"),
            dict(shared, canonical_name="星河", alias="银湾"),
        ),
        candidates=(dict(name="星河", reference_id="original", name_id=name_id),),
    )
    assert resolved == original and not entities.diagnostics
    assert list_entities(connection, authority)["total"] == 1
    detail = get_entity_memories(connection, authority, original[0])
    assert detail["memory_count"] == 2 and detail["original_names"] == ["星河"]
    assert set(detail["aliases"]) == {"银河", "银湾"}
    item = next(row for row in detail["items"] if row["unit_id"] == "names")
    assert sorted(item["source_chunks"][0]["mention_spans"]) == [[0, 2], [4, 6], [9, 11]]


def test_explicit_alias_owned_by_one_namesake(recall_database):
    connection, authority = recall_database
    quote = "Alex introduced another Alex, also called Lex."
    add_fact(connection, authority, "meeting", quote, with_original=True)
    entities = repository(connection, authority)
    ids = entities.publish_fact(
        "meeting",
        (),
        quote,
        entity_mentions=(
            {"name": "Alex", "quote": quote, "object": "left", "decision": "new", "span": [0, 4]},
            {
                "name": "Alex",
                "quote": quote,
                "object": "right",
                "decision": "different",
                "different_from": ["left"],
                "span": [24, 28],
            },
            {
                "name": "Lex",
                "quote": quote,
                "object": "right",
                "decision": "different",
                "span": [42, 45],
            },
        ),
        aliases=({"canonical_name": "Alex", "alias": "Lex", "quote": quote, "object": "right"},),
    )
    assert get_entity_memories(connection, authority, ids[0])["aliases"] == []
    second = get_entity_memories(connection, authority, ids[1])
    assert second["aliases"] == ["Lex"]
    assert second["original_names"] == ["Alex"]
    assert second["items"][0]["source_chunks"][0]["mention_spans"] == [[24, 28], [42, 45]]


@pytest.mark.asyncio
async def test_recurring_job_through_public_retain_worker_and_recall(reference_client):
    import json

    from test_extraction_references import ReferenceModels, retain, run_source

    from oam.models.runtime import ModelResult, Usage

    client, dsn, tenant, config, app = reference_client

    class JobModels(ReferenceModels):
        def generate(self, role, **kwargs):
            if role != "extraction":
                return super().generate(role, **kwargs)
            self.generation_calls.append(role)
            envelope = json.loads(kwargs["user"])
            self.inputs.append(envelope)
            text = envelope["center"]["text"]
            candidates = [
                (ref, name)
                for ref in envelope.get("reference_facts", [])
                for name in ref.get("entities", [])
                if name["name"] == "daily-digest"
            ]
            mention = {"name": "daily-digest", "quote": text, "object": "job", "decision": "new"}
            if candidates:
                ref, name = candidates[0]
                mention.update(
                    decision="same", reference_id=ref["id"], reference_name_id=name["name_id"]
                )
            return ModelResult(
                content=json.dumps(
                    {
                        "outcome": "facts",
                        "facts": [
                            {
                                "text": text,
                                "quote": text,
                                "entity_mentions": [mention],
                            }
                        ],
                    }
                ),
                usage=Usage(
                    input_tokens=20, output_tokens=30, total_tokens=50, coverage="complete"
                ),
            )

    models = JobModels()
    app.state.runtime.models = models
    for label, text in (
        ("morning", "The daily-digest job delivers breakfast news."),
        ("changed", "The daily-digest job now delivers at 08:00."),
    ):
        await retain(client, label, [text])
        assert run_source(dsn, config, models)
    assert len(models.inputs) == 2
    assert models.generation_calls.count("extraction") == 2
    response = await client.get("/v1/users/lin/entities")
    assert response.status_code == 200, response.text
    entity = response.json()["items"][0]
    assert entity["name"] == "daily-digest" and entity["memory_count"] == 2
    assert response.json()["total"] == 1
    detail = await client.get(f"/v1/users/lin/entities/{entity['entity_id']}/memories")
    assert detail.status_code == 200, detail.text
    assert detail.json()["original_names"] == ["daily-digest"]
    assert len(detail.json()["items"]) == 2
    for mode in ("fast", "normal"):
        response = await client.post(
            "/v1/recall",
            json={
                "user_id": "lin",
                "query": "When does daily-digest deliver?",
                "recall_level": mode,
            },
        )
        assert response.status_code == 200, response.text
        assert "now delivers at 08:00" in response.json()["context"]


def test_names_paginate_independently_without_reloading_memories(recall_database, monkeypatch):
    import oam.db.inspection_entities as inspector

    connection, authority = recall_database
    entities = repository(connection, authority)
    names = ["Alex", "Ａｌｅｘ", "alex"]
    objects, ids = {}, []
    for index, name in enumerate(names):
        quote, memory = f"{name} maintains the same workshop.", f"workshop-{index}"
        add_fact(connection, authority, memory, quote, with_original=True)
        ids.append(
            entities.publish_fact(
                memory,
                (),
                quote,
                entity_mentions=(
                    {
                        "name": name,
                        "quote": quote,
                        "object": "owner",
                        "decision": "new",
                        "span": [0, 4],
                    },
                ),
                objects=objects,
            )[0]
        )
    assert len(set(ids)) == 1
    monkeypatch.setattr(inspector, "INSPECTION_PAGE_SIZE", 2)
    first = get_entity_memories(connection, authority, ids[0])
    assert first["original_names_total"] == 3 and first["names_next_after"]
    assert len(first["items"]) == 2 and first["next_after"]
    next_names = get_entity_memories(
        connection, authority, ids[0], names_after=first["names_next_after"]
    )
    assert next_names["items"] == []
    assert next_names["names_next_after"] is None
    assert set(first["original_names"] + next_names["original_names"]) == set(names)
    next_memories = get_entity_memories(connection, authority, ids[0], after=first["next_after"])
    assert len(next_memories["items"]) == 1
    with pytest.raises(ValueError, match="cursor"):
        get_entity_memories(connection, authority, ids[0], names_after='["original","missing"]')


def test_local_alias_reuse_still_requires_live_alias_declaration(recall_database):
    connection, authority = recall_database
    entities, objects = repository(connection, authority), {}
    quote = "Nova Research, also called NR, opened a laboratory."
    add_fact(connection, authority, "definition", quote)
    entity_id = entities.publish_fact(
        "definition",
        (),
        quote,
        entity_mentions=(
            {
                "name": "Nova Research",
                "quote": quote,
                "object": "lab",
                "decision": "new",
                "span": [0, 13],
            },
        ),
        aliases=(
            {"canonical_name": "Nova Research", "alias": "NR", "quote": quote, "object": "lab"},
        ),
        objects=objects,
    )[0]
    quote = "NR hired the user."
    add_fact(connection, authority, "alias-use", quote)
    entities.publish_fact(
        "alias-use",
        (),
        quote,
        entity_mentions=(
            {
                "name": "NR",
                "quote": quote,
                "object": "lab",
                "decision": "new",
                "span": [0, 2],
            },
        ),
        objects=objects,
    )
    assert get_entity_memories(connection, authority, entity_id)["memory_count"] == 2
    assert connection.execute(
        "SELECT n.name_kind FROM unit_entities m JOIN entity_names n "
        "USING(tenant_id,user_id,name_id) WHERE m.unit_id='alias-use'"
    ).fetchone() == ("alias",)
    # Keep an independent primary anchor while withdrawing only the alias declaration.
    quote = "Nova Research moved its laboratory."
    add_fact(connection, authority, "primary", quote)
    entities.publish_fact(
        "primary",
        (),
        quote,
        entity_mentions=(
            {
                "name": "Nova Research",
                "quote": quote,
                "object": "lab",
                "decision": "new",
                "span": [0, 13],
            },
        ),
        objects=objects,
    )
    connection.execute("UPDATE sources SET status='deleted' WHERE source_id='definition'")
    detail = get_entity_memories(connection, authority, entity_id)
    assert {item["memory_id"] for item in detail["items"]} == {"primary"}
    assert connection.execute(
        "SELECT content_text FROM search_units WHERE unit_id='alias-use'"
    ).fetchone() == ("NR hired the user.",)


@pytest.mark.parametrize("shared_handle", [False, True])
def test_same_fact_alias_then_primary_retains_independent_primary_membership(
    recall_database, shared_handle
):
    connection, authority = recall_database
    entities = repository(connection, authority)
    quote = "Nova Research, also called NR, opened a laboratory."
    add_fact(connection, authority, "definition", quote)
    entities.publish_fact(
        "definition",
        ("Nova Research",),
        quote,
        aliases=({"canonical_name": "Nova Research", "alias": "NR", "quote": quote},),
    )
    candidates = tuple(
        {"name": n["name"], "reference_id": "definition", "name_id": n["name_id"]}
        for n in entities.reference_entities(["definition"])["definition"]
    )
    quote = "NR, Nova Research, hired the user."
    add_fact(connection, authority, "both", quote, with_original=True)
    ids = entities.publish_fact(
        "both",
        (),
        quote,
        entity_mentions=tuple(
            {
                "name": name,
                "quote": quote,
                "object": "library" if shared_handle else name,
                "decision": "same",
                "reference_id": "definition",
                "span": span,
                "reference_name_id": next(c["name_id"] for c in candidates if c["name"] == name),
            }
            for name, span in (("NR", [0, 2]), ("Nova Research", [4, 17]))
        ),
        candidates=candidates,
    )
    assert len(ids) == 1
    connection.execute("UPDATE sources SET status='deleted' WHERE source_id='definition'")
    detail = get_entity_memories(connection, authority, ids[0])
    assert detail and detail["memory_count"] == 1
    assert detail["items"][0]["source_chunks"][0]["mention_spans"] == [[4, 17]]
    from psycopg.rows import dict_row

    from oam.exports.repository import ExportRepository

    with connection.cursor(row_factory=dict_row) as cursor:
        records = ExportRepository._entity_records(cursor)
    member = next(record for record in records if record["kind"] == "entity_membership")
    assert [mention["name"] for mention in member["source_mentions"]] == ["Nova Research"]


def test_legacy_literal_name_reserves_its_visible_label(recall_database):
    connection, authority = recall_database
    entities, objects = repository(connection, authority), {}
    quote = "Alex-1 owns a bakery."
    add_fact(connection, authority, "literal", quote)
    entities.publish_fact("literal", ("Alex-1",), quote)
    for index in range(2):
        memory, quote = f"person-{index}", f"Alex is distinct person {index}."
        add_fact(connection, authority, memory, quote)
        entities.publish_fact(
            memory,
            (),
            quote,
            entity_mentions=(
                {
                    "name": "Alex",
                    "quote": quote,
                    "object": memory,
                    "decision": "new" if not index else "different",
                    "span": [0, 4],
                },
            ),
            objects=objects,
        )
    assert {row["name"] for row in list_entities(connection, authority)["items"]} == {
        "Alex-1",
        "Alex-2",
        "Alex-3",
    }


def test_alias_declaration_cannot_silently_join_two_existing_identities(recall_database):
    connection, authority = recall_database
    entities = repository(connection, authority)
    for memory, name in (("long", "Nova Research"), ("short", "NR")):
        quote = f"{name} opened an office."
        add_fact(connection, authority, memory, quote)
        entities.publish_fact(memory, (name,), quote)
    candidates = tuple(
        {"name": n["name"], "reference_id": memory, "name_id": n["name_id"]}
        for memory, names in entities.reference_entities(["long", "short"]).items()
        for n in names
    )
    quote = "Nova Research, also called NR, hired the user."
    add_fact(connection, authority, "assertion", quote)
    entities.publish_fact(
        "assertion",
        (),
        quote,
        entity_mentions=(
            {
                "name": "Nova Research",
                "quote": quote,
                "object": "lab",
                "decision": "same",
                "reference_id": "long",
                "reference_name_id": next(
                    c["name_id"] for c in candidates if c["name"] == "Nova Research"
                ),
                "span": [0, 13],
            },
        ),
        aliases=(
            {"canonical_name": "Nova Research", "alias": "NR", "quote": quote, "object": "lab"},
        ),
        candidates=candidates,
    )
    assert "entity_identity_conflict" in entities.diagnostics
    assert connection.execute(
        "SELECT count(*) FROM entity_names WHERE name_key='nr'"
    ).fetchone() == (1,)


@pytest.mark.parametrize("decision", ["new", "same"])
def test_late_conflict_over_a_fresh_spelling_keeps_registered_anchor(recall_database, decision):
    connection, authority = recall_database
    repo = repository(connection, authority)
    add_fact(connection, authority, "seed", "Miranda arrived.")
    anchor = repo.publish_fact("seed", ("Miranda",), "Miranda arrived.")
    name_id = repo.reference_entities(["seed"])["seed"][0]["name_id"]
    add_fact(connection, authority, "late", "Pip arrived.")
    repo.publish_fact("late", ("Pip",), "Pip arrived.")
    source = "Miranda goes by Pip."
    add_fact(connection, authority, "claim", source)
    ids = repo.publish_fact(
        "claim",
        (),
        source,
        entity_mentions=(
            dict(
                name="Miranda",
                quote="Miranda",
                object="p",
                decision="same",
                reference_id="seed",
                reference_name_id=name_id,
                span=[0, 7],
            ),
            dict(name="Pip", quote="Pip", object="p", decision=decision, span=[16, 19]),
        ),
        aliases=(dict(object="p", canonical_name="Miranda", alias="Pip", quote=source),),
        candidates=(dict(name="Miranda", reference_id="seed", name_id=name_id),),
    )
    assert ids == anchor
    assert connection.execute(
        "SELECT count(*) FROM entity_names WHERE name_kind='alias'"
    ).fetchone() == (0,)
    assert "entity_identity_conflict" in repo.diagnostics


def test_incomplete_namesake_coverage_cannot_borrow_a_prior_split_handle(recall_database):
    connection, authority = recall_database
    entities = repository(connection, authority)
    quote = "Morgan called."
    objects = {}
    for memory, decision in (("teacher", "new"), ("chef", "different")):
        add_fact(connection, authority, memory, quote)
        assert entities.publish_fact(
            memory,
            (),
            quote,
            objects=objects,
            entity_mentions=(
                dict(
                    name="Morgan",
                    quote="Morgan",
                    span=[0, 6],
                    object="split-0:" + memory,
                    decision=decision,
                ),
            ),
        )
    text = "Morgan called Lee."
    add_fact(connection, authority, "later", text)
    known = entities.reference_entities(["teacher"])["teacher"][0]
    result = entities.publish_fact(
        "later",
        (),
        text,
        objects=objects,
        entity_mentions=(
            dict(
                name="Morgan", quote="Morgan", span=[0, 6], object="split-1:m", decision="different"
            ),
            dict(name="Lee", quote="Lee", span=[14, 17], object="split-1:l", decision="new"),
        ),
        candidates=(dict(name="Morgan", reference_id="teacher", name_id=known["name_id"]),),
    )
    assert len(entities._exact("Morgan")) == 2
    assert result == (entities._exact("Lee")[0]["entity_id"],)
    assert entities.diagnostics == ["incomplete_entity_candidates"]


def test_other_spellings_cannot_mask_missing_namesake_candidates(recall_database):
    connection, authority = recall_database
    entities = repository(connection, authority)
    objects = {}
    for alias in ("Brook", "Lake"):
        text = f"Morgan is also called {alias}."
        add_fact(connection, authority, alias, text)
        entities.publish_fact(
            alias,
            ("Morgan",),
            text,
            aliases=(dict(canonical_name="Morgan", alias=alias, quote=text),),
        )
        [owner] = entities._exact(alias)
        activity = f"{alias} called."
        add_fact(connection, authority, alias + "-call", activity)
        result = entities.publish_fact(
            alias + "-call",
            (),
            activity,
            objects=objects,
            entity_mentions=(
                dict(
                    name=alias,
                    quote=alias,
                    span=[0, len(alias)],
                    object=alias,
                    decision="same",
                    reference_id=alias,
                    reference_name_id=owner["name_id"],
                ),
            ),
            candidates=(dict(name=alias, reference_id=alias, name_id=owner["name_id"]),),
        )
        assert result == (owner["entity_id"],)
    assert len(entities._exact("Morgan")) == 2
    text = "A different Morgan called."
    add_fact(connection, authority, "later", text)
    assert (
        entities.publish_fact(
            "later",
            (),
            text,
            objects=objects,
            entity_mentions=(
                dict(
                    name="Morgan",
                    quote="Morgan",
                    span=[12, 18],
                    object="another",
                    decision="different",
                ),
            ),
        )
        == ()
    )
    assert entities.diagnostics == ["incomplete_entity_candidates"]
    assert len(entities._exact("Morgan")) == 2


@pytest.mark.parametrize("reverse", [False, True])
def test_distinct_members_on_one_prior_fact_survive_reused_handle(recall_database, reverse):
    connection, authority = recall_database
    entities = repository(connection, authority)
    for mid, text, names in [
        ("start", "The architect Kim called.", ("architect", "Kim")),
        ("other", "The violinist Kim left.", ("Kim",)),
    ]:
        add_fact(connection, authority, mid, text)
        entities.publish_fact(mid, names, text)
    labels = entities.reference_entities(["start", "other"])
    candidates = tuple(
        dict(name=n["name"], reference_id=mid, name_id=n["name_id"])
        for mid, row in labels.items()
        for n in row
    )
    text = "The architect Kim submitted a proposal."
    add_fact(connection, authority, "proposal", text)
    mentions = []
    for n in labels["start"]:
        pos = text.index(n["name"])
        mentions.append(
            dict(
                name=n["name"],
                quote=n["name"],
                span=[pos, pos + len(n["name"])],
                object="o",
                decision="same",
                reference_id="start",
                reference_name_id=n["name_id"],
            )
        )
    if reverse:
        mentions.reverse()
    objects = {}
    result = entities.publish_fact(
        "proposal",
        (),
        text,
        objects=objects,
        entity_mentions=tuple(mentions),
        candidates=candidates,
    )

    def memberships(mid):
        return set(
            connection.execute(
                "SELECT entity_id,name_id FROM unit_entities WHERE unit_id=%s", (mid,)
            ).fetchall()
        )

    assert len(result) == 2
    assert memberships("proposal") == memberships("start")
    assert not memberships("proposal") & memberships("other")
    assert len(entities._exact("Kim")) == 2
    assert not objects
