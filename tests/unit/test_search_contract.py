from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from oam.config import load_config
from oam.contracts.retain import RecallRequest
from oam.contracts.search import RecallLevel, SearchManyRequest, SearchRequest


def test_search_overrides_customize_selected_preset_without_mutating_defaults():
    config = load_config("configs/oam.yaml").config
    request = SearchRequest(query="events", recall_level="fast", overrides={"temporal_nodes": 300})

    tier = request.search_tier(config)

    assert tier.temporal_nodes == 300
    assert tier.max_results == 88
    assert tier.entity_semantic_graph == "off"
    assert config.search.fast.temporal_nodes == 64
    assert (
        SearchRequest(query="events", recall_level="fast").search_tier(config).temporal_nodes == 64
    )


@pytest.mark.parametrize(
    ("mode", "graph"), [("fast", "off"), ("normal", "corroborated"), ("deep", "corroborated")]
)
def test_recall_overrides_shared_policies_without_changing_entity_graph(mode, graph):
    config = load_config("configs/oam.yaml").config
    request = SearchRequest(
        query="events",
        recall_level=mode,
        overrides={"causal_graph": True, "fact_source_bodies": "ranked"},
    )

    request.validate_limits(config)

    assert request.search_settings(config).causal_graph is True
    assert request.search_settings(config).fact_source_bodies == "ranked"
    assert request.search_tier(config).entity_semantic_graph == graph
    assert config.search.causal_graph is False
    assert config.search.fact_source_bodies == "required"


@pytest.mark.parametrize(
    "overrides",
    [
        {"temporal_nodes": 0},
        {"max_results": 129},
        {"models": {}},
        {"normal_deadline_seconds": 600},
        {"lexical_ranking": "invalid"},
        {"lexical_ranking": None},
        {"adjacent_user_context_max_chars": True},
        {"causal_graph": "invalid"},
        {"fact_source_bodies": "invalid"},
        {"rerank_candidates": 2},
        {"rerank_min_score": 0.5},
    ],
)
def test_invalid_search_overrides_fail_before_retrieval(overrides):
    config = load_config("configs/oam.yaml").config
    request = SearchRequest(query="events", recall_level="fast", overrides=overrides)

    with pytest.raises(ValueError):
        request.validate_limits(config)


def test_search_override_context_total_is_used_unless_child_share_is_assigned():
    config = load_config("configs/oam.yaml").config
    request = SearchRequest(
        query="events", recall_level="fast", overrides={"context_max_tokens": 20000}
    )
    assert request.context_limit(config) == 20000
    request._context_max_tokens = 10000
    assert request.context_limit(config) == 10000


@pytest.mark.parametrize("fast_graph,graph", [(None, "full"), (True, "light"), (False, "off")])
def test_legacy_fast_graph_takes_precedence_over_preset_override(fast_graph, graph):
    config = load_config("configs/oam.yaml").config
    request = SearchRequest(
        query="events",
        recall_level="fast",
        fast_graph=fast_graph,
        overrides={"entity_semantic_graph": "full"},
    )
    assert request.search_tier(config).entity_semantic_graph == graph


def test_search_defaults_to_fast_without_profile_selection() -> None:
    request = SearchRequest(query="What changed?")
    batch = SearchManyRequest(queries=["What changed?"])

    config = load_config("configs/oam.yaml").config
    assert request.context_limit(config) == 8000
    assert batch.context_limit(config) == 8000
    assert request.recall_level.value == "fast"
    assert batch.recall_level.value == "fast"
    assert request.allow_partial is False
    assert "include_profile" not in SearchRequest.model_json_schema()["properties"]
    assert "include_profile" not in SearchManyRequest.model_json_schema()["properties"]


@pytest.mark.parametrize("mode,budget", [("normal", 12000), ("deep", 16000)])
def test_omitted_mode_uses_operator_default_but_explicit_mode_wins(tmp_path, mode, budget):
    path = tmp_path / "default-mode.yaml"
    path.write_text(f"search:\n  default_recall_level: {mode}\n")
    config = load_config(path).config

    assert SearchRequest(query="events").context_limit(config) == budget
    assert SearchManyRequest(queries=["events"]).context_limit(config) == budget
    assert SearchRequest(query="events", recall_level="fast").context_limit(config) == 8000


