"""Recorded recall traces under current source policy."""

from __future__ import annotations

import hashlib

from oam.auth.credentials import AuthorizedUser
from oam.db.context import bind_user
from oam.db.eligibility import ELIGIBLE_UNITS
from oam.db.entity_eligibility import ELIGIBLE_ENTITY_NAME_SUPPORT
from oam.retrieval.context import context_token_count, render_context, report_calendar
from oam.tokens import ESTIMATOR, estimate_units, estimated_tokens

CANDIDATE_PREVIEW_CHARS = 160


class TraceNotFound(LookupError):
    """No retained trace is available to this user."""


def recorded_alias_witnesses(result: dict) -> list[dict]:
    return [
        witness
        for item in result.get("items", ())
        for path in item.get("paths", ())
        for witness in path.get("alias_witnesses", ())
    ]


def recorded_path_nodes(result: dict) -> set[str]:
    return {
        node
        for item in result.get("items", ())
        for path in item.get("paths", ())
        for node in path.get("nodes", ())
    }


class TraceRepository:
    def __init__(self, *, content_retention_days: int | None = None):
        self.content_retention_days = content_retention_days

    def get(self, connection, authority: AuthorizedUser, trace_id: str) -> dict:
        if not authority.allows("debug:read"):
            raise PermissionError("debug:read is required")
        with connection.transaction():
            bind_user(connection.cursor(), authority)
            owner = connection.execute(
                "SELECT policy_epoch FROM users WHERE tenant_id=%s AND user_id=%s "
                "AND state='active'",
                (authority.tenant_id, authority.user_id),
            ).fetchone()
            if owner is None:
                raise TraceNotFound(trace_id)
            row = connection.execute(
                "SELECT decisions,content,created_at,generation_id,read_seq "
                "FROM traces WHERE tenant_id=%s AND user_id=%s AND trace_id=%s "
                "AND expires_at>clock_timestamp()",
                (authority.tenant_id, authority.user_id, trace_id),
            ).fetchone()
            if row is None:
                raise TraceNotFound(trace_id)
            decisions, result, created_at, generation_id, read_seq = row
            content_expired = (
                self.content_retention_days is not None
                and connection.execute(
                    "SELECT %s < clock_timestamp() - (%s * interval '1 day')",
                    (created_at, self.content_retention_days),
                ).fetchone()[0]
            )
            if content_expired:
                return {"trace_id": trace_id, "status": "artifacts_expired"}
            if not decisions or result is None:
                return {"trace_id": trace_id, "status": "policy_redacted"}
            candidate_ids = {
                item_id for ids in decisions.get("arms", {}).values() for item_id in ids
            }
            candidate_ids.update(decisions.get("resource_rerank_ids", ()))
            result_ids = {item["unit_id"] for item in result.get("items", [])}
            preview_ids = candidate_ids - result_ids if authority.allows("memory:read") else set()
            previews = {}
            candidate_ids.update(result_ids)
            candidate_ids.update(decisions.get("ranked_page_unit_ids", ()))
            candidate_ids.update(recorded_path_nodes(result))
            if candidate_ids:
                rows = connection.execute(
                    f"WITH eligible AS NOT MATERIALIZED ({ELIGIBLE_UNITS}) "
                    "SELECT unit_id,CASE WHEN unit_id=ANY(%s) THEN left(content_text,%s) END "
                    "FROM eligible WHERE unit_id=ANY(%s)",
                    (list(preview_ids), CANDIDATE_PREVIEW_CHARS, list(candidate_ids)),
                ).fetchall()
                if {item[0] for item in rows} != candidate_ids:
                    return {"trace_id": trace_id, "status": "policy_redacted"}
                previews = {unit: text for unit, text in rows if text is not None}
            witnesses = recorded_alias_witnesses(result)
            if witnesses:
                rows = connection.execute(
                    f"WITH bindings AS NOT MATERIALIZED ({ELIGIBLE_ENTITY_NAME_SUPPORT}) "
                    "SELECT jsonb_build_object('support_id',support_id,'name_id',name_id,"
                    "'entity_id',entity_id,'quote',quote,'citation',jsonb_build_object("
                    "'source_id',source_id,'source_version',source_version,"
                    "'span',locator||jsonb_build_object('quote',quote))) FROM bindings "
                    "WHERE support_id=ANY(%s) AND support_kind='alias'",
                    ([witness["support_id"] for witness in witnesses],),
                ).fetchall()
                current = {row[0]["support_id"]: row[0] for row in rows}
                if any(current.get(witness["support_id"]) != witness for witness in witnesses):
                    return {"trace_id": trace_id, "status": "policy_redacted"}
            final = connection.execute(
                "SELECT policy_epoch FROM users WHERE tenant_id=%s AND user_id=%s "
                "AND state='active' FOR SHARE",
                (authority.tenant_id, authority.user_id),
            ).fetchone()
            if final is None or final[0] != owner[0]:
                return {"trace_id": trace_id, "status": "policy_redacted"}
            return {
                "trace_id": trace_id,
                "status": "recorded",
                "read_seq": read_seq,
                "generation_id": generation_id,
                "decisions": decisions,
                **({"candidate_previews": previews} if previews else {}),
                "result": result,
            }

    def replay(self, connection, authority: AuthorizedUser, trace_id: str, mode: str) -> dict:
        recorded = self.get(connection, authority, trace_id)
        if recorded["status"] != "recorded":
            return recorded
        result = recorded["result"]
        if mode == "inspect_recorded":
            return {"trace_id": trace_id, "status": "exact", "result": result}
        if mode != "reassemble_recorded":
            raise ValueError("unsupported recorded replay mode")
        context = render_context(result["items"])
        if result["tokenizer"] == ESTIMATOR:
            tokens = estimated_tokens(estimate_units(context))
        elif result["tokenizer"] == "o200k_base":
            context, tokens = report_calendar(
                result["items"], context, context_token_count(context)
            )
        else:
            tokens = None
        exact = (
            context == result["context"]
            and tokens == result["context_tokens"]
            and result["tokenizer"] in {ESTIMATOR, "o200k_base"}
        )
        return {
            "trace_id": trace_id,
            "status": "exact" if exact else "divergent",
            "comparison": {
                "recorded_sha256": hashlib.sha256(result["context"].encode()).hexdigest(),
                "reassembled_sha256": hashlib.sha256(context.encode()).hexdigest(),
                "recorded_tokens": result["context_tokens"],
                "reassembled_tokens": tokens,
            },
            "result": result if exact else None,
        }

    def diff(self, connection, authority: AuthorizedUser, before: str, after: str) -> dict:
        earlier = self.get(connection, authority, before)
        later = self.get(connection, authority, after)
        if earlier["status"] != "recorded" or later["status"] != "recorded":
            return {"status": "policy_redacted", "before": before, "after": after}
        old_ids = {item["unit_id"] for item in earlier["result"]["items"]}
        new_ids = {item["unit_id"] for item in later["result"]["items"]}
        return {
            "status": "comparable",
            "before": before,
            "after": after,
            "added": sorted(new_ids - old_ids),
            "removed": sorted(old_ids - new_ids),
            "context_changed": earlier["result"]["context"] != later["result"]["context"],
        }
