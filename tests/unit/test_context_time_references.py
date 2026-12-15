"""Repeated temporal metadata shares a context-local, fully budgeted legend."""

import json
from copy import deepcopy

import pytest

from oam.retrieval.context import (
    _ContextRenderer,
    assemble_context,
    context_token_count,
    render_context,
)


def temporal_passages(count=8):
    return [
        {
            "unit_id": f"passage_{index:032x}",
            "kind": "passage",
            "origin": "memory",
            "text": f"Record {index}: the appointment remains tentative until confirmed.",
            "citations": [
                {
                    "source_id": "src_" + "a" * 32,
                    "source_version": 2,
                    "role": "user" if index % 2 else "assistant",
                    "message_id": str(index),
                }
            ],
            "time_evidence": [
                {"role": "mentioned", "at": "2026-08-04T04:30:00.123+00:00"},
                {"role": "event", "range": "[2026-08-05,2026-08-07)", "detail": "tentative"},
            ],
            "paths": [],
        }
        for index in range(count)
    ]


def test_exact_repeated_metadata_has_one_complete_time_legend_without_mutating_items():
    rows = temporal_passages()
    before = deepcopy(rows)
    result = render_context(rows)

    assert result.count("mentioned=2026-08-04T04:30:00.123Z") == 1
    assert result.count("event range=[2026-08-05,2026-08-07) detail=tentative") == 1
    assert result.count("Time: T1") == len(rows)
    assert "Time T1:" in result
    assert all(row["text"] in result for row in rows)
    assert "assistant message:0" in result and "user message:1" in result
    assert rows == before
    assert render_context(rows) == result


def test_body_lines_cannot_be_replaced_as_temporal_metadata():
    rows = temporal_passages()
    literal = "Time: mentioned=2026-08-04T04:30:00.123Z"
    rows[0]["text"] += "\n" + literal

    result = render_context(rows)

    assert rows[0]["text"] in result
    assert result.count(literal) == 1
    assert result.count("Time: T1") == len(rows)


def test_temporal_role_range_precision_and_absence_do_not_share_metadata():
    rows = temporal_passages()
    rows[0]["time_evidence"][0]["role"] = "created"
    rows[1]["time_evidence"][1]["range"] = "[2026-08-05,2026-08-08)"
    rows[2]["time_evidence"][0]["at"] = "2026-08-04T04:30:00.124+00:00"
    rows[3]["time_evidence"] = []

    result = render_context(rows)

    assert "created=2026-08-04T04:30:00.123Z" in result
    assert "event range=[2026-08-05,2026-08-08)" in result
    assert "mentioned=2026-08-04T04:30:00.124Z" in result
    assert result.count("Time: T1") == 4
    absent_block = result.split("[4] passage memory", 1)[1].split("\n\n", 1)[0]
    assert "Time:" not in absent_block


def test_legend_and_references_are_included_in_complete_context_budget():
    rows = temporal_passages(24)
    budget = context_token_count(render_context(rows)) - 1
    selected, _, _, _ = assemble_context(
        rows, [], context_max_tokens=budget, include_chunks=True, max_results=len(rows)
    )

    assert len(selected) < len(rows)
    assert "Time T1:" in render_context(selected)
    assert context_token_count(render_context(selected)) <= budget


def test_short_repeated_times_keep_the_exact_nonbeneficial_baseline():
    rows = temporal_passages(2)
    for row in rows:
        row["time_evidence"] = [{"role": "x", "at": "y"}]

    result = render_context(rows)

    assert result.count("Time: x=y") == 2
    assert "Time T1:" not in result


def test_cached_blocks_follow_context_local_time_alias_renumbering():
    rows = temporal_passages()
    earlier = deepcopy(rows)
    for row in earlier:
        row["unit_id"] += "_earlier"
        row["time_evidence"][0]["at"] = "2026-07-04T04:30:00.123+00:00"
    renderer = _ContextRenderer()

    first = renderer.render(rows)[0]
    second = renderer.render([*earlier, *rows])[0]

    assert "Time: T1" in first
    assert "Time T2: mentioned=2026-08-04T04:30:00.123Z" in second
    assert second == render_context([*earlier, *rows])
    assert renderer.render(rows)[0] == first


def test_unknown_temporal_fields_keep_complete_json_in_shared_legend():
    rows = temporal_passages()
    for row in rows:
        row["time_evidence"] = [{"unrecognized_role": "historical", "nested": [1, {"end": 7}]}]

    result = render_context(rows)

    assert result.count('{"nested":[1,{"end":7}],"unrecognized_role":"historical"}') == 1
    assert result.count("Time: T1") == len(rows)


