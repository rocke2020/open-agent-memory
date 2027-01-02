"""Operator-only admission and evidence reuse for a retrospective L2 pass."""

import json

import pytest

from oam.cli import main


@pytest.fixture
def command(tmp_path, monkeypatch):
    path = tmp_path / "review.yaml"
    path.write_text(
        "database:\n  migration_dsn_env: TEST_REVIEW_DSN\n"
        "models:\n  vlm:\n    provider_output_token_bound: 8192\n"
    )
    monkeypatch.delenv("TEST_REVIEW_DSN", raising=False)
    return ["l2-review", "--config", str(path), "--tenant-id", "team", "--user-id", "user"]


def test_requires_selected_operator_dsn(command, monkeypatch, capsys):
    monkeypatch.setenv("OAM_API_DSN", "private-api")
    assert main([*command, "--insight-id", "i", "--token-budget", "500"]) == 2
    assert json.loads(capsys.readouterr().err) == {
        "error": "missing required environment variable TEST_REVIEW_DSN"
    }


@pytest.mark.parametrize(
    "args",
    [
        ["--limit", "1"],
        ["--token-budget", "5"],
        ["--limit", "2", "--insight-id", "i", "--token-budget", "5"],
        ["--insight-id", "i", "--reconsider", "--token-budget", "5"],
    ],
)
def test_requires_one_selector_and_budget_without_reconsideration(command, args, capsys):
    assert main(command + args) == 2
    assert "usage:" in capsys.readouterr().err


def test_insufficient_and_unbounded_plans_fail_before_opening_database(
    command, monkeypatch, capsys
):
    monkeypatch.setenv("TEST_REVIEW_DSN", "unused")
    monkeypatch.setattr("psycopg.connect", lambda *a, **kw: pytest.fail("opened database"))
    for option, value, budget in [
        ("--limit", "0", "100"),
        ("--limit", "1", "0"),
        ("--insight-id", " ", "500"),
    ]:
        assert main([*command, option, value, "--token-budget", budget]) == 2
        assert "error" in json.loads(capsys.readouterr().err)


@pytest.mark.parametrize(
    "marker,options,covered",
    [
        ({"status": "keep"}, {"effort": "high"}, True),
        ({"status": "correct"}, {"max_facts": 1000}, True),
        ({"status": "keep", "evidence": "other"}, {}, False),
        ({"status": "defer", "reason": "unresolved"}, {"budget": 1000}, True),
        ({"status": "defer", "reason": "too_large"}, {"budget": 1000}, True),
        ({"status": "defer", "reason": "too_large"}, {"max_input_tokens": 200}, False),
        ({"status": "defer", "reason": "too_large"}, {"max_facts": 3}, False),
        ({"status": "defer", "reason": "budget"}, {}, True),
        ({"status": "defer", "reason": "budget"}, {"budget": 101}, False),
        ({"status": "defer", "reason": "budget", "required_budget": 80}, {}, False),
        ({"status": "defer", "reason": "budget", "required_budget": 120}, {"budget": 119}, True),
    ],
)
def test_coverage_follows_evidence_and_specific_deferral(marker, options, covered):
    from oam.workers.l2_review import review_covered

    prior = {"budget": 100, "effort": "low", "max_input_tokens": 100, "max_facts": 2}
    result = {"revision": 1, "evidence": "same", **marker}

    class History:
        def execute(self, query, params):
            return self

        def fetchall(self):
            return [("i", result, prior)]

    target = {"id": "i", "evidence": "same", "revision": 2}
    assert review_covered(History(), ("t", "u"), "g", target, prior | options) is covered


def test_cli_redacts_database_errors(command, monkeypatch, capsys):
    import psycopg

    def unavailable(*args, **kwargs):
        raise psycopg.OperationalError("private connection failure")

    monkeypatch.setattr(psycopg, "connect", unavailable)
    monkeypatch.setenv("TEST_REVIEW_DSN", "private")
    assert main([*command, "--limit", "4", "--token-budget", "600"]) == 1
    assert json.loads(capsys.readouterr().err) == {"error": "operator database action failed"}


