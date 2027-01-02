"""Evidence and decision checks for draft and published L2 Insights."""

from __future__ import annotations

import json
import time
from collections import defaultdict
from typing import Literal

from pydantic import StrictInt

from oam.db.eligibility import ELIGIBLE_SUPPORT, ELIGIBLE_UNITS
from oam.indexing.budget import BatchBudgetModels
from oam.indexing.extraction import (
    ConsolidationResult,
    ExtractionError,
    FrozenProjection,
    InsightAction,
    NonBlank,
    _generate_json,
    _insight_prompt,
    indexing_input_system,
    model_input_tokens,
)
from oam.indexing.store import StaleConsolidationInputs, input_digest

SYSTEM = _insight_prompt("insight-review-prompt.txt")


class ReviewDeferred(Exception):
    def __init__(self, reason, **detail):
        super().__init__(reason)
        self.detail = dict(status="defer", reason=reason, **detail)


class Removal(FrozenProjection):
    id: NonBlank
    quote: str
    reason: NonBlank


class Change(FrozenProjection):
    field: Literal["text", "title", "retrieval_text"]
    before: str
    after: str
    passage: StrictInt
    quote: str


class Keep(FrozenProjection):
    draft: StrictInt
    decision: Literal["keep"]


class Correction(FrozenProjection):
    draft: StrictInt
    decision: Literal["correct"]
    changes: tuple[Change, ...] = ()
    remove: tuple[Removal, ...] = ()


class Withhold(FrozenProjection):
    draft: StrictInt
    decision: Literal["withhold"]
    reason: Literal["uncertain", "insufficient_support"]


class Review(FrozenProjection):
    decisions: tuple[Keep | Correction | Withhold, ...]


def _changed_fields(draft, changes, linked):
    """Resolve all spans against the original. Earlier edits cannot create new matches."""
    spans = defaultdict(list)
    for change in changes:
        if not change.quote.strip() or change.quote not in linked.get(change.passage, ""):
            raise ValueError("unsupported review correction")
        original = getattr(draft, change.field) or ""
        start = original.find(change.before)
        if (
            not change.before.strip()
            or change.before == change.after
            or start < 0
            or original.find(change.before, start + 1) >= 0
        ):
            raise ValueError("expected a unique changed span")
        spans[change.field].append((start, start + len(change.before), change.after))

    changed = {}
    for field, edits in spans.items():
        original = getattr(draft, field)
        end = 0
        parts = []
        for start, stop, replacement in sorted(edits):
            if start < end:
                raise ValueError("overlapping review corrections")
            parts.extend((original[end:start], replacement))
            end = stop
        value = "".join(parts) + original[end:]
        if not value.strip() or value == original:
            raise ValueError("invalid corrected field")
        changed[field] = value
    return changed


def apply_review(actions, body, envelope):
    """Require a verdict per offered draft. Preserve unchallenged text and links."""
    pending = {d["draft"]: set(d["support_ids"]) for d in envelope["drafts"]}
    positions = {f["id"]: f["passage"] for f in envelope["facts"]}
    revised = list(actions)
    for edit in Review.model_validate(body).decisions:
        support = pending.pop(edit.draft, None)
        if support is None:
            raise ValueError("unknown or repeated draft")
        if isinstance(edit, Keep):
            continue
        draft = actions[edit.draft]
        if isinstance(edit, Withhold):
            revised[edit.draft] = draft.model_copy(update={"action": "NO_INSIGHT"})
            continue
        if not edit.changes and not edit.remove:
            raise ValueError("empty correction")
        linked = {
            positions[mid]: envelope["passages"][positions[mid]]
            for mid in support
            if mid in positions
        }
        changes = _changed_fields(draft, edit.changes, linked)
        removed = {r.id for r in edit.remove}
        if len(removed) != len(edit.remove) or not removed <= support:
            raise ValueError("invalid review support set")
        if any(
            r.id not in positions or not r.quote.strip() or r.quote not in linked[positions[r.id]]
            for r in edit.remove
        ):
            raise ValueError("unsupported review removal")
        if len(support - removed) < 2:
            revised[edit.draft] = draft.model_copy(update={"action": "NO_INSIGHT"})
            continue
        revised[edit.draft] = InsightAction.model_validate(
            draft.model_dump()
            | changes
            | {
                "excluded_support_ids": tuple(sorted(removed)),
                "support_ids": tuple(i for i in draft.support_ids if i not in removed),
            }
        )
    if pending:
        raise ValueError("missing review decision")
    return tuple(revised)


