"""A refresh queues one Profile behind the input preparation it requested."""

from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from oam.auth.credentials import AuthorizedUser
from oam.config import load_config
from oam.profiles import service
from oam.profiles.inputs import ProfileInputs


@pytest.mark.parametrize("profile_id,registered", [("work", True), ("missing", False)])
def test_named_refresh_uses_registry_instruction_and_scoped_operations(
    monkeypatch, profile_id, registered
):
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    inputs = ProfileInputs(b"i" * 32, b"s" * 32, {}, (), 0, 0, 0, (), 1, [], set(), 0)
    calls = []

    class Connection:
        def transaction(self):
            return nullcontext()

        def cursor(self, **kwargs):
            return nullcontext(self)

        def execute(self, query, params=()):
            calls.append((query, params))
            self.row = None
            if "SELECT index_generation_id" in query:
                self.row = ("gen",)
            elif "SELECT p.instruction,p.response_schema,COALESCE" in query:
                assert params[:2] == ("t", "u") and params[2] in {profile_id, "home"}
                self.row = ("Focus on work", None, None) if registered else None
            return self

        def fetchone(self):
            return self.row

        def fetchall(self):
            return []

    connection = Connection()
    authority = AuthorizedUser(
        "key", "t", "principal", "u", frozenset({"memory:read", "memory:append"})
    )
    pool = SimpleNamespace(connection=lambda: nullcontext(connection))
    monkeypatch.setattr(service, "bind_user", lambda *a: None)
    monkeypatch.setattr(service, "load_profile_inputs", lambda *a, **k: inputs)
    monkeypatch.setattr(service, "_current_snapshot", lambda *a: None)
    monkeypatch.setattr(service, "_latest_profile_instruction", lambda *a: None)
    monkeypatch.setattr(service, "require_queue_capacity", lambda *a: None)
    if not registered:
        with pytest.raises(service.ProfileNotFound):
            service.ProfileService(config, pool).refresh(authority, profile_id=profile_id)
        with pytest.raises(service.ProfileNotFound):
            service.ProfileService(config, pool).get(authority, 100, profile_id=profile_id)
        assert not any(query.startswith("INSERT INTO") for query, _ in calls)
        return
    result = service.ProfileService(config, pool).refresh(authority, profile_id=profile_id)
    operation = next(
        params for query, params in calls if query.startswith("INSERT INTO operations")
    )
    work = next(params for query, params in calls if query.startswith("INSERT INTO work_units"))
    assert operation[2] == result["operation_id"] == work[3]
    assert operation[-1].obj["profile_id"] == "work"
    assert operation[-1].obj["instruction"] == "Focus on work"
    for query, params in calls:
        if "o.kind='refresh_profile'" in query:
            assert f"{service.PROFILE_REFRESH_ID_SQL}=%s" in query
            assert "work" in params
    second = service.ProfileService(config, pool).refresh(authority, profile_id="home")
    operations = [params for query, params in calls if query.startswith("INSERT INTO operations")]
    work_units = [params for query, params in calls if query.startswith("INSERT INTO work_units")]
    assert second["operation_id"] != result["operation_id"]
    assert operations[0][4] == operations[1][4]  # Same evidence/instruction content identity.
    assert operations[1][-1].obj["profile_id"] == "home"
    assert work_units[0][2] != work_units[1][2]


@pytest.mark.parametrize("reset", [False, True])
def test_named_registry_instruction_survives_retraction_and_explicit_reset(monkeypatch, reset):
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    inputs = ProfileInputs(b"i" * 32, b"s" * 32, {}, (), 0, 0, 0, (), 1, [], set(), 0)
    stored = {"instruction": "Focus on work"}
    operations = []

    class Connection:
        def transaction(self):
            return nullcontext()

        def cursor(self, **kwargs):
            return nullcontext(self)

        def execute(self, query, params=()):
            self.row = None
            if "SELECT index_generation_id,policy_epoch" in query:
                self.row = ("gen", inputs.policy_epoch)
            elif "SELECT index_generation_id" in query:
                self.row = ("gen",)
            elif "SELECT p.instruction,p.response_schema,COALESCE" in query:
                self.row = (stored["instruction"], None, None)
            elif query.startswith("UPDATE profile_refresh_policies SET instruction"):
                assert params[2:] == ("t", "u", "work")
                stored["instruction"] = params[0]
            elif query.startswith("INSERT INTO operations"):
                operations.append(params[-1].obj)
            return self

        def fetchone(self):
            return self.row

        def fetchall(self):
            return []

    connection = Connection()
    authority = AuthorizedUser(
        "key", "t", "principal", "u", frozenset({"memory:read", "memory:append"})
    )
    pool = SimpleNamespace(connection=lambda: nullcontext(connection))
    monkeypatch.setattr(service, "bind_user", lambda *a: None)
    monkeypatch.setattr(service, "load_profile_inputs", lambda *a, **k: inputs)
    monkeypatch.setattr(service, "_current_snapshot", lambda *a: None)
    monkeypatch.setattr(service, "_latest_profile_instruction", lambda *a: "Obsolete instruction")
    monkeypatch.setattr(service, "require_queue_capacity", lambda *a: None)
    monkeypatch.setattr(service.SourceInspector, "_check_policy", lambda *a: None)
    profiles = service.ProfileService(config, pool)
    view = profiles.get(authority, 100, profile_id="work")
    assert view["instruction"] == "Focus on work" and view["freshness"] == "missing"
    profiles.refresh(authority, reset_instruction=reset, profile_id="work")
    profiles.refresh(authority, profile_id="work")
    assert [operation["instruction"] for operation in operations] == (
        [None, None] if reset else ["Focus on work", "Focus on work"]
    )


