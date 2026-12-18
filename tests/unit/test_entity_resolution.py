"""Identity decisions preserve source names and locate namesakes precisely."""

import pytest

from oam.config import load_config
from oam.indexing.chunker import TextChunk
from oam.indexing.extraction import validate_fact_output
from oam.models.runtime import Usage
from oam.paths import default_config_path


def extract(source, mentions, references=()):
    return validate_fact_output(
        {
            "outcome": "facts",
            "facts": [{"text": source, "quote": source, "entity_mentions": mentions}],
        },
        Usage(coverage="unavailable"),
        load_config(default_config_path()).config,
        {None: TextChunk(source, 0, len(source), "", 20)},
        {ref["id"] for ref in references},
        reference_facts=references,
    )


@pytest.mark.parametrize(
    "source, name, risk",
    [
        ("连长风也来了。", "长风", None),
        ("问明月也来了。", "明月", None),
        ("花生米也来了。", "生米", "inside"),
        ("南京市长江大桥", "市长", "both-edges"),
        ("我住在南京市长达十年。", "市长", "clipped-city"),
        ("连长风也来了。", "长风", "overlap"),
        ("连长风也来了。", "长风", "truncated"),
        ("连长风也来了。", "长风", "homonym"),
        ("连长风也来了。", "长风", "longer"),
        ("连长风也来了。", "长风", "same-source"),
        ("连长风也来了。", "长风", "claim"),
        ("连长风也来了。", "长风", "occurrence"),
    ],
)
def test_registered_name_with_an_alternative_dictionary_boundary(source, name, risk):
    from oam.indexing.extraction import validate_passage_support

    refs = [
        dict(
            id=k,
            role="user",
            text=name + suffix,
            entities=[dict(name=name, name_id="n", quote=name)],
        )
        for k, suffix in (("r", "，晚上见。"), ("s", "，早上好。"))
    ]
    if risk == "truncated":
        refs[1]["text_truncated"] = True
    if risk == "homonym":
        refs[1]["entities"][0]["name_id"] = "other"
    if risk == "longer":
        refs[1]["entities"].append(dict(name="连长风", name_id="another"))
    if risk == "overlap":
        refs[1]["entities"].append(dict(name="连长", name_id="a-title"))
    if risk == "same-source":
        refs[1]["id"] = "r"
    tag = dict(
        name=name, quote=name, object="x", decision="same", reference_id="r", reference_name_id="n"
    )
    if risk == "occurrence":
        tag["occurrence"] = 2
    chunk = TextChunk(source, 0, len(source), "", 10)
    text = source if risk == "claim" else name + "也来了。"
    result = validate_fact_output(
        dict(outcome="facts", facts=[dict(text=text, quote=source, entity_mentions=[tag])]),
        Usage(coverage="unavailable"),
        load_config(default_config_path()).config,
        {None: chunk},
        {"r", "s"},
        reference_facts=refs,
    )
    if risk:
        assert result.outcome == "partial" and not result.facts[0].entity_mentions
        return
    assert result.outcome == "facts"
    (m,) = result.facts[0].entity_mentions
    assert m.span == (1, 3) and m.reference_name_id == "n" and m.decision == "same"
    replay = validate_passage_support(result, {None: chunk}, references=refs)
    assert replay.facts == result.facts


def test_two_namesake_mentions_keep_original_spelling_and_distinct_spans():
    source = "Alex introduced another Alex."
    result = extract(
        source,
        [
            {"name": "Alex", "quote": source, "object": "first", "decision": "new"},
            {
                "name": "Alex",
                "quote": source,
                "object": "second",
                "decision": "different",
                "different_from": ["first"],
                "occurrence": 2,
            },
        ],
    )
    assert len(result.facts) == 1
    assert [mention.span for mention in result.facts[0].entity_mentions] == [(0, 4), (24, 28)]
    assert [mention.name for mention in result.facts[0].entity_mentions] == ["Alex", "Alex"]
    assert result.facts[0].text == source


def _alex_binding(identity):
    return dict(
        name="Alex",
        quote="Alex",
        object=identity,
        decision="same",
        reference_id="ref-" + identity,
        reference_name_id=identity,
    )


def _parse_namesakes(sources, facts):
    references = tuple(
        dict(id="ref-" + uid, text="Alex arrived.", entities=[dict(name="Alex", name_id=uid)])
        for uid in ("one", "two")
    )
    return validate_fact_output(
        dict(outcome="facts", facts=facts),
        Usage(coverage="unavailable"),
        load_config(default_config_path()).config,
        {pid: TextChunk(text, 0, len(text), "", 20) for pid, text in sources.items()},
        {"ref-one", "ref-two"},
        reference_facts=references,
        require_entity_mentions=True,
    )


