from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError


def server_profile(**settings):
    from oam.config import load_config

    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config.profile
    return type(config).model_validate({**config.model_dump(), **settings})


def test_packaged_profile_schedule_is_incremental_after_changes_once_per_day():
    policy = server_profile()
    assert policy.refresh_mode == "incremental"
    assert policy.refresh_after_consolidation is True
    assert policy.min_refresh_interval_seconds == 86400


def test_server_accepts_one_consolidation_policy_for_every_user():
    policy = server_profile(refresh_after_consolidation=True, min_refresh_interval_seconds=86400)
    assert policy.refresh_after_consolidation and policy.min_refresh_interval_seconds == 86400


@pytest.mark.parametrize(
    "settings",
    [
        {"refresh_cron": "0 3 * * *", "refresh_after_consolidation": True},
        {"refresh_cron": "not cron"},
        {"full_refresh_cron": "0 0 3 * * *"},
        {"refresh_mode": "delta"},
        {"min_refresh_interval_seconds": -1},
    ],
)
def test_invalid_server_policies_are_rejected(settings):
    with pytest.raises(ValidationError):
        server_profile(**settings)


def test_full_schedule_has_independent_clock_and_drift_gate():
    from oam.profiles.scheduling import schedule_decision

    now = datetime(2026, 11, 15, 4, tzinfo=UTC)  # Sunday, after 03:00 UTC.
    policy = server_profile(full_refresh_cron="0 3 * * 0")
    state = {"last_full_at": now - timedelta(days=7), "last_success_at": now - timedelta(hours=2)}
    assert schedule_decision(policy, state, now, changed=False, ready=True) == "full"
    state["last_success_at"] = state["last_full_at"]
    assert schedule_decision(policy, state, now, changed=False, ready=True) is None


def test_normal_cron_skips_unchanged_and_honors_utc_boundary():
    from oam.profiles.scheduling import schedule_decision

    policy = server_profile(refresh_after_consolidation=False, refresh_cron="0 3 * * *")
    state = {"last_success_at": datetime(2026, 11, 14, 4, tzinfo=UTC)}
    assert (
        schedule_decision(
            policy, state, datetime(2026, 11, 15, 2, tzinfo=UTC), changed=True, ready=True
        )
        is None
    )
    assert (
        schedule_decision(
            policy, state, datetime(2026, 11, 15, 3, tzinfo=UTC), changed=True, ready=True
        )
        == "incremental"
    )
    assert (
        schedule_decision(
            policy, state, datetime(2026, 11, 15, 4, tzinfo=UTC), changed=False, ready=True
        )
        is None
    )


def test_new_server_policy_ignores_obsolete_full_deferral():
    from oam.profiles.scheduling import schedule_decision

    now = datetime(2026, 11, 15, 4, tzinfo=UTC)
    policy = server_profile(refresh_after_consolidation=True)
    state = {"pending_mode": "full"}
    assert schedule_decision(policy, state, now, changed=True, ready=True) == "incremental"
    assert schedule_decision(policy, state, now, changed=False, ready=True) is None