def _calendar_event(start, end, *, zone="America/New_York", quote="yesterday"):
    return dict(
        role="event",
        range=f'["{start}+00","{end}+00")',
        detail=dict(
            start=start.replace(" ", "T") + "Z",
            end=end.replace(" ", "T") + "Z",
            quote=quote,
            role="event",
            reference_timezone=zone,
            origin="generative_extraction",
        ),
    )


def _calendar_items(entry, at="2026-11-03T01:40:00Z"):
    from test_corroborated_graph import user_pair

    fact, passage = user_pair("lead", f"We met {entry['detail']['quote']}.", at)
    fact["time_evidence"].insert(0, entry)
    return [fact, passage]


@pytest.mark.parametrize(
    "entry,label",
    [
        (_calendar_event("2026-11-01 04:00:00", "2026-11-02 05:00:00"), "inferred_date=2026-11-01"),
        (
            _calendar_event("2026-03-08 05:00:00", "2026-03-09 04:00:00", quote="last spring"),
            "inferred_date=2026-03-08",
        ),
        (
            _calendar_event("2026-12-01 05:00:00", "2027-01-01 05:00:00", quote="next month"),
            "inferred_month=2026-12",
        ),
    ],
)
def test_leading_calendar_matches_a_complete_local_day_or_month(entry, label):
    from oam.retrieval.context import report_calendar

    rows = _calendar_items(entry)
    for ordered in (rows, rows[::-1]):
        original = deepcopy(ordered)
        packed = render_context(ordered)
        tokens = context_token_count(packed)
        rendered, size = report_calendar(ordered, packed, tokens)
        assert label + " reported_on=2026-11-02" in rendered
        assert "source_quote=" in rendered and entry["detail"]["quote"] in rendered
        assert "reference_timezone=America/New_York" in rendered
        assert "origin=generative_extraction" in rendered and "2026-11-03T01:40:00Z" in rendered
        assert size == context_token_count(rendered) <= tokens and ordered == original
        assert report_calendar(ordered, packed, size - 1) == (packed, size - 1)


@pytest.mark.parametrize(
    "case",
    [
        "hour",
        "same_date",
        "two_days",
        "no_zone",
        "untrusted",
        "date_reference",
        "mismatch",
        "unexpected",
        "wrong_source",
        "duplicate",
        "different_time",
        "truncated",
        "assistant",
        "other_lead",
        "malformed",
        "missing_role",
        "two_reports",
        "bad_source_time",
        "inherited",
    ],
)
def test_calendar_preserves_unverified_or_lower_ranked_evidence(case):
    from oam.retrieval.context import report_calendar

    entry = _calendar_event("2026-11-01 04:00:00", "2026-11-02 05:00:00")
    if case == "hour":
        entry = _calendar_event("2026-11-01 05:15:00", "2026-11-01 06:15:00")
    elif case == "two_days":
        entry = _calendar_event("2026-10-31 04:00:00", "2026-11-02 05:00:00")
    rows = _calendar_items(
        entry, at="2026-11-01T08:00:00Z" if case == "same_date" else "2026-11-03T01:40:00Z"
    )
    fact, passage = rows
    if case == "no_zone":
        entry["detail"]["reference_timezone"] = "missing/zone"
    elif case == "untrusted":
        entry["detail"]["origin"] = "caller"
    elif case == "date_reference":
        entry["role"] = entry["detail"]["role"] = "date_reference"
    elif case == "mismatch":
        entry["range"] = entry["range"][:-1] + "]"
    elif case == "unexpected":
        entry["detail"]["qualifier"] = "unconfirmed"
    elif case == "wrong_source":
        entry["detail"]["quote"] = "tomorrow"
    elif case == "duplicate":
        passage["text"] = fact["citations"][0]["span"]["quote"] = (
            "Yesterday or yesterday or yesterday?"
        )
    elif case == "different_time":
        passage["time_evidence"][0]["at"] = "2026-11-03T01:40:01Z"
    elif case == "truncated":
        passage["truncated"] = True
    elif case == "assistant":
        passage["citations"][0]["role"] = fact["citations"][0]["span"]["role"] = "assistant"
    elif case == "other_lead":
        rows.insert(0, temporal_passages()[0])
    elif case == "malformed":
        fact["time_evidence"].append("unknown")
    elif case == "missing_role":
        fact["time_evidence"].append({})
    elif case == "two_reports":
        fact["time_evidence"].append({"role": "mentioned", "at": "2026-09-15T02:30:00Z"})
    elif case == "bad_source_time":
        passage["time_evidence"].insert(0, None)
    elif case == "inherited":
        passage["time_evidence"] = deepcopy(fact["time_evidence"])
    packed = render_context(rows)
    assert report_calendar(rows, packed, context_token_count(packed)) == (
        packed,
        context_token_count(packed),
    )
    if case in ("malformed", "missing_role"):
        assert json.dumps(entry["range"]) in packed
    else:
        assert entry["range"] in packed