def _attribution_rows(connection, generation_id, ids, *, detail=False):
    """Eligible ordinary facts from the same original messages. No neighboring turns."""
    fields = ",u.content_text,u.locator->>'role',u.mentioned_at,sp.span->>'quote'" if detail else ""
    return connection.execute(
        f"WITH eligible AS NOT MATERIALIZED ({ELIGIBLE_UNITS}), "
        "messages AS MATERIALIZED (SELECT DISTINCT evidence_id FROM eligible "
        "WHERE generation_id=%s AND kind='fact' AND memory_id=ANY(%s)) "
        f"SELECT u.memory_id,u.evidence_id,sp.passage_id,sp.support_kind{fields} "
        "FROM eligible u JOIN messages USING(evidence_id) "
        "JOIN support sp ON (sp.tenant_id,sp.user_id,sp.memory_id,sp.evidence_id)="
        "(u.tenant_id,u.user_id,u.memory_id,u.evidence_id) "
        "WHERE u.kind='fact' AND u.generation_id=%s AND sp.support_kind='source' "
        "AND sp.span->>'support_only' IS NULL "
        "AND NOT EXISTS(SELECT 1 FROM support x WHERE (x.tenant_id,x.user_id,x.memory_id)="
        "(u.tenant_id,u.user_id,u.memory_id) AND x.support_kind<>'source') "
        "ORDER BY u.memory_id,sp.passage_id",
        (generation_id, list(ids), generation_id),
    ).fetchall()


def evidence_keys(connection, generation_id, support_sets):
    """Scoped immutable IDs. A linked fact and the same fact used for attribution differ."""
    ids = sorted({mid for group in support_sets.values() for mid in group})
    by_message = defaultdict(list)
    owners = {}
    for mid, eid, pid, kind, *_ in _attribution_rows(connection, generation_id, ids) if ids else ():
        by_message[eid].append((mid, pid, kind))
        owners[mid] = eid
    return {
        name: input_digest(
            {
                "linked": sorted(links),
                "messages": {
                    owners[mid]: by_message[owners[mid]] for mid in links if mid in owners
                },
            }
        ).hex()
        for name, links in support_sets.items()
    }


def evidence_key(connection, generation_id, support_ids):
    return evidence_keys(connection, generation_id, {0: support_ids})[0]


def record_reviews(store, connection, results):
    if results:
        from psycopg.types.json import Jsonb

        connection.execute(
            "UPDATE operations SET stage_state=jsonb_set(stage_state,'{review_results}',"
            "COALESCE(stage_state->'review_results','{}'::jsonb)||%s::jsonb) "
            "WHERE tenant_id=%s AND user_id=%s AND operation_id=ANY(%s)",
            (Jsonb(results), *store.key, [store.batch_id, store.claim.operation_id]),
        )


def _review_input(store, config, targets, actions):
    inherited = {t["id"]: {s["id"] for s in t["supports"]} for t in targets}
    drafts = []
    for index, action in enumerate(actions):
        if action.action not in ("CREATE", "UPDATE"):
            continue
        ids = sorted(set(action.support_ids) | inherited.get(action.target_id, set()))
        drafts.append(
            dict(
                draft=index,
                title=action.title,
                text=action.text,
                retrieval_text=action.retrieval_text,
                support_ids=ids,
            )
        )
    if not drafts:
        return None
    with store.transaction() as conn:
        store.guard(conn)
        keys = evidence_keys(
            conn, store.generation_id, {d["draft"]: d["support_ids"] for d in drafts}
        )
        # A synthesis that changes wording alone does not reopen a reviewed target.
        if not getattr(store, "retrospective", None):
            from oam.workers.l2_review import review_covered

            limits = {
                "max_facts": config.extraction.max_facts_per_group,
                "max_input_tokens": config.extraction.max_input_tokens,
                "budget": 0,
            }
            drafts = [
                d
                for d in drafts
                if not actions[d["draft"]].target_id
                or not review_covered(
                    conn,
                    store.key,
                    store.generation_id,
                    {"id": actions[d["draft"]].target_id, "evidence": keys[d["draft"]]},
                    limits,
                )
            ]
        if not drafts:
            return None
        ids = sorted({i for d in drafts for i in d["support_ids"]})
        rows = _attribution_rows(conn, store.generation_id, ids, detail=True)
        if len(rows) > config.extraction.max_facts_per_group:
            raise ReviewDeferred("too_large", required_facts=len(rows))
        if not set(ids) <= {row[0] for row in rows}:
            eligible = conn.execute(
                f"WITH eligible AS ({ELIGIBLE_UNITS}) SELECT memory_id FROM eligible "
                "WHERE kind='fact' AND generation_id=%s AND memory_id=ANY(%s)",
                (store.generation_id, ids),
            ).fetchall()
            if {r[0] for r in eligible} != set(ids):
                raise StaleConsolidationInputs("review support became ineligible")
            raise ReviewDeferred("unsupported")
        pids = sorted({row[2] for row in rows if row[0] in ids})
        originals = dict(
            conn.execute(
                f"WITH cited AS ({ELIGIBLE_SUPPORT}) "
                "SELECT DISTINCT p.passage_id,p.normalized_text FROM cited sp "
                "JOIN passages p USING(tenant_id,user_id,passage_id) "
                "WHERE sp.memory_id=ANY(%s) AND sp.generation_id=%s AND p.passage_id=ANY(%s) "
                "AND sp.support_kind='source' AND p.locator->>'has_attribution' IS NULL",
                (ids, store.generation_id, pids),
            ).fetchall()
        )
        if set(originals) != set(pids) or len(rows) != len({r[0] for r in rows}):
            raise ReviewDeferred("unsupported")
    messages = {}
    facts = []
    context = []
    positions = {pid: i for i, pid in enumerate(pids)}
    for mid, eid, pid, _, text, role, date, quote in rows:
        item = dict(
            text=text, role=role, source_message=messages.setdefault(eid, len(messages) + 1)
        )
        if date:
            item["mentioned_at"] = date.isoformat()
        if mid in ids:
            # A derived summary can repeat the draft's mistake. Prefer the actual anchor.
            if quote and quote.strip() and quote in originals[pid]:
                del item["text"]
                item["quote"] = quote
            facts.append(dict(item, id=mid, passage=positions[pid]))
        else:
            context.append(item)
    envelope = dict(
        passages=[originals[pid] for pid in pids],
        facts=facts,
        attribution_context=context,
        drafts=drafts,
    )
    system = indexing_input_system(
        config, "insights", SYSTEM, config.index.insight_max_output_tokens
    )
    size = model_input_tokens(system, envelope)
    if size > config.extraction.max_input_tokens:
        raise ReviewDeferred("too_large", required_facts=len(rows), required_input_tokens=size)
    return envelope, {d["draft"]: keys[d["draft"]] for d in drafts}