@pytest.mark.parametrize(
    "active,ready,age,freshness,eligible,failed_insights,expected",
    [
        (True, True, 7200, "dirty", True, 0, False),
        (False, False, 7200, "dirty", True, 0, False),
        (False, True, 300, "dirty", True, 0, False),
        (False, True, 7200, "dirty", True, 0, True),
        (False, True, 7200, "missing", False, 0, False),
        (False, True, 7200, "stale", False, 0, True),
        (False, True, 7200, "missing", True, 1, True),
        (False, False, 7200, "dirty", True, 1, False),
        (False, True, 7200, "partial", True, 1, False),
    ],
)
def test_admission_uses_server_policy_and_eligible_changes(
    monkeypatch, active, ready, age, freshness, eligible, failed_insights, expected
):
    from oam.config import load_config
    from oam.profiles import scheduling

    now = datetime(2026, 11, 15, 4, tzinfo=UTC)
    state = {
        "policy": {
            "mode": "full",
            "full_refresh_cron": "* * * * *",
            "min_refresh_interval_seconds": 0,
        },
        "overrides": {},
        "paused": False,
        "pending_mode": "full",
        "last_success_at": None,
        "last_full_at": None,
        "checked_at": now,
        "last_admitted_at": now - timedelta(seconds=age),
    }
    writes = []
    calls = []

    class Connection:
        def transaction(self):
            return nullcontext()

        def cursor(self, **kwargs):
            return nullcontext(self)

        def execute(self, query, params=()):
            if "SELECT profile_refresh_overrides FROM users" in query:
                self.row = ({},)
            elif "SELECT oam_authorize_user" in query:
                self.row = (1,)
            elif "FROM profile_refresh_policies" in query:
                self.row = state
            elif "SELECT clock_timestamp()" in query:
                self.row = (now,)
            elif "SELECT 1 FROM operations" in query:
                self.row = (1,) if active else None
            else:
                writes.append((query, params))
                self.row = None
            return self

        def fetchone(self):
            return self.row

    class Service:
        def __init__(self, *args):
            pass

        def read_with_eligibility(self, *args, profile_id):
            assert age >= 3600, "cooling-down users should skip the evidence scan"
            return {
                "updated_at": None,
                "pending_inputs": failed_insights + (0 if ready else 1),
                "failed_inputs": failed_insights,
                "blocked_inputs": 0,
                "freshness": freshness,
            }, eligible

        def refresh(self, *args, **kwargs):
            calls.append(kwargs)
            return {"status": "accepted", "operation_id": "op"}

    connection = Connection()
    # bind_user needs an execute-capable cursor, whereas dict cursor is a context manager.
    monkeypatch.setattr(scheduling, "bind_user", lambda *args: None)
    monkeypatch.setattr(scheduling, "ProfileService", Service)
    pool = SimpleNamespace(connection=lambda: nullcontext(connection))
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    config = config.model_copy(
        update={
            "profile": server_profile(
                refresh_after_consolidation=True, min_refresh_interval_seconds=3600
            )
        }
    )
    assert scheduling.admit_scheduled_profile(config, pool, "t", "u") is expected
    assert calls == ([{"mode": "incremental", "profile_id": "user"}] if expected else [])

    assert any("pending_mode=NULL" in sql for sql, _ in writes) is expected

    # The largest supported interval exceeds Python's timedelta range.
    state["overrides"] = {"min_refresh_interval_seconds": 2**53 - 1}
    assert not scheduling.admit_scheduled_profile(config, pool, "t", "u")


def test_profile_inherits_current_parent_and_can_disable_parent_cron():
    from oam.profiles.scheduling import resolve_profile_policy

    system = server_profile(
        refresh_after_consolidation=False,
        refresh_cron="0 3 * * *",
        min_refresh_interval_seconds=86400,
    )
    user = {"min_refresh_interval_seconds": 21600}
    inherited = resolve_profile_policy(system, user, {})
    assert inherited.min_refresh_interval_seconds == 21600 and inherited.refresh_cron == "0 3 * * *"
    work = resolve_profile_policy(
        system, user, {"min_refresh_interval_seconds": 0, "refresh_after_consolidation": True}
    )
    assert work.min_refresh_interval_seconds == 0 and work.refresh_cron is None
    assert work.refresh_after_consolidation
    assert not resolve_profile_policy(system, user, {"refresh_cron": ""}).automatic_refresh_enabled


def test_blank_cron_override_preserves_inherited_consolidation():
    from oam.contracts.profile import ProfilePolicyPatch
    from oam.profiles.scheduling import resolve_profile_policy

    patch = ProfilePolicyPatch(refresh_cron="   ").model_dump(exclude_unset=True)
    assert patch == {"refresh_cron": ""}
    resolved = resolve_profile_policy(server_profile(), patch)
    assert resolved.refresh_cron is None and resolved.refresh_after_consolidation
