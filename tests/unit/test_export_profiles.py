"""Named Profiles share export eligibility without sharing identities."""

from types import SimpleNamespace

from oam.auth.credentials import AuthorizedUser
from oam.config import load_config
from oam.exports import repository


def test_export_named_snapshot_uses_named_identity_and_existing_eligibility(monkeypatch):
    calls = []

    class Connection:
        def execute(self, statement, params):
            calls.append((statement, params))
            return self

        def fetchone(self):
            return (True,) if calls[-1][0].startswith("SELECT EXISTS") else ("Work", None, "工作")

    authority = AuthorizedUser("worker", "tenant", "worker", "owner", frozenset())

    def snapshot(connection, authority, profile_id="user"):
        calls.append(profile_id)
        return None

    monkeypatch.setattr(repository, "_current_snapshot", snapshot)
    monkeypatch.setattr(repository, "load_profile_inputs", lambda *a, **kw: SimpleNamespace())
    monkeypatch.setattr(
        repository,
        "registered_profile_view",
        lambda *a: dict(
            profile_revision=2,
            input_identity="input",
            policy_epoch=1,
            freshness="current",
            pending_inputs=0,
            content="Safe",
            instruction="Work",
            references=[],
            support_ids=[],
        ),
    )
    record = repository.ExportRepository(
        load_config("configs/defaults.yaml").config
    )._profile_record(Connection(), authority, "generation", profile_id="work")
    assert record["profile_id"] == "work"
    assert record["name"] == "工作"
    assert "work" in calls
    assert calls[0][1][:3] == ("tenant", "owner", "work")
