import json
from functools import partial

import pytest

from oam.config import TokenizerConfig
from oam.profiles.selection import pack_profile_request as pack
from oam.tokens import resolve_counter

pack_profile_request = partial(
    pack, counter=resolve_counter(TokenizerConfig(type="o200k_base")), max_memory_tokens=10000
)


def test_profile_candidate_query_scopes_before_limit_and_preserves_ranked_order() -> None:
    from oam.profiles.selection import rank_profile_candidates

    class Connection:
        def execute(self, statement, params):
            assert "origin='memory'" in statement
            assert "kind IN ('fact','insight')" in statement
            assert statement.index("kind IN") < statement.index("LIMIT")
            assert params[1] == 3
            return self

        def fetchall(self):
            return [("relevant-fact", 0.1), ("relevant-insight", 0.2)]

    assert rank_profile_candidates(Connection(), (0.1, 0.2), 3) == {
        "relevant-fact": 0.1,
        "relevant-insight": 0.2,
    }


def test_incremental_candidates_are_filtered_before_ranking_limit() -> None:
    from oam.profiles.selection import rank_profile_candidates

    class Connection:
        def execute(self, statement, params):
            assert statement.index("unit_id = ANY") < statement.index("LIMIT")
            assert params == ("[0.1]", ["new", "old-unexamined"], 2)
            return self

        def fetchall(self):
            return [("new", 0.1)]

    assert rank_profile_candidates(
        Connection(), (0.1,), 2, candidate_ids=["new", "old-unexamined"]
    ) == {"new": 0.1}


def test_request_budget_includes_system_fields_and_does_not_split_inputs() -> None:
    items = [{"id": "one", "text": "A" * 400}, {"id": "two", "text": "B" * 400}]
    packed = pack_profile_request(
        items,
        exact_fields=[{"value": "fixed"}],
        instruction="Use bullets",
        system="system instructions",
        max_input_tokens=140,
    )
    assert [item["id"] for item in packed.inputs] == ["one"]
    assert packed.uncovered == 1
    assert json.loads(packed.user)["exact_fields"] == [{"value": "fixed"}]
    assert (
        resolve_counter(TokenizerConfig(type="o200k_base")).count(
            "system instructions" + packed.user
        )
        <= 140
    )


def test_exact_fields_expose_their_citable_identifier_to_the_model() -> None:

    field = {
        "key": "response_language",
        "value": "English",
        "supports": [{"resource_id": "profile", "resource_version": 2}],
    }
    packed = pack_profile_request(
        [], exact_fields=[field], instruction=None, system="system", max_input_tokens=500
    )
    assert json.loads(packed.user)["exact_fields"][0]["id"] == "profile_resource:profile:2"


def test_request_fails_if_required_exact_fields_exceed_budget() -> None:

    with pytest.raises(ValueError, match="budget"):
        pack_profile_request(
            [],
            exact_fields=[{"value": "x" * 1000}],
            instruction=None,
            system="system",
            max_input_tokens=50,
        )


def test_large_source_detail_does_not_exclude_a_supported_fact() -> None:

    item = {
        "id": "fact",
        "kind": "fact",
        "text": "偏" * 500,
        "source_passages": [{"source_id": "source", "passage_id": "p", "text": "源" * 1000}],
    }
    packed = pack_profile_request(
        [item], exact_fields=[], instruction=None, system="x" * 4059, max_input_tokens=1500
    )
    assert packed.inputs[0]["text"] == item["text"]
    assert packed.inputs[0]["source_passages"][0]["source_id"] == "source"
    assert packed.inputs[0]["source_passage_text_omitted"] is True


def test_request_without_any_supported_input_fails_before_generation() -> None:

    with pytest.raises(ValueError, match="no .* evidence"):
        pack_profile_request(
            [], exact_fields=[], instruction=None, system="system", max_input_tokens=500
        )


def test_profile_input_budget_is_configurable_and_positive(tmp_path) -> None:
    from oam.config import ConfigurationError, load_config

    path = tmp_path / "profile.yaml"
    path.write_text("profile:\n  max_input_tokens: 4321\n")
    assert load_config(path).config.profile.max_input_tokens == 4321
    path.write_text("profile:\n  max_input_tokens: 0\n")
    with pytest.raises(ConfigurationError):
        load_config(path)


