import json

import pytest
from pydantic import ValidationError

from oam.contracts.profile import ProfileCreate, ProfileGenerateRequest, ProfileRefreshRequest
from oam.profiles.document import InvalidProfileDocument, build_profile_document
from oam.profiles.service import profile_identity

SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "minLength": 1},
                    "status": {"type": "string", "enum": ["open", "closed"]},
                    "count": {"type": "integer"},
                },
                "required": ["topic"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["items"],
}


def test_response_schema_requires_a_custom_instruction_and_changes_refresh_identity():
    assert (
        ProfileCreate(profile_id="work", instruction="List", response_schema=SCHEMA).response_schema
        == SCHEMA
    )
    assert (
        ProfileGenerateRequest(instruction="List", response_schema=SCHEMA).response_schema == SCHEMA
    )
    assert ProfileRefreshRequest(response_schema=SCHEMA).response_schema == SCHEMA
    with pytest.raises(ValidationError):
        ProfileCreate(profile_id="work", response_schema=SCHEMA)
    with pytest.raises(ValidationError):
        ProfileRefreshRequest(reset_instruction=True, response_schema=SCHEMA)
    args = (bytes(32), "List", 1024, "", "o200k_base", 512)
    assert profile_identity(*args) != profile_identity(*args, response_schema=SCHEMA)
    assert profile_identity(*args, response_schema=SCHEMA) == profile_identity(
        *args, response_schema=dict(reversed(SCHEMA.items()))
    )


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "array", "items": {"type": "string"}},
        {"type": "object", "required": "topic"},
        {"type": "object", "properties": {"x": {"type": "unknown"}}},
        {"type": "object", "properties": {"x": {"$ref": "https://example.org/remote"}}},
        {"type": "object", "properties": {"x": {"type": "string", "pattern": "x"}}},
        {"type": "object", "additionalProperties": {"$ref": "file:///unknown"}},
    ],
)
def test_invalid_or_unsupported_schemas_are_rejected_at_admission(schema):
    with pytest.raises(ValidationError, match="response_schema"):
        ProfileRefreshRequest(response_schema=schema)


def document(body, *, support="f"):
    return parse_document(json.dumps({"content": body, "support_ids": [support]}))


def parse_document(reply, schema=SCHEMA):
    return build_profile_document(
        reply,
        [
            {
                "id": "f",
                "kind": "fact",
                "source_passages": [{"source_id": "s", "source_version": 1, "passage_id": "p"}],
            }
        ],
        [],
        instruction="List",
        max_content_bytes=4096,
        append_exact_values=False,
        response_schema=schema,
    )


@pytest.mark.parametrize(
    "item,field",
    [
        ({}, "topic"),
        ({"topic": ""}, "topic"),
        ({"topic": "x", "count": "1"}, "count"),
        ({"topic": "x", "status": "private-wrong-value"}, "status"),
        ({"topic": "x", "extra": 1}, "additionalProperties"),
    ],
)
def test_invalid_nested_output_rejects_the_entire_document_without_exposing_values(item, field):
    with pytest.raises(InvalidProfileDocument, match=r"items\[1\]") as error:
        document({"items": [{"topic": "valid"}, item]})
    assert field in str(error.value)
    assert "private-wrong-value" not in str(error.value)


def test_structured_output_keeps_support_checks_and_allows_empty_arrays():
    assert json.loads(document({"items": []})["content"]) == {"items": []}
    with pytest.raises(InvalidProfileDocument, match="unsupported"):
        document({"items": [{"topic": "x"}]}, support="not-selected")
    with pytest.raises(InvalidProfileDocument):
        document('Here is the result: {"items":[]}')


def test_literal_unicode_escape_is_distinct_from_an_unstorable_null():
    literal = {"type": "object", "description": r"literal \u0000"}
    assert ProfileRefreshRequest(response_schema=literal).response_schema == literal
    with pytest.raises(ValidationError):
        ProfileRefreshRequest(response_schema={"type": "object", "properties": {"bad\0": {}}})
    with pytest.raises(ValidationError):
        ProfileRefreshRequest(response_schema={"type": "object", "description": "\ud800"})


@pytest.mark.parametrize(
    "reply",
    [
        '{"content":{"items":[{}],"items":[]},"support_ids":["f"]}',
        '{"content":{"items":[{}]},"content":{"items":[]},"support_ids":["f"]}',
    ],
)
def test_duplicate_keys_cannot_hide_noncompliant_items(reply):
    with pytest.raises(InvalidProfileDocument, match="duplicate"):
        parse_document(reply)


def test_structured_output_and_schema_agree_on_exponential_integers():
    request = ProfileRefreshRequest.model_validate_json(
        '{"response_schema":{"type":"object","properties":{"count":{"const":1e23}}}}'
    )
    reply = '{"content":{"count":1e23},"support_ids":["f"]}'
    result = parse_document(reply, schema=request.response_schema)
    assert json.loads(result["content"]) == {"count": 10**23}
    with pytest.raises(InvalidProfileDocument, match="count"):
        parse_document(reply.replace("1e23", "2e23"), schema=request.response_schema)
