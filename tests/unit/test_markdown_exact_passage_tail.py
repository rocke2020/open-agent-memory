"""Exact native passage evidence refines only measured Markdown tail slots."""

from test_resource_guided_recall import resource

from oam.retrieval import resource_ranking
from oam.retrieval.context import context_token_count, render_context


def test_exact_passage_tail_preserves_head_missing_slots_other_origins_and_all_text():
    pages = [{"unit_id": f"p{i}", "source_id": f"s{i}", "source_version": 1} for i in range(14)]
    items = [resource(f"u{i}", f"s{i}", 0, f"Distinct evidence {i}.") for i in range(14)]
    other = resource("pdf", "pdf-source", 0, "PDF evidence.")
    other["citations"][0]["page"] = 1
    memory = resource("memory", "memory-source", 0, "Memory evidence.")
    memory["origin"] = "memory"
    items.insert(7, other)
    items.insert(4, memory)
    key = resource_ranking.markdown_page_selector(pages)
    # Exact u11 should overtake u5; missing u6 must retain its slot.
    dense = ["u11", "u8", "u10", "u9", "u7", *[f"absent-{i}" for i in range(30)], "u5"]
    rank = resource_ranking.rank_cited_markdown_passage_tail
    result = rank(items, key, dense, 16000)
    assert result is not None
    ordered, context, tokens = result
    assert [key(i) for i in ordered if key(i)] == [
        "p0",
        "p1",
        "p2",
        "p3",
        "p4",
        "p8",
        "p6",
        "p7",
        "p11",
        "p9",
        "p10",
        "p5",
        "p12",
        "p13",
    ]
    assert ordered[4] is memory and ordered[8] is other
    assert sorted(map(id, ordered)) == sorted(map(id, items))
    assert context == render_context(ordered) and tokens == context_token_count(context) <= 16000
    assert rank(items, key, dense, 1) is None
    assert rank(items, key, [], 16000) is None


def test_exact_passage_tail_uses_best_rank_of_returned_units_only():
    pages = [{"unit_id": f"p{i}", "source_id": f"s{i}", "source_version": 1} for i in range(8)]
    items = [resource(f"u{i}", f"s{i}", 0, f"Evidence {i}.") for i in range(8)]
    duplicate = resource("u7-second", "s7", 1, "More evidence seven.")
    items.append(duplicate)
    key = resource_ranking.markdown_page_selector(pages)
    rank = resource_ranking.rank_cited_markdown_passage_tail
    result = rank(
        items,
        key,
        ["not-returned", "u7-second", "u7", *[f"absent-{i}" for i in range(30)], "u5"],
        16000,
    )
    assert result is not None
    ordered, _, _ = result
    assert [i["unit_id"] for i in ordered] == [
        "u0",
        "u1",
        "u2",
        "u3",
        "u4",
        "u7",
        "u7-second",
        "u6",
        "u5",
    ]


def test_bounded_companion_orders_only_scored_markdown_citations_after_first():
    items = [resource(f"p{i}", f"s{i}", 0, f"Evidence for page {i}.") for i in range(1, 13)]
    other = resource("memory", "memory-source", 0, "Other evidence.")
    other["origin"] = "memory"
    items.insert(3, other)
    key = resource_ranking.markdown_page_selector(items)
    ranked = resource_ranking.rank_cited_markdown_companion(
        items, key, {"p1": 0.0, "p2": 0.1, "p4": 0.2, "p5": 0.9, "p11": 1.0}, 16000
    )
    assert ranked is not None
    ordered, context, tokens = ranked
    assert [item["unit_id"] for item in ordered] == [
        "p1",
        "p2",
        "p3",
        "memory",
        "p5",
        "p4",
        "p6",
        "p7",
        "p8",
        "p9",
        "p10",
        "p11",
        "p12",
    ]
    assert ordered[3] is other
    assert {id(item) for item in ordered} == {id(item) for item in items}
    assert context == render_context(ordered) and tokens == context_token_count(context)


def test_two_model_search_publishes_exact_passage_tail_and_applied_telemetry():
    from test_query_time_recall import CONFIG, DatedRepository, EmbeddingOnly
    from test_resource_guided_recall import ResourceService, recall

    from oam.config import DecisionModelBinding
    from oam.models.decision import DecisionAnswer, DecisionResult
    from oam.models.runtime import Usage

    service = ResourceService(guidance=False)
    docs = tuple(f"unit-{i}" for i in range(8))
    service.repo.rows = {node: resource(node, node, 0, f"Evidence {node}.") for node in docs}
    service.repo.lexical = lambda *_: []
    dense = [docs[7], *[f"missing-{i}" for i in range(35)], docs[5]]
    service.repo.dense = lambda *_: [
        {
            "unit_id": node,
            "kind": "resource_passage",
            "score": 1.0,
            "source_id": node,
            "passage_id": node,
        }
        for node in dense
    ]
    service.repo.hydrate = lambda ids: [
        service.repo.rows[node] for node in ids if node in service.repo.rows
    ]
    service.repo.source_user_passage_ids = lambda *_: []
    service.repo.user_state = lambda: dict(
        DatedRepository.user_state(service.repo), index_generation_id="gen_resource_pages_v1"
    )
    service.repo.resource_page_dense = lambda *_, **__: list(docs)
    service.repo.resource_page_lexical = lambda *_: []
    service.repo.resource_page_evidence = lambda ids, *_, **__: [
        {
            "unit_id": node,
            "kind": "text",
            "text": service.repo.rows[node]["text"],
            "source_id": node,
            "source_version": 1,
        }
        for node in ids
    ]
    service.repo.resource_markdown_term_stats = lambda *_: (8, {})
    service.config = CONFIG.model_copy(
        update={
            "resource": CONFIG.resource.model_copy(update={"index_page_embeddings": True}),
            "models": CONFIG.models.model_copy(
                update={
                    "reranker": None,
                    "decision": DecisionModelBinding(
                        enabled=True, model_env="DECISION", endpoint_env="URL", api_key_env="KEY"
                    ),
                }
            ),
        }
    )

    class Decisions(EmbeddingOnly):
        decision_configured = True

        def decide(self, state, questions, *, timeout_seconds):
            return DecisionResult(
                answers={
                    node: DecisionAnswer(type="noul", noul=1 - docs.index(node) / 8)
                    for node in questions
                },
                usage=Usage(input_tokens=8),
            )

    service.models = Decisions()
    result = recall(service)
    assert [item["unit_id"] for item in result["items"]] == [*docs[:5], docs[7], docs[6], docs[5]]
    assert result["context"] == render_context(result["items"])
    assert result["context_tokens"] == context_token_count(result["context"])
    assert "resource_markdown_passage_tail" in result["diagnostics"]["executed_stages"]
    assert result["diagnostics"]["timing_ms"]["resource_markdown_passage_tail"] >= 0
    service.repo.dense = lambda *_: []
    unchanged = recall(service)
    assert [item["unit_id"] for item in unchanged["items"]] == list(docs)
    assert "resource_markdown_passage_tail" not in unchanged["diagnostics"]["executed_stages"]
    assert "resource_markdown_passage_tail" not in unchanged["diagnostics"]["timing_ms"]
