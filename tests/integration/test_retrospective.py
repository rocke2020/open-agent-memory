"""Retrospective decisions use published revisions without admitting another source."""

import json

import psycopg
import pytest
from test_core_http import core_database as core_database
from test_l2_batch_window import atlas_correction, ready_source
from test_l2_batch_window import batch_runtime as batch_runtime

from oam.config import load_config
from oam.models.runtime import ModelResult, Usage
from oam.workers.index_source import process_one

pytestmark = pytest.mark.integration


async def publish(r, cfg):
    source = await ready_source(
        r,
        "initial",
        [
            "Production Atlas owned by Lin rolls back at 5 percent failures.",
            "Production Atlas recovery requires two approvers.",
            "Beacon alone has a manual approval policy.",
        ],
        config=cfg,
    )
    op = source["stage_state"]["consolidation_operation_id"]
    with psycopg.connect(r.dsn) as conn:
        conn.execute(
            "UPDATE work_units SET available_at=clock_timestamp() WHERE tenant_id=%s "
            "AND operation_id=%s",
            (r.tenant, op),
        )
    assert process_one(cfg, r.queue, r.content, models=r.models, worker_id="initial")
    with psycopg.connect(r.dsn) as conn:
        return conn.execute(
            "SELECT insight_id FROM insights WHERE tenant_id=%s AND user_id='scope' "
            "AND visible_to IS NULL",
            (r.tenant,),
        ).fetchone()[0]


async def test_reviews_without_ingest_and_skips_after_citations(
    batch_runtime, tmp_path, monkeypatch, capsys
):
    from oam.workers.l2_review import queue_review

    r = batch_runtime
    p = tmp_path / "config.yaml"
    p.write_text("models:\n  vlm:\n    provider_output_token_bound: 8192\n")
    cfg = load_config(p).config
    target = await publish(r, cfg)

    def queue(**extra):
        return queue_review(
            r.dsn, cfg, r.tenant, "scope", insight_id=target, token_budget=100000, **extra
        )["operation_id"]

    op = queue()
    assert op and not queue()
    calls = []
    normal = r.models.generate

    def generate(role, **options):
        if "drafts" not in json.loads(options["user"]):
            return normal(role, **options)
        request = json.loads(options["user"])
        calls.append(request)
        assert options["reasoning_effort"] == "high"
        assert all(
            f["quote"] in request["passages"][f["passage"]] and "text" not in f
            for f in request["facts"]
        )
        wrong = next(f["id"] for f in request["facts"] if "Beacon" in f["quote"])
        assert list(request) == ["passages", "facts", "attribution_context", "drafts"]
        return response(
            [
                dict(
                    atlas_correction(request),
                    remove=[dict(id=wrong, quote="Beacon alone", reason="The owner is Beacon")],
                )
            ]
        )

    monkeypatch.setattr(r.models, "generate", generate)
    assert process_one(cfg, r.queue, r.content, models=r.models, worker_id="retrospective")
    state = (await r.client.get(f"/v1/users/scope/operations/{op}")).json()
    assert state["status"] == "succeeded", state
    assert state["stage_state"]["review_results"][target]["status"] == "correct", state
    assert len(calls) == 1
    assert queue() is None
    from oam.cli import main

    monkeypatch.setenv(cfg.database.migration_dsn_env, r.dsn)
    args = ["l2-review-log", "--config", str(p), "--tenant-id", r.tenant, "--user-id", "scope"]
    capsys.readouterr()
    assert main(args) == 0
    log = json.loads(capsys.readouterr().out)
    assert log["operation_id"] == op and log["usage"]["total_tokens"] == 100
    assert log["counts"] == {"correct": 1}
    (change,) = log["corrections"]
    assert change["insight_id"] == target
    assert "manual approval" in change["before"]["text"]
    assert "two approvers" in change["after"]["text"]
    assert change["before"]["revision"] == 1 and change["after"]["revision"] == 2
    assert len(change["removed_support_ids"]) == 1
    assert change["added_support_ids"] == []
    assert log["reviews"][0]["elapsed_ms"] > 0
    assert len(change["before"]["support_ids"]) == 3 and len(change["after"]["support_ids"]) == 2
    assert main([*args[:-1], "other", "--operation-id", op]) == 2
    assert "approval" not in str(capsys.readouterr())
    r.app.state.runtime.models = r.models
    for mode in ("fast", "normal"):
        result = await r.client.post(
            "/v1/recall", json={"user_id": "scope", "query": "Atlas", "recall_level": mode}
        )
        assert (
            "Production Atlas owned by Lin rolls back at 5 percent failures with two approvers."
            in result.json()["context"]
        )
        unit = next(i for i in result.json()["items"] if i.get("insight_id") == target)
        report = await r.client.post(
            "/v1/users/scope/memory-citations",
            json={"trace_id": result.json()["trace_id"], "unit_ids": [unit["unit_id"]]},
        )
        assert report.json() == {"status": "recorded", "credited_units": 1}
    assert not queue() and len(calls) == 1
    with psycopg.connect(r.dsn) as conn:
        assert conn.execute(
            "SELECT count(*) FROM insight_support WHERE tenant_id=%s AND insight_id=%s "
            "AND insight_revision=2",
            (r.tenant, target),
        ).fetchone() == (2,)
        assert conn.execute(
            "SELECT count(*) FROM memories WHERE tenant_id=%s AND lifecycle_state='active'",
            (r.tenant,),
        ).fetchone() == (3,)

    # A withdrawn detached source must immediately hide the old text, before cleanup.
    with psycopg.connect(r.dsn) as db:
        db.execute(
            "UPDATE evidence SET status='excluded' WHERE tenant_id=%s AND evidence_id IN "
            "(SELECT evidence_id FROM support WHERE tenant_id=%s AND memory_id=%s)",
            (
                r.tenant,
                r.tenant,
                next(f["id"] for f in calls[0]["facts"] if "Beacon" in f["quote"]),
            ),
        )
    capsys.readouterr()
    assert main([*args, "--operation-id", op]) == 0
    redacted = json.loads(capsys.readouterr().out)
    (entry,) = redacted["corrections"]
    assert entry["before"] is None and entry["after"] == change["after"]
    assert "manual approval" not in json.dumps(redacted)


