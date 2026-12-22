"""Process a single claimed PDF rendition with fenced publication."""

from __future__ import annotations

import logging
import math
import time
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus

import httpx
import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from oam.auth.credentials import AuthorizedUser
from oam.config import ConfigurationError, OAMConfig
from oam.db.context import bind_user
from oam.db.pdf_renditions import (
    ACTIVE_PDF_SQL,
    PDF_CONVERSION_KIND,
    publish_pdf_replacement,
    require_pdf_capabilities,
    require_pdf_upload_writer,
)
from oam.db.pools import direct_transaction, worker_content_transaction
from oam.models.runtime import UNDISPATCHED_USAGE, ModelOutputError, Usage
from oam.resources.originals import OriginalDescriptor
from oam.resources.types import PdfConversionUnavailable
from oam.workers.claims import RENEW_LEASE_SQL, ClaimedWork

logger = logging.getLogger(__name__)


class PdfConversionLeaseExpired(RuntimeError):
    """The current worker no longer owns the operation lease."""


class PdfConversionIneligible(PermissionError):
    """The current PDF version or its conversion grant is unavailable."""


@dataclass(frozen=True, slots=True)
class ConversionFailure:
    code: str
    disposition: str
    retryable: bool
    usage: dict


def conversion_failure(
    error: Exception, *, dispatched: bool, observed_usage: dict | None = None
) -> ConversionFailure:
    if isinstance(error, ModelOutputError) and error.usage is not None:
        observed_usage = error.usage.model_dump()
    undispatched = not dispatched or isinstance(
        error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
    )
    # A gateway can lose the upstream response after the provider started generation.
    known_response = isinstance(error, ModelOutputError) or (
        isinstance(error, httpx.HTTPStatusError)
        and error.response.status_code not in {HTTPStatus.BAD_GATEWAY, HTTPStatus.GATEWAY_TIMEOUT}
    )
    if not undispatched and observed_usage is None and not known_response:
        return ConversionFailure(
            "PdfConversionNeedsReconciliation",
            "unknown_external_outcome",
            False,
            Usage().model_dump(),
        )
    if isinstance(error, PermissionError):
        code = "PdfConversionIneligible"
    elif isinstance(error, PdfConversionLeaseExpired):
        code = type(error).__name__
    elif isinstance(error, (PdfConversionUnavailable, ConfigurationError, FileNotFoundError)):
        code = "PdfConversionUnavailable"
    else:
        code = "PdfConversionFailed"
    usage = (
        observed_usage
        if observed_usage is not None
        else (UNDISPATCHED_USAGE if undispatched else Usage()).model_dump()
    )
    return ConversionFailure(code, "failed", code != "PdfConversionIneligible", usage)


@dataclass(frozen=True, slots=True)
class ConversionPage:
    resource_id: str
    version: int
    principal_id: str
    page: int
    method: str
    root_id: str | None = None
    automatic: bool = False