def test_admission_skips_covered_records_before_limit_and_persists_pollable_id(
    command, monkeypatch, capsys
):
    from contextlib import nullcontext

    from oam.indexing import insight_review
    from oam.workers import l2_review

    class Intake:
        def __init__(self):
            self.writes = []

        def cursor(self):
            return self

        def execute(self, query, params=None):
            if "pg_catalog.pg_roles" in query:
                self.rows = [(False, True)]
            elif "FROM users WHERE" in query:
                self.rows = [("active", "generation")]
            elif "jsonb_each" in query:
                self.rows = [("done", {"evidence": "before", "status": "correct"}, None)]
            elif "FROM eligible" in query:
                self.rows = [
                    ("unit1", "done", 6, 1, ["a", "b"]),
                    ("unit2", "rare", 5, 2, ["c", "d"]),
                    ("unit3", "cited", 1, 3, ["e", "f"]),
                ]
            elif "FROM obligations" in query:
                self.rows = [(0,)]
            elif query.startswith("INSERT"):
                self.writes.append(params)
            elif "set_config" not in query:
                pytest.fail(query)
            return self

        def fetchone(self):
            return self.rows[0]

        def fetchall(self):
            return self.rows

    db = Intake()
    monkeypatch.setenv("TEST_REVIEW_DSN", "synthetic")
    monkeypatch.setattr("psycopg.connect", lambda *a, **kw: nullcontext(db))
    monkeypatch.setattr(l2_review, "citation_counts", lambda *a: {"unit1": 10, "unit3": 4})
    monkeypatch.setattr(
        insight_review,
        "evidence_keys",
        lambda *a: {"done": "before", "rare": "other", "cited": "fresh"},
    )
    assert main([*command, "--limit", "1", "--token-budget", "600"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["selected_count"] == 1
    operation, work = db.writes
    state = operation[-1].obj
    assert operation[2] == state["l2_batch_id"] == receipt["operation_id"] == work[3]
    assert "l2_due_at" not in state
    assert state["retrospective"]["targets"] == [
        {"id": "cited", "revision": 1, "evidence": "fresh"}
    ]
    assert state["retrospective"]["budget"] == 600
    assert work[5] == "generation"


def test_memberless_review_consumes_capacity_while_source_batch_shares_its_member_slot():
    import sqlite3
    from contextlib import closing

    from oam.db.queue_admission import PENDING_ROOTS_SQL

    # Run the actual count over in-memory input rows without writing any database.
    inputs = """
        WITH operations(tenant_id,user_id,operation_id,kind,retry_of_operation_id,
                        stage_state,status) AS (VALUES
            ('t','u','pass','consolidate',NULL,'{"l2_batch_id":"pass","retrospective":{}}','accepted'),
            ('t','u','source','index_interaction',NULL,'{}','running'),
            ('t','u','batch','consolidate',NULL,'{"l2_batch_id":"batch"}','accepted')
        ), work_units(tenant_id,user_id,operation_id,status)
            AS (SELECT NULL,NULL,NULL,NULL WHERE 0),
        l2_batch_members(tenant_id,user_id,batch_id,source_operation_id,status)
            AS (VALUES ('t','u','batch','source','pending')),
    """
    query = inputs + PENDING_ROOTS_SQL.removeprefix("WITH ").replace("%s", "?")
    with closing(sqlite3.connect(":memory:")) as db:
        assert db.execute(query, ("t", "u")).fetchone() == (2,)


def test_daily_review_is_opt_in_and_requires_a_bounded_scope(tmp_path):
    from oam.config import ConfigurationError, load_config
    from oam.paths import default_config_path

    cfg = load_config(default_config_path(), environment={}).config
    assert not cfg.worker.daily_insight_reviews
    path = tmp_path / "daily.yaml"
    rule = {"tenant_id": "team", "user_id": "person", "token_budget": 100000}
    settings = {"models": {"vlm": {"provider_output_token_bound": 8192}}}

    def read(rules, **options):
        path.write_text(
            json.dumps(settings | {"worker": {"daily_insight_reviews": rules}} | options)
        )
        return load_config(path, environment={}).config

    scheduled = read([rule])
    assert scheduled.worker.daily_insight_reviews[0].model_dump() == dict(
        rule, soft_token_budget=100000
    )
    assert "daily_insight_reviews" not in scheduled.worker.model_dump(mode="json")
    assert "person" not in json.dumps(scheduled.model_dump(mode="json")["worker"])
    enabled_digest = load_config(path, environment={}).sha256
    read([])
    assert load_config(path, environment={}).sha256 != enabled_digest
    assert not scheduled.index.insight_review and scheduled.index.insight_review_effort == "high"
    assert scheduled.retry.max_attempts == 4
    for rules in (
        [rule, rule],
        [dict(rule, user_id=" ")],
        [dict(rule, tenant_id="")],
        [dict(rule, token_budget=0)],
        [dict(rule, token_budget=True)],
        [dict(rule, soft_token_budget=0)],
        [dict(rule, limit=4)],
    ):
        with pytest.raises(ConfigurationError):
            read(rules)
    with pytest.raises(ConfigurationError):
        read([rule], index={"insights_enabled": False})
    with pytest.raises(ConfigurationError):
        read([rule], models={"vlm": {"provider_output_token_bound": None}})


def test_daily_review_has_no_fixed_count(monkeypatch):
    from types import SimpleNamespace

    from oam.indexing import insight_review
    from oam.workers import l2_review

    class Candidates:
        def execute(self, *args):
            return self

        def fetchall(self):
            return [(str(i), str(i), 1, i, ["a", "b"]) for i in range(7)]

    monkeypatch.setattr(
        insight_review, "evidence_keys", lambda *args: {str(i): str(i) for i in range(7)}
    )
    monkeypatch.setattr(l2_review, "_covered", lambda *args: {("0", "0")})
    monkeypatch.setattr(l2_review, "citation_counts", lambda *args: {"5": 2})
    args = (Candidates(), SimpleNamespace(tenant_id="team", user_id="person"), "g", {}, None)
    assert [t["id"] for t in l2_review._targets(*args, None)] == ["5", "1", "2", "3", "4", "6"]
    assert len(l2_review._targets(*args, 2)) == 2
