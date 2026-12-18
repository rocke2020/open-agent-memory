"""A source fence must preserve independent indexing across other source changes."""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from oam.indexing.store import IndexStore, StaleIndexWork


class GuardConnection:
    def __init__(self, source_status="active"):
        self.rows = iter(
            [
                ("active", 2, "generation"),
                (
                    "worker",
                    3,
                    "running",
                    True,
                    0,
                    "running",
                    source_status,
                    1,
                    "active",
                    "generation",
                    "source",
                    1,
                    "operation",
                    b"x" * 32,
                ),
            ]
        )

    def execute(self, query, parameters):
        return self

    def fetchone(self):
        return next(self.rows)


def guarded_store(stage):
    store = object.__new__(IndexStore)
    store.key = ("tenant", "user")
    store.worker_id = "worker"
    store.generation_id = "generation"
    store.claim = SimpleNamespace(
        work_unit_id="work", fence=3, stage=stage, operation_id="operation"
    )
    store.source = {
        "policy_epoch": 1,
        "source_version": 1,
        "source_id": "source",
        "input_digest": b"x" * 32,
    }
    return store


def test_independent_source_indexing_survives_other_source_policy_change():
    guarded_store("index_source").guard(GuardConnection())


def test_existing_source_work_remains_valid_after_namespace_changes():
    connection = GuardConnection()
    rows = list(connection.rows)
    rows[0] = ("active", 2, "new-namespace")
    connection.rows = iter(rows)
    guarded_store("index_source").guard(connection)


def test_resource_page_publication_rejects_a_retired_generation():
    connection = GuardConnection()
    rows = list(connection.rows)
    rows[0] = ("active", 2, "new-namespace")
    connection.rows = iter(rows)
    store = guarded_store("index_source")
    store.transaction = lambda: nullcontext(connection)

    with pytest.raises(StaleIndexWork, match="Resource page index generation"):
        store.publish_resource_page_embeddings("evidence", 1, [("image", 0, [1.0, 0.0])])


def test_consolidation_rejects_changed_related_source_policy():
    with pytest.raises(StaleIndexWork):
        guarded_store("consolidate").guard(GuardConnection())


@pytest.mark.parametrize("delay_hours", [2, 0.5])
def test_consolidation_schedule_uses_configured_hours(tmp_path, delay_hours):
    from datetime import UTC, datetime, timedelta

    from oam.config import load_config

    scheduled = []

    class Connection(GuardConnection):
        def execute(self, query, parameters=()):
            if query == "SELECT clock_timestamp()":
                return SimpleNamespace(fetchone=lambda: (datetime(2026, 10, 18, tzinfo=UTC),))
            if query.startswith(
                (
                    "SELECT batch_id FROM l2_batch_members",
                    "SELECT 1 FROM operations",
                    "SELECT o.operation_id FROM operations o JOIN work_units",
                )
            ):
                return SimpleNamespace(fetchone=lambda: None)
            if query.startswith("INSERT INTO work_units"):
                scheduled.append((query, parameters))
            return super().execute(query, parameters)

    path = tmp_path / "oam.yaml"
    path.write_text(f"index:\n  insight_consolidation_delay_hours: {delay_hours}\n")
    store = guarded_store("index_source")
    store.config = load_config(path).config
    store.source["accepted_seq"] = 1
    store.claim.attempt_id = "attempt"
    store.summarize_usage = lambda connection: None
    store.readiness = lambda connection, **state: None

    store.finish(schedule_consolidation=True, connection=Connection())

    assert len(scheduled) == 1
    query, parameters = scheduled[0]
    assert parameters[6] == datetime(2026, 10, 18, tzinfo=UTC) + timedelta(hours=delay_hours)