def record_draft_reviews(store, connection, checks, published, actions, targets):
    if not checks:
        return
    inherited = {t["id"]: {s["id"] for s in t["supports"]} for t in targets}
    outputs = [(i, a) for i, a in enumerate(actions) if a.action in ("CREATE", "UPDATE")]
    if len(outputs) != len(published):
        return
    records = {}
    for (i, a), (identifier, revision) in zip(outputs, published, strict=True):
        if i not in checks:
            continue
        links = inherited.get(a.target_id, set()) | set(a.support_ids) | set(a.excluded_support_ids)
        expected, status = checks[i]
        if evidence_key(connection, store.generation_id, links) != expected:
            raise StaleConsolidationInputs("reviewed evidence changed")
        key = evidence_key(connection, store.generation_id, links - set(a.excluded_support_ids))
        records[identifier] = dict(status=status, revision=revision, evidence=key)
    record_reviews(store, connection, records)


def review_group(store, models, config, inputs, result):
    started = time.monotonic()
    try:
        captured = _review_input(store, config, inputs["private_targets"], result.actions)
    except ReviewDeferred as deferred:
        print(
            json.dumps(
                {
                    "stage": "insight_review_skipped",
                    "batch_id": store.batch_id,
                    "operation_id": store.claim.operation_id,
                    **deferred.detail,
                }
            ),
            flush=True,
        )
        return result, {}
    if not captured:
        return result, {}
    envelope, checks = captured
    effort = config.index.insight_review_effort
    # Rehydrate current passages on replay. Keep only their digest in the checkpoint.
    checkpoint = {
        "parent": input_digest(inputs).hex(),
        "system": SYSTEM,
        "effort": effort,
        "request_digest": input_digest(envelope).hex(),
        "envelope": inputs["envelope"],
        "private_facts": inputs["private_facts"],
    }

    def produce():
        body, usage = _generate_json(
            BatchBudgetModels(store, models, checkpoint, stage="insight_review"),
            "insights",
            SYSTEM,
            envelope,
            config,
            config.model.attempt_timeout_seconds,
            max_output_tokens=config.index.insight_max_output_tokens,
            effort=effort,
        )
        try:
            actions = apply_review(result.actions, body, envelope)
        except ValueError as error:
            raise ExtractionError("invalid Insight review", usage=usage, retryable=True) from error
        return ConsolidationResult(actions=actions, usage=usage)

    reviewed = ConsolidationResult.model_validate(
        store.checkpoint("insight_review", checkpoint, produce)
    )
    print(
        json.dumps(
            dict(
                stage="insight_review",
                batch_id=store.batch_id,
                operation_id=store.claim.operation_id,
                effort=effort,
                drafts=len(envelope["drafts"]),
                corrected=sum(
                    a != b and b.action != "NO_INSIGHT"
                    for a, b in zip(result.actions, reviewed.actions, strict=True)
                ),
                withheld=sum(
                    a != b and b.action == "NO_INSIGHT"
                    for a, b in zip(result.actions, reviewed.actions, strict=True)
                ),
                removed=sum(len(a.excluded_support_ids) for a in reviewed.actions),
                elapsed_ms=round((time.monotonic() - started) * 1000, 2),
                usage=reviewed.usage.model_dump(mode="json"),
            )
        ),
        flush=True,
    )
    decisions = {
        i: (key, "correct" if result.actions[i] != reviewed.actions[i] else "keep")
        for i, key in checks.items()
    }
    return result.model_copy(update={"actions": reviewed.actions}), decisions
