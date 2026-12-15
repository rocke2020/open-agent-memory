"""Causal traversal is independent of entity/semantic and temporal retrieval."""

from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from test_fast_graph import CausalRepository, CausalService
from test_query_time_recall import EmbeddingOnly, SupportedFactsRepository

from oam.auth.credentials import AuthorizedUser
from oam.config import ModelsConfig, load_config
from oam.contracts.search import SearchRequest
from oam.indexing.identity import index_generation
from oam.paths import default_config_path
from oam.retrieval.repository import RecallRepository
from oam.retrieval.service import RecallService


def configuration(tmp_path, mode, graph, causal):
    path = tmp_path / "independent.yaml"
    path.write_text(
        f"search:\n  causal_graph: {str(causal).lower()}\n"
        f'  {mode}:\n    entity_semantic_graph: "{graph}"\n'
    )
    return load_config(path).config


class IndependentRepository(SupportedFactsRepository):
    def __init__(self, request, calls):
        super().__init__(request)
        self.calls = calls

    def lexical(self, query, limit):
        return [{"unit_id": "seed"}]

    def dense(self, vector, limit):
        return [{"unit_id": "seed", "kind": "fact", "score": 1.0}]

    def fast_graph(self, seeds, vector, *, include_entities=True, include_causal=False):
        return self.ordinary(
            seeds,
            vector,
            include_semantic=False,
            include_entities=include_entities,
            include_causal=include_causal,
        )

    def ordinary(
        self, seeds, vector, *, include_semantic=True, include_entities=True, include_causal=True
    ):
        self.calls.append((include_entities, include_semantic, include_causal))
        return tuple(
            node
            for node, enabled in (
                ("entity", include_entities),
                ("semantic", include_semantic),
                ("cause", include_causal),
            )
            if enabled
        ), {}


class IndependentService(RecallService):
    def __init__(self, config):
        super().__init__(config, None, EmbeddingOnly(), generation_id="generation")
        self.calls = []

    @contextmanager
    def _repository(self, authority, request, deadline):
        yield IndependentRepository(request, self.calls)


@pytest.mark.parametrize("mode", ["fast", "normal", "deep"])
@pytest.mark.parametrize("graph", ["off", "light", "full", "corroborated"])
@pytest.mark.parametrize("causal", [False, True])
def test_independent_controls_reach_the_actual_answer_context(tmp_path, mode, graph, causal):
    config = configuration(tmp_path, mode, graph, causal)
    service = IndependentService(config)
    result = service.search(
        object(), SearchRequest(query="history", recall_level=mode, include={"chunks": False})
    )
    expected = {"seed"}
    if graph in ("light", "full"):
        expected.add("entity")
    if graph == "full":
        expected.add("semantic")
    if causal:
        expected.add("cause")
    assert {item["unit_id"] for item in result["items"]} == expected
    assert result["diagnostics"]["graph"] == graph
    assert result["diagnostics"]["causal_graph"] is causal
    assert result["diagnostics"]["search_config"]["causal_graph"] is causal
    assert ("graph" in result["diagnostics"]["executed_arms"]) is (
        graph in ("light", "full") or causal
    )


@pytest.mark.parametrize("override", [False, True])
def test_fast_override_does_not_override_causal_control(tmp_path, override):
    service = IndependentService(configuration(tmp_path, "fast", "full", True))
    result = service.search(
        object(),
        SearchRequest(
            query="history", recall_level="fast", fast_graph=override, include={"chunks": False}
        ),
    )
    expected = {"seed", "cause", "entity"} if override else {"seed", "cause"}
    assert {item["unit_id"] for item in result["items"]} == expected


def test_causal_only_preserves_the_larger_graph_seed_pool(tmp_path, monkeypatch):
    config = configuration(tmp_path, "fast", "off", True)
    tier = config.search.fast.model_copy(update={"channel_candidates": 1})
    config = config.model_copy(
        update={"search": config.search.model_copy(update={"fast": tier, "graph_seed_max": 3})}
    )

    def dense(repository, vector, limit):
        assert limit == 3
        return [{"unit_id": f"seed{i}", "kind": "fact", "score": 1.0} for i in range(limit)]

    def causal(repository, seeds, vector, **selection):
        assert seeds == ("seed0", "seed1", "seed2")
        assert selection == {"include_entities": False, "include_causal": True}
        return ("cause",), {}

    monkeypatch.setattr(IndependentRepository, "dense", dense)
    monkeypatch.setattr(IndependentRepository, "fast_graph", causal)
    result = IndependentService(config).search(
        object(), SearchRequest(query="history", recall_level="fast", include={"chunks": False})
    )
    assert "cause" in {item["unit_id"] for item in result["items"]}