def test_index_store_pool_checkout_is_bounded_by_pool_timeout():
    from contextlib import contextmanager

    config = SimpleNamespace(
        model=SimpleNamespace(attempt_timeout_seconds=30),
        database=SimpleNamespace(indexing_concurrency=1, pool_acquire_timeout_seconds=5),
    )
    checkout_timeouts = []

    class Pool:
        @contextmanager
        def connection(self, *, timeout):
            checkout_timeouts.append(timeout)
            raise RuntimeError("stop after checkout")
            yield

    store = object.__new__(IndexStore)
    store.dsn = "content"
    store.config = config
    store.pool = Pool()
    with pytest.raises(RuntimeError, match="stop after checkout"), store.transaction():
        pass
    assert checkout_timeouts == [5]


def test_completed_checkpoint_is_reused_when_recipe_changes():
    from contextlib import contextmanager
    from threading import Lock

    class Connection:
        def execute(self, sql, parameters=()):
            if sql.startswith("SELECT output FROM index_stage_results"):
                value = ({"value": "stored"},) if parameters[5] == "extract:passage" else None
                return SimpleNamespace(fetchone=lambda: value)
            return SimpleNamespace(fetchone=lambda: None)

    @contextmanager
    def transaction():
        yield Connection()

    store = guarded_store("index_source")
    store._model_stage_lock = Lock()
    store._unsettled_model_stages = set()
    store.config = SimpleNamespace(lease=SimpleNamespace(seconds=30))
    store._record_model_stage_state = lambda *args, **kwargs: None
    store.transaction = transaction
    store.guard = lambda connection: None
    assert store.checkpoint(
        "extract:passage", {"text": "original"}, lambda: pytest.fail("repeated model work")
    ) == {"value": "stored"}


@pytest.mark.parametrize("blocked_save", [False, True])
def test_parallel_same_named_checkpoints_keep_distinct_outcomes(blocked_save):
    from contextlib import contextmanager
    from threading import Barrier, Lock

    saved = []

    class Connection:
        def execute(self, sql, parameters=()):
            if sql.startswith("INSERT INTO index_stage_results"):
                saved.append(parameters[7].obj["value"])
            return SimpleNamespace(fetchone=lambda: None)

    @contextmanager
    def transaction():
        yield Connection()

    store = guarded_store("consolidate")
    store.claim.attempt_id = "attempt"
    store._model_stage_lock = Lock()
    store._unsettled_model_stages = set()
    store.config = SimpleNamespace(
        lease=SimpleNamespace(seconds=30, heartbeat_seconds=5),
        model=SimpleNamespace(attempt_timeout_seconds=10),
    )
    store._record_model_stage_state = lambda *args, **kwargs: None
    store.transaction = transaction
    guard_calls = 0

    def guard(connection):
        nonlocal guard_calls
        guard_calls += 1
        if blocked_save and guard_calls == 2:
            raise StaleIndexWork("claim cancelled before save")

    store.guard = guard
    barrier = Barrier(2)

    def produce(value):
        barrier.wait(timeout=2)
        return {"value": value, "usage": {}}

    outputs = store.checkpoints(
        [
            ("insight", {"group": 1}, lambda: produce("first")),
            ("insight", {"group": 2}, lambda: produce("second")),
        ]
    )
    if blocked_save:
        assert sum(isinstance(value, StaleIndexWork) for value in outputs) == 1
        assert len(saved) == 1
        assert len(store._unsettled_model_stages) == 1
    else:
        assert [value["value"] for value in outputs] == ["first", "second"]
        assert store._unsettled_model_stages == set()


def test_legacy_recipe_qualified_checkpoint_remains_reusable():
    import sqlite3
    from contextlib import contextmanager
    from threading import Lock

    from oam.indexing.store import input_digest

    with sqlite3.connect(":memory:") as db:
        db.create_function("starts_with", 2, lambda value, prefix: value.startswith(prefix))
        db.execute(
            "CREATE TABLE index_stage_results(tenant_id,user_id,source_id,source_version,"
            "generation_id,stage_key,input_digest,output)"
        )

        db.execute(
            "INSERT INTO index_stage_results VALUES(?,?,?,?,?,?,?,?)",
            (
                "tenant",
                "user",
                "source",
                1,
                "generation",
                "extract:passage:recipe=old",
                input_digest({"text": "original"}),
                "stored",
            ),
        )

        class Connection:
            def execute(self, sql, parameters=()):
                return db.execute(sql.replace("%s", "?"), parameters)

        @contextmanager
        def transaction():
            yield Connection()

        store = guarded_store("index_source")
        store._model_stage_lock = Lock()
        store._unsettled_model_stages = set()
        store.transaction = transaction
        store.guard = lambda connection: None
        assert (
            store.checkpoint(
                "extract:passage", {"text": "original"}, lambda: pytest.fail("repeated model work")
            )
            == "stored"
        )