def test_profile_budget_counts_tokens_instead_of_utf8_bytes() -> None:

    items = [{"id": "one", "text": "A" * 400}, {"id": "two", "text": "B" * 400}]
    packed = pack_profile_request(
        items, exact_fields=[], instruction=None, system="system", max_input_tokens=300
    )
    assert [item["id"] for item in packed.inputs] == ["one", "two"]
    assert packed.uncovered == 0


def test_profile_memory_budget_is_independent_of_complete_request_budget(tmp_path) -> None:
    from oam.config import load_config

    path = tmp_path / "profile.yaml"
    path.write_text("profile:\n  max_input_tokens: 16000\n  max_memory_tokens: 8000\n")
    config = load_config(path).config.profile
    assert config.max_input_tokens == 16000
    assert getattr(config, "max_memory_tokens", None) == 8000


def test_memory_budget_is_independent_from_system_and_enforces_total_cap() -> None:
    items = [{"id": "one", "text": "A" * 400}, {"id": "two", "text": "B" * 400}]
    short = pack_profile_request(
        items,
        system="system",
        max_input_tokens=2000,
        exact_fields=[],
        instruction=None,
        max_memory_tokens=180,
    )
    long = pack_profile_request(
        items,
        system="system " * 300,
        max_input_tokens=2000,
        exact_fields=[],
        instruction=None,
        max_memory_tokens=180,
    )
    assert [item["id"] for item in short.inputs] == ["one", "two"]
    assert long.inputs == short.inputs
    limited = pack_profile_request(
        items,
        system="system",
        max_input_tokens=2000,
        exact_fields=[],
        instruction=None,
        max_memory_tokens=160,
    )
    assert [item["id"] for item in limited.inputs] == ["one"]
    assert limited.uncovered == 1
    tight = pack_profile_request(
        items,
        system="system " * 300,
        max_input_tokens=400,
        exact_fields=[],
        instruction=None,
        max_memory_tokens=180,
    )
    assert len(tight.inputs) < len(long.inputs)


def test_memory_budget_omits_large_passage_text_before_dropping_fact() -> None:
    item = {
        "id": "fact",
        "text": "prefers English",
        "source_passages": [{"source_id": "s", "text": "源" * 1000}],
    }
    packed = pack_profile_request(
        [item],
        exact_fields=[],
        instruction=None,
        system="system",
        max_input_tokens=4000,
        max_memory_tokens=100,
    )
    assert len(packed.inputs) == 1
    assert packed.inputs[0]["source_passage_text_omitted"] is True
    assert packed.inputs[0]["source_passages"][0]["source_id"] == "s"
    assert packed.uncovered == 0


def test_profile_identity_changes_with_memory_budget() -> None:
    from oam.profiles.service import profile_identity

    assert profile_identity(b"i" * 32, None, 16000, "", "o200k_base", 8000) != (
        profile_identity(b"i" * 32, None, 16000, "", "o200k_base", 4000)
    )


def test_structured_output_schema_counts_towards_the_request_budget():
    with pytest.raises(ValueError, match="required input"):
        pack_profile_request(
            [{"id": "one", "text": "Example"}],
            exact_fields=[],
            instruction="List",
            response_schema={"type": "object", "description": "Long description " * 200},
            system="system",
            max_input_tokens=100,
        )


@pytest.mark.parametrize(
    "gap,uses,incumbent_uses,size,expected",
    [
        (0.009, 2, 1, 8, "next"),
        (0.011, 3, 0, 8, "last"),
        (0.009, 1, 0, 8, "last"),
        (0.009, 20, 3, 8, "last"),
        (0.009, 3, 0, 3000, "last"),
    ],
)
def test_citations_only_replace_the_last_fitting_item(gap, uses, incumbent_uses, size, expected):
    prefix = {"id": "first", "text": "A" * 400}
    items = [
        prefix,
        {"id": "skipped", "text": "Y" * 3000},
        {"id": "last", "text": "B" * 400},
        {"id": "next", "text": "C" * size},
    ]
    args = dict(exact_fields=(), instruction=None, system="test", max_input_tokens=5000)
    budget = pack_profile_request([prefix, items[2]], **args).memory_tokens
    packed = pack_profile_request(
        items,
        **args,
        max_memory_tokens=budget,
        distances={"first": 0.1, "skipped": 0.15, "last": 0.2, "next": 0.2 + gap},
        citation_counts={"skipped": 10, "last": incumbent_uses, "next": uses},
    )
    assert packed.citation_replaced is (expected == "next")
    assert packed.inputs[0] == prefix
    assert [i["id"] for i in json.loads(packed.user)["inputs"]] == ["first", expected]
    assert packed.uncovered == 2
    assert packed.memory_tokens <= budget