@pytest.mark.parametrize("owner", [None, "p0"])
@pytest.mark.parametrize("implicit", [(), (0,), (0, 1)])
def test_one_source_occurrence_cannot_bind_two_registered_namesakes(owner, implicit):
    source = "Alex met Sam and left."
    sam = dict(name="Sam", quote="Sam", object="sam", decision="new")
    rows = [
        dict(
            text="Alex met Sam.",
            quote="Alex met Sam",
            entity_mentions=[_alex_binding("one"), sam],
        ),
        dict(text="Alex left.", quote=source, entity_mentions=[_alex_binding("two")]),
    ]
    for index in implicit:
        del rows[index]["entity_mentions"][0]["reference_name_id"]
    if owner:
        for row in rows:
            row["passage_id"] = owner
    result = _parse_namesakes({owner: source}, rows)
    assert result.outcome == "partial"
    assert [(d.output_index, d.code) for d in result.diagnostics] == [
        (0, "entity_identity_conflict"),
        (1, "entity_identity_conflict"),
    ]
    assert [(f.text, f.quote) for f in result.facts] == [
        ("Alex met Sam.", "Alex met Sam"),
        ("Alex left.", source),
    ]
    for fact in result.facts:
        alex = fact.entity_mentions[0]
        assert (alex.name, alex.span, alex.decision) == ("Alex", (0, 4), "unresolved")
        assert alex.reference_id is None and alex.reference_name_id is None
    other = result.facts[0].entity_mentions[1]
    assert (other.name, other.span, other.decision) == ("Sam", (9, 12), "new")


@pytest.mark.parametrize("alias_first", [False, True])
def test_one_conflicting_occurrence_cannot_promote_its_alias_to_a_new_identity(alias_first):
    source = "Alex aka Al left."
    alias = dict(object="one", canonical_name="Alex", alias="Al", quote="Alex aka Al")
    row = dict(
        text=source,
        quote=source,
        entity_mentions=[
            _alex_binding("one"),
            dict(name="Al", quote="Al left", object="one", decision="new"),
            _alex_binding("two"),
        ],
        entity_aliases=[alias],
    )
    if alias_first:
        row["entity_mentions"][:2] = reversed(row["entity_mentions"][:2])
    result = _parse_namesakes({None: source}, [row])
    assert [d.code for d in result.diagnostics] == ["entity_identity_conflict"]
    fact = result.facts[0]
    assert [(m.name, m.decision) for m in fact.entity_mentions] == [
        (m["name"], "unresolved" if m["name"] == "Alex" else "new") for m in row["entity_mentions"]
    ]
    repo, published, inserts = _publish_mentions(
        tuple(m.model_dump() for m in fact.entity_mentions),
        {"one": ("a", "Alex"), "two": ("b", "Alex")},
        aliases=tuple(a.model_dump() for a in fact.entity_aliases),
    )
    assert not published and not inserts
    repo._new_identity.assert_not_called()
    repo._add_name.assert_not_called()


def test_repeated_support_and_independent_namesakes_keep_their_bindings():
    source = "Alex waved. Later, another Alex left."
    rows = [
        dict(
            passage_id=pid,
            text=quote,
            quote=quote,
            entity_mentions=[dict(_alex_binding(uid), quote=quote)],
        )
        for pid, quote, uid in (
            ("p0", "Alex waved.", "one"),
            ("p0", source, "one"),
            ("p0", "another Alex left.", "two"),
            ("p1", "Alex called.", "two"),
        )
    ]
    result = _parse_namesakes({"p0": source, "p1": "Alex called."}, rows)
    assert result.outcome == "facts" and not result.diagnostics
    assert [(m.span, m.reference_name_id) for f in result.facts for m in f.entity_mentions] == [
        ((0, 4), "one"),
        ((0, 4), "one"),
        ((27, 31), "two"),
        ((0, 4), "two"),
    ]


def test_invalid_identity_mention_preserves_the_independent_fact():
    source = "Alex introduced another Alex."
    result = extract(
        source,
        [
            {
                "name": "Alex",
                "quote": source,
                "object": "second",
                "decision": "different",
                "occurrence": 3,
            }
        ],
    )
    assert len(result.facts) == 1
    assert result.facts[0].entity_mentions == ()
    assert any(item.code == "invalid_entity_mention" for item in result.diagnostics)


