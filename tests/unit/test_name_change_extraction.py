"""Directional declarations retain evidence without licensing implicit aliases."""

import pytest

from oam.config import load_config
from oam.indexing.chunker import TextChunk
from oam.indexing.extraction import (
    ExtractionInputTooLongError,
    retry_split_extractions,
    validate_fact_output,
)
from oam.models.runtime import Usage
from oam.paths import default_config_path


def declaration(source, old, new, kind):
    return dict(
        text=source,
        quote=source,
        name_change=dict(kind=kind, old=old, new=new, object="a", quote=source),
        entity_mentions=[
            dict(
                name=old,
                quote=old,
                object="a",
                decision="same",
                reference_id="r",
                reference_name_id="n",
            ),
            dict(name=new, quote=new, object="a", decision="new"),
        ],
    )


def extract(record, *, role="user", complete=True, offered=(), source=None, truncated=False):
    source = source or record["quote"]
    reference = dict(
        id="r",
        role=role,
        text_truncated=truncated,
        entities=[dict(name=record["entity_mentions"][0]["name"], name_id="n"), *offered],
    )
    return validate_fact_output(
        dict(outcome="facts", facts=[record]),
        Usage(coverage="unavailable"),
        load_config(default_config_path()).config,
        {None: TextChunk(source, 0, len(source), "", 20)},
        {"r"},
        reference_facts=[reference],
        alias_sources={None} if complete else set(),
        require_entity_mentions=True,
    )


def test_corrects_one_name_with_a_second_offered_descriptor():
    record = declaration(
        "那个叫阿葵的小姑娘，这是我之前记错了，她其实叫小雨", "阿葵", "小雨", "correction"
    )
    record["entity_mentions"].insert(
        1,
        dict(
            name="小姑娘",
            quote="小姑娘",
            object="a",
            decision="same",
            reference_id="r",
            reference_name_id="girl",
        ),
    )
    result = extract(record, offered=[dict(name="小姑娘", name_id="girl")])
    assert result.outcome == "facts"
    (fact,) = result.facts
    assert fact.model_dump()["name_change"] == record["name_change"]
    assert [m.name for m in fact.entity_mentions] == ["阿葵", "小雨"]
    assert not fact.entity_aliases


def test_short_user_preview_with_intact_name_binding_can_reach_publisher():
    item = declaration("I was wrong about Jo, her name is Kay.", "Jo", "Kay", "correction")
    fact = extract(item, truncated=True).facts[0]
    assert fact.name_change is not None
    assert fact.entity_mentions[0].reference_name_id == "n"


def test_recovers_only_unambiguous_handle_and_quote_across_split():
    record = declaration("Juno was renamed Nova.", "Juno", "Nova", "rename")
    record["entity_mentions"][1]["decision"] = "same"
    del record["name_change"]["object"], record["name_change"]["quote"]
    result = extract(record)
    split = retry_split_extractions(
        (lambda: result, lambda: result), ExtractionInputTooLongError("split")
    )
    assert [f.output_index for f in split.facts] == [0, 1]
    for index, fact in enumerate(split.facts):
        assert fact.name_change.kind == "rename"
        assert fact.name_change.quote == record["quote"]
        assert fact.name_change.object == f"split-{index}:a"
        assert all(m.object == fact.name_change.object for m in fact.entity_mentions)


@pytest.mark.parametrize(
    "case",
    [
        "assistant",
        "split",
        "clipped",
        "uncertain",
        "different",
        "collision",
        "missing_id",
        "local",
        "conflicting_alias",
        "malformed",
    ],
)
def test_invalid_change_keeps_fact_and_other_people(case):
    record = declaration(
        "I misnamed Juno, actually Nova, when I spoke to Ben.", "Juno", "Nova", "correction"
    )
    old, new = record["entity_mentions"]
    record["entity_mentions"].append(dict(name="Ben", quote="Ben", object="b", decision="new"))
    options = {}
    if case == "assistant":
        options["role"] = "assistant"
    elif case == "split":
        options["complete"] = False
    elif case == "clipped":
        options["source"] = "I doubt that " + record["quote"]
    elif case == "uncertain":
        record["name_change"]["kind"] = "maybe"
    elif case == "different":
        new["object"] = "c"
    elif case == "collision":
        options["offered"] = [dict(name="Nova", name_id="other")]
    elif case == "missing_id":
        del old["reference_name_id"]
    elif case == "local":
        del old["reference_id"], old["reference_name_id"]
    elif case == "conflicting_alias":
        record["entity_aliases"] = [
            dict(canonical_name="Juno", alias="Nova", quote=record["quote"], object="a")
        ]
    else:
        record["name_change"] = ["Juno", "Nova"]
    result = extract(record, **options)
    (fact,) = result.facts
    assert fact.text == record["text"]
    assert "name_change" not in fact.model_dump()
    assert not fact.entity_aliases
    assert [m.name for m in fact.entity_mentions] == ["Ben"]
    assert any(d.code == "invalid_name_change" for d in result.entity_omissions)


def test_rejected_change_cannot_retain_legacy_name_or_reference_without_a_mention():
    record = declaration("I misnamed Juno, actually Nova.", "Juno", "Nova", "correction")
    record["entity_mentions"].pop()
    record["entities"] = ["Juno", "Nova"]
    record["entity_references"] = [dict(name="Nova", quote="Nova", reference_id="r")]
    (fact,) = extract(record).facts
    assert fact.text == record["text"]
    assert not fact.entities
    assert not fact.entity_references
    assert not fact.entity_mentions
    assert fact.name_change is None


@pytest.mark.parametrize("source", ["Maybe Juno was renamed Nova?", "Juno 改名 Nova 了？"])
def test_question_is_not_a_name_change_even_with_valid_enum(source):
    record = declaration(source, "Juno", "Nova", "rename")
    result = extract(record)
    assert result.facts[0].text == source
    assert result.facts[0].name_change is None
    assert not result.facts[0].entity_mentions