def test_resume_skips_every_passage_in_a_completed_extraction_group():
    from contextlib import contextmanager

    from oam.indexing.store import extraction_group_id, stable_id

    memory_id = stable_id("memory", "passage-a", 0, "First fact.")

    class Connection:
        def execute(self, query, parameters=()):
            if "FROM passages p" in query:
                rows = [
                    ("passage-a", {"message_index": 0, "passage_index": 0}, "A", memory_id),
                    ("passage-b", {"message_index": 1, "passage_index": 0}, "B", None),
                ]
                return SimpleNamespace(fetchall=lambda: rows)
            if "FROM index_stage_results" in query:
                output = {
                    "facts": [
                        {"passage_id": "passage-a", "output_index": 0, "text": "First fact."}
                    ],
                    "diagnostics": [],
                    "_passage_ids": ["passage-a", "passage-b"],
                }
                stage = "extract:" + extraction_group_id(output["_passage_ids"])
                return SimpleNamespace(fetchall=lambda: [(stage, b"", output)])
            if "jsonb_array_elements_text" in query:
                return SimpleNamespace(fetchall=lambda: [])
            return SimpleNamespace(fetchone=lambda: ([],))

    @contextmanager
    def transaction():
        yield Connection()

    store = guarded_store("index_source")
    store.transaction = transaction
    store.guard = lambda connection: None
    _, saved, _, unfinished = store.resume_source()
    assert saved["passage-a"] == {memory_id}
    assert saved["passage-b"] == set()
    assert unfinished == []


def test_completed_model_response_is_saved_before_policy_retry():
    from contextlib import contextmanager
    from threading import Lock

    from oam.indexing.store import StaleConsolidationPolicy

    queries = []

    class Connection:
        def execute(self, query, params=()):
            queries.append(query)
            return SimpleNamespace(fetchone=lambda: None)

    connection = Connection()

    @contextmanager
    def transaction():
        yield connection

    store = guarded_store("consolidate")
    store.config = SimpleNamespace(
        lease=SimpleNamespace(seconds=30, heartbeat_seconds=20),
        model=SimpleNamespace(attempt_timeout_seconds=60),
    )
    store.claim.attempt_id = "attempt"
    store._model_stage_lock = Lock()
    store._unsettled_model_stages = set()
    store.transaction = transaction
    completed = False

    def guard(connection, *, allow_policy_change=False):
        if completed and not allow_policy_change:
            raise StaleConsolidationPolicy("changed")

    store.guard = guard

    def produce():
        nonlocal completed
        completed = True
        return {"text": "known result", "usage": {}}

    with pytest.raises(StaleConsolidationPolicy):
        store.checkpoint("repair:ins:3:1:synthesis", ["fact"], produce)
    assert any(q.startswith("INSERT INTO index_stage_results") for q in queries)
    assert store._unsettled_model_stages == set()