@pytest.mark.parametrize(
    ("existing_profile", "retry_started"), [(False, False), (True, False), (True, True)]
)
def test_refresh_prepares_pending_inputs_and_optional_failed_insights(
    monkeypatch, existing_profile, retry_started
):
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    inputs = ProfileInputs(
        b"i" * 32,
        b"s" * 32,
        {},
        (),
        2,
        1,
        0,
        ("pending",),
        1,
        [],
        set(),
        0,
        failed_source_ids=("failed",),
    )
    snapshot = None
    if existing_profile:
        inputs = replace(
            inputs,
            pending_inputs=1,
            waiting_source_ids=(),
            manifest={"units": {}, "sources": {}, "exact": "x"},
        )
        snapshot = {
            "profile_revision": 1,
            "published_at": None,
            "content": "Existing supported profile",
            "support_ids": [],
            "references": [],
            "instruction": None,
            "input_manifest": inputs.manifest,
            "input_identity": service.profile_identity(
                inputs.identity,
                None,
                config.profile.max_input_tokens,
                service.profile_query_prefix(config),
                service.resolve_counter(config.tokenizer).identity,
                config.profile.max_memory_tokens,
            ),
        }
    calls = []
    prepared = []

    class Connection:
        def transaction(self):
            return nullcontext()

        def cursor(self):
            return nullcontext(self)

        def execute(self, query, params=()):
            calls.append((query, params))
            self.row = ("gen",) if "SELECT index_generation_id" in query else None
            return self

        def fetchone(self):
            return self.row

        def fetchall(self):
            return []

    connection = Connection()
    authority = AuthorizedUser(
        "key", "t", "principal", "u", frozenset({"memory:read", "memory:append"})
    )
    pool = SimpleNamespace(connection=lambda: nullcontext(connection))
    monkeypatch.setattr(service, "load_profile_inputs", lambda *a, **k: inputs)
    monkeypatch.setattr(service, "_current_snapshot", lambda *a: snapshot)
    monkeypatch.setattr(service, "_latest_profile_instruction", lambda *a: None)
    monkeypatch.setattr(service, "require_queue_capacity", lambda *a: None)

    dependencies = ["index-retry", "insight-work"] if not existing_profile else []
    if retry_started:
        dependencies.append("l2-retry")

    def prepare(connection_arg, authority_arg, config_arg, source_ids, *, failed_source_ids):
        assert connection_arg is connection and authority_arg is authority
        prepared.append((source_ids, failed_source_ids))
        return dependencies

    monkeypatch.setattr(service, "prepare_profile_dependencies", prepare)
    result = service.ProfileService(config, pool).refresh(authority)
    assert prepared == [(inputs.waiting_source_ids, ("failed",))]
    if not dependencies:
        assert result["status"] == "unchanged"
        return
    assert result["status"] == "accepted"
    profile_work = next(
        params for query, params in calls if query.startswith("INSERT INTO work_units")
    )
    assert profile_work[-2] == dependencies
    assert profile_work[3] == result["operation_id"]


def test_unchanged_explicit_refresh_resumes_paused_automatic_policy(monkeypatch):
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    inputs = ProfileInputs(b"i" * 32, b"s" * 32, {}, (), 0, 0, 0, (), 1, [], set(), 0)
    inputs.manifest.update({"units": {}, "sources": {}, "exact": "x"})
    snapshot = {
        "content": "Supported profile",
        "instruction": None,
        "support_ids": [],
        "input_manifest": inputs.manifest,
        "input_identity": service.profile_identity(
            inputs.identity,
            None,
            config.profile.max_input_tokens,
            service.profile_query_prefix(config),
            service.resolve_counter(config.tokenizer).identity,
            config.profile.max_memory_tokens,
        ),
    }
    paused = {"value": True}

    class Connection:
        def transaction(self):
            return nullcontext()

        def cursor(self):
            return nullcontext(self)

        def execute(self, query, params=()):
            self.row = ("gen",) if "SELECT index_generation_id" in query else None
            if query.startswith("UPDATE profile_refresh_policies") and "SET paused=false" in query:
                assert params == ("t", "u", "user")
                paused["value"] = False
            return self

        def fetchone(self):
            return self.row

        def fetchall(self):
            return []

    monkeypatch.setattr(service, "load_profile_inputs", lambda *args, **kwargs: inputs)
    monkeypatch.setattr(service, "_current_snapshot", lambda *args: snapshot)
    monkeypatch.setattr(service, "_public_view", lambda *args: {"generation_calls": 0})
    authority = AuthorizedUser(
        "key", "t", "principal", "u", frozenset({"memory:read", "memory:append"})
    )
    pool = SimpleNamespace(connection=lambda: nullcontext(Connection()))
    result = service.ProfileService(config, pool).refresh(authority)
    assert result == {"status": "unchanged", "generation_calls": 0}
    assert paused["value"] is False
