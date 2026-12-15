"""Whole original text and metadata are admitted under the rendered context limit."""

from copy import deepcopy

import pytest
import tiktoken
from test_context_total_budgets import ranked_service
from test_source_context import SourceRepository
from test_source_context import evidence_rows as evidence_rows

from oam.contracts.search import SearchRequest


def test_online_recall_uses_native_counter_without_python_token_ids(evidence_rows, monkeypatch):
    independent = tiktoken.get_encoding("o200k_base")

    def forbidden(*args, **kwargs):
        raise AssertionError("real-time recall must not initialize the Python token-ID counter")

    monkeypatch.setattr(tiktoken, "get_encoding", forbidden)
    original = deepcopy(evidence_rows[2])
    original["text"] = "周一工作坊。🎯"
    result = ranked_service([original]).search(object(), SearchRequest(query="workshop"))
    assert result["tokenizer"] == "o200k_base"
    assert result["context_tokens"] == len(independent.encode_ordinary(result["context"]))
    assert result["items"][0]["text"] == original["text"]
    assert not result["items"][0].get("truncated")


@pytest.mark.parametrize("kind", ["passage", "resource_passage"])
@pytest.mark.parametrize("text", ["Monday workshop. " * 200, "周一讨论工作坊。🎯" * 200])
def test_crossing_original_is_skipped_whole_and_later_fitting_original_survives(
    evidence_rows, kind, text
):
    first = {**deepcopy(evidence_rows[2]), "unit_id": "first", "kind": kind, "text": "First."}
    crossing = {**deepcopy(first), "unit_id": "crossing", "text": text}
    later = {**deepcopy(first), "unit_id": "later", "text": "Later."}
    result = ranked_service([first, crossing, later], budget=128).search(
        object(), SearchRequest(query="workshop")
    )
    assert [row["unit_id"] for row in result["items"]] == ["first", "later"]
    assert result["items"][0]["citations"] == first["citations"]
    assert text not in result["context"]
    assert "crossing" in result["diagnostics"]["context_budget"]["omitted_ids"]
    assert result["context_tokens"] <= 128
    assert all(not row.get("truncated") for row in result["items"])


def test_genuine_quote_equal_to_short_chunk_survives_false(evidence_rows):
    fact, original = deepcopy(evidence_rows[0]), deepcopy(evidence_rows[2])
    result = ranked_service([fact, original]).search(
        object(), SearchRequest(query="workshop", include={"chunks": False})
    )
    assert [row["unit_id"] for row in result["items"]] == ["fact"]
    assert original["text"] in result["context"]
    assert result["items"][0]["citations"] == fact["citations"]
    assert result["diagnostics"]["context_budget"]["original_count"] == 0


def test_missing_source_invalidates_fact_even_when_chunks_are_false(evidence_rows):
    result = ranked_service([evidence_rows[0]]).search(
        object(), SearchRequest(query="workshop", include={"chunks": False})
    )
    assert result["items"] == []
    assert result["diagnostics"]["context_budget"]["source_omitted_ids"] == ["fact"]


@pytest.mark.parametrize("graph", ["off", "corroborated"])
@pytest.mark.parametrize("full_first", [True, False])
def test_rejected_full_passage_does_not_mark_a_selected_excerpt_omitted(
    evidence_rows, monkeypatch, graph, full_first
):
    fact, _, original, neighbor = evidence_rows
    neighbor["text"] = "I returned. " + "More details. " * 200
    oversized = deepcopy(neighbor)
    oversized["unit_id"] = "oversized"
    oversized["citations"][0].update(source_id="unrelated", message_id="4", message_index=4)
    packing = {}

    def record_trace(self, trace_id, policy_epoch, decisions, result):
        packing.update(decisions["packing"])
        return trace_id

    monkeypatch.setattr(SourceRepository, "record_trace", record_trace)
    ranked = [neighbor, fact] if full_first else [fact, neighbor]
    result = ranked_service([*ranked, original, oversized], budget=256).search(
        object(),
        SearchRequest(
            query="workshop",
            overrides={
                "entity_semantic_graph": graph,
                "adjacent_user_context": True,
                "adjacent_user_context_max_chars": 12,
            },
        ),
    )

    assert [item["unit_id"] for item in result["items"]] == ["fact", "original", "second_event"]
    excerpt = result["items"][-1]
    assert excerpt["text"] == "I returned." and excerpt["text"] in result["context"]
    assert excerpt["excerpt"] == {"start": 0, "end": 11, "original_length": len(neighbor["text"])}
    assert result["diagnostics"]["local_context"]["window_originals"] == 1
    budget = result["diagnostics"]["context_budget"]
    assert budget["original_count"] == 2
    assert budget["learned_count"] == 1
    assert budget["omitted_ids"] == ["oversized"]
    assert budget["omission_reasons"] == {"oversized": "context_or_result_limit"}
    assert packing["budget_omissions"] == ["oversized"]