def configured(r, **changes):
    return r.config.model_copy(
        update={
            "index": r.config.index.model_copy(update=changes),
            "models": r.config.models.model_copy(
                update={
                    "vlm": r.config.models.vlm.model_copy(
                        update={"provider_output_token_bound": 8192}
                    )
                }
            ),
        }
    )


def request(r, cfg, target, budget=100000):
    from oam.workers.l2_review import queue_review

    return queue_review(r.dsn, cfg, r.tenant, "scope", insight_id=target, token_budget=budget)[
        "operation_id"
    ]


def work(r, cfg):
    assert process_one(cfg, r.queue, r.content, models=r.models, worker_id="review")


def response(decisions=None):
    if decisions is None:
        decisions = [{"draft": 0, "decision": "keep"}]
    return ModelResult(
        content=json.dumps({"decisions": decisions}),
        usage=Usage(
            input_tokens=60,
            output_tokens=40,
            total_tokens=100,
            reasoning_tokens=22,
            coverage="complete",
        ),
    )


async def decision(r, op, target):
    state = (await r.client.get(f"/v1/users/scope/operations/{op}")).json()
    assert state["status"] == "succeeded", state
    return state["stage_state"]["review_results"][target]


@pytest.mark.parametrize("case", ["budget", "too_large", "uncertain", "keep"])
async def test_review_only_reconsiders_changed_evidence_or_resolved_limit(
    batch_runtime, case, monkeypatch
):
    r = batch_runtime
    cfg = configured(r)
    target = await publish(r, cfg)
    calls = []

    def judge(role, **opts):
        calls.append(opts)
        return response(
            [{"draft": 0, "decision": "withhold", "reason": "uncertain"}]
            if case == "uncertain"
            else None
        )

    enabled = configured(r, insight_review_max_facts=1) if case == "too_large" else cfg
    budget = 1 if case == "budget" else 100000
    with monkeypatch.context() as m:
        m.setattr(r.models, "generate", judge)
        op = request(r, enabled, target, budget)
        work(r, enabled)
        mark = await decision(r, op, target)
        assert mark.get("reason", mark["status"]) == case
        assert not request(r, enabled, target, budget)
        assert len(calls) == int(case in {"keep", "uncertain"})
        if case == "too_large":
            assert not request(
                r,
                configured(r, insight_review_max_facts=2, insight_review_max_input_tokens=16384),
                target,
            )
        if case in {"budget", "too_large"}:
            op = request(r, cfg, target)
            work(r, cfg)
            assert (await decision(r, op, target))["status"] == "keep"
        assert len(calls) == 1
        assert not request(r, configured(r, insight_review_effort="low"), target)
    # An unrelated accepted source does not authorize another review.
    await ready_source(r, "unrelated", ["Tomorrow I am going hiking."], config=cfg)
    assert not request(r, cfg, target)
    assert len(calls) == 1