def test_fresh_output_missing_identity_decisions_cannot_use_legacy_publication():
    source = "The daily-digest job delivered breakfast news."
    result = validate_fact_output(
        {
            "outcome": "facts",
            "facts": [{"text": source, "quote": source, "entities": ["daily-digest"]}],
        },
        Usage(coverage="unavailable"),
        load_config(default_config_path()).config,
        {None: TextChunk(source, 0, len(source), "", 20)},
        set(),
        require_entity_mentions=True,
    )
    assert len(result.facts) == 1
    assert result.facts[0].entity_mentions == ()
    assert result.diagnostics[0].code == "missing_entity_decision"


def test_whole_activity_and_correct_han_occurrence_are_preserved():
    for source, fragment, full in (
        ("周末打游戏。", "游戏", "打游戏"),
        ("口渴了喝水。", "水", "喝水"),
        ("张三丰又来过。", "张三", "张三丰"),
        ("上海交通大学开学。", "上海", "上海交通大学"),
        ("北京大学通知我。", "大学", "北京大学"),
    ):
        for decision in ("new", "same"):
            m = dict(name=fragment, quote=fragment, object="a", decision=decision)
            assert extract(source, [m]).outcome == "partial"
        result = extract(source, [dict(name=full, quote=full, object="a", decision="new")])
        start = source.index(full)
        assert result.facts[0].entity_mentions[0].span == (start, start + len(full))
    source = "张三丰和张三。"
    result = extract(source, [dict(name="张三", quote=source, object="a", decision="new")])
    assert result.facts[0].entity_mentions[0].span == (4, 6)


def test_explicit_namesake_difference_cannot_point_at_database_id():
    m = dict(
        name="Alex", quote="Alex", object="b", decision="different", different_from=["entity_id"]
    )
    assert extract("Alex left.", [m]).outcome == "partial"


def test_extraction_separates_personal_names_from_descriptions_and_owners():
    from oam.indexing.extraction import EXTRACTION_SYSTEM, REFERENCE_EXTRACTION_SYSTEM

    assert "job titles" in EXTRACTION_SYSTEM and "personal name" in EXTRACTION_SYSTEM
    assert "distinct owners" in EXTRACTION_SYSTEM
    assert "pronouns" in EXTRACTION_SYSTEM and "never as names" in EXTRACTION_SYSTEM
    assert "forms of address" in EXTRACTION_SYSTEM and "preferences" in EXTRACTION_SYSTEM
    assert "matching spelling" in REFERENCE_EXTRACTION_SYSTEM
    assert "product category" in REFERENCE_EXTRACTION_SYSTEM
    assert "assistant recap" in REFERENCE_EXTRACTION_SYSTEM
    assert "generic reference" in REFERENCE_EXTRACTION_SYSTEM
    assert "related_existing_ids" in REFERENCE_EXTRACTION_SYSTEM


def test_group_output_requires_passage_id_and_preserves_descriptive_details():
    from oam.indexing.grouping import group_system

    system = group_system(load_config(default_config_path()).config)
    assert "first field" in system and '"passage_id":"p0"' in system
    assert "one name per object" in system and "full description" in system
    assert "subject changes" in system and "ambiguous" in system
    assert "ages out of names" in system


def test_role_with_personal_name_preserves_both_without_inferred_alias():
    from oam.indexing.extraction import REFERENCE_EXTRACTION_SYSTEM

    source = "我哥明朗来接我。"
    references = [dict(id="f", text="我哥会来。", entities=[dict(name="哥", name_id="n")])]
    mention = dict(
        name="哥",
        quote="我哥明朗",
        object="a",
        decision="same",
        reference_id="f",
        reference_name_id="n",
    )
    result = extract(source, [mention], references)
    assert not result.diagnostics
    assert result.facts[0].text == result.facts[0].quote == source
    assert result.facts[0].entity_mentions[0].span == (1, 2)
    assert not result.facts[0].entity_aliases
    assert extract(source, [dict(mention, name="明朗")], references).outcome == "partial"
    assert "我哥明朗" in REFERENCE_EXTRACTION_SYSTEM
    assert "offered role" in REFERENCE_EXTRACTION_SYSTEM
    assert "owner and relationship" in REFERENCE_EXTRACTION_SYSTEM


