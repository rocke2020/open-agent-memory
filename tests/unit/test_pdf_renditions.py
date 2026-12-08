from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from oam.auth.credentials import AuthorizedUser
from oam.db.sources import SourceNotFound
from oam.workers.claims import ClaimedWork


class Connection:
    def __init__(self, rows=()):
        self.rows = iter(rows)
        self.calls = []
        self.depth = 0

    @contextmanager
    def transaction(self):
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1

    def cursor(self):
        return self

    def execute(self, query, parameters=()):
        assert self.depth == 1
        self.calls.append((query, parameters))
        return self

    def fetchone(self):
        return next(self.rows)

    def fetchall(self):
        return next(self.rows)


def reader(*caps):
    return AuthorizedUser("key", "tenant-a", "user:reader", "reader", frozenset(caps))


def test_submit_requires_read_and_resource_write():
    from oam.db.pdf_renditions import PdfRenditionRepository

    repository = PdfRenditionRepository()
    for caps in (("memory:read",), ("resource:write",), ("memory:read", "memory:append")):
        connection = Connection()
        with pytest.raises(PermissionError):
            repository.submit_replacement(
                connection,
                reader(*caps),
                "report",
                version=1,
                page=8,
                method="vlm",
                page_count=8,
                max_pending_per_user=4,
            )
        assert connection.calls == []


def test_stale_version_never_admits_conversion():
    from oam.db.pdf_renditions import PdfRenditionRepository

    connection = Connection([(1,), (1,), None])
    with pytest.raises(SourceNotFound):
        PdfRenditionRepository().submit_replacement(
            connection,
            reader("memory:read", "resource:write"),
            "report",
            version=1,
            page=8,
            method="vlm",
            page_count=8,
            max_pending_per_user=4,
        )
    assert not any("INSERT INTO" in query for query, _ in connection.calls)


def test_first_discovered_pdf_count_enqueues_one_batch_under_source_operation():
    from oam.db.pdf_renditions import register_pdf_page_count

    connection = Connection([(3,)])
    with connection.transaction():
        register_pdf_page_count(connection, "tenant-a", "reader", "op-source", 3)
    assert connection.calls[0][1] == (3, "tenant-a", "reader", "op-source")
    assert "pdf_markdown_page_count IS NULL" in connection.calls[0][0]
    offers = [
        (query, params)
        for query, params in connection.calls
        if "INSERT INTO pdf_page_renditions" in query
    ]
    assert len(offers) == 1
    assert "generate_series(1,v.pdf_markdown_page_count)" in offers[0][0]
    assert offers[0][1] == ("tenant-a", "reader", "op-source")


@pytest.mark.parametrize("page", [None, 1])
def test_replacement_cannot_take_over_an_undiscovered_upload(page):
    from oam.db.pdf_renditions import PdfRenditionRepository, PdfReplacementConflict

    connection = Connection(
        [(1,), (1,), ("local", None, None, None, None, "accepted"), [], None, (0,), None]
    )
    with pytest.raises(PdfReplacementConflict, match="PDF page discovery"):
        PdfRenditionRepository().submit_replacement(
            connection,
            reader("memory:read", "resource:write"),
            "report",
            version=1,
            page=page,
            method="vlm",
            page_count=2,
            max_pending_per_user=4,
        )
    assert not any(
        "UPDATE source_versions" in sql or "INSERT INTO" in sql for sql, _ in connection.calls
    )


def test_legacy_pdf_can_start_replacement_without_an_existing_page_count():
    from oam.db.pdf_renditions import PdfRenditionRepository

    connection = Connection(
        [(1,), (1,), (None, None, None, None, None, "succeeded"), [], None, (0,), None]
    )
    receipt = PdfRenditionRepository().submit_replacement(
        connection,
        reader("memory:read", "resource:write"),
        "report",
        version=1,
        page=1,
        method="local",
        page_count=2,
        max_pending_per_user=4,
    )
    assert receipt["state"] == "pending" and receipt["operation_id"].endswith(":pdf-page:1")


