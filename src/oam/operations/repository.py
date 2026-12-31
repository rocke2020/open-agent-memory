"""Database-backed durable operation repository."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from psycopg.types.json import Jsonb

from oam.auth.credentials import AuthorizedUser
from oam.db.context import bind_user
from oam.db.pdf_renditions import (
    PDF_CONVERSION_CAPABILITIES,
    PDF_CONVERSION_KIND,
    PDF_CONVERSION_METHODS,
    require_active_pdf,
    require_pdf_capabilities,
)
from oam.db.queue_admission import PENDING_ROOTS_SQL, QueueAdmissionFull, require_queue_capacity
from oam.db.sources import SourceNotFound
from oam.operations.state import OperationStatus


class OperationNotFound(LookupError):
    """No operation is visible for the authorized user."""


class OperationNotCancellable(RuntimeError):
    """The operation is terminal or does not exist."""


class OperationNotRetryable(RuntimeError):
    """Only terminal failed/cancelled operations can create a linked retry."""


class RemovalRecoveryConflict(RuntimeError):
    """Removal maintenance cannot be recovered without violating its saved identity."""


class OperationIdempotencyConflict(RuntimeError):
    """An operation retry key was already used for a different request."""


class RetryRequiresPlanning(RuntimeError):
    """A dependency-bearing retry needs the later deterministic replanner."""


class RetryRequiresReconciliation(RuntimeError):
    """An ambiguous external attempt must be reconciled before replay."""


class AttemptOwnershipMismatch(RuntimeError):
    """Attempt reconciliation did not match its immutable owner and fence."""


@dataclass(frozen=True, slots=True)
class OperationRecord:
    operation_id: str
    kind: str
    status: OperationStatus
    accepted_seq: int | None
    plan_sealed: bool
    cancellation_revision: int
    retry_of_operation_id: str | None
    source_id: str | None
    source_version: int | None
    created_at: datetime
    updated_at: datetime
    stage_state: dict = field(default_factory=dict)


class Cursor(Protocol):
    def execute(self, query: str, parameters: tuple[object, ...] = ()) -> object: ...

    def fetchone(self) -> tuple[object, ...] | None: ...

    def fetchall(self) -> list[tuple[object, ...]]: ...


class Connection(Protocol):
    def transaction(self) -> object: ...

    def cursor(self) -> Cursor: ...


_FIELDS = (
    "operation_id, kind, status, accepted_seq, plan_sealed, cancellation_revision, "
    "retry_of_operation_id, source_id, source_version, created_at, updated_at, stage_state"
)

# Generic retries created before named refreshes required re-admission did not copy stage state.
# Resolve those records through their original admission. The operation must be aliased as o.
PROFILE_REFRESH_ID_SQL = """COALESCE(
    CASE WHEN o.retry_of_operation_id IS NULL THEN o.stage_state->>'profile_id'
    ELSE (WITH RECURSIVE ancestors AS (
        SELECT o.retry_of_operation_id, o.stage_state
        UNION ALL
        SELECT parent.retry_of_operation_id, parent.stage_state
        FROM ancestors child JOIN operations parent
        ON (parent.tenant_id,parent.user_id,parent.operation_id) =
           (o.tenant_id,o.user_id,child.retry_of_operation_id)
    ) SELECT stage_state->>'profile_id' FROM ancestors WHERE retry_of_operation_id IS NULL)
    END, 'user')"""


class OperationRepository:
    def get(
        self,
        connection: Connection,
        authority: AuthorizedUser,
        operation_id: str,
    ) -> OperationRecord | None:
        self._require(authority, "memory:read")
        with connection.transaction():  # type: ignore[attr-defined]
            cursor = connection.cursor()
            bind_user(cursor, authority)
            cursor.execute(
                f"SELECT {_FIELDS} FROM operations "  # noqa: S608 - fixed internal fields
                "WHERE tenant_id = %s AND user_id = %s AND operation_id = %s",
                (authority.tenant_id, authority.user_id, operation_id),
            )
            row = cursor.fetchone()
            return None if row is None else self._record(row)

    def cancel(
        self,
        connection: Connection,
        authority: AuthorizedUser,
        operation_id: str,
    ) -> OperationRecord:
        pdf_access = authority.capabilities >= PDF_CONVERSION_CAPABILITIES
        append_access = authority.allows("memory:append")
        if not (pdf_access or append_access):
            raise OperationNotFound(operation_id)
        with connection.transaction():  # type: ignore[attr-defined]
            cursor = connection.cursor()
            bind_user(cursor, authority)
            cursor.execute(
                "SELECT 1 FROM users WHERE tenant_id=%s AND user_id=%s FOR UPDATE",
                (authority.tenant_id, authority.user_id),
            )
            if pdf_access:
                self._require_pdf_access(cursor, authority, operation_id)
            cursor.execute(
                f"UPDATE operations SET status = 'cancelled', "  # noqa: S608
                "cancellation_revision = cancellation_revision + 1, "
                "updated_at = clock_timestamp() "
                "WHERE tenant_id = %s AND user_id = %s AND operation_id = %s "
                "AND ((kind=%s AND %s) OR (kind<>%s AND %s)) "
                "AND kind NOT IN ('remove_memory', 'remove_insight') "
                "AND status IN ('accepted', 'running') "
                f"RETURNING {_FIELDS}",
                (
                    authority.tenant_id,
                    authority.user_id,
                    operation_id,
                    PDF_CONVERSION_KIND,
                    pdf_access,
                    PDF_CONVERSION_KIND,
                    append_access,
                ),
            )
            row = cursor.fetchone()
            if row is None:
                raise OperationNotCancellable(operation_id)
            cursor.execute(
                "UPDATE work_units SET status = 'cancelled', fence = fence + 1, "
                "owner_id = NULL, lease_expires_at = NULL, updated_at = clock_timestamp() "
                "WHERE tenant_id = %s AND user_id = %s AND operation_id = %s "
                "AND status IN ('queued', 'running', 'retry_wait')",
                (authority.tenant_id, authority.user_id, operation_id),
            )
            if row[1] == "consolidate" and (row[11] or {}).get("l2_batch_id"):
                batch_id = row[11]["l2_batch_id"]
                cursor.execute(
                    "WITH stopped AS (UPDATE l2_batch_members SET status='failed',"
                    "error='BatchCancelled' WHERE tenant_id=%s AND user_id=%s "
                    "AND batch_id=%s AND status='pending' "
                    "RETURNING tenant_id,user_id,source_operation_id) "
                    "UPDATE operations o SET stage_state=o.stage_state||"
                    '\'{"insights_ready":false,"consolidation_status":"failed",'
                    '"consolidation_error":"BatchCancelled"}\'::jsonb,'
                    "updated_at=clock_timestamp() FROM stopped s WHERE "
                    "(o.tenant_id,o.user_id,o.operation_id)="
                    "(s.tenant_id,s.user_id,s.source_operation_id)",
                    (authority.tenant_id, authority.user_id, batch_id),
                )
                cursor.execute(
                    "UPDATE operations SET stage_state=stage_state||jsonb_build_object("
                    "'insights_ready',false,'error','BatchCancelled','l2_member_counts',"
                    "(SELECT jsonb_build_object('pending',count(*) FILTER(WHERE status='pending'),"
                    "'succeeded',count(*) FILTER(WHERE status='succeeded'),"
                    "'excluded',count(*) FILTER(WHERE status='excluded'),"
                    "'failed',count(*) FILTER(WHERE status='failed')) FROM l2_batch_members "
                    "WHERE tenant_id=%s AND user_id=%s AND batch_id=%s)) "
                    "||jsonb_build_object('failed_sources',(SELECT COALESCE(jsonb_agg("
                    "jsonb_build_object('source_id',source_id,'source_version',source_version,"
                    "'error',error) ORDER BY source_id,source_version),'[]'::jsonb) "
                    "FROM l2_batch_members WHERE tenant_id=%s AND user_id=%s AND batch_id=%s "
                    "AND status='failed')) "
                    "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s "
                    f"RETURNING {_FIELDS}",
                    (
                        authority.tenant_id,
                        authority.user_id,
                        batch_id,
                        authority.tenant_id,
                        authority.user_id,
                        batch_id,
                        authority.tenant_id,
                        authority.user_id,
                        operation_id,
                    ),
                )
                row = cursor.fetchone()
            elif row[1] == "consolidate" and (row[11] or {}).get("source_operation_id"):
                cursor.execute(
                    "UPDATE operations SET stage_state=stage_state||"
                    '\'{"insights_ready":false,"consolidation_status":"failed"}\'::jsonb,'
                    "updated_at=clock_timestamp() WHERE tenant_id=%s AND user_id=%s "
                    "AND operation_id=%s AND stage_state->>'consolidation_operation_id'=%s",
                    (
                        authority.tenant_id,
                        authority.user_id,
                        row[11]["source_operation_id"],
                        operation_id,
                    ),
                )
            return self._record(row)

    def retry(
        self,
        connection: Connection,
        authority: AuthorizedUser,
        *,
        original_operation_id: str,
        new_operation_id: str,
        idempotency_key: str,
        request_hash: bytes,
        attempts_remaining: int,
        max_pending_per_user: int | None = None,
    ) -> OperationRecord:
        if not (
            authority.allows("memory:append")
            or authority.capabilities >= PDF_CONVERSION_CAPABILITIES
        ):
            raise OperationNotFound(original_operation_id)
        if len(request_hash) != hashlib.sha256().digest_size:
            raise ValueError("request_hash must be a SHA-256 digest")
        if attempts_remaining <= 0:
            raise ValueError("attempts_remaining must be positive")
        with connection.transaction():  # type: ignore[attr-defined]
            cursor = connection.cursor()
            bind_user(cursor, authority)
            # Batch member recovery and admission share the user's scheduling lock.
            cursor.execute(
                "SELECT 1 FROM users WHERE tenant_id=%s AND user_id=%s "
                "AND state='active' FOR UPDATE",
                (authority.tenant_id, authority.user_id),
            )
            if cursor.fetchone() is None:
                raise PermissionError("user is unavailable")
            cursor.execute(
                f"SELECT {_FIELDS} FROM operations "  # noqa: S608
                "WHERE tenant_id = %s AND user_id = %s AND operation_id = %s FOR UPDATE",
                (authority.tenant_id, authority.user_id, original_operation_id),
            )
            original_row = cursor.fetchone()
            if original_row is None or original_row[1] in {"remove_memory", "remove_insight"}:
                raise OperationNotRetryable(original_operation_id)
            pdf_retry = original_row[1] == PDF_CONVERSION_KIND
            if pdf_retry:
                self._require_pdf_access(cursor, authority, original_operation_id)
            elif not authority.allows("memory:append"):
                raise OperationNotFound(original_operation_id)
            if OperationStatus(original_row[2]) not in {
                OperationStatus.PARTIAL_FAILED,
                OperationStatus.FAILED_TERMINAL,
                OperationStatus.CANCELLED,
            }:
                raise OperationNotRetryable(original_operation_id)
            cursor.execute(
                f"SELECT {_FIELDS}, request_hash FROM operations "  # noqa: S608
                "WHERE tenant_id = %s AND user_id = %s AND principal_id = %s "
                "AND retry_of_operation_id = %s AND dedup_key = %s",
                (
                    authority.tenant_id,
                    authority.user_id,
                    authority.principal_id,
                    original_operation_id,
                    idempotency_key,
                ),
            )
            existing_retry = cursor.fetchone()
            if existing_retry is not None:
                if bytes(existing_retry[12]) != request_hash:
                    raise OperationIdempotencyConflict(idempotency_key)
                return self._record(existing_retry)
            pdf_group = None
            if pdf_retry:
                current = self._current_pdf_conversion(cursor, authority, original_row)
                pdf_group = (original_row[11] or {}).get("pdf_root_operation_id")
                if current.operation_id != original_operation_id:
                    if current.status in {
                        OperationStatus.ACCEPTED,
                        OperationStatus.RUNNING,
                        OperationStatus.SUCCEEDED,
                    }:
                        return current
                    raise OperationNotRetryable("retry the latest PDF conversion operation")
            if original_row[1] == "refresh_profile":
                cursor.execute(
                    f"SELECT {PROFILE_REFRESH_ID_SQL} FROM operations o "  # noqa: S608
                    "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s "
                    "AND NOT (o.stage_state ? 'response_schema') AND NOT EXISTS ("
                    "SELECT 1 FROM profile_refresh_policies p WHERE p.tenant_id=o.tenant_id "
                    "AND p.user_id=o.user_id AND p.profile_id='user' "
                    "AND p.response_schema IS NOT NULL)",
                    (authority.tenant_id, authority.user_id, original_operation_id),
                )
                if cursor.fetchone() != ("user",):
                    # Generic retry omits the instruction and schema. Re-admit via refresh.
                    raise RetryRequiresPlanning(original_operation_id)
            if (
                max_pending_per_user is not None
                and original_row[1] != "cleanup_source"
                and not pdf_group
            ):
                require_queue_capacity(cursor, authority, max_pending_per_user)
            batch_id = (original_row[11] or {}).get("l2_batch_id")
            if batch_id:
                cursor.execute(
                    "SELECT 1 FROM operations o JOIN work_units w "
                    "USING(tenant_id,user_id,operation_id) WHERE o.tenant_id=%s "
                    "AND o.user_id=%s AND o.stage_state->>'l2_batch_id'=%s "
                    "AND o.status IN ('accepted','running') "
                    "AND w.status IN ('queued','running','retry_wait') LIMIT 1",
                    (authority.tenant_id, authority.user_id, batch_id),
                )
                if cursor.fetchone() is not None:
                    raise OperationNotRetryable("batch already has unfinished work")
            cursor.execute(
                "SELECT count(*) FROM work_units WHERE tenant_id = %s AND user_id = %s "
                "AND operation_id = %s AND status IN ('failed_terminal', 'cancelled') "
                "AND cardinality(dependency_ids) > 0",
                (authority.tenant_id, authority.user_id, original_operation_id),
            )
            dependencies = cursor.fetchone()
            if dependencies is None or int(dependencies[0]) > 0:
                raise RetryRequiresPlanning(original_operation_id)
            cursor.execute(
                "SELECT 1 FROM attempts a "
                "JOIN work_units w USING(tenant_id,user_id,work_unit_id) "
                "JOIN operations o USING(tenant_id,user_id,operation_id) "
                "WHERE w.tenant_id=%s AND w.user_id=%s "
                "AND (w.operation_id=%s OR o.stage_state->>'l2_batch_id'=%s) "
                "AND w.status IN ('failed_terminal','cancelled') "
                "AND a.disposition='unknown_external_outcome' LIMIT 1",
                (authority.tenant_id, authority.user_id, original_operation_id, batch_id),
            )
            if cursor.fetchone() is not None:
                raise RetryRequiresReconciliation(original_operation_id)
            # Carry only committed group progress and pinned policy. Usage and errors
            # belong to the terminal attempt, even when its last group failed.
            progress = {}
            if original_row[1] == "consolidate" and not batch_id:
                original_state = original_row[11] or {}
                progress = {
                    key: original_state[key]
                    for key in (
                        "source_operation_id",
                        "l2_seed_policy",
                        "l2_source_batch",
                        "l2_examined_ids",
                        "last_insight_outcome",
                    )
                    if key in original_state
                }
            cursor.execute(
                f"INSERT INTO operations "  # noqa: S608
                "(tenant_id, user_id, operation_id, principal_id, source_id, source_version, "
                "accepted_seq, kind, schema_version, status, dedup_key, request_hash, "
                "plan_sealed, retry_of_operation_id, stage_state) "
                "SELECT tenant_id, user_id, %s, %s, source_id, source_version, accepted_seq, "
                "kind, schema_version, 'accepted', %s, %s, true, operation_id, "
                "CASE WHEN kind='consolidate' AND stage_state->>'l2_batch_id' IS NOT NULL "
                "THEN (SELECT root.stage_state FROM operations root WHERE "
                "(root.tenant_id,root.user_id,root.operation_id)="
                "(operations.tenant_id,operations.user_id,operations.stage_state->>'l2_batch_id')) "
                "WHEN kind='consolidate' THEN %s::jsonb "
                "WHEN kind='refresh_profile' AND stage_state ? 'profile_settings' THEN "
                "jsonb_build_object('profile_settings',stage_state->'profile_settings') || "
                "CASE WHEN stage_state->>'mode' IN ('full','incremental') "
                "AND stage_state->>'instruction' IS NULL "
                "THEN jsonb_strip_nulls(jsonb_build_object("
                "'evidence_packing',stage_state->'evidence_packing',"
                "'mode',stage_state->'mode','scope_identity',stage_state->'scope_identity')) "
                "ELSE '{}'::jsonb END "
                "WHEN kind='convert_pdf_page' THEN jsonb_strip_nulls(jsonb_build_object("
                "'pdf_page',stage_state->'pdf_page','pdf_method',stage_state->'pdf_method',"
                "'pdf_root_operation_id',stage_state->'pdf_root_operation_id',"
                "'pdf_auto',stage_state->'pdf_auto')) "
                "WHEN stage_state ? 'indexing_settings' THEN "
                "jsonb_build_object('indexing_settings',stage_state->'indexing_settings') "
                "ELSE '{}'::jsonb END || CASE "
                "WHEN kind='index_resource' AND stage_state->>'abstract_state'='current' THEN "
                "jsonb_build_object('abstract_state',stage_state->'abstract_state',"
                "'abstract',stage_state->'abstract',"
                "'abstract_coverage',stage_state->'abstract_coverage') "
                "ELSE '{}'::jsonb END "
                "FROM operations WHERE tenant_id = %s AND user_id = %s AND operation_id = %s "
                f"RETURNING {_FIELDS}",
                (
                    new_operation_id,
                    authority.principal_id,
                    idempotency_key,
                    request_hash,
                    Jsonb(progress),
                    authority.tenant_id,
                    authority.user_id,
                    original_operation_id,
                ),
            )
            retry_row = cursor.fetchone()
            if retry_row is None:
                raise OperationNotFound(original_operation_id)
            cursor.execute(
                "INSERT INTO work_units "
                "(tenant_id, user_id, work_unit_id, operation_id, stage, chunk_group_id, "
                "input_digest, generation_id, dependency_ids, status, attempts_remaining) "
                "SELECT tenant_id, user_id, %s || ':' || work_unit_id, %s, stage, "
                "chunk_group_id, input_digest, generation_id, '{}', 'queued', %s "
                "FROM work_units WHERE tenant_id = %s AND user_id = %s AND operation_id = %s "
                "AND status IN ('failed_terminal', 'cancelled')",
                (
                    new_operation_id,
                    new_operation_id,
                    attempts_remaining,
                    authority.tenant_id,
                    authority.user_id,
                    original_operation_id,
                ),
            )
            if source_op := progress.get("source_operation_id"):
                cursor.execute(
                    "UPDATE operations SET stage_state=stage_state||%s::jsonb,"
                    "updated_at=clock_timestamp() WHERE tenant_id=%s AND user_id=%s "
                    "AND operation_id=%s AND kind='index_interaction' "
                    "AND source_id=%s AND source_version=%s "
                    "AND stage_state->>'consolidation_operation_id'=%s "
                    "AND 1=(SELECT count(*) FROM work_units WHERE tenant_id=%s AND user_id=%s "
                    "AND operation_id=%s AND stage='consolidate') RETURNING 1",
                    (
                        Jsonb(
                            {
                                "consolidation_operation_id": new_operation_id,
                                "consolidation_status": "pending",
                                "insights_ready": False,
                            }
                        ),
                        authority.tenant_id,
                        authority.user_id,
                        source_op,
                        original_row[7],
                        original_row[8],
                        original_operation_id,
                        authority.tenant_id,
                        authority.user_id,
                        new_operation_id,
                    ),
                )
                if cursor.fetchone() is None:
                    raise OperationNotRetryable(original_operation_id)
            if pdf_retry:
                cursor.execute(
                    "UPDATE pdf_page_renditions SET operation_id=%s "
                    "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s "
                    "AND markdown IS NULL RETURNING operation_id",
                    (
                        new_operation_id,
                        authority.tenant_id,
                        authority.user_id,
                        original_operation_id,
                    ),
                )
                if cursor.fetchone() is None:
                    raise OperationNotRetryable(original_operation_id)
            if batch_id:
                cursor.execute(
                    "WITH reopened AS (UPDATE l2_batch_members SET status='pending',error=NULL "
                    "WHERE tenant_id=%s AND user_id=%s AND batch_id=%s AND status='failed' "
                    "RETURNING tenant_id,user_id,source_operation_id) "
                    "UPDATE operations o SET stage_state=o.stage_state||"
                    '\'{"insights_ready":false,"consolidation_status":"pending"}\'::jsonb,'
                    "updated_at=clock_timestamp() FROM reopened r WHERE "
                    "(o.tenant_id,o.user_id,o.operation_id)="
                    "(r.tenant_id,r.user_id,r.source_operation_id)",
                    (authority.tenant_id, authority.user_id, batch_id),
                )
            if (batch_id or pdf_group) and max_pending_per_user is not None:
                cursor.execute(PENDING_ROOTS_SQL, (authority.tenant_id, authority.user_id))
                after = cursor.fetchone()
                if after is None or int(after[0]) > max_pending_per_user:
                    raise QueueAdmissionFull("user queue capacity is full")
            return self._record(retry_row)

    @staticmethod
    def _require_pdf_access(cursor: Cursor, authority: AuthorizedUser, operation_id: str) -> None:
        if not authority.capabilities >= PDF_CONVERSION_CAPABILITIES:
            raise OperationNotFound(operation_id)
        try:
            require_pdf_capabilities(
                cursor,
                (authority.tenant_id, authority.user_id),
                authority.principal_id,
                "memory:read",
                "resource:write",
            )
        except PermissionError as error:
            raise OperationNotFound(operation_id) from error

    def _current_pdf_conversion(
        self,
        cursor: Cursor,
        authority: AuthorizedUser,
        original: tuple,
    ) -> OperationRecord:
        operation_id, source_id, version = original[0], original[7], original[8]
        state = original[11] or {}
        method = state.get("pdf_method")
        page = state.get("pdf_page")
        if method not in PDF_CONVERSION_METHODS or not isinstance(page, int) or page <= 0:
            raise OperationNotRetryable("PDF conversion is unavailable")
        group = state.get("pdf_root_operation_id")
        automatic = state.get("pdf_auto", False)
        key = (authority.tenant_id, authority.user_id)
        try:
            require_active_pdf(cursor, key, source_id, version)
        except SourceNotFound as error:
            raise OperationNotRetryable(operation_id) from error
        cursor.execute(
            f"SELECT {_FIELDS} FROM operations "  # noqa: S608
            "WHERE tenant_id=%s AND user_id=%s AND operation_id=(SELECT r.operation_id "
            "FROM pdf_page_renditions r JOIN source_versions v "
            "USING (tenant_id,user_id,source_id,source_version) "
            "WHERE (r.tenant_id,r.user_id,r.source_id,r.source_version,r.page_number,r.method)="
            "(%s,%s,%s,%s,%s,%s) AND CASE WHEN %s THEN "
            "v.pdf_markdown_method=r.method AND v.pdf_replacement_id IS NULL "
            "WHEN %s::text IS NOT NULL THEN v.pdf_replacement_id=%s "
            "ELSE v.pdf_markdown_method IS NULL AND v.pdf_replacement_id IS NULL END)",
            (*key, *key, source_id, version, page, method, automatic, group, group),
        )
        current = cursor.fetchone()
        if current is None:
            raise OperationNotRetryable(operation_id)
        return self._record(current)

    def recover_removal(
        self,
        connection: Connection,
        authority: AuthorizedUser,
        operation_id: str,
        *,
        attempts_remaining: int,
        max_pending_per_user: int,
    ) -> OperationRecord:
        """Rearm failed removal maintenance without replaying removal or extraction."""
        self._require(authority, "source:delete")
        if attempts_remaining <= 0:
            raise ValueError("attempts_remaining must be positive")
        key = (authority.tenant_id, authority.user_id)
        with connection.transaction():  # type: ignore[attr-defined]
            cursor = connection.cursor()
            bind_user(cursor, authority)
            cursor.execute(
                "SELECT index_generation_id FROM users WHERE tenant_id=%s AND user_id=%s "
                "AND state='active' FOR UPDATE",
                key,
            )
            user = cursor.fetchone()
            if user is None:
                raise OperationNotFound(operation_id)
            cursor.execute(
                f"SELECT {_FIELDS} FROM operations "  # noqa: S608
                "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s FOR UPDATE",
                (*key, operation_id),
            )
            original = cursor.fetchone()
            if original is None:
                raise OperationNotFound(operation_id)
            if original[1] not in {"remove_memory", "remove_insight"}:
                raise RemovalRecoveryConflict(
                    "only original removal operations can recover maintenance"
                )
            linked = (original[11] or {}).get("consolidation_operation_ids", [])
            operation_ids = list(dict.fromkeys([operation_id, *linked]))
            cursor.execute(
                f"SELECT {_FIELDS} FROM operations "  # noqa: S608
                "WHERE tenant_id=%s AND user_id=%s AND operation_id=ANY(%s) "
                "ORDER BY operation_id FOR UPDATE",
                (*key, operation_ids),
            )
            records = {row[0]: self._record(row) for row in cursor.fetchall()}
            cursor.execute(
                "SELECT work_unit_id,operation_id,stage,status,generation_id,dependency_ids "
                "FROM work_units WHERE tenant_id=%s AND user_id=%s AND operation_id=ANY(%s) "
                "ORDER BY work_unit_id FOR UPDATE",
                (*key, operation_ids),
            )
            work = cursor.fetchall()
            failed = [row for row in work if row[3] == "failed_terminal"]
            if not failed:
                if any(row[3] == "cancelled" for row in work):
                    raise RemovalRecoveryConflict("cancelled maintenance is not resumed")
                return self._record(original)
            cleanup_ids = [row[0] for row in work if row[1] == operation_id]
            for _unit_id, owner_id, stage, _, _unit_generation, dependencies in failed:
                record = records[owner_id]
                if record.cancellation_revision:
                    raise RemovalRecoveryConflict("cancelled maintenance is not resumed")
                if owner_id == operation_id:
                    if stage != "cleanup_" + original[1].removeprefix("remove_"):
                        raise RemovalRecoveryConflict("removal cleanup identity does not match")
                    continue
                repairs = record.stage_state.get("insight_repairs", [])
                if (
                    record.kind != "consolidate"
                    or stage != "consolidate"
                    or dependencies != cleanup_ids
                    or not repairs
                    or any(item.get("removal_operation_id") != operation_id for item in repairs)
                ):
                    raise RemovalRecoveryConflict("linked repair identity does not match")
                cursor.execute(
                    "SELECT 1 FROM sources s JOIN source_versions v "
                    "USING(tenant_id,user_id,source_id) WHERE s.tenant_id=%s AND s.user_id=%s "
                    "AND s.source_id=%s AND s.status='active' AND s.active_version=%s "
                    "AND v.source_version=%s AND v.status='active'",
                    (*key, record.source_id, record.source_version, record.source_version),
                )
                if cursor.fetchone() is None:
                    raise RemovalRecoveryConflict("repair source is no longer eligible")
            selected_ids = [row[0] for row in failed]
            cursor.execute(
                "SELECT 1 FROM attempts WHERE tenant_id=%s AND user_id=%s "
                "AND work_unit_id=ANY(%s) AND disposition='unknown_external_outcome' LIMIT 1",
                (*key, selected_ids),
            )
            if cursor.fetchone() is not None:
                raise RemovalRecoveryConflict("reconcile unknown external outcomes before recovery")
            cursor.execute(PENDING_ROOTS_SQL, key)
            before = cursor.fetchone()[0]
            cursor.execute(
                "UPDATE work_units SET status='queued',attempts_remaining=%s,available_at=now(),"
                "fence=fence+1,owner_id=NULL,lease_expires_at=NULL,updated_at=now() "
                "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=ANY(%s) "
                "AND status='failed_terminal'",
                (attempts_remaining, *key, selected_ids),
            )
            for owner_id in dict.fromkeys(row[1] for row in failed):
                state = dict(records[owner_id].stage_state)
                state.pop("error", None)
                state.pop("error_detail", None)
                if owner_id == operation_id:
                    state["cleanup_status"] = "pending"
                else:
                    state.update(insights_ready=False, consolidation_status="pending")
                cursor.execute(
                    "UPDATE operations SET status='accepted',stage_state=%s,updated_at=now() "
                    "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
                    (Jsonb(state), *key, owner_id),
                )
                if owner_id != operation_id and state.get("source_operation_id"):
                    cursor.execute(
                        "UPDATE operations SET stage_state=stage_state||%s::jsonb "
                        "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
                        (
                            Jsonb({"insights_ready": False, "consolidation_status": "pending"}),
                            *key,
                            state["source_operation_id"],
                        ),
                    )
            cursor.execute(PENDING_ROOTS_SQL, key)
            after = cursor.fetchone()[0]
            if after > before and after > max_pending_per_user:
                raise QueueAdmissionFull("user queue capacity is full")
            cursor.execute(
                f"SELECT {_FIELDS} FROM operations "  # noqa: S608
                "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
                (*key, operation_id),
            )
            return self._record(cursor.fetchone())

    def reconcile_attempt(
        self,
        connection: Connection,
        authority: AuthorizedUser,
        *,
        operation_id: str,
        work_unit_id: str,
        attempt_id: str,
        owner_id: str,
        fence: int,
        disposition: str,
        response_ref: str,
        usage: dict[str, object],
    ) -> None:
        self._require(authority, "operation:reconcile")
        if disposition not in {"succeeded", "failed"}:
            raise ValueError("reconciliation disposition must be succeeded or failed")
        usage_json = json.dumps(usage, separators=(",", ":"), sort_keys=True)
        with connection.transaction():  # type: ignore[attr-defined]
            cursor = connection.cursor()
            bind_user(cursor, authority)
            cursor.execute(
                "UPDATE attempts AS attempt SET disposition = %s, response_ref = %s, "
                "usage = %s::jsonb, "
                "finished_at = clock_timestamp() "
                "FROM work_units AS work "
                "WHERE (work.tenant_id, work.user_id, work.work_unit_id) = "
                "(attempt.tenant_id, attempt.user_id, attempt.work_unit_id) "
                "AND work.operation_id = %s "
                "AND attempt.tenant_id = %s AND attempt.user_id = %s "
                "AND attempt.work_unit_id = %s AND attempt.attempt_id = %s "
                "AND attempt.owner_id = %s AND attempt.fence = %s "
                "AND attempt.disposition = 'unknown_external_outcome' "
                "AND (work.stage<>'convert_pdf_page' "
                "OR work.status IN ('failed_terminal','cancelled')) "
                "RETURNING attempt.attempt_id,work.stage",
                (
                    disposition,
                    response_ref,
                    usage_json,
                    operation_id,
                    authority.tenant_id,
                    authority.user_id,
                    work_unit_id,
                    attempt_id,
                    owner_id,
                    fence,
                ),
            )
            updated = cursor.fetchone()
            if updated is None:
                raise AttemptOwnershipMismatch(attempt_id)
            if updated[1] == PDF_CONVERSION_KIND:
                cursor.execute(
                    "UPDATE operations SET stage_state=stage_state||jsonb_build_object("
                    "'usage',%s::jsonb,'error','PdfConversionFailed','retryable',true),"
                    "updated_at=clock_timestamp() "
                    "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
                    (usage_json, authority.tenant_id, authority.user_id, operation_id),
                )

    @staticmethod
    def _record(row: tuple[object, ...]) -> OperationRecord:
        return OperationRecord(
            operation_id=str(row[0]),
            kind=str(row[1]),
            status=OperationStatus(row[2]),
            accepted_seq=None if row[3] is None else int(row[3]),
            plan_sealed=bool(row[4]),
            cancellation_revision=int(row[5]),
            retry_of_operation_id=None if row[6] is None else str(row[6]),
            source_id=None if row[7] is None else str(row[7]),
            source_version=None if row[8] is None else int(row[8]),
            created_at=row[9],  # type: ignore[arg-type]
            updated_at=row[10],  # type: ignore[arg-type]
            stage_state=row[11],
        )

    @staticmethod
    def _require(authority: AuthorizedUser, capability: str) -> None:
        if not authority.allows(capability):
            raise PermissionError(f"user does not grant {capability}")
