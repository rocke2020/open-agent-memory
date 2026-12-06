"""Candidate lifecycle against explicitly isolated PostgreSQL and restricted roles."""

from dataclasses import replace

import pytest
from test_source_version_admission import command, source_database  # noqa: F401, F811

from oam.db.inspection import SourceInspector
from oam.db.sources import SourceRepository, SourceVersionConflict, activate_resource_candidate

pytestmark = pytest.mark.integration
# Imported fixture is intentionally injected by pytest.
# ruff: noqa: F811


def test_candidate_is_hidden_until_ready_and_old_version_retires_atomically(source_database):
    connection, authority = source_database
    repository = SourceRepository()
    first = command(
        input_role="evidence_resource", resource_type="evidence", learning_eligible=False
    )
    repository.accept(connection, authority, first)
    candidate = replace(
        first,
        source_version=None,
        expected_active_version=1,
        original_bytes=b"candidate original",
        evidence_id="candidate-evidence",
        operation_id="candidate-op",
        work_unit_id="candidate-work",
        idempotency_key="candidate-request",
        request_hash=b"c" * 32,
    )
    repository.accept_candidate(connection, authority, candidate)
    assert connection.execute(
        "SELECT active_version FROM sources WHERE source_id='source'"
    ).fetchone() == (1,)
    assert connection.execute(
        "SELECT original_bytes FROM source_versions v JOIN sources s "
        "USING(tenant_id,user_id,source_id) WHERE v.source_version=s.active_version"
    ).fetchone() == (first.original_bytes,)
    with connection.transaction(), pytest.raises(SourceVersionConflict, match="not ready"):
        activate_resource_candidate(
            connection, authority.tenant_id, authority.user_id, "candidate-op"
        )
    connection.execute(
        "UPDATE operations SET stage_state=stage_state || "
        "'{\"source_searchable\":true}'::jsonb WHERE operation_id='candidate-op'"
    )
    assert activate_resource_candidate(
        connection, authority.tenant_id, authority.user_id, "candidate-op"
    )
    assert connection.execute(
        "SELECT active_version FROM sources WHERE source_id='source'"
    ).fetchone() == (2,)
    assert connection.execute(
        "SELECT status FROM source_versions WHERE source_version=1"
    ).fetchone() == ("superseded",)
    inspector = SourceInspector()
    assert inspector.get_original(connection, authority, "source", expected_version=1) is None
    assert inspector.get_original(connection, authority, "source", expected_version=2) == (
        b"candidate original",
        "text/plain",
    )


def test_failed_candidates_keep_old_detail_and_do_not_reuse_revision(source_database):
    connection, authority = source_database
    repository = SourceRepository()
    first = command(
        input_role="evidence_resource", resource_type="evidence", learning_eligible=False
    )
    repository.accept(connection, authority, first)
    candidate = replace(
        first,
        source_version=None,
        expected_active_version=1,
        evidence_id="c-e",
        operation_id="c-op",
        work_unit_id="c-work",
        idempotency_key="c-request",
        request_hash=b"c" * 32,
    )
    repository.accept_candidate(connection, authority, candidate)
    connection.execute("UPDATE operations SET status='failed_terminal' WHERE operation_id='c-op'")
    assert connection.execute(
        "SELECT active_version FROM sources WHERE source_id='source'"
    ).fetchone() == (1,)
    replacement = replace(
        candidate,
        evidence_id="r-e",
        operation_id="r-op",
        work_unit_id="r-work",
        idempotency_key="r-request",
        request_hash=b"r" * 32,
    )
    repository.accept(connection, authority, replacement)
    assert connection.execute(
        "SELECT active_version FROM sources WHERE source_id='source'"
    ).fetchone() == (3,)