def test_description_can_reuse_a_whole_noun_but_shared_roles_remain_ambiguous():
    from oam.indexing.extraction import REFERENCE_EXTRACTION_SYSTEM

    source = "那块红围巾还在。"
    refs = [dict(id="f", text="那块围巾没丢。", entities=[dict(name="围巾", name_id="n")])]
    mention = dict(
        name="围巾",
        quote="红围巾",
        object="a",
        decision="same",
        reference_id="f",
        reference_name_id="n",
    )
    result = extract(source, [mention], refs)
    assert not result.diagnostics
    assert result.facts[0].quote == source
    assert extract(source, [dict(mention, name="红围巾")], refs).outcome == "partial"
    ambiguous = extract(
        "我有两个哥哥。哥来了。",
        [dict(name="哥", quote="哥来了", object="a", decision="unresolved")],
    )
    assert ambiguous.facts[0].entity_mentions[0].reference_name_id is None
    assert "whole noun" in REFERENCE_EXTRACTION_SYSTEM
    assert (
        "红围巾" in REFERENCE_EXTRACTION_SYSTEM
        and "related_existing_ids" in REFERENCE_EXTRACTION_SYSTEM
    )
    assert "multiple holders" in REFERENCE_EXTRACTION_SYSTEM


def test_negative_category_does_not_need_a_binding_to_a_specific_object():
    from oam.indexing.extraction import REFERENCE_EXTRACTION_SYSTEM

    ref = dict(id="r", text="乐队那把吉他还没修好。", entities=[dict(name="吉他", name_id="g")])
    item = dict(name="吉他", quote="吉他", object="type", decision="different")
    result = extract("我们没带吉他。", [item], (ref,))
    assert not result.diagnostics and result.facts[0].quote == "我们没带吉他。"
    assert result.facts[0].entity_mentions[0].reference_name_id is None
    assert "different for a type if all offers are instances" in REFERENCE_EXTRACTION_SYSTEM
    assert "Generic absence names no instance" in REFERENCE_EXTRACTION_SYSTEM


def test_same_reference_requires_a_bindable_name_on_that_exact_fact():
    source = "今天叫我小松。"
    mention = dict(name="小松", quote="小松", object="one", decision="same", reference_id="f")
    valid = dict(id="f", text="小松到了。", entities=[dict(name="小松", name_id="n")])
    assert not extract(source, [mention], [valid]).diagnostics
    for entities in ([], [dict(name="小松")], [dict(name="松松", name_id="n2")]):
        result = extract(source, [mention], [dict(valid, entities=entities), dict(valid, id="g")])
        assert result.outcome == "partial"
        assert result.facts[0].entity_mentions == ()
        assert result.diagnostics[0].code == "invalid_entity_mention"
    assert not extract(source, [dict(mention, reference_id=None)]).diagnostics


def _publish_mentions(mentions, identities, *, inherited=None, aliases=()):
    from unittest.mock import MagicMock

    from oam.indexing.entities import EntityRepository

    cfg = load_config(default_config_path()).config
    storage = MagicMock()
    repo = EntityRepository(storage, cfg, generation_id="gen", key=("tenant", "owner"))
    rows = {
        ident: dict(entity_id=entity, name_id=ident, name_kind="canonical")
        for ident, (entity, _) in identities.items()
    }
    refs = tuple(
        dict(name=name, name_id=ident, reference_id="ref-" + ident)
        for ident, (_, name) in identities.items()
    )

    def resolve(name, candidates):
        offered = [ref for ref in candidates if ref in refs and ref["name"] == name]
        return rows[offered[0]["name_id"]] if len(offered) == 1 else None

    repo._reference = resolve
    repo._exact = lambda nm: [rows[k] for k, (_, name) in identities.items() if nm == name]
    repo._new_identity = MagicMock(return_value=rows["one"])
    repo._support = MagicMock()
    repo._label = MagicMock()
    repo._add_name = MagicMock(return_value="alias")
    repo._rows = MagicMock(return_value=[dict(name_key="alex")])
    objects = {"x": rows[inherited]} if inherited else {}
    published = repo.publish_fact(
        "fact",
        (),
        "Alex met Sam.",
        entity_mentions=mentions,
        candidates=refs,
        objects=objects,
        aliases=aliases,
    )
    inserts = [
        args[1]
        for args, _ in storage.execute.call_args_list
        if "INSERT INTO unit_entities" in args[0]
    ]
    return repo, published, inserts


def _registered(name="Alex", ident="one", *, offset=0):
    return dict(
        object="x",
        name=name,
        quote=name,
        decision="same",
        reference_id="ref-" + ident,
        reference_name_id=ident,
        span=(offset, offset + len(name)),
    )