def test_duplicate_replacement_reuses_pending_operation():
    from oam.db.pdf_renditions import PdfRenditionRepository

    connection = Connection(
        [
            (1,),
            (1,),
            ("local", 8, "group", "mineru", 8, "succeeded"),
            [(8, "mineru", False, False, "op-1", "running", False, False, False)],
        ]
    )
    result = PdfRenditionRepository().submit_replacement(
        connection,
        reader("memory:read", "resource:write"),
        "report",
        version=1,
        page=8,
        method="mineru",
        page_count=8,
        max_pending_per_user=4,
    )
    assert result["operation_id"] == "op-1"
    assert result["state"] == "pending"
    assert result["scope"] == "page"
    assert not any("INSERT INTO" in query for query, _ in connection.calls)


def test_whole_replacement_progress_keeps_current_ready_count_separate():
    from oam.db.pdf_renditions import PdfPageJob, PdfRenditionRepository, PdfVersionPlan

    plan = PdfVersionPlan("local", 2, "group", "vlm", None, "succeeded")
    jobs = [
        PdfPageJob(1, "local", True, True, "initial-1", "succeeded", False, True, False),
        PdfPageJob(2, "local", True, True, "initial-2", "succeeded", False, True, False),
        PdfPageJob(1, "vlm", True, False, "staged-1", "succeeded", False, False, False),
        PdfPageJob(2, "vlm", False, False, "staged-2", "running", False, False, False),
    ]
    summary = PdfRenditionRepository()._summary(plan, jobs)

    assert summary and (summary["ready"], summary["pending"], summary["failed"]) == (2, 0, 0)
    replacement = summary["replacement"]
    assert (replacement["ready"], replacement["pending"], replacement["failed"]) == (1, 1, 0)
    assert summary["method"] == summary["upload_method"] == "local"


def test_conversion_failure_distinguishes_dispatch_ambiguity_and_preserves_model_usage():
    from oam.models.runtime import ModelOutputError, Usage
    from oam.workers.pdf_conversion import conversion_failure

    usage = Usage(
        input_tokens=10, output_tokens=12, reasoning_tokens=2, total_tokens=22, coverage="complete"
    )
    rejected = ModelOutputError("do not persist provider text", usage=usage)
    assert conversion_failure(rejected, dispatched=True).usage["reasoning_tokens"] == 2
    assert conversion_failure(rejected, dispatched=True).disposition == "failed"
    assert conversion_failure(httpx.ReadTimeout("lost response"), dispatched=True).disposition == (
        "unknown_external_outcome"
    )
    assert (
        conversion_failure(httpx.ConnectTimeout("before sending"), dispatched=True).usage[
            "total_tokens"
        ]
        == 0
    )


@pytest.mark.parametrize("status", [502, 504, 400, 429])
def test_pdf_vlm_gateway_failures_require_reconciliation_after_dispatch(status):
    from oam.workers.pdf_conversion import conversion_failure

    request = httpx.Request("POST", "https://synthetic.test/v1/chat/completions")
    response = httpx.Response(status, request=request)
    with pytest.raises(httpx.HTTPStatusError) as error:
        response.raise_for_status()
    result = conversion_failure(error.value, dispatched=True)
    if status in (502, 504):
        assert result.disposition == "unknown_external_outcome"
        assert result.code == "PdfConversionNeedsReconciliation"
        assert not result.retryable
    else:
        assert result.disposition == "failed"
        assert result.retryable
    assert result.usage["coverage"] == "unavailable"