@dataclass(frozen=True, slots=True)
class ConversionJob:
    config: OAMConfig
    content_dsn: str
    pool: ConnectionPool | None
    claim: ClaimedWork
    worker_id: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.claim.tenant_id, self.claim.user_id)

    @contextmanager
    def transaction(self):
        timeout = self.config.database.pool_acquire_timeout_seconds
        connection_context = (
            worker_content_transaction(self.pool, timeout=timeout)
            if self.pool is not None
            else direct_transaction(
                psycopg.connect(self.content_dsn, connect_timeout=math.ceil(timeout))
            )
        )
        with connection_context as connection:
            bind_user(
                connection.cursor(),
                AuthorizedUser(
                    "worker", self.claim.tenant_id, "worker", self.claim.user_id, frozenset()
                ),
            )
            yield connection.cursor()

    def lock_claim(self, cursor) -> tuple | None:
        # Match source deletion, retry and cancellation: user first, then the operation and unit.
        cursor.execute(
            "SELECT state FROM users WHERE tenant_id=%s AND user_id=%s FOR UPDATE", self.key
        )
        user = cursor.fetchone()
        cursor.execute(
            "SELECT 1 FROM work_units w JOIN operations o USING (tenant_id,user_id,operation_id) "
            "WHERE w.tenant_id=%s AND w.user_id=%s AND w.work_unit_id=%s AND w.operation_id=%s "
            "AND w.stage=%s AND o.kind=w.stage AND w.owner_id=%s AND w.fence=%s "
            "AND w.status='running' AND w.lease_expires_at>clock_timestamp() "
            "AND o.status IN ('accepted','running') AND o.cancellation_revision=0 "
            "FOR UPDATE OF o,w",
            (
                *self.key,
                self.claim.work_unit_id,
                self.claim.operation_id,
                PDF_CONVERSION_KIND,
                self.worker_id,
                self.claim.fence,
            ),
        )
        return user if cursor.fetchone() is not None else None

    def target(self, cursor) -> ConversionPage:
        user = self.lock_claim(cursor)
        if user is None:
            raise PdfConversionLeaseExpired
        if user[0] != "active":
            raise PdfConversionIneligible
        cursor.execute(
            "SELECT o.source_id,o.source_version,o.principal_id,r.page_number,r.method,"
            "o.stage_state->>'pdf_root_operation_id',"
            "COALESCE((o.stage_state->>'pdf_auto')::boolean,false) "
            "FROM operations o JOIN pdf_page_renditions r USING (tenant_id,user_id,operation_id) "
            "JOIN sources s ON (s.tenant_id,s.user_id,s.source_id,s.active_version)="
            "(o.tenant_id,o.user_id,o.source_id,o.source_version) "
            "JOIN source_versions v ON (v.tenant_id,v.user_id,v.source_id,v.source_version)="
            "(r.tenant_id,r.user_id,r.source_id,r.source_version) "
            "WHERE o.tenant_id=%s AND o.user_id=%s AND o.operation_id=%s "
            "AND (r.source_id,r.source_version)=(o.source_id,o.source_version) "
            "AND s.status='active' AND v.status='active' AND s.input_role='evidence_resource' "
            "AND v.media_type='application/pdf' AND r.markdown IS NULL "
            "AND CASE WHEN o.stage_state->>'pdf_auto'='true' "
            "THEN v.pdf_markdown_method=r.method AND v.pdf_replacement_id IS NULL "
            "WHEN o.stage_state ? 'pdf_root_operation_id' "
            "THEN v.pdf_replacement_id=o.stage_state->>'pdf_root_operation_id' "
            "AND v.pdf_replacement_method=r.method "
            "AND (v.pdf_replacement_page IS NULL OR v.pdf_replacement_page=r.page_number) "
            "ELSE v.pdf_markdown_method IS NULL END",
            (*self.key, self.claim.operation_id),
        )
        row = cursor.fetchone()
        if row is None:
            raise PdfConversionIneligible
        target = ConversionPage(*row)
        if target.automatic:
            require_pdf_upload_writer(cursor, self.key, target.principal_id)
        else:
            require_pdf_capabilities(
                cursor, self.key, target.principal_id, "memory:read", "resource:write"
            )
        return target

    def renew(self, cursor, duration: int) -> None:
        cursor.execute(
            RENEW_LEASE_SQL,
            (
                max(self.config.lease.seconds, duration + self.config.lease.heartbeat_seconds),
                *self.key,
                self.claim.work_unit_id,
                self.worker_id,
                self.claim.fence,
            ),
        )
        if cursor.fetchone() is None:
            raise PdfConversionLeaseExpired

    def start(self, cursor, page: ConversionPage) -> bytes:
        child_seconds = self.config.resource.pdf_child_timeout_seconds
        phase_seconds = child_seconds if page.method == "local" else 2 * child_seconds
        if page.method == "vlm":
            phase_seconds += math.ceil(self.config.model.attempt_timeout_seconds)
        self.renew(cursor, phase_seconds)
        cursor.execute(
            "SELECT v.original_bytes " + ACTIVE_PDF_SQL, (*self.key, page.resource_id, page.version)
        )
        row = cursor.fetchone()
        if row is None:
            raise PdfConversionIneligible
        cursor.execute(
            "UPDATE operations SET status='running',updated_at=clock_timestamp() "
            "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
            (*self.key, self.claim.operation_id),
        )
        return bytes(row[0])

    def dispatch_vlm(self, page: ConversionPage) -> None:
        with self.transaction() as cursor:
            if self.target(cursor) != page:
                raise PdfConversionIneligible
            self.renew(cursor, math.ceil(self.config.model.attempt_timeout_seconds))
            cursor.execute(
                "UPDATE attempts SET disposition='unknown_external_outcome', "
                "request_ref='pdf_page_vlm' "
                "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s "
                "AND owner_id=%s AND fence=%s AND disposition='claimed' RETURNING attempt_id",
                (
                    *self.key,
                    self.claim.work_unit_id,
                    self.claim.attempt_id,
                    self.worker_id,
                    self.claim.fence,
                ),
            )
            if cursor.fetchone() is None:
                raise PdfConversionLeaseExpired

    def record_attempt(self, cursor, *, disposition: str, usage: dict) -> bool:
        cursor.execute(
            "UPDATE attempts SET disposition=%s,usage=%s,finished_at=clock_timestamp() "
            "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s "
            "AND owner_id=%s AND fence=%s "
            "AND disposition IN ('claimed','unknown_external_outcome') "
            "RETURNING attempt_id",
            (
                disposition,
                Jsonb(usage),
                *self.key,
                self.claim.work_unit_id,
                self.claim.attempt_id,
                self.worker_id,
                self.claim.fence,
            ),
        )
        return cursor.fetchone() is not None

    def finish_work(self, cursor, status: str) -> bool:
        cursor.execute(
            "UPDATE work_units SET status=%s,owner_id=NULL,lease_expires_at=NULL, "
            "updated_at=clock_timestamp() "
            "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND owner_id=%s AND fence=%s "
            "AND status='running' AND lease_expires_at>clock_timestamp() RETURNING work_unit_id",
            (status, *self.key, self.claim.work_unit_id, self.worker_id, self.claim.fence),
        )
        return cursor.fetchone() is not None

    def update_operation(
        self, cursor, state: dict, *, status: str | None, reconciled_state: dict | None = None
    ) -> None:
        cursor.execute(
            "UPDATE operations o SET status=COALESCE(%s,status),stage_state=stage_state||%s||"
            "CASE WHEN stage_state->>'error'='PdfConversionNeedsReconciliation' THEN %s "
            "ELSE '{}'::jsonb END,updated_at=clock_timestamp() "
            "WHERE o.tenant_id=%s AND o.user_id=%s AND o.operation_id=%s "
            "AND (o.status='cancelled' OR EXISTS (SELECT 1 FROM work_units w "
            "WHERE (w.tenant_id,w.user_id,w.operation_id)=(o.tenant_id,o.user_id,o.operation_id) "
            "AND w.work_unit_id=%s AND w.fence=%s))",
            (
                status,
                Jsonb(state),
                Jsonb(reconciled_state or {}),
                *self.key,
                self.claim.operation_id,
                self.claim.work_unit_id,
                self.claim.fence,
            ),
        )

    def publish(self, page: ConversionPage, markdown: str, provenance: dict, usage: dict) -> None:
        with self.transaction() as cursor:
            if self.target(cursor) != page:
                raise PdfConversionIneligible
            cursor.execute(
                "UPDATE pdf_page_renditions SET markdown=%s,provenance=%s,is_current=%s, "
                "completed_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s AND markdown IS NULL "
                "RETURNING operation_id",
                (markdown, Jsonb(provenance), page.automatic, *self.key, self.claim.operation_id),
            )
            if cursor.fetchone() is None or not self.record_attempt(
                cursor, disposition="succeeded", usage=usage
            ):
                raise PdfConversionIneligible
            if not self.finish_work(cursor, "succeeded"):
                raise PdfConversionLeaseExpired
            self.update_operation(cursor, {"usage": usage}, status="succeeded")
            if page.root_id is not None and not page.automatic:
                publish_pdf_replacement(
                    cursor, (*self.key, page.resource_id, page.version), page.root_id
                )

    def fail(self, failure: ConversionFailure) -> None:
        with self.transaction() as cursor:
            owned = self.lock_claim(cursor) is not None
            if not self.record_attempt(
                cursor, disposition=failure.disposition, usage=failure.usage
            ):
                return
            finished = owned and self.finish_work(cursor, "failed_terminal")
            state: dict[str, object] = {"usage": failure.usage}
            error_state = {"error": failure.code, "retryable": failure.retryable}
            if finished:
                state.update(error_state)
            self.update_operation(
                cursor,
                state,
                status="failed_terminal" if finished else None,
                reconciled_state=error_state
                if not finished and failure.disposition == "failed"
                else None,
            )