def test_legacy_fast_graph_is_validated_against_resolved_default(tmp_path):
    path = tmp_path / "default-mode.yaml"
    path.write_text("search:\n  default_recall_level: normal\n")
    config = load_config(path).config
    request = SearchRequest(query="events", fast_graph=True)

    with pytest.raises(ValueError, match="fast_graph requires recall_level=fast"):
        request.validate_limits(config)


@pytest.mark.parametrize(
    ("request_type", "query"),
    [
        (RecallRequest, {"user_id": "alice", "query": "q"}),
        (SearchRequest, {"query": "q"}),
        (SearchManyRequest, {"queries": ["q"]}),
    ],
)
def test_search_rejects_removed_recall_mode(request_type, query) -> None:
    with pytest.raises(ValidationError, match="Input should be 'fast', 'normal' or 'deep'"):
        request_type(**query, recall_level="mid")


@pytest.mark.parametrize("profile_selection", [True, False])
@pytest.mark.parametrize(
    ("request_type", "query"),
    [
        (RecallRequest, {"user_id": "alice", "query": "q"}),
        (SearchRequest, {"query": "What changed?"}),
        (SearchManyRequest, {"queries": ["q"]}),
    ],
)
def test_search_rejects_removed_profile_selection(request_type, query, profile_selection) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        request_type(**query, include_profile=profile_selection)


def test_search_rejects_blank_query() -> None:
    with pytest.raises(ValidationError):
        SearchRequest(query="  ")


def test_normal_accepts_a_strict_time_basis_and_window() -> None:
    request = SearchRequest(
        query="What happened in March?",
        recall_level="normal",
        time_basis="event",
        time_window={"start": "2026-03-01T00:00:00Z", "end": "2026-04-01T00:00:00Z"},
    )
    assert request.recall_level.value == "normal"
    assert request.time_basis.value == "event"
    assert request.time_window.end == datetime(2026, 4, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    "options",
    [
        {"time_basis": "event"},
        {"time_window": {"start": "2026-03-01T00:00:00Z", "end": "2026-04-01T00:00:00Z"}},
        {
            "time_basis": "event",
            "time_window": {"start": "2026-04-01T00:00:00Z", "end": "2026-03-01T00:00:00Z"},
        },
    ],
)
def test_temporal_request_cannot_drop_or_invert_its_strict_filter(options) -> None:
    with pytest.raises(ValidationError):
        SearchRequest(query="events", **options)


def test_search_many_rejects_the_entire_oversized_batch() -> None:
    config = load_config(Path(__file__).parents[2] / "configs" / "oam.yaml").config
    request = SearchManyRequest(queries=[str(index) for index in range(5)])
    with pytest.raises(ValueError, match="4 queries"):
        request.validate_limits(config)


def test_search_accepts_explicit_ranking_window_and_output_budget() -> None:
    request = SearchRequest(
        query="Where did Lin live in June?",
        recall_level="normal",
        time_basis="event",
        time_window={
            "start": "2026-06-01T00:00:00Z",
            "end": "2026-07-01T00:00:00Z",
        },
        include={"chunks": False},
    )

    assert request.recall_level is RecallLevel.NORMAL
    assert request.time_window.start == datetime(2026, 6, 1, tzinfo=UTC)
    assert request.include.chunks is False


def test_trusted_turn_identity_is_not_a_public_body_field() -> None:
    with pytest.raises(ValidationError):
        SearchRequest(query="What changed?", turn_key="turn-1")


def test_caller_deadline_requires_offset_and_preserves_absolute_time():
    request = SearchRequest(query="events", deadline_at="2026-09-23T09:00:00+08:00")
    assert request.deadline_at.astimezone(UTC) == datetime(2026, 9, 23, 1, tzinfo=UTC)
    with pytest.raises(ValidationError, match="timezone-aware"):
        SearchRequest(query="events", deadline_at="2026-09-23T09:00:00")


