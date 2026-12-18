import math
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg.types.range import Range

from oam.auth.credentials import AuthorizedUser
from oam.config import load_config
from oam.contracts.search import SearchRequest
from oam.db.context import bind_user
from oam.db.eligibility import ELIGIBLE_UNITS
from oam.models.runtime import EmbeddingResult, Usage
from oam.retrieval.fts import index_streams

pytestmark = pytest.mark.integration
pytest_plugins = ["test_core_http"]


@pytest.fixture
def recall_database(core_database):
    # ANN and planner assertions need physical isolation, including index and table statistics.
    dsn, _, _ = core_database
    with (
        psycopg.connect(dsn, autocommit=True) as connection,
        connection.transaction(force_rollback=True),
    ):
        tenant = f"recall-{uuid4().hex}"
        connection.execute("INSERT INTO tenants(tenant_id,state) VALUES (%s,'active')", (tenant,))
        connection.execute(
            "INSERT INTO users(tenant_id,user_id,subject,namespace,lifetime,index_generation_id) "
            "VALUES (%s,'scope','synthetic','test','persistent','generation')",
            (tenant,),
        )
        authority = AuthorizedUser("key", tenant, "reader", "scope", frozenset({"memory:read"}))
        yield connection, authority


def add_fact(
    connection, authority, node_id, text, *, eligible=True, direction=1.0, with_original=False
):
    tenant, scope = authority.tenant_id, authority.user_id
    original = text.encode()
    connection.execute(
        "INSERT INTO sources(tenant_id,user_id,source_id,input_role,active_version,status) "
        "VALUES (%s,%s,%s,'interaction',1,'active')",
        (tenant, scope, node_id),
    )
    connection.execute(
        "INSERT INTO source_versions(tenant_id,user_id,source_id,source_version,media_type,"
        "original_bytes,content_sha256,byte_length,status) "
        "VALUES (%s,%s,%s,1,'text/plain',%s,%s,%s,'active')",
        (tenant, scope, node_id, original, b"s" * 32, len(original)),
    )
    connection.execute(
        "INSERT INTO evidence(tenant_id,user_id,evidence_id,source_id,source_version,accepted_seq,"
        "content_text,learning_eligible,status) VALUES (%s,%s,%s,%s,1,1,%s,%s,'active')",
        (tenant, scope, node_id, node_id, text, eligible),
    )
    connection.execute(
        "INSERT INTO passages(tenant_id,user_id,passage_id,evidence_id,parse_revision,locator,"
        "normalized_text,generation_id,visible_from) VALUES (%s,%s,%s,%s,1,'{}',%s,'generation',1)",
        (tenant, scope, node_id, node_id, text),
    )
    connection.execute(
        "INSERT INTO memories(tenant_id,user_id,memory_id,canonical_claim,assertion_kind,"
        "generation_id,visible_from) VALUES (%s,%s,%s,%s,'stated','generation',1)",
        (tenant, scope, node_id, text),
    )
    connection.execute(
        "INSERT INTO support(tenant_id,user_id,memory_id,evidence_id,passage_id,"
        "support_kind,span) "
        "VALUES (%s,%s,%s,%s,%s,'quote',%s)",
        (tenant, scope, node_id, node_id, node_id, Jsonb({"quote": text})),
    )
    dimensions = connection.execute("SELECT embedding_dimensions FROM index_settings").fetchone()[0]
    vector = str([direction, math.sqrt(1 - direction * direction)] + [0.0] * (dimensions - 2))
    streams = index_streams(text)
    connection.execute(
        "INSERT INTO search_units(tenant_id,user_id,unit_id,kind,origin,source_id,source_version,"
        "evidence_id,memory_id,generation_id,content_text,locator,embedding,lexical_text,"
        "lexical_english,lexical_simple) "
        "VALUES (%s,%s,%s,'fact','memory',%s,1,%s,%s,'generation',%s,%s,%s::vector,%s,%s,%s)",
        (
            tenant,
            scope,
            node_id,
            node_id,
            node_id,
            node_id,
            text,
            Jsonb({"source_id": node_id, "passage_id": node_id, "quote": text}),
            vector,
            text.lower(),
            streams.english,
            streams.simple,
        ),
    )

    if with_original:
        connection.execute(
            "INSERT INTO search_units(tenant_id,user_id,unit_id,kind,origin,source_id,"
            "source_version,evidence_id,passage_id,generation_id,content_text,locator,"
            "embedding,lexical_text,lexical_english,lexical_simple) "
            "SELECT tenant_id,user_id,unit_id || '_passage','passage',origin,source_id,"
            "source_version,evidence_id,%s,generation_id,content_text,%s,%s::vector,'',''::tsvector,"
            "''::tsvector FROM search_units WHERE tenant_id=%s AND user_id=%s AND unit_id=%s",
            (
                node_id,
                Jsonb({"source_id": node_id, "source_version": 1}),
                str([-1.0] + [0.0] * (dimensions - 1)),
                tenant,
                scope,
                node_id,
            ),
        )


def test_bilingual_fts_keeps_partial_candidates_and_ranks_primary_and_modifiers(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "a_partial", "我喜欢苹果")
    add_fact(connection, authority, "b_full", "我不喜欢苹果")
    add_fact(connection, authority, "c_english", "She planted apple trees")
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    assert [row["unit_id"] for row in repository.lexical("我不喜欢苹果", 3)][:2] == [
        "b_full",
        "a_partial",
    ]
    assert [row["unit_id"] for row in repository.lexical("apples orchard", 3)] == ["c_english"]


@pytest.mark.parametrize("mode", ["fast", "normal"])
def test_default_lexical_ranker_adds_owner_local_bm25_to_cover_density(recall_database, mode):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "match", "orchard")
    add_fact(connection, authority, "unrelated", "garden")
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    request = SearchRequest(query="orchard", recall_level=mode)
    connection.execute("SET LOCAL ROLE oam_api")

    def search(config):
        repository = RecallRepository(
            connection, authority, config, deadline=time.monotonic() + 5, request=request
        )
        return repository.lexical(request.query, 10)

    rows = search(config)
    assert [row["unit_id"] for row in rows] == ["match"]
    assert rows[0]["strict_match"] is True
    # One occurrence, average field length one, df=1 across two documents, weight=0.1.
    assert rows[0]["score"] == pytest.approx(0.2 + 0.1 * math.log(2))

    values = config.model_dump(mode="json")
    values["search"]["lexical_ranker"] = "fts"
    control = search(type(config).model_validate(values))
    assert [row["unit_id"] for row in control] == ["match"]
    assert control[0]["score"] == pytest.approx(0.1)

    connection.execute("RESET ROLE")
    add_fact(connection, authority, "second_match", "orchard")
    connection.execute("SET LOCAL ROLE oam_api")
    scores = {row["unit_id"]: row["score"] for row in search(config)}
    assert scores == pytest.approx(
        {"match": 0.2 + 0.1 * math.log(1.6), "second_match": 0.2 + 0.1 * math.log(1.6)}
    )


def test_bm25_uses_the_same_addition_order_across_join_plans(recall_database):
    from oam.retrieval.repository import RecallRepository

    db, auth = recall_database
    query = "木材 运输 许可 轮船 港口 司机 仓库 报告 检查 交货"
    words = query.split()
    for i in range(36):
        text = " ".join(word for j, word in enumerate(words) for _ in range((i + j) % (2 + j % 4)))
        add_fact(db, auth, f"note-{i}", text or "unrelated")
    db.execute("ANALYZE bm25_postings")
    db.execute("ANALYZE bm25_term_stats")
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    db.execute("SET LOCAL ROLE oam_api")
    repo = RecallRepository(
        db,
        auth,
        config,
        deadline=time.monotonic() + 5,
        request=SearchRequest(query=query, recall_level="normal", include={"chunks": True}),
    )
    db.execute("SET LOCAL enable_nestloop = off")
    db.execute("SET LOCAL enable_mergejoin = off")
    baseline = repo.lexical(query, 24)
    assert len(baseline) > 10
    db.execute("SET LOCAL enable_hashjoin = off")
    db.execute("SET LOCAL enable_mergejoin = on")
    assert repo.lexical(query, 24) == baseline


def add_user_passage(connection, authority, node_id, text, mentioned_at, *, direction=1.0):
    add_fact(connection, authority, node_id, text, direction=direction)
    connection.execute(
        "INSERT INTO search_units(tenant_id,user_id,unit_id,kind,origin,source_id,"
        "source_version,evidence_id,passage_id,generation_id,content_text,locator,"
        "embedding,lexical_text,lexical_english,lexical_simple,mentioned_at) "
        "SELECT tenant_id,user_id,unit_id || '_passage','passage',origin,source_id,"
        "source_version,evidence_id,%s,generation_id,content_text,%s,embedding,"
        "lexical_text,lexical_english,lexical_simple,%s FROM search_units "
        "WHERE tenant_id=%s AND user_id=%s AND unit_id=%s",
        (
            node_id,
            Jsonb({"role": "user", "source_id": node_id}),
            mentioned_at,
            authority.tenant_id,
            authority.user_id,
            node_id,
        ),
    )