class CapturedRepository(RecallRepository):
    def __init__(self, config, request):
        self.config, self.request = config, request
        self.authority = SimpleNamespace(tenant_id="tenant", user_id="user")
        self._has_insights = False
        self.time_parameters, self.statements = {}, []

    def _execute(self, sql, parameters=()):
        self.statements.append(sql)
        return []


@pytest.mark.parametrize("causal", [False, True])
@pytest.mark.parametrize("source", ["config", "request"])
def test_temporal_search_keeps_temporal_edges_and_optionally_causal_edges(tmp_path, causal, source):
    config = configuration(tmp_path, "fast", "off", causal if source == "config" else not causal)
    request = SearchRequest(
        query="history",
        recall_level="fast",
        overrides={"causal_graph": causal} if source == "request" else {},
        time_basis="mentioned",
        time_window={"start": "2025-01-01T00:00:00Z", "end": "2025-02-01T00:00:00Z"},
    )
    repository = CapturedRepository(config, request)
    repository.temporal_neighbors_batch(("seed",), (1.0,), 4)
    repository.valid_paths(
        {"target": [{"arm": "temporal", "nodes": ["seed", "target"], "edge_ids": ["edge"]}]},
        (1.0,),
    )
    edge_statements = [sql for sql in repository.statements if "edge_id" in sql]
    assert len(edge_statements) == 2
    assert all("temporal_links" in sql for sql in edge_statements)
    assert all(("FROM unit_links" in sql) is causal for sql in edge_statements)


@pytest.mark.parametrize("entities", [False, True])
@pytest.mark.parametrize("causal", [False, True])
def test_disabled_graph_branches_are_absent_from_sql(tmp_path, entities, causal):
    config = configuration(tmp_path, "fast", "full" if entities else "off", causal)
    repository = CapturedRepository(config, SearchRequest(query="history", recall_level="fast"))
    repository.ordinary(
        ("seed",),
        (1.0,),
        include_entities=entities,
        include_semantic=entities,
        include_causal=causal,
    )
    sql = "\n".join(repository.statements)
    assert ("causal_rows" in sql) is causal
    assert ("first_edges" in sql) is causal
    assert ("entity_candidates" in sql) is entities
    assert ("semantic_rows" in sql) is entities
    if not causal:
        assert "caused_by" not in sql
    if not entities:
        assert "unit_entities" not in sql and "entity_name_support" not in sql


def selected_config(mode, causal):
    config = load_config(default_config_path()).config
    tier = getattr(config.search, mode).model_copy(update={"entity_semantic_graph": "off"})
    search = config.search.model_copy(update={mode: tier, "causal_graph": causal})
    return config.model_copy(update={"search": search})


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize("causal", [False, True])
def test_query_flag_gates_ordinary_and_temporal_causal_sql(mode, causal):
    repository = object.__new__(RecallRepository)
    repository.config = selected_config(mode, causal)
    repository.request = SearchRequest(
        query="why move",
        recall_level=mode,
        time_basis="event",
        time_window={
            "start": datetime(2026, 1, 1, tzinfo=UTC),
            "end": datetime(2027, 1, 1, tzinfo=UTC),
        },
    )
    repository.time_parameters = {}
    repository._eligible = lambda **kwargs: "WITH filtered AS (SELECT 1) "
    queries = []

    def execute(sql, parameters):
        queries.append(sql)
        return []

    repository._execute = execute
    repository.ordinary(("seed",), (1.0, 0.0), include_semantic=False, include_causal=causal)
    assert ("'caused_by'" in queries[-1]) is causal
    repository._temporal_edges(("seed",), (1.0, 0.0), limit=2)
    assert ("'caused_by'" in queries[-1]) is causal
    assert "temporal_links" in queries[-1]


class CausalOnlyRepository(CausalRepository):
    def ordinary(
        self, seeds, vector, *, include_semantic=True, include_entities=True, include_causal=True
    ):
        assert include_entities is False
        assert include_semantic is False
        assert include_causal is True
        return self.fast_graph(
            seeds, vector, include_entities=include_entities, include_causal=include_causal
        )