def test_shared_handle_does_not_bind_a_second_namesake_or_unresolved_span():
    first = _registered()
    names = {"one": ("a", "Alex"), "two": ("b", "Alex")}
    for later, expected in (
        (_registered(ident="two", offset=9), "entity_identity_conflict"),
        (
            dict(name="Alex", quote="met Alex.", object="x", decision="different", span=(9, 13)),
            "entity_identity_conflict",
        ),
        (
            dict(_registered(ident="two", offset=9), reference_name_id=None),
            "entity_identity_conflict",
        ),
        (
            dict(name="Alex", quote="met Alex.", object="x", decision="unresolved", span=(9, 13)),
            "unresolved_entity",
        ),
        (_registered("Sam", "other", offset=9), "entity_identity_conflict"),
        (
            dict(name="Sam", quote="Sam", object="x", decision="new", span=(9, 12)),
            "unresolved_entity",
        ),
    ):
        offered = names | (
            {"other": ("c", "Sam")} if later.get("reference_name_id") == "other" else {}
        )
        repo, published, inserts = _publish_mentions((first, later), offered)
        assert expected in repo.diagnostics
        assert published == ("a",)
        assert len(inserts) == 1 and [m["span"] for m in inserts[0][-1].obj] == [(0, 4)]
        repo._support.assert_called_once_with("one", "fact", "Alex")
        repo._label.assert_called_once_with("a", "Alex")


def test_inherited_handle_cannot_override_a_supplied_name_binding():
    repo, published, inserts = _publish_mentions(
        (_registered(),), {"one": ("a", "Alex"), "two": ("b", "Alex")}, inherited="two"
    )
    assert "entity_identity_conflict" in repo.diagnostics
    assert published == () and not inserts
    repo._support.assert_not_called()
    repo._label.assert_not_called()


def test_later_conflict_preserves_an_independently_established_handle():
    local = dict(name="Alex", quote="Alex", object="x", decision="same", span=(0, 4))
    repo, ids, rows = _publish_mentions(
        (local, _registered("Sam", "two", offset=9)),
        {"one": ("a", "Alex"), "two": ("b", "Sam")},
        inherited="one",
    )
    assert ids == ("a",) and repo.diagnostics == ["entity_identity_conflict"]
    assert [m["name"] for m in rows[0][-1].obj] == ["Alex"]


def test_unresolved_first_mention_keeps_an_independently_bound_later_span():
    first = dict(name="Alex", quote="Alex", object="x", decision="unresolved", span=(0, 4))
    repo, published, inserts = _publish_mentions(
        (first, _registered(offset=9)), {"one": ("a", "Alex"), "two": ("b", "Alex")}
    )
    assert repo.diagnostics == ["unresolved_entity"]
    assert published == ("a",)
    assert [m["span"] for m in inserts[0][-1].obj] == [(9, 13)]


def test_repeated_matching_names_and_explicit_alias_keep_every_span():
    names = {"one": ("a", "Alex")}
    first = _registered()
    repo, published, inserts = _publish_mentions((first, _registered(offset=9)), names)
    assert not repo.diagnostics and published == ("a",)
    assert [m["span"] for m in inserts[0][-1].obj] == [(0, 4), (9, 13)]
    nick = dict(object="x", name="Al", quote="Al", span=(10, 12), decision="new")
    alias = dict(object="x", canonical_name="Alex", alias="Al", quote="Alex aka Al")
    repo, published, inserts = _publish_mentions((first, nick), names, aliases=(alias,))
    assert not repo.diagnostics and published == ("a",)
    assert [m["name_id"] for m in inserts[0][-1].obj] == ["one", "alias"]


@pytest.mark.parametrize("local_decision", ["new", "same"])
@pytest.mark.parametrize("local_first", [False, True])
@pytest.mark.parametrize("reversed_alias", [False, True])
def test_declared_alias_keeps_the_registered_identity_in_either_order(
    local_decision, local_first, reversed_alias
):
    known = _registered()
    local = dict(object="x", name="Al", quote="Al", span=(9, 11), decision=local_decision)
    pair = (local, known) if local_first else (known, local)
    main, other = ("Al", "Alex") if reversed_alias else ("Alex", "Al")
    declaration = dict(object="x", canonical_name=main, alias=other, quote="Alex aka Al")
    repo, ids, rows = _publish_mentions(pair, {"one": ("a", "Alex")}, aliases=(declaration,))

    assert ids == ("a",) and not repo.diagnostics
    assert len(rows) == 1
    assert {(m["name"], m["kind"], m["span"]) for m in rows[0][-1].obj} == {
        ("Alex", "canonical", (0, 4)),
        ("Al", "alias", (9, 11)),
    }
    repo._new_identity.assert_not_called()


