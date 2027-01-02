"""Clean one already excluded source under its durable work claim."""

from __future__ import annotations

import hashlib
import sys
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from oam.auth.credentials import AuthorizedUser
from oam.db.context import bind_user
from oam.db.entity_eligibility import (
    ELIGIBLE_ENTITY_MEMBERSHIPS,
    ELIGIBLE_ENTITY_NAME_SUPPORT,
)
from oam.db.pools import worker_content_transaction
from oam.debug.traces import recorded_alias_witnesses, recorded_path_nodes
from oam.indexing.store import input_digest
from oam.profiles.delta import prune_profile_baseline
from oam.profiles.document import build_profile_document
from oam.profiles.inputs import ProfileInputs, load_profile_inputs
from oam.workers.claims import ClaimedWork


def sanitize_closed_profile(
    snapshot: dict[str, Any], inputs: ProfileInputs
) -> dict[str, Any] | None:
    """Retain only independently eligible cited claims from a withdrawn snapshot."""
    if snapshot.get("instruction") is not None or inputs.exact_fields:
        return None
    previous = snapshot.get("input_manifest")
    if not isinstance(previous, dict) or not isinstance(previous.get("units"), dict):
        return None
    if not isinstance(previous.get("examined"), list) or not isinstance(
        previous.get("recipe"), str
    ):
        return None
    current = inputs.manifest
    if not isinstance(current.get("units"), dict):
        return None
    try:
        original_bytes = len(snapshot["content"].encode("utf-8"))
        empty_document = build_profile_document(
            None, [], (), instruction=None, max_content_bytes=sys.maxsize
        )
        document, _ = prune_profile_baseline(
            snapshot,
            current,
            inputs.stored_support_inputs,
            max_content_bytes=max(original_bytes, len(empty_document["content"].encode("utf-8"))),
        )
        if document["support_ids"] and len(document["content"].encode("utf-8")) > original_bytes:
            return None
        unchanged = {
            key for key, digest in current["units"].items() if previous["units"].get(key) == digest
        }
        examined = set(previous["examined"]) & unchanged
        pending = (set(previous.get("pending", ())) & set(current["units"])) | (
            set(current["units"]) - unchanged
        )
        manifest = {
            **current,
            "recipe": previous["recipe"],
            "examined": sorted(examined),
            "pending": sorted(pending - examined),
        }
        return {
            "content": document["content"],
            "support_ids": document["support_ids"],
            "references": document["references"],
            "input_manifest": manifest,
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def _scrub_removed_profile_copies(connection, authority, removed_ids) -> None:
    key = (authority.tenant_id, authority.user_id)
    with connection.cursor(row_factory=dict_row) as cursor:
        bind_user(cursor, authority)
        cursor.execute(
            'SELECT profile_revision,content,instruction,support_ids,"references",'
            "generation_id,input_manifest,visible_to FROM profiles "
            "WHERE tenant_id=%s AND user_id=%s AND profile_id='user' "
            "ORDER BY profile_revision DESC LIMIT 1 FOR UPDATE",
            key,
        )
        snapshot = cursor.fetchone()
    sanitized = None
    if snapshot is not None and snapshot["visible_to"] is not None:
        try:
            inputs = load_profile_inputs(
                connection,
                authority,
                snapshot["generation_id"],
                insights_enabled=True,
                stored_support_ids=set(snapshot["support_ids"]),
                selected_unit_ids=[],
                include_manifest=True,
            )
            sanitized = sanitize_closed_profile(snapshot, inputs)
        except (ValueError, PermissionError):
            pass
    connection.execute(
        "UPDATE profiles SET input_manifest=NULL WHERE tenant_id=%s AND user_id=%s "
        "AND visible_to IS NOT NULL",
        key,
    )
    connection.execute(
        "UPDATE profiles SET content=NULL,sections='{}'::jsonb,support_ids='[]'::jsonb,"
        "\"references\"='[]'::jsonb,input_manifest=NULL WHERE tenant_id=%s AND user_id=%s "
        'AND visible_to IS NOT NULL AND (support_ids ?| %s OR "references" ?| %s)',
        (*key, removed_ids, removed_ids),
    )
    if sanitized is not None:
        connection.execute(
            "UPDATE profiles SET sections='{}'::jsonb,content=%s,support_ids=%s,"
            '"references"=%s,input_manifest=%s '
            "WHERE tenant_id=%s AND user_id=%s AND profile_id='user' "
            "AND profile_revision=%s AND visible_to IS NOT NULL",
            (
                sanitized["content"],
                Jsonb(sanitized["support_ids"]),
                Jsonb(sanitized["references"]),
                Jsonb(sanitized["input_manifest"]),
                *key,
                snapshot["profile_revision"],
            ),
        )


def affected_trace_ids(rows, removed_unit_ids, removed_support_ids=()):
    removed = set(removed_unit_ids)
    removed_support = set(removed_support_ids)
    affected = []
    for row in rows:
        trace_id, decisions = row[:2]
        candidates = set(decisions.get("result_ids", ()))
        candidates.update(decisions.get("resource_rerank_ids", ()))
        for arm_ids in decisions.get("arms", {}).values():
            candidates.update(arm_ids)
        candidates.update(recorded_path_nodes(row[2] or {}) if len(row) > 2 else ())
        witnesses = recorded_alias_witnesses(row[2] or {}) if len(row) > 2 else ()
        if candidates & removed or any(w["support_id"] in removed_support for w in witnesses):
            affected.append(trace_id)
    return affected


def _entity_cleanup_inputs(connection, key, memory_ids, unit_ids):
    entity_ids = [
        row[0]
        for row in connection.execute(
            "SELECT n.entity_id FROM entity_names n JOIN entity_name_support sp "
            "USING(tenant_id,user_id,name_id) WHERE n.tenant_id=%s AND n.user_id=%s "
            "AND sp.memory_id=ANY(%s) UNION SELECT entity_id FROM unit_entities "
            "WHERE tenant_id=%s AND user_id=%s AND unit_id=ANY(%s) AND entity_id IS NOT NULL",
            (*key, memory_ids, *key, unit_ids),
        ).fetchall()
    ]
    support_ids = {
        row[0]
        for row in connection.execute(
            "SELECT sp.support_id FROM entity_name_support sp JOIN entity_names n "
            "USING(tenant_id,user_id,name_id) WHERE n.tenant_id=%s AND n.user_id=%s "
            "AND n.entity_id=ANY(%s)",
            (*key, entity_ids),
        ).fetchall()
    }
    return entity_ids, support_ids


def _prune_entities(connection, key, entity_ids, prior_support_ids):
    if not entity_ids:
        return set()
    support_ids = {
        row[0]
        for row in connection.execute(
            f"SELECT DISTINCT support_id FROM ({ELIGIBLE_ENTITY_NAME_SUPPORT}) binding "
            "WHERE entity_id=ANY(%s)",
            (entity_ids,),
        ).fetchall()
    }
    connection.execute(
        "DELETE FROM entity_name_support sp USING entity_names n "
        "WHERE (sp.tenant_id,sp.user_id,sp.name_id)=(n.tenant_id,n.user_id,n.name_id) "
        "AND n.tenant_id=%s AND n.user_id=%s AND n.entity_id=ANY(%s) "
        "AND NOT sp.support_id=ANY(%s)",
        (*key, entity_ids, list(support_ids)),
    )
    connection.execute(
        "DELETE FROM unit_entities membership WHERE tenant_id=%s AND user_id=%s "
        "AND entity_id=ANY(%s) AND NOT EXISTS (SELECT 1 FROM ("
        + ELIGIBLE_ENTITY_MEMBERSHIPS
        + ") eligible WHERE "
        "(eligible.tenant_id,eligible.user_id,eligible.unit_id,eligible.entity_id,"
        "eligible.name_id,eligible.generation_id)=(membership.tenant_id,membership.user_id,"
        "membership.unit_id,membership.entity_id,membership.name_id,membership.generation_id))",
        (*key, entity_ids),
    )
    connection.execute(
        "DELETE FROM entity_names n WHERE tenant_id=%s AND user_id=%s "
        "AND entity_id=ANY(%s) AND NOT EXISTS (SELECT 1 FROM entity_name_support sp "
        "WHERE (sp.tenant_id,sp.user_id,sp.name_id)=(n.tenant_id,n.user_id,n.name_id))",
        (*key, entity_ids),
    )
    connection.execute(
        "DELETE FROM entity_units e WHERE tenant_id=%s AND user_id=%s "
        "AND entity_id=ANY(%s) AND NOT EXISTS (SELECT 1 FROM entity_names n "
        "WHERE (n.tenant_id,n.user_id,n.entity_id)=(e.tenant_id,e.user_id,e.entity_id))",
        (*key, entity_ids),
    )
    connection.execute(
        "UPDATE entity_units e SET canonical_name=(SELECT name_text FROM entity_names n "
        "WHERE (n.tenant_id,n.user_id,n.entity_id)=(e.tenant_id,e.user_id,e.entity_id) "
        "AND name_kind='canonical' ORDER BY (name_text=e.canonical_name) DESC,name_id LIMIT 1) "
        "WHERE e.tenant_id=%s AND e.user_id=%s AND e.entity_id=ANY(%s) "
        "AND e.canonical_key IS NULL",
        (*key, entity_ids),
    )
    connection.execute(
        "UPDATE entity_units e SET canonical_key=NULL,canonical_base_key=NULL "
        "WHERE e.tenant_id=%s AND e.user_id=%s AND e.entity_id=ANY(%s) "
        "AND NOT EXISTS (SELECT 1 FROM entity_names n WHERE "
        "(n.tenant_id,n.user_id,n.entity_id)=(e.tenant_id,e.user_id,e.entity_id) "
        "AND n.name_key=e.canonical_base_key AND n.name_kind='canonical')",
        (*key, entity_ids),
    )
    return prior_support_ids - support_ids


def _cleanup_transaction(dsn: str, pool: ConnectionPool | None):
    return worker_content_transaction(pool) if pool is not None else psycopg.connect(dsn)


def _dependent_revision_limits(connection, key, memory_ids):
    # A correction may have detached a support without changing the Insight ID.
    return dict(
        connection.execute(
            "SELECT insight_id,max(insight_revision) FROM insight_support WHERE tenant_id=%s "
            "AND user_id=%s AND memory_id=ANY(%s) GROUP BY insight_id",
            (*key, memory_ids),
        ).fetchall()
    )


def _purge_insight_revisions(connection, key, limits):
    connection.execute(
        "DELETE FROM insight_support WHERE tenant_id=%s AND user_id=%s "
        "AND insight_revision <= (%s::jsonb->>insight_id)::integer",
        (*key, limits),
    )
    connection.execute(
        "DELETE FROM insights WHERE tenant_id=%s AND user_id=%s "
        "AND revision <= (%s::jsonb->>insight_id)::integer",
        (*key, limits),
    )


def cleanup_claim(
    dsn: str, claim: ClaimedWork, worker_id: str, *, pool: ConnectionPool | None = None
) -> None:
    key = (claim.tenant_id, claim.user_id)
    authority = AuthorizedUser(
        "worker", claim.tenant_id, "worker", claim.user_id, frozenset({"source:delete"})
    )
    try:
        with _cleanup_transaction(dsn, pool) as connection:
            bind_user(connection.cursor(), authority)
            connection.execute(
                "SELECT 1 FROM users WHERE tenant_id=%s AND user_id=%s FOR UPDATE", key
            )
            row = connection.execute(
                "SELECT o.source_id,o.status,w.owner_id,w.fence,w.status,"
                "w.lease_expires_at>clock_timestamp(),s.status "
                "FROM work_units w JOIN operations o USING(tenant_id,user_id,operation_id) "
                "JOIN sources s ON (s.tenant_id,s.user_id,s.source_id)="
                "(o.tenant_id,o.user_id,o.source_id) "
                "WHERE w.tenant_id=%s AND w.user_id=%s AND w.work_unit_id=%s "
                "AND w.stage='cleanup_source' FOR UPDATE OF o,w,s",
                (*key, claim.work_unit_id),
            ).fetchone()
            if row is None or (
                row[1] not in {"accepted", "running"}
                or row[2:] != (worker_id, claim.fence, "running", True, "deleting")
            ):
                raise RuntimeError("cleanup claim is no longer eligible")
            source_id = row[0]
            memory_ids = [
                item[0]
                for item in connection.execute(
                    "SELECT DISTINCT sp.memory_id FROM support sp JOIN evidence e "
                    "USING(tenant_id,user_id,evidence_id) WHERE sp.tenant_id=%s "
                    "AND sp.user_id=%s AND e.source_id=%s",
                    (*key, source_id),
                ).fetchall()
            ]
            revision_limits = _dependent_revision_limits(connection, key, memory_ids)
            limits = Jsonb(revision_limits)
            unit_ids = [
                item[0]
                for item in connection.execute(
                    "SELECT unit_id FROM search_units WHERE tenant_id=%s AND user_id=%s "
                    "AND (source_id=%s OR memory_id=ANY(%s) OR "
                    "insight_revision <= (%s::jsonb->>insight_id)::integer)",
                    (*key, source_id, memory_ids, limits),
                ).fetchall()
            ]
            entity_ids, entity_support_ids = _entity_cleanup_inputs(
                connection, key, memory_ids, unit_ids
            )
            connection.execute(
                "DELETE FROM temporal_links WHERE tenant_id=%s AND user_id=%s "
                "AND (left_id=ANY(%s) OR right_id=ANY(%s))",
                (*key, unit_ids, unit_ids),
            )
            connection.execute(
                "DELETE FROM unit_links WHERE tenant_id=%s AND user_id=%s "
                "AND (source_id=ANY(%s) OR target_id=ANY(%s))",
                (*key, unit_ids, unit_ids),
            )
            for table in ("unit_times", "unit_entities"):
                connection.execute(
                    f"DELETE FROM {table} WHERE tenant_id=%s AND user_id=%s AND unit_id=ANY(%s)",
                    (*key, unit_ids),
                )
            connection.execute(
                "DELETE FROM search_units WHERE tenant_id=%s AND user_id=%s AND unit_id=ANY(%s)",
                (*key, unit_ids),
            )
            if revision_limits or memory_ids:
                _remove_projection_checkpoints(
                    connection, key, revision_limits, source_memories=memory_ids
                )
            if revision_limits:
                _purge_insight_revisions(connection, key, limits)
            # Resource quotes live on interaction-owned checkpoints even if the
            # worker stopped before publishing a support row.
            connection.execute(
                "DELETE FROM index_stage_results WHERE tenant_id=%s AND user_id=%s "
                "AND starts_with(stage_key,'extract_resource:') AND "
                "output->'subjects' @> %s::jsonb",
                (*key, Jsonb([{"source_id": source_id}])),
            )
            connection.execute(
                "DELETE FROM support WHERE tenant_id=%s AND user_id=%s AND memory_id=ANY(%s)",
                (*key, memory_ids),
            )
            connection.execute(
                "DELETE FROM memories WHERE tenant_id=%s AND user_id=%s AND memory_id=ANY(%s)",
                (*key, memory_ids),
            )
            connection.execute(
                "DELETE FROM passages WHERE tenant_id=%s AND user_id=%s AND evidence_id IN "
                "(SELECT evidence_id FROM evidence WHERE tenant_id=%s AND user_id=%s "
                "AND source_id=%s)",
                (*key, *key, source_id),
            )
            connection.execute(
                "DELETE FROM evidence WHERE tenant_id=%s AND user_id=%s AND source_id=%s",
                (*key, source_id),
            )
            connection.execute(
                "DELETE FROM index_stage_results WHERE tenant_id=%s AND user_id=%s "
                "AND source_id=%s",
                (*key, source_id),
            )
            connection.execute(
                "DELETE FROM resource_markdown_images "
                "WHERE tenant_id=%s AND user_id=%s AND source_id=%s",
                (*key, source_id),
            )
            connection.execute(
                "DELETE FROM pdf_page_renditions "
                "WHERE tenant_id=%s AND user_id=%s AND source_id=%s",
                (*key, source_id),
            )
            connection.execute(
                "DELETE FROM resource_collection_members WHERE tenant_id=%s AND user_id=%s "
                "AND (source_id=%s OR operation_id IN (SELECT operation_id FROM operations "
                "WHERE tenant_id=%s AND user_id=%s AND source_id=%s))",
                (*key, source_id, *key, source_id),
            )
            connection.execute(
                "DELETE FROM resource_collection_requests WHERE tenant_id=%s AND user_id=%s "
                "AND operation_id IN (SELECT operation_id FROM operations "
                "WHERE tenant_id=%s AND user_id=%s AND source_id=%s)",
                (*key, *key, source_id),
            )
            versions = connection.execute(
                "UPDATE source_versions SET original_bytes=%s,content_sha256=%s,byte_length=0 "
                "WHERE tenant_id=%s AND user_id=%s AND source_id=%s RETURNING source_version",
                (b"", hashlib.sha256(b"").digest(), *key, source_id),
            ).fetchall()
            withdrawn = unit_ids + [
                f"profile_resource:{source_id}:{version}" for (version,) in versions
            ]
            connection.execute(
                "UPDATE profiles SET content=NULL,sections='{}'::jsonb,support_ids='[]'::jsonb,"
                "\"references\"='[]'::jsonb,input_manifest=NULL WHERE tenant_id=%s AND user_id=%s "
                "AND (support_ids ?| %s OR (sections <> '{}'::jsonb AND ("
                "jsonb_path_query_array(sections,'$.*[*].supports[*].id') ?| %s OR "
                "jsonb_path_query_array(sections,'$.*[*].supports[*].resource_id') ? %s)))",
                (*key, withdrawn, withdrawn, source_id),
            )
            removed_entity_support = _prune_entities(
                connection, key, entity_ids, entity_support_ids
            )
            traces = connection.execute(
                "SELECT trace_id,decisions,content FROM traces WHERE tenant_id=%s AND user_id=%s "
                "AND content IS NOT NULL",
                key,
            ).fetchall()
            redacted = affected_trace_ids(traces, unit_ids, removed_entity_support)
            if redacted:
                connection.execute(
                    "UPDATE traces SET content=NULL,decisions='{}'::jsonb WHERE tenant_id=%s "
                    "AND user_id=%s AND trace_id=ANY(%s)",
                    (*key, redacted),
                )
            connection.execute(
                "DELETE FROM export_parts WHERE tenant_id=%s AND user_id=%s",
                key,
            )
            connection.execute(
                "UPDATE exports SET state='expired',artifact_bytes=NULL,manifest='{}'::jsonb "
                "WHERE tenant_id=%s AND user_id=%s",
                key,
            )
            connection.execute(
                "UPDATE sources SET status='deleted' WHERE tenant_id=%s AND user_id=%s "
                "AND source_id=%s",
                (*key, source_id),
            )
            connection.execute(
                "UPDATE work_units SET status='succeeded',updated_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s",
                (*key, claim.work_unit_id),
            )
            connection.execute(
                "UPDATE attempts SET disposition='succeeded',finished_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s",
                (*key, claim.work_unit_id, claim.attempt_id),
            )
            connection.execute(
                "UPDATE operations SET status='succeeded',updated_at=clock_timestamp(),"
                "stage_state=stage_state||%s::jsonb WHERE tenant_id=%s AND user_id=%s "
                "AND operation_id=%s",
                (Jsonb({"active_store_cleanup": "complete"}), *key, claim.operation_id),
            )
    except Exception:
        _mark_failed(dsn, authority, claim, worker_id, pool=pool)
        raise


def cleanup_removal_claim(
    dsn: str, claim: ClaimedWork, worker_id: str, *, pool: ConnectionPool | None = None
) -> None:
    """Remove projection copies for one already-excluded typed target.

    This path deliberately does not call a model and never deletes source, evidence,
    passage, or original-byte rows. The operation row remains the removal tombstone.
    """
    key = (claim.tenant_id, claim.user_id)
    authority = AuthorizedUser(
        "worker",
        claim.tenant_id,
        "worker",
        claim.user_id,
        frozenset({"source:delete", "memory:read"}),
    )
    connection_context = _cleanup_transaction(dsn, pool)
    try:
        with connection_context as connection:
            bind_user(connection.cursor(), authority)
            connection.execute(
                "SELECT 1 FROM users WHERE tenant_id=%s AND user_id=%s FOR UPDATE", key
            )
            row = connection.execute(
                "SELECT o.removal_target_kind,o.removal_target_id,o.stage_state,o.status,"
                "w.owner_id,w.fence,w.status,w.lease_expires_at>clock_timestamp() "
                "FROM work_units w JOIN operations o USING(tenant_id,user_id,operation_id) "
                "WHERE w.tenant_id=%s AND w.user_id=%s AND w.work_unit_id=%s "
                "AND w.stage IN ('cleanup_memory','cleanup_insight') "
                "FOR UPDATE OF o,w",
                (*key, claim.work_unit_id),
            ).fetchone()
            if (
                row is None
                or row[3] not in {"accepted", "running"}
                or row[4:]
                != (
                    worker_id,
                    claim.fence,
                    "running",
                    True,
                )
            ):
                raise RuntimeError("removal cleanup claim is no longer eligible")
            target_kind, target_id = str(row[0]), str(row[1])
            state = dict(row[2] or {})
            affected = [str(value) for value in state.get("affected_insight_ids", [])]
            memory_target = target_id if target_kind == "memory" else ""
            insight_target = target_id if target_kind == "insight" else ""
            if memory_target and "removed_passage_ids" not in state:
                state["removed_passage_ids"] = [
                    row[0]
                    for row in connection.execute(
                        "SELECT DISTINCT passage_id FROM support WHERE tenant_id=%s AND user_id=%s "
                        "AND memory_id=%s ORDER BY passage_id",
                        (*key, memory_target),
                    ).fetchall()
                ]
            revision_limits = (
                {
                    identifier: int(state["repair_inputs"]["next_revision"][identifier])
                    for identifier in affected
                }
                if target_kind == "memory"
                else {}
            )
            if memory_target:
                revision_limits.update(_dependent_revision_limits(connection, key, [memory_target]))
            limits = Jsonb(revision_limits)
            _remove_projection_checkpoints(
                connection,
                key,
                revision_limits,
                memory_target=memory_target,
                insight_target=insight_target,
            )
            unit_ids = [
                item[0]
                for item in connection.execute(
                    "SELECT unit_id FROM search_units WHERE tenant_id=%s AND user_id=%s "
                    "AND ((kind='fact' AND memory_id=%s) OR "
                    "(kind='insight' AND (insight_id=%s OR "
                    "insight_revision <= (%s::jsonb->>insight_id)::integer)))",
                    (*key, memory_target, insight_target, limits),
                ).fetchall()
            ]
            entity_ids, entity_support_ids = _entity_cleanup_inputs(
                connection, key, [memory_target] if memory_target else [], unit_ids
            )
            # Admission closes Profiles conservatively. Scrub only those closed copies;
            # a supported explicit refresh published afterwards must survive old cleanup.
            _scrub_removed_profile_copies(
                connection, authority, [memory_target, insight_target, *unit_ids]
            )
            if unit_ids:
                connection.execute(
                    "DELETE FROM temporal_links WHERE tenant_id=%s AND user_id=%s "
                    "AND (left_id=ANY(%s) OR right_id=ANY(%s))",
                    (*key, unit_ids, unit_ids),
                )
                connection.execute(
                    "DELETE FROM unit_links WHERE tenant_id=%s AND user_id=%s "
                    "AND (source_id=ANY(%s) OR target_id=ANY(%s))",
                    (*key, unit_ids, unit_ids),
                )
                for table in ("unit_times", "unit_entities"):
                    connection.execute(
                        f"DELETE FROM {table} WHERE tenant_id=%s AND user_id=%s "
                        "AND unit_id=ANY(%s)",
                        (*key, unit_ids),
                    )
                connection.execute(
                    "DELETE FROM search_units WHERE tenant_id=%s AND user_id=%s "
                    "AND unit_id=ANY(%s)",
                    (*key, unit_ids),
                )
            if target_kind == "memory":
                connection.execute(
                    "DELETE FROM entity_name_support WHERE tenant_id=%s AND user_id=%s "
                    "AND memory_id=%s",
                    (*key, target_id),
                )
                if revision_limits:
                    _purge_insight_revisions(connection, key, limits)
                connection.execute(
                    "DELETE FROM support WHERE tenant_id=%s AND user_id=%s AND memory_id=%s",
                    (*key, target_id),
                )
                connection.execute(
                    "UPDATE memories SET canonical_claim='',valid_from=NULL,valid_to=NULL "
                    "WHERE tenant_id=%s AND user_id=%s AND memory_id=%s "
                    "AND lifecycle_state='excluded'",
                    (*key, target_id),
                )
            else:
                connection.execute(
                    "DELETE FROM insight_support WHERE tenant_id=%s AND user_id=%s "
                    "AND insight_id=%s",
                    (*key, target_id),
                )
                connection.execute(
                    "DELETE FROM insights WHERE tenant_id=%s AND user_id=%s AND insight_id=%s",
                    (*key, target_id),
                )
            removed_entity_support = _prune_entities(
                connection, key, entity_ids, entity_support_ids
            )
            traces = connection.execute(
                "SELECT trace_id,decisions,content FROM traces WHERE tenant_id=%s AND user_id=%s",
                key,
            ).fetchall()
            redacted = affected_trace_ids(traces, unit_ids, removed_entity_support)
            if redacted:
                connection.execute(
                    "UPDATE traces SET content=NULL,decisions='{}'::jsonb WHERE tenant_id=%s "
                    "AND user_id=%s AND trace_id=ANY(%s)",
                    (*key, redacted),
                )
            connection.execute("DELETE FROM export_parts WHERE tenant_id=%s AND user_id=%s", key)
            connection.execute(
                "UPDATE exports SET state='expired',artifact_bytes=NULL,manifest='{}'::jsonb "
                "WHERE tenant_id=%s AND user_id=%s",
                key,
            )
            connection.execute(
                "UPDATE users SET projection_epoch=projection_epoch+1 "
                "WHERE tenant_id=%s AND user_id=%s",
                key,
            )
            state["cleanup_status"] = "complete"
            state["cleanup_model_calls"] = 0
            connection.execute(
                "UPDATE work_units SET status='succeeded',updated_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s",
                (*key, claim.work_unit_id),
            )
            connection.execute(
                "UPDATE attempts SET disposition='succeeded',finished_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s",
                (*key, claim.work_unit_id, claim.attempt_id),
            )
            connection.execute(
                "UPDATE operations SET status='succeeded',stage_state=%s,"
                "updated_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
                (Jsonb(state), *key, claim.operation_id),
            )
    except Exception:
        _mark_removal_failed(dsn, authority, claim, worker_id, pool=pool)
        raise


def _scrub_batch_copies(connection, key, digests, limits, insight_id, memory_ids):
    # Preserve the non-text target/attribution keys and usage for accounting. A draft
    # review belongs to its synthesis group even when the draft created a new Insight.
    connection.execute(
        "WITH affected AS MATERIALIZED (SELECT batch_id,input_digest FROM l2_batch_groups g "
        "WHERE tenant_id=%s AND user_id=%s AND stage_key='insight' AND ("
        "input_digest=ANY(%s) OR EXISTS (SELECT 1 FROM "
        "jsonb_array_elements(inputs->'private_facts') f WHERE f->>'id'=ANY(%s)) OR "
        "EXISTS (SELECT 1 FROM jsonb_array_elements(COALESCE(inputs->'private_targets',"
        "jsonb_build_array(inputs->'target'))) t WHERE t->>'id'=%s OR "
        "(t->>'revision')::int <= (%s::jsonb->>(t->>'id'))::int))) "
        "UPDATE l2_batch_groups g SET "
        "inputs=CASE WHEN g.stage_key='insight_embed' THEN '{}'::jsonb "
        "WHEN g.inputs?'target' THEN jsonb_build_object('target',g.inputs->'target') "
        "ELSE jsonb_build_object('source_shares',g.allocation#>'{calls,0,source_shares}') END,"
        "invalidated=g.invalidated OR g.stage_key<>'insight_embed',"
        "output=CASE WHEN g.stage_key='insight_embed' OR g.output IS NULL "
        "THEN g.output ELSE '{}'::jsonb END "
        "FROM affected a WHERE g.tenant_id=%s AND g.user_id=%s AND g.batch_id=a.batch_id "
        "AND (g.input_digest=a.input_digest OR g.inputs->>'parent'=encode(a.input_digest,'hex') "
        "OR g.stage_key='insight_embed')",
        (*key, digests, memory_ids, insight_id, Jsonb(limits), *key),
    )


def _remove_projection_checkpoints(
    connection, key, revision_limits, *, memory_target="", insight_target="", source_memories=()
):
    if memory_target:
        # Extraction checkpoints contain original claims, not their eventual memory IDs.
        # Invalidate the extraction families for the supported source revisions only.
        connection.execute(
            "DELETE FROM index_stage_results cached WHERE tenant_id=%s AND user_id=%s "
            "AND (starts_with(stage_key,'extract:') OR starts_with(stage_key,'facts_embed:') "
            "OR starts_with(stage_key,'extract_resource:') "
            "OR starts_with(stage_key,'references:')) AND EXISTS ("
            "SELECT 1 FROM support sp JOIN evidence e USING(tenant_id,user_id,evidence_id) "
            "WHERE sp.tenant_id=cached.tenant_id AND sp.user_id=cached.user_id "
            "AND sp.memory_id=%s AND (e.source_id,e.source_version)="
            "(cached.source_id,cached.source_version))",
            (*key, memory_target),
        )
    old_insights = connection.execute(
        "SELECT input_digest,synthesis_text FROM insights "
        "WHERE tenant_id=%s AND user_id=%s AND (insight_id=%s OR "
        "revision <= (%s::jsonb->>insight_id)::integer)",
        (*key, insight_target, Jsonb(revision_limits)),
    ).fetchall()
    digests = [bytes(row[0]) for row in old_insights]
    if digests or revision_limits or memory_target or insight_target or source_memories:
        _scrub_batch_copies(
            connection,
            key,
            digests,
            revision_limits,
            insight_target,
            [memory_target] if memory_target else list(source_memories),
        )
    digests.extend(input_digest(row[1]) for row in old_insights)
    connection.execute(
        "DELETE FROM index_stage_results WHERE tenant_id=%s AND user_id=%s AND ("
        "((stage_key='insight' OR starts_with(stage_key,'insight:recipe=') "
        "OR starts_with(stage_key,'insight_embed')) "
        "AND input_digest=ANY(%s)) OR "
        "(%s<>'' AND starts_with(stage_key,'repair:'||%s||':')) OR EXISTS ("
        "SELECT 1 FROM jsonb_each_text(%s::jsonb) bound WHERE "
        "starts_with(stage_key,'repair:'||bound.key||':') AND "
        "CASE WHEN split_part(substr(stage_key,length(bound.key)+9),':',1) ~ '^[0-9]+$' "
        "THEN split_part(substr(stage_key,length(bound.key)+9),':',1)::numeric "
        "<= bound.value::numeric ELSE false END))",
        (*key, digests, insight_target, insight_target, Jsonb(revision_limits)),
    )


def _mark_removal_failed(
    dsn: str,
    authority: AuthorizedUser,
    claim: ClaimedWork,
    worker_id: str,
    *,
    pool: ConnectionPool | None = None,
) -> None:
    key = (claim.tenant_id, claim.user_id)
    with _cleanup_transaction(dsn, pool) as connection:
        bind_user(connection.cursor(), authority)
        row = connection.execute(
            "UPDATE work_units SET status=CASE WHEN attempts_remaining>0 THEN 'queued' "
            "ELSE 'failed_terminal' END,updated_at=clock_timestamp() "
            "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND owner_id=%s "
            "AND fence=%s AND status='running' RETURNING status",
            (*key, claim.work_unit_id, worker_id, claim.fence),
        ).fetchone()
        if row is not None:
            connection.execute(
                "UPDATE attempts SET disposition='failed',finished_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s",
                (*key, claim.work_unit_id, claim.attempt_id),
            )
            connection.execute(
                "UPDATE operations SET status=%s,stage_state=stage_state||%s::jsonb,"
                "updated_at=clock_timestamp() WHERE tenant_id=%s AND user_id=%s "
                "AND operation_id=%s",
                (
                    "running" if row[0] == "queued" else "partial_failed",
                    Jsonb({"cleanup_status": "pending" if row[0] == "queued" else "failed"}),
                    *key,
                    claim.operation_id,
                ),
            )


def _mark_failed(
    dsn: str,
    authority: AuthorizedUser,
    claim: ClaimedWork,
    worker_id: str,
    *,
    pool: ConnectionPool | None = None,
) -> None:
    key = (claim.tenant_id, claim.user_id)
    with _cleanup_transaction(dsn, pool) as connection:
        bind_user(connection.cursor(), authority)
        row = connection.execute(
            "UPDATE work_units SET status=CASE WHEN attempts_remaining>0 THEN 'queued' "
            "ELSE 'failed_terminal' END,updated_at=clock_timestamp() WHERE tenant_id=%s "
            "AND user_id=%s AND work_unit_id=%s AND owner_id=%s AND fence=%s "
            "AND status='running' RETURNING status",
            (*key, claim.work_unit_id, worker_id, claim.fence),
        ).fetchone()
        if row is not None:
            connection.execute(
                "UPDATE attempts SET disposition='failed',finished_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s",
                (*key, claim.work_unit_id, claim.attempt_id),
            )
            connection.execute(
                "UPDATE operations SET status=%s,updated_at=clock_timestamp(),"
                "stage_state=stage_state||%s::jsonb WHERE tenant_id=%s AND user_id=%s "
                "AND operation_id=%s",
                (
                    "running" if row[0] == "queued" else "partial_failed",
                    Jsonb({"active_store_cleanup": "pending" if row[0] == "queued" else "failed"}),
                    *key,
                    claim.operation_id,
                ),
            )
