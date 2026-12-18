"""Local evidence selection preserves independent hits and complete support."""

from collections import Counter
from contextlib import contextmanager
from copy import deepcopy

import pytest
from test_source_context import CONFIG, SourceRepository, SourceService

from oam.config import load_config
from oam.contracts.search import SearchRequest
from oam.retrieval import context
from oam.retrieval.context import assemble_context, context_token_count, render_context
from oam.retrieval.local_context import local_evidence_ids

GATED_CONFIG = CONFIG.model_copy(
    update={"search": CONFIG.search.model_copy(update={"partial_match_gate": "user_fact_exchange"})}
)


def original(identity, index, role="user", *, version=1, origin="memory"):
    return {
        "unit_id": identity,
        "kind": "passage",
        "origin": origin,
        "text": f"Original {identity}.",
        "time_evidence": [],
        "citations": [
            {
                "source_id": "conversation",
                "source_version": version,
                "message_index": index,
                "role": role,
                "passage_index": 0,
            }
        ],
    }


def fact(identity, passage):
    return {
        "unit_id": identity,
        "kind": "fact",
        "origin": "memory",
        "text": f"Claim {identity}.",
        "time_evidence": [],
        "citations": [
            {
                "source_id": passage["citations"][0]["source_id"],
                "source_version": passage["citations"][0]["source_version"],
                "passage_id": passage["unit_id"],
                "span": {**passage["citations"][0], "quote": passage["text"]},
            }
        ],
    }


def test_adjacent_source_window_uses_the_cited_passage_generation():
    support = original("support", 4)
    root = fact("root", support)
    locators = []
    for identity, index, generation in (
        ("old-before", 2, "old"),
        ("new-before", 2, "new"),
        ("support", 4, "new"),
        ("old-after", 6, "old"),
        ("new-after", 6, "new"),
    ):
        locators.append(
            {
                "unit_id": identity,
                "passage_id": identity,
                "source_id": "conversation",
                "source_version": 1,
                "generation_id": generation,
                "locator": original(identity, index)["citations"][0],
            }
        )
    assert set(context.source_window_ids([root], locators)) == {
        "new-before",
        "support",
        "new-after",
    }


@pytest.mark.parametrize("same_support", [True, False])
def test_identical_historical_facts_are_deduplicated_only_with_identical_support(same_support):
    first, second = original("first-passage", 4), original("second-passage", 4)
    first["text"] = "The same supported source."
    second["text"] = first["text"] if same_support else "A different supported source."
    first_fact, second_fact = fact("first-fact", first), fact("second-fact", second)
    first_fact["text"] = second_fact["text"] = "The same claim."
    selected, _, _, _ = assemble_context(
        [first_fact, second_fact],
        [],
        context_max_tokens=10000,
        include_chunks=False,
        max_results=10,
        evidence_groups=[[first_fact, first], [second_fact, second]],
    )
    assert [item["unit_id"] for item in selected] == (
        ["first-fact"] if same_support else ["first-fact", "second-fact"]
    )


@pytest.mark.parametrize(
    ("before_text", "after_text", "cap", "expected_before", "expected_after"),
    [
        (
            "Discard this longer sentence. Tail.",
            "Head. Another longer sentence.",
            8,
            "Tail.",
            "Head.",
        ),
        ("很长的前面内容。尾句。", "首句。后面内容很长。", 4, "尾句。", "首句。"),
        ("discard discard. 🙂🙂。", "🙂🙂。 discard discard.", 3, "🙂🙂。", "🙂🙂。"),
    ],
    ids=["ascii", "cjk", "emoji"],
)
def test_adjacent_excerpts_keep_the_boundary_facing_text_within_the_cap(
    before_text, after_text, cap, expected_before, expected_after
):
    support = original("support", 4)
    root = fact("root", support)
    before, after = original("before", 2), original("after", 6)
    before["text"], after["text"] = before_text, after_text
    originals = {row["unit_id"]: row for row in (before, support, after)}
    locators = [
        {
            "unit_id": row["unit_id"],
            "passage_id": row["unit_id"],
            "source_id": "conversation",
            "source_version": 1,
            "locator": row["citations"][0],
        }
        for row in originals.values()
    ]
    excerpts = context.source_window_excerpts(root, locators, originals, max_chars=cap)
    assert [row["unit_id"] for row in excerpts] == ["before", "after"]
    assert [row["text"] for row in excerpts] == [expected_before, expected_after]
    for row in excerpts:
        full = originals[row["unit_id"]]
        span = row["excerpt"]
        assert row["text"] == full["text"][span["start"] : span["end"]]
        assert span["original_length"] == len(full["text"])
        assert row["citations"] == full["citations"]
        assert len(row["text"]) <= cap
        assert "excerpt" not in full


@pytest.mark.parametrize(
    ("text", "cap", "previous", "starts_message", "expected"),
    [
        ("First. More, details continue without ending", 16, False, True, "First."),
        ("Long opening, more words. Last.", 15, True, True, "Last."),
        ("Alpha, beta gamma without a terminator", 8, False, True, "Alpha,"),
        ("An oversized opening, Tail; unfinished", 8, True, True, "Tail;"),
        ("第一句。第二部分，后面尚未结束", 9, False, True, "第一句。"),
        ("Keep; More, trailing without an ending", 16, False, True, "Keep;"),
        ("第一部分，后面的内容很长且没有结束", 6, False, True, "第一部分，"),
        ("مرحبا؟ this continues without ending", 12, False, True, "مرحبا؟"),
        ("नमस्ते। this continues without ending", 12, False, True, "नमस्ते।"),
        ("“你好！” 后面的内容尚未结束", 5, False, True, "“你好！”"),
        ('Really?!" this continues without ending', 9, False, True, 'Really?!"'),
        ("fragment. Complete. unfinished", 100, True, False, "Complete."),
        ("fragment. Complete. unfinished", 100, False, False, "Complete."),
        ("fragment. unfinished", 100, True, False, None),
        ("No punctuation anywhere", 100, False, True, None),
        ("Dr. Lee left. trailing unfinished", 5, False, True, None),
        ("The U.S. team left. trailing unfinished", 10, False, True, None),
        ("A. Lee left. trailing unfinished", 3, False, True, None),
        ("Cost 3.14 units. trailing unfinished", 9, False, True, None),
        ("价格３．１４元。 其他内容尚未结束", 4, False, True, None),
        ("时间１２：３０，其他内容尚未结束", 5, False, True, None),
        ("Ｄｒ． Lee left. trailing unfinished", 4, False, True, None),
        ("See https://example.com for details", 10, False, True, None),
        ("Cost 1,000 units without an ending", 10, False, True, None),
    ],
)
def test_excerpt_span_uses_sentence_priority_then_clauses_without_raw_cuts(
    text, cap, previous, starts_message, expected
):
    span = context.excerpt_span(
        text, max_chars=cap, previous=previous, starts_message=starts_message
    )
    assert (text[span[0] : span[1]] if span else None) == expected
    if span:
        assert span[1] - span[0] <= cap


@pytest.mark.parametrize("mark", list(".!?。！？؟।॥"))
def test_unicode_sentence_terminators_are_kept(mark):
    text = f"Keep{mark} trailing text without an ending"
    span = context.excerpt_span(text, max_chars=6, previous=False, starts_message=True)
    assert text[span[0] : span[1]] == f"Keep{mark}"


@pytest.mark.parametrize("mark", list(",，;；:：、،؛"))
def test_unicode_clause_punctuation_is_used_when_no_sentence_fits(mark):
    text = f"Lead{mark} trailing text without an ending"
    span = context.excerpt_span(text, max_chars=6, previous=False, starts_message=True)
    assert text[span[0] : span[1]] == f"Lead{mark}"