@pytest.mark.parametrize(
    "start,end,whole",
    [
        ("2020-10-31 04:00:00", "2020-11-01 05:00:00", False),
        ("2020-11-01 05:00:00", "2020-11-02 05:00:00", False),
        ("2020-11-01 04:00:00", "2020-11-02 05:00:00", True),
    ],
)
def test_calendar_requires_first_midnight_on_both_sides_of_a_clock_change(start, end, whole):
    from oam.retrieval.context import report_calendar

    entry = _calendar_event(start, end, zone="America/Havana")
    rows = _calendar_items(entry, at="2020-11-02T16:00:00Z")
    packed = render_context(rows)
    shown, _ = report_calendar(rows, packed, context_token_count(packed))
    assert ("inferred_date" in shown) == whole


def test_distinct_source_offsets_cannot_share_temporal_labels_after_projection():
    from oam.retrieval.context import report_calendar

    entry = _calendar_event("2026-11-01 04:00:00", "2026-11-02 05:00:00")
    fact, passage = _calendar_items(entry)
    other = deepcopy(fact)
    other["unit_id"] = "other"
    other["time_evidence"][0]["detail"]["start"] = "2026-11-01T00:00:00-04:00"
    rows = [fact, other, passage]
    packed = render_context(rows)
    shown, _ = report_calendar(rows, packed, context_token_count(packed))
    assert "Time: T" not in shown


@pytest.mark.parametrize("mode", ["fast", "normal"])
def test_live_packing_and_recorded_reassembly_share_the_source_calendar(mode):
    from test_source_context import SourceService

    from oam.contracts.search import SearchRequest
    from oam.debug.traces import TraceRepository

    entry = _calendar_event("2026-11-01 04:00:00", "2026-11-02 05:00:00")
    rows = _calendar_items(entry)
    result = SourceService(rows).search(
        object(), SearchRequest(query="When did we meet?", recall_level=mode)
    )
    assert "inferred_date=2026-11-01 reported_on=2026-11-02" in result["context"]
    assert result["context_tokens"] == context_token_count(result["context"])
    assert {item["unit_id"] for item in result["items"]} == {"lead", "lead-source"}
    assert entry in next(i["time_evidence"] for i in result["items"] if i["kind"] == "fact")

    class Recorded(TraceRepository):
        def get(self, connection, authority, trace_id):
            return {"status": "recorded", "result": result}

    assert Recorded().replay(None, None, "id", "reassemble_recorded")["status"] == "exact"


def test_generated_date_reference_point_with_the_correct_offset_keeps_original_fields():
    from oam.retrieval.context import _render_time

    row = dict(
        role="date_reference",
        range='["2026-05-16 19:00:00+00","2026-05-16 19:00:00+00"]',
        detail=dict(
            role="date_reference",
            quote="今天\n'三点'",
            start="2026-05-17T03:00:00+08:00",
            end="2026-05-17T03:00:00+08:00",
            reference_timezone="Asia/Shanghai",
            origin="generative_extraction",
        ),
    )
    text = _render_time([row])
    assert row["range"] in text and "今天" in text and "\n" not in text


@pytest.mark.parametrize(
    "zone, expected",
    [
        ("Asia/Shanghai", "2026-03-23T02:45:00+08:00"),
        ("America/New_York", "2026-03-22T14:45:00-04:00"),
    ],
)
def test_generated_point_uses_its_reference_clock_and_preserves_the_structured_instant(
    zone, expected
):
    from oam.retrieval.context import _render_time

    row = dict(
        role="event",
        range='["2026-03-22 18:45:00+00","2026-03-22 18:45:00+00"]',
        detail=dict(
            start="2026-03-22T18:45:00Z",
            end="2026-03-22T18:45:00Z",
            quote="at the agreed time",
            role="event",
            origin="generative_extraction",
            reference_timezone=zone,
        ),
    )
    original = deepcopy(row)
    rendered = _render_time([row], compact=True)
    assert f"normalized_search_interval=[{expected},{expected}]" in rendered
    assert "source_quote='at the agreed time'" in rendered
    assert row == original
    row["detail"]["reference_timezone"] = "Missing/Zone"
    assert row["range"] in _render_time([row])
