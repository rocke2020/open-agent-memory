import json
from copy import deepcopy
from unittest.mock import MagicMock, patch

import pytest

from oam.config import load_config
from oam.indexing.extraction import (
    REFERENCE_EXTRACTION_SYSTEM,
    model_input_tokens,
    pack_reference_facts,
)
from oam.indexing.references import freeze_extraction_references
from oam.paths import default_config_path
from oam.tokens import estimate_units, estimated_tokens


def test_reference_defaults_are_ten_facts_with_a_2048_token_target():
    config = load_config(default_config_path()).config
    assert config.extraction.reference_max_facts == 10
    assert config.extraction.reference_max_input_tokens == 2048


def test_offer_name_ids_only_for_owned_spelling_without_selecting_a_namesake():
    config = load_config(default_config_path()).config
    first = {"center": {"text": "张伟约在咖啡馆见 Ａｌｅｘ"}}
    second = {"center": {"text": "Li 送来红围巾。"}}
    names = [
        {"name_id": str(i), "name": n, "quote": "约见 " + n}
        for i, n in enumerate(("张伟", "张伟", "alex", "围巾", "Alex Li", "老王"))
    ]
    names.append({"name": "旧称"})
    refs = (
        {"id": "f", "text": "张伟和老王曾约见。", "entities": names},
        {"id": "g", "text": "另一条记录。", "entities": [names[5]]},
    )
    original = deepcopy(refs)
    group = {"passages": [first, second], "previous_context_only": "老王"}
    packed = pack_reference_facts(refs, group, config)
    assert packed[0]["entities"] == [*names[:4], names[-1]]
    assert packed[1] == {"id": "g", "text": "另一条记录。"}
    assert pack_reference_facts(refs, second, config)[0]["entities"] == [names[3], names[-1]]
    assert refs == original


def test_unfinished_reference_retry_restores_prompt_bytes_and_rechecks_names():
    store = MagicMock(key=("tenant", "user"), source={"source_id": "s", "source_version": 1})
    store.config = load_config(default_config_path()).config
    query = store.transaction.return_value.__enter__.return_value.execute.return_value
    day = "2026-02-13T00:00:00Z"
    event = dict(end=day, role="event", quote="Friday", start=day)
    query.fetchone.return_value = None
    query.fetchall.return_value = [("f", "Lee came Friday.", "user", None, [event])]
    names = {"f": [dict(name="Lee", quote="Lee came", name_id="n")]}

    def select():
        return freeze_extraction_references(
            store, "passage", None, {"text": "Lee left."}, vectors=()
        )

    with (
        patch("oam.indexing.references.eligible_entity_name_candidates", return_value=[]),
        patch("oam.indexing.references.merge_reference_ids", return_value=["f"]),
        patch(
            "oam.indexing.entities.EntityRepository.reference_entities", return_value=names
        ) as lookup,
    ):
        original = select()
        frozen = ({"references": json.loads(json.dumps(original, sort_keys=True))},)
        query.fetchone.side_effect = [frozen, None, frozen, None]
        query.fetchall.return_value = [("f",)]
        assert json.dumps(select()) == json.dumps(original)
        lookup.return_value = {}
        assert select() == [{k: v for k, v in original[0].items() if k != "entities"}]


def test_reference_texts_scale_proportionally_and_keep_semantic_boundaries():
    config = load_config(default_config_path()).config
    config = config.model_copy(
        update={
            "extraction": config.extraction.model_copy(
                update={"reference_max_facts": 10, "reference_max_input_tokens": 2048}
            )
        }
    )
    long_text = ("L" * 398 + ". ") * 10
    short_text = ("S" * 158 + ". ") * 2 + "S" * 78 + ". "
    references = tuple(
        {"id": f"memory-{index}", "text": text}
        for index, text in enumerate([long_text] * 5 + [short_text] * 5)
    )
    original = deepcopy(references)
    envelope = {"center": {"text": "New evidence stays whole."}}
    packed = pack_reference_facts(references, envelope, config)
    assert len(packed) == 10
    assert [item["id"] for item in packed] == [item["id"] for item in references]
    lengths = [estimated_tokens(estimate_units(item["text"])) for item in packed]
    assert all(390 <= value <= 410 for value in lengths[:5])
    assert all(30 <= value <= 50 for value in lengths[5:])
    assert all(item["text"].endswith(".") and item["text_truncated"] for item in packed)
    assert all(
        old["text"].startswith(new["text"]) for old, new in zip(references, packed, strict=True)
    )
    assert estimated_tokens(estimate_units(json.dumps(packed, ensure_ascii=False))) > 2048
    assert references == original
    assert envelope["center"]["text"] == "New evidence stays whole."