@pytest.mark.parametrize("mode", ["fast", "normal"])
def test_causal_override_enables_causal_only_recall_with_entity_graph_off(mode):
    class Service(CausalService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield CausalOnlyRepository(request, self.calls)

    config = selected_config(mode, False)
    service = Service(config=config)
    result = service.search(
        AuthorizedUser("test", "tenant", "principal", "user", frozenset()),
        SearchRequest(
            query="why move",
            recall_level=mode,
            include={"chunks": False},
            overrides={"causal_graph": True},
        ),
    )
    assert {"effect", "cause", "origin"} <= {item["unit_id"] for item in result["items"]}
    assert result["diagnostics"]["graph"] == "off"
    assert result["diagnostics"]["causal_graph"] is True
    assert "graph" in result["diagnostics"]["executed_arms"]
    assert result["diagnostics"]["generative_calls"] == 0


def test_query_causal_flags_do_not_require_reindexing():
    disabled = selected_config("fast", False).model_copy(update={"models": ModelsConfig()})
    enabled = selected_config("fast", True).model_copy(update={"models": ModelsConfig()})
    assert index_generation(disabled, {}) == index_generation(enabled, {})
    indexed = disabled.model_copy(
        update={"index": disabled.index.model_copy(update={"enable_causal_graph": True})}
    )
    assert index_generation(disabled, {}) != index_generation(indexed, {})


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize("causal", [False, True])
def test_revalidation_rejects_disabled_stored_causal_paths(mode, causal):
    repository = object.__new__(RecallRepository)
    repository.config = selected_config(mode, causal)
    repository.request = SearchRequest(query="why move", recall_level=mode)
    repository._execute = lambda *args: [{"unit_id": node} for node in ("effect", "cause")]
    path = {"arm": "graph", "relation": "caused_by", "nodes": ["effect", "cause"]}
    assert repository.valid_paths({"cause": [path]}, (1.0, 0.0)) == {
        "cause": [path] if causal else []
    }


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize(
    "graph,causal,cap,similarity,chosen",
    [
        ("full", False, 2, 0.3, ("seed", "sibling")),
        ("full", False, 3, 0.5, ("seed", "tail", "sibling")),
        ("full", False, 1, 0.9, ("seed",)),
        ("full", False, 2, 0.299, ("seed", "tail")),
        ("light", False, 2, 0.9, ("seed", "tail")),
        ("full", True, 2, 0.9, ("seed", "tail")),
        ("off", False, 2, 0.9, ()),
    ],
)
def test_graph_companion_keeps_first_seed_caps_and_independent_time(
    tmp_path, monkeypatch, mode, graph, causal, cap, similarity, chosen
):
    cfg = configuration(tmp_path, mode, graph, causal)
    cfg = cfg.model_copy(update={"search": cfg.search.model_copy(update={"graph_seed_max": cap})})
    lookups, expanded, temporal = [], [], []

    def dense(repo, vector, limit):
        return [
            dict(
                unit_id="body_seed",
                kind="passage",
                source_id="s",
                source_version=1,
                passage_id="body_seed",
                score=0.9,
            ),
            dict(unit_id="seed", kind="fact", score=0.8),
            dict(unit_id="tail", kind="fact", score=0.7),
        ]

    def companion(repo, ids, vector, limit, excluded):
        lookups.append((ids, limit, excluded))
        return [dict(unit_id="sibling", passage_id="body_seed", score=similarity)]

    def ordinary(repo, seeds, vector, **opts):
        expanded.append(tuple(seeds))
        if "sibling" not in seeds:
            return (), {}
        return ("update",), {
            "update": [
                dict(arm="graph", relation="semantic", nodes=["sibling", "update"], score=0.8)
            ]
        }

    def time_candidates(repo, seeds, vector):
        temporal.append(tuple(seeds))
        return []

    monkeypatch.setattr(IndependentRepository, "dense", dense)
    monkeypatch.setattr(IndependentRepository, "supported_fact_ids", companion, raising=False)
    monkeypatch.setattr(IndependentRepository, "ordinary", ordinary)
    monkeypatch.setattr(IndependentRepository, "temporal_nodes", time_candidates)
    monkeypatch.setattr(IndependentRepository, "temporal_matches", lambda *_: ())
    svc = IndependentService(cfg)
    svc.pool = SimpleNamespace(max_size=3)
    result = svc.search(
        object(),
        SearchRequest(query="garden project in 2024", recall_level=mode, include={"chunks": False}),
    )
    assert temporal == [("seed", "tail")[:cap]]
    assert expanded == ([chosen] if chosen else [])
    assert bool(lookups) == (graph == "full" and not causal and cap > 1)
    if lookups:
        assert lookups == [(("body_seed",), 1, ("seed", "tail"))]
    assert ("update" in [item["unit_id"] for item in result["items"]]) == ("sibling" in chosen)
