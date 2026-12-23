"""Candidate-level checks for a mixed assistant response and a scoped document."""

import pytest

from oam.indexing.extraction import FactExtraction
from oam.models.runtime import Usage


def test_linked_reply_keeps_only_entailed_exact_spans():
    from oam.indexing.resource_facts import validate_findings

    statement = "The report is my father's."
    quote = "His HbA1c was 7.2%."
    original = "HbA1c 7.2%."
    record = {
        "source_id": "lab",
        "source_version": 5,
        "passage_id": "p",
        "parse_revision": 2,
        "page": 4,
        "text": original,
    }
    user = {"message_id": "u", "content": statement}
    candidate = {
        "text": "The user's father's HbA1c was 7.2%.",
        "quote": quote,
        "entailed": True,
        "resource_support": [{"passage_id": "p", "quote": original}],
    }
    rejected = [
        {"entailed": False},
        {"entailed": "yes"},
        {"quote": "not present"},
        {"resource_support": [{"passage_id": "p", "quote": "HbA1c 72 mg/L"}]},
        {"resource_support": [{"passage_id": "unoffered", "quote": original}]},
        {"resource_support": [{"passage_id": "p", "quote": original, "page": 8}]},
        {"resource_support": []},
    ]
    output = {
        "subjects": [
            {"source_id": "lab", "status": "explicit", "scope": "other", "quote": statement}
        ],
        "facts": [{**candidate, **bad} for bad in rejected] + [candidate],
    }
    result = validate_findings(output, user, quote, [record], {}, Usage())
    restored = FactExtraction.model_validate_json(result.model_dump_json())
    assert len(restored.diagnostics) == len(rejected)
    (fact,) = restored.facts
    assert fact.text == candidate["text"] and fact.subject_support.quote == statement
    assert fact.resource_support[0].page == 4
    assert fact.resource_support[0].quote == original


@pytest.mark.parametrize("status", ["conflict", "unknown", "prior", "explicit"])
def test_missing_or_unresolved_patient_blocks_claim(status):
    from oam.indexing.resource_facts import validate_findings

    passage = {
        "source_id": "report",
        "source_version": 1,
        "passage_id": "p",
        "parse_revision": 1,
        "text": "No diagnosis.",
    }
    output = {
        "subjects": [
            {
                "source_id": "report",
                "status": status,
                "scope": "other",
                "quote": "This is my father's report.",
            }
        ],
        "facts": [
            {
                "text": "The user's father has diabetes.",
                "quote": "Diagnosis confirmed.",
                "entailed": True,
                "resource_support": [{"passage_id": "p", "quote": "No diagnosis."}],
            }
        ],
    }
    checked = validate_findings(
        output,
        {"message_id": "1", "content": "My father sent this."},
        "Diagnosis confirmed.",
        [passage],
        {},
        Usage(),
    )
    assert not checked.facts and checked.diagnostics