@pytest.mark.parametrize(
    ("text", "ending"),
    [
        ("Value 3.14 and count 1,000 are recorded, " + "further detail " * 100 + ".", ","),
        ("工作计划需要保留完整分句，" + "后续细节" * 100 + "。", "，"),
    ],
)
def test_reference_previews_use_clause_boundaries_without_splitting_numbers(text, ending):
    config = load_config(default_config_path()).config
    config = config.model_copy(
        update={
            "extraction": config.extraction.model_copy(update={"reference_max_input_tokens": 20})
        }
    )
    packed = pack_reference_facts(({"id": "old", "text": text},), {}, config)
    assert len(packed) == 1 and packed[0]["text"].endswith(ending)
    assert text.startswith(packed[0]["text"]) and packed[0]["text_truncated"]
    if text.isascii():
        assert "3.14" in packed[0]["text"] and "1,000" in packed[0]["text"]


def test_indivisible_reference_stays_whole_when_the_full_prompt_fits():
    config = load_config(default_config_path()).config
    config = config.model_copy(
        update={
            "extraction": config.extraction.model_copy(update={"reference_max_input_tokens": 20})
        }
    )
    reference = {"id": "old", "text": "Unbroken" * 200}
    packed = pack_reference_facts((reference,), {}, config)
    assert packed == [reference]


@pytest.mark.parametrize(
    "first_unit",
    [
        "The endpoint is https://example.test/path?token=abc and uses TLS.",
        "Dr. Smith moved to Lisbon,",
        "J. R. Smith moved to Lisbon,",
        "The user joined the U.S. office,",
    ],
)
def test_reference_boundaries_preserve_urls_abbreviations_and_initials(first_unit):
    config = load_config(default_config_path()).config
    config = config.model_copy(
        update={
            "extraction": config.extraction.model_copy(update={"reference_max_input_tokens": 8})
        }
    )
    reference = {"id": "old", "text": first_unit + " Subsequent detail, " * 100}
    packed = pack_reference_facts((reference,), {}, config)
    assert len(packed) == 1 and packed[0]["text"] == first_unit


def test_complete_input_limit_keeps_new_evidence_and_drops_whole_reference_records():
    config = load_config(default_config_path()).config
    reference = {"id": "first", "text": "A previous claim. " * 20}
    envelope = {"center": {"text": "New eligible evidence. " * 100}}
    budget = model_input_tokens(
        REFERENCE_EXTRACTION_SYSTEM, {**envelope, "reference_facts": [reference]}
    )
    config = config.model_copy(
        update={"extraction": config.extraction.model_copy(update={"max_input_tokens": budget})}
    )
    references = (reference, {**reference, "id": "second"})
    packed = pack_reference_facts(references, envelope, config)
    assert packed == [reference]
    assert (
        model_input_tokens(REFERENCE_EXTRACTION_SYSTEM, {**envelope, "reference_facts": packed})
        <= budget
    )
    assert envelope["center"]["text"] == "New eligible evidence. " * 100