@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("siblings,pipeline", [(set(), False), ({"other"}, False), (set(), True)])
def test_local_embedding_rejection_settles_only_its_stage(siblings, pipeline, parallel):
    from contextlib import contextmanager
    from threading import Lock

    from oam.models.embedding_inputs import EmbeddingInputLimitError

    states = []

    class Connection:
        def execute(self, query, params=()):
            if query.startswith("UPDATE attempts SET disposition"):
                states.append(params[0])
            return SimpleNamespace(fetchone=lambda: None)

    @contextmanager
    def transaction():
        yield Connection()

    store = guarded_store("index_source")
    store.config = SimpleNamespace(
        lease=SimpleNamespace(seconds=30, heartbeat_seconds=20),
        model=SimpleNamespace(attempt_timeout_seconds=60),
    )
    store.claim.attempt_id = "attempt"
    store._model_stage_lock = Lock()
    store._unsettled_model_stages = set(siblings)
    store._pipeline_owns_attempt = pipeline
    store.transaction = transaction
    store.guard = lambda connection: None

    def reject():
        raise EmbeddingInputLimitError("embedding input limit")

    if parallel:
        outputs = store.checkpoints(
            [
                ("invalid", ["text"], reject),
                ("valid", ["valid"], lambda: {"vectors": [[1, 2]], "usage": {}}),
            ]
        )
        assert isinstance(outputs[0], EmbeddingInputLimitError)
        assert outputs[1]["vectors"] == [[1, 2]]
    else:
        with pytest.raises(EmbeddingInputLimitError):
            store.checkpoint("invalid", ["text"], reject)
    assert store._unsettled_model_stages == siblings
    assert states[-1] == ("unknown_external_outcome" if siblings or pipeline else "claimed")


@pytest.mark.parametrize("unsettled", [set(), {"ambiguous-sibling"}])
def test_pipeline_local_rejection_settles_after_drain_without_hiding_unknowns(unsettled):
    from contextlib import contextmanager
    from threading import Lock

    from oam.models.embedding_inputs import EmbeddingInputLimitError

    states = []

    class Connection:
        def execute(self, query, params=()):
            if query.startswith("UPDATE attempts SET disposition"):
                states.append(params[0])
            return SimpleNamespace(fetchone=lambda: None)

    @contextmanager
    def transaction():
        yield Connection()

    store = guarded_store("index_source")
    store.claim.attempt_id = "attempt"
    store._model_stage_lock = Lock()
    store._unsettled_model_stages = set(unsettled)
    store.transaction = transaction
    store.guard = lambda connection: None
    with pytest.raises(EmbeddingInputLimitError), store.model_pipeline():
        raise EmbeddingInputLimitError("embedding limit")
    assert states[-1] == ("unknown_external_outcome" if unsettled else "claimed")
    assert store._unsettled_model_stages == unsettled
    assert store._pipeline_owns_attempt is False


@pytest.mark.parametrize("unsettled", [set(), {"ambiguous-sibling"}])
def test_local_terminal_failure_finishes_attempt_only_without_unknown_sibling(unsettled):
    from contextlib import contextmanager

    from oam.models.embedding_inputs import EmbeddingInputLimitError

    statements = []

    class Connection:
        def execute(self, query, parameters=()):
            statements.append((query, parameters))
            return SimpleNamespace(fetchone=lambda: ("failed_terminal",))

    @contextmanager
    def transaction():
        yield Connection()

    store = guarded_store("index_source")
    store.claim.attempt_id = "attempt"
    store._unsettled_model_stages = set(unsettled)
    store._model_stage_failures = {"rejected": EmbeddingInputLimitError("embedding limit")}
    store._inline_semantic = False
    store._semantic_handoff = False
    store.transaction = transaction
    store.summarize_usage = lambda connection: None
    store.fail(EmbeddingInputLimitError("embedding per-input token limit exceeded"))

    work_update = next(
        params for query, params in statements if query.startswith("UPDATE work_units")
    )
    assert work_update[0] is False
    attempt_updates = [query for query, _ in statements if query.startswith("UPDATE attempts SET")]
    assert bool(attempt_updates) is not bool(unsettled)
    if attempt_updates:
        assert "disposition='failed'" in attempt_updates[0]
        assert "finished_at=clock_timestamp()" in attempt_updates[0]
    assert any(query.startswith("UPDATE operations SET status=") for query, _ in statements)