async def test_oversized_input_needs_sufficient_input_allowance(batch_runtime, monkeypatch):
    r = batch_runtime
    cfg = configured(r, insight_review_max_input_tokens=1)
    target = await publish(r, cfg)
    op = request(r, cfg, target)
    work(r, cfg)
    mark = await decision(r, op, target)
    assert mark["reason"] == "too_large"
    required = mark["required_input_tokens"]
    assert not request(
        r,
        configured(r, insight_review_max_facts=128, insight_review_max_input_tokens=required - 1),
        target,
    )
    larger = configured(r, insight_review_max_input_tokens=required)
    monkeypatch.setattr(r.models, "generate", lambda *a, **kw: response())
    op = request(r, larger, target)
    work(r, larger)
    assert (await decision(r, op, target))["status"] == "keep"


async def test_review_discards_withdrawal_while_model_works(batch_runtime, monkeypatch):
    r = batch_runtime
    cfg = configured(r)
    target = await publish(r, cfg)
    op = request(r, cfg, target)

    def withdraw(role, **opts):
        from oam.governance.cleanup import _remove_projection_checkpoints

        with psycopg.connect(r.dsn) as conn:
            conn.execute("UPDATE evidence SET status='excluded' WHERE tenant_id=%s", (r.tenant,))
            _remove_projection_checkpoints(conn, (r.tenant, "scope"), {target: 1})
        return response([atlas_correction(json.loads(opts["user"]))])

    monkeypatch.setattr(r.models, "generate", withdraw)
    work(r, cfg)
    assert (await decision(r, op, target))["reason"] == "stale"
    with psycopg.connect(r.dsn) as conn:
        assert conn.execute(
            "SELECT output,invalidated,usage->>'total_tokens' FROM "
            "l2_batch_groups WHERE tenant_id=%s AND batch_id=%s AND stage_key='insight'",
            (r.tenant, op),
        ).fetchone() == ({}, True, "100")
        assert conn.execute(
            "SELECT max(revision) FROM insights WHERE tenant_id=%s", (r.tenant,)
        ).fetchone() == (1,)


async def test_review_durable_checkpoint_survives_restart(batch_runtime, monkeypatch):
    from oam.indexing import retrospective
    from oam.indexing.batch import BatchStore

    r = batch_runtime
    cfg = configured(r)
    target = await publish(r, cfg)
    op = request(r, cfg, target)
    calls = []

    def judge(role, **opts):
        calls.append(opts)
        return response([atlas_correction(json.loads(opts["user"]))])

    def crash(*args, **kwargs):
        raise RuntimeError("simulated crash")

    monkeypatch.setattr(r.models, "generate", judge)
    with monkeypatch.context() as m:
        m.setattr(retrospective, "_publish_group", crash)
        m.setattr(BatchStore, "fail", lambda *args: None)
        with pytest.raises(RuntimeError, match="simulated crash"):
            work(r, cfg)
    with psycopg.connect(r.dsn) as conn:
        conn.execute(
            "UPDATE work_units SET lease_expires_at=clock_timestamp()-interval '1 second' "
            "WHERE tenant_id=%s AND operation_id=%s",
            (r.tenant, op),
        )
    work(r, cfg)
    assert (await decision(r, op, target))["status"] == "correct"
    assert len(calls) == 1
    assert not request(r, cfg, target)


