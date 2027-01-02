"""Manual or daily review of current Insights without a source or pending L1 work."""

from __future__ import annotations

import json
import os
import time

from psycopg.types.json import Jsonb

from oam.indexing.budget import _request_upper_tokens
from oam.indexing.consolidation import INSIGHT_TARGET_SQL, _prepared_actions, _publish_group, _rows
from oam.indexing.extraction import (
    ConsolidationResult,
    ExtractionError,
    InsightAction,
    _generate_json,
)
from oam.indexing.insight_review import (
    SYSTEM,
    ReviewDeferred,
    _review_input,
    apply_review,
    evidence_key,
    record_reviews,
)
from oam.indexing.store import StaleConsolidationInputs, input_digest
from oam.models.bindings import resolve_model_binding
from oam.models.runtime import UNDISPATCHED_USAGE
from oam.workers.l2_review import review_covered, review_usage


def _current(store, conn, target):
    rows = _rows(
        conn,
        INSIGHT_TARGET_SQL + "WHERE u.kind='insight' AND u.generation_id=%s AND u.insight_id=%s "
        "AND u.insight_revision=%s",
        (store.generation_id, target["id"], target["revision"]),
    )
    if (
        not rows
        or evidence_key(conn, store.generation_id, [s["id"] for s in rows[0]["supports"]])
        != target["evidence"]
    ):
        raise StaleConsolidationInputs("review target or evidence changed")
    return rows[0]


def _reserve(store, conn, target, amount):
    _current(store, conn, target)
    row = conn.execute(
        "UPDATE operations SET stage_state=jsonb_set(stage_state,'{review_reserved}',"
        "to_jsonb(COALESCE((stage_state->>'review_reserved')::bigint,0)+%s::bigint)) "
        "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s "
        "AND COALESCE((stage_state->>'review_reserved')::bigint,0)+%s<=%s RETURNING 1",
        (amount, *store.key, store.batch_id, amount, store.retrospective["budget"]),
    ).fetchone()
    if not row:
        raise ReviewDeferred("budget", required_budget=amount)


def _reuse_completed_decision(store, conn, inputs):
    """An embedding or publication failure may have left a validated, unpaid-on-replay edit."""
    conn.execute(
        "INSERT INTO l2_batch_groups(tenant_id,user_id,batch_id,stage_key,input_digest,"
        "inputs,output,usage,work_unit_id,attempt_id) "
        "SELECT g.tenant_id,g.user_id,%s,'insight',%s,%s,g.output,%s,%s,%s "
        "FROM l2_batch_groups g JOIN work_units w USING(tenant_id,user_id,work_unit_id) "
        "JOIN operations o ON (o.tenant_id,o.user_id,o.operation_id)="
        "(g.tenant_id,g.user_id,g.batch_id) "
        "WHERE g.tenant_id=%s AND g.user_id=%s AND w.generation_id=%s "
        "AND g.batch_id<>%s AND g.stage_key='insight' AND g.output IS NOT NULL "
        "AND NOT g.invalidated AND o.stage_state ? 'retrospective' "
        "AND g.inputs->'target'=%s AND g.inputs->>'request_digest'=%s "
        "ORDER BY g.created_at LIMIT 1 ON CONFLICT DO NOTHING",
        (
            store.batch_id,
            input_digest(inputs),
            Jsonb(inputs),
            Jsonb(UNDISPATCHED_USAGE.model_dump()),
            store.claim.work_unit_id,
            store.claim.attempt_id,
            *store.key,
            store.generation_id,
            store.batch_id,
            Jsonb(inputs["target"]),
            inputs["request_digest"],
        ),
    )