def test_exact_thousand_character_sentence_is_not_cut():
    text = "a" * 999 + "." + " trailing unfinished"
    assert context.excerpt_span(text, max_chars=1000, previous=False, starts_message=True) == (
        0,
        1000,
    )


def test_short_neighbor_remains_complete_and_is_not_labelled_as_an_excerpt():
    support, neighbor = original("support", 4), original("neighbor", 2)
    rows = [support, neighbor]
    locators = [
        {
            "unit_id": row["unit_id"],
            "passage_id": row["unit_id"],
            "source_id": "conversation",
            "source_version": 1,
            "locator": row["citations"][0],
        }
        for row in rows
    ]
    assert context.source_window_excerpts(
        fact("root", support), locators, {row["unit_id"]: row for row in rows}, max_chars=1000
    ) == [neighbor]


def test_source_window_cannot_bypass_omission_when_no_boundary_fits():
    support = original("support", 4)
    root = fact("root", support)
    neighbor = original("neighbor", 2)
    neighbor["text"] = "unfinished words without punctuation " * 100

    class RankedRepository(SourceRepository):
        def lexical(self, query, count):
            return [{"unit_id": "root"}]

    class RankedService(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield RankedRepository(request, self.rows, {})

    values = CONFIG.model_dump(mode="json")
    values["search"]["adjacent_user_context"] = True
    result = RankedService(
        [root, support, neighbor], config=type(CONFIG).model_validate(values)
    ).search(object(), SearchRequest(query="history", recall_level="fast"))
    assert {row["unit_id"] for row in result["items"]} == {"root", "support"}


def test_omitted_fact_does_not_make_a_rejected_neighbor_an_independent_original():
    support, neighbor = original("support", 4), original("neighbor", 2)
    neighbor["text"] = "unfinished words without punctuation " * 100
    root, oversized = fact("root", support), fact("oversized", neighbor)
    oversized["text"] = "A large learned record. " * 1000

    class RankedRepository(SourceRepository):
        def lexical(self, query, count):
            return [{"unit_id": "root"}, {"unit_id": "oversized"}]

    class RankedService(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield RankedRepository(request, self.rows, {})

    values = CONFIG.model_dump(mode="json")
    values["search"]["adjacent_user_context"] = True
    values["search"]["fast"]["context_max_tokens"] = 1500
    result = RankedService(
        [root, oversized, support, neighbor], config=type(CONFIG).model_validate(values)
    ).search(object(), SearchRequest(query="history", recall_level="fast"))
    assert {row["unit_id"] for row in result["items"]} == {"root", "support"}


@pytest.mark.parametrize(
    "mode,gated,source_seeds",
    [
        ("fast", False, 2),
        ("normal", False, 2),
        ("deep", False, 2),
        ("normal", True, 2),
        ("normal", False, 1),
    ],
)
def test_normal_prefers_a_primary_user_original_to_optional_neighbor_text(
    mode, gated, source_seeds
):
    support, neighbor = original("support", 4), original("neighbor", 2)
    neighbor["text"] = ("More details about the earlier appointment. " * 16).strip()
    root = fact("root", support)
    direct = original("direct", 10)
    direct["citations"][0]["source_id"] = "another-conversation"
    direct["locator"] = direct["citations"][0]
    direct["text"] = "I attended a second appointment the following week."
    cap = context_token_count(render_context([root, support, neighbor]))
    assert context_token_count(render_context([root, support, direct])) < cap

    class RankedRepository(SourceRepository):
        def lexical(self, query, count):
            return [{"unit_id": "root", "strict_match": True}, {"unit_id": "direct"}]

    class RankedService(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield RankedRepository(request, self.rows, {})

    values = CONFIG.model_dump(mode="json")
    values["search"].update(
        partial_match_gate="user_fact_exchange" if gated else "off", adjacent_user_context=True
    )
    values["search"][mode].update(context_max_tokens=cap, source_seed_results=source_seeds)
    result = RankedService(
        [root, support, neighbor, direct], config=type(CONFIG).model_validate(values)
    ).search(object(), SearchRequest(query="appointments", recall_level=mode))

    expected = "direct" if mode == "normal" and source_seeds > 1 else "neighbor"
    assert [row["unit_id"] for row in result["items"]] == ["root", "support", expected]
    assert result["context_tokens"] <= cap
    omissions = result["diagnostics"]["context_budget"]["omission_reasons"]
    assert omissions["neighbor" if expected == "direct" else "direct"] == "context_or_result_limit"


@pytest.mark.parametrize(
    "mode,case,recover",
    [
        ("fast", "split", True),
        ("fast", "reverse", True),
        ("normal", "split", True),
        ("normal", "competing", True),
        ("fast", "one_channel", False),
        ("fast", "different_passages", False),
        ("fast", "weak_original", False),
        ("fast", "assistant", False),
        ("fast", "oversized", False),
    ],
)
def test_ranked_original_can_reunite_fact_hits_across_channels(mode, case, recover):
    source, neighbor = original("source", 4), original("neighbor", 2)
    source["text"] = "The first train departs at nine."
    neighbor["text"] = ("We discussed our packing list. " * 10).strip()
    root = fact("root", source)
    update = original("update", 10, "assistant" if case == "assistant" else "user")
    update["text"] = "The train was delayed. Departure moved to ten."
    if case == "oversized":
        update["text"] += " More details." * 200
    other = original("other", 12)
    other["text"] = "Departure moved to ten."
    for row in (update, other):
        row["citations"][0].update(source_id="schedule", message_id=row["unit_id"])
    for row in (source, neighbor, update, other):
        row["locator"] = row["citations"][0]
    delay = fact("delay", update)
    time = fact("time", other if case == "different_passages" else update)
    delay["citations"][0]["span"]["quote"] = "The train was delayed."
    time["citations"][0]["span"]["quote"] = "Departure moved to ten."
    for row in (update, other, delay, time):
        row["time_evidence"] = [{"role": "mentioned", "at": "2026-05-02T08:00:00+00:00"}]
    cap = context_token_count(render_context([root, source, neighbor]))

    # Each channel finds a different fact. The original itself has only one vote.
    lexical = ("root", "time", "update")
    dense = ("root", "delay") if case != "one_channel" else ("root",)
    if case == "reverse":
        lexical, dense = dense, lexical
    if case == "competing":
        # An earlier direct hit lacks matching facts from both channels.
        dense = ("root", "other", "delay")

    class Repository(SourceRepository):
        def lexical(self, query, limit):
            return [{"unit_id": node, "strict_match": True} for node in lexical]

        def dense(self, vector, limit):
            return [
                {
                    "unit_id": node,
                    "kind": self.rows[node]["kind"],
                    "source_id": self.rows[node]["citations"][0]["source_id"],
                    "source_version": 1,
                    "passage_id": node if self.rows[node]["kind"] == "passage" else None,
                    "score": 0.9,
                }
                for node in dense
            ]

    class Service(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield Repository(request, self.rows, {})

    values = CONFIG.model_dump(mode="json")
    values["search"]["adjacent_user_context"] = True
    values["search"][mode].update(
        context_max_tokens=cap, source_seed_results=2 if case == "weak_original" else 3
    )
    rows = [root, source, neighbor, update, delay, time, other]
    result = Service(rows, config=type(CONFIG).model_validate(values)).search(
        object(), SearchRequest(query="When does the train depart?", recall_level=mode)
    )
    expected, omitted = ("update", "neighbor") if recover else ("neighbor", "update")
    assert {row["unit_id"] for row in result["items"]} == {"root", "source", expected}
    assert (update["text"] in result["context"]) == recover
    assert context_token_count(result["context"]) == result["context_tokens"] <= cap
    assert omitted in result["diagnostics"]["context_budget"]["omitted_ids"]


def test_ranked_original_replacement_stops_at_request_deadline():
    support = original("support", 4)
    root = fact("root", support)
    neighbor, direct = original("neighbor", 2), original("direct", 10)

    items, omissions, _, _ = assemble_context(
        [root, direct],
        [],
        context_max_tokens=1000,
        include_chunks=True,
        max_results=2,
        evidence_groups=[[root, support]],
        optional_context={"root": [neighbor]},
        ranked_original_ids=frozenset({"direct"}),
        deadline=0,
    )

    assert [item["unit_id"] for item in items] == ["root", "support", "neighbor"]
    assert omissions == ["direct"]


def test_ranked_original_replacement_respects_the_original_result_limit():
    first, second = original("first", 4), original("second", 6)
    earlier, later = fact("earlier", first), fact("later", second)
    neighbor, direct = original("neighbor", 2), original("direct", 10)
    neighbor["text"] = "The full earlier passage has several details."
    excerpt = {
        **neighbor,
        "text": "The full earlier passage",
        "excerpt": {"start": 0, "end": 24, "original_length": len(neighbor["text"])},
    }

    items, omissions, _, _ = assemble_context(
        [earlier, later, direct],
        [],
        context_max_tokens=1000,
        include_chunks=True,
        max_results=3,
        evidence_groups=[[earlier, first], [later, second]],
        optional_context={"earlier": [excerpt], "later": [neighbor]},
        ranked_original_ids=frozenset({"direct"}),
    )

    assert [item["unit_id"] for item in items] == [
        "earlier",
        "first",
        "neighbor",
        "later",
        "second",
    ]
    assert next(item for item in items if item["unit_id"] == "neighbor")["text"] == neighbor["text"]
    assert omissions == ["direct"]


@pytest.mark.parametrize(
    "mode,reached_dense,expected_rescue",
    [
        ("normal", True, True),
        ("normal", False, False),
        ("fast", True, False),
    ],
)
def test_normal_packs_dense_related_user_fact_without_losing_ranked_evidence(
    mode, reached_dense, expected_rescue
):
    support = original("support", 4)
    before, after = original("before", 2), original("after", 6)
    before["text"] = ("I noted a previous engineering detail. " * 15).strip()
    after["text"] = ("I noted an additional engineering detail. " * 15).strip()
    related_support = original("measurement", 10)
    related_support["citations"][0]["source_id"] = "another-source"
    related_support["text"] = ("I measured the query before changing the index. " * 15).strip()
    kept_support = original("kept-support", 20)
    kept_support["citations"][0]["source_id"] = "independent-source"
    for passage in (support, before, after, related_support, kept_support):
        passage["citations"][0]["message_id"] = passage["unit_id"]
    seed, kept = fact("seed", support), fact("kept", kept_support)
    related = fact("related", related_support)
    cap = context_token_count(render_context([seed, support, before, after, kept, kept_support]))
    assert (
        context_token_count(
            render_context([seed, support, kept, kept_support, related, related_support])
        )
        < cap
    )

    class RelatedRepository(SourceRepository):
        def lexical(self, query, count):
            return [{"unit_id": identity} for identity in ("seed", "kept", "related")]

        def dense(self, vector, limit):
            return [
                {"unit_id": identity, "kind": "fact", "score": 0.8}
                for identity in (("seed", "kept", "related") if reached_dense else ("seed", "kept"))
            ]

        def related_user_fact(self, unit_ids):
            return {
                "seed_id": "seed",
                "unit_id": "related",
                "source_id": "another-source",
                "source_version": 1,
            }

    class RelatedService(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield RelatedRepository(request, self.rows, {})

    values = CONFIG.model_dump(mode="json")
    values["search"].update(adjacent_user_context=True, adjacent_user_context_max_chars=900)
    values["search"][mode].update(context_max_tokens=cap, source_seed_results=1, max_results=6)
    result = RelatedService(
        [seed, kept, related, support, kept_support, related_support, before, after],
        config=type(CONFIG).model_validate(values),
    ).search(object(), SearchRequest(query="Recall the measurements", recall_level=mode))
    ids = [item["unit_id"] for item in result["items"]]
    assert all(identity in ids for identity in ("seed", "support", "kept", "kept-support"))
    diagnostics = result["diagnostics"]["context_budget"]
    if expected_rescue:
        assert ids == ["seed", "support", "kept", "kept-support", "related", "measurement"]
        assert ids[-2] not in diagnostics["omission_reasons"]
        assert all(
            diagnostics["omission_reasons"][x] == "context_or_result_limit"
            for x in ("before", "after")
        )
    else:
        assert "related" not in ids
    assert result["context_tokens"] == context_token_count(result["context"]) <= cap


@pytest.mark.parametrize("blocked_by", ["learned_pool", "same_source_passage", "deadline"])
def test_related_group_exchange_preserves_the_existing_selection_when_blocked(blocked_by):
    support = original("support", 4)
    neighbor = original("neighbor", 2)
    neighbor["text"] = ("A nearby update has optional context. " * 32).strip()
    other_support = original("other-support", 10)
    seed, kept = fact("seed", support), fact("kept", support)
    target_support = support if blocked_by == "same_source_passage" else other_support
    target = fact("target", target_support)
    candidates = [seed, kept, target]
    baseline, expected_omissions, _, _ = assemble_context(
        candidates[:2],
        [],
        context_max_tokens=1000,
        include_chunks=True,
        max_results=2,
        evidence_groups=[[seed, support], [kept, support]],
        optional_context={"seed": [neighbor]},
    )
    assert [item["unit_id"] for item in baseline] == ["seed", "support", "neighbor", "kept"]
    assert expected_omissions == []
    selected, omissions, _, _ = assemble_context(
        candidates,
        [],
        context_max_tokens=context_token_count(render_context(baseline)),
        include_chunks=True,
        max_results=2 if blocked_by == "learned_pool" else 8,
        evidence_groups=[[seed, support], [kept, support], [target, target_support]],
        optional_context={"seed": [neighbor]},
        related_user_fact=("seed", "target"),
        deadline=0 if blocked_by == "deadline" else float("inf"),
    )
    assert selected == baseline
    assert omissions == ["target"]


def test_source_window_does_not_treat_a_cited_passage_as_optional_when_ids_differ():
    support = original("support-unit", 4)
    root = fact("root", support)
    root["citations"][0]["passage_id"] = "source-passage"
    locators = [
        {
            "unit_id": "support-unit",
            "passage_id": "source-passage",
            "source_id": "conversation",
            "source_version": 1,
            "locator": support["citations"][0],
        }
    ]
    assert (
        context.source_window_excerpts(root, locators, {"support-unit": support}, max_chars=1) == []
    )


@pytest.mark.parametrize("required_support", [False, True])
def test_later_admitted_original_promotes_optional_excerpt_to_complete_text(required_support):
    support, neighbor = original("support", 4), original("neighbor", 2)
    neighbor["text"] = "Complete neighboring source. " * 50
    root, later = fact("root", support), fact("later", neighbor)
    excerpt = {
        **neighbor,
        "text": neighbor["text"][-32:],
        "excerpt": {
            "start": len(neighbor["text"]) - 32,
            "end": len(neighbor["text"]),
            "original_length": len(neighbor["text"]),
        },
    }
    items, _, admitted, _ = assemble_context(
        [root, later if required_support else neighbor],
        [],
        context_max_tokens=10000,
        include_chunks=True,
        max_results=10,
        evidence_groups=[[root, support], [later, neighbor]],
        optional_context={"root": [excerpt]},
    )
    selected = {row["unit_id"]: row for row in items}
    assert selected["neighbor"]["text"] == neighbor["text"]
    assert "excerpt" not in selected["neighbor"]
    assert context.bundle_items([*admitted, [excerpt]]) == items


def test_optional_excerpt_cannot_stand_in_for_required_support_that_does_not_fit():
    support, neighbor = original("support", 4), original("neighbor", 2)
    neighbor["text"] = "Large source. " * 10000
    root, later = fact("root", support), fact("later", neighbor)
    excerpt = {
        **neighbor,
        "text": "Large source.",
        "excerpt": {"start": 0, "end": 13, "original_length": len(neighbor["text"])},
    }
    items, omissions, _, _ = assemble_context(
        [root, later],
        [],
        context_max_tokens=1000,
        include_chunks=True,
        max_results=10,
        evidence_groups=[[root, support], [later, neighbor]],
        optional_context={"root": [excerpt]},
    )
    assert {row["unit_id"] for row in items} == {"root", "support", "neighbor"}
    assert "later" in omissions
    assert context_token_count(render_context(items)) <= 1000


def test_excerpt_metadata_is_visible_in_both_renderings_and_recorded_replay(monkeypatch):
    import json

    from oam.debug.traces import TraceRepository

    row = {
        **original("neighbor", 2),
        "text": "Boundary text.",
        "excerpt": {"start": 40, "end": 54, "original_length": 100},
    }
    assert "excerpt=40:54/100" in context.render_item(row)
    assert "excerpt=40:54/100" in context._render_compact_item(row, {"neighbor": "1"}, {}, None)
    assert "native_truncated" not in render_context([row])
    result = {
        "items": [row],
        "context": render_context([row]),
        "context_tokens": context_token_count(render_context([row])),
        "tokenizer": context.CONTEXT_TOKENIZER,
    }
    recorded = json.loads(json.dumps({"status": "recorded", "result": result}))
    monkeypatch.setattr(TraceRepository, "get", lambda *args: recorded)
    assert TraceRepository().replay(None, None, "trace", "reassemble_recorded")["status"] == "exact"


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize(
    ("source", "limit", "before_text", "after_text"),
    [
        ("default", 1000, ("Previous. " * 100).strip(), ("Next. " * 166).strip()),
        ("config", 10, "Previous.", "Next."),
        ("request", 20, "Previous. Previous.", "Next. Next. Next."),
    ],
    ids=["default", "config", "request"],
)
def test_configured_neighbor_cap_reaches_the_actual_recall_context(
    mode, source, limit, before_text, after_text
):
    support = original("support", 4)
    support["text"] = "Required source stays complete. " * 100
    root = fact("root", support)
    before, after = original("before", 2), original("after", 6)
    before["text"], after["text"] = "Previous. " * 200, "Next. " * 200

    class RankedRepository(SourceRepository):
        def lexical(self, query, count):
            return [{"unit_id": "root"}]

    class RankedService(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield RankedRepository(request, self.rows, {})

    values = load_config("configs/oam.yaml").config.model_dump(mode="json")
    values["search"]["partial_match_gate"] = "off"
    if source == "config":
        values["search"]["adjacent_user_context_max_chars"] = limit
    config = type(CONFIG).model_validate(values)
    request = SearchRequest(
        query="history",
        recall_level=mode,
        overrides={"adjacent_user_context_max_chars": limit} if source == "request" else {},
    )
    result = RankedService([root, support, before, after], config=config).search(object(), request)
    selected = {row["unit_id"]: row for row in result["items"]}
    assert selected["support"]["text"] == support["text"]
    assert "excerpt" not in selected["support"]
    assert selected["before"]["text"] == before_text
    assert selected["after"]["text"] == after_text
    for identity in ("before", "after"):
        assert len(selected[identity]["text"]) <= limit
        assert "excerpt" in selected[identity]
    assert result["diagnostics"]["local_context"]["adjacent_user_context_max_chars"] == limit
    assert result["diagnostics"]["search_config"]["adjacent_user_context_max_chars"] == limit


def test_partial_matches_require_the_actual_user_fact_exchange():
    user = original("request", 4)
    witness = fact("seed", user)
    answer = original("answer", 5, "assistant")
    candidates = [
        user,
        answer,
        fact("answer_claim", answer),
        original("later_user", 6),
        original("later_answer", 7, "assistant"),
        original("old_answer", 5, "assistant", version=2),
    ]
    assert local_evidence_ids(
        candidates,
        [witness],
        set(),
        reply_fact_ids={"seed"},
        reply_parent_keys={("conversation", 1, "request")},
    ) == {
        "request",
        "answer",
        "answer_claim",
    }


def test_direct_hits_resources_and_insights_do_not_require_a_local_witness():
    candidates = [
        original("semantic", 1, "assistant"),
        original("strict_lexical", 2),
        original("resource", 4, origin="evidence"),
        {"unit_id": "insight", "kind": "insight", "origin": "memory", "citations": []},
        original("partial", 6),
    ]
    assert local_evidence_ids(
        candidates,
        [],
        {"semantic", "strict_lexical"},
        reply_fact_ids=set(),
        reply_parent_keys=set(),
    ) == {
        "semantic",
        "strict_lexical",
        "resource",
        "insight",
    }


def test_originals_and_assistant_facts_cannot_propagate_a_user_fact_witness():
    user = original("request", 4)
    answer = original("answer", 5, "assistant")
    assert (
        local_evidence_ids(
            [user, answer],
            [user, fact("assistant_claim", answer)],
            set(),
            reply_fact_ids={"assistant_claim"},
            reply_parent_keys=set(),
        )
        == set()
    )


def test_invalid_message_coordinates_do_not_create_a_local_witness():
    user = original("request", 4)
    witness = fact("seed", user)
    malformed = deepcopy(witness)
    malformed["citations"][0]["span"]["message_index"] = True
    assert (
        local_evidence_ids(
            [user], [malformed], set(), reply_fact_ids={"seed"}, reply_parent_keys=set()
        )
        == set()
    )


def test_weak_dense_facts_do_not_authorize_indirect_assistant_replies():
    strong_user = original("strong_user", 4)
    weak_user = original("weak_user", 8)
    strong, weak = fact("strong", strong_user), fact("weak", weak_user)
    candidates = [
        original("strong_reply", 5, "assistant"),
        original("weak_reply", 9, "assistant"),
        weak_user,
    ]
    assert local_evidence_ids(
        candidates,
        [strong, weak],
        set(),
        reply_fact_ids={"strong"},
        reply_parent_keys={("conversation", 1, "strong_user"), ("conversation", 1, "weak_user")},
    ) == {
        "strong_reply",
        "weak_user",
    }


def test_dual_lexical_hits_only_support_the_answer_fact_at_the_matched_citation():
    first, second = original("first", 4), original("second", 8)
    witness = fact("seed", first)
    witness["citations"].extend(fact("other", second)["citations"])
    reply = original("reply", 5, "assistant")
    candidates = [
        reply,
        fact("revision", reply),
        fact("elsewhere", original("other", 9, "assistant")),
        fact("superseded", original("old", 5, "assistant", version=2)),
        fact("later", original("later", 7, "assistant")),
    ]

    def allowed(*hits):
        return local_evidence_ids(
            candidates,
            [witness],
            set(),
            reply_fact_ids=set(),
            reply_parent_keys={("conversation", 1, "first")},
            lexical_seed_ids=frozenset(hits),
        )

    assert allowed("seed", "first") == {"revision"}
    assert allowed("seed", "second") == {"elsewhere"}
    assert not allowed("first") and not allowed("seed")
    assert not allowed("first", "second")
    witness["citations"][0]["passage_id"] = []
    assert not allowed("seed", "first")


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize("in_prefix", [True, False])
def test_dense_user_fact_and_cited_lexical_passage_keep_the_revised_answer(mode, in_prefix):
    user, reply = original("request", 4), original("response", 5, "assistant")
    reply["text"] = "The new plan starts with the river crossing."
    change, answer = fact("edit", user), fact("revision", reply)
    for row in user, reply:
        row["locator"] = row["citations"][0]
    other = [original("other-a", 10), original("other-b", 12)]

    class PairedRepository(SourceRepository):
        def dense(self, vector, limit):
            return [
                dict(
                    unit_id="other-a",
                    kind="passage",
                    score=0.92,
                    source_id="conversation",
                    source_version=1,
                    passage_id="other-a",
                ),
                dict(
                    unit_id="other-b",
                    kind="passage",
                    score=0.84,
                    source_id="conversation",
                    source_version=1,
                    passage_id="other-b",
                ),
                dict(unit_id="edit", kind="fact", score=0.75),
            ]

        def lexical(self, query, limit):
            ids = ["edit", "request", "revision"]
            if not in_prefix:
                ids.insert(1, "other-a")
            return [dict(unit_id=node, strict_match=False) for node in ids]

    class PairedService(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield PairedRepository(request, self.rows, {})

    values = GATED_CONFIG.model_dump(mode="json")
    values["search"][mode]["source_seed_results"] = 2
    values["search"]["adjacent_user_context"] = False
    config = type(GATED_CONFIG).model_validate(values)
    result = PairedService([user, reply, change, answer, *other], config=config).search(
        object(), SearchRequest(query="What change did we make to the opening?", recall_level=mode)
    )
    ids = {item["unit_id"] for item in result["items"]}
    assert ("revision" in ids) == in_prefix
    assert ("response" in ids) == in_prefix
    assert (reply["text"] in result["context"]) == in_prefix
    assert result["context_tokens"] == context_token_count(result["context"])
    assert result["diagnostics"]["generative_calls"] == 0


def test_each_partial_reply_needs_its_own_retrieved_parent_original():
    first, second = original("first", 4), original("second", 8)
    witness = fact("seed", first)
    witness["citations"].extend(fact("other", second)["citations"])
    candidates = [
        first,
        second,
        original("first_reply", 5, "assistant"),
        original("second_reply", 9, "assistant"),
    ]
    assert local_evidence_ids(
        candidates,
        [witness],
        set(),
        reply_fact_ids={"seed"},
        reply_parent_keys={("conversation", 1, "first")},
    ) == {"first", "second", "first_reply"}


def test_local_context_follows_its_fact_without_displacing_a_higher_ranked_original():
    higher = original("higher", 0)
    support = original("support", 4)
    root = fact("root", support)
    neighbor = original("neighbor", 2)
    lower = original("lower", 8)
    items, _, _, _ = assemble_context(
        [higher, root, lower],
        [neighbor],
        context_max_tokens=10000,
        include_chunks=True,
        max_results=3,
        evidence_groups=[[root, support]],
        optional_context={"root": [neighbor]},
    )
    assert [item["unit_id"] for item in items] == ["higher", "root", "support", "neighbor"]


def test_oversized_optional_context_never_rejects_or_truncates_required_support():
    support = original("support", 4)
    root = fact("root", support)
    neighbor = original("neighbor", 2)
    neighbor["text"] = "Long unrelated neighbor. " * 10000
    cap = context_token_count(render_context([root, support])) + 10
    items, _, _, oversized = assemble_context(
        [root],
        [neighbor],
        context_max_tokens=cap,
        include_chunks=True,
        max_results=3,
        evidence_groups=[[root, support]],
        optional_context={"root": [neighbor]},
    )
    assert [item["unit_id"] for item in items] == ["root", "support"]
    assert support["text"] in render_context(items)
    assert context_token_count(render_context(items)) <= cap
    assert oversized is False


def sparse_service(rows, ranked_ids, config, *, allow_source_discovery=False):
    class SparseRepository(SourceRepository):
        def lexical(self, query, limit):
            return [{"unit_id": node, "strict_match": False} for node in ranked_ids][:limit]

        def source_user_passage_ids(self, *args):
            if allow_source_discovery:
                return []
            pytest.fail("sparse user originals must not authorize further source discovery")

    class SparseService(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield SparseRepository(request, self.rows, self.graph_paths)

    return SparseService(rows, config=config)


@pytest.mark.parametrize("mode", ["fast", "normal"])
def test_direct_lexical_assistant_first_original_reaches_context_without_a_user_witness(mode):
    passage = original("opening", 0, "assistant")
    passage["text"] = "The observatory dome is copper and opens toward the east."
    passage["locator"] = passage["citations"][0]
    claim = fact("derived", passage)
    neighbor = original("neighbor", 1, "assistant")
    neighbor["locator"] = neighbor["citations"][0]
    values = GATED_CONFIG.model_dump(mode="json")
    values["search"]["adjacent_user_context"] = False
    result = sparse_service(
        [passage, claim, neighbor],
        ["opening", "derived"],
        type(GATED_CONFIG).model_validate(values),
    ).search(object(), SearchRequest(query="What is the dome made of?", recall_level=mode))

    assert [item["unit_id"] for item in result["items"]] == ["opening"]
    assert passage["text"] in result["context"]
    assert result["items"][0]["citations"] == passage["citations"]


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize(
    ("config_gate", "request_gate", "gate"),
    [
        (None, None, "user_fact_exchange"),
        ("off", None, "off"),
        (None, "off", "off"),
        ("off", "user_fact_exchange", "user_fact_exchange"),
    ],
)
def test_shared_partial_match_gate_controls_weak_assistant_matches(
    tmp_path, mode, config_gate, request_gate, gate
):
    first, second = original("first", 0, "assistant"), original("second", 2, "assistant")
    for row in (first, second):
        row["locator"] = row["citations"][0]
    path = tmp_path / "override.yaml"
    path.write_text(f'search: {{partial_match_gate: "{config_gate}"}}' if config_gate else "{}")
    config = load_config(path).config
    result = sparse_service(
        [first, second], ["first", "second"], config, allow_source_discovery=True
    ).search(
        object(),
        SearchRequest(
            query="Recall the source description",
            recall_level=mode,
            overrides={"partial_match_gate": request_gate} if request_gate else {},
        ),
    )
    assert [item["unit_id"] for item in result["items"]] == (
        ["first", "second"] if gate == "off" else ["first"]
    )
    assert result["diagnostics"]["search_config"]["partial_match_gate"] == gate
    assert result["diagnostics"]["local_context"]["gate_status"] == (
        "off" if gate == "off" else "applied"
    )


@pytest.mark.parametrize("mode", ["fast", "normal"])
def test_lexical_original_fallback_skips_facts_resources_and_invalid_roles(mode):
    resource = original("resource", 0, origin="evidence")
    invalid = original("invalid", 0)
    invalid["locator"] = {**invalid["citations"][0], "role": "system"}
    first, second = original("first", 0, "assistant"), original("second", 2, "assistant")
    for row in (resource, first, second):
        row["locator"] = row["citations"][0]
    claim = fact("claim", first)
    values = GATED_CONFIG.model_dump(mode="json")
    values["search"]["adjacent_user_context"] = False
    result = sparse_service(
        [claim, resource, invalid, first, second],
        ["claim", "resource", "invalid", "first", "second"],
        type(GATED_CONFIG).model_validate(values),
    ).search(object(), SearchRequest(query="Recall the description", recall_level=mode))
    assert [item["unit_id"] for item in result["items"]] == ["resource", "first"]


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize("chunks", [True, False])
@pytest.mark.parametrize("locator_role", ["user", "assistant", "system", None])
def test_direct_lexical_original_needs_no_dense_fact_witness(mode, chunks, locator_role):
    user, reply = original("user", 4), original("reply", 5, "assistant")
    user["text"] = "I finished a pottery workshop on June 3."
    if locator_role is not None:
        user["locator"] = {**user["citations"][0], "role": locator_role}
    reply["locator"] = reply["citations"][0]
    claim = fact("claim", user)
    values = GATED_CONFIG.model_dump(mode="json")
    values["search"]["adjacent_user_context"] = False
    config = type(GATED_CONFIG).model_validate(values)
    result = sparse_service([user, reply, claim], ["user", "reply", "claim"], config).search(
        object(),
        SearchRequest(
            query="Which workshops did I finish?", recall_level=mode, include={"chunks": chunks}
        ),
    )

    expected = ["user"] if locator_role in {"user", "assistant"} else ["reply"]
    assert [item["unit_id"] for item in result["items"]] == (expected if chunks else [])
    if locator_role in {"user", "assistant"} and chunks:
        assert result["items"][0]["text"] == user["text"]
        assert result["items"][0]["citations"] == user["citations"]
        assert user["text"] in result["context"]
    assert result["diagnostics"]["generative_calls"] == 0


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize("ranked_ids", [("first", "second"), ("second", "first")])
@pytest.mark.parametrize("limit", ["none", "channel", "fusion", "results", "tokens"])
@pytest.mark.parametrize(
    ("roles", "unbounded_first_order", "unbounded_second_order"),
    [
        (("user", "user"), ["first", "second"], ["second", "first"]),
        (("assistant", "assistant"), ["first"], ["second"]),
        (("user", "assistant"), ["first"], ["second", "first"]),
    ],
)
def test_sparse_originals_keep_relevance_order_and_all_limits(
    mode, ranked_ids, limit, roles, unbounded_first_order, unbounded_second_order
):
    first, second, neighbor = original("first", 0), original("second", 2), original("neighbor", 4)
    first["citations"][0]["role"], second["citations"][0]["role"] = roles
    first["text"] = "I finished a ceramics workshop in June."
    second["text"] = "My laptop runs Fedora and has 32 GB of RAM."
    for row in (first, second, neighbor):
        row["locator"] = row["citations"][0]
    values = GATED_CONFIG.model_dump(mode="json")
    tier = values["search"][mode]
    values["search"]["adjacent_user_context"] = False
    if limit == "channel":
        tier["channel_candidates"] = 1
    elif limit == "fusion":
        tier.update(fused_candidates=1, max_results=1)
        if mode == "normal":
            tier["rerank_candidates"] = None
    elif limit == "results":
        tier["max_results"] = 1
    elif limit == "tokens":
        leading = first if ranked_ids[0] == "first" else second
        tier["context_max_tokens"] = context_token_count(render_context([leading]))
    config = type(GATED_CONFIG).model_validate(values)
    result = sparse_service([first, second, neighbor], ranked_ids, config).search(
        object(), SearchRequest(query="Recall my past updates", recall_level=mode)
    )

    expected = unbounded_first_order if ranked_ids[0] == "first" else unbounded_second_order
    if limit != "none":
        expected = [ranked_ids[0]]
    assert [item["unit_id"] for item in result["items"]] == expected
    assert result["context_tokens"] <= tier["context_max_tokens"]
    assert all("excerpt" not in item for item in result["items"])
    assert result["diagnostics"]["generative_calls"] == 0


def test_configured_gate_reaches_the_actual_fast_context():
    support = original("support", 4)
    root = fact("root", support)
    answer = original("answer", 5, "assistant")
    later = original("later", 6)
    strict = original("strict", 20)
    independent = original("independent", 10)

    class LocalRepository(SourceRepository):
        def dense(self, vector, limit):
            return [
                {"unit_id": "root", "kind": "fact", "score": 0.8},
                {
                    "unit_id": "support",
                    "kind": "passage",
                    "score": 0.75,
                    "source_id": "conversation",
                    "source_version": 1,
                    "passage_id": "support",
                },
                {
                    "unit_id": "independent",
                    "kind": "passage",
                    "score": 0.7,
                    "source_id": "conversation",
                    "source_version": 1,
                    "passage_id": "independent",
                },
            ]

        def lexical(self, query, limit):
            return [
                {"unit_id": "answer", "strict_match": False},
                {"unit_id": "later", "strict_match": False},
                {"unit_id": "strict", "strict_match": True},
            ]

    class LocalService(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield LocalRepository(request, self.rows, self.graph_paths)

    values = GATED_CONFIG.model_dump(mode="json")
    values["search"]["adjacent_user_context"] = False
    config = type(GATED_CONFIG).model_validate(values)
    result = LocalService(
        [support, root, answer, later, strict, independent], config=config
    ).search(object(), SearchRequest(query="history", recall_level="fast"))
    ids = {item["unit_id"] for item in result["items"]}
    assert {"root", "support", "answer", "strict", "independent"} <= ids
    assert "later" not in ids
    assert result["diagnostics"]["generative_calls"] == 0


def test_unavailable_dense_retrieval_preserves_degraded_lexical_recall():
    item = original("partial", 4)

    class PartialRepository(SourceRepository):
        def lexical(self, query, limit):
            return [{"unit_id": "partial", "strict_match": False}]

    class PartialService(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield PartialRepository(request, self.rows, self.graph_paths)

    class FailedEmbedding:
        def embed(self, *args, **kwargs):
            raise RuntimeError("embedding unavailable")

    service = PartialService([item], config=GATED_CONFIG)
    service.models = FailedEmbedding()
    result = service.search(
        object(), SearchRequest(query="history", recall_level="fast", allow_partial=True)
    )
    assert [row["unit_id"] for row in result["items"]] == ["partial"]
    assert result["diagnostics"]["degraded"] == ["embedding"]
    assert result["diagnostics"]["local_context"]["gate_status"] == "dense_unavailable"


@pytest.mark.parametrize(
    ("mode", "query", "earlier_text"),
    [
        ("fast", "Which workshops interest me?", "I want a workshop on wood carving."),
        ("normal", "Suggest activities for my trip.", "I would like a guided kayak trip."),
    ],
)
def test_bounded_user_recovery_uses_independent_fact_sources_without_propagating(
    mode, query, earlier_text
):
    support = original("support", 8)
    root = fact("root", support)
    earlier = original("earlier", 0)
    earlier["text"] = earlier_text
    bridge = original("bridge", 6)
    bulky = original("bulky", 2, "assistant")
    bulky["citations"][0]["source_id"] = "separate_source"
    bulky["text"] = "An independently retrieved long assistant discussion. " * 100
    reply = original("recovered_reply", 1, "assistant")
    reply["locator"] = reply["citations"][0]
    weak_user = original("weak_user", 0)
    weak_user["citations"][0]["source_id"] = "weak_source"
    weak = fact("weak", weak_user)
    assistant = original("assistant", 1, "assistant")
    assistant["citations"][0]["source_id"] = "assistant_source"
    assistant_fact = fact("assistant_fact", assistant)
    stale_user = original("stale_user", 0, version=2)
    stale = fact("stale", stale_user)

    class RecoveryRepository(SourceRepository):
        def dense(self, vector, limit):
            return [
                {"unit_id": "root", "kind": "fact", "score": 0.8},
                {
                    "unit_id": "bulky",
                    "kind": "passage",
                    "score": 0.7,
                    "source_id": "separate_source",
                    "source_version": 1,
                    "passage_id": "bulky",
                },
            ]

        def lexical(self, query, limit):
            return [
                {"unit_id": node, "strict_match": False}
                for node in ("weak", "assistant_fact", "stale", "recovered_reply")
            ]

        def source_user_passage_ids(self, source_keys, vector, limit, excluded_ids):
            assert source_keys == (("conversation", 1),)
            assert limit == getattr(GATED_CONFIG.search, mode).source_seed_results
            assert "earlier" not in excluded_ids
            return [{"unit_id": "earlier"}]

    class RecoveryService(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield RecoveryRepository(request, self.rows, {})

    values = GATED_CONFIG.model_dump(mode="json")
    values["search"]["adjacent_user_context"] = False
    values["search"][mode]["context_max_tokens"] = context_token_count(
        render_context([root, support, bulky])
    )
    result = RecoveryService(
        [
            root,
            support,
            earlier,
            bridge,
            bulky,
            reply,
            weak,
            weak_user,
            assistant_fact,
            assistant,
            stale,
            stale_user,
        ],
        config=type(GATED_CONFIG).model_validate(values),
    ).search(object(), SearchRequest(query=query, recall_level=mode))
    selected = {row["unit_id"] for row in result["items"]}
    assert {"root", "support", "earlier", "recovered_reply"} <= selected
    assert earlier_text in result["context"]
    assert "bulky" not in selected
    assert (
        not {
            "weak",
            "weak_user",
            "assistant_fact",
            "assistant",
            "stale",
            "stale_user",
        }
        & selected
    )
    assert result["diagnostics"]["generative_calls"] == 0
    assert result["context_tokens"] <= getattr(GATED_CONFIG.search, mode).context_max_tokens
    assert result["diagnostics"]["local_context"]["window_originals"] == 0
    assert result["diagnostics"]["local_context"]["selected_recovered_user_originals"] == 1


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize("overflow", [False, True])
def test_recovered_original_does_not_jump_a_direct_hit(mode, overflow, monkeypatch):
    support = original("support", 8)
    anchor = fact("anchor", support)
    extra = original("extra", 0)
    direct = original("direct", 0)
    direct["citations"][0]["source_id"] = "other"

    class Repository(SourceRepository):
        def lexical(self, query, limit):
            return []

        def dense(self, vector, limit):
            return [
                {"unit_id": "anchor", "kind": "fact", "score": 0.9},
                {
                    "unit_id": "direct",
                    "kind": "passage",
                    "score": 0.8,
                    "source_id": "other",
                    "source_version": 1,
                    "passage_id": "direct",
                },
            ]

        def source_user_passage_ids(self, source_keys, vector, limit, excluded_ids):
            return [{"unit_id": "extra"}]

    class Service(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield Repository(request, self.rows, {})

    if overflow:
        # Reordering can change the cost of rendered source and time references.
        def longer_projection(items):
            if [row["unit_id"] for row in items][-2:] == ["direct", "extra"]:
                return "long " * (getattr(GATED_CONFIG.search, mode).context_max_tokens + 1)
            return render_context(items)

        monkeypatch.setattr("oam.retrieval.service.render_context", longer_projection)

    result = Service([anchor, support, direct, extra], config=GATED_CONFIG).search(
        object(), SearchRequest(query="Which project did I select?", recall_level=mode)
    )
    last = [extra, direct] if overflow else [direct, extra]
    assert [row["unit_id"] for row in result["items"]] == [
        row["unit_id"] for row in (anchor, support, *last)
    ]
    assert result["context"] == render_context(result["items"])
    assert result["context"].index(last[0]["text"]) < result["context"].index(last[1]["text"])
    assert context_token_count(result["context"]) == result["context_tokens"]


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize("dense_match", [False, True])
def test_assistant_fact_routes_to_user_original_only_with_both_search_matches(mode, dense_match):
    support, existing = original("support", 8), original("existing", 0)
    guide, booking = original("guide", 8, "assistant"), original("booking", 0)
    for row in (guide, booking):
        row["citations"][0]["source_id"] = "workshop"
    booking["text"] = "I booked the woodworking class for Saturday."
    existing["text"] = "I considered the watercolor class for Sunday."
    user_fact, guide_fact = fact("user_fact", support), fact("guide_fact", guide)

    class RecoveryRepository(SourceRepository):
        def lexical(self, query, limit):
            return [{"unit_id": "guide_fact", "strict_match": True}]

        def dense(self, vector, limit):
            results = [{"unit_id": "user_fact", "kind": "fact", "score": 0.8}]
            return (
                [{"unit_id": "guide_fact", "kind": "fact", "score": 0.9}, *results]
                if dense_match
                else results
            )

        def source_user_passage_ids(self, source_keys, vector, limit, excluded_ids):
            ranked = {("workshop", 1): "booking", ("conversation", 1): "existing"}
            return [
                {"unit_id": ranked[key]} for key in source_keys if ranked[key] not in excluded_ids
            ][:limit]

    class RecoveryService(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield RecoveryRepository(request, self.rows, {})

    config = GATED_CONFIG.model_copy(
        update={"search": GATED_CONFIG.search.model_copy(update={"adjacent_user_context": False})}
    )
    result = RecoveryService(
        [user_fact, guide_fact, support, existing, guide, booking], config=config
    ).search(object(), SearchRequest(query="Which weekend class did I book?", recall_level=mode))

    recovered, displaced = (booking, existing) if dense_match else (existing, booking)
    assert recovered["text"] in result["context"]
    assert displaced["text"] not in result["context"]


@pytest.mark.parametrize("cached", [False, True])
def test_late_companion_support_remains_recoverable_when_its_bundle_does_not_fit(cached):
    support = original("support", 8)
    anchor = fact("anchor", support)
    earlier, bridge = original("earlier", 0), original("bridge", 6)
    earlier["text"] = "I prefer hands-on practice and already teach this subject."
    late = fact("late", earlier)
    late["text"] = "A large lower-ranked learned record. " * 1000
    bulky = original("bulky", 0, "assistant")
    bulky["citations"][0]["source_id"] = "other_source"
    bulky["text"] = "An independently retrieved discussion. " * 100

    class RecoveryRepository(SourceRepository):
        def dense(self, vector, limit):
            return [
                {"unit_id": "anchor", "kind": "fact", "score": 0.9},
                {
                    "unit_id": "bulky",
                    "kind": "passage",
                    "score": 0.8,
                    "source_id": "other_source",
                    "source_version": 1,
                    "passage_id": "bulky",
                },
            ]

        def lexical(self, query, limit):
            return [{"unit_id": "late", "strict_match": True}] if cached else []

        def source_user_passage_ids(self, source_keys, vector, limit, excluded_ids):
            if ("conversation", 1) in source_keys and "earlier" not in excluded_ids:
                return [{"unit_id": "earlier"}][:limit]
            return []

    class RecoveryService(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield RecoveryRepository(request, self.rows, {})

    values = GATED_CONFIG.model_dump(mode="json")
    cap = context_token_count(render_context([anchor, support, bulky]))
    values["search"]["adjacent_user_context"] = False
    values["search"]["fast"]["context_max_tokens"] = cap
    result = RecoveryService(
        [anchor, support, earlier, bridge, bulky, late],
        config=type(GATED_CONFIG).model_validate(values),
    ).search(
        object(), SearchRequest(query="What learning activities suit me?", recall_level="fast")
    )

    selected = {row["unit_id"]: row for row in result["items"]}
    assert set(selected) == {"anchor", "support", "earlier"}
    assert selected["earlier"]["text"] == earlier["text"]
    assert selected["earlier"]["citations"] == earlier["citations"]
    assert earlier["text"] in result["context"]
    assert result["context_tokens"] <= cap


@pytest.mark.parametrize("gate", ["off", "user_fact_exchange"])
def test_recovery_shares_one_ranked_cap_and_reuses_cached_originals(gate):
    support, earlier = original("support", 8), original("earlier", 0)
    anchor, companion = fact("anchor", support), fact("companion", earlier)
    bridge, direct = original("bridge", 6), original("direct", 1000)
    extras = [original(f"extra-{index:02}", 100 + 2 * index) for index in range(40)]
    hydration_ids, queries = [], []

    class RecoveryRepository(SourceRepository):
        def dense(self, vector, limit):
            return [{"unit_id": "anchor", "kind": "fact", "score": 0.9}]

        def lexical(self, query, limit):
            return [
                {"unit_id": "companion", "strict_match": True},
                {"unit_id": "direct", "strict_match": True},
            ]

        def hydrate(self, unit_ids):
            hydration_ids.extend(unit_ids)
            return super().hydrate(unit_ids)

        def source_user_passage_ids(self, source_keys, vector, limit, excluded_ids):
            queries.append((source_keys, limit, set(excluded_ids)))
            ranked = ["support", "direct", "earlier", *[row["unit_id"] for row in extras]]
            return [{"unit_id": node} for node in ranked if node not in excluded_ids][:limit]

    class RecoveryService(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield RecoveryRepository(request, self.rows, {})

    values = GATED_CONFIG.model_dump(mode="json")
    values["search"]["adjacent_user_context"] = False
    values["search"]["partial_match_gate"] = gate
    values["search"]["fast"].update(
        source_seed_results=36,
        context_max_tokens=18000,
    )
    result = RecoveryService(
        [anchor, companion, support, earlier, bridge, direct, *extras],
        config=type(GATED_CONFIG).model_validate(values),
    ).search(object(), SearchRequest(query="Remember my activities", recall_level="fast"))

    assert len(queries) == 1
    sources, limit, excluded = queries[0]
    assert sources == (("conversation", 1),)
    assert limit == 36
    assert {"support", "direct"} <= excluded
    assert ("earlier" in excluded) is (gate == "off")
    selected = [row["unit_id"] for row in result["items"]]
    assert selected.count("earlier") == 1
    assert "extra-34" in selected
    assert "extra-37" not in selected
    assert max(Counter(hydration_ids).values()) == 1
    assert result["context_tokens"] <= 18000


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize("case", ["paired", "weaker", "missing_parent", "unranked_reply"])
def test_leading_edit_fact_can_witness_its_lexical_reply_without_an_assistant_fact(mode, case):
    user = original("request", 4)
    reply = original("revision", 5, "assistant")
    reply["text"] = "The instructions now begin with two folds before cutting."
    wrong = original("other_reply", 7, "assistant")
    old = original("old_reply", 5, "assistant", version=2)
    change = fact("edit", user)
    others = [original("first", 8), original("second", 10)]
    for row in (user, reply, wrong, old, *others):
        row["locator"] = row["citations"][0]

    class MatchedRepository(SourceRepository):
        def dense(self, vector, limit):
            return [
                dict(
                    unit_id=row["unit_id"],
                    kind="passage",
                    score=0.85,
                    source_id="conversation",
                    source_version=1,
                    passage_id=row["unit_id"],
                )
                for row in others
            ] + [dict(unit_id="edit", kind="fact", score=0.7)]

        def lexical(self, query, limit):
            ids = ["edit", "request", "first", "revision", "other_reply", "old_reply"]
            if case == "weaker":
                ids[:2] = ["request", "edit"]
            if case == "missing_parent":
                ids[1:3] = ["first", "request"]
            if case == "unranked_reply":
                ids.remove("revision")
            return [dict(unit_id=key, strict_match=False) for key in ids]

    class MatchedService(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield MatchedRepository(request, self.rows, {})

    config = GATED_CONFIG.model_dump(mode="json")
    config["search"][mode]["source_seed_results"] = 2
    config["search"]["adjacent_user_context"] = False
    service = MatchedService(
        [user, reply, wrong, old, change, *others], config=type(GATED_CONFIG).model_validate(config)
    )
    result = service.search(
        object(), SearchRequest(query="How did we edit the folds?", recall_level=mode)
    )
    ids = {item["unit_id"] for item in result["items"]}
    assert ("revision" in ids) == (case == "paired")
    assert (reply["text"] in result["context"]) == (case == "paired")
    assert {"old_reply", "other_reply"}.isdisjoint(ids)


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize(
    "case",
    [
        "paired",
        "personal",
        "chinese",
        "topic_change",
        "generic_overlap",
        "one_term",
        "outside_quote",
        "prior_user",
        "prior_turn",
        "prior_version",
        "prior_source",
        "prior_dense_only",
        "prior_lexical_only",
        "ambiguous",
        "bad_quote",
        "wrong_turn",
        "wrong_version",
        "no_fact",
        "weak",
        "no_dense",
        "no_reply",
    ],
)
def test_direct_user_source_can_witness_its_lexically_matched_reply(mode, case):
    request = original("request", 4)
    reply = original(
        "proposal",
        7 if case == "wrong_turn" else 5,
        "assistant",
        version=2 if case == "wrong_version" else 1,
    )
    reply["text"] = "Move the second rest until after the last fold."
    sibling = original("other_fragment", 5, "assistant")
    sibling["citations"][0]["passage_index"] = 1
    extra = original(
        "other",
        1 if case == "prior_turn" else 3,
        "user" if case == "prior_user" else "assistant",
        version=2 if case == "prior_version" else 1,
    )
    extra["text"] = "Rest the dough for ten minutes before each fold."
    if case == "prior_source":
        extra["citations"][0]["source_id"] = "another"
    if case == "chinese":
        extra["text"] = "先装支架，再校准镜头。"
        reply["text"] = "校准完成以后，把支架固定在桌面。"
    if case == "topic_change":
        reply["text"] = "I will send the revised itinerary tomorrow."
    if case == "generic_overlap":
        reply["text"] = "现在我把这几份合同发给你。"
    if case == "one_term":
        reply["text"] = "Fold the invoice in half."
    if case == "outside_quote":
        reply["text"] += " I'll book the tickets."
    for row in (request, reply, sibling, extra):
        row["locator"] = row["citations"][0]
    edit = fact("edit", request)
    suggestion = fact("revision", reply)

    other_fact = fact("other_fact", sibling)
    if case == "bad_quote":
        suggestion["citations"][0]["span"]["quote"] = "A different suggestion."
    if case == "outside_quote":
        suggestion["citations"][0]["span"]["quote"] = "I'll book the tickets."

    class MatchedRepository(SourceRepository):
        def personal_evidence(self, vector, limit):
            return [{"unit_id": "request"}] if case == "personal" else []

        def dense(self, vector, limit):
            nodes = ["other"] if case in ("no_dense", "personal") else ["other", "request"]
            if case == "prior_lexical_only":
                nodes.remove("other")
            return [
                dict(
                    unit_id=node,
                    kind="passage",
                    score=0.8,
                    source_id="conversation",
                    source_version=1,
                    passage_id=node,
                )
                for node in nodes
            ]

        def lexical(self, query, limit):
            ids = ["edit", "request", "revision", "proposal", "other_fragment"]
            if case != "prior_dense_only":
                ids.append("other")
            if case == "ambiguous":
                ids.append("other_fact")
            if case == "weak":
                ids[:2] = ["request", "edit"]
            if case == "no_fact":
                ids.remove("revision")
            if case == "no_reply":
                ids.remove("proposal")
            return [
                dict(unit_id=key, strict_match=case == "no_dense" and key == "request")
                for key in ids
            ]

    class MatchedService(SourceService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield MatchedRepository(request, self.rows, {})

    service = MatchedService(
        [request, reply, sibling, extra, edit, suggestion, other_fact], config=GATED_CONFIG
    )
    result = service.search(
        object(),
        SearchRequest(
            query="现在是谁交给你钥匙？"
            if case == "generic_overlap"
            else "Which steps did we change?",
            recall_level=mode,
            overrides={"adjacent_user_context": False, "personal_evidence_candidates": 4},
        ),
    )
    ids = {row["unit_id"] for row in result["items"]}
    expected = case in ("paired", "personal", "chinese")
    assert ("proposal" in ids) == expected
    assert (reply["text"] in result["context"]) == expected
    assert {"other_fragment", "revision", "edit"}.isdisjoint(ids)