async def test_same_evidence_new_revision_skips_then_new_link_runs_once(batch_runtime, monkeypatch):
    r = batch_runtime
    cfg = configured(r)
    target = await publish(r, cfg)
    calls = []

    def judge(role, **opts):
        calls.append(opts)
        return response()

    with monkeypatch.context() as m:
        m.setattr(r.models, "generate", judge)
        assert request(r, cfg, target)
        work(r, cfg)
    with psycopg.connect(r.dsn) as conn:
        key = (r.tenant, target)
        conn.execute(
            "UPDATE insights SET visible_to=visible_from+1 WHERE tenant_id=%s AND insight_id=%s",
            key,
        )
        conn.execute(
            "INSERT INTO insights(tenant_id,user_id,insight_id,revision,synthesis_text,"
            "input_digest,recipe_id,generation_id,visible_from,subtype) SELECT tenant_id,user_id,"
            "insight_id,2,'Reworded policy',input_digest,recipe_id,generation_id,"
            "visible_from+1,subtype "
            "FROM insights WHERE tenant_id=%s AND insight_id=%s AND revision=1",
            key,
        )
        conn.execute(
            "INSERT INTO insight_support SELECT tenant_id,user_id,insight_id,2,memory_id,1 "
            "FROM insight_support WHERE tenant_id=%s AND insight_id=%s AND insight_revision=1",
            key,
        )
        conn.execute(
            "INSERT INTO search_units(tenant_id,user_id,unit_id,kind,origin,insight_id,"
            "insight_revision,generation_id,content_text,locator,embedding,lexical_text) "
            "SELECT tenant_id,user_id,'changed',kind,origin,insight_id,2,generation_id,"
            "'Reworded policy',locator,embedding,'Reworded policy' FROM search_units "
            "WHERE tenant_id=%s AND insight_id=%s AND insight_revision=1",
            key,
        )
    assert request(r, cfg, target) is None
    await ready_source(r, "change", ["Atlas now requires a third approver."], config=cfg)
    assert request(r, cfg, target) is None
    with psycopg.connect(r.dsn) as conn:
        conn.execute(
            "INSERT INTO insight_support SELECT tenant_id,user_id,%s,2,memory_id,1 "
            "FROM memories WHERE tenant_id=%s AND canonical_claim LIKE '%%third%%'",
            (target, r.tenant),
        )
    op = request(r, cfg, target)
    assert op
    monkeypatch.setattr(r.models, "generate", judge)
    work(r, cfg)
    assert (await decision(r, op, target))["status"] == "keep"
    assert len(calls) == 2 and not request(r, cfg, target)


async def test_unsupported_evidence_does_not_reopen_when_limits_grow(batch_runtime):
    r = batch_runtime
    cfg = configured(r)
    target = await publish(r, cfg)
    with psycopg.connect(r.dsn) as conn:
        conn.execute("UPDATE support SET support_kind='statement' WHERE tenant_id=%s", (r.tenant,))
    op = request(r, cfg, target)
    assert op
    work(r, cfg)
    assert (await decision(r, op, target))["reason"] == "unsupported"
    assert not request(r, configured(r, insight_review_max_facts=128), target)


async def test_same_message_attribution_change_reopens_unchanged_links_once(
    batch_runtime, monkeypatch
):
    r = batch_runtime
    cfg = configured(r)
    original = r.models.generate

    def extract(role, **opts):
        result = original(role, **opts)
        if role == "extraction":
            content = json.loads(result.content)
            for fact in list(content["facts"]):
                if "owned by Lin" in fact["text"]:
                    content["facts"].append(
                        {**fact, "text": "Lin owns Production Atlas.", "quote": "owned by Lin"}
                    )
            return result.model_copy(update={"content": json.dumps(content)})
        return result

    monkeypatch.setattr(r.models, "generate", extract)
    target = await publish(r, cfg)
    with psycopg.connect(r.dsn) as conn:
        # The legacy conclusion did not cite the other fact from the same message.
        context = conn.execute(
            "DELETE FROM insight_support s USING memories m WHERE s.tenant_id=%s "
            "AND s.tenant_id=m.tenant_id AND s.memory_id=m.memory_id AND s.insight_id=%s "
            "AND m.canonical_claim='Lin owns Production Atlas.' RETURNING m.memory_id",
            (r.tenant, target),
        ).fetchone()[0]
    inputs = []

    def judge(role, **opts):
        inputs.append(json.loads(opts["user"]))
        return response()

    monkeypatch.setattr(r.models, "generate", judge)
    for expected in (1, 0):
        op = request(r, cfg, target)
        assert op
        work(r, cfg)
        assert (await decision(r, op, target))["status"] == "keep"
        assert not request(r, cfg, target)
        assert len(inputs[-1]["attribution_context"]) == expected
        if expected:
            with psycopg.connect(r.dsn) as conn:
                conn.execute(
                    "UPDATE memories SET visible_to=visible_from+1 "
                    "WHERE tenant_id=%s AND memory_id=%s",
                    (r.tenant, context),
                )
    assert len(inputs) == 2 and inputs[0]["drafts"] == inputs[1]["drafts"]


