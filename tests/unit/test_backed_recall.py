"""A linked claim is readable only with its complete, current citation set."""

import pytest
from test_l2_source_context import InsightService, evidence
from test_source_context import SourceService

from oam.contracts.search import SearchRequest
from oam.retrieval.context import context_token_count


def linked_fact():
    fact = evidence()[1]
    fact["text"] = "The user's father qualified in 2024."
    fact["citations"] = [
        {
            "source_id": "turn",
            "source_version": 1,
            "passage_id": role,
            "support_kind": kind,
            "span": {"message_id": role, "role": role, "quote": quote, "support_only": True},
        }
        for kind, role, quote in [
            ("subject", "user", "This concerns my father."),
            ("source", "assistant", "Your father qualified in 2024."),
        ]
    ] + [
        {
            "source_id": "report",
            "source_version": 3,
            "passage_id": "p3",
            "support_kind": "resource",
            "span": {
                "quote": "Qualified in 2024.",
                "parse_revision": 1,
                "page": 3,
            },
        }
    ]
    return fact


@pytest.mark.parametrize("level", ["fast", "normal", "deep"])
def test_exact_support_is_sufficient_without_searchable_owner(level):
    request = SearchRequest(query="When did my father qualify?", recall_level=level)
    result = SourceService([linked_fact()]).search(object(), request)
    assert [row["unit_id"] for row in result["items"]] == ["fact"]
    assert "This concerns my father." in result["context"]
    assert "Your father qualified in 2024." in result["context"]
    assert "Qualified in 2024." in result["context"]
    assert "report@3" in result["context"]
    assert result["context_tokens"] == context_token_count(result["context"])
    request._context_max_tokens = result["context_tokens"] - 1
    assert SourceService([linked_fact()]).search(object(), request)["items"] == []


def test_insight_without_room_for_original_citations_is_omitted():
    rows = evidence()
    rows[1] = linked_fact()
    rows[0]["citations"] = rows[1]["citations"] + rows[2]["citations"]
    request = SearchRequest(query="When did my father qualify?", recall_level="fast")
    result = InsightService(rows).search(object(), request)
    assert "insight" in [row["unit_id"] for row in result["items"]]
    assert "Qualified in 2024." in result["context"]
    request._context_max_tokens = 60
    result = InsightService(rows).search(object(), request)
    assert result["items"] == []


def test_profile_preserves_only_verified_spans_and_document_location():
    import json

    from test_profile_inputs import ProfileConnection, load

    from oam.profiles.document import build_profile_document

    connection = ProfileConnection()
    connection.units[0]["content_text"] = "The user qualified in 2024."
    connection.units[1]["content_text"] = "The user is qualified."
    citations = linked_fact()["citations"]
    citations[0]["span"].update(quote="This concerns me.", subject_scope="self")
    citations[1]["span"].update(quote="You qualified in 2024.", subject_scope="self")
    connection.passages = [
        {
            "memory_id": "fact_1",
            **citation,
            "event_time": None,
            "normalized_text": "Do not include arbitrary surrounding text.",
            "locator": {},
        }
        for citation in citations
    ]
    result = load(connection)
    assert "surrounding text" not in json.dumps(result.prompt_inputs)
    for row in result.prompt_inputs:
        assert [p["text"] for p in row["source_passages"]] == [
            "This concerns me.",
            "You qualified in 2024.",
            "Qualified in 2024.",
        ]
    document = build_profile_document(
        '{"content":"The qualification was in 2024 [1].","support_ids":["fact_unit_1"]}',
        result.prompt_inputs,
        [],
        instruction=None,
        max_content_bytes=5000,
    )
    passage = document["references"][0]["passages"][-1]
    assert passage["support_kind"] == "resource"
    assert passage["passage_id"] == "p3" and passage["source_version"] == 3
    assert "Resource report@3" in document["content"]


def test_attribution_cannot_witness_a_neighboring_uncorroborated_reply():
    from oam.retrieval.local_context import local_evidence_ids

    backed = linked_fact()
    backed["citations"][0]["span"]["message_index"] = 0
    neighbor = {
        "unit_id": "other",
        "kind": "fact",
        "origin": "memory",
        "citations": [
            {
                "source_id": "turn",
                "source_version": 1,
                "span": {"message_index": 1, "role": "assistant"},
            }
        ],
    }
    assert local_evidence_ids(
        [backed, neighbor], [backed], {"fact"}, reply_fact_ids={"fact"}, reply_parent_keys=set()
    ) == {"fact"}


def test_second_observation_of_identical_claim_does_not_repeat_source_in_context():
    initial = linked_fact()
    echoed = linked_fact()
    echoed["unit_id"] = "echo"
    echoed["citations"][1]["source_id"] = "later"
    outcome = SourceService([initial, echoed]).search(object(), SearchRequest(query="qualified"))
    assert [row["unit_id"] for row in outcome["items"]] == ["fact"]
    assert outcome["context"].count("Qualified in 2024.") == 1