def test_revoked_automatic_upload_grant_fails_before_loading_original(monkeypatch):
    from oam.workers import pdf_conversion

    claim = ClaimedWork(
        "tenant-a", "reader", "wu", "op", "convert_pdf_page", "try", 1, datetime.now(UTC)
    )
    config = SimpleNamespace(
        database=SimpleNamespace(pool_acquire_timeout_seconds=1),
        resource=SimpleNamespace(),
    )
    load = Connection(
        [("active",), (1,), ("report", 2, "user:reader", 3, "vlm", "source-op", True), None]
    )
    settle = Connection([("active",), (1,), ("try",), ("wu",)])
    connections = iter((load, settle))

    @contextmanager
    def connect(_dsn, *, connect_timeout):
        assert connect_timeout == 1
        yield next(connections)

    monkeypatch.setattr(pdf_conversion.psycopg, "connect", connect)
    pdf_conversion.process_pdf_conversion(
        config, "content", models=None, claim=claim, worker_id="worker"
    )
    assert not any("original_bytes" in query for query, _ in load.calls)
    assert any(
        "UPDATE operations" in query and "failed_terminal" in params
        for query, params in settle.calls
    )
    assert [
        arg.obj
        for query, args in settle.calls
        if "UPDATE operations" in query
        for arg in args
        if hasattr(arg, "obj")
    ][0]["error"] == "PdfConversionIneligible"


@pytest.mark.parametrize("stale", [None, "grant", "lease", "source"])
def test_conversion_only_publishes_after_rechecking_access_and_claim(monkeypatch, stale):
    from oam.resources import pdf_markdown
    from oam.workers import pdf_conversion

    claim = ClaimedWork(
        "tenant-a", "reader", "wu", "op", "convert_pdf_page", "try", 2, datetime.now(UTC)
    )
    target = ("report", 2, "user:reader", 3, "vlm")
    load = Connection([("active",), (1,), target, (1,), (1,), (b"original scoped PDF",)])
    dispatch = Connection([("active",), (1,), target, (1,), (1,), ("try",)])
    publish = Connection(
        {
            None: [("active",), (1,), target, (1,), ("op",), ("try",), ("wu",)],
            "grant": [("active",), (1,), target, None],
            "lease": [("active",), None],
            "source": [("active",), (1,), None],
        }[stale]
    )
    failure = Connection([("active",), None if stale == "lease" else (1,), ("try",), ("wu",)])
    connections = iter((load, dispatch, publish, failure))
    checked_out = False

    @contextmanager
    def connect(_dsn, *, connect_timeout):
        nonlocal checked_out
        assert connect_timeout == 1
        assert not checked_out
        checked_out = True
        try:
            yield next(connections)
        finally:
            checked_out = False

    usage = {"input_tokens": 10, "output_tokens": 17, "reasoning_tokens": 2, "total_tokens": 27}

    def convert(method, original, page, _config, _models, *, before_vlm_dispatch):
        assert (method, original.content, page) == ("vlm", b"original scoped PDF", 3)
        assert not checked_out
        before_vlm_dispatch()
        assert not checked_out
        assert any("unknown_external_outcome" in query for query, _ in dispatch.calls)
        return "Validated page body", {"engine": "vlm", "model": "stub", "usage": usage}

    monkeypatch.setattr(pdf_conversion.psycopg, "connect", connect)
    monkeypatch.setattr(pdf_markdown, "convert_optional_page", convert)
    pdf_conversion.process_pdf_conversion(
        SimpleNamespace(
            database=SimpleNamespace(pool_acquire_timeout_seconds=1),
            resource=SimpleNamespace(pdf_child_timeout_seconds=1),
            lease=SimpleNamespace(seconds=5, heartbeat_seconds=1),
            model=SimpleNamespace(attempt_timeout_seconds=10),
        ),
        "content",
        models=None,
        claim=claim,
        worker_id="worker",
    )
    if stale is None:
        assert any(
            "UPDATE pdf_page_renditions" in query and params[0] == "Validated page body"
            for query, params in publish.calls
        )
        assert any(
            "UPDATE operations" in query and params[0] == "succeeded"
            for query, params in publish.calls
        )
        assert failure.calls == []
    else:
        assert not any("UPDATE pdf_page_renditions" in query for query, _ in publish.calls)
        assert any(
            "UPDATE attempts" in query and params[1].obj == usage for query, params in failure.calls
        )
        if stale != "lease":
            assert any(
                "UPDATE operations" in query
                and params[0] == "failed_terminal"
                and params[1].obj["error"] == "PdfConversionIneligible"
                for query, params in failure.calls
            )