async def test_undersupported_edit_defers_without_losing_links(batch_runtime, monkeypatch):
    r = batch_runtime
    cfg = configured(r)
    target = await publish(r, cfg)
    op = request(r, cfg, target)

    def insufficient(role, **opts):
        payload = json.loads(opts["user"])
        return response(
            [
                {
                    "draft": 0,
                    "decision": "correct",
                    "remove": [
                        {
                            "id": f["id"],
                            "quote": payload["passages"][f["passage"]],
                            "reason": "conflicting ownership",
                        }
                        for f in payload["facts"][:2]
                    ],
                }
            ]
        )

    monkeypatch.setattr(r.models, "generate", insufficient)
    work(r, cfg)
    assert (await decision(r, op, target))["reason"] == "insufficient_support"
    assert not request(r, cfg, target)
    with psycopg.connect(r.dsn) as conn:
        assert conn.execute(
            "SELECT count(*) FROM insight_support WHERE tenant_id=%s AND insight_id=%s",
            (r.tenant, target),
        ).fetchone() == (3,)


async def test_operator_requires_output_bound_for_new_paid_admission_only(batch_runtime):
    r = batch_runtime
    cfg = configured(r)
    target = await publish(r, cfg)
    with pytest.raises(ValueError, match="provider_output_token_bound"):
        request(r, r.config, target)


async def test_review_handles_terminal_interruption_without_buying_the_decision_twice(
    batch_runtime, monkeypatch
):
    from oam.indexing import retrospective

    r = batch_runtime
    cfg = configured(r)
    target = await publish(r, cfg)
    op = request(r, cfg, target)
    calls = []

    def judge(role, **opts):
        calls.append(opts)
        return response([atlas_correction(json.loads(opts["user"]))])

    def crash(*args, **kwargs):
        raise RuntimeError("interrupted publication")

    monkeypatch.setattr(r.models, "generate", judge)
    with monkeypatch.context() as m:
        m.setattr(retrospective, "_publish_group", crash)
        with pytest.raises(RuntimeError, match="interrupted publication"):
            work(r, cfg)
    assert len(calls) == 1
    assert (await r.client.get(f"/v1/users/scope/operations/{op}")).json()["status"] == "partial"
    op2 = request(r, cfg, target)
    assert op2
    work(r, cfg)
    assert (await decision(r, op2, target))["status"] == "correct"
    assert len(calls) == 1


async def test_stale_target_after_admission_and_queue_capacity(batch_runtime, monkeypatch):
    from oam.db.queue_admission import PENDING_ROOTS_SQL

    r = batch_runtime
    cfg = configured(r)
    target = await publish(r, cfg)
    op = request(r, cfg, target)
    with psycopg.connect(r.dsn) as conn:
        assert conn.execute(PENDING_ROOTS_SQL, (r.tenant, "scope")).fetchone() == (1,)
        conn.execute(
            "UPDATE insights SET visible_to=visible_from+1 WHERE tenant_id=%s AND insight_id=%s",
            (r.tenant, target),
        )
    monkeypatch.setattr(r.models, "generate", lambda *a, **kw: pytest.fail("stale model request"))
    work(r, cfg)
    assert (await decision(r, op, target))["reason"] == "stale"


@pytest.mark.parametrize("case", ["unsupported_link", "missing", "unquoted"])
async def test_invalid_review_retries_without_a_keep_or_free_attempt(
    batch_runtime, monkeypatch, case
):
    from oam.indexing.extraction import ExtractionError

    r = batch_runtime
    cfg = configured(r)
    target = await publish(r, cfg)
    op = request(r, cfg, target)
    invalid = {"draft": 0, "decision": "correct"}
    if case == "unsupported_link":
        invalid["remove"] = [{"id": "invented", "quote": "invented", "reason": "unproven"}]
    else:
        invalid["changes"] = [
            dict(
                field="text",
                before="manual approval",
                after="approval",
                passage=0,
                quote="invented",
            )
        ]
    calls = iter([response([] if case == "missing" else [invalid]), response()])
    monkeypatch.setattr(r.models, "generate", lambda *a, **kw: next(calls))
    with pytest.raises(ExtractionError):
        work(r, cfg)
    with psycopg.connect(r.dsn) as conn:
        saved = conn.execute(
            "SELECT stage_state FROM operations WHERE tenant_id=%s AND operation_id=%s",
            (r.tenant, op),
        ).fetchone()[0]
        assert not saved.get("review_results")
        conn.execute(
            "UPDATE work_units SET available_at=clock_timestamp() WHERE tenant_id=%s "
            "AND operation_id=%s",
            (r.tenant, op),
        )
    work(r, cfg)
    assert (await decision(r, op, target))["status"] == "keep"
    state = (await r.client.get(f"/v1/users/scope/operations/{op}")).json()
    assert state["usage"]["total_tokens"] == 200
    assert state["stage_state"]["review_reserved"] == 2 * saved["review_reserved"]