@pytest.mark.parametrize(
    "omitted,cited,expected_last,replaced",
    [
        (12, 1, 64, False),
        (12, 65, 65, True),
        (64, 65, 63, False),
    ],
)
def test_omitted_linked_insight_preserves_original_cutoff_and_adjacency(
    omitted, cited, expected_last, replaced
):
    # Hydration omits a Resource-backed Insight with more than eight passages.
    distances = {str(i): i / 1000 for i in range(1, 66)}
    items = [{"id": key, "text": "fact"} for key in distances if key != str(omitted)]
    packed = pack_profile_request(
        items,
        exact_fields=[],
        instruction=None,
        system="system",
        max_input_tokens=5000,
        distances=distances,
        citation_counts={str(cited): 2},
    )
    assert len(packed.inputs) == 63
    assert packed.inputs[-1]["id"] == str(expected_last)
    assert packed.citation_replaced is replaced
    assert packed.uncovered == 0


def test_packing_recipe_changes_only_for_the_default_user_profile():
    from oam.profiles.service import profile_identity

    def identity(mode, profile_id="user", instruction=None):
        return profile_identity(
            b"x" * 32,
            instruction,
            8192,
            "",
            "o200k_base",
            4096,
            profile_id=profile_id,
            evidence_packing=mode,
        )

    assert len({identity(mode) for mode in ("standard", "compact", "compact_refill")}) == 3
    assert identity("compact", "work") == identity("standard")
    assert identity("compact", instruction="Focus") == identity("standard", instruction="Focus")


def _fact(name="f", mid="m"):
    return {
        "id": name,
        "kind": "fact",
        "text": "Send SQL for production review before execution.",
        "support_memory_ids": [mid],
        "text_truncated": False,
        "source_passages_truncated": False,
        "source_passages": [
            {
                "source_id": "s",
                "source_version": 1,
                "passage_id": "p",
                "event_time": "2026-01-01",
                "locator": {"message": 1},
                "text": "Review production SQL first.",
            }
        ],
    }


def _insight(name="i"):
    return {
        **_fact(name),
        "kind": "insight",
        "insight_id": name,
        "revision": 2,
        "text": "Review important changes.",
        "support_memory_ids": ["m", "n", "unoffered"],
    }


def _pack(items, packing="compact", **options):
    from oam.profiles.prompt import PROFILE_SYSTEM

    return pack_profile_request(
        items,
        system=PROFILE_SYSTEM,
        instruction=None,
        packing=packing,
        max_input_tokens=options.pop("max_input_tokens", 30000),
        exact_fields=[{"value": "fixed"}],
        **options,
    )


def test_incremental_compact_counts_new_citation_instructions_and_preserves_prior_text():
    from oam.profiles.delta import incremental_system
    from oam.profiles.prompt import compact_system

    counter = resolve_counter(TokenizerConfig(type="o200k_base"))
    prior = 'Existing blocks:\n[{"text":"inputs[].id only or inputs[].id or exact_fields[].id"}]'
    prompt = incremental_system([]).split("Existing blocks:")[0] + prior
    compact = compact_system(prompt)
    assert compact.endswith(prior)
    assert "inputs[].supporting_facts[].id" in compact.removesuffix(prior)
    assert "inputs[].id only" not in compact.removesuffix(prior)
    items = [_fact(), _insight()]
    options = dict(
        exact_fields=(),
        instruction=None,
        system=prompt,
        max_input_tokens=10000,
        max_memory_tokens=4096,
        counter=counter,
    )
    standard = pack_profile_request(items, packing="standard", **options)
    packed = pack_profile_request(items, packing="compact", **options)
    assert packed.inputs == items
    assert packed.grouped_facts == 1
    assert packed.input_tokens == counter.count(compact + packed.user) < standard.input_tokens