@pytest.mark.parametrize("local_first", [False, True])
def test_ambiguous_existing_nickname_is_not_an_unused_name(local_first):
    names = {"one": ("a", "Alex"), "two": ("b", "Al"), "three": ("c", "Al")}
    known = _registered()
    local = dict(object="x", name="Al", quote="Al", span=(9, 11), decision="new")
    pair = (local, known) if local_first else (known, local)
    declaration = dict(object="x", canonical_name="Alex", alias="Al", quote="Alex aka Al")
    repo, ids, rows = _publish_mentions(pair, names, aliases=(declaration,))

    assert ids == ("a",) and repo.diagnostics == ["entity_identity_conflict"]
    assert [m["name"] for m in rows[0][-1].obj] == ["Alex"]
    repo._add_name.assert_not_called()
    repo._new_identity.assert_not_called()


def test_unwitnessed_local_name_cannot_override_or_join_a_later_reference():
    local = dict(object="x", name="Sam", quote="Sam", span=(0, 3), decision="new")
    repo, ids, rows = _publish_mentions((local, _registered(offset=8)), {"one": ("a", "Alex")})
    assert ids == ("a",) and repo.diagnostics == ["unresolved_entity"]
    assert [m["name"] for m in rows[0][-1].obj] == ["Alex"]
    repo._new_identity.assert_not_called()
    repo._add_name.assert_not_called()


def test_reference_only_choice_still_checks_the_named_fact_before_support():
    names = {"one": ("a", "Alex"), "two": ("b", "Alex")}
    tag = dict(_registered(), reference_name_id=None)
    repo, ids, rows = _publish_mentions((tag,), names, inherited="two")
    assert repo.diagnostics == ["entity_identity_conflict"]
    assert ids == () and not rows
    repo._support.assert_not_called()
    valid, ids, rows = _publish_mentions((tag,), names, inherited="one")
    assert not valid.diagnostics and ids == ("a",) and len(rows) == 1


def test_distinct_identity_cannot_claim_an_existing_name_id_before_publication():
    for decision in ("new", "different"):
        tag = dict(_registered(), decision=decision)
        repo, ids, rows = _publish_mentions((tag,), {"one": ("a", "Alex")})
        repo._new_identity.assert_not_called()
        repo._support.assert_not_called()
        assert "entity_identity_conflict" in repo.diagnostics
        assert not ids and not rows


def test_publication_keeps_both_reference_checks_and_alias_anchors_correlated():
    from unittest.mock import MagicMock

    from oam.indexing.entities import EntityRepository

    repo = EntityRepository(
        MagicMock(), load_config(default_config_path()).config, generation_id="g", key=("t", "u")
    )
    row = dict(entity_id="e", name_id="n", name_kind="canonical")
    repo._rows = MagicMock(return_value=[row])
    refs = (dict(name="图册", reference_id="f", name_id="n"),)
    assert repo._reference("图册", refs) == row
    statement, params = repo._rows.call_args.args
    assert params == ("t", "u", repo._name_key("图册"), ["n"], ["n"], ["f"])
    assert "member.unit_id=ANY(%s) OFFSET 0)" in statement
    assert "binding.entity_id=n.entity_id" in statement
    assert "(n.tenant_id,n.user_id,n.name_id) OFFSET 0)" in statement
    assert statement.count("anchor.support_kind='canonical' OFFSET 0") == 2
    assert "ORDER BY n.entity_id,n.name_id LIMIT 2" in statement
    repo._rows.return_value = [row, dict(row, entity_id="other")]
    assert repo._reference("图册", refs) is None


def test_exact_lookup_can_stop_after_one_support_even_with_a_cold_owner():
    from unittest.mock import MagicMock

    from oam.indexing.entities import EntityRepository

    cfg = load_config(default_config_path()).config
    repo = EntityRepository(MagicMock(), cfg, generation_id="g", key=("t", "u"))
    repo._rows = MagicMock(return_value=[])
    assert repo._exact("早班") == []
    statement, params = repo._rows.call_args.args
    assert params == ("t", "u", repo._name_key("早班"), cfg.index.entity_resolution_candidates + 1)
    assert "binding.entity_id=n.entity_id" in statement
    assert "anchor.support_kind='canonical' OFFSET 0" in statement
    assert "(n.tenant_id,n.user_id,n.name_id) OFFSET 0)" in statement


def test_alias_without_a_second_mention_cannot_claim_a_disputed_nickname():
    names = {"one": ("a", "Alex"), "two": ("b", "Al"), "three": ("c", "Al")}
    assertion = dict(object="x", canonical_name="Alex", alias="Al", quote="Alex aka Al")
    repo, ids, rows = _publish_mentions((_registered(),), names, aliases=(assertion,))
    assert ids == ("a",) and repo.diagnostics == ["entity_identity_conflict"]
    assert [m["name"] for m in rows[0][-1].obj] == ["Alex"]
    repo._add_name.assert_not_called()


