"""Declarations must survive primary extraction on their own source evidence."""

import json
from datetime import UTC, datetime

import pytest

from oam.config import load_config
from oam.indexing.chunker import TextChunk
from oam.indexing.extraction import extract_facts
from oam.indexing.grouping import ExtractionPassage, extract_group
from oam.models.runtime import ModelResult, Usage
from oam.paths import default_config_path

SOURCE = "I am Miranda. I live in Lima. Please call me Pip."
CONFIG = load_config(default_config_path()).config
KNOWN = dict(id="r", text="I use Pip.", entities=[dict(name="Pip", name_id="n")])


def declaration(source=SOURCE, first="Miranda", second="Pip", *, known=False):
    if known:
        first, second = second, first
    mentions = [dict(name=n, quote=n, decision="new", object="who") for n in (first, second)]
    if known:
        mentions[0].update(decision="same", reference_id="r", reference_name_id="n")
    return dict(
        text=source,
        quote=source,
        entity_mentions=mentions,
        entity_aliases=[dict(canonical_name=first, alias=second, object="who", quote=source)],
    )


def primary(
    rows, *, source=SOURCE, grouped=False, role="user", references=(), config=CONFIG, complete=True
):
    calls = []

    class Once:
        def generate(self, task, **kwargs):
            calls.append(kwargs)
            assert task == "extraction" and len(calls) == 1
            facts = [dict(f, passage_id="p0") for f in rows] if grouped else rows
            return ModelResult(
                content=json.dumps(dict(outcome="facts", facts=facts)), usage=Usage(total_tokens=22)
            )

    chunk = TextChunk(source, 0, len(source), "", 24)
    args = dict(config=config, timeout_seconds=2, references=references)
    if grouped:
        passage = ExtractionPassage(
            "source", chunk, role, datetime(2026, 2, 4, tzinfo=UTC), 0, complete_message=complete
        )
        result = extract_group(Once(), passages=(passage,), **args)
    else:
        result = extract_facts(
            Once(), chunk=chunk, message_role=role, complete_message=complete, **args
        )
    assert len(calls) == 1 and result.usage.total_tokens == 22
    return result


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("known", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_primary_declaration_establishes_the_anchor_first(grouped, known, reverse):
    row = declaration(known=known)
    if reverse:
        row["entity_mentions"].reverse()
    result = primary(
        [row, dict(text="I live in Lima.", quote="I live in Lima.")],
        grouped=grouped,
        references=(KNOWN,) if known else (),
    )
    assert result.outcome == "facts" and not result.entity_omissions
    anchor, other = result.facts[0].entity_mentions
    assert (anchor.name, other.name) == (("Pip", "Miranda") if known else ("Miranda", "Pip"))
    assert result.facts[0].entity_aliases[0].quote == SOURCE
    assert result.facts[1].quote == "I live in Lima."


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize(
    "case",
    [
        "assistant",
        "script",
        "short",
        "clip-start",
        "clip-end",
        "not-list",
        "missing",
        "wrong-occurrence",
        "two-owners",
    ],
)
def test_unsupported_alias_keeps_anchor_and_independent_claim(grouped, case):
    source = {
        "script": f"Script: “{SOURCE}”",
        "clip-start": "In rehearsal, " + SOURCE,
        "clip-end": SOURCE[:-1] + " for the rehearsal.",
    }.get(case, SOURCE)
    row = declaration(source, known=True)
    alias = row["entity_aliases"][0]
    if case == "short":
        alias["quote"] = "I am Miranda."
    elif case.startswith("clip"):
        alias["quote"] = SOURCE.rstrip(".")
    elif case == "not-list":
        row["entity_aliases"] = alias
    elif case == "missing":
        del alias["alias"]
    elif case == "wrong-occurrence":
        alias["alias_occurrence"] = 2
    elif case == "two-owners":
        row["entity_mentions"].append(
            dict(name="Miranda", quote="Miranda", object="other", decision="new")
        )
    row["entity_mentions"].reverse()
    result = primary(
        [row, dict(text="I live in Lima.", quote="I live in Lima.")],
        source=source,
        role="assistant" if case == "assistant" else "user",
        grouped=grouped,
        references=(KNOWN,),
    )
    assert result.outcome == "facts" and not result.diagnostics
    assert [f.quote for f in result.facts] == [source, "I live in Lima."]
    assert not result.facts[0].entity_aliases
    assert [m.name for m in result.facts[0].entity_mentions if m.object == "who"] == ["Pip"]
    assert [(d.field, d.code) for d in result.entity_omissions] == [
        ("entity_aliases", "invalid_alias")
    ]


def test_separately_quoted_names_can_have_several_explicit_spellings():
    source = "My name is “Miranda”. Call me “Pip” or “Sun”."
    row = declaration(source)
    row["entity_mentions"].append(dict(name="Sun", quote="Sun", object="who", decision="new"))
    row["entity_aliases"].append(dict(row["entity_aliases"][0], alias="Sun"))
    result = primary([row], source=source)
    assert {a.alias for a in result.facts[0].entity_aliases} == {"Pip", "Sun"}


def test_unoffered_reference_remains_an_extraction_error():
    result = primary([declaration(known=True)])
    assert result.outcome == "partial"
    assert any(d.code == "invalid_entity_mention" for d in result.diagnostics)
    assert not result.facts[0].entity_aliases


def test_prompt_keeps_the_alias_pair_on_one_fact_and_handle():
    from oam.indexing.extraction import EXTRACTION_SYSTEM, REFERENCE_EXTRACTION_SYSTEM

    for prompt in (EXTRACTION_SYSTEM, REFERENCE_EXTRACTION_SYSTEM):
        assert "both mentions on one fact and handle" in prompt


def test_whole_short_spelling_is_unique_even_if_it_also_starts_a_longer_word():
    source = "My name is Joseph. Call me Jo."
    result = primary([declaration(source, "Joseph", "Jo")], source=source)
    assert result.outcome == "facts" and result.facts[0].entity_aliases
    short = result.facts[0].entity_mentions[1]
    assert short.span == (source.rindex("Jo"), source.rindex("Jo") + 2)
    assert short.quote == source
    repeated = source + " Jo is my nickname."
    result = primary([declaration(repeated, "Joseph", "Jo")], source=repeated)
    assert result.outcome == "partial" and not result.facts[0].entity_aliases


@pytest.mark.parametrize("grouped", [False, True])
def test_separately_cited_qualifier_cannot_make_a_short_declaration_permanent(grouped):
    intro = "Our studio is Bright, also called Brio"
    condition = "only on weekends"
    result = primary(
        [declaration(intro, "Bright", "Brio"), dict(text="Weekend use only.", quote=condition)],
        source=f"{intro}, {condition}.",
        grouped=grouped,
    )
    assert not result.facts[0].entity_aliases
    assert result.outcome == "facts" and result.entity_omissions[0].code == "invalid_alias"
    assert result.facts[1].quote == condition


@pytest.mark.parametrize("pair", ["‘’", "''"])
def test_a_single_quoted_example_can_touch_surrounding_text(pair):
    source = f"剧本中的{pair[0]}Miranda aka Pip{pair[1]}只是示例。"
    result = primary([declaration(source)], source=source)
    assert not result.facts[0].entity_aliases
    assert result.outcome == "facts" and result.entity_omissions[0].code == "invalid_alias"


@pytest.mark.parametrize("bad", ["wrong-owner", "scalar", "unbound-anchor"])
def test_rejected_declaration_keeps_new_name_before_an_unbound_spelling(bad):
    source = "Miranda aka Pip."
    row = declaration(source)
    row["entity_mentions"][1]["decision"] = "same"
    row["entity_mentions"].reverse()
    if bad == "wrong-owner":
        row["entity_aliases"][0]["object"] = "other"
    elif bad == "scalar":
        row["entity_aliases"] = "Pip"
    else:
        row["entity_aliases"][0].update(canonical_name="Pip", alias="Miranda")
    result = primary([row], source=source)
    assert result.outcome == "facts" and result.entity_omissions[0].code == "invalid_alias"
    assert not result.facts[0].entity_aliases
    assert [m.name for m in result.facts[0].entity_mentions] == ["Miranda"]


def test_bad_alias_cannot_mask_an_unresolved_mention_on_another_object():
    source = "Miranda aka Pip greeted Nina."
    row = declaration(source)
    row["entity_aliases"][0]["quote"] = "Miranda"
    row["entity_mentions"].append(dict(name="Nina", quote="Nina", object="guest", decision="same"))
    result = primary([row], source=source)
    assert not result.facts[0].entity_aliases
    assert [(m.name, m.decision) for m in result.facts[0].entity_mentions] == [
        ("Miranda", "new"),
        ("Nina", "same"),
    ]


def test_invalid_declaration_preserves_a_previous_alias_on_another_object():
    intro = declaration("Miranda aka Pip.")
    other = declaration("Pip greeted Joseph aka Joe.", "Joseph", "Joe")
    for entry in other["entity_mentions"] + other["entity_aliases"]:
        entry["object"] = "other"
    other["entity_mentions"].append(dict(name="Pip", quote="Pip", object="who", decision="same"))
    other["entity_aliases"][0]["quote"] = "Joseph"
    result = primary([intro, other], source=f"{intro['quote']} {other['quote']}")
    assert result.facts[0].entity_aliases[0].alias == "Pip"
    assert not result.facts[1].entity_aliases
    assert [m.name for m in result.facts[1].entity_mentions] == ["Joseph", "Pip"]


def test_declaration_can_include_a_separately_cited_address():
    intro = "Our studio is Bright, also called Brio"
    address = "its address is in Quito"
    source = f"{intro}, {address}."
    result = primary(
        [declaration(source, "Bright", "Brio"), dict(text=address, quote=address)], source=source
    )
    assert result.facts[0].entity_aliases[0].quote == source
    assert result.facts[1].quote == address
    temporary = primary(
        [declaration(intro, "Bright", "Brio")], source=intro + ", only on weekends."
    )
    assert not temporary.facts[0].entity_aliases
    assert temporary.outcome == "facts"


def paired_declarations(first, second, separator, ending):
    left, right = declaration(*first), declaration(*second)
    for item in right["entity_mentions"] + right["entity_aliases"]:
        item["object"] = "other"
    source = first[0] + separator + second[0] + ending
    return dict(
        text=source,
        quote=source,
        entity_mentions=left["entity_mentions"] + right["entity_mentions"],
        entity_aliases=right["entity_aliases"] + left["entity_aliases"],
    )


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize(
    "first,second,separator,ending",
    [
        (("我家白猫叫雪球", "白猫", "雪球"), ("黑猫叫芝麻", "黑猫", "芝麻"), "，", "。"),
        (
            ("Our studio is Bright aka Brio", "Bright", "Brio"),
            ("our band is Tide aka Wave", "Tide", "Wave"),
            ", ",
            ".",
        ),
    ],
)
def test_distinct_alias_declarations_can_cover_one_sentence(
    first, second, separator, ending, grouped
):
    row = paired_declarations(first, second, separator, ending)
    result = primary([row], source="Today. " + row["quote"] + " Done.", grouped=grouped)
    assert result.outcome == "facts" and not result.entity_omissions
    assert {
        (a.object, a.canonical_name, a.alias, a.quote) for a in result.facts[0].entity_aliases
    } == {
        ("who", first[1], first[2], first[0]),
        ("other", second[1], second[2], second[0]),
    }


@pytest.mark.parametrize("case", ["prefix", "gap", "suffix", "wrong-owner", "bad-mention"])
def test_two_partial_declarations_cannot_hide_a_qualifier_or_supply_missing_proof(case):
    row = paired_declarations(
        ("Miranda aka Pip", "Miranda", "Pip"),
        ("Joseph aka Joe", "Joseph", "Joe"),
        ", only during rehearsal, " if case == "gap" else ", ",
        ".",
    )
    source = row["quote"]
    if case == "prefix":
        source = "In the play, " + source
    elif case == "suffix":
        source = source[:-1] + ", only in the play."
        row["quote"] = source
    elif case == "wrong-owner":
        row["entity_aliases"][0]["object"] = "who"
    elif case == "bad-mention":
        row["entity_aliases"][0]["alias_occurrence"] = 2
    result = primary([row], source=source)
    assert result.outcome == "facts" and not result.facts[0].entity_aliases
    assert [d.code for d in result.entity_omissions] == ["invalid_alias", "invalid_alias"]


@pytest.mark.parametrize("grouped", [False, True])
def test_partial_user_message_cannot_establish_alias(grouped):
    result = primary([declaration()], grouped=grouped, complete=False)
    assert not result.facts[0].entity_aliases
    assert [m.name for m in result.facts[0].entity_mentions] == ["Miranda"]
    assert result.entity_omissions[0].code == "invalid_alias"


def test_shared_handle_never_creates_a_declaration_without_proof():
    row = declaration()
    del row["entity_aliases"]
    result = primary([row])
    assert not result.facts[0].entity_aliases
    assert [m.name for m in result.facts[0].entity_mentions] == ["Miranda", "Pip"]


def test_chain_does_not_attach_a_third_name_to_the_first():
    source = "I am Miranda. I use Pip. Pip is also called Sunny."
    row = declaration(source)
    row["entity_mentions"][1].update(quote=source)
    row["entity_mentions"].append(dict(name="Sunny", quote="Sunny", object="who", decision="new"))
    row["entity_aliases"].append(
        dict(object="who", canonical_name="Pip", alias="Sunny", quote=source)
    )
    result = primary([row], source=source)
    assert [a.alias for a in result.facts[0].entity_aliases] == ["Pip"]
    assert [m.name for m in result.facts[0].entity_mentions] == ["Miranda", "Pip"]
    assert result.entity_omissions[0].code == "invalid_alias"


def test_clipped_declaration_on_a_later_fact_cannot_leave_a_dependent_tag():
    intro, reply = "I am Miranda.", "Please call me Pip."
    row = declaration(reply)
    first = row["entity_mentions"].pop(0)
    row["entity_mentions"][0]["decision"] = "same"
    result = primary([dict(text=intro, quote=intro, entity_mentions=[first]), row])
    assert [f.quote for f in result.facts] == [intro, reply]
    assert [m.name for m in result.facts[0].entity_mentions] == ["Miranda"]
    assert result.facts[1].entity_mentions == ()
    assert result.outcome == "facts" and result.entity_omissions[0].code == "invalid_alias"


@pytest.mark.parametrize("known", [False, True])
def test_local_same_for_an_unclaimed_spelling_requires_a_proven_declaration(known):
    row = declaration(known=known)
    row["entity_mentions"][1]["decision"] = "same"
    result = primary([row], references=(KNOWN,) if known else ())
    assert result.outcome == "facts"
    assert len(result.facts[0].entity_aliases) == 1
    assert not result.entity_omissions
    row["entity_mentions"][0]["decision"] = "same"
    row["entity_mentions"][0].pop("reference_id", None)
    row["entity_mentions"][0].pop("reference_name_id", None)
    unsupported = primary([row])
    assert not unsupported.facts[0].entity_aliases


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("full_quote", [False, True])
def test_fresh_han_declarations_survive_a_token_crossing_the_name_boundary(grouped, full_quote):
    from oam.indexing.extraction import validate_passage_support

    row = paired_declarations(
        ("花狗叫麦芽", "麦芽", "花狗"), ("黄狗叫豆皮", "豆皮", "黄狗"), "，", "。"
    )
    text = row["quote"]
    if full_quote:
        for item in row["entity_aliases"]:
            item["quote"] = text
    row["quote"] = "我给两只小狗取好名字了。" + text
    source = "接着说。" + row["quote"] + "周末去打疫苗。"
    result = primary([row], source=source, grouped=grouped)
    assert result.outcome == "facts" and not result.entity_omissions
    assert {(a.canonical_name, a.alias) for a in result.facts[0].entity_aliases} == {
        ("麦芽", "花狗"),
        ("豆皮", "黄狗"),
    }
    mentions = result.facts[0].entity_mentions
    assert len(mentions) == 4
    for m in mentions:
        assert source[slice(*m.span)] == m.name
    owner = "source" if grouped else None
    replay = validate_passage_support(result, {owner: TextChunk(source, 0, len(source), "", 40)})
    assert replay == result


@pytest.mark.parametrize("reverse", [False, True])
def test_independent_han_declaration_works_with_either_anchor(reverse):
    source = "红船名曙光。"
    names = ("红船", "曙光")
    row = declaration(source, *(names[::-1] if reverse else names))
    result = primary([row], source=source)
    assert result.outcome == "facts" and len(result.facts[0].entity_aliases) == 1
    assert {m.name: m.span for m in result.facts[0].entity_mentions} == {
        "红船": (0, 2),
        "曙光": (3, 5),
    }


@pytest.mark.parametrize(
    "risk",
    [
        "assistant",
        "partial",
        "occurrence",
        "wrong-owner",
        "unrelated",
        "prefix",
        "suffix",
        "observed",
        "offered",
        "sibling",
        "repeated",
        "one-char",
        "clipped",
        "dialogue",
        "conflict",
    ],
)
def test_han_declaration_never_licenses_a_fragment_without_support(risk):
    source = "红船名曙光。"
    left, right = "红船", "曙光"
    if risk == "prefix":
        source = "假设" + source
    elif risk == "suffix":
        source = source[:-1] + "仅限剧中。"
    elif risk == "repeated":
        source = "红船来了。" + source
    elif risk == "one-char":
        source, left = "船名曙光。", "船"
    elif risk == "clipped":
        source, left, right = "张三丰小张。", "张三", "小张"
    elif risk == "dialogue":
        source = "“红船名曙光。”"
    row = declaration("红船名曙光。" if risk == "repeated" else source, left, right)
    refs = ()
    if risk == "observed":
        row["entities"] = ["红船名"]
    elif risk == "offered":
        refs = (dict(id="r", text="红船名", entities=[dict(name="红船名", name_id="n")]),)
    elif risk == "sibling":
        row["entity_mentions"].append(
            dict(name="红船名", quote="红船名", object="x", decision="new")
        )
    elif risk == "occurrence":
        row["entity_aliases"][0]["canonical_occurrence"] = 2
    elif risk == "conflict":
        row["entity_mentions"].append(dict(row["entity_mentions"][0], object="x"))
    elif risk == "wrong-owner":
        row["entity_mentions"][0]["object"] = "other"
    elif risk == "unrelated":
        row.pop("entity_aliases")
    result = primary(
        [row],
        source=source,
        role="assistant" if risk == "assistant" else "user",
        complete=risk != "partial",
        references=refs,
    )
    assert not result.facts[0].entity_aliases
    assert left not in {m.name for m in result.facts[0].entity_mentions}


def test_incomplete_parallel_declarations_cannot_rescue_a_han_fragment():
    row = paired_declarations(
        ("红船名曙光", "红船", "曙光"), ("白船名晨星", "白船", "晨星"), "，", "。"
    )
    row["entity_aliases"][0]["object"] = "wrong"
    fact = primary([row], source=row["quote"]).facts[0]
    assert not fact.entity_aliases and "红船" not in {m.name for m in fact.entity_mentions}


def test_duplicate_declaration_with_and_without_punctuation_restores_one_mention():
    row = declaration("红船名曙光。", "红船", "曙光")
    row["entity_aliases"].append(dict(row["entity_aliases"][0], quote="红船名曙光"))
    result = primary([row], source=row["quote"])
    assert result.outcome == "facts"
    assert [m.name for m in result.facts[0].entity_mentions] == ["红船", "曙光"]


@pytest.mark.parametrize("label", ["红船", "红船名", "名曙光", "船名曙光", "船名"])
@pytest.mark.parametrize("extra_fact", [False, True])
def test_other_owner_or_longer_spelling_vetoes_han_fallback(label, extra_fact):
    row = declaration("红船名曙光。", "红船", "曙光")
    other = dict(name=label, quote=label, object="other", decision="unresolved")
    rows = [row]
    if extra_fact:
        rows.append(dict(text=row["text"], quote=row["quote"], entity_mentions=[other]))
    else:
        row["entity_mentions"].append(other)
    result = primary(rows, source=row["quote"])
    assert not result.facts[0].entity_aliases
    assert "红船" not in {m.name for m in result.facts[0].entity_mentions}
