"""Natural-language time in the public recall service."""

from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier, BrokenBarrierError, Event
from types import SimpleNamespace

import pytest

from oam.config import load_config
from oam.contracts.search import SearchRequest
from oam.models.runtime import Usage
from oam.retrieval.algorithms import TemporalEdge, TemporalExpansion, TemporalNode
from oam.retrieval.query_time import infer_query_time
from oam.retrieval.service import RecallService, RecallUnavailable

CONFIG = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
# These repository fakes isolate time/source mechanics from relevance selection.
CONFIG = CONFIG.model_copy(
    update={
        "search": CONFIG.search.model_copy(
            update={
                "adjacent_user_context": False,
                "partial_match_gate": "off",
            }
        )
    }
)


class DatedRepository:
    def __init__(self, request):
        self.request = request
        self.rows = {
            "old": {"year": 2024, "text": "Apple harvest was good."},
            "new": {"year": 2025, "text": "Apple harvest was good."},
        }

    def user_state(self):
        return {
            "index_generation_id": "generation",
            "readiness": "ready",
            "parse_partial": False,
            "policy_epoch": 0,
        }

    def temporal_matches(self, unit_ids):
        window = self.request.time_window
        return tuple(
            name
            for name in unit_ids
            if window.start <= datetime(self.rows[name]["year"], 9, 23, tzinfo=UTC) < window.end
        )

    def lexical(self, query, limit):
        return [{"unit_id": name} for name in tuple(self.rows)[:limit]]

    def anchors(self, query, limit):
        return []

    def dense(self, vector, limit):
        return [
            {
                "unit_id": name,
                "kind": "passage",
                "score": 0.8,
                "source_id": name,
                "source_version": 1,
                "passage_id": name,
            }
            for name in tuple(self.rows)[:limit]
        ]

    def personal_evidence(self, vector, limit):
        return []

    def related_user_fact(self, unit_ids):
        return None

    def temporal_nodes(self, unit_ids, vector):
        return []

    def temporal_candidates(self, vector, limit):
        return ()

    def ordinary(
        self, seeds, vector, *, include_semantic=True, include_entities=True, include_causal=True
    ):
        return (), {}

    def valid_paths(self, paths, vector):
        return paths

    def temporal_neighbors_batch(self, source_ids, vector, limit):
        return {source_id: () for source_id in source_ids}

    def hydrate(self, unit_ids):
        return [
            {
                "unit_id": name,
                "kind": "passage",
                "origin": "memory",
                "text": self.rows[name]["text"],
                "citations": [],
                "time_evidence": [],
                "locator": {},
            }
            for name in unit_ids
        ]

    def record_trace(self, trace_id, policy_epoch, decisions, result):
        assert policy_epoch == 0
        assert decisions["query_hash"]
        assert decisions["fusion"][0]["contributions"]
        assert decisions["packing"]["selected_ids"] == [item["unit_id"] for item in result["items"]]
        return trace_id


class DatedService(RecallService):
    @contextmanager
    def _repository(self, authority, request, deadline):
        yield DatedRepository(request)