def test_nested_facts_keep_precise_authority_and_original_order():
    from oam.profiles.document import InvalidProfileDocument, build_profile_document
    from oam.profiles.prompt import PROFILE_SYSTEM, compact_system

    first = _insight()
    first["source_passages_truncated"] = True
    first["source_passages"].append({**first["source_passages"][0], "passage_id": "other"})
    items = [_fact(), first, _fact("sibling", "u"), _insight("j"), _fact("g", "n")]
    control = _pack(items, "standard")
    packed = _pack(items)
    payload = json.loads(packed.user)
    assert [i["id"] for i in payload["inputs"]] == ["i", "sibling", "j"]
    assert payload["inputs"][0]["supporting_facts"] == [
        {"id": "f", "text": items[0]["text"]},
        {"id": "g", "text": items[-1]["text"]},
    ]
    assert payload["inputs"][-1] == items[3]
    assert payload["exact_fields"] == [{"value": "fixed"}]
    assert packed.inputs == control.inputs == items
    assert packed.uncovered == 0 and packed.grouped_facts == 2
    assert "supporting_facts" not in first
    assert packed.input_tokens < control.input_tokens
    assert packed.input_tokens == resolve_counter(TokenizerConfig(type="o200k_base")).count(
        compact_system(PROFILE_SYSTEM) + packed.user
    )

    def cite(identifier):
        return build_profile_document(
            json.dumps({"content": "Review SQL first [1].", "support_ids": [identifier]}),
            packed.inputs,
            [],
            instruction=None,
            max_content_bytes=4000,
        )

    assert [p["passage_id"] for p in cite("f")["references"][0]["passages"]] == ["p"]
    for invalid in ("unoffered", "m", "i-old", "other"):
        with pytest.raises(InvalidProfileDocument, match="unsupported"):
            cite(invalid)


@pytest.mark.parametrize(
    "case",
    [
        "partial",
        "version",
        "shorter",
        "time",
        "locator",
        "support_kind",
        "omitted",
        "unlinked",
        "unit_cap",
        "memory_cap",
        "text_cap",
        "blank",
        "missing",
        "discarded",
    ],
)
def test_incomplete_or_unlinked_evidence_leaves_request_unchanged(case):
    fact, left, right = _fact(), _insight(), _insight("j")
    items = [fact, left]
    options = {}
    passage = left["source_passages"][0]
    if case == "partial":
        extra = {**passage, "passage_id": "p2"}
        fact["source_passages"].append(extra)
        right["source_passages"] = [extra]
        items.append(right)
    elif case == "version":
        passage["source_version"] = 2
    elif case == "shorter":
        passage["text"] = "Review"
    elif case == "time":
        passage["event_time"] = None
    elif case == "locator":
        passage["locator"] = {"message": 2}
    elif case == "support_kind":
        passage["support_kind"] = "resource"
    elif case == "omitted":
        del passage["text"]
    elif case == "unlinked":
        left["support_memory_ids"] = ["n"]
    elif case == "unit_cap":
        fact["source_passages_truncated"] = True
    elif case == "memory_cap":
        options["truncated_memory_ids"] = {"m"}
    elif case == "text_cap":
        fact["text_truncated"] = True
    elif case == "blank":
        fact["text"] = " "
    elif case == "missing":
        del fact["source_passages"][0]["text"]
    elif case == "discarded":
        left["text"] = "oversized " * 11000
    control = _pack(items, "standard")
    packed = _pack(items, "compact_refill", refill_candidates=[_fact("tail", "z")], **options)
    assert packed.user == control.user and packed.inputs == control.inputs
    assert packed.grouped_facts == 0 and packed.uncovered == control.uncovered


