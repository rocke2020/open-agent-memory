"""Grouped calls preserve individual passage support and bounded source coverage."""

import json
from datetime import UTC, datetime

import pytest
from test_indexing_extraction import extraction_models

from oam.indexing.chunker import TextChunk


@pytest.mark.parametrize("grouped", [False, True])
def test_weekday_uses_owner_local_calendar_before_publication(grouped, monkeypatch):
    from unittest.mock import Mock

    from test_index_source_documents import LocalModels, MemoryStore

    from oam.contracts.evidence import EvidenceAppendRequest
    from oam.models.runtime import ModelResult, Usage
    from oam.workers import index_source

    source = "今天收到通知，上周四场馆正常开放。"
    messages = [
        dict(
            message_id="first",
            role="user",
            content="其他消息",
            event_time="2026-12-01T17:00:00Z",
            learning_eligible=True,
        ),
        dict(
            message_id="second",
            role="user",
            content=source,
            event_time="2027-01-03T17:00:00Z",
            learning_eligible=True,
        ),
    ]
    request = EvidenceAppendRequest.model_validate(
        dict(
            source_id="document",
            reference_timezone="Asia/Shanghai",
            messages=messages if grouped else messages[1:],
        )
    )
    fact = {
        "text": "2027年1月4日收到通知，2027年1月7日场馆正常开放。",
        "quote": source,
        "annotations": [
            dict(
                role="event",
                quote="今天",
                start="2027-01-04T00:00:00+08:00",
                end="2027-01-05T00:00:00+08:00",
            ),
            dict(
                role="event",
                quote="上周四",
                start="2027-01-06T16:00:00Z",
                end="2027-01-07T16:00:00Z",
            ),
        ],
    }
    if grouped:
        fact["passage_id"] = "p1"

    class Recorded(LocalModels):
        def generate(self, role, **kwargs):
            assert role == "extraction"
            return ModelResult(
                content=json.dumps({"outcome": "facts", "facts": [fact]}), usage=Usage()
            )

    store = MemoryStore(content=b"", input_role="interaction")
    store.config = store.config.model_copy(
        update={"extraction": store.config.extraction.model_copy(update={"reference_max_facts": 0})}
    )
    models = Recorded()
    publish = Mock(return_value=["fact"])
    monkeypatch.setattr(index_source, "_publish_facts", publish)
    index_source._index_interaction(store.config, store, models, request)
    publish.assert_called_once()
    (saved,) = publish.call_args.args[2].facts
    assert publish.call_args.kwargs["texts"] == (saved.text,)
    assert saved.text in models.embedded
    assert saved.quote == source
    assert saved.text == "2027年1月4日收到通知，2026年12月31日场馆正常开放。"
    today, day = saved.annotations
    assert today.start.isoformat() == "2027-01-04T00:00:00+08:00"
    assert day.start == datetime.fromisoformat("2026-12-31T00:00:00+08:00")
    assert day.end == datetime.fromisoformat("2027-01-01T00:00:00+08:00")