def test_only_packed_competing_names_share_one_label_per_owner():
    config = load_config(default_config_path()).config
    coach = {"name_id": "coach", "name": "Alex", "quote": "Alex"}
    chef = {"name_id": "chef", "name": "ＡＬＥＸ", "quote": "ＡＬＥＸ"}
    alias = {"name_id": "alias", "name": "Lex", "quote": "Lex"}
    refs = (
        {
            "id": "new",
            "text": "Alex called",
            "role": "user",
            "mentioned_at": "2026-05-01",
            "entities": [coach, alias],
        },
        {"id": "other", "text": "ＡＬＥＸ cooks", "role": "user", "entities": [chef]},
        {
            "id": "intro",
            "text": "Alex teaches swimming",
            "role": "user",
            "mentioned_at": "2026-01-01",
            "entities": [coach, alias],
        },
    )
    original = deepcopy(refs)
    envelope = {"center": {"text": "Alex, also known as Lex"}}
    packed = pack_reference_facts(refs, envelope, config)
    assert packed == [{**refs[0], "entities": [alias]}, refs[1], refs[2]]
    limited = config.model_copy(
        update={"extraction": config.extraction.model_copy(update={"reference_max_facts": 2})}
    )
    # Prefer the identifying introduction over recent activity when only two fit.
    assert pack_reference_facts(refs, envelope, limited) == list(refs[1:])
    assert pack_reference_facts(refs[::2], envelope, config) == list(refs[::2])
    assert refs == original


@pytest.mark.parametrize("budget", ["count", "tokens", "model", "cannot-fit"])
def test_keep_complete_namesake_evidence_before_surplus_activity(budget):
    config = load_config(default_config_path()).config
    envelope = {"center": {"text": "Morgan spoke to Lee."}}
    activity = {
        "id": "activity",
        "text": "They were in a meeting together. " * 120,
        "entities": [dict(name="Lee", name_id="lee", quote="Lee")],
    }
    anchors = [
        dict(
            id="one",
            text="Morgan arrived. Morgan is my cousin, not the pianist.",
            entities=[dict(name="Morgan", name_id="family", quote="Morgan")],
        ),
        dict(
            id="two",
            text="Morgan is a pianist in the trio.",
            entities=[dict(name="Morgan", name_id="music", quote="Morgan")],
        ),
    ]
    refs = (activity, *anchors)
    limit = model_input_tokens(
        REFERENCE_EXTRACTION_SYSTEM, {**envelope, "reference_facts": anchors}
    )
    setting = {
        "count": {"reference_max_facts": 2},
        "tokens": {"reference_max_input_tokens": 145},
        "model": {"max_input_tokens": limit},
        "cannot-fit": {"max_input_tokens": limit - 5},
    }[budget]
    config = config.model_copy(update={"extraction": config.extraction.model_copy(update=setting)})
    packed = pack_reference_facts(refs, envelope, config)
    labelled = [r for r in packed if any(n["name"] == "Morgan" for n in r.get("entities", ()))]
    assert labelled == ([] if budget == "cannot-fit" else anchors)
    assert (
        model_input_tokens(REFERENCE_EXTRACTION_SYSTEM, {**envelope, "reference_facts": packed})
        <= config.extraction.max_input_tokens
    )


@pytest.mark.parametrize("grouped", [False, True])
def test_optional_context_never_displaces_complete_namesake_pair(grouped):
    config = load_config(default_config_path()).config
    owner = {"center": {"text": "Sid brought a book."}}
    envelope = {"passages": [owner]} if grouped else owner.copy()
    envelope["previous_context_only"] = ""
    refs = [
        dict(
            id="aa", text="Sid writes.", entities=[dict(name="Sid", quote="Sid", name_id="author")]
        ),
        dict(
            id="bb", text="Sid drives.", entities=[dict(name="Sid", quote="Sid", name_id="driver")]
        ),
    ]
    limit = model_input_tokens(REFERENCE_EXTRACTION_SYSTEM, {**envelope, "reference_facts": refs})
    config = config.model_copy(
        update={"extraction": config.extraction.model_copy(update={"max_input_tokens": limit})}
    )
    envelope["previous_context_only"] = "The weather was sunny. " * 5
    packed = pack_reference_facts(tuple(refs), envelope, config)
    assert packed == refs and envelope["previous_context_only"] == ""
    assert (envelope["passages"][0] if grouped else envelope)["center"] == {
        "text": "Sid brought a book."
    }
    assert (
        model_input_tokens(REFERENCE_EXTRACTION_SYSTEM, {**envelope, "reference_facts": packed})
        <= limit
    )