async def test_daily_review_uses_scoped_worker_and_durable_clock(
    batch_runtime, monkeypatch, tmp_path
):
    import asyncio

    from psycopg_pool import ConnectionPool

    from oam.workers.l2_review import run_daily_review_tick

    r = batch_runtime
    path = tmp_path / "daily.yaml"
    path.write_text(
        json.dumps(
            {
                "worker": {
                    "daily_insight_reviews": [
                        dict(tenant_id=r.tenant, user_id="scope", token_budget=100000)
                    ]
                },
                "models": {"vlm": {"provider_output_token_bound": 8192}},
            }
        )
    )
    cfg = load_config(path).config
    target = await publish(r, cfg)
    calls = []

    def model(role, **opts):
        calls.append(opts["reasoning_effort"])
        return response()

    monkeypatch.setattr(r.models, "generate", model)

    def tick():
        with ConnectionPool(r.content, min_size=1, max_size=1) as pool:
            return run_daily_review_tick(cfg, pool)

    # Independent pools simulate processes racing on the same worker scope.
    assert sorted(await asyncio.gather(asyncio.to_thread(tick), asyncio.to_thread(tick))) == [0, 1]

    def inspect():
        with psycopg.connect(r.dsn) as db:
            return db.execute(
                "SELECT operation_id,stage_state FROM operations WHERE tenant_id=%s "
                "AND user_id='scope' AND stage_state?'retrospective' ORDER BY created_at",
                (r.tenant,),
            ).fetchall()

    ((op, state),) = inspect()
    assert state["retrospective"]["daily"] is True and state["retrospective"]["budget"] == 100000
    work(r, cfg)
    assert (await decision(r, op, target))["status"] == "keep"
    assert tick() == 0 and calls == ["high"]

    def age(hours):
        with psycopg.connect(r.dsn) as db:
            db.execute(
                "UPDATE users SET last_insight_review_check_at=clock_timestamp() "
                "- %s*interval '1 hour' WHERE tenant_id=%s AND user_id='scope'",
                (hours, r.tenant),
            )

    age(24)
    assert tick() == 0 and len(inspect()) == 1
    # An empty check consumes the interval even if new evidence becomes eligible.
    with psycopg.connect(r.dsn) as db:
        db.execute(
            "DELETE FROM insight_support WHERE tenant_id=%s AND user_id='scope' "
            "AND insight_id=%s AND memory_id=(SELECT min(memory_id) FROM insight_support "
            "WHERE tenant_id=%s AND user_id='scope' AND insight_id=%s)",
            (r.tenant, target, r.tenant, target),
        )
    assert tick() == 0
    age(23)
    assert tick() == 0
    age(24)
    assert tick() == 1 and len(inspect()) == 2
    work(r, cfg)
    assert calls == ["high", "high"] and tick() == 0


async def test_daily_check_rollback_and_queue_pressure(batch_runtime, monkeypatch, capsys):
    from psycopg_pool import ConnectionPool

    from oam.config import DailyInsightReview
    from oam.db.queue_admission import QueueAdmissionFull
    from oam.workers import l2_review

    r = batch_runtime
    cfg = configured(r)
    await publish(r, cfg)
    rule = DailyInsightReview(tenant_id=r.tenant, user_id="scope", token_budget=100000)
    cfg = cfg.model_copy(
        update={"worker": cfg.worker.model_copy(update={"daily_insight_reviews": (rule,)})}
    )

    def fail(*args):
        raise RuntimeError("private data")

    def full(*args):
        raise QueueAdmissionFull()

    with ConnectionPool(r.content, min_size=1, max_size=1) as pool:
        capsys.readouterr()
        with monkeypatch.context() as m:
            m.setattr(l2_review, "_enqueue", fail)
            assert l2_review.run_daily_review_tick(cfg, pool) == 0
        assert "private data" not in capsys.readouterr().err
        with monkeypatch.context() as m:
            m.setattr(l2_review, "require_queue_capacity", full)
            assert l2_review.run_daily_review_tick(cfg, pool) == 0
            assert json.loads(capsys.readouterr().out)["queue_full"] is True
        assert l2_review.run_daily_review_tick(cfg, pool) == 0
    assert not capsys.readouterr().out


