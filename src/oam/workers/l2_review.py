"""Manual and scheduled admission for review of previously published Insights."""

from __future__ import annotations

import json
import os
import secrets
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from oam.auth.credentials import AuthorizedUser
from oam.config import ConfigurationError, OAMConfig, load_config
from oam.db.context import bind_user
from oam.db.eligibility import ELIGIBLE_UNITS
from oam.db.pools import worker_content_transaction
from oam.db.queue_admission import QueueAdmissionFull, require_queue_capacity
from oam.indexing.store import input_digest, stable_id
from oam.profiles.citations import citation_counts
from oam.workers.l2_hold import _DATABASE_TIMEOUT_SECONDS, _require_unfiltered_operator


def _blocks(result, prior, plan):
    if result["status"] != "defer":
        return result["status"] in {"keep", "correct"}
    if result["reason"] == "soft_budget":
        return False
    if result["reason"] == "budget":
        # A previous pass may have spent part of its budget on earlier candidates.
        required = result.get("required_budget")
        return (
            plan["budget"] < required if required is not None else plan["budget"] <= prior["budget"]
        )
    if result["reason"] == "too_large":
        if "required_facts" in result:
            return plan["max_facts"] < result["required_facts"] or plan[
                "max_input_tokens"
            ] < result.get("required_input_tokens", 0)
        return all(plan[k] <= prior[k] for k in ("max_facts", "max_input_tokens"))
    return True


def _covered(connection, key, generation_id, ids, plan):
    # Retries point back to the root. Its marks include both draft and retrospective reviews.
    rows = connection.execute(
        "SELECT r.key,r.value,(o.stage_state->'retrospective')-'targets' "
        "FROM operations o JOIN work_units w USING(tenant_id,user_id,operation_id) "
        "CROSS JOIN LATERAL jsonb_each(o.stage_state->'review_results') r "
        "WHERE o.tenant_id=%s AND o.user_id=%s AND w.generation_id=%s "
        "AND o.kind='consolidate' AND o.retry_of_operation_id IS NULL "
        "AND w.stage='consolidate_batch' AND o.stage_state->'review_results' ?| %s::text[]",
        (*key, generation_id, ids),
    ).fetchall()
    return {
        (identifier, result["evidence"])
        for identifier, result, prior in rows
        if result.get("evidence") and _blocks(result, prior, plan)
    }


def review_covered(connection, key, generation_id, target, plan) -> bool:
    """Recheck the exact evidence before dispatch, regardless of a wording-only revision."""
    return (target["id"], target["evidence"]) in _covered(
        connection, key, generation_id, [target["id"]], plan
    )


def _targets(connection, authority, generation_id, plan, insight_id, limit):
    from oam.indexing.insight_review import evidence_keys

    key = (authority.tenant_id, authority.user_id)
    rows = connection.execute(
        f"WITH eligible AS ({ELIGIBLE_UNITS}), active AS ("
        "SELECT target->>'id' AS id FROM operations o JOIN work_units w "
        "USING(tenant_id,user_id,operation_id) CROSS JOIN LATERAL "
        "jsonb_array_elements(o.stage_state->'retrospective'->'targets') target "
        "WHERE o.tenant_id=%s AND o.user_id=%s AND w.generation_id=%s "
        "AND w.stage='consolidate_batch' AND w.status IN ('queued','running','retry_wait') "
        "AND o.status IN ('accepted','running')) "
        "SELECT u.unit_id,u.insight_id,u.insight_revision,u.created_at,"
        "array_agg(sp.memory_id ORDER BY sp.memory_id) FROM eligible u "
        "JOIN insight_support sp USING(tenant_id,user_id,insight_id,insight_revision) "
        "WHERE u.kind='insight' AND u.generation_id=%s "
        "AND (%s::text IS NULL OR u.insight_id=%s) "
        "AND NOT EXISTS (SELECT 1 FROM active WHERE id=u.insight_id) "
        "GROUP BY u.unit_id,u.insight_id,u.insight_revision,u.created_at",
        (*key, generation_id, generation_id, insight_id, insight_id),
    ).fetchall()
    if not rows:
        return []
    support_sets = {r[1]: r[4] for r in rows}
    evidence = evidence_keys(connection, generation_id, support_sets)
    covered = _covered(connection, key, generation_id, list(support_sets), plan)
    candidates = [r for r in rows if (r[1], evidence[r[1]]) not in covered]
    if len(candidates) > 1:
        counts = citation_counts(connection, authority, generation_id)
        candidates.sort(key=lambda r: (-counts.get(r[0], 0), -r[2], r[3], r[1]))
    return [{"id": r[1], "revision": r[2], "evidence": evidence[r[1]]} for r in candidates[:limit]]