@pytest.mark.parametrize(
    "configured,explicit,expected,budget",
    [
        ("fast", None, "fast", 8000),
        ("deep", None, "deep", 16000),
        ("normal", "fast", "fast", 8000),
        ("fast", "normal", "normal", 12000),
    ],
)
def test_direct_recall_uses_resolved_mode_for_retrieval_and_context(
    configured, explicit, expected, budget
):
    config = CONFIG.model_copy(
        update={"search": CONFIG.search.model_copy(update={"default_recall_level": configured})}
    )
    options = {} if explicit is None else {"recall_level": explicit}
    result = DatedService(config, None, EmbeddingOnly(), generation_id="generation").search(
        object(), SearchRequest(query="Apple harvest", **options)
    )

    assert result["diagnostics"]["recall_level"] == expected
    assert result["diagnostics"]["context_budget"]["limit"] == budget
    assert result["context"]
    assert result["context_tokens"] <= budget


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize("source", ["config", "request"])
@pytest.mark.parametrize(
    "budget,max_results,stop,chain_length",
    [
        (2, 96, "node_budget", 3),
        (4, 1, "frontier_exhausted", 3),
        (300, 96, "frontier_exhausted", 100),
    ],
)
def test_temporal_traversal_uses_mode_budget_independently_of_result_limit(
    tmp_path, mode, source, budget, max_results, stop, chain_length
):
    import yaml

    path = tmp_path / "override.yaml"
    overrides = {"temporal_nodes": budget, "max_results": max_results}
    path.write_text(
        yaml.safe_dump(
            {
                "search": {
                    "adjacent_user_context": False,
                    "partial_match_gate": "off",
                    mode: overrides if source == "config" else {},
                }
            }
        )
    )
    config = load_config(path).config
    names = ["old", *(f"step_{i}" for i in range(1, chain_length))]
    nodes = {name: TemporalNode(name, 0.8, datetime(2024, 7, 1, tzinfo=UTC)) for name in names}

    class ChainRepository(DatedRepository):
        def __init__(self, request):
            super().__init__(request)
            self.rows.update({name: {"year": 2024, "text": name} for name in names[1:]})

        def lexical(self, query, limit):
            return [{"unit_id": "new"}]

        def dense(self, vector, limit):
            return [{"unit_id": "new", "kind": "passage", "score": 0.8}]

        def temporal_nodes(self, unit_ids, vector):
            return ()

        def temporal_candidates(self, vector, limit):
            return (nodes["old"],)

        def temporal_neighbors_batch(self, source_ids, vector, limit):
            edges = {
                parent: (TemporalEdge(nodes[child], 1.0, "temporal"),)
                for parent, child in zip(names, names[1:], strict=False)
            }
            return {source_id: edges.get(source_id, ()) for source_id in source_ids}

    class ChainService(DatedService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield ChainRepository(request)

    result = ChainService(config, None, EmbeddingOnly(), generation_id="generation").search(
        object(),
        SearchRequest(
            query="apple harvest in 2024",
            recall_level=mode,
            overrides=overrides if source == "request" else {},
        ),
    )

    assert result["diagnostics"]["temporal_stop"] == stop
    assert result["diagnostics"]["search_config"]["temporal_nodes"] == budget
    assert result["diagnostics"]["search_config"]["max_results"] == max_results
    assert len(result["items"]) <= max_results


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize("existing_seed", [False, True])
def test_window_pool_preserves_disconnected_evidence_with_existing_time_matches(
    mode, existing_seed
):
    query = "equipment maintenance in 2024"

    class WindowRepository(DatedRepository):
        def __init__(self, request):
            super().__init__(request)
            self.rows["late"] = {"year": 2024, "text": "A replacement lens arrived in December."}

        def lexical(self, query, limit):
            return [{"unit_id": "old"}, {"unit_id": "new"}]

        def dense(self, vector, limit):
            return [{"unit_id": "old", "kind": "fact", "score": 0.8}]

        def temporal_nodes(self, unit_ids, vector):
            return (
                (TemporalNode("old", 0.8, datetime(2024, 9, 23, tzinfo=UTC)),)
                if existing_seed
                else ()
            )

        def temporal_candidates(self, vector, limit):
            return (TemporalNode("late", 0.7, datetime(2024, 12, 10, tzinfo=UTC)),)

        def hydrate(self, unit_ids):
            rows = super().hydrate(unit_ids)
            for row in rows:
                row["citations"] = [
                    {"source_id": row["unit_id"], "source_version": 1, "role": "user"}
                ]
            return rows

        def source_user_passage_ids(self, *args):
            return []

        def supported_fact_ids(self, *args):
            return []

    class WindowService(DatedService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield WindowRepository(request)

    class CompleteQueryEmbedding(EmbeddingOnly):
        def embed(self, texts, **kwargs):
            assert texts == (query,)
            return super().embed(texts, **kwargs)

    result = WindowService(
        CONFIG, None, CompleteQueryEmbedding(), generation_id="generation"
    ).search(object(), SearchRequest(include={"chunks": True}, query=query, recall_level=mode))

    items = {item["unit_id"]: item for item in result["items"]}
    assert set(items) == {"old", "new", "late"}
    assert items["late"]["text"] == "A replacement lens arrived in December."
    assert items["late"]["citations"] == [
        {"source_id": "late", "source_version": 1, "role": "user"}
    ]
    assert items["late"]["paths"] == [
        {"arm": "temporal", "relation": "time_match", "nodes": ["late"]}
    ]
    assert result["diagnostics"]["generative_calls"] == 0


@pytest.mark.parametrize("mode", ["fast", "normal", "deep"])
@pytest.mark.parametrize("existing", ["none", "matched", "seed", "failed"])
def test_temporal_window_pool_is_independent_of_direct_matches_and_roots(mode, existing):
    calls = []

    class RecoveryRepository(DatedRepository):
        def lexical(self, query, limit):
            return [{"unit_id": "new"}]

        def dense(self, vector, limit):
            return [{"unit_id": "new", "kind": "fact", "score": 0.8}]

        def temporal_matches(self, unit_ids):
            return ("old",) if existing == "matched" else ()

        def temporal_nodes(self, unit_ids, vector):
            if existing == "failed":
                raise RuntimeError("temporal qualification failed")
            return (
                (TemporalNode("old", 0.8, datetime(2024, 9, 23, tzinfo=UTC)),)
                if existing == "seed"
                else ()
            )

        def temporal_candidates(self, vector, limit):
            assert existing != "failed"
            assert self.request.query == "apple harvest in 2024"
            assert limit == getattr(CONFIG.search, mode).channel_candidates
            calls.append("recovery")
            return (TemporalNode("old", 0.8, datetime(2024, 9, 23, tzinfo=UTC)),)

    class RecoveryService(DatedService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield RecoveryRepository(request)

    result = RecoveryService(CONFIG, None, EmbeddingOnly(), generation_id="generation").search(
        object(),
        SearchRequest(
            include={"chunks": True},
            query="apple harvest in 2024",
            recall_level=mode,
            allow_partial=existing == "failed",
        ),
    )

    assert calls == ([] if existing == "failed" else ["recovery"])
    if existing in {"none", "matched"}:
        old = next(item for item in result["items"] if item["unit_id"] == "old")
        assert old["paths"][0]["arm"] == "temporal"
    assert result["diagnostics"]["generative_calls"] == 0
    assert result["diagnostics"]["degraded"] == (["temporal"] if existing == "failed" else [])


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize("allow_partial", [False, True])
def test_window_pool_failure_does_not_publish_existing_temporal_votes(mode, allow_partial):
    class FailedPoolRepository(DatedRepository):
        def dense(self, vector, limit):
            return [{"unit_id": "old", "kind": "fact", "score": 0.8}]

        def temporal_nodes(self, unit_ids, vector):
            return (TemporalNode("old", 0.8, datetime(2024, 9, 23, tzinfo=UTC)),)

        def temporal_candidates(self, vector, limit):
            raise RuntimeError("window pool unavailable")

    class FailedPoolService(DatedService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield FailedPoolRepository(request)

    service = FailedPoolService(CONFIG, None, EmbeddingOnly(), generation_id="generation")
    request = SearchRequest(
        include={"chunks": True},
        query="apple harvest in 2024",
        recall_level=mode,
        allow_partial=allow_partial,
    )
    if not allow_partial:
        with pytest.raises(RecallUnavailable, match="temporal stage failed"):
            service.search(object(), request)
        return

    result = service.search(object(), request)
    assert {item["unit_id"] for item in result["items"]} == {"old", "new"}
    assert result["diagnostics"]["partial"] is True
    assert result["diagnostics"]["degraded"] == ["temporal"]
    assert "temporal" not in result["diagnostics"]["executed_arms"]
    assert all(not item["paths"] for item in result["items"])
    assert result["diagnostics"]["generative_calls"] == 0


def test_recall_rejects_policy_change_after_hydration():
    class ChangedRepository(DatedRepository):
        def user_state(self):
            state = super().user_state()
            state["policy_epoch"] = service.epoch
            return state

        def hydrate(self, unit_ids):
            result = super().hydrate(unit_ids)
            service.epoch = 1
            return result

        def record_trace(self, trace_id, policy_epoch, decisions, result):
            return policy_epoch == service.epoch

    class ChangedService(RecallService):
        epoch = 0

        @contextmanager
        def _repository(self, authority, request, deadline):
            yield ChangedRepository(request)

    service = ChangedService(CONFIG, None, EmbeddingOnly(), generation_id="generation")

    with pytest.raises(RecallUnavailable, match="policy"):
        service.search(
            object(), SearchRequest(include={"chunks": True}, query="apple", recall_level="fast")
        )


class EmbeddingOnly:
    def embed(self, texts, **kwargs):
        return SimpleNamespace(vectors=((0.1,),), usage=Usage(coverage="complete"))


def test_fast_binding_alone_does_not_call_a_reranker():
    values = CONFIG.model_dump(mode="json")
    values["models"]["reranker"] = {
        "protocol": "openai_compatible",
        "model": "unused-scorer",
        "endpoint_env": "UNUSED_SCORER_ENDPOINT",
        "capabilities": ["rerank"],
    }
    config = type(CONFIG).model_validate(values)

    class NoScoring(EmbeddingOnly):
        def rerank(self, *args, **kwargs):
            pytest.fail("fast retrieval must not invoke a scoring model")

    result = DatedService(config, None, NoScoring(), generation_id="generation").search(
        object(), SearchRequest(query="Apple harvest", recall_level="fast")
    )
    assert {item["unit_id"] for item in result["items"]} == {"old", "new"}
    assert "rerank" not in result["diagnostics"]["executed_stages"]
    assert "rerank" in result["diagnostics"]["omitted_stages"]


@pytest.mark.parametrize(
    "query",
    [
        "apple harvest in 2025",
        "2025年苹果收成",
        "2025年のりんご収穫",
        "apple harvest last year",
        "去年苹果收成",
        "去年のりんご収穫",
        "apple harvest 1 year ago",
    ],
)
def test_fast_recall_ranks_date_match_without_excluding_ordinary_candidates(query):
    service = DatedService(CONFIG, None, EmbeddingOnly(), generation_id="generation")

    result = service.search(
        object(),
        SearchRequest(
            include={"chunks": True},
            query=query,
            recall_level="fast",
            reference_time="2026-09-23T12:00:00Z",
        ),
    )

    assert [item["unit_id"] for item in result["items"]] == ["new", "old"]
    assert result["items"][0]["paths"][0]["arm"] == "temporal"
    assert result["diagnostics"]["generative_calls"] == 0


def test_recall_returns_a_recorded_trace_identity():
    service = DatedService(CONFIG, None, EmbeddingOnly(), generation_id="generation")

    result = service.search(
        object(), SearchRequest(include={"chunks": True}, query="apple", recall_level="fast")
    )

    assert result["trace_id"].startswith("trace_")


def test_explicit_window_overrides_date_in_query():
    service = DatedService(CONFIG, None, EmbeddingOnly(), generation_id="generation")
    request = SearchRequest(
        include={"chunks": True},
        query="apple harvest in 2025",
        recall_level="fast",
        time_basis="event",
        time_window={"start": "2024-01-01T00:00:00Z", "end": "2025-01-01T00:00:00Z"},
    )

    result = service.search(object(), request)

    assert [item["unit_id"] for item in result["items"]] == ["old", "new"]
    assert result["diagnostics"]["query_time"]["status"] == "explicit"


def test_normal_keeps_temporal_rank_and_out_of_window_direct_evidence():
    service = DatedService(
        CONFIG, SimpleNamespace(max_size=1), EmbeddingOnly(), generation_id="generation"
    )
    request = SearchRequest(
        include={"chunks": True},
        query="apple harvest in 2025",
        recall_level="normal",
        reference_time="2026-09-23T12:00:00Z",
    )

    result = service.search(object(), request)

    assert [item["unit_id"] for item in result["items"]] == ["new", "old"]
    assert result["diagnostics"]["executed_arms"] == [
        "lexical",
        "dense",
        "temporal",
    ]
    assert result["diagnostics"]["graph"] == "corroborated"


@pytest.mark.parametrize("pool_size", [1, 2, 3])
def test_normal_schedules_graph_and_temporal_reads_within_pool_limit(pool_size):
    both_reads = Barrier(2, timeout=1)
    graph_finished = Event()

    class OverlapRepository(DatedRepository):
        def dense(self, vector, limit):
            return [{**row, "kind": "fact"} for row in super().dense(vector, limit)]

        def ordinary(self, seeds, vector, **kwargs):
            if pool_size == 3:
                try:
                    both_reads.wait()
                except BrokenBarrierError:
                    pytest.fail("graph and temporal reads did not overlap")
            result = super().ordinary(seeds, vector, **kwargs)
            graph_finished.set()
            return result

        def temporal_matches(self, unit_ids):
            if pool_size == 3:
                both_reads.wait()
            else:
                assert graph_finished.is_set(), "a small pool must run graph first"
            return super().temporal_matches(unit_ids)

    class OverlapService(DatedService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield OverlapRepository(request)

    service = OverlapService(
        CONFIG, SimpleNamespace(max_size=pool_size), EmbeddingOnly(), generation_id="generation"
    )
    result = service.search(
        object(),
        SearchRequest(
            query="apple harvest in 2025",
            recall_level="normal",
            overrides={"entity_semantic_graph": "light"},
        ),
    )

    assert [item["unit_id"] for item in result["items"]] == ["new", "old"]
    assert result["diagnostics"]["executed_arms"] == ["lexical", "dense", "graph", "temporal"]
    assert not result["diagnostics"]["degraded"]


def test_ambiguous_query_retains_ordinary_recall_with_diagnostic():
    service = DatedService(CONFIG, None, EmbeddingOnly(), generation_id="generation")
    request = SearchRequest(
        include={"chunks": True},
        query="Compare apple harvest in 2024 and 2025",
        recall_level="fast",
    )

    result = service.search(object(), request)

    assert [item["unit_id"] for item in result["items"]] == ["old", "new"]
    assert result["diagnostics"]["query_time"]["status"] == "ambiguous_time_expression"
    assert "temporal" in result["diagnostics"]["omitted_stages"]


def test_context_reports_native_tokens_of_complete_rendered_blocks():
    import tiktoken

    service = DatedService(CONFIG, None, EmbeddingOnly(), generation_id="generation")
    result = service.search(
        object(),
        SearchRequest(include={"chunks": True}, query="apple", recall_level="fast"),
    )
    assert result["tokenizer"] == "o200k_base"
    assert result["context_tokens"] == len(
        tiktoken.get_encoding("o200k_base").encode_ordinary(result["context"])
    )
    assert len(result["items"]) == 2


def test_query_budget_uses_unicode_estimate():
    config = CONFIG.model_copy(
        update={"search": CONFIG.search.model_copy(update={"max_query_tokens": 2})}
    )
    service = DatedService(config, None, EmbeddingOnly(), generation_id="generation")
    with pytest.raises(ValueError, match="query exceeds"):
        service.search(
            object(), SearchRequest(include={"chunks": True}, query="甲乙", recall_level="fast")
        )


@pytest.mark.parametrize(
    "query,expected_start,expected_end",
    [
        ("March 1, 2025 harvest", "2025-03-01T00:00:00+00:00", "2025-03-02T00:00:00+00:00"),
        ("昨年の収穫", "2025-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        ("再来週の予定", "2026-10-05T00:00:00+00:00", "2026-10-12T00:00:00+00:00"),
        ("2025-09-23 14:30 harvest", "2025-09-23T14:30:00+00:00", "2025-09-23T14:31:00+00:00"),
        ("2025-09-23T14:30:45Z harvest", "2025-09-23T14:30:45+00:00", "2025-09-23T14:30:46+00:00"),
        ("2025年9月23日14時30分の収穫", "2025-09-23T14:30:00+00:00", "2025-09-23T14:31:00+00:00"),
    ],
)
def test_query_time_uses_exact_calendar_precision(query, expected_start, expected_end):
    parsed = infer_query_time(query, datetime(2026, 9, 23, tzinfo=UTC), "UTC")

    assert parsed.window.start.isoformat() == expected_start
    assert parsed.window.end.isoformat() == expected_end


@pytest.mark.parametrize(
    "expression,expected_start,expected_end",
    [
        ("last  week", "2026-09-14T00:00:00+00:00", "2026-09-21T00:00:00+00:00"),
        ("this\nmonth", "2026-09-01T00:00:00+00:00", "2026-10-01T00:00:00+00:00"),
        ("next\tyear", "2027-01-01T00:00:00+00:00", "2028-01-01T00:00:00+00:00"),
    ],
)
def test_relative_dates_accept_whitespace_and_preserve_source_expression(
    expression, expected_start, expected_end
):
    parsed = infer_query_time(
        f"What happened {expression}?", datetime(2026, 9, 23, tzinfo=UTC), "UTC"
    )

    assert parsed.status == "inferred"
    assert parsed.window.start.isoformat() == expected_start
    assert parsed.window.end.isoformat() == expected_end
    assert parsed.expression == expression


def test_local_day_bounds_convert_separately_across_daylight_saving_change():
    parsed = infer_query_time(
        "2025-03-09 appointments",
        datetime(2025, 3, 10, tzinfo=UTC),
        "America/Los_Angeles",
    )

    assert parsed.window.start.isoformat() == "2025-03-09T08:00:00+00:00"
    assert parsed.window.end.isoformat() == "2025-03-10T07:00:00+00:00"


def test_person_name_without_date_signal_stays_unfiltered():
    parsed = infer_query_time(
        "May preferred the apple harvest", datetime(2026, 9, 23, tzinfo=UTC), "UTC"
    )

    assert parsed.status == "no_time_expression"
    assert parsed.window is None


@pytest.mark.parametrize(
    "query",
    ["harvest 2025-09-23T25:30", "2025年9月23日25時30分の収穫"],
)
def test_invalid_recognized_clock_time_does_not_broaden_to_whole_day(query):
    parsed = infer_query_time(query, datetime(2026, 9, 23, tzinfo=UTC), "UTC")
    assert parsed.window is None
    assert parsed.status == "invalid_time_expression"


def test_ambiguous_query_date_returns_diagnostic_without_a_window():
    parsed = infer_query_time("harvest in 2024 and 2025", datetime(2026, 9, 23, tzinfo=UTC), "UTC")
    assert parsed.window is None
    assert parsed.status == "ambiguous_time_expression"


def test_fast_temporal_deadline_cannot_report_complete_recall(monkeypatch):
    monkeypatch.setattr(
        "oam.retrieval.service.temporal_spread",
        lambda *args, **kwargs: TemporalExpansion((), "deadline"),
    )
    service = DatedService(CONFIG, None, EmbeddingOnly(), generation_id="generation")

    with pytest.raises(RecallUnavailable, match="temporal"):
        service.search(
            object(),
            SearchRequest(
                include={"chunks": True}, query="apple harvest in 2025", recall_level="fast"
            ),
        )

    partial = service.search(
        object(),
        SearchRequest(
            include={"chunks": True},
            query="apple harvest in 2025",
            recall_level="fast",
            allow_partial=True,
        ),
    )
    assert {item["unit_id"] for item in partial["items"]} == {"new", "old"}
    assert partial["diagnostics"]["temporal_stop"] == "deadline"
    assert "temporal_deadline" in partial["diagnostics"]["degraded"]


@pytest.mark.parametrize("allow_partial", [False, True])
@pytest.mark.parametrize("windowed", [False, True])
def test_normal_graph_failure_obeys_partial_policy(allow_partial, windowed):
    temporal_started, temporal_released = Event(), Event()

    class FailedGraphRepository(DatedRepository):
        used_for_temporal = False

        def dense(self, vector, limit):
            return [{**row, "kind": "fact"} for row in super().dense(vector, limit)]

        def ordinary(
            self,
            seeds,
            vector,
            *,
            include_semantic=True,
            include_entities=True,
            include_causal=True,
        ):
            if windowed:
                assert temporal_started.wait(timeout=1), "expected an active temporal read"
            raise RuntimeError("expansion failed")

        def temporal_matches(self, unit_ids):
            self.used_for_temporal = True
            temporal_started.set()
            raise ValueError("temporal expansion failed")

    class FailedGraphService(RecallService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            repository = FailedGraphRepository(request)
            try:
                yield repository
            finally:
                if repository.used_for_temporal:
                    temporal_released.set()

    service = FailedGraphService(
        CONFIG, SimpleNamespace(max_size=3), EmbeddingOnly(), generation_id="generation"
    )
    request = SearchRequest(
        include={"chunks": True},
        query="apple harvest in 2025" if windowed else "apple",
        recall_level="normal",
        overrides={"entity_semantic_graph": "light"},
        allow_partial=allow_partial,
    )
    if allow_partial:
        result = service.search(object(), request)
        assert [item["unit_id"] for item in result["items"]] == ["old", "new"]
        expected_degraded = ["graph", "temporal"] if windowed else ["graph"]
        assert result["diagnostics"]["degraded"] == expected_degraded
        assert result["diagnostics"]["executed_arms"] == ["lexical", "dense"]
    else:
        with pytest.raises(RecallUnavailable, match="graph stage failed"):
            service.search(object(), request)
    assert temporal_released.is_set() == windowed


def test_fatal_graph_error_stops_temporal_before_its_next_read(monkeypatch):
    temporal_started, temporal_stopped, next_temporal_read = Event(), Event(), Event()
    monkeypatch.setattr("oam.retrieval.service.Event", lambda: temporal_stopped, raising=False)

    class InterruptedRepository(DatedRepository):
        def dense(self, vector, limit):
            return [{**row, "kind": "fact"} for row in super().dense(vector, limit)]

        def ordinary(self, seeds, vector, **kwargs):
            assert temporal_started.wait(timeout=1), "expected an active temporal read"
            raise PermissionError("graph authorization changed")

        def temporal_matches(self, unit_ids):
            temporal_started.set()
            temporal_stopped.wait(timeout=0.5)
            return super().temporal_matches(unit_ids)

        def temporal_nodes(self, unit_ids, vector):
            next_temporal_read.set()
            return super().temporal_nodes(unit_ids, vector)

    class InterruptedService(DatedService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield InterruptedRepository(request)

    service = InterruptedService(
        CONFIG, SimpleNamespace(max_size=3), EmbeddingOnly(), generation_id="generation"
    )
    request = SearchRequest(
        query="apple harvest in 2025",
        recall_level="normal",
        overrides={"entity_semantic_graph": "light"},
    )
    with pytest.raises(PermissionError, match="graph authorization changed"):
        service.search(object(), request)
    assert not next_temporal_read.is_set()


class SupportedFactsRepository(DatedRepository):
    def source_passage_locators(self, source_ids):
        return [
            {
                "unit_id": f"body_{name}",
                "passage_id": f"body_{name}",
                "source_id": name,
                "source_version": 1,
                "locator": {"role": "user", "message_index": 0},
            }
            for name in source_ids
        ]

    def hydrate(self, unit_ids):
        rows = []
        for unit_id in unit_ids:
            owner = unit_id.removeprefix("body_")
            text = self.rows.get(owner, {}).get("text", owner)
            rows.append(
                {
                    "unit_id": unit_id,
                    "kind": "passage" if unit_id.startswith("body_") else "fact",
                    "origin": "memory",
                    "text": text,
                    "citations": [
                        {
                            "source_id": owner,
                            "source_version": 1,
                            "passage_id": f"body_{owner}",
                            "span": {"quote": text},
                        }
                    ],
                    "time_evidence": [],
                    "locator": {"role": "user", "message_index": 0},
                }
            )
        return rows


class DirectEvidenceRepository(SupportedFactsRepository):
    def lexical(self, query, limit):
        return []

    def dense(self, vector, limit):
        return [{"unit_id": "z_direct", "kind": "fact", "score": 0.9}]

    def ordinary(
        self, seeds, vector, *, include_semantic=True, include_entities=True, include_causal=True
    ):
        return ("a_graph",), {}


class DirectEvidenceService(RecallService):
    @contextmanager
    def _repository(self, authority, request, deadline):
        yield DirectEvidenceRepository(request)


def test_normal_equal_arm_weights_use_stable_id_for_dense_graph_tie():
    equal_search = CONFIG.search.model_copy(
        update={
            "normal_arm_weights": CONFIG.search.normal_arm_weights.model_copy(update={"graph": 1.0})
        }
    )
    equal_config = CONFIG.model_copy(update={"search": equal_search})
    service = DirectEvidenceService(
        equal_config, SimpleNamespace(max_size=1), EmbeddingOnly(), generation_id="generation"
    )

    result = service.search(
        object(),
        SearchRequest(
            include={"chunks": False},
            query="apple",
            recall_level="normal",
            overrides={"entity_semantic_graph": "light"},
        ),
    )

    assert [item["unit_id"] for item in result["items"]] == ["a_graph", "z_direct"]
    assert result["diagnostics"]["executed_arms"] == ["lexical", "dense", "graph"]


class OverlappingGraphRepository(DirectEvidenceRepository):
    def lexical(self, query, limit):
        return [{"unit_id": "a_relevant", "score": 1.0}]

    def dense(self, vector, limit):
        return [
            {"unit_id": "z_seed", "kind": "fact", "score": 0.9},
            {"unit_id": "z_unrelated", "kind": "fact", "score": 0.2},
        ]

    def ordinary(
        self, seeds, vector, *, include_semantic=True, include_entities=True, include_causal=True
    ):
        assert seeds == ("z_seed",)
        return ("z_unrelated",), {}


class OverlappingGraphService(RecallService):
    @contextmanager
    def _repository(self, authority, request, deadline):
        yield OverlappingGraphRepository(request)


def test_graph_and_dense_each_vote_for_a_shared_candidate():
    service = OverlappingGraphService(
        CONFIG, SimpleNamespace(max_size=1), EmbeddingOnly(), generation_id="generation"
    )

    result = service.search(
        object(),
        SearchRequest(
            include={"chunks": False},
            query="apple",
            recall_level="normal",
            overrides={"entity_semantic_graph": "light"},
        ),
    )

    assert [item["unit_id"] for item in result["items"]][:2] == ["z_unrelated", "a_relevant"]
    expected_arms = ["lexical", "dense", "graph"]
    assert result["diagnostics"]["executed_arms"] == expected_arms


def test_normal_partial_embedding_failure_keeps_lexical_arm_weight():
    class FailedEmbedding:
        def embed(self, texts, **kwargs):
            raise RuntimeError("embedding unavailable")

    service = DatedService(CONFIG, None, FailedEmbedding(), generation_id="generation")

    result = service.search(
        object(),
        SearchRequest(
            include={"chunks": True}, query="apple", recall_level="normal", allow_partial=True
        ),
    )

    assert [item["unit_id"] for item in result["items"]] == ["old", "new"]
    assert result["diagnostics"]["executed_arms"] == ["lexical"]
    assert result["diagnostics"]["degraded"] == ["embedding"]


class ConversationRepository(DatedRepository):
    def lexical(self, query, limit):
        return [{"unit_id": "z_user"}, {"unit_id": "z_reply"}]

    def dense(self, vector, limit):
        return [
            {"unit_id": "a_noise", "kind": "fact", "score": 0.9},
            {"unit_id": "b_noise", "kind": "fact", "score": 0.8},
        ]

    def ordinary(
        self, seeds, vector, *, include_semantic=True, include_entities=True, include_causal=True
    ):
        return ("a_noise",), {}

    def hydrate(self, unit_ids):
        locators = {
            "z_user": {
                "source_id": "conversation",
                "source_version": 1,
                "role": "user",
                "message_index": 0,
            },
            "z_reply": {
                "source_id": "conversation",
                "source_version": 1,
                "role": "assistant",
                "message_index": 1,
            },
        }
        return [
            {
                "unit_id": unit_id,
                "kind": "passage",
                "origin": "memory",
                "text": unit_id,
                "citations": [],
                "time_evidence": [],
                "locator": locators.get(unit_id, {}),
            }
            for unit_id in unit_ids
        ]


class ConversationService(RecallService):
    @contextmanager
    def _repository(self, authority, request, deadline):
        yield ConversationRepository(request)


def test_normal_context_respects_fused_relevance_under_item_cap():
    config = CONFIG.model_copy(
        update={
            "search": CONFIG.search.model_copy(
                update={"normal": CONFIG.search.normal.model_copy(update={"max_results": 2})}
            )
        }
    )
    service = ConversationService(
        config, SimpleNamespace(max_size=1), EmbeddingOnly(), generation_id="generation"
    )

    result = service.search(
        object(),
        SearchRequest(
            include={"chunks": True},
            query="recommend something",
            recall_level="normal",
            overrides={"entity_semantic_graph": "light"},
        ),
    )

    assert [item["unit_id"] for item in result["items"]] == [
        "a_noise",
        "z_user",
    ]
    assert result["diagnostics"]["executed_arms"] == ["lexical", "dense", "graph"]


@pytest.mark.parametrize("mode,default_count", [("fast", 0), ("normal", 16), ("deep", 16)])
@pytest.mark.parametrize(
    "count,chunks", [(None, True), (None, False), (0, True), (2, False), (2, True), (128, True)]
)
def test_personal_evidence_context_by_preset_and_override(mode, default_count, count, chunks):
    query = "How should I organize my reading?"
    calls, traces = [], []

    class Repository(ConversationRepository):
        def personal_evidence(self, vector, limit):
            calls.append((vector, limit))
            return [{"unit_id": "a_noise"}, {"unit_id": "personal"}]

        def hydrate(self, unit_ids):
            rows = super().hydrate(unit_ids)
            for row in rows:
                if row["unit_id"] == "personal":
                    row["text"] = "I prefer wide margins for handwritten annotations."
                    row["locator"] = {"role": "user"}
            return rows

        def record_trace(self, trace_id, policy_epoch, decisions, result):
            traces.append(decisions)
            return super().record_trace(trace_id, policy_epoch, decisions, result)

    class Models(EmbeddingOnly):
        def embed(self, texts, **kwargs):
            assert texts == (query,)
            return super().embed(texts, **kwargs)

    class Service(RecallService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield Repository(request)

    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    service = Service(config, SimpleNamespace(max_size=1), Models(), generation_id="generation")
    result = service.search(
        object(),
        SearchRequest(
            query=query,
            recall_level=mode,
            include={"chunks": chunks},
            overrides={} if count is None else {"personal_evidence_candidates": count},
        ),
    )
    requested = default_count if count is None else count
    enabled = requested > 0 and chunks
    limit = min(requested, getattr(config.search, mode).channel_candidates)
    assert calls == ([((0.1,), limit)] if enabled else [])
    assert ("I prefer wide margins" in result["context"]) == enabled
    assert ("personal_evidence" in result["diagnostics"]["executed_arms"]) == enabled
    if enabled:
        assert traces[0]["arms"]["personal_evidence"] == ["personal"]
        candidate = next(row for row in traces[0]["fusion"] if row["unit_id"] == "personal")
        assert candidate["contributions"][0]["arm"] == "personal_evidence"


@pytest.mark.parametrize(
    "query,start,end,expression",
    [
        (
            "Summarize the workshop from 2024-08-01 to 2024-10-22.",
            "2024-08-01T00:00:00+00:00",
            "2024-10-23T00:00:00+00:00",
            "2024-08-01 to 2024-10-22",
        ),
        (
            "Track shipments FROM October 2024 UNTIL December 2024",
            "2024-10-01T00:00:00+00:00",
            "2025-01-01T00:00:00+00:00",
            "October 2024 UNTIL December 2024",
        ),
        (
            "Purchases between July 2024 and September 2024",
            "2024-07-01T00:00:00+00:00",
            "2024-10-01T00:00:00+00:00",
            "July 2024 and September 2024",
        ),
        (
            "Travel 2024-07-01–2024-07-29",
            "2024-07-01T00:00:00+00:00",
            "2024-07-30T00:00:00+00:00",
            "2024-07-01–2024-07-29",
        ),
        (
            "Employment from 2023 to 2025",
            "2023-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00",
            "2023 to 2025",
        ),
        (
            "总结2024年8月1日到2024年10月22日的采购",
            "2024-08-01T00:00:00+00:00",
            "2024-10-23T00:00:00+00:00",
            "2024年8月1日到2024年10月22日",
        ),
        (
            "2024年7月1日から2024年7月29日までの旅行",
            "2024-07-01T00:00:00+00:00",
            "2024-07-30T00:00:00+00:00",
            "2024年7月1日から2024年7月29日",
        ),
        (
            "Harvest 2024-07 to 2024-07",
            "2024-07-01T00:00:00+00:00",
            "2024-08-01T00:00:00+00:00",
            "2024-07 to 2024-07",
        ),
    ],
)
def test_explicit_calendar_range_includes_final_calendar_period(query, start, end, expression):
    parsed = infer_query_time(query, datetime(2026, 10, 13, tzinfo=UTC), "UTC")

    assert parsed.status == "inferred"
    assert parsed.window.start.isoformat() == start
    assert parsed.window.end.isoformat() == end
    assert parsed.expression == expression


def test_calendar_range_computes_both_local_boundaries_across_dst():
    parsed = infer_query_time(
        "Trips from 2025-03-08 to 2025-03-09",
        datetime(2026, 10, 13, tzinfo=UTC),
        "America/Los_Angeles",
    )

    assert parsed.window.start.isoformat() == "2025-03-08T08:00:00+00:00"
    assert parsed.window.end.isoformat() == "2025-03-10T07:00:00+00:00"


@pytest.mark.parametrize(
    "query",
    [
        "Compare 2024-07-01 and 2024-07-29",
        "Compare 2024-07-01 to 2024-07-29",
        "Compare 2024-07-01 till 2024-07-29",
        "Open on 2024-07-01 until 2024-07-29",
        "2024-10-22 to October 2024",
        "Travel on 2024-07-01 or 2024-07-29",
        "From 2024-07-29 to 2024-07-01",
        "From 2024-07-29 until 2024-07-01",
        "From 2024-08 to 2024-07",
        "From 2024-07-01 to 2024-07-29, compared with 2025-01-01",
        "Between 2024-07-01 and 2024-07-29 or 2024-08-01",
        "2024年7月1日から2024年7月29日の予定",
        "2024-07-01T10:00Z to 2024-07-01T11:00Z",
        "2024-07-01T10:00Z to 2024-07-01T10:00Z",
        "From 2024-07-01 till 2024-07-29T10:00Z",
        "last month to this month",
        "From last month until this month",
    ],
)
def test_unrelated_or_unsupported_ranges_do_not_create_a_window(query):
    parsed = infer_query_time(query, datetime(2026, 10, 13, tzinfo=UTC), "UTC")

    assert parsed.window is None
    assert parsed.status == "ambiguous_time_expression"


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize("connector", ["to", "till", "until"])
def test_calendar_range_recall_preserves_query_and_outside_evidence(mode, connector):
    query = f"Apple harvest from 2025-09-01 {connector} 2025-09-30"

    class RecordingEmbedding(EmbeddingOnly):
        def embed(self, texts, **kwargs):
            assert texts == (query,)
            return super().embed(texts, **kwargs)

    service = DatedService(CONFIG, None, RecordingEmbedding(), generation_id="generation")
    result = service.search(
        object(), SearchRequest(include={"chunks": True}, query=query, recall_level=mode)
    )

    assert result["diagnostics"]["query_time"]["window"] == {
        "start": "2025-09-01T00:00:00Z",
        "end": "2025-10-01T00:00:00Z",
    }
    assert result["diagnostics"]["query_time"]["basis"] == "event"
    assert "temporal" in result["diagnostics"]["executed_arms"]
    assert result["items"][0]["unit_id"] == "new"
    assert {item["unit_id"] for item in result["items"]} == {"new", "old"}
    assert result["diagnostics"]["generative_calls"] == 0
    assert result["diagnostics"]["degraded"] == []