async def test_review_log_follows_retry_without_losing_root_budget(batch_runtime, monkeypatch):
    from oam.indexing.extraction import ExtractionError
    from oam.workers.l2_review import review_log

    r = batch_runtime
    cfg = configured(r)
    target = await publish(r, cfg)
    root = request(r, cfg, target, budget=500000)
    monkeypatch.setattr(r.models, "generate", lambda *a, **kw: response([]))
    for _ in range(cfg.retry.max_attempts):
        with psycopg.connect(r.dsn) as db:
            db.execute(
                "UPDATE work_units SET available_at=clock_timestamp() "
                "WHERE tenant_id=%s AND operation_id=%s",
                (r.tenant, root),
            )
        with pytest.raises(ExtractionError):
            work(r, cfg)
    failed = review_log(r.dsn, cfg, r.tenant, "scope")
    retried = await r.client.post(
        f"/v1/users/scope/operations/{root}/retry", headers={"Idempotency-Key": "retry-review"}
    )
    assert retried.status_code == 201, retried.text
    child = retried.json()["operation_id"]
    monkeypatch.setattr(r.models, "generate", lambda *a, **kw: response())
    work(r, cfg)
    assert (await decision(r, child, target))["status"] == "keep"
    for key in (None, root, child):
        log = review_log(r.dsn, cfg, r.tenant, "scope", operation_id=key)
        assert log["status"] == "succeeded"
        assert log["operation_id"] == child and log["root_operation_id"] == root
        assert log["usage"]["total_tokens"] == 500 and log["reserved"] > failed["reserved"]
        assert log["counts"] == {"keep": 1}


@pytest.mark.parametrize(
    ("soft", "failure"),
    [(100, None), (80, None), (150, "invalid"), (90, "invalid"), (150, "reconcile")],
)
async def test_daily_soft_budget_stops_after_current_review_and_resumes_next_day(
    batch_runtime, monkeypatch, soft, failure
):
    from psycopg_pool import ConnectionPool

    from oam.config import DailyInsightReview
    from oam.indexing.extraction import ExtractionError
    from oam.workers.l2_review import review_log, run_daily_review_tick

    r = batch_runtime
    cfg = configured(r)
    await publish(r, cfg)
    await ready_source(
        r,
        "second",
        ["Research Atlas owned by Mei conducts studies.", "Research Atlas requires lab approval."],
        config=cfg,
    )

    def ready():
        with psycopg.connect(r.dsn) as db:
            db.execute(
                "UPDATE work_units SET available_at=clock_timestamp() "
                "WHERE tenant_id=%s AND status='queued'",
                (r.tenant,),
            )

    ready()
    work(r, cfg)
    rule = DailyInsightReview(
        tenant_id=r.tenant, user_id="scope", token_budget=100000, soft_token_budget=soft
    )
    cfg = cfg.model_copy(
        update={"worker": cfg.worker.model_copy(update={"daily_insight_reviews": (rule,)})}
    )
    calls = []

    def review(role, **opts):
        calls.append(role)
        return response([] if failure and len(calls) == 1 else None)

    monkeypatch.setattr(r.models, "generate", review)
    with ConnectionPool(r.content, min_size=1, max_size=1) as pool:
        assert run_daily_review_tick(cfg, pool) == 1
        if failure:
            with pytest.raises(ExtractionError):
                work(r, cfg)
            if failure == "reconcile":
                # Reproduce an ambiguous paid attempt without a validated response.
                with psycopg.connect(r.dsn) as db:
                    op = review_log(r.dsn, cfg, r.tenant, "scope")["operation_id"]
                    unit, attempt, owner, fence = db.execute(
                        "UPDATE attempts a SET disposition='unknown_external_outcome',"
                        "usage=NULL,response_ref=NULL FROM work_units w "
                        "WHERE (a.tenant_id,a.user_id,a.work_unit_id)="
                        "(w.tenant_id,w.user_id,w.work_unit_id) AND w.operation_id=%s "
                        "RETURNING a.work_unit_id,a.attempt_id,a.owner_id,a.fence",
                        (op,),
                    ).fetchone()
                reconciled = await r.client.post(
                    f"/v1/users/scope/operations/{op}/reconcile-attempt",
                    json=dict(
                        work_unit_id=unit,
                        attempt_id=attempt,
                        owner_id=owner,
                        fence=fence,
                        response_ref="confirmed",
                        disposition="succeeded",
                        usage=response().usage.model_dump(mode="json"),
                    ),
                )
                assert reconciled.status_code == 200, reconciled.text
            ready()
        work(r, cfg)
        log = review_log(r.dsn, cfg, r.tenant, "scope")
        assert log["soft_token_budget"] == soft
        assert log["counts"] == {"keep": 1, "defer": 1} and log["deferrals"] == {"soft_budget": 1}
        assert len(calls) == 1 + int(bool(failure))
        assert log["usage"]["total_tokens"] == len(calls) * 100
        first, second = log["reviews"]
        assert first["usage"]["total_tokens"] == len(calls) * 100
        assert first["usage"]["reasoning_tokens"] == len(calls) * 22
        assert first["elapsed_ms"] > 0 and second["usage"]["total_tokens"] == 0
        assert run_daily_review_tick(cfg, pool) == 0
        with psycopg.connect(r.dsn) as db:
            db.execute(
                "UPDATE users SET last_insight_review_check_at=clock_timestamp() "
                "- interval '24 hours' WHERE tenant_id=%s AND user_id='scope'",
                (r.tenant,),
            )
        assert run_daily_review_tick(cfg, pool) == 1
        work(r, cfg)
        latest = review_log(r.dsn, cfg, r.tenant, "scope")
        assert latest["counts"] == {"keep": 1}
        assert latest["reviews"][0]["insight_id"] == second["insight_id"]