def test_discard_only_an_independent_word_fragment_and_unproved_later_spelling():
    from oam.indexing.extraction import FactExtraction

    intro = "My friend Nina manages shipping."
    reply = "I will remind your friend to call Rowan."
    facts = [
        dict(
            passage_id="a",
            text=intro,
            quote=intro,
            entity_mentions=[
                dict(name="Nina", quote="Nina", object="who", decision="new"),
                dict(name="ship", quote="ship", object="tag", decision="new"),
            ],
        ),
        dict(
            passage_id="b",
            text=reply,
            quote=reply,
            updates=[0],
            entity_mentions=[
                dict(name="friend", quote="friend", object="who", decision="same"),
                dict(name="Rowan", quote="Rowan", object="rowan", decision="new"),
            ],
        ),
    ]
    result = _parse_namesakes({"a": intro, "b": reply}, facts)
    assert result.outcome == "facts" and not result.diagnostics
    assert [(f.text, f.quote, f.passage_id) for f in result.facts] == [
        (intro, intro, "a"),
        (reply, reply, "b"),
    ]
    assert result.facts[1].updates == (0,)
    assert [[m.name for m in f.entity_mentions] for f in result.facts] == [["Nina"], ["Rowan"]]
    assert [(d.output_index, d.code) for d in result.entity_omissions] == [
        (0, "omitted_word_fragment"),
        (1, "omitted_unproven_spelling"),
    ]
    assert FactExtraction.model_validate_json(result.model_dump_json()) == result


def test_different_or_overlapping_later_labels_still_require_validation():
    for name, later in (("Nina", "friend"), ("desk fan", "fan"), ("Nina", "Nina Smith")):
        intro, reply = f"I saw {name}.", f"I remember the {later}."
        result = _parse_namesakes(
            {"a": intro, "b": reply},
            [
                dict(
                    passage_id=pid,
                    text=quote,
                    quote=quote,
                    entity_mentions=[dict(name=tag, quote=tag, object="x", decision=decision)],
                )
                for pid, quote, tag, decision in (
                    ("a", intro, name, "new"),
                    ("b", reply, later, "same"),
                )
            ],
        )
        assert not result.entity_omissions
        assert result.facts[1].entity_mentions[0].name == later


def test_omissions_do_not_hide_bad_claims_or_claim_their_dependencies():
    new = dict(name="ship", quote="ship", object="x", decision="new")
    source = "Nina handles shipping."
    for bad in (
        dict(new, occurrence=2),
        dict(new, quote="absent"),
        dict(new, reference_id="made-up"),
        dict(new, decision="different"),
        dict(new, name="train", quote="train"),
    ):
        result = extract(source, [bad])
        assert (
            result.outcome == "partial" and result.diagnostics[0].code == "invalid_entity_mention"
        )
    result = extract(source, [new, dict(name="Nina", quote="Nina", object="x", decision="same")])
    assert result.outcome == "partial"
    result = _parse_namesakes(
        {"a": source},
        [
            dict(
                passage_id="a",
                text=source,
                quote=source,
                entity_mentions=[new, dict(name="Nina", quote="Nina", object="n", decision="new")],
            ),
            dict(passage_id="a", text="Not here.", quote="Not here."),
        ],
    )
    assert result.outcome == "partial" and [d.code for d in result.diagnostics] == ["invalid_fact"]
    assert [m.name for m in result.facts[0].entity_mentions] == ["Nina"]


def test_explicit_alias_survives_later_spelling_and_split_offsets():
    from oam.indexing.extraction import ExtractionInputTooLongError, retry_split_extractions

    text = "Nina, also known as Blue."
    reply = "Blue arrived."
    who = dict(name="Nina", quote="Nina", object="n", decision="new")
    other = dict(name="Blue", quote="Blue", object="n", decision="same")
    result = _parse_namesakes(
        {"a": text, "b": reply},
        [
            dict(
                passage_id="a",
                text=text,
                quote=text,
                entity_mentions=[who, dict(other, decision="new")],
                entity_aliases=[dict(canonical_name="Nina", alias="Blue", object="n", quote=text)],
            ),
            dict(passage_id="b", text=reply, quote=reply, entity_mentions=[other]),
        ],
    )
    assert result.outcome == "facts" and result.facts[1].entity_mentions[0].name == "Blue"
    fragment = extract(
        "Nina handles shipping.", [who, dict(name="ship", quote="ship", object="x", decision="new")]
    )
    merged = retry_split_extractions(
        (lambda: result, lambda: fragment), ExtractionInputTooLongError("split")
    )
    assert merged.outcome == "facts"
    assert [m.name for m in merged.facts[2].entity_mentions] == ["Nina"]
    assert [(d.output_index, d.code) for d in merged.entity_omissions] == [
        (2, "omitted_word_fragment")
    ]