@pytest.mark.parametrize(
    "mode,include_chunks,expected",
    [
        ("normal", True, ["a_fact", "z_user_passage", "b_fact"]),
        ("normal", False, ["a_fact", "b_fact", "c_fact"]),
        ("fast", True, ["a_fact", "b_fact", "c_fact"]),
    ],
)
def test_normal_lexical_admits_an_eligible_user_original_outside_the_ordinary_limit(
    recall_database, mode, include_chunks, expected
):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    for node in ("a_fact", "b_fact", "c_fact"):
        add_fact(connection, authority, node, "orchard workshop")
    invalid = [f"d_ineligible_{index}" for index in range(4)]
    for node in [*invalid, "e_assistant", "z_user"]:
        add_user_passage(connection, authority, node, "orchard", None)
    connection.execute(
        "UPDATE evidence SET learning_eligible=false WHERE tenant_id=%s AND user_id=%s "
        "AND evidence_id=ANY(%s)",
        (authority.tenant_id, authority.user_id, invalid),
    )
    connection.execute(
        'UPDATE search_units SET locator=locator || \'{"role":"assistant"}\'::jsonb '
        "WHERE tenant_id=%s AND user_id=%s AND unit_id='e_assistant_passage'",
        (authority.tenant_id, authority.user_id),
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    request = SearchRequest(
        query="orchard workshop", recall_level=mode, include={"chunks": include_chunks}
    )
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(
        connection, authority, config, deadline=time.monotonic() + 5, request=request
    )

    assert [row["unit_id"] for row in repository.lexical(request.query, 3)] == expected


def test_source_user_originals_filter_role_revision_and_eligibility_before_limit(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    for identifier in ("a_assistant", "b_ineligible", "z_user"):
        add_user_passage(connection, authority, identifier, "Workshop progress update.", None)
    connection.execute(
        'UPDATE search_units SET locator=locator || \'{"role":"assistant"}\'::jsonb '
        "WHERE tenant_id=%s AND user_id=%s AND unit_id='a_assistant_passage'",
        (authority.tenant_id, authority.user_id),
    )
    connection.execute(
        "UPDATE evidence SET learning_eligible=false WHERE tenant_id=%s AND user_id=%s "
        "AND evidence_id='b_ineligible'",
        (authority.tenant_id, authority.user_id),
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    dimensions = config.index.embedding_dimensions
    vector = [1.0] + [0.0] * (dimensions - 1)
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)
    keys = (("a_assistant", 1), ("b_ineligible", 1), ("z_user", 1))

    assert [row["unit_id"] for row in repository.source_user_passage_ids(keys, vector, 1, ())] == [
        "z_user_passage"
    ]
    assert repository.source_user_passage_ids((("z_user", 2),), vector, 1, ()) == []
    assert repository.source_user_passage_ids(keys, vector, 1, ("z_user_passage",)) == []


def test_source_user_originals_rank_selected_sources_when_global_ann_is_exhausted(
    recall_database,
):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    for index in range(128):
        add_user_passage(
            connection,
            authority,
            f"unselected_{index:03d}",
            "A closer unrelated source.",
            None,
            direction=0.99 - index / 1024,
        )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    config = config.model_copy(
        update={"search": config.search.model_copy(update={"ann_scan_max_tuples": 1})}
    )
    dimensions = config.index.embedding_dimensions
    for identifier, direction in (("selected_a", 0.8), ("selected_b", 0.6), ("selected_c", 0.4)):
        add_user_passage(
            connection,
            authority,
            identifier,
            "A selected source original.",
            None,
            direction=direction,
        )
    for table in ("search_units", "passages", "evidence", "sources", "source_versions"):
        connection.execute(f"ANALYZE {table}")
    connection.execute("SET LOCAL ROLE oam_api")
    connection.execute("SET LOCAL hnsw.ef_search=1")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 10)
    vector = [1.0] + [0.0] * (dimensions - 1)
    source_keys = (("selected_c", 1), ("selected_a", 1), ("selected_b", 1))

    assert [
        row["unit_id"] for row in repository.source_user_passage_ids(source_keys, vector, 2, ())
    ] == ["selected_a_passage", "selected_b_passage"]


def test_direct_retrieval_filters_ineligible_rows_before_its_limit(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "a_hidden", "orchard apple apple", eligible=False)
    add_fact(connection, authority, "b_visible", "orchard apple")
    add_fact(connection, authority, "c_other", "unrelated pears", direction=-1.0)
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    assert repository.user_generation() == "generation"
    assert [row["unit_id"] for row in repository.lexical("orchard", 1)] == ["b_visible"]
    vector = (1.0,) + (0.0,) * (config.index.embedding_dimensions - 1)
    assert [row["unit_id"] for row in repository.dense(vector, 1)] == ["b_visible"]
    hydrated = repository.hydrate(("a_hidden", "b_visible"))
    assert [row["unit_id"] for row in hydrated] == ["b_visible"]
    assert hydrated[0]["citations"][0]["source_id"] == "b_visible"


def test_related_user_fact_excludes_seed_and_ineligible_neighbors_before_limit(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "seed", "I attended the science fair.", direction=1.0)
    add_fact(
        connection, authority, "hidden", "I joined another event.", eligible=False, direction=0.99
    )
    add_fact(connection, authority, "related", "I visited the art fair.", direction=0.9)
    connection.execute(
        'UPDATE support SET span=span || \'{"role":"user"}\'::jsonb '
        "WHERE tenant_id=%s AND user_id=%s",
        (authority.tenant_id, authority.user_id),
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    assert repository.related_user_fact(("seed",))["unit_id"] == "related"
    assert repository.related_user_fact(("seed", "related"))["unit_id"] == "related"


def test_related_user_fact_checks_support_in_rank_order_until_first_eligible_match(
    recall_database,
):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    for node, direction, eligible in (
        ("assistant_seed", 1.0, True),
        ("revoked_seed", 1.0, False),
        ("seed", 1.0, True),
        ("hidden_neighbor", 0.99, False),
        ("assistant_neighbor", 0.98, True),
        ("a_match", 0.97, True),
        ("b_match", 0.97, True),
    ):
        add_fact(connection, authority, node, node, direction=direction, eligible=eligible)
    for index in range(24):
        add_fact(connection, authority, f"distant-{index:02}", "A distant event", direction=0.2)
    connection.execute(
        "UPDATE support SET span=span || jsonb_build_object('role',CASE "
        "WHEN memory_id IN ('assistant_seed','assistant_neighbor') "
        "THEN 'assistant' ELSE 'user' END) "
        "WHERE tenant_id=%s AND user_id=%s",
        (authority.tenant_id, authority.user_id),
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)
    plans = []
    execute = repository._execute

    def explain(query, parameters, **kwargs):
        result = execute(query, parameters, **kwargs)
        parameters = {
            **repository.time_parameters,
            **parameters,
            "ann_tenant": authority.tenant_id,
            "ann_user": authority.user_id,
        }
        plans.append(
            connection.execute("EXPLAIN (ANALYZE,FORMAT JSON) " + query, parameters).fetchone()[0][
                0
            ]["Plan"]
        )
        return result

    repository._execute = explain
    result = repository.related_user_fact(("missing", "assistant_seed", "revoked_seed", "seed"))
    assert result is not None and result["unit_id"] in {"a_match", "b_match"}
    assert result == {
        "seed_id": "seed",
        "unit_id": result["unit_id"],
        "source_id": result["unit_id"],
        "source_version": 1,
    }

    def memory_checks(node):
        own = node.get("Actual Loops", 0) if node.get("Relation Name") == "memories" else 0
        return own + sum(memory_checks(child) for child in node.get("Plans", ()))

    # Two seed checks and at most five nearby candidates. The ANN filter can
    # validate eligibility before the user-role check; distant facts stay unvisited.
    assert sum(memory_checks(plan) for plan in plans) <= 7


def test_supported_fact_ids_selects_next_eligible_user_fact(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    source_text = "I went to a local community meeting."
    add_user_passage(connection, authority, "source", source_text, "2023-05-20T00:00:00Z")
    add_fact(connection, authority, "excluded", "A closer but excluded fact.", direction=1.0)
    add_fact(connection, authority, "eligible", "A supported user fact.", direction=0.9)
    for memory_id in ("excluded", "eligible"):
        connection.execute(
            "INSERT INTO support(tenant_id,user_id,memory_id,evidence_id,passage_id,"
            "support_kind,span) VALUES (%s,%s,%s,'source','source','quote',%s)",
            (
                authority.tenant_id,
                authority.user_id,
                memory_id,
                Jsonb({"role": "user", "quote": source_text}),
            ),
        )
    connection.execute(
        "UPDATE memories SET lifecycle_state='excluded' "
        "WHERE tenant_id=%s AND user_id=%s AND memory_id='excluded'",
        (authority.tenant_id, authority.user_id),
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    vector = (1.0,) + (0.0,) * (config.index.embedding_dimensions - 1)
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    assert repository.supported_fact_ids(("source_passage",), vector, 1, ("source",)) == [
        {"passage_id": "source_passage", "unit_id": "eligible", "score": pytest.approx(0.9)}
    ]


def test_source_passage_locators_returns_only_requested_active_passages(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_user_passage(
        connection, authority, "source", "The user joined a meeting.", "2023-05-20T00:00:00Z"
    )
    add_user_passage(
        connection, authority, "superseded", "Previous version.", "2023-05-20T00:00:00Z"
    )
    add_user_passage(connection, authority, "other", "A different source.", None)
    add_user_passage(connection, authority, "assistant", "An assistant reply.", None)
    connection.execute(
        'UPDATE search_units SET locator=locator || \'{"role":"assistant"}\'::jsonb '
        "WHERE tenant_id=%s AND user_id=%s AND unit_id='assistant_passage'",
        (authority.tenant_id, authority.user_id),
    )
    connection.execute(
        "UPDATE source_versions SET status='superseded' "
        "WHERE tenant_id=%s AND user_id=%s AND source_id='superseded'",
        (authority.tenant_id, authority.user_id),
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    rows = repository.source_passage_locators(
        ("superseded", "source", "assistant", "missing", "source")
    )
    assert [(row["passage_id"], row["unit_id"], row["locator"]["role"]) for row in rows] == [
        ("assistant", "assistant_passage", "assistant"),
        ("source", "source_passage", "user"),
    ]


def test_candidate_eligibility_matches_full_source_and_support_policy(recall_database):
    from oam.db.eligibility import (
        ELIGIBLE_UNITS_CANDIDATE,
        ELIGIBLE_UNITS_CANDIDATE_NO_INSIGHTS,
    )

    connection, authority = recall_database
    add_fact(connection, authority, "visible", "Visible source")
    add_fact(connection, authority, "hidden", "Hidden source", eligible=False)
    add_fact(connection, authority, "mixed", "One active and one inactive support")
    add_fact(connection, authority, "superseded", "Superseded source")
    connection.execute(
        "INSERT INTO support(tenant_id,user_id,memory_id,evidence_id,passage_id,"
        "support_kind,span) VALUES (%s,%s,'mixed','hidden','hidden','quote',%s)",
        (authority.tenant_id, authority.user_id, Jsonb({"quote": "source"})),
    )
    connection.execute(
        "UPDATE source_versions SET status='superseded' WHERE tenant_id=%s AND user_id=%s "
        "AND source_id='superseded'",
        (authority.tenant_id, authority.user_id),
    )
    connection.execute("SET LOCAL ROLE oam_api")
    bind_user(connection.cursor(), authority)
    full = connection.execute("SELECT unit_id FROM (" + ELIGIBLE_UNITS + ") u").fetchall()
    candidate = connection.execute(
        "SELECT unit_id FROM (" + ELIGIBLE_UNITS_CANDIDATE + ") u"
    ).fetchall()
    no_insights = connection.execute(
        "SELECT unit_id FROM (" + ELIGIBLE_UNITS_CANDIDATE_NO_INSIGHTS + ") u"
    ).fetchall()

    assert full == candidate == no_insights == [("visible",)]


def test_lexical_recall_falls_back_for_conversational_recommendation(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "old_book", "Recommend a book to read.")
    add_fact(
        connection,
        authority,
        "recent_special",
        "Recommend Netflix stand-up comedy specials.",
    )
    connection.execute(
        "UPDATE search_units SET mentioned_at='2023-05-20T00:00:00Z' WHERE unit_id='old_book'"
    )
    connection.execute(
        "UPDATE search_units SET mentioned_at='2023-05-29T00:00:00Z' WHERE unit_id='recent_special'"
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    assert {
        row["unit_id"]
        for row in repository.lexical(
            "Can you recommend a show or movie for me to watch tonight?", 2
        )
    } == {"old_book", "recent_special"}


def test_lexical_eligibility_avoids_second_unit_lookup_for_each_hit(recall_database, monkeypatch):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    candidate_count = 256
    for index in range(candidate_count):
        vocabulary = " ".join(f"term{index}n{term}" for term in range(24))
        add_fact(
            connection,
            authority,
            f"orchard{index:03d}",
            f"Shared orchard note {index}. {vocabulary}",
            direction=0.0,
        )
    for table in ("search_units", "memories", "support", "passages", "evidence", "bm25_term_stats"):
        connection.execute(f"ANALYZE {table}")
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 10)
    captured = []
    execute = repository._execute

    def capture(sql, parameters):
        captured.append((sql, parameters))
        return execute(sql, parameters)

    monkeypatch.setattr(repository, "_execute", capture)
    assert len(repository.lexical("shared orchard", 10)) == 10
    sql, parameters = captured[-1]
    plan = execute("EXPLAIN (ANALYZE,FORMAT JSON) " + sql, parameters)[0]["QUERY PLAN"][0]["Plan"]

    def nodes(node):
        yield node
        for child in node.get("Plans", ()):
            yield from nodes(child)

    # The two query terms only need their field statistics. Scanning an owner's
    # whole vocabulary makes rare as well as common queries pay for history size.
    term_reads = [node for node in nodes(plan) if node.get("Relation Name") == "bm25_term_stats"]
    assert term_reads
    assert (
        sum(
            (node.get("Actual Rows", 0) + node.get("Rows Removed by Filter", 0))
            * node.get("Actual Loops", 0)
            for node in term_reads
        )
        <= 32
    )

    # Posting admission can fetch each matched unit once for positional ranking.
    # Eligibility must reuse those rows.
    assert (
        sum(
            node.get("Actual Loops", 0)
            for node in nodes(plan)
            if node.get("Index Name") == "search_units_pkey"
        )
        <= candidate_count
    )
    # Ranking a common term should validate only enough supported candidates to
    # fill each term's cap, rather than every matching memory in the history.
    assert (
        sum(
            node.get("Actual Loops", 0) * node.get("Actual Rows", 0)
            for node in nodes(plan)
            if node.get("Relation Name") == "memories"
        )
        <= 20
    )


def test_imperative_show_does_not_promote_movie_preferences(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_user_passage(
        connection,
        authority,
        "old_movie",
        "I prefer Netflix comedy specials on my laptop.",
        "2023-05-20T00:00:00Z",
    )
    add_user_passage(
        connection,
        authority,
        "recent_laptop",
        "I want a laptop with 16 GB of RAM.",
        "2023-05-30T00:00:00Z",
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    assert (
        repository.lexical("Show me your recommendations for a laptop.", 1)[0]["unit_id"]
        == "recent_laptop_passage"
    )
    assert (
        repository.lexical("Recommend a laptop. Show me more.", 1)[0]["unit_id"]
        == "recent_laptop_passage"
    )
    assert (
        repository.lexical("Recommend a laptop and show me more.", 1)[0]["unit_id"]
        == "recent_laptop_passage"
    )


def test_literal_identifier_does_not_match_a_longer_identifier(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "exact", "The result is LAB-204.")
    add_fact(connection, authority, "longer", "The result is LAB-2045.")
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    assert repository.lexical("LAB-204", 10) == []
    assert [row["unit_id"] for row in repository.anchors("LAB-204", 10)] == ["exact"]
    assert "longer" not in {row["unit_id"] for row in repository.lexical("LAB-204", 10)}


def test_mixed_identifier_query_ranks_remaining_words_before_literal_cap(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "a_unrelated", "LAB-204 catering is ready.")
    add_fact(connection, authority, "z_target", "LAB-204 deployment status is green.")
    add_fact(connection, authority, "near_identifier", "LAB-2045 deployment status is green.")
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    assert [row["unit_id"] for row in repository.anchors("LAB-204 deployment status", 1)] == [
        "z_target"
    ]


def test_function_word_only_query_keeps_strict_lexical_match(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "band", "The Who will perform.")
    add_fact(connection, authority, "the_only", "The rehearsal starts now.")
    add_fact(connection, authority, "who_only", "Who will perform next?")
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    assert [row["unit_id"] for row in repository.lexical("The Who", 3)] == ["band"]


@pytest.mark.parametrize(
    ("query", "target", "other"),
    [
        ("LAB-204 apples", "LAB-204 apple tree", "LAB-204 orchard"),
        ("LAB-204 我不喜欢苹果", "LAB-204 我不喜欢苹果", "LAB-204 我喜欢苹果"),
    ],
)
def test_anchor_remainder_preserves_bilingual_ranking(recall_database, query, target, other):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "a_other", other)
    add_fact(connection, authority, "z_target", target)
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    assert repository.lexical(query, 1) == []
    assert [row["unit_id"] for row in repository.anchors(query, 1)] == ["z_target"]


def test_per_term_keeps_rare_match_at_tight_cap(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "a_target", "Zephyr Zephyr initiative.")
    add_fact(connection, authority, "b_other", "Outcome of another effort.")
    for index in range(8):
        add_fact(connection, authority, f"filler_{index}", "Good good good good good.")
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    request = SearchRequest(query="Zephyr good outcome", overrides={"lexical_ranking": "per_term"})
    repository = RecallRepository(
        connection, authority, config, request=request, deadline=time.monotonic() + 5
    )

    assert [row["unit_id"] for row in repository.lexical(request.query, 1)] == ["a_target"]


def test_common_term_remains_a_bounded_candidate_source(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "only_first", "Orchid project update.")
    for index in range(7):
        add_fact(connection, authority, f"first_{index}", "Orchid initiative.")
    add_fact(connection, authority, "second", "Quality checks passed.")
    add_fact(connection, authority, "third", "Status was reported.")
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    assert "only_first" in {
        row["unit_id"] for row in repository.lexical("Orchid quality status", 10)
    }


@pytest.mark.parametrize(
    ("query", "partial", "terms"),
    [
        ("kiln fan pressure", "Fan pressure rises during drying.", ("kiln", "fan", "pressure")),
        ("风扇 压力 湿度", "风扇压力升高。", ("风扇", "压力", "湿度")),
    ],
)
def test_per_term_retains_partial_coverage_against_repeated_single_term_competitors(
    recall_database, query, partial, terms
):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "z_partial", partial)
    for term_index, term in enumerate(terms):
        for index in range(3):
            add_fact(
                connection,
                authority,
                f"a_repeat_{term_index}_{index}",
                (term + " ") * 15 + "unrelated explanation " * 100,
            )
    # A stronger but ineligible match must not consume the candidate budget.
    add_fact(connection, authority, "a_hidden", query, eligible=False)
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    request = SearchRequest(query=query, overrides={"lexical_ranking": "per_term"})
    repository = RecallRepository(
        connection, authority, config, request=request, deadline=time.monotonic() + 5
    )

    assert "z_partial" in {row["unit_id"] for row in repository.lexical(query, 2)}


def test_quoted_phrase_does_not_admit_separated_words_through_fts(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "exact", "The morning shift starts at eight.")
    add_fact(connection, authority, "separated", "Morning planning follows the night shift.")
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    assert [row["unit_id"] for row in repository.anchors('"morning shift"', 10)] == ["exact"]
    assert "separated" not in {row["unit_id"] for row in repository.lexical('"morning shift"', 10)}


def test_quoted_phrase_ranks_remaining_words_before_literal_cap(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "a_unrelated", "The morning shift coffee rota changed.")
    add_fact(connection, authority, "z_target", "The morning shift staffing is short.")
    add_fact(
        connection,
        authority,
        "separated",
        "Morning planning follows the night shift staffing review.",
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    assert [row["unit_id"] for row in repository.anchors('"morning shift" staffing', 1)] == [
        "z_target"
    ]


def test_natural_hyphenated_query_keeps_partial_fts(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "balance", "I seek work and life balance.")
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    assert [row["unit_id"] for row in repository.lexical("work-life balance", 10)] == ["balance"]


def test_underscore_identifier_uses_exact_anchor_instead_of_partial_fts(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "exact", "The patient_42 record is current.")
    add_fact(connection, authority, "split", "The patient 42 record is current.")
    add_fact(connection, authority, "longer", "The patient_420 record is current.")
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    assert repository.lexical("patient_42", 10) == []
    assert [row["unit_id"] for row in repository.anchors("patient_42", 10)] == ["exact"]


@pytest.mark.parametrize("mode", ["fast", "normal", "deep"])
@pytest.mark.parametrize(
    ("query", "target", "other"),
    [
        ("村超 青旅", "看村超时住在车站旁的青旅", "村里的超市隔壁有青旅"),
        ("董存瑞的传记", "董存瑞的传记是深绿色", "董存和存瑞一起挑了蓝色的传记"),
        ("南京市长江大桥 日出", "南京市长江大桥的日出", "南京市长考察武汉长江大桥"),
        ("東京のラーメン", "東京のラーメンがおいしい", "東京のうどんがおいしい"),
        ("서울 라면", "서울에서 라면을 먹었다", "서울에서 우동을 먹었다"),
    ],
)
def test_script_pairs_reach_ranked_lexical_hits_and_cited_context(
    recall_database, mode, query, target, other
):
    from oam.retrieval.repository import RecallRepository
    from oam.retrieval.service import RecallService

    connection, authority = recall_database
    add_fact(connection, authority, "a_other", other, with_original=True)
    add_fact(connection, authority, "z_target", target, with_original=True)
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    request = SearchRequest(query=query, recall_level=mode, include={"chunks": False})
    repo = RecallRepository(
        connection, authority, config, request=request, deadline=time.monotonic() + 5
    )
    assert [r["unit_id"] for r in repo.lexical(query, 2)] == ["z_target", "a_other"]
    models = FixedModels(config.index.embedding_dimensions)
    service = RecallService(config, TransactionPool(connection), models, generation_id="generation")
    result = service.search(authority, request)
    assert target in result["context"] and "z_target" in result["context"]
    assert 0 < result["context_tokens"] <= getattr(config.search, mode).context_max_tokens


@pytest.mark.parametrize("mode", ["fast", "normal"])
def test_partial_pair_scores_match_full_or_query_with_repeats_and_multiple_fields(
    recall_database, mode
):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "repeat", "ラーメン ラーメン")
    add_fact(connection, authority, "partial", "ラーメンとカフェ")
    add_fact(connection, authority, "other", "서울역 앞")
    connection.execute(
        "UPDATE search_units SET lexical_title_simple='ラー ーメ メン' WHERE unit_id='repeat'"
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    query = "東京でラーメンとカフェを探している 서울역"
    repo = RecallRepository(
        connection,
        authority,
        config,
        deadline=time.monotonic() + 5,
        request=SearchRequest(query=query, recall_level=mode),
    )
    rows = repo.lexical(query, 3)
    assert {r["unit_id"] for r in rows} == {"repeat", "partial", "other"}
    # An absent English alternative exercises the general dictionary/scoring
    # path. It cannot contribute a posting, a position or a strict match.
    assert rows == repo.lexical(query + " kumquat", 3)


def test_fast_service_returns_cited_context_with_mode_total(recall_database):
    from oam.retrieval.service import RecallService

    connection, authority = recall_database
    add_fact(
        connection,
        authority,
        "apple",
        "I plant apple trees in my orchard.",
        with_original=True,
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    models = FixedModels(config.index.embedding_dimensions)
    connection.execute("SET LOCAL ROLE oam_api")
    service = RecallService(config, TransactionPool(connection), models, generation_id="generation")

    result = service.search(
        authority, SearchRequest(query="apple", recall_level="fast", include={"chunks": False})
    )

    assert result["items"][0]["unit_id"] == "apple"
    assert "apple trees" in result["context"]
    assert "source_id" in result["context"]
    assert result["context_tokens"] > 0
    assert result["context_tokens"] <= config.search.fast.context_max_tokens
    assert result["diagnostics"]["executed_stages"] == [
        "fts",
        "anchors",
        "embedding",
        "dense",
        "related_user_fact",
        "local_context_selection",
    ]
    assert result["diagnostics"]["generative_calls"] == 0
    assert result["diagnostics"]["executed_arms"] == ["lexical", "dense"]
    zero_share = SearchRequest(
        query="apple",
        include={"chunks": False},
    )
    zero_share._context_max_tokens = 0
    empty = service.search(authority, zero_share)
    assert empty["context"] == ""
    assert empty["items"] == []


def test_recall_reports_pending_partial_and_ready_from_current_index_operation(recall_database):
    from oam.retrieval.service import RecallService

    connection, authority = recall_database
    add_fact(
        connection,
        authority,
        "apple",
        "Apple orchard",
        with_original=True,
    )
    connection.execute(
        "INSERT INTO principals(tenant_id,principal_id,role,state) "
        "VALUES (%s,'reader','service','active')",
        (authority.tenant_id,),
    )
    connection.execute(
        "INSERT INTO operations(tenant_id,user_id,operation_id,principal_id,source_id,"
        "source_version,kind,schema_version,status) "
        "VALUES (%s,%s,'index','reader','apple',1,'retain',1,'running')",
        (authority.tenant_id, authority.user_id),
    )
    connection.execute(
        "INSERT INTO work_units(tenant_id,user_id,work_unit_id,operation_id,stage,input_digest,"
        "generation_id,status,attempts_remaining) VALUES (%s,%s,'work','index','index',%s,"
        "'generation','running',1)",
        (authority.tenant_id, authority.user_id, b"x" * 32),
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    service = RecallService(
        config,
        TransactionPool(connection),
        FixedModels(config.index.embedding_dimensions),
        generation_id="generation",
    )
    request = SearchRequest(
        query="apple",
        recall_level="fast",
        include={"chunks": False},
    )
    pending = service.search(authority, request)
    assert pending["items"][0]["unit_id"] == "apple"
    assert pending["diagnostics"]["readiness"] == "pending"
    assert pending["diagnostics"]["partial"] is True
    connection.execute(
        "UPDATE operations SET status='succeeded',stage_state=%s WHERE tenant_id=%s",
        (Jsonb({"extraction_coverage": "partial"}), authority.tenant_id),
    )
    partial = service.search(authority, request)
    assert partial["diagnostics"]["readiness"] == "partial"
    assert partial["diagnostics"]["partial"] is True
    connection.execute(
        "UPDATE operations SET stage_state=%s WHERE tenant_id=%s",
        (Jsonb({"extraction_coverage": "complete"}), authority.tenant_id),
    )
    ready = service.search(authority, request)
    assert ready["diagnostics"]["readiness"] == "ready"
    assert ready["diagnostics"]["partial"] is False


@pytest.mark.parametrize("mode", ["fast", "normal"])
def test_existing_memory_remains_recallable_after_recipe_change(recall_database, mode):
    from oam.retrieval.service import RecallService

    connection, authority = recall_database
    add_fact(
        connection, authority, "apple", "I plant apple trees in my orchard.", with_original=True
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    models = FixedModels(config.index.embedding_dimensions)
    connection.execute("SET LOCAL ROLE oam_api")
    service = RecallService(config, TransactionPool(connection), models, generation_id="new-recipe")

    result = service.search(
        authority, SearchRequest(query="apple", recall_level=mode, include={"chunks": False})
    )
    assert any(item["unit_id"] == "apple" for item in result["items"])
    assert "apple trees" in result["context"]


def test_readiness_selects_current_operations_without_rescanning_each_history(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    connection.execute(
        "INSERT INTO principals(tenant_id,principal_id,role,state) "
        "VALUES (%s,'reader','service','active')",
        (authority.tenant_id,),
    )
    source_count = 24
    for index in range(source_count):
        source_id = f"session-{index:02}"
        add_fact(connection, authority, source_id, f"History session {index}")
        connection.execute(
            "INSERT INTO operations(tenant_id,user_id,operation_id,principal_id,source_id,"
            "source_version,kind,schema_version,status,created_at) "
            "VALUES (%s,%s,%s,'reader',%s,1,'retain',1,'succeeded','2026-01-01')",
            (authority.tenant_id, authority.user_id, source_id, source_id),
        )
        connection.execute(
            "INSERT INTO work_units(tenant_id,user_id,work_unit_id,operation_id,stage,"
            "input_digest,generation_id,status,attempts_remaining) "
            "VALUES (%s,%s,%s,%s,'index',%s,'generation','succeeded',1)",
            (authority.tenant_id, authority.user_id, source_id, source_id, b"x" * 32),
        )
    # Neither consolidation nor a later PDF reading copy determines index readiness.
    failure = {"parse_coverage": "partial", "error": "failed"}
    for operation_id, kind, generation, stage_state, created in (
        ("wrong-generation", "retain", "other", failure, "2026-02-01"),
        ("consolidation", "consolidate", "generation", failure, "2026-02-02"),
        ("wrong-generation:pdf-page:1", "convert_pdf_page", "pdf-rendition-v1", {}, "2026-02-03"),
    ):
        connection.execute(
            "INSERT INTO operations(tenant_id,user_id,operation_id,principal_id,source_id,"
            "source_version,kind,schema_version,status,stage_state,created_at) "
            "VALUES (%s,%s,%s,'reader','session-00',1,%s,1,'failed_terminal',%s,%s)",
            (
                authority.tenant_id,
                authority.user_id,
                operation_id,
                kind,
                Jsonb(stage_state),
                created,
            ),
        )
        connection.execute(
            "INSERT INTO work_units(tenant_id,user_id,work_unit_id,operation_id,stage,"
            "input_digest,generation_id,status,attempts_remaining) "
            "VALUES (%s,%s,%s,%s,'index',%s,%s,'failed_terminal',1)",
            (
                authority.tenant_id,
                authority.user_id,
                operation_id,
                operation_id,
                b"x" * 32,
                generation,
            ),
        )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)
    plans = []
    execute = repository._execute

    def explain(query, parameters):
        plans.append(
            connection.execute("EXPLAIN (ANALYZE,FORMAT JSON) " + query, parameters).fetchone()[0][
                0
            ]["Plan"]
        )
        return execute(query, parameters)

    repository._execute = explain
    assert repository.user_state() == {
        "has_name_changes": False,
        "index_generation_id": "generation",
        "policy_epoch": 0,
        "accepted_seq": 0,
        "parse_partial": True,
        "readiness": "partial",
    }
    connection.execute(
        "UPDATE operations SET status='succeeded',stage_state='{}'::jsonb "
        "WHERE tenant_id=%s AND user_id=%s AND operation_id='wrong-generation'",
        (authority.tenant_id, authority.user_id),
    )
    assert repository.user_state()["readiness"] == "ready"

    def work_reads(node):
        own = (
            (
                node.get("Actual Rows", 0)
                + node.get("Rows Removed by Filter", 0)
                + node.get("Rows Removed by Index Recheck", 0)
            )
            * node.get("Actual Loops", 0)
            if node.get("Relation Name") == "work_units"
            else 0
        )
        return own + sum(work_reads(child) for child in node.get("Plans", ()))

    # Work proportional to the history; repeating all work per source is quadratic.
    assert work_reads(plans[0]) <= source_count * 4


def test_event_window_only_qualifies_temporal_candidates(recall_database):
    from datetime import UTC, datetime

    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    for node_id in ("a_hidden", "a_reference", "b_boundary", "c_event"):
        add_fact(connection, authority, node_id, "apple planting")
        date = datetime(2026, 2 if node_id == "b_boundary" else 1, 1, tzinfo=UTC)
        connection.execute(
            "INSERT INTO unit_times(tenant_id,user_id,annotation_id,unit_id,role,"
            "time_span,detail) "
            "VALUES (%s,%s,%s,%s,%s,%s,'{}')",
            (
                authority.tenant_id,
                authority.user_id,
                node_id,
                node_id,
                "date_reference" if node_id == "a_reference" else "event",
                Range(date, date, "[]"),
            ),
        )
    connection.execute(
        "UPDATE sources SET status='deleted' WHERE tenant_id=%s AND source_id='a_hidden'",
        (authority.tenant_id,),
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    request = SearchRequest(
        query="apple",
        time_basis="event",
        time_window={"start": "2026-01-01T00:00:00Z", "end": "2026-02-01T00:00:00Z"},
    )
    repository = RecallRepository(
        connection, authority, config, deadline=time.monotonic() + 5, request=request
    )

    assert [row["unit_id"] for row in repository.lexical("apple", 1)] == ["a_reference"]
    vector = (1.0,) + (0.0,) * (config.index.embedding_dimensions - 1)
    assert {row["unit_id"] for row in repository.dense(vector, 3)} == {
        "a_reference",
        "b_boundary",
        "c_event",
    }
    assert [row["unit_id"] for row in repository.hydrate(("b_boundary",))] == ["b_boundary"]
    assert [
        node.node_id
        for node in repository.temporal_nodes(("a_reference", "b_boundary", "c_event"), vector)
    ] == ["c_event"]
    assert [node.node_id for node in repository.temporal_candidates(vector, 1)] == ["c_event"]
    connection.execute(
        "UPDATE sources SET status='deleted' WHERE tenant_id=%s AND source_id='c_event'",
        (authority.tenant_id,),
    )
    assert repository.hydrate(("c_event",)) == []
    assert repository.temporal_candidates(vector, 1) == ()


def add_insight(connection, authority, unit_id, support_ids):
    values = (authority.tenant_id, authority.user_id, unit_id)
    connection.execute(
        "INSERT INTO insights(tenant_id,user_id,insight_id,revision,synthesis_text,input_digest,"
        "recipe_id,generation_id,visible_from) "
        "VALUES (%s,%s,%s,1,'Shared plan',%s,'test','generation',1)",
        (*values, b"i" * 32),
    )
    for support_id in support_ids:
        connection.execute(
            "INSERT INTO insight_support VALUES (%s,%s,%s,1,%s,1)", (*values, support_id)
        )
    dimensions = connection.execute("SELECT embedding_dimensions FROM index_settings").fetchone()[0]
    connection.execute(
        "INSERT INTO search_units(tenant_id,user_id,unit_id,kind,origin,"
        "insight_id,insight_revision,"
        "generation_id,content_text,locator,embedding,lexical_text) "
        "VALUES (%s,%s,%s,'insight','memory',%s,1,'generation',"
        "'Shared plan','{}',%s::vector,'shared plan')",
        (*values, unit_id, str([-1.0] + [0.0] * (dimensions - 1))),
    )


def test_a_fact_with_withdrawn_support_does_not_survive_on_its_other_support(recall_database):
    connection, authority = recall_database
    bind_user(connection.cursor(), authority)
    add_fact(connection, authority, "shared", "Shared wording")
    add_fact(connection, authority, "withdrawn", "Withdrawn wording")
    add_fact(connection, authority, "independent", "Independent wording")
    connection.execute(
        "INSERT INTO support(tenant_id,user_id,memory_id,evidence_id,passage_id,"
        "support_kind,span) VALUES (%s,%s,'shared','withdrawn','withdrawn','quote','{}')",
        (authority.tenant_id, authority.user_id),
    )

    before = connection.execute(
        f"WITH eligible AS ({ELIGIBLE_UNITS}) SELECT unit_id FROM eligible "
        "WHERE kind='fact' ORDER BY unit_id"
    ).fetchall()
    assert [row[0] for row in before] == ["independent", "shared", "withdrawn"]
    connection.execute(
        "UPDATE sources SET status='deleting',active_version=NULL WHERE tenant_id=%s "
        "AND user_id=%s AND source_id='withdrawn'",
        (authority.tenant_id, authority.user_id),
    )
    connection.execute(
        "UPDATE source_versions SET status='excluded' WHERE tenant_id=%s AND user_id=%s "
        "AND source_id='withdrawn'",
        (authority.tenant_id, authority.user_id),
    )

    after = connection.execute(
        f"WITH eligible AS ({ELIGIBLE_UNITS}) SELECT unit_id FROM eligible "
        "WHERE kind='fact' ORDER BY unit_id"
    ).fetchall()
    assert [row[0] for row in after] == ["independent"]


def test_insight_requires_current_immutable_support_revision(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "a", "First support")
    add_fact(connection, authority, "b", "Second support")
    add_insight(connection, authority, "parent", ("a", "b"))
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)
    hydrated = repository.hydrate(("parent",))
    assert [row["unit_id"] for row in hydrated] == ["parent"]
    assert hydrated[0]["subtype"] == "general_insights"
    assert hydrated[0]["supports"] == [
        {"memory_id": "a", "support_revision": 1},
        {"memory_id": "b", "support_revision": 1},
    ]
    connection.execute(
        "UPDATE insight_support SET support_revision=2 WHERE tenant_id=%s AND memory_id='a'",
        (authority.tenant_id,),
    )
    assert repository.hydrate(("parent",)) == []


def test_hydrated_insight_orders_shared_passage_support_by_memory_id(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "z", "z claim")
    add_fact(connection, authority, "a", "a claim")
    connection.execute(
        "INSERT INTO support(tenant_id,user_id,memory_id,evidence_id,passage_id,"
        "support_kind,span) VALUES (%s,%s,'a','z','z','quote',%s)",
        (authority.tenant_id, authority.user_id, Jsonb({"quote": " c"})),
    )
    add_insight(connection, authority, "parent", ("z", "a"))
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    citations = repository.hydrate(("parent",))[0]["citations"]
    assert [(item["source_id"], item["passage_id"], item["span"]) for item in citations] == [
        ("a", "a", {"quote": "a claim"}),
        ("z", "z", {"quote": " c"}),
        ("z", "z", {"quote": "z claim"}),
    ]


def test_recall_planning_settings_are_transaction_local(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL jit=on")
    connection.execute("SET LOCAL plan_cache_mode=force_generic_plan")
    with connection.transaction(force_rollback=True):
        RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)
        assert connection.execute("SHOW jit").fetchone()[0] == "off"
        assert connection.execute("SHOW plan_cache_mode").fetchone()[0] == "force_custom_plan"
    assert connection.execute("SHOW jit").fetchone()[0] == "on"
    assert connection.execute("SHOW plan_cache_mode").fetchone()[0] == "force_generic_plan"


@pytest.mark.parametrize("mode", ["normal"])
def test_normal_follows_causal_direction_without_expanding_l2_siblings(recall_database, mode):
    from oam.retrieval.service import RecallService

    connection, authority = recall_database
    for node in ("move", "rent", "job", "other", "reverse", "cheap"):
        add_fact(
            connection,
            authority,
            node,
            "anchorword" if node == "move" else node,
            direction=1.0 if node == "move" else -1.0,
            with_original=True,
        )
    for source, target in (
        ("move", "rent"),
        ("rent", "job"),
        ("job", "other"),
        ("reverse", "move"),
    ):
        connection.execute(
            "INSERT INTO unit_links VALUES (%s,%s,%s,%s,'caused_by',1)",
            (authority.tenant_id, authority.user_id, source, target),
        )
    add_insight(connection, authority, "plan", ("move", "cheap"))
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    tier = getattr(config.search, mode).model_copy(update={"channel_candidates": 1})
    config = config.model_copy(
        update={"search": config.search.model_copy(update={mode: tier, "causal_graph": True})}
    )
    service = RecallService(
        config,
        TransactionPool(connection),
        FixedModels(config.index.embedding_dimensions),
        generation_id="generation",
    )

    result = service.search(
        authority,
        SearchRequest(
            query="anchorword",
            recall_level=mode,
            include={"chunks": False},
        ),
    )

    ids = {item["unit_id"] for item in result["items"]}
    assert ids == {"move", "rent", "job"}
    assert "graph" in result["diagnostics"]["executed_stages"]
    assert "rerank" in result["diagnostics"]["omitted_stages"]
    assert result["diagnostics"]["degraded"] == []


@pytest.mark.parametrize("mode", ["fast", "normal"])
def test_temporal_sql_discovers_six_hops_and_rejects_hidden_bridge(recall_database, mode):
    from datetime import UTC, datetime

    from oam.retrieval.service import RecallService

    connection, authority = recall_database
    instant = datetime(2026, 1, 6, tzinfo=UTC)
    for index in range(7):
        node = f"node{index}"
        add_fact(
            connection,
            authority,
            node,
            "anchorword" if index == 0 else f"Linked event {index}",
            direction=1 if index == 0 else 0.2,
            with_original=True,
        )
        connection.execute(
            "INSERT INTO unit_times VALUES (%s,%s,%s,%s,'event',%s,'{}')",
            (authority.tenant_id, authority.user_id, node, node, Range(instant, instant, "[]")),
        )
        if index:
            previous = f"node{index - 1}"
            connection.execute(
                "INSERT INTO temporal_links VALUES (%s,%s,'event',%s,%s,%s,%s,0,1)",
                (authority.tenant_id, authority.user_id, previous, node, previous, node),
            )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    # Isolate temporal traversal from the separately tested exchange-selection gate.
    tier = getattr(config.search, mode).model_copy(update={"channel_candidates": 1})
    config = config.model_copy(
        update={
            "search": config.search.model_copy(
                update={
                    mode: tier,
                    "partial_match_gate": "off",
                    "graph_seed_max": 1,
                    "temporal_seed_max": 1,
                }
            )
        }
    )
    service = RecallService(
        config,
        TransactionPool(connection),
        FixedModels(config.index.embedding_dimensions),
        generation_id="generation",
    )
    request = (
        SearchRequest(
            query="last week what I did",
            recall_level="fast",
            reference_time="2026-01-14T12:00:00Z",
            include={"chunks": False},
        )
        if mode == "fast"
        else SearchRequest(
            query="anchorword",
            recall_level="normal",
            time_basis="event",
            time_window={"start": "2026-01-01T00:00:00Z", "end": "2026-01-11T00:00:00Z"},
            include={"chunks": False},
        )
    )

    result = service.search(authority, request)

    assert {item["unit_id"] for item in result["items"]} == {f"node{i}" for i in range(7)}
    sixth = next(item for item in result["items"] if item["unit_id"] == "node6")
    assert sixth["paths"][0]["nodes"] == [f"node{i}" for i in range(7)]
    assert len(sixth["paths"][0]["edge_ids"]) == 6
    if mode == "fast":
        assert result["diagnostics"]["query_time"]["status"] == "inferred"
        assert "temporal" in result["diagnostics"]["executed_stages"]
        assert result["diagnostics"]["generative_calls"] == 0
    connection.execute(
        "UPDATE evidence SET learning_eligible=false WHERE tenant_id=%s AND evidence_id='node2'",
        (authority.tenant_id,),
    )
    hidden = service.search(authority, request)
    assert {item["unit_id"] for item in hidden["items"]} == {"node0", "node1"}


@pytest.mark.parametrize("allow_partial", [False, True])
def test_configured_reranker_failure_obeys_partial_policy(recall_database, allow_partial):
    from oam.retrieval.service import RecallService, RecallUnavailable

    connection, authority = recall_database
    add_fact(
        connection,
        authority,
        "apple",
        "Apple orchard",
        with_original=True,
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    from oam.config import ModelsConfig

    models_config = ModelsConfig.model_validate(
        {
            "reranker": {
                "protocol": "openai_compatible",
                "model": "synthetic-ranker",
                "endpoint_env": "SYNTHETIC_URL",
                "capabilities": ["rerank"],
            },
        }
    )
    config = config.model_copy(update={"models": models_config})

    class FailingReranker(FixedModels):
        def rerank(self, query, documents, *, timeout_seconds):
            raise RuntimeError("synthetic scoring failure")

    service = RecallService(
        config,
        TransactionPool(connection),
        FailingReranker(config.index.embedding_dimensions),
        generation_id="generation",
    )
    request = SearchRequest(
        query="apple",
        recall_level="normal",
        allow_partial=allow_partial,
        include={"chunks": False},
    )
    if not allow_partial:
        with pytest.raises(RecallUnavailable, match="rerank"):
            service.search(authority, request)
    else:
        result = service.search(authority, request)
        assert result["items"][0]["unit_id"] == "apple"
        assert result["diagnostics"]["degraded"] == ["rerank"]


@pytest.mark.parametrize("mode", ["normal"])
def test_configured_reranker_scores_once_and_controls_final_order(recall_database, mode):
    from oam.config import ModelsConfig
    from oam.models.runtime import RerankResult
    from oam.retrieval.service import RecallService

    connection, authority = recall_database
    add_fact(
        connection,
        authority,
        "a",
        "Apple orchard A",
        with_original=True,
    )
    add_fact(
        connection,
        authority,
        "b",
        "Apple orchard B",
        with_original=True,
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    config = config.model_copy(
        update={
            "models": ModelsConfig.model_validate(
                {
                    "reranker": {
                        "protocol": "openai_compatible",
                        "model": "synthetic-ranker",
                        "endpoint_env": "SYNTHETIC_URL",
                        "capabilities": ["rerank"],
                    },
                }
            )
        }
    )

    class ScoringModels(FixedModels):
        calls = 0

        def rerank(self, query, documents, *, timeout_seconds):
            self.calls += 1
            assert query == "apple" and sorted(documents) == [
                "Apple orchard A",
                "Apple orchard A",
                "Apple orchard B",
                "Apple orchard B",
            ]
            return RerankResult(
                scores=tuple(0.9 if text == "Apple orchard B" else 0.2 for text in documents),
                usage=Usage(),
            )

    models = ScoringModels(config.index.embedding_dimensions)
    service = RecallService(config, TransactionPool(connection), models, generation_id="generation")
    result = service.search(
        authority,
        SearchRequest(
            query="apple",
            recall_level=mode,
            include={"chunks": False},
        ),
    )
    assert [item["unit_id"] for item in result["items"]] == ["b", "a"]
    assert models.calls == 1
    assert "rerank" in result["diagnostics"]["executed_stages"]


def test_failed_embedding_preserves_completed_text_arm_when_partial_allowed(recall_database):
    from oam.retrieval.service import RecallService, RecallUnavailable

    connection, authority = recall_database
    add_fact(
        connection,
        authority,
        "apple",
        "Apple orchard",
        with_original=True,
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config

    class FailedEmbedding:
        def embed(self, *args, **kwargs):
            raise RuntimeError("synthetic embedding unavailable")

    service = RecallService(
        config, TransactionPool(connection), FailedEmbedding(), generation_id="generation"
    )

    result = service.search(
        authority,
        SearchRequest(
            query="apple",
            allow_partial=True,
            include={"chunks": False},
        ),
    )

    assert result["items"][0]["unit_id"] == "apple"
    assert result["diagnostics"]["degraded"] == ["embedding"]
    with pytest.raises(RecallUnavailable, match="embedding"):
        service.search(
            authority,
            SearchRequest(
                query="apple",
                include={"chunks": False},
            ),
        )


def test_embedding_overlaps_real_lexical_read_and_both_drain(recall_database, monkeypatch):
    from threading import Event

    from oam.retrieval.repository import RecallRepository
    from oam.retrieval.service import RecallService

    connection, authority = recall_database
    add_fact(
        connection,
        authority,
        "apple",
        "Apple orchard",
        with_original=True,
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    text_started, embedding_started, text_finished = Event(), Event(), Event()
    original = RecallRepository.lexical

    def lexical(repository, query, limit):
        text_started.set()
        assert embedding_started.wait(1), "embedding did not overlap lexical retrieval"
        result = original(repository, query, limit)
        text_finished.set()
        return result

    monkeypatch.setattr(RecallRepository, "lexical", lexical)

    class OverlappingEmbedding(FixedModels):
        def embed(self, texts, *, timeout_seconds, preserve_input=False):
            embedding_started.set()
            assert text_started.wait(1), "lexical retrieval never started"
            assert text_finished.wait(1), "lexical SQL did not complete during embedding"
            return super().embed(texts, timeout_seconds=timeout_seconds)

    service = RecallService(
        config,
        TransactionPool(connection),
        OverlappingEmbedding(config.index.embedding_dimensions),
        generation_id="generation",
    )

    result = service.search(
        authority,
        SearchRequest(
            query="apple",
            include={"chunks": False},
        ),
    )

    assert result["items"][0]["unit_id"] == "apple"
    assert text_finished.is_set()


def test_graph_sql_filters_hidden_neighbors_before_each_direction_cap(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    for node, eligible in (
        ("seed", True),
        ("a_hidden", False),
        ("z_visible", True),
        ("incoming", True),
    ):
        add_fact(connection, authority, node, node + " garden", eligible=eligible)
    from oam.indexing.entities import EntityRepository

    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    entities = EntityRepository(
        connection, config, generation_id="generation", key=(authority.tenant_id, authority.user_id)
    )
    for node in ("seed", "a_hidden", "z_visible"):
        entities.publish_fact(
            node,
            ("garden",),
            node + " garden",
            references=()
            if node == "seed"
            else ({"name": "garden", "reference_id": "seed", "quote": node + " garden"},),
        )
    for source, target, weight in (("a_hidden", "seed", 1.0), ("incoming", "seed", 0.9)):
        connection.execute(
            "INSERT INTO unit_links VALUES (%s,%s,%s,%s,'semantic',%s)",
            (authority.tenant_id, authority.user_id, source, target, weight),
        )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    config = config.model_copy(
        update={
            "search": config.search.model_copy(
                update={"links_per_seed": 1, "entity_candidates_per_entity": 1}
            )
        }
    )
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)
    vector = (1.0,) + (0.0,) * (config.index.embedding_dimensions - 1)
    statements = []
    execute = repository._execute

    def record_statement(sql, parameters=()):
        statements.append(sql)
        return execute(sql, parameters)

    repository._execute = record_statement

    ranks, paths = repository.ordinary(("seed",), vector)

    assert len(statements) == 1
    assert set(ranks) == {"incoming", "z_visible"}
    assert paths["incoming"][0]["relation"] == "semantic"
    assert (
        paths["z_visible"][0]["entity"]
        == connection.execute(
            "SELECT entity_id FROM unit_entities WHERE unit_id='seed'"
        ).fetchone()[0]
    )


def test_temporal_witness_role_is_checked_before_neighbor_cap(recall_database):
    from datetime import UTC, datetime

    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    instant = datetime(2026, 1, 6, tzinfo=UTC)
    for node in ("a_seed", "b_wrong", "c_valid", "d_valid", "aa_seed"):
        add_fact(connection, authority, node, node)
        connection.execute(
            "INSERT INTO unit_times VALUES (%s,%s,%s,%s,'event',%s,'{}')",
            (authority.tenant_id, authority.user_id, node, node, Range(instant, instant, "[]")),
        )
    connection.execute(
        "INSERT INTO unit_times VALUES "
        "(%s,%s,'wrong-reference','b_wrong','date_reference',%s,'{}')",
        (authority.tenant_id, authority.user_id, Range(instant, instant, "[]")),
    )
    for source, target, witness, weight in (
        ("a_seed", "b_wrong", "wrong-reference", 1.0),
        ("a_seed", "c_valid", "c_valid", 0.9),
        ("aa_seed", "b_wrong", "wrong-reference", 0.2),
        ("aa_seed", "d_valid", "d_valid", 0.1),
    ):
        connection.execute(
            "INSERT INTO temporal_links VALUES (%s,%s,'event',%s,%s,%s,%s,0,%s)",
            (authority.tenant_id, authority.user_id, source, target, source, witness, weight),
        )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    request = SearchRequest(
        query="seed",
        time_basis="event",
        time_window={"start": "2026-01-01T00:00:00Z", "end": "2026-01-11T00:00:00Z"},
    )
    repository = RecallRepository(
        connection, authority, config, request=request, deadline=time.monotonic() + 5
    )

    neighbors = repository.temporal_neighbors(
        "a_seed", (1.0,) + (0.0,) * (config.index.embedding_dimensions - 1), 1
    )

    assert [edge.target.node_id for edge in neighbors] == ["c_valid"]
    vector = (1.0,) + (0.0,) * (config.index.embedding_dimensions - 1)
    sources = ("a_seed", "aa_seed")
    batched = repository.temporal_neighbors_batch(sources, vector, 1)
    assert batched == {
        source: repository.temporal_neighbors(source, vector, 1) for source in sources
    }
    assert {
        source: [edge.target.node_id for edge in edges] for source, edges in batched.items()
    } == {"a_seed": ["c_valid"], "aa_seed": ["d_valid"]}


def test_strict_window_requires_every_insight_support_to_match(recall_database):
    from datetime import UTC, datetime

    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    for node, month in (("a", 1), ("b", 2)):
        add_fact(connection, authority, node, node)
        date = datetime(2026, month, 6, tzinfo=UTC)
        connection.execute(
            "INSERT INTO unit_times VALUES (%s,%s,%s,%s,'event',%s,'{}')",
            (authority.tenant_id, authority.user_id, node, node, Range(date, date, "[]")),
        )
    add_insight(connection, authority, "plan", ("a", "b"))
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    request = SearchRequest(
        query="plan",
        time_basis="event",
        time_window={"start": "2026-01-01T00:00:00Z", "end": "2026-02-01T00:00:00Z"},
    )
    repository = RecallRepository(
        connection, authority, config, request=request, deadline=time.monotonic() + 5
    )

    assert [row["unit_id"] for row in repository.hydrate(("plan",))] == ["plan"]
    assert [row["unit_id"] for row in repository.hydrate(("a", "b"))] == ["a", "b"]
    assert repository.temporal_matches(("a", "b", "plan")) == ("a",)
    connection.execute(
        "UPDATE unit_times SET time_span=tstzrange('2026-01-06','2026-01-06','[]') "
        "WHERE tenant_id=%s AND unit_id='b'",
        (authority.tenant_id,),
    )
    assert repository.temporal_matches(("a", "b", "plan")) == ("a", "b", "plan")


def test_expired_host_deadline_dispatches_no_model_request(recall_database):
    from datetime import UTC, datetime, timedelta

    from oam.retrieval.service import RecallService

    connection, authority = recall_database
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    service = RecallService(
        config, TransactionPool(connection), object(), generation_id="generation"
    )
    with pytest.raises(TimeoutError, match="deadline"):
        service.search(
            authority,
            SearchRequest(
                query="apple",
                include={"chunks": False},
            ),
            deadline_at=datetime.now(UTC) - timedelta(seconds=1),
        )


def test_point_time_basis_is_visible_in_returned_evidence(recall_database):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "apple", "Apple orchard")
    connection.execute(
        "UPDATE search_units SET mentioned_at='2026-01-03T00:00:00Z' WHERE tenant_id=%s",
        (authority.tenant_id,),
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)

    row = repository.hydrate(("apple",))[0]

    assert {"role": "mentioned", "at": "2026-01-03T00:00:00+00:00"} in row["time_evidence"]


@pytest.mark.parametrize(("mode", "limit"), [("fast", 64), ("normal", 1)])
def test_dense_orders_similarity_and_bounds_tied_candidates(recall_database, mode, limit):
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    add_fact(connection, authority, "z_first_inserted", "Orchard maintenance report.")
    add_fact(connection, authority, "a_later_inserted", "A separate orchard report.")
    add_fact(connection, authority, "0_less_relevant", "A related orchard topic.", direction=0.8)
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    vector = (1.0,) + (0.0,) * (config.index.embedding_dimensions - 1)
    repository = RecallRepository(
        connection,
        authority,
        config,
        deadline=time.monotonic() + 5,
        request=SearchRequest(query="orchard", recall_level=mode),
    )
    identifiers = [row["unit_id"] for row in repository.dense(vector, limit)]
    tied = {"a_later_inserted", "z_first_inserted"}
    if limit == 1:
        assert len(identifiers) == 1 and identifiers[0] in tied
    else:
        assert len(identifiers) == 3
        assert set(identifiers[:2]) == tied
        assert identifiers[2] == "0_less_relevant"


def test_hnsw_executes_and_matches_exact_scoped_neighbors(recall_database, monkeypatch):
    from oam.db.context import bind_user
    from oam.retrieval.repository import RecallRepository

    connection, authority = recall_database
    count = 512
    for index in range(count):
        add_fact(
            connection,
            authority,
            f"candidate{index:04d}",
            f"Synthetic point {index}",
            direction=0.2 + index / count * 0.7,
        )
    for table in (
        "search_units",
        "memories",
        "support",
        "passages",
        "evidence",
        "sources",
        "source_versions",
    ):
        connection.execute(f"ANALYZE {table}")
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    vector = (1.0,) + (0.0,) * (config.index.embedding_dimensions - 1)
    connection.execute("SET LOCAL ROLE oam_api")
    bind_user(connection.cursor(), authority)
    connection.execute("SET LOCAL hnsw.iterative_scan='strict_order'")
    repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 10)
    calls = []
    original = repository._execute

    def capture(sql, parameters, **options):
        calls.append((sql, parameters))
        return original(sql, parameters, **options)

    monkeypatch.setattr(repository, "_execute", capture)
    approximate = repository.dense(vector, 5)
    query, parameters = calls[-1]
    parameters = {
        **parameters,
        "ann_tenant": authority.tenant_id,
        "ann_user": authority.user_id,
    }
    plan = connection.execute("EXPLAIN (ANALYZE,FORMAT JSON) " + query, parameters).fetchone()[0][
        0
    ]["Plan"]

    def nodes(node):
        yield node
        for child in node.get("Plans", ()):
            yield from nodes(child)

    executed = [
        node
        for node in nodes(plan)
        if node.get("Index Name") == "search_units_embedding" and node["Actual Loops"] > 0
    ]
    assert executed, [
        (node["Node Type"], node.get("Index Name"), node.get("Actual Rows")) for node in nodes(plan)
    ]
    connection.execute("SET LOCAL enable_seqscan=on")
    connection.execute("SET LOCAL enable_indexscan=off")
    connection.execute("SET LOCAL enable_bitmapscan=off")
    exact_query = query.replace(
        "ORDER BY u.embedding <=> %(vector)s::vector LIMIT",
        "ORDER BY (u.embedding <=> %(vector)s::vector)+0,u.unit_id LIMIT",
    )
    exact = original(exact_query, parameters)
    assert (
        [row["unit_id"] for row in approximate]
        == [row["unit_id"] for row in exact]
        == [f"candidate{index:04d}" for index in range(count - 1, count - 6, -1)]
    )


@pytest.mark.parametrize("pipeline_supported", (False, True))
@pytest.mark.parametrize(
    ("query", "error"),
    (
        ("SELECT 1/0", psycopg.errors.DivisionByZero),
        ("SELECT pg_sleep(0.25)", psycopg.errors.QueryCanceled),
    ),
)
def test_recall_query_failure_and_deadline_leave_connection_usable(
    recall_database, monkeypatch, pipeline_supported, query, error
):
    from oam.retrieval.repository import RecallRepository

    if pipeline_supported and not psycopg.Pipeline.is_supported():
        pytest.skip("pipeline transport requires a supported client library")
    monkeypatch.setattr(psycopg.Pipeline, "is_supported", staticmethod(lambda: pipeline_supported))
    connection, authority = recall_database
    add_fact(connection, authority, "visible", "A supported current fact.")
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SELECT set_config('oam.user_id','outer-scope',true)")
    before = connection.execute(
        "SELECT current_setting('statement_timeout'),current_setting('oam.user_id',true)"
    ).fetchone()
    with pytest.raises(error), connection.transaction():
        repository = RecallRepository(
            connection, authority, config, deadline=time.monotonic() + 0.05
        )
        timeout = repository._execute("SELECT current_setting('statement_timeout') AS value")[0]
        assert timeout["value"] != "0"
        repository._execute(query)
    assert connection.pgconn.pipeline_status == psycopg.pq.PipelineStatus.OFF
    assert (
        connection.execute(
            "SELECT current_setting('statement_timeout'),current_setting('oam.user_id',true)"
        ).fetchone()
        == before
    )
    with connection.transaction():
        repository = RecallRepository(connection, authority, config, deadline=time.monotonic() + 5)
        assert [row["unit_id"] for row in repository.hydrate(("visible",))] == ["visible"]


class TransactionPool:
    def __init__(self, connection):
        self._connection = connection

    @contextmanager
    def connection(self, *, timeout):
        assert timeout > 0
        yield self._connection


class FixedModels:
    def __init__(self, dimensions):
        self.dimensions = dimensions

    def embed(self, texts, *, timeout_seconds, preserve_input=False):
        assert timeout_seconds > 0
        return EmbeddingResult(
            vectors=((1.0,) + (0.0,) * (self.dimensions - 1),),
            usage=Usage(input_tokens=1, output_tokens=0, total_tokens=1, coverage="complete"),
        )


def test_empty_user_recall_returns_empty_result(recall_database):
    from oam.retrieval.service import RecallService

    connection, authority = recall_database
    connection.execute(
        "UPDATE users SET index_generation_id=NULL WHERE tenant_id=%s AND user_id=%s",
        (authority.tenant_id, authority.user_id),
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    connection.execute("SET LOCAL ROLE oam_api")
    result = RecallService(
        config,
        TransactionPool(connection),
        FixedModels(config.index.embedding_dimensions),
        generation_id="current",
    ).search(authority, SearchRequest(query="apple", recall_level="fast"))
    assert result["items"] == []
    assert result["context"] == ""


@pytest.mark.parametrize(
    "case",
    [
        "unique",
        "ambiguous",
        "stale_seed",
        "one_term",
        "outside_quote",
        "common",
        "overlap",
        "repeated",
        "prefix",
    ],
)
def test_later_original_requires_semantic_and_grounded_lexical_support(recall_database, case):
    from oam.retrieval.repository import RecallRepository

    db, auth = recall_database
    first, later = "2026-03-02T08:00:00Z", "2026-03-04T08:00:00Z"
    anchor = {
        "overlap": "王小明买了雨伞",
        "repeated": "小满今天去了小满堂",
        "prefix": "Snowfall changed the snow",
    }.get(case, "Orchard fence survey is pending")
    update = {
        "one_term": "Another survey arrived",
        "overlap": "王小明准备去游泳",
        "repeated": "小满堂开门了",
        "prefix": "Snowfall and snow",
    }
    add_user_passage(db, auth, "prior", anchor, first)
    scope = auth.tenant_id, auth.user_id
    db.execute(
        "UPDATE support SET span=%s WHERE tenant_id=%s AND user_id=%s AND memory_id='prior'",
        (Jsonb({"role": "user", "quote": "survey" if case == "outside_quote" else anchor}), *scope),
    )
    for uid, text, at, score in [
        (
            "answer",
            update.get(case, "The fence survey arrived"),
            later,
            0.85,
        ),
        ("old", "Orchard fence survey", first, 0.99),
        ("unrelated", "Orchard fence survey", later, 0.35),
        ("wrong_speaker", "Orchard fence survey", later, 0.98),
        ("revoked", "Orchard fence survey", later, 0.99),
        ("other_generation", "Orchard fence survey", later, 0.96),
    ]:
        add_user_passage(db, auth, uid, text, at, direction=score)
    if case == "ambiguous":
        add_user_passage(db, auth, "rival", "Another fence survey arrived", later, direction=0.81)
    if case == "common":
        for i in range(24):
            add_user_passage(db, auth, f"fence{i}", "Fence painting", later, direction=0.95)
    db.execute(
        "UPDATE evidence SET learning_eligible=false "
        "WHERE tenant_id=%s AND user_id=%s AND evidence_id=%s",
        (*scope, "prior" if case == "stale_seed" else "revoked"),
    )
    db.execute(
        "UPDATE search_units SET locator=%s WHERE tenant_id=%s AND user_id=%s "
        "AND unit_id='wrong_speaker_passage'",
        (Jsonb({"role": "assistant"}), *scope),
    )
    db.execute(
        "UPDATE search_units SET generation_id='other' WHERE tenant_id=%s AND user_id=%s "
        "AND unit_id='other_generation_passage'",
        scope,
    )
    db.execute(
        "UPDATE passages SET generation_id='other' WHERE tenant_id=%s AND user_id=%s "
        "AND passage_id='other_generation'",
        scope,
    )
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    db.execute("SET LOCAL ROLE oam_api")
    repo = RecallRepository(db, auth, config, deadline=time.monotonic() + 5)
    assert repo.later_user_original("prior", "prior_passage") == (
        "answer_passage" if case in {"unique", "common", "prefix"} else None
    )


@pytest.mark.parametrize("overflow", [False, True])
def test_reference_candidates_are_private_bounded_and_current(recall_database, overflow):
    from oam.retrieval.repository import RecallRepository

    db, auth = recall_database
    scope = auth.tenant_id, auth.user_id
    first, later = "2026-04-03T00:00:00Z", "2026-04-05T00:00:00Z"
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    names = ["prior", "later", "same_time", "assistant", "hidden", "different", "unlinked"]
    if overflow:
        names.extend(f"also-{i}" for i in range(config.search.links_per_seed))
    for name in names:
        when = first if name in {"prior", "same_time"} else later
        add_user_passage(db, auth, name, "Harbor license paperwork", when)
        private = {"role": "assistant" if name == "assistant" else "user"}
        if name not in {"prior", "unlinked"}:
            private["related_existing_ids"] = ["prior"]
        db.execute(
            "UPDATE search_units SET locator=locator||%s, mentioned_at=%s "
            "WHERE tenant_id=%s AND user_id=%s AND unit_id=%s",
            (Jsonb(private), when, *scope, name),
        )
    db.execute(
        "UPDATE support SET support_kind='source',span=span||%s WHERE tenant_id=%s AND user_id=%s",
        (Jsonb({"role": "user"}), *scope),
    )
    db.execute(
        "UPDATE evidence SET learning_eligible=false WHERE tenant_id=%s AND user_id=%s "
        "AND evidence_id='hidden'",
        scope,
    )
    db.execute(
        "UPDATE search_units SET generation_id='another' WHERE tenant_id=%s AND user_id=%s "
        "AND source_id='different'",
        scope,
    )
    db.execute("SET LOCAL ROLE oam_api")
    repo = RecallRepository(db, auth, config, deadline=time.monotonic() + 5)
    expected = [] if overflow else [("later", "later_passage")]
    assert repo.referencing_user_facts("prior") == expected
    assert "related_existing_ids" not in str(repo.hydrate(("later",)))
    assert repo.referencing_user_facts("prior", single_reference=True) == expected
    db.execute("RESET ROLE")
    db.execute(
        "UPDATE search_units SET locator=locator||%s "
        "WHERE tenant_id=%s AND user_id=%s AND unit_id='later'",
        (Jsonb({"related_existing_ids": ["prior", "another"]}), *scope),
    )
    db.execute("SET LOCAL ROLE oam_api")
    assert repo.referencing_user_facts("prior", single_reference=True) == []
    assert repo.referencing_user_facts("prior") == expected


@pytest.mark.parametrize("ranking", ["whole_query", "per_term"])
@pytest.mark.parametrize("multiple_subjects", [False, True])
def test_entity_reference_requires_one_eligible_fact_before_lexical_limit(
    recall_database, ranking, multiple_subjects
):
    from oam.indexing.entities import EntityRepository
    from oam.retrieval.repository import RecallRepository

    db, auth = recall_database
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    entities = EntityRepository(
        db, config, generation_id="generation", key=(auth.tenant_id, auth.user_id)
    )
    request = SearchRequest(
        query="Atlas survey",
        recall_level="fast",
        overrides={"entity_semantic_graph": "corroborated", "lexical_ranking": ranking},
    )
    repo = RecallRepository(db, auth, config, deadline=time.monotonic() + 5, request=request)
    initial = "Atlas survey near Beacon Harbor" if multiple_subjects else "Atlas survey"
    for node, text in [("port", initial), ("other", "Atlas passage")]:
        add_fact(db, auth, node, text)
        names = ("Atlas", "Beacon Harbor") if node == "port" and multiple_subjects else ("Atlas",)
        entities.publish_fact(node, names, text)
        db.execute("SET LOCAL ROLE oam_api")
        hit = repo.lexical(request.query, 1)[0]
        assert hit["unit_id"] == "port" and hit["entity_match"]
        eligible = node == "port" and not multiple_subjects
        assert hit.get("sole_entity_fact") == ("port" if eligible else None)
        db.execute("RESET ROLE")


def test_earlier_user_reference_needs_one_visible_direct_target(recall_database):
    from oam.retrieval.repository import RecallRepository

    db, auth = recall_database
    scope = auth.tenant_id, auth.user_id
    earlier = "2026-04-03T00:00:00Z"
    later = "2026-04-05T00:00:00Z"
    for name, refs in {
        "prior": [],
        "repeat": ["prior"],
        "ambiguous": ["prior", "another"],
        "self": ["self"],
        "wrong": ["foreign"],
        "assistant": ["prior"],
    }.items():
        when = earlier if name == "prior" else later
        add_user_passage(db, auth, name, "Harbor license paperwork", when)
        locator = {
            "role": "assistant" if name == "assistant" else "user",
            "related_existing_ids": refs,
        }
        db.execute(
            "UPDATE search_units SET locator=locator||%s, mentioned_at=%s "
            "WHERE tenant_id=%s AND user_id=%s AND unit_id=%s",
            (Jsonb(locator), when, *scope, name),
        )
    db.execute(
        "UPDATE support SET support_kind='source',span=span||%s WHERE tenant_id=%s AND user_id=%s",
        (Jsonb({"role": "user"}), *scope),
    )
    db.execute("SET LOCAL ROLE oam_api")
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    repo = RecallRepository(db, auth, config, deadline=time.monotonic() + 5)
    seeds = ["prior", "repeat", "ambiguous", "self", "wrong", "assistant"]
    assert repo.earlier_user_references(seeds) == [("repeat", "prior", "prior_passage")]
    assert "related_existing_ids" not in str(repo.hydrate(("repeat",)))
    db.execute("RESET ROLE")
    db.execute(
        "UPDATE evidence SET learning_eligible=false WHERE tenant_id=%s AND user_id=%s "
        "AND evidence_id='prior'",
        scope,
    )
    db.execute("SET LOCAL ROLE oam_api")
    assert repo.earlier_user_references(seeds) == []
