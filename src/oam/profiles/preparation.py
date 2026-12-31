"""Prepare existing source work before a requested Profile generation."""

import hashlib
import secrets

from oam.db.queue_admission import QueueAdmissionFull
from oam.operations.repository import (
    OperationNotFound,
    OperationNotRetryable,
    OperationRepository,
    RetryRequiresPlanning,
    RetryRequiresReconciliation,
)

_INPUT_WORK_SQL = """
WITH targets AS (
  SELECT tenant_id,user_id,source_id,active_version FROM sources
  WHERE tenant_id=%s AND user_id=%s AND source_id=ANY(%s)
    AND status='active' AND input_role='interaction'
)
SELECT o.source_id,o.operation_id,o.status,w.work_unit_id,w.status,
       o.retry_of_operation_id,EXISTS (
           SELECT 1 FROM operations child
           WHERE child.tenant_id=o.tenant_id AND child.user_id=o.user_id
             AND child.retry_of_operation_id=o.operation_id
       ) AS has_retry,
       NOT (COALESCE(o.stage_state,'{}'::jsonb) ?|
            ARRAY['insight_repairs','removal_operation_id']) AS can_retry_generic
FROM targets s JOIN operations o ON
  (o.tenant_id,o.user_id,o.source_id,o.source_version)=
  (s.tenant_id,s.user_id,s.source_id,s.active_version)
JOIN work_units w ON (w.tenant_id,w.user_id,w.operation_id)=
  (o.tenant_id,o.user_id,o.operation_id)
WHERE ((o.kind='index_interaction' AND w.stage IN ('index_source','index_semantic_links'))
       OR (o.kind='consolidate' AND w.stage='consolidate'))
  AND o.status IN ('accepted','running','partial_failed','failed_terminal','cancelled')
  AND w.status IN ('queued','running','retry_wait','failed_terminal','cancelled')
UNION ALL
SELECT s.source_id,o.operation_id,o.status,w.work_unit_id,w.status,
       o.retry_of_operation_id,EXISTS (
           SELECT 1 FROM operations child
           WHERE child.tenant_id=o.tenant_id AND child.user_id=o.user_id
             AND child.retry_of_operation_id=o.operation_id
       ) AS has_retry,
       NOT (COALESCE(o.stage_state,'{}'::jsonb) ?|
            ARRAY['insight_repairs','removal_operation_id']) AS can_retry_generic
FROM targets s JOIN l2_batch_members bm ON
  (bm.tenant_id,bm.user_id,bm.source_id,bm.source_version)=
  (s.tenant_id,s.user_id,s.source_id,s.active_version)
JOIN users u ON (u.tenant_id,u.user_id,u.index_generation_id)=
  (bm.tenant_id,bm.user_id,bm.generation_id)
JOIN operations o ON (o.tenant_id,o.user_id,o.stage_state->>'l2_batch_id')=
  (bm.tenant_id,bm.user_id,bm.batch_id)
JOIN work_units w ON (w.tenant_id,w.user_id,w.operation_id,w.generation_id)=
  (o.tenant_id,o.user_id,o.operation_id,bm.generation_id)
WHERE bm.status IN ('pending','failed')
  AND o.kind='consolidate' AND w.stage='consolidate_batch'
  AND o.status IN ('accepted','running','partial_failed','failed_terminal','cancelled')
  AND w.status IN ('queued','running','retry_wait','failed_terminal','cancelled')
ORDER BY 1,2,4
""".strip()


class InputsPreparationUnavailable(RuntimeError):
    """A required input cannot be prepared by a bounded automatic retry."""


def prepare_profile_dependencies(
    connection,
    authority,
    config,
    source_ids: tuple[str, ...],
    *,
    failed_source_ids: tuple[str, ...] = (),
) -> list[str]:
    """Reuse active work or retry failed roots once inside the caller's transaction.

    Required sources must become active work or preparation fails. Failed Insight
    sources are retried when eligible without blocking generation from ready inputs.
    The caller holds the user's admission lock. Existing operation retry owns
    authorization, capacity and unresolved-outcome checks; callers must roll back
    the whole preparation transaction if any required source cannot proceed.
    """
    required = set(source_ids)
    failed = set(failed_source_ids)
    targets = sorted(required | failed)
    if not targets:
        return []
    parameters = (authority.tenant_id, authority.user_id, targets)
    rows = connection.execute(_INPUT_WORK_SQL, parameters).fetchall()
    active_sources = {
        row[0]
        for row in rows
        if row[2] in {"accepted", "running"} and row[4] in {"queued", "running", "retry_wait"}
    }

    def retryable(sources: set[str]) -> set[str]:
        return {
            row[1]
            for row in rows
            if row[0] in sources
            and row[0] not in active_sources
            and row[2] in {"partial_failed", "failed_terminal", "cancelled"}
            and row[4] in {"failed_terminal", "cancelled"}
            and row[5] is None
            and not row[6]
            and row[7]
        }

    def retry_operation(operation_id: str, *, strict: bool) -> None:
        limit = config.queue.max_pending_per_user
        if not strict:
            # Optional work must leave one slot for the Profile being admitted.
            limit -= 1
            if not limit:
                return
        retry_key = "profile-input:" + operation_id
        try:
            OperationRepository().retry(
                connection,
                authority,
                original_operation_id=operation_id,
                new_operation_id="op_profile_input_" + secrets.token_hex(12),
                idempotency_key=retry_key,
                request_hash=hashlib.sha256(retry_key.encode()).digest(),
                attempts_remaining=config.retry.max_attempts,
                max_pending_per_user=limit,
            )
        except QueueAdmissionFull:
            if strict:
                raise
        except (
            OperationNotFound,
            OperationNotRetryable,
            RetryRequiresPlanning,
            RetryRequiresReconciliation,
        ) as error:
            if strict:
                raise InputsPreparationUnavailable(operation_id) from error

    required_retries = retryable(required)
    failed_retries = retryable(failed) - required_retries
    for operation_id in sorted(required_retries):
        retry_operation(operation_id, strict=True)
    for operation_id in sorted(failed_retries):
        retry_operation(operation_id, strict=False)
    if required_retries or failed_retries:
        rows = connection.execute(_INPUT_WORK_SQL, parameters).fetchall()
    active = [
        row
        for row in rows
        if row[2] in {"accepted", "running"} and row[4] in {"queued", "running", "retry_wait"}
    ]
    if not required.issubset(row[0] for row in active):
        raise InputsPreparationUnavailable("Some Profile inputs require operator attention")
    dependencies = sorted({row[3] for row in active})
    connection.execute(
        "UPDATE work_units SET available_at=clock_timestamp(),updated_at=clock_timestamp() "
        "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=ANY(%s) "
        "AND status IN ('queued','retry_wait') AND available_at>clock_timestamp()",
        (authority.tenant_id, authority.user_id, dependencies),
    )
    return dependencies