def _enqueue(connection, key, generation_id, plan, attempts):
    operation_id = "op_l2_review_" + secrets.token_hex(12)
    state = {"l2_batch_id": operation_id, "retrospective": plan}
    connection.execute(
        "INSERT INTO operations(tenant_id,user_id,operation_id,principal_id,kind,"
        "schema_version,status,plan_sealed,stage_state) "
        "VALUES (%s,%s,%s,%s,'consolidate',1,'accepted',true,%s)",
        (*key, operation_id, f"user:{key[1]}", Jsonb(state)),
    )
    connection.execute(
        "INSERT INTO work_units(tenant_id,user_id,work_unit_id,operation_id,stage,"
        "input_digest,generation_id,status,attempts_remaining,l2_priority_at) "
        "VALUES(%s,%s,%s,%s,'consolidate_batch',%s,%s,'queued',%s,clock_timestamp())",
        (
            *key,
            stable_id("work_l2_batch", operation_id),
            operation_id,
            input_digest(plan),
            generation_id,
            attempts,
        ),
    )
    return operation_id


def queue_review(
    dsn: str,
    config: OAMConfig,
    tenant_id: str,
    user_id: str,
    *,
    insight_id: str | None = None,
    limit: int | None = None,
    token_budget: int,
) -> dict[str, Any]:
    if not tenant_id.strip() or not user_id.strip():
        raise ValueError("tenant and user IDs must be nonempty")
    if (insight_id is None) == (limit is None):
        raise ValueError("provide one Insight ID or limit")
    if insight_id is not None and not insight_id.strip():
        raise ValueError("Insight ID must be nonempty")
    if token_budget <= 0 or (limit is not None and limit <= 0):
        raise ValueError("limit and token budget must be positive")
    if not config.index.insights_enabled:
        raise ValueError("enable L2 indexing in the selected configuration first")
    started = time.monotonic()
    key = (tenant_id, user_id)
    authority = AuthorizedUser("operator", tenant_id, "operator", user_id, frozenset())
    with psycopg.connect(dsn, connect_timeout=_DATABASE_TIMEOUT_SECONDS) as connection:
        _require_unfiltered_operator(connection)
        connection.execute("SELECT set_config('statement_timeout',%s,true)", ("5s",))
        bind_user(connection.cursor(), authority)
        user = connection.execute(
            "SELECT state,index_generation_id FROM users WHERE tenant_id=%s AND user_id=%s "
            "FOR UPDATE",
            key,
        ).fetchone()
        if user is None or user[0] != "active":
            raise ValueError("active user not found")
        return _admit_review(
            connection, config, authority, user[1], insight_id, limit, token_budget, started
        )


def _admit_review(
    connection,
    config,
    authority,
    generation_id,
    insight_id,
    limit,
    token_budget,
    started,
    *,
    soft_token_budget=None,
):
    tenant_id, user_id = key = (authority.tenant_id, authority.user_id)
    plan: dict[str, Any] = {
        "budget": token_budget,
        "effort": config.index.insight_review_effort,
        "max_facts": config.index.insight_review_max_facts,
        "max_input_tokens": config.index.insight_review_max_input_tokens,
    }
    operation_id = None
    queue_full = False
    if soft_token_budget is not None:
        plan.update(daily=True, soft_token_budget=soft_token_budget)
    plan["targets"] = (
        _targets(connection, authority, generation_id, plan, insight_id, limit)
        if generation_id
        else []
    )
    if plan["targets"]:
        config.require_review_budget_support()
        try:
            require_queue_capacity(
                connection.cursor(), authority, config.queue.max_pending_per_user
            )
        except QueueAdmissionFull:
            queue_full = True
        else:
            operation_id = _enqueue(connection, key, generation_id, plan, config.retry.max_attempts)
    return {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "generation_id": generation_id,
        "operation_id": operation_id,
        "selected_count": len(plan["targets"]) if operation_id else 0,
        "queue_full": queue_full,
        "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
    }


def _daily_check(config, pool, rule):
    started = time.monotonic()
    key = (rule.tenant_id, rule.user_id)
    authority = AuthorizedUser(
        "worker",
        rule.tenant_id,
        f"user:{rule.user_id}",
        rule.user_id,
        frozenset({"memory:read", "memory:append"}),
    )
    with worker_content_transaction(pool) as conn:
        bind_user(conn.cursor(), authority)
        conn.execute("SELECT set_config('statement_timeout','5s',true)")
        # The scoped reader function checks the active tenant, principal and read grant.
        # Rechecking the due predicate under the user row lock serializes replicas.
        user = conn.execute(
            "UPDATE users SET last_insight_review_check_at=clock_timestamp() "
            "WHERE tenant_id=%s AND user_id=%s AND state='active' "
            "AND (last_insight_review_check_at IS NULL OR "
            "last_insight_review_check_at<=statement_timestamp()-interval '24 hours') "
            "AND oam_pdf_reader_is_active(tenant_id,user_id,%s) "
            "AND oam_authorize_user(tenant_id,%s,user_id,'memory:append') "
            "RETURNING index_generation_id",
            (*key, authority.principal_id, authority.principal_id),
        ).fetchone()
        if not user:
            return None
        return _admit_review(
            conn,
            config,
            authority,
            user[0],
            None,
            None,
            rule.token_budget,
            started,
            soft_token_budget=rule.soft_token_budget,
        )


