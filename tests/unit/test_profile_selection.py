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