@pytest.mark.parametrize(
    "source, claim, expected",
    [
        ("下星期天开放", "下星期天开放", "2026-03-08"),
        ("他说“好”。下星期天开放", "下星期天开放", "2026-03-08"),
        ("下星期天开放", "2026-03-01开放", "2026-03-08"),
        ("下下星期天开放", "2026-03-01开放", None),
        ("下星期天至周三开放", "2026-03-01开放", None),
        ("下星期天或上周三开放", "2026-03-01开放", None),
        ("旧信上说“下星期天开放”", "2026-03-01开放", None),
        ("下星期天（3月1日）开放", "2026-03-01开放", None),
        ("下星期天开放", "下星期天（2026-03-01）开放", None),
        ("下星期天开放", "2026-03-01开放，2026-03-01关闭", None),
        ("下星期天开放", "日期不定", None),
    ],
)
def test_relative_weekday_evidence_and_daylight_saving(source, claim, expected):
    from oam.contracts.evidence import EvidenceMessage, TemporalAnnotation
    from oam.indexing.extraction import Fact, FactExtraction
    from oam.indexing.weekdays import resolve_weekdays
    from oam.models.runtime import UNDISPATCHED_USAGE

    message = EvidenceMessage.model_validate(
        dict(message_id="report", role="user", content=source, event_time="2026-02-27T01:00:00Z")
    )
    day = TemporalAnnotation.model_validate(
        dict(
            role="event",
            quote="下星期天",
            start="2026-03-01T00:00:00-05:00",
            end="2026-03-02T00:00:00-05:00",
        )
    )
    fact = Fact(output_index=0, text=claim, quote=source, annotations=(day,))
    result = FactExtraction(outcome="facts", facts=(fact,), usage=UNDISPATCHED_USAGE)
    zone = "America/New_York"
    (saved,) = resolve_weekdays(result, {None: message}, zone).facts
    if not expected:
        assert saved == fact
        return
    assert saved.text == claim.replace("2026-03-01", expected)
    assert saved.annotations[0].start.isoformat() == expected + "T00:00:00-05:00"
    assert saved.annotations[0].end.isoformat() == "2026-03-09T00:00:00-04:00"
    assert resolve_weekdays(result, {}, zone) == result
    assert resolve_weekdays(result, {None: message}, None) == result
    authoritative = message.model_copy(update={"temporal_annotations": [day]})
    assert resolve_weekdays(result, {None: authoritative}, zone) == result
    assert resolve_weekdays(
        result.model_copy(update={"facts": (saved,)}), {None: message}, zone
    ).facts == (saved,)


def passage(identifier, text, index, role="user", *, estimated_tokens=4):
    from oam.indexing.grouping import ExtractionPassage

    return ExtractionPassage(
        identifier,
        TextChunk(text, 0, len(text), "", estimated_tokens),
        role,
        datetime(2026, 9, index + 1, tzinfo=UTC),
        index,
    )


def test_one_group_call_validates_each_fact_against_its_own_message():
    from oam.indexing.grouping import extract_group

    inputs = [
        passage("p-user", "I prefer tea.", 0),
        passage("p-assistant", "Try green tea.", 1, "assistant"),
    ]
    reply = {
        "outcome": "facts",
        "facts": [
            {"passage_id": "p0", "text": "The user prefers tea.", "quote": "I prefer tea."},
            {
                "passage_id": "p1",
                "text": "Green tea was recommended.",
                "quote": "Try green tea.",
            },
            {"passage_id": "p0", "text": "Wrong owner.", "quote": "Try green tea."},
            {"passage_id": "unknown", "text": "Unknown owner.", "quote": "I prefer tea."},
        ],
    }
    requests = []
    with extraction_models(reply, requests) as (models, config):
        result = extract_group(models, passages=tuple(inputs), config=config, timeout_seconds=1)
    assert len(requests) == 1
    assert [(f.passage_id, f.quote) for f in result.facts] == [
        ("p-user", "I prefer tea."),
        ("p-assistant", "Try green tea."),
        ("p-user", "I prefer tea."),
    ]
    envelope = json.loads(requests[0]["messages"][1]["content"])
    assert [p["passage_id"] for p in envelope["passages"]] == ["p0", "p1"]
    assert [p["message_role"] for p in envelope["passages"]] == ["user", "assistant"]
    assert [p["mentioned_at"] for p in envelope["passages"]] == [
        "2026-09-01T00:00:00+00:00",
        "2026-09-02T00:00:00+00:00",
    ]


def test_grouping_respects_eligibility_gaps_and_never_discards_a_passage():
    from oam.indexing.grouping import plan_extraction_groups

    with extraction_models({"outcome": "no_facts", "facts": []}) as (_, config):
        inputs = (passage("a", "Tea.", 0), passage("b", "Coffee.", 1), passage("c", "Walking.", 3))
        groups = plan_extraction_groups(inputs, config)
    assert [[p.passage_id for p in group] for group in groups] == [["a", "b"], ["c"]]


def test_output_budget_splits_groups_before_dispatch():
    from oam.indexing.grouping import plan_extraction_groups

    with extraction_models({"outcome": "no_facts", "facts": []}) as (_, config):
        config = config.model_copy(
            update={
                "extraction": config.extraction.model_copy(
                    update={"group_max_estimated_output_tokens": 128}
                )
            }
        )
        inputs = (passage("a", "Tea.", 0), passage("b", "Coffee.", 1))
        groups = plan_extraction_groups(inputs, config)
    assert [[p.passage_id for p in group] for group in groups] == [["a"], ["b"]]