def run_daily_review_tick(config, pool, *, stop_event=None):
    admitted = 0
    for rule in config.worker.daily_insight_reviews:
        if stop_event is not None and stop_event.is_set():
            break
        try:
            receipt = _daily_check(config, pool, rule)
        except Exception as error:
            print(
                json.dumps(
                    dict(
                        stage="daily_insight_review",
                        tenant_id=rule.tenant_id,
                        user_id=rule.user_id,
                        error=type(error).__name__,
                    )
                ),
                file=sys.stderr,
                flush=True,
            )
            continue
        if receipt:
            admitted += int(receipt["operation_id"] is not None)
            print(json.dumps(dict(stage="daily_insight_review", **receipt)), flush=True)
    return admitted


def review_usage(conn, key, batch_id):
    """Per-target generation usage across automatic attempts and explicit retry children."""
    from oam.indexing.batch import _attempt_usage
    from oam.indexing.extraction import _sum_extraction_usage

    rows = conn.execute(
        "WITH groups AS (SELECT inputs->'target'->>'id' AS id,attempt_id,work_unit_id,"
        "'insight:'||encode(input_digest,'hex') AS ref,usage,output IS NOT NULL AS complete "
        "FROM l2_batch_groups WHERE tenant_id=%s AND user_id=%s "
        "AND batch_id=%s AND stage_key='insight') "
        "SELECT id,usage FROM groups WHERE complete UNION ALL "
        "SELECT g.id,a.usage FROM attempts a JOIN work_units w "
        "USING(tenant_id,user_id,work_unit_id) JOIN operations o "
        "USING(tenant_id,user_id,operation_id) JOIN groups g ON a.request_ref=g.ref "
        "WHERE o.tenant_id=%s AND o.user_id=%s AND o.stage_state->>'l2_batch_id'=%s "
        "AND (a.disposition IN ('failed','unknown_external_outcome') OR "
        "(a.disposition='succeeded' AND a.usage IS NOT NULL AND "
        "(NOT g.complete OR (a.work_unit_id,a.attempt_id)<>(g.work_unit_id,g.attempt_id))))",
        (*key, batch_id, *key, batch_id),
    ).fetchall()
    costs = defaultdict(list)
    for target, usage in rows:
        costs[target].append(_attempt_usage(usage))
    return {target: _sum_extraction_usage(items) for target, items in costs.items()}


def _correction(conn, key, identifier, previous, current):
    # Do not export checkpoint inputs. Read only surviving revisions of a still eligible
    # Insight, independently requiring every historical link to be an eligible fact.
    rows = conn.execute(
        f"WITH eligible AS MATERIALIZED ({ELIGIBLE_UNITS}) "
        "SELECT i.revision,i.synthesis_text,u.locator->>'title',u.locator->>'retrieval_text',"
        "array_agg(s.memory_id ORDER BY s.memory_id) "
        "FROM insights i JOIN search_units u ON (u.tenant_id,u.user_id,u.insight_id,"
        "u.insight_revision,u.generation_id)="
        "(i.tenant_id,i.user_id,i.insight_id,i.revision,i.generation_id) "
        "JOIN insight_support s ON (s.tenant_id,s.user_id,s.insight_id,s.insight_revision)="
        "(i.tenant_id,i.user_id,i.insight_id,i.revision) "
        "WHERE i.tenant_id=%s AND i.user_id=%s AND i.insight_id=%s AND i.revision IN (%s,%s) "
        "AND EXISTS (SELECT 1 FROM eligible e WHERE e.kind='insight' "
        "AND e.generation_id=i.generation_id AND e.insight_id=i.insight_id) "
        "AND i.generation_id=(SELECT index_generation_id FROM users WHERE "
        "(tenant_id,user_id)=(i.tenant_id,i.user_id)) "
        "GROUP BY i.revision,i.synthesis_text,u.locator,i.generation_id "
        "HAVING count(*)>=2 AND bool_and(s.support_revision=1 AND EXISTS "
        "(SELECT 1 FROM eligible f WHERE f.kind='fact' AND f.generation_id=i.generation_id "
        "AND f.memory_id=s.memory_id))",
        (*key, identifier, previous, current),
    ).fetchall()
    versions = {
        rev: dict(revision=rev, text=text, title=title, retrieval_text=label, support_ids=links)
        for rev, text, title, label, links in rows
    }
    before, after = versions.get(previous), versions.get(current)
    changes = {}
    if before and after:
        old, new = set(before["support_ids"]), set(after["support_ids"])
        changes = dict(removed_support_ids=sorted(old - new), added_support_ids=sorted(new - old))
    return dict(insight_id=identifier, before=before, after=after, **changes)