def test_refill_reconsiders_earlier_misses_without_regrouping_or_granting_lineage():
    pair = [_fact(), _insight()]
    skipped = _fact("early", "new")
    bigger = {**_fact("big", "b"), "text": "oversized " * 5000}
    other = _fact("late", "later")
    for unit in pair:
        unit["source_passages"][0]["text"] += " context" * 40
    skipped["source_passages"][0]["text"] += " detail" * 100
    cap = _pack(pair, "standard").memory_tokens
    options = dict(max_memory_tokens=cap)
    # One additional fact fits after omitting only its source text.
    packed = _pack([*pair, bigger, skipped], "compact_refill", refill_candidates=[other], **options)
    assert [x["id"] for x in packed.inputs] == ["f", "i", "early"]
    assert packed.uncovered == 2 and packed.memory_tokens <= cap
    assert packed.inputs[-1]["source_passage_text_omitted"]
    assert json.loads(packed.user)["inputs"][-1] == packed.inputs[-1]

    remaining = _fact("standalone", "extra")
    another = {**_insight("j"), "support_memory_ids": ["extra", "another"]}
    refilled = _pack(
        [*pair, remaining],
        "compact_refill",
        refill_candidates=[_fact("duplicate", "n"), another, _fact("later", "another")],
    )
    assert [x["id"] for x in json.loads(refilled.user)["inputs"]] == ["i", "standalone", "j"]
    assert refilled.grouped_facts == 1 and refilled.uncovered == 2


def test_refill_preserves_verified_prefix_when_complete_request_is_full():
    pair = [_fact(), _insight()]
    limit = _pack(pair, "standard").input_tokens
    packed = _pack(
        pair,
        "compact_refill",
        max_input_tokens=limit,
        refill_candidates=[{**_fact("huge", "z"), "text": "new " * 100}],
    )
    assert packed.user == _pack(pair).user
    assert packed.uncovered == 1 and packed.input_tokens <= limit


@pytest.mark.parametrize("only", [[], [_fact()], [_insight()]])
def test_no_pairs_preserve_even_exact_only_requests(only):
    assert _pack(only).user == _pack(only, "standard").user


def test_packing_falls_back_when_extra_instructions_consume_savings(monkeypatch):
    from oam.profiles import selection

    items = [_fact(), _insight()]
    standard = _pack(items, "standard")
    monkeypatch.setattr(selection, "compact_system", lambda system: system + " extra" * 500)
    for budget in (standard.input_tokens, 30000):
        packed = _pack(items, max_input_tokens=budget)
        assert packed.user == standard.user and packed.input_tokens == standard.input_tokens
        assert packed.grouped_facts == 0 and packed.packing_fallback == "budget_or_no_savings"


def test_refill_caps_top_level_entries_and_rank_window_independently():
    items = [_fact(), _insight(), *[_fact(f"f{i}", f"m{i}") for i in range(3, 65)]]
    more = [_fact(f"tail{i}", f"new{i}") for i in range(65, 98)]
    packed = _pack(items, "compact_refill", refill_candidates=more, max_memory_tokens=20000)
    assert len(json.loads(packed.user)["inputs"]) == 64
    assert len(packed.inputs) == 65 and packed.inputs[-1]["id"] == "tail65"
    assert packed.uncovered == 31
    for candidate in more[:32]:
        candidate["support_memory_ids"] = ["m"]
    limit = _pack(items, "compact_refill", refill_candidates=more, max_memory_tokens=20000)
    assert limit.refilled == 0 and limit.uncovered == 32


def test_ambiguous_locator_and_missing_metadata_cannot_authorize_compression():
    for field in ("locator", "event_time"):
        pair = [_fact(), _insight()]
        for item in pair:
            del item["source_passages"][0][field]
        assert _pack(pair).user == _pack(pair, "standard").user
    pair = [_fact(), _insight()]
    pair[1]["source_passages"][0]["locator"] = {"message": True}
    assert _pack(pair).user == _pack(pair, "standard").user


def test_citation_replacement_survives_compact_packing():
    fact, insight = _fact(), _insight()
    last = {**_fact("last", "z"), "text": "L" * 300}
    challenger = _fact("next", "q")
    cap = _pack([fact, insight, last], "standard").memory_tokens
    packed = _pack(
        [fact, insight, last, challenger],
        "compact",
        max_memory_tokens=cap,
        distances={"f": 0.1, "i": 0.2, "last": 0.3, "next": 0.305},
        citation_counts={"next": 2},
    )
    emitted = json.loads(packed.user)["inputs"]
    assert [unit["id"] for unit in emitted] == ["i", "next"]
    assert emitted[0]["supporting_facts"] == [{"id": "f", "text": fact["text"]}]
    assert packed.inputs[-1]["id"] == "next"
    assert packed.grouped_facts == 1
    assert packed.citation_replaced is True