def process_pdf_conversion(
    config: OAMConfig,
    content_dsn: str,
    *,
    models,
    claim: ClaimedWork,
    worker_id: str,
    pool: ConnectionPool | None = None,
) -> None:
    start = time.monotonic()
    job = ConversionJob(config, content_dsn, pool, claim, worker_id)
    page = None
    observed_usage = None
    dispatched = False
    body_size = None
    outcome = "succeeded"
    try:
        with job.transaction() as cursor:
            page = job.target(cursor)
            original = job.start(cursor, page)

        def before_vlm_dispatch() -> None:
            nonlocal dispatched
            assert page is not None
            job.dispatch_vlm(page)
            dispatched = True

        from oam.resources.pdf_markdown import convert_optional_page, read_local_page

        descriptor = OriginalDescriptor.from_bytes("application/pdf", original)
        if page.method == "local":
            _, markdown, origin = read_local_page(descriptor, page.page, config.resource)
            provenance = {"engine": "local", "content_origin": origin}
        else:
            markdown, provenance = convert_optional_page(
                page.method,
                descriptor,
                page.page,
                config,
                models,
                before_vlm_dispatch=before_vlm_dispatch,
            )
        reported_usage = provenance.get("usage")
        observed_usage = (
            reported_usage if isinstance(reported_usage, dict) else UNDISPATCHED_USAGE.model_dump()
        )
        body_size = len(markdown.encode())
        job.publish(page, markdown, provenance, observed_usage)
    except Exception as error:
        failure = conversion_failure(error, dispatched=dispatched, observed_usage=observed_usage)
        outcome = failure.code
        observed_usage = failure.usage
        job.fail(failure)
    finally:
        logger.info(
            "pdf_page_conversion operation_id=%s version=%s page=%s method=%s outcome=%s "
            "duration_ms=%s markdown_bytes=%s usage=%s",
            claim.operation_id,
            page.version if page else None,
            page.page if page else None,
            page.method if page else None,
            outcome,
            round((time.monotonic() - start) * 1000),
            body_size,
            observed_usage,
        )