def _review_one(store, models, config, target, review_started):
    plan = store.retrospective
    with store.transaction() as conn:
        store.guard(conn)
        original = _current(store, conn, target)
        if review_covered(conn, store.key, store.generation_id, target, plan):
            return {"status": "skip", "reason": "already_reviewed"}
    draft = InsightAction(
        action="UPDATE",
        target_id=target["id"],
        expected_revision=target["revision"],
        title=original["title"] or original["text"][:120],
        text=original["text"],
        retrieval_text=original["retrieval_text"],
        subtype=original["subtype"],
        seed_ids=(),
    )
    envelope, keys = _review_input(store, config, [original], [draft])
    if keys[0] != target["evidence"]:
        raise StaleConsolidationInputs("evidence changed before review")
    effort = plan["effort"]
    inputs = {
        "target": target,
        "effort": effort,
        "system": SYSTEM,
        "request_digest": input_digest(envelope).hex(),
    }
    output_limit = config.index.insight_max_output_tokens

    def before_dispatch(conn):
        binding = resolve_model_binding(
            config.models, "insights", getattr(models, "_environment", os.environ)
        )
        amount = _request_upper_tokens(
            binding,
            dict(
                system=SYSTEM,
                user=json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
                reasoning_effort=effort,
            ),
            output_limit,
        )
        _reserve(store, conn, target, amount)

    def produce():
        body, usage = _generate_json(
            models,
            "insights",
            SYSTEM,
            envelope,
            config,
            config.model.attempt_timeout_seconds,
            max_output_tokens=output_limit,
            effort=effort,
        )
        try:
            actions = apply_review((draft,), body, envelope)
        except ValueError as error:
            raise ExtractionError(
                "invalid retrospective review", usage=usage, retryable=True
            ) from error
        reason = body["decisions"][0].get("reason")
        return dict(
            action=actions[0].model_dump(mode="json"),
            reason=reason,
            usage=usage.model_dump(mode="json"),
        )

    with store.transaction() as conn:
        store.guard(conn)
        _reuse_completed_decision(store, conn, inputs)
    output = store.checkpoint("insight", inputs, produce, before_dispatch=before_dispatch)
    action = InsightAction.model_validate(output["action"])
    if action.action == "NO_INSIGHT":
        raise ReviewDeferred(output["reason"] or "insufficient_support")
    if action == draft:
        return {"status": "keep"}
    with store.transaction() as conn:
        store.guard(conn)
        _current(store, conn, target)
    started = time.monotonic()
    prepared = _prepared_actions(
        store, models, ConsolidationResult(actions=(action,), usage=output["usage"]), [original]
    )
    elapsed = round((time.monotonic() - started) * 1000, 2)
    with store.transaction() as conn:
        store.guard(conn)
        _current(store, conn, target)
        published = _publish_group(
            store,
            conn,
            facts=(),
            seeds=(),
            targets=[original],
            prepared=prepared,
            digest=input_digest(inputs),
        )
        if not published:
            raise ReviewDeferred("unsupported")
        remaining = [
            s["id"] for s in original["supports"] if s["id"] not in action.excluded_support_ids
        ]
        result = dict(
            status="correct",
            revision=published[0][1],
            evidence=evidence_key(conn, store.generation_id, remaining),
            removed=len(action.excluded_support_ids),
            embedding_ms=elapsed,
            elapsed_ms=round((time.monotonic() - review_started) * 1000, 2),
        )
        record_reviews(store, conn, {target["id"]: result})
    return result


def run_review(store, models):
    plan = store.retrospective
    config = store.config.model_copy(
        update={
            "extraction": store.config.extraction.model_copy(
                update={
                    "max_input_tokens": plan["max_input_tokens"],
                    "max_facts_per_group": plan["max_facts"],
                }
            )
        }
    )
    soft = plan.get("soft_token_budget")
    for index, target in enumerate(plan["targets"]):
        started = time.monotonic()
        with store.transaction() as conn:
            store.guard(conn)
            if conn.execute(
                "SELECT stage_state->'review_results' ? %s FROM operations "
                "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
                (target["id"], *store.key, store.batch_id),
            ).fetchone()[0]:
                continue
            if soft is not None:
                costs = review_usage(conn, store.key, store.batch_id)
                spent = sum(u.total_tokens or 0 for u in costs.values())
                # Finish the current Insight, including a retry after a charged failure.
                if target["id"] not in costs and spent >= soft:
                    deferred = {
                        t["id"]: dict(status="defer", reason="soft_budget", elapsed_ms=0)
                        for t in plan["targets"][index:]
                    }
                    record_reviews(store, conn, deferred)
                    break
        try:
            try:
                decision = _review_one(store, models, config, target, started)
            except ReviewDeferred as deferred:
                decision = deferred.detail
            if decision["status"] != "correct":
                decision["elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
                with store.transaction() as conn:
                    store.guard(conn)
                    _current(store, conn, target)
                    record_reviews(store, conn, {target["id"]: target | decision})
        except StaleConsolidationInputs:
            decision = dict(
                status="skip",
                reason="stale",
                elapsed_ms=round((time.monotonic() - started) * 1000, 2),
            )
            with store.transaction() as conn:
                store.guard(conn)
                record_reviews(store, conn, {target["id"]: target | decision})
        print(
            json.dumps(
                dict(
                    stage="retrospective_review",
                    operation_id=store.claim.operation_id,
                    insight_id=target["id"],
                    previous_revision=target["revision"],
                    daily=plan.get("daily", False),
                    effort=plan["effort"],
                    **decision,
                )
            ),
            flush=True,
        )
    store.finish()