@pytest.mark.parametrize("case", ["uncached", "unknown_error", "embedding_timeout"])
def test_uncached_success_cannot_be_settled_by_a_sibling_timeout(case):
    from contextlib import contextmanager

    import httpx

    queries = []

    class Connection:
        def execute(self, sql, params=()):
            queries.append((sql, params))
            return SimpleNamespace(fetchone=lambda: ("failed_terminal",))

    @contextmanager
    def transaction():
        yield Connection()

    store = guarded_store("consolidate")
    store.claim.attempt_id = "attempt"
    store.transaction = transaction
    store.summarize_usage = lambda connection: None
    timeout = httpx.ReadTimeout("known timeout")
    store._unsettled_model_stages = {"insight:timeout", "insight:uncached"}
    store._model_stage_failures = {"insight:timeout": timeout}
    if case == "unknown_error":
        store._model_stage_failures["insight:uncached"] = RuntimeError("unknown outcome")
    elif case == "embedding_timeout":
        store._model_stage_failures = {}
        store._uncached_model_stages = {"insight:uncached"}
    store.fail(timeout)
    work_update = next(params for query, params in queries if query.startswith("UPDATE work_units"))
    assert work_update[0] is False
    assert not any(sql.startswith("UPDATE attempts") for sql, _ in queries)


@pytest.mark.parametrize(
    ("failure", "sibling", "auto_retry", "retryable", "delay", "claims_remaining"),
    [
        (429, None, True, True, 180, False),
        (500, None, True, True, 0, True),
        (503, None, True, True, 180, False),
        (503, None, True, True, 180, True),
        (599, None, True, True, 0, True),
        (400, None, False, False, None, False),
        (401, None, False, False, None, False),
        (408, None, False, False, None, False),
        (422, None, False, False, None, False),
        (503, "unknown", False, False, None, False),
        (503, "read", True, False, None, False),
        (503, "nontransient_extraction", False, False, None, False),
        ("connect", None, True, True, 0, False),
        ("read", None, True, False, None, True),
        ("empty_output", None, True, True, 0, True),
        ("broken_envelope", None, True, True, 0, True),
        ("broken_envelope", "invalid_output", False, True, 0, False),
        ("broken_envelope", "unknown", False, False, None, False),
        ("invalid_output", None, False, True, 0, False),
        ("transient_extraction", None, True, True, 0, True),
        ("nontransient_extraction", None, False, False, None, False),
    ],
)
def test_source_model_failure_records_safe_retry_details(
    failure, sibling, auto_retry, retryable, delay, claims_remaining
):
    from contextlib import contextmanager

    import httpx

    from oam.indexing.extraction import ExtractionError
    from oam.models.runtime import (
        ModelEmptyContentError,
        ModelEnvelopeError,
        ModelOutputError,
        Usage,
    )

    statements = []

    class Connection:
        def execute(self, sql, params=()):
            statements.append((sql, params))
            return SimpleNamespace(
                fetchone=lambda: ("queued" if claims_remaining else "failed_terminal",)
            )

    @contextmanager
    def transaction():
        yield Connection()

    request = httpx.Request("POST", "https://test.invalid/index?key=private")
    usage = Usage(total_tokens=30, coverage="partial")
    errors = {
        "read": httpx.ReadTimeout("private timeout", request=request),
        "connect": httpx.ConnectError("private connection error", request=request),
        "empty_output": ModelEmptyContentError("no visible output", usage=usage),
        "broken_envelope": ModelEnvelopeError("missing choice", usage=Usage()),
        "invalid_output": ModelOutputError("invalid output", usage=usage),
        "transient_extraction": ExtractionError("invalid JSON", usage=usage, retryable=True),
        "nontransient_extraction": ExtractionError("deterministic failure", usage=usage),
    }
    status = failure if isinstance(failure, int) else None
    if status is None:
        error = errors[failure]
    else:
        response = httpx.Response(status, request=request, headers={"Retry-After": "180"})
        error = httpx.HTTPStatusError(
            "private provider message", request=request, response=response
        )
    store = guarded_store("index_source")
    store.claim.attempt_id = "attempt"
    store.transaction = transaction
    store.summarize_usage = lambda connection: None
    store._unsettled_model_stages = {"extract:failed"}
    store._model_stage_failures = {"extract:failed": error}
    if sibling:
        store._unsettled_model_stages.add("extract:sibling")
        if sibling in errors:
            store._model_stage_failures["extract:sibling"] = errors[sibling]

    store.fail(error)

    requeue = next(params[0] for sql, params in statements if sql.startswith("UPDATE work_units"))
    assert requeue is auto_retry
    state = next(params[1].obj for sql, params in statements if sql.startswith("UPDATE operations"))
    assert state["error"] == type(error).__name__
    if claims_remaining:
        assert "model_failure" not in state
        state = state["last_retry_error"]
    assert state["model_failure"] == {
        "http_status": status,
        "retryable": retryable,
        "retry_after_seconds": delay,
    }
    if sibling == "unknown":
        assert not any(sql.startswith("UPDATE attempts") for sql, _ in statements)