@pytest.mark.parametrize(
    "time_window",
    [
        {"start": "2026-06-01T00:00:00", "end": "2026-07-01T00:00:00Z"},
        {"start": "2026-06-01T00:00:00Z", "end": "2026-07-01T00:00:00"},
    ],
)
def test_search_rejects_naive_ranking_window_bounds(time_window: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        SearchRequest(query="What changed?", time_basis="event", time_window=time_window)


def test_search_rejects_an_independent_event_time_filter():
    with pytest.raises(ValidationError, match="Extra inputs"):
        SearchRequest(
            query="What changed?",
            event_time={"from": "2026-06-01T00:00:00Z", "to": "2026-07-01T00:00:00Z"},
        )


@pytest.mark.parametrize("limit", [2, 6])
def test_search_batch_limit_follows_selected_config(tmp_path: Path, limit: int) -> None:
    path = tmp_path / "operator.yaml"
    path.write_text(f"search:\n  max_queries: {limit}\n")
    config = load_config(path).config

    SearchManyRequest(queries=["q"] * limit).validate_limits(config)
    with pytest.raises(ValueError, match=f"{limit} queries"):
        SearchManyRequest(queries=["q"] * (limit + 1)).validate_limits(config)


@pytest.mark.parametrize("request_type", [SearchRequest, SearchManyRequest])
def test_mode_context_limit_is_private_and_preserves_zero(tmp_path: Path, request_type: type):
    path = tmp_path / "operator.yaml"
    path.write_text("search:\n  fast:\n    context_max_tokens: 17\n")
    config = load_config(path).config
    query = {"query": "q"} if request_type is SearchRequest else {"queries": ["q"]}
    request = request_type(**query, recall_level="fast")
    assert request.context_limit(config) == 17
    request._context_max_tokens = 0
    assert request.context_limit(config) == 0
    assert "_context_max_tokens" not in request.model_dump()
    assert "_context_max_tokens" not in request_type.model_json_schema()["properties"]
    for field in ("max_tokens", "max_context_tokens", "fact_max_tokens", "_context_max_tokens"):
        with pytest.raises(ValidationError, match="Extra inputs"):
            request_type(**query, **{field: 1})


@pytest.mark.parametrize("request_type", [SearchRequest, SearchManyRequest])
def test_chunks_default_true_and_accepts_only_json_booleans(request_type):
    query = {"query": "q"} if request_type is SearchRequest else {"queries": ["q"]}
    for include in ({}, {"chunks": True}):
        assert request_type(**query, include=include).include.chunks is True
    assert request_type(**query).include.chunks is True
    assert request_type(**query, include={"chunks": False}).include.chunks is False
    for chunks in (None, "true", "false", 0, 1, [], {}, {"max_tokens": 10}):
        with pytest.raises(ValidationError):
            request_type(**query, include={"chunks": chunks})
    with pytest.raises(ValidationError):
        request_type(**query, include=None)


def test_chronological_resource_order_is_explicit_and_scoped_to_direct_recall():
    body = {"user_id": "u", "query": "Most recent report"}
    assert RecallRequest(**body).order_by == "relevance"
    options = {"order_by": "source_updated_at_desc", "resource_labels": ["series:a", "report"]}
    request = RecallRequest(**body, **options)
    assert request.resource_labels == ["series:a", "report"]
    assert request.order_by == "source_updated_at_desc"
    for extra in (
        {"resource_labels": ["series:a"]},
        {"order_by": "latest"},
        {**options, "include": {"chunks": False}},
        {**options, "include": {"ranked_pages": True}},
        {**options, "resource_labels": []},
        {**options, "resource_labels": [" "]},
        {**options, "resource_labels": ["a,b"]},
        {**options, "resource_labels": ["a"] * 33},
        {
            **options,
            "time_basis": "updated",
            "time_window": {"start": "2026-02-01T00:00:00Z", "end": "2026-03-01T00:00:00Z"},
        },
    ):
        with pytest.raises(ValidationError):
            RecallRequest(**body, **extra)
    with pytest.raises(ValidationError):
        SearchManyRequest(queries=["example"], **options)
