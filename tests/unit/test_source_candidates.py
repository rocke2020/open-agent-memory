from test_source_repository import RecordingConnection, _authority, _command

from oam.db.sources import SourceRepository


def test_candidate_keeps_published_version_and_does_not_withdraw_old_operations():
    connection = RecordingConnection(
        [(4, "generation-1"), None, (2, "text/plain", b"old", 5), ("source-1",)]
    )
    receipt = SourceRepository().accept_candidate(
        connection,
        _authority(),
        _command(source_version=None, expected_active_version=2, media_type="text/plain"),
    )
    assert not receipt.reused
    calls = connection.cursor_value.calls
    assert not any("SET active_version =" in sql for sql, _ in calls)
    assert not any("SET status = 'superseded'" in sql for sql, _ in calls)
    assert not any("source_superseded" in str(args) for _, args in calls)
    assert any("INSERT INTO resource_candidates" in sql for sql, _ in calls)
    version = next(args for sql, args in calls if "INSERT INTO source_versions" in sql)
    assert version[3] == 6


class ActivationConnection:
    def __init__(self, rows):
        self.rows = iter(rows)
        self.calls = []

    def execute(self, query, args=()):
        self.calls.append((query, args))
        return self

    def fetchone(self):
        return next(self.rows)


def test_candidate_activation_requires_detail_and_cas_before_retiring_old_version():
    import pytest

    from oam.db.sources import SourceVersionConflict, activate_resource_candidate

    not_ready = ActivationConnection([("s", 6, 2, {"source_searchable": False})])
    with pytest.raises(SourceVersionConflict, match="not ready"):
        activate_resource_candidate(not_ready, "t", "u", "op")
    assert not any(sql.startswith("UPDATE") for sql, _ in not_ready.calls)
    raced = ActivationConnection([("s", 6, 2, {"source_searchable": True}), None])
    with pytest.raises(SourceVersionConflict, match="predecessor"):
        activate_resource_candidate(raced, "t", "u", "op")
    assert not any("UPDATE source_versions" in sql for sql, _ in raced.calls)
    ready = ActivationConnection(
        [("s", 6, 2, {"source_searchable": True, "candidate_title": "New title"}), ("s",)]
    )
    assert activate_resource_candidate(ready, "t", "u", "op")
    assert ready.calls[1][1] == (6, "New title", "t", "u", "s", 2)
    assert ready.calls[2][1] == ("t", "u", "s", 2)


def test_stored_candidate_envelope_preserves_gap_after_failed_revision():
    from oam.resources.originals import AcceptedEvidenceResource

    metadata = AcceptedEvidenceResource(
        resource_id="s",
        filename="readme.md",
        media_type="text/plain",
        byte_length=1,
        sha256="a" * 64,
        source_version=3,
        expected_active_version=1,
    )
    assert metadata.source_version == 3