def test_worker_guard_accepts_staged_candidate_but_rejects_changed_predecessor(source_database):
    from types import SimpleNamespace

    from oam.indexing.store import IndexStore, StaleIndexWork
    from oam.workers.claims import claim_one

    connection, authority = source_database
    repository = SourceRepository()
    first = command(
        input_role="evidence_resource", resource_type="evidence", learning_eligible=False
    )
    repository.accept(connection, authority, first)
    connection.execute("UPDATE work_units SET status='succeeded'")
    connection.execute("UPDATE operations SET status='succeeded'")
    candidate = replace(
        first,
        source_version=None,
        expected_active_version=1,
        evidence_id="guard-e",
        operation_id="guard-op",
        work_unit_id="guard-work",
        idempotency_key="guard-key",
        request_hash=b"g" * 32,
    )
    repository.accept_candidate(connection, authority, candidate)
    connection.execute("SET LOCAL ROLE oam_queue")
    claim = claim_one(
        connection.cursor(),
        worker_id="candidate-worker",
        attempt_id="guard-attempt",
        lease_seconds=120,
        user_concurrency=2,
    )
    assert claim is not None
    connection.execute("SET LOCAL ROLE oam_content")
    store = SimpleNamespace(
        claim=claim,
        key=(authority.tenant_id, authority.user_id),
        worker_id="candidate-worker",
        generation_id="generation",
        source={"source_id": "source", "source_version": 2, "input_digest": b"g" * 32},
    )
    IndexStore.guard(store, connection)
    connection.execute("UPDATE sources SET status='deleted' WHERE source_id='source'")
    with pytest.raises(StaleIndexWork):
        IndexStore.guard(store, connection)


def test_competing_candidates_activate_only_against_original_predecessor(source_database):
    connection, authority = source_database
    repository = SourceRepository()
    first = command(
        input_role="evidence_resource", resource_type="evidence", learning_eligible=False
    )
    repository.accept(connection, authority, first)
    for index in (2, 3):
        candidate = replace(
            first,
            source_version=None,
            expected_active_version=1,
            evidence_id=f"candidate-e{index}",
            operation_id=f"candidate-op{index}",
            work_unit_id=f"candidate-work{index}",
            idempotency_key=f"candidate-key{index}",
            request_hash=bytes([index]) * 32,
        )
        repository.accept_candidate(connection, authority, candidate)
        connection.execute(
            "UPDATE operations SET stage_state=stage_state||"
            "'{\"source_searchable\":true}'::jsonb WHERE operation_id=%s",
            (f"candidate-op{index}",),
        )
    assert activate_resource_candidate(
        connection, authority.tenant_id, authority.user_id, "candidate-op2"
    )
    with pytest.raises(SourceVersionConflict, match="predecessor"):
        activate_resource_candidate(
            connection, authority.tenant_id, authority.user_id, "candidate-op3"
        )
    assert connection.execute(
        "SELECT active_version FROM sources WHERE source_id='source'"
    ).fetchone() == (2,)
    assert connection.execute(
        "SELECT status FROM source_versions WHERE source_version=2"
    ).fetchone() == ("active",)


def test_git_collection_preserves_binary_formats_and_html_source(
    source_database, monkeypatch, synthetic_model_environment
):
    import io

    from PIL import Image

    from oam.resources.remote_collection import RemoteChild

    connection, authority = source_database
    image = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(image, format="PNG")
    entries = [
        ("code.py", b"print(1)\n", "text/x-python"),
        ("source.html", b"<html><body>source code</body></html>", "text/html"),
        ("report.pdf", b"%PDF-1.7\n%%EOF", "application/pdf"),
        ("figure.png", image.getvalue(), "image/png"),
    ]
    children = [
        RemoteChild(
            name,
            body,
            name,
            media,
            {"repository_url": "https://github.com/example/repo", "commit": "a" * 40, "path": name},
        )
        for name, body, media in entries
    ]
    monkeypatch.setattr(
        "oam.resources.remote_collection.discover_remote", lambda *args, **kwargs: children
    )
    from oam.resources.collection_imports import _prepare_remote_children

    prepared, _ = _prepare_remote_children(children, {"mode": "git"})
    assert {child.key: media for child, media, error in prepared} == {
        "code.py": "text/plain",
        "source.html": "text/plain",
        "report.pdf": "application/pdf",
        "figure.png": "image/png",
    }
    assert all(error is None for _, _, error in prepared)