def review_log(dsn, config, tenant_id, user_id, *, operation_id=None):
    key = (tenant_id, user_id)
    with psycopg.connect(dsn, connect_timeout=_DATABASE_TIMEOUT_SECONDS) as conn:
        conn.read_only = True
        _require_unfiltered_operator(conn)
        bind_user(
            conn.cursor(), AuthorizedUser("operator", tenant_id, "operator", user_id, frozenset())
        )
        # A retry emits the child's ID. Its receipt holds cumulative usage, while the
        # root owns reservations and all decisions. Resolve both in one snapshot.
        row = conn.execute(
            "SELECT o.operation_id,o.created_at,o.status,o.stage_state,root.stage_state "
            "FROM operations o JOIN users u USING(tenant_id,user_id) "
            "JOIN tenants t USING(tenant_id) JOIN operations root ON "
            "(root.tenant_id,root.user_id,root.operation_id)="
            "(o.tenant_id,o.user_id,o.stage_state->>'l2_batch_id') "
            "WHERE o.tenant_id=%s AND o.user_id=%s AND u.state='active' AND t.state='active' "
            "AND o.kind='consolidate' AND root.stage_state?'retrospective' "
            "AND root.retry_of_operation_id IS NULL AND (%s::text IS NULL OR "
            "root.operation_id=(SELECT stage_state->>'l2_batch_id' FROM operations "
            "WHERE tenant_id=o.tenant_id AND user_id=o.user_id AND operation_id=%s)) "
            "ORDER BY o.created_at DESC LIMIT 1",
            (*key, operation_id, operation_id),
        ).fetchone()
        if not row:
            if operation_id is not None:
                raise ValueError("review operation not found")
            return dict(operation_id=None)
        from oam.models.runtime import UNDISPATCHED_USAGE

        identifier, created, status, latest, state = row
        root = state["l2_batch_id"]
        costs = review_usage(conn, key, root)
        usage = latest.get("usage")
        if status == "partial_failed" and latest.get("error") == "BatchLeaseExhausted":
            usage = {**(usage or {}), "coverage": "partial"}
        plan = state["retrospective"]
        results = state.get("review_results", {})
        targets = plan["targets"]
        corrections = []
        reviews = []
        for target in targets:
            result = results.get(target["id"], {})
            measured = costs.get(target["id"], UNDISPATCHED_USAGE)
            reviews.append(
                dict(
                    insight_id=target["id"],
                    previous_revision=target["revision"],
                    revision=result.get("revision"),
                    status=result.get("status", "pending"),
                    reason=result.get("reason"),
                    elapsed_ms=result.get("elapsed_ms"),
                    usage=measured.model_dump(mode="json"),
                )
            )
            if result.get("status") == "correct":
                corrections.append(
                    _correction(conn, key, target["id"], target["revision"], result["revision"])
                )
        return dict(
            tenant_id=tenant_id,
            user_id=user_id,
            operation_id=identifier,
            root_operation_id=root,
            created_at=created.isoformat(),
            status=status,
            daily=plan.get("daily", False),
            effort=plan["effort"],
            selected_count=len(targets),
            counts=Counter(r["status"] for r in results.values()),
            deferrals=Counter(r["reason"] for r in results.values() if r["status"] == "defer"),
            soft_token_budget=plan.get("soft_token_budget"),
            token_budget=plan["budget"],
            reserved=state.get("review_reserved", 0),
            usage=usage,
            reviews=reviews,
            corrections=corrections,
        )


def l2_review_from_environment(
    config_path: str | Path, tenant_id: str, user_id: str, *, read_log: bool = False, **options: Any
) -> int:
    try:
        config = load_config(config_path).config
        name = config.database.migration_dsn_env
        dsn = os.environ.get(name)
        if not dsn:
            raise ValueError(f"missing required environment variable {name}")
        action = review_log if read_log else queue_review
        print(json.dumps(action(dsn, config, tenant_id, user_id, **options), ensure_ascii=False))
        return 0
    except ConfigurationError:
        print(json.dumps({"error": "invalid OAM configuration"}), file=sys.stderr)
        return 2
    except ValueError as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 2
    except psycopg.Error:
        print(json.dumps({"error": "operator database action failed"}), file=sys.stderr)
        return 1