@pytest.mark.parametrize(
    ("second_tokens", "expected_groups"),
    [(640, [["a", "b"]]), (641, [["a"], ["b"]])],
)
def test_group_output_estimate_admits_1280_source_tokens_and_splits_above_them(
    second_tokens, expected_groups
):
    from oam.indexing.grouping import plan_extraction_groups

    with extraction_models({"outcome": "no_facts", "facts": []}) as (_, config):
        inputs = (
            passage("a", "a" * 2560, 0, estimated_tokens=640),
            passage("b", "b" * (second_tokens * 4), 1, estimated_tokens=second_tokens),
        )
        groups = plan_extraction_groups(inputs, config)
    assert [[p.passage_id for p in group] for group in groups] == expected_groups


def test_cross_passage_relations_skip_rejected_targets_without_renumbering():
    from oam.indexing.grouping import extract_group

    reply = {
        "outcome": "facts",
        "facts": [
            {"passage_id": "p0", "text": "Invalid.", "quote": "Missing."},
            {"passage_id": "p0", "text": "Tea.", "quote": "Tea."},
            {"passage_id": "p1", "text": "Coffee.", "quote": "Coffee.", "caused_by": [0, 1]},
        ],
    }
    with extraction_models(reply) as (models, config):
        config = config.model_copy(
            update={"index": config.index.model_copy(update={"enable_causal_graph": True})}
        )
        result = extract_group(
            models,
            passages=(passage("a", "Tea.", 0), passage("b", "Coffee.", 1)),
            config=config,
            timeout_seconds=1,
        )
    assert [(f.output_index, f.passage_id) for f in result.facts] == [(1, "a"), (2, "b")]
    assert result.facts[1].caused_by == (1,)


@pytest.mark.parametrize("owner", [None, 0, "foreign", "canonical-a"])
def test_group_rejects_unoffered_ownership_without_guessing(owner):
    from oam.indexing.grouping import extract_group

    reply = {
        "outcome": "facts",
        "facts": [
            {"passage_id": owner, "text": "Unowned tea.", "quote": "Tea."},
            {"passage_id": "p1", "text": "Owned tea.", "quote": "Tea."},
        ],
    }
    with extraction_models(reply) as (models, config):
        result = extract_group(
            models,
            passages=(passage("canonical-a", "Tea.", 0), passage("canonical-b", "Tea.", 1)),
            config=config,
            timeout_seconds=1,
        )
    assert [(f.output_index, f.passage_id) for f in result.facts] == [(1, "canonical-b")]
    assert [(d.output_index, d.code) for d in result.diagnostics] == [(0, "invalid_passage")]


@pytest.mark.parametrize("owner", [None, 0, "foreign"])
def test_group_recovers_invalid_owner_only_from_unique_exact_source_quote(owner):
    from oam.indexing.grouping import extract_group

    reply = {
        "outcome": "facts",
        "facts": [
            {"text": "A workshop was booked.", "quote": "I booked a workshop."},
            {"passage_id": owner, "text": "A train was suggested.", "quote": "Take the train."},
            {"passage_id": "p0", "text": "Wrong owner.", "quote": "Take the train."},
            {
                "passage_id": "p2",
                "text": "The train was selected.",
                "quote": "I'll take the train.",
                "caused_by": [1, 2],
            },
        ],
    }
    requests = []
    with extraction_models(reply, requests) as (models, config):
        config = config.model_copy(
            update={"index": config.index.model_copy(update={"enable_causal_graph": True})}
        )
        result = extract_group(
            models,
            passages=(
                passage("booking", "I booked a workshop.", 0),
                passage("recommendation", "Take the train.", 1, "assistant"),
                passage("decision", "I'll take the train.", 2),
            ),
            config=config,
            timeout_seconds=1,
        )
    assert len(requests) == 1
    assert [(f.output_index, f.passage_id) for f in result.facts] == [
        (0, "booking"),
        (1, "recommendation"),
        (3, "decision"),
    ]
    assert result.facts[-1].caused_by == (1,)
    assert result.outcome == "partial"
    assert [(d.output_index, d.code) for d in result.diagnostics] == [
        (0, "recovered_passage"),
        (1, "recovered_passage"),
        (2, "invalid_fact"),
        (3, "invalid_relation"),
    ]


