"""Repository setup performs only reads needed by the requested recall stage."""

import time
from contextlib import nullcontext

import pytest
from test_query_time_recall import CONFIG

from oam.auth.credentials import AuthorizedUser
from oam.config import load_config
from oam.contracts.search import SearchRequest
from oam.db.eligibility import (
    _ELIGIBLE_MEMORIES,
    ELIGIBLE_PASSAGE_UNITS,
    ELIGIBLE_SUPPORT,
    ELIGIBLE_UNITS_CANDIDATE,
    ELIGIBLE_UNITS_CANDIDATE_NO_INSIGHTS,
)
from oam.retrieval.repository import RecallRepository


class RecordingConnection:
    def __init__(self):
        self.statements = []
        self.parameters = []

    def cursor(self, **kwargs):
        return self

    def pipeline(self):
        return nullcontext()

    def execute(self, sql, parameters=(), **kwargs):
        self.statements.append(sql)
        self.parameters.append(parameters)
        self.last_sql = sql
        return self

    def fetchone(self):
        return (False,)

    def fetchall(self):
        if "SELECT sc.index_generation_id" not in self.last_sql:
            return []
        return [
            {
                "index_generation_id": "generation",
                "policy_epoch": 1,
                "parse_partial": False,
                "readiness": "ready",
            }
        ]


def test_insight_lookup_only_runs_for_candidate_queries():
    connection = RecordingConnection()
    authority = AuthorizedUser("key", "tenant", "reader", "user", frozenset({"memory:read"}))
    repository = RecallRepository(connection, authority, CONFIG, deadline=time.monotonic() + 5)

    assert repository.user_state()["readiness"] == "ready"
    assert not any("SELECT EXISTS(SELECT 1 FROM insights" in sql for sql in connection.statements)

    repository.lexical("workshop", 5)
    repository.lexical("workshop", 5)
    assert sum("SELECT EXISTS(SELECT 1 FROM insights" in sql for sql in connection.statements) == 1


def test_personal_evidence_looks_up_user_support_and_passages_per_eligible_parent():
    connection = RecordingConnection()
    authority = AuthorizedUser("key", "tenant", "reader", "user", frozenset({"memory:read"}))
    repository = RecallRepository(connection, authority, CONFIG, deadline=time.monotonic() + 5)

    repository.personal_evidence((0.5, 1.0), 16)

    sql = connection.statements[-1]
    assert all(cte in sql for cte in (_ELIGIBLE_MEMORIES, ELIGIBLE_SUPPORT, ELIGIBLE_PASSAGE_UNITS))
    assert "FROM eligible_memories m CROSS JOIN LATERAL" in sql
    assert "(m.tenant_id,m.user_id,m.memory_id,m.generation_id)=" in sql
    assert "(s.tenant_id,s.user_id,s.memory_id,s.generation_id)" in sql
    assert "s.span->>'role'='user' OFFSET 0" in sql
    assert "FROM supported s CROSS JOIN LATERAL" in sql
    assert "(s.tenant_id,s.user_id,s.source_id,s.source_version)=" in sql
    assert "(s.evidence_id,s.passage_id,s.generation_id)=" in sql
    assert "u.locator->>'role'='user' AND u.embedding IS NOT NULL OFFSET 0" in sql
    assert sql.endswith("ORDER BY u.embedding <=> %(vector)s::vector,u.unit_id LIMIT %(limit)s")
    assert connection.parameters[-1]["vector"] == "[0.5, 1.0]"
    assert connection.parameters[-1]["limit"] == 16