@pytest.mark.parametrize("kind", ["insights", "memories", "evidence"])
async def test_cleanup_scrubs_review_payload_without_erasing_usage(
    batch_runtime, monkeypatch, kind
):
    r = batch_runtime
    cfg = configured(r)
    target = await publish(r, cfg)
    op = request(r, cfg, target)
    monkeypatch.setattr(r.models, "generate", lambda *a, **kw: response())
    work(r, cfg)
    assert (await decision(r, op, target))["status"] == "keep"
    with psycopg.connect(r.dsn) as db:
        memory, source = db.execute(
            "SELECT memory_id,source_id FROM support JOIN evidence "
            "USING(tenant_id,user_id,evidence_id) WHERE tenant_id=%s AND user_id='scope' LIMIT 1",
            (r.tenant,),
        ).fetchone()
    value = {"insights": target, "memories": memory, "evidence": source}[kind]
    removed = await r.client.delete(f"/v1/users/scope/{kind}/{value}")
    assert removed.status_code == 202, removed.text
    work(r, cfg)
    with psycopg.connect(r.dsn) as db:
        payload, usage = db.execute(
            "SELECT output,usage FROM l2_batch_groups WHERE tenant_id=%s "
            "AND user_id='scope' AND batch_id=%s AND stage_key='insight'",
            (r.tenant, op),
        ).fetchone()
        assert usage["total_tokens"] == 100
        assert "manual approval" not in json.dumps(payload)
        assert not db.execute(
            "SELECT 1 FROM l2_batch_groups WHERE tenant_id=%s "
            "AND user_id='scope' AND (inputs::text LIKE '%%manual approval%%' OR "
            "output::text LIKE '%%manual approval%%')",
            (r.tenant,),
        ).fetchall()


async def test_cleanup_during_draft_review_stops_before_embedding(batch_runtime, monkeypatch):
    from oam.governance.cleanup import _remove_projection_checkpoints
    from oam.indexing.store import StaleConsolidationInputs

    r = batch_runtime
    cfg = configured(r, insight_review=True)
    generate, embed = r.models.generate, r.models.embed
    withdrawn = []
    late_embeddings = []

    def withdraw(role, **opts):
        payload = json.loads(opts["user"])
        if "drafts" not in payload:
            return generate(role, **opts)
        withdrawn.append(payload["facts"][0]["id"])
        with psycopg.connect(r.dsn) as db:
            db.execute("UPDATE evidence SET status='excluded' WHERE tenant_id=%s", (r.tenant,))
            _remove_projection_checkpoints(db, (r.tenant, "scope"), {}, source_memories=withdrawn)
        return response()

    def embedding(texts, **kwargs):
        if withdrawn:
            late_embeddings.extend(texts)
        return embed(texts, **kwargs)

    monkeypatch.setattr(r.models, "generate", withdraw)
    monkeypatch.setattr(r.models, "embed", embedding)
    with pytest.raises(StaleConsolidationInputs):
        await publish(r, cfg)
    assert withdrawn and not late_embeddings
    with psycopg.connect(r.dsn) as db:
        assert db.execute(
            "SELECT invalidated,output,usage->>'total_tokens' FROM l2_batch_groups "
            "WHERE tenant_id=%s AND stage_key='insight_review'",
            (r.tenant,),
        ).fetchone() == (True, {}, "100")