@pytest.mark.parametrize(
    ("texts", "quote"),
    [
        (("Tea. Tea.", "Coffee."), "Tea."),
        (("aaa", "Coffee."), "aa"),
        (("Tea.", "Tea. Tea."), "Tea."),
        (("Tea.", "Coffee."), "I booked a workshop."),
        (("Tea.", "Coffee."), "I bought a bicycle."),
        (("Tea.", "Coffee."), "tea."),
        (("Tea. Coffee.", "Milk. Water."), " "),
        (("Tea.", "Coffee."), None),
    ],
)
def test_group_rejects_ambiguous_missing_and_context_only_ownership(texts, quote):
    from dataclasses import replace

    from oam.indexing.grouping import extract_group

    first = passage("a", texts[0], 0)
    first = replace(first, chunk=replace(first.chunk, previous_context="I booked a workshop."))
    reply = {"outcome": "facts", "facts": [{"text": "A claim.", "quote": quote}]}
    with extraction_models(reply) as (models, config):
        result = extract_group(
            models,
            passages=(first, passage("b", texts[1], 1)),
            config=config,
            timeout_seconds=1,
            references=({"id": "old", "text": "I bought a bicycle.", "role": "user"},),
        )
    assert result.facts == ()
    assert [(d.output_index, d.code) for d in result.diagnostics] == [(0, "invalid_passage")]


def test_recovered_group_owner_still_validates_fact_metadata():
    from oam.indexing.grouping import extract_group

    reply = {
        "outcome": "facts",
        "facts": [
            {
                "text": "The user prefers tea.",
                "quote": "I prefer tea.",
                "entities": ["coffee"],
                "annotations": [{"quote": "not in source"}],
                "related_existing_ids": ["unoffered"],
            },
            {"text": " ", "quote": "I prefer tea."},
        ],
    }
    with extraction_models(reply) as (models, config):
        result = extract_group(
            models,
            passages=(passage("a", "I prefer tea.", 0),),
            config=config,
            timeout_seconds=1,
        )
    assert len(result.facts) == 1
    fact = result.facts[0]
    assert (fact.passage_id, fact.entities, fact.annotations, fact.related_existing_ids) == (
        "a",
        (),
        (),
        (),
    )
    assert [d.code for d in result.diagnostics] == [
        "recovered_passage",
        "invalid_reference",
        "invalid_entity_name",
        "invalid_annotation",
        "recovered_passage",
        "invalid_fact",
    ]


def test_singleton_uses_its_own_passage_for_an_exact_quote():
    from oam.indexing.extraction import extract_facts

    report = "The nightly inventory sync timed out on 2026-11-10."
    chunk = TextChunk(report, 0, len(report), "Yesterday's backup succeeded.", 15)
    fact = {"text": report, "quote": report}
    with extraction_models({"outcome": "facts", "facts": [{**fact, "passage_id": "p0"}]}) as (
        models,
        config,
    ):
        result = extract_facts(
            models, chunk=chunk, config=config, message_role="user", timeout_seconds=1
        )
    assert [(f.passage_id, f.text, f.quote) for f in result.facts] == [(None, report, report)]
    assert result.outcome == "facts"


@pytest.mark.parametrize("quote", ["Timeout.", "Yesterday's backup succeeded.", " ", ""])
def test_singleton_rejects_ambiguous_missing_or_blank_quotes_with_an_unoffered_id(quote):
    from oam.indexing.extraction import extract_facts

    text = "Timeout. Timeout."
    chunk = TextChunk(text, 0, len(text), "Yesterday's backup succeeded.", 8)
    reply = {
        "outcome": "facts",
        "facts": [{"passage_id": "foreign", "text": "The sync failed.", "quote": quote}],
    }
    with extraction_models(reply) as (models, config):
        result = extract_facts(
            models, chunk=chunk, config=config, message_role="user", timeout_seconds=1
        )
    assert result.facts == ()
    assert result.outcome == "partial"