@pytest.mark.parametrize("insights", [False, True])
def test_hydration_looks_up_eligible_citations_by_the_complete_support_key(insights):
    connection = RecordingConnection()
    authority = AuthorizedUser("key", "tenant", "reader", "user", frozenset({"memory:read"}))
    repository = RecallRepository(connection, authority, CONFIG, deadline=time.monotonic() + 5)
    repository._has_insights = insights

    repository.hydrate(("fact", "insight", "passage", "fact"))

    sql = connection.statements[-1]
    eligible = ELIGIBLE_UNITS_CANDIDATE if insights else ELIGIBLE_UNITS_CANDIDATE_NO_INSIGHTS
    assert eligible in sql
    assert "UNION SELECT isp.memory_id FROM insight_support" in sql
    assert f"seed CROSS JOIN LATERAL (SELECT sp.* FROM ({ELIGIBLE_SUPPORT}) sp" in sql
    assert (
        "(sp.tenant_id,sp.user_id,sp.memory_id,sp.evidence_id,sp.passage_id)="
        "(seed.tenant_id,seed.user_id,seed.memory_id,seed.evidence_id,seed.passage_id) OFFSET 0"
    ) in sql
    assert connection.parameters[-1]["ids"] == ["fact", "insight", "passage", "fact"]


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize("source", ["config", "request"])
def test_per_term_lexical_materializes_term_matches_instead_of_search_vectors(
    tmp_path, mode, source
):
    connection = RecordingConnection()
    authority = AuthorizedUser("key", "tenant", "reader", "user", frozenset({"memory:read"}))
    config = CONFIG
    if source == "config":
        path = tmp_path / "override.yaml"
        path.write_text("search:\n  lexical_ranking: per_term\n", encoding="utf-8")
        config = load_config(path).config
    request = SearchRequest(
        query="observatory maintenance",
        recall_level=mode,
        overrides={"lexical_ranking": "per_term"} if source == "request" else {},
    )
    repository = RecallRepository(
        connection, authority, config, request=request, deadline=time.monotonic() + 5
    )

    repository.lexical(request.query, 64)

    query = connection.statements[-1]
    assert "lexical_terms AS MATERIALIZED" in query
    assert "AS matched_term_orders" in query
    # Keep the physical vector indexable for the initial search, then read a local copy
    # for each term; a toasted vector fetched once per query token multiplies buffer reads.
    assert "u.lexical_bilingual @@ q.candidate" in query
    assert "score_vector.value @@ t.term" in query
    assert "score_vector.value @@ q.primary" in query
    assert "t.term_order = ANY(u.matched_term_orders)" in query
    assert "u.lexical_bilingual AS lexical_bilingual" not in query
    assert connection.parameters[-1]["limit"] == 64


def test_repository_binds_scope_and_jit_in_one_transaction_local_statement():
    connection = RecordingConnection()
    authority = AuthorizedUser("key", "tenant", "reader", "user", frozenset({"memory:read"}))

    RecallRepository(connection, authority, CONFIG, deadline=time.monotonic() + 5)

    assert len(connection.statements) == 1
    assert all(
        setting in connection.statements[0]
        for setting in ("oam.tenant_id", "oam.user_id", "'jit','off',true")
    )
    assert connection.parameters[0] == ("tenant", "user")


def test_shared_phase_sets_read_committed_before_binding_scope_or_reading():
    connection = RecordingConnection()
    authority = AuthorizedUser("key", "tenant", "reader", "user", frozenset({"memory:read"}))

    repository = RecallRepository(
        connection, authority, CONFIG, deadline=time.monotonic() + 5, read_committed=True
    )
    assert repository.user_state()["readiness"] == "ready"
    assert connection.statements[0] == "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"
    assert "oam.tenant_id" in connection.statements[1]
    assert "SELECT sc.index_generation_id" in connection.statements[-1]


@pytest.mark.parametrize("pipeline_supported", [False, True])
def test_dense_sets_ann_and_deadline_together_before_query(monkeypatch, pipeline_supported):
    from contextlib import contextmanager

    class Connection(RecordingConnection):
        active_pipeline = False

        @contextmanager
        def pipeline(self):
            self.active_pipeline = True
            try:
                yield
            finally:
                self.active_pipeline = False

        def execute(self, sql, parameters=(), **kwargs):
            if "hnsw.iterative_scan" in sql:
                assert "statement_timeout" in sql
                assert self.active_pipeline is pipeline_supported
            return super().execute(sql, parameters, **kwargs)

    monkeypatch.setattr(
        "oam.retrieval.repository.Pipeline.is_supported", staticmethod(lambda: pipeline_supported)
    )
    connection = Connection()
    authority = AuthorizedUser("key", "tenant", "reader", "user", frozenset({"memory:read"}))
    repository = RecallRepository(connection, authority, CONFIG, deadline=time.monotonic() + 5)
    repository._has_insights = False
    connection.statements.clear()
    connection.parameters.clear()
    repository.dense((1.0,), 5)
    assert len(connection.statements) == 2
    assert connection.parameters[0][-2:] == (
        CONFIG.search.ann_iterative_scan,
        str(CONFIG.search.ann_scan_max_tuples),
    )
    assert "SELECT u.unit_id,u.kind" in connection.statements[1]