def test_failed_embedding_identity_survives_a_successful_sibling():
    from contextlib import nullcontext
    from threading import Lock

    store = guarded_store("consolidate")
    store.claim.attempt_id = "attempt"
    store.config = SimpleNamespace(
        lease=SimpleNamespace(seconds=30, heartbeat_seconds=5),
        model=SimpleNamespace(attempt_timeout_seconds=10),
    )
    store._model_stage_lock = Lock()
    store._unsettled_model_stages = set()
    connection = SimpleNamespace(execute=lambda *args: SimpleNamespace(fetchone=lambda: None))
    store.transaction = lambda: nullcontext(connection)
    store.guard = lambda *args: None
    store._record_model_stage_state = lambda *args, **kwargs: None

    def fail():
        raise RuntimeError("unknown embedding outcome")

    with pytest.raises(RuntimeError):
        store.checkpoint("insight_embed", "A", fail)
    store.checkpoint("insight_embed", "B", lambda: {"vectors": [[1]], "usage": {}})
    assert len(store._unsettled_model_stages) == 1


@pytest.mark.parametrize(
    ("case", "retrying"), [("missing_config", True), ("rate_limited", True), ("malformed", False)]
)
def test_asr_failures_settle_attempt_and_record_retry(case, retrying):
    from contextlib import contextmanager

    import httpx

    from oam.config import load_config
    from oam.models.runtime import ModelDispatchUnavailable, ModelOutputError, RuntimeModels

    config = load_config("configs/defaults.yaml").config
    statements = []

    class Connection:
        def execute(self, sql, params=()):
            statements.append((sql, params))
            return SimpleNamespace(fetchone=lambda: ("queued" if retrying else "failed_terminal",))

    @contextmanager
    def transaction():
        yield Connection()

    def respond(request):
        if case == "missing_config":
            pytest.fail("ASR without a configured endpoint reached HTTP")
        if case == "rate_limited":
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(200, json={"text": "Missing duration."})

    environment = (
        {}
        if case == "missing_config"
        else {"VLM_BASE_URL": "https://test.invalid", "VLM_API_KEY": "fake-key"}
    )
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        models = RuntimeModels(config, environment, client)
        with pytest.raises(
            (ModelDispatchUnavailable, ModelOutputError, httpx.HTTPStatusError)
        ) as error:
            models.transcribe_audio(b"wav", resource=config.resource, timeout_seconds=5)

    store = guarded_store("index_source")
    store.claim.attempt_id = "attempt"
    store.transaction = transaction
    store.summarize_usage = lambda connection: None
    store._unsettled_model_stages = {"asr:0001"}
    store._model_stage_failures = {"asr:0001": error.value}
    store.fail(error.value)
    assert (
        next(params for sql, params in statements if sql.startswith("UPDATE work_units"))[0]
        is retrying
    )
    attempt_update = next(sql for sql, _ in statements if sql.startswith("UPDATE attempts SET"))
    assert "disposition='failed'" in attempt_update
    assert "finished_at=clock_timestamp()" in attempt_update
    operation_status = next(
        params[0] for sql, params in statements if sql.startswith("UPDATE operations")
    )
    assert operation_status == ("running" if retrying else "partial_failed")