def test_ambiguous_short_quote_preserves_unresolved_occurrence_only():
    source = "Sam kept a picture of Jo but cannot tell which Jo it shows."
    who = dict(name="Jo", quote="Jo", object="which", decision="unresolved")
    result = extract(source, [dict(name="Sam", quote="Sam", object="s", decision="new"), who])
    assert not result.diagnostics
    sam, jo = result.facts[0].entity_mentions
    assert sam.decision == "new" and jo.decision == "unresolved"
    assert jo.quote == source and jo.span == (source.index("Jo"), source.index("Jo") + 2)
    invalid = extract(source, [dict(who, decision="new")])
    assert invalid.facts[0].entity_mentions == ()
    assert extract(source, [dict(who, occurrence=3)]).facts[0].entity_mentions == ()


@pytest.mark.parametrize(
    ("text", "span"),
    [
        ("《远方的灯塔》里，灯塔亮了。", (9, 11)),
        ("灯塔出现在《远方的灯塔》里。", (0, 2)),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_distinct_registered_title_leaves_one_standalone_name(text, span, reverse):
    from oam.indexing.extraction import validate_passage_support

    names = [("《远方的灯塔》", "title"), ("灯塔", "building")]
    ref = dict(id="r", entities=[dict(name=n, name_id=k) for n, k in names])
    mentions = [
        dict(name=n, quote=n, object=k, decision="same", reference_id="r", reference_name_id=k)
        for n, k in names
    ]
    if reverse:
        mentions.reverse()
    result = extract(text, mentions, [ref])
    assert not result.diagnostics
    assert result.facts[0].quote == text
    by_id = {m.reference_name_id: m for m in result.facts[0].entity_mentions}
    assert by_id["building"].span == span
    assert by_id["title"].quote == names[0][0]
    assert by_id["building"].object == "building"
    assert by_id["building"].decision == "same"
    passage = "题记。" + text
    checked = validate_passage_support(result, {None: TextChunk(passage, 0, len(passage), "", 20)})
    assert not checked.diagnostics
    assert next(m.span for m in checked.facts[0].entity_mentions if m.name == "灯塔") == (
        span[0] + 3,
        span[1] + 3,
    )


@pytest.mark.parametrize("case", ["unregistered", "wrong_id", "same_object", "explicit", "third"])
def test_repeated_name_stays_ambiguous_without_one_independent_occurrence(case):
    text = "《远方的灯塔》里，灯塔亮了。" + ("还有一座灯塔。" if case == "third" else "")
    ref = dict(
        id="r",
        entities=[
            dict(name="《远方的灯塔》", name_id="title"),
            dict(name="灯塔", name_id="building"),
        ],
    )
    longer = dict(
        name="《远方的灯塔》",
        quote="《远方的灯塔》",
        object="a",
        decision="same",
        reference_id="r",
        reference_name_id="title",
    )
    shorter = dict(
        name="灯塔",
        quote="灯塔",
        object="b",
        decision="same",
        reference_id="r",
        reference_name_id="building",
    )
    if case == "wrong_id":
        longer["reference_name_id"] = "other"
    if case == "same_object":
        shorter["object"] = "a"
    if case == "explicit":
        shorter["occurrence"] = 1
    result = extract(text, [shorter] if case == "unregistered" else [longer, shorter], [ref])
    assert any(d.code == "invalid_entity_mention" for d in result.diagnostics)
    assert not any(m.name == "灯塔" for m in result.facts[0].entity_mentions)


def test_longer_names_covering_both_hits_do_not_authorize_a_standalone_name():
    text = "Alex White met Alex Green."
    ref = dict(
        id="r",
        entities=[dict(name="Alex White", name_id="full"), dict(name="Alex", name_id="short")],
    )
    result = extract(
        text,
        [
            dict(
                name="Alex White",
                quote="Alex White",
                object="a",
                decision="same",
                reference_id="r",
                reference_name_id="full",
            ),
            dict(
                name="Alex",
                quote="Alex",
                object="b",
                decision="same",
                reference_id="r",
                reference_name_id="short",
            ),
            dict(name="Alex Green", quote="Alex Green", object="c", decision="new"),
        ],
        [ref],
    )
    assert [d.code for d in result.diagnostics] == ["invalid_entity_mention"]
    assert [m.name for m in result.facts[0].entity_mentions] == ["Alex White", "Alex Green"]
