"""Durable alternate Markdown for an exact, active PDF page."""

from __future__ import annotations

import secrets
from dataclasses import dataclass

from oam.auth.credentials import AuthorizedUser
from oam.db.context import bind_user
from oam.db.queue_admission import require_queue_capacity
from oam.db.sources import SourceNotFound

PDF_CONVERSION_KIND = "convert_pdf_page"
PDF_CONVERSION_CAPABILITIES = frozenset({"memory:read", "resource:write"})
PDF_CONVERSION_METHODS = frozenset({"local", "vlm", "mineru"})

ACTIVE_PDF_SQL = """
FROM sources s JOIN source_versions v
  ON (s.tenant_id,s.user_id,s.source_id,s.active_version)=
     (v.tenant_id,v.user_id,v.source_id,v.source_version)
WHERE s.tenant_id=%s AND s.user_id=%s AND s.source_id=%s AND s.active_version=%s
  AND s.status='active' AND v.status='active' AND s.input_role='evidence_resource'
  AND v.media_type='application/pdf'
"""

PAGE_RENDITIONS_SQL = """
SELECT r.method,r.markdown,r.provenance,r.operation_id,o.status,
       COALESCE((o.stage_state->>'retryable')::boolean,o.status='cancelled')
FROM pdf_page_renditions r JOIN operations o USING (tenant_id,user_id,operation_id)
WHERE r.tenant_id=%s AND r.user_id=%s AND r.source_id=%s AND r.source_version=%s
  AND r.page_number=%s
"""

ENQUEUE_PAGES_SQL = """
, inserted_operations AS (
    INSERT INTO operations(tenant_id,user_id,operation_id,principal_id,source_id,source_version,
        accepted_seq,kind,schema_version,status,plan_sealed,stage_state)
    SELECT tenant_id,user_id,root_id||':pdf-page:'||page_number,principal_id,source_id,
        source_version,
        accepted_seq,'convert_pdf_page',1,'accepted',true,jsonb_build_object(
            'pdf_method',method,'pdf_page',page_number,'pdf_root_operation_id',root_id,'pdf_auto',automatic)
    FROM pages ON CONFLICT (tenant_id,user_id,operation_id) DO NOTHING
    RETURNING tenant_id,user_id,operation_id
), inserted_work AS (
    INSERT INTO work_units(tenant_id,user_id,work_unit_id,operation_id,stage,
        input_digest,generation_id,status,attempts_remaining)
    SELECT p.tenant_id,p.user_id,i.operation_id||':work',i.operation_id,'convert_pdf_page',
        sha256(p.content_sha256 ||
            convert_to(jsonb_build_array(p.method,p.page_number)::text,'UTF8')),
        'pdf-rendition-v1','queued',1
    FROM pages p JOIN inserted_operations i ON (i.tenant_id,i.user_id,i.operation_id)=
        (p.tenant_id,p.user_id,p.root_id||':pdf-page:'||p.page_number)
    RETURNING tenant_id,user_id,operation_id
)
INSERT INTO pdf_page_renditions(tenant_id,user_id,source_id,source_version,
    page_number,method,operation_id)
SELECT p.tenant_id,p.user_id,p.source_id,p.source_version,p.page_number,p.method,w.operation_id
FROM pages p JOIN inserted_work w ON (w.tenant_id,w.user_id,w.operation_id)=
    (p.tenant_id,p.user_id,p.root_id||':pdf-page:'||p.page_number)
ON CONFLICT (tenant_id,user_id,source_id,source_version,page_number,method)
DO UPDATE SET operation_id=EXCLUDED.operation_id WHERE pdf_page_renditions.markdown IS NULL
"""

AUTOMATIC_PAGES_SQL = """
WITH pages AS (
    SELECT o.tenant_id,o.user_id,o.source_id,o.source_version,o.principal_id,o.accepted_seq,
        o.operation_id AS root_id,v.pdf_markdown_method AS method,v.content_sha256,
        page.page_number,true AS automatic
    FROM operations o JOIN source_versions v USING(tenant_id,user_id,source_id,source_version)
    JOIN sources s USING(tenant_id,user_id,source_id)
    CROSS JOIN LATERAL generate_series(1,v.pdf_markdown_page_count) AS page(page_number)
    WHERE (o.tenant_id,o.user_id,o.operation_id)=(%s,%s,%s)
        AND s.status='active' AND s.active_version=v.source_version AND v.status='active'
        AND v.pdf_markdown_method IS NOT NULL AND v.pdf_replacement_id IS NULL
)
"""

REPLACEMENT_PAGES_SQL = """
WITH pages AS (
    SELECT v.tenant_id,v.user_id,v.source_id,v.source_version,%s AS principal_id,
        u.accepted_seq,v.pdf_replacement_id AS root_id,v.pdf_replacement_method AS method,
        v.content_sha256,page.page_number,false AS automatic
    FROM source_versions v JOIN users u USING(tenant_id,user_id)
    CROSS JOIN LATERAL generate_series(COALESCE(v.pdf_replacement_page,1),
        COALESCE(v.pdf_replacement_page,v.pdf_markdown_page_count)) AS page(page_number)
    WHERE (v.tenant_id,v.user_id,v.source_id,v.source_version)=(%s,%s,%s,%s)
        AND NOT EXISTS (SELECT 1 FROM pdf_page_renditions r
            WHERE (r.tenant_id,r.user_id,r.source_id,r.source_version,r.page_number,r.method)=
                (v.tenant_id,v.user_id,v.source_id,v.source_version,page.page_number,
                 v.pdf_replacement_method) AND r.markdown IS NOT NULL)
)
"""


@dataclass(frozen=True, slots=True)
class PdfRendition:
    method: str
    markdown: str | None
    provenance: dict
    operation_id: str
    operation_status: str
    retryable: bool = False


@dataclass(frozen=True, slots=True)
class PdfVersionPlan:
    method: str | None
    page_count: int | None
    replacement_id: str | None
    replacement_method: str | None
    replacement_page: int | None
    indexing_status: str | None


@dataclass(frozen=True, slots=True)
class PdfPageJob:
    page: int
    method: str
    ready: bool
    current: bool
    operation_id: str
    status: str
    retryable: bool
    automatic: bool
    legacy: bool

    @property
    def pending(self) -> bool:
        return self.status in {"accepted", "running"}


class PdfReplacementConflict(RuntimeError):
    """An unfinished or unreconciled conversion prevents this replacement."""


def require_pdf_capabilities(cursor, key: tuple[str, str], principal_id: str, *caps: str) -> None:
    """Recheck and lock the same personal grant used by API authorization."""
    cursor.execute(
        "SELECT 1 FROM grants WHERE tenant_id=%s AND user_id=%s AND principal_id=%s "
        "AND capabilities @> %s::text[] "
        "AND oam_pdf_reader_is_active(tenant_id,user_id,principal_id) FOR SHARE",
        (*key, principal_id, list(caps)),
    )
    if cursor.fetchone() is None:
        raise PermissionError("PDF conversion grant is unavailable")


def require_pdf_upload_writer(cursor, key: tuple[str, str], principal_id: str) -> None:
    cursor.execute(
        "SELECT 1 FROM grants WHERE tenant_id=%s AND user_id=%s AND principal_id=%s "
        "AND 'resource:write'=ANY(capabilities) "
        "AND oam_pdf_writer_is_active(tenant_id,user_id,principal_id) FOR SHARE",
        (*key, principal_id),
    )
    if cursor.fetchone() is None:
        raise PermissionError("PDF upload grant is unavailable")


def enqueue_automatic_pdf_pages(
    connection, tenant_id: str, user_id: str, operation_id: str
) -> None:
    connection.execute(AUTOMATIC_PAGES_SQL + ENQUEUE_PAGES_SQL, (tenant_id, user_id, operation_id))


def register_pdf_page_count(
    connection, tenant_id: str, user_id: str, operation_id: str, page_count: int
) -> None:
    """Under the indexing claim lock, register physical pages once and queue any active plan."""
    registered = connection.execute(
        "UPDATE source_versions v SET pdf_markdown_page_count=%s FROM operations o "
        "WHERE (o.tenant_id,o.user_id,o.operation_id)=(%s,%s,%s) "
        "AND (v.tenant_id,v.user_id,v.source_id,v.source_version)="
        "(o.tenant_id,o.user_id,o.source_id,o.source_version) AND v.status='active' "
        "AND v.pdf_markdown_method IS NOT NULL AND v.pdf_markdown_page_count IS NULL "
        "RETURNING v.pdf_markdown_page_count",
        (page_count, tenant_id, user_id, operation_id),
    ).fetchone()
    if registered is not None:
        enqueue_automatic_pdf_pages(connection, tenant_id, user_id, operation_id)


def publish_pdf_replacement(
    cursor, identity: tuple[str, str, str, int], replacement_id: str
) -> bool:
    """Publish one page or the whole document only after the selected scope is complete."""
    cursor.execute(
        "SELECT v.pdf_replacement_method,v.pdf_replacement_page FROM source_versions v "
        "WHERE (v.tenant_id,v.user_id,v.source_id,v.source_version)=(%s,%s,%s,%s) "
        "AND v.pdf_replacement_id=%s AND (SELECT count(*) FROM pdf_page_renditions r "
        "WHERE (r.tenant_id,r.user_id,r.source_id,r.source_version)="
        "(v.tenant_id,v.user_id,v.source_id,v.source_version) "
        "AND r.method=v.pdf_replacement_method AND r.markdown IS NOT NULL "
        "AND r.page_number BETWEEN 1 AND v.pdf_markdown_page_count "
        "AND (v.pdf_replacement_page IS NULL OR r.page_number=v.pdf_replacement_page))="
        "CASE WHEN v.pdf_replacement_page IS NULL THEN v.pdf_markdown_page_count ELSE 1 END",
        (*identity, replacement_id),
    )
    target = cursor.fetchone()
    if target is None:
        return False
    method, page = target
    cursor.execute(
        "DELETE FROM pdf_page_renditions WHERE (tenant_id,user_id,source_id,source_version)="
        "(%s,%s,%s,%s) AND method<>%s AND (%s::integer IS NULL OR page_number=%s)",
        (*identity, method, page, page),
    )
    cursor.execute(
        "UPDATE pdf_page_renditions SET is_current=true "
        "WHERE (tenant_id,user_id,source_id,source_version)=(%s,%s,%s,%s) "
        "AND method=%s AND markdown IS NOT NULL AND (%s::integer IS NULL OR page_number=%s)",
        (*identity, method, page, page),
    )
    cursor.execute(
        "UPDATE source_versions SET pdf_replacement_id=NULL,pdf_replacement_method=NULL,"
        "pdf_replacement_page=NULL "
        "WHERE (tenant_id,user_id,source_id,source_version)=(%s,%s,%s,%s)",
        identity,
    )
    return True


def require_active_pdf(cursor, key: tuple[str, str], resource_id: str, version: int) -> bytes:
    """Resolve the immutable original identity after locking the user row."""
    cursor.execute("SELECT v.content_sha256 " + ACTIVE_PDF_SQL, (*key, resource_id, version))
    row = cursor.fetchone()
    if row is None:
        raise SourceNotFound(resource_id)
    return bytes(row[0])


class PdfRenditionRepository:
    def _admit_read(
        self, cursor, authority: AuthorizedUser, resource_id: str, version: int
    ) -> None:
        if not authority.allows("memory:read"):
            raise PermissionError("memory:read is required")
        bind_user(cursor, authority)
        key = (authority.tenant_id, authority.user_id)
        cursor.execute(
            "SELECT 1 FROM users WHERE tenant_id=%s AND user_id=%s AND state='active' FOR SHARE",
            key,
        )
        if cursor.fetchone() is None:
            raise SourceNotFound(resource_id)
        require_pdf_capabilities(cursor, key, authority.principal_id, "memory:read")
        require_active_pdf(cursor, key, resource_id, version)

    def require_active(
        self, connection, authority: AuthorizedUser, resource_id: str, *, version: int
    ) -> None:
        with connection.transaction():
            self._admit_read(connection.cursor(), authority, resource_id, version)

    def _version_plan(self, cursor, identity: tuple[str, str, str, int]) -> PdfVersionPlan:
        cursor.execute(
            "SELECT v.pdf_markdown_method,v.pdf_markdown_page_count,v.pdf_replacement_id,"
            "v.pdf_replacement_method,v.pdf_replacement_page,"
            "(SELECT o.status FROM operations o WHERE "
            "(o.tenant_id,o.user_id,o.source_id,o.source_version)="
            "(v.tenant_id,v.user_id,v.source_id,v.source_version) AND o.kind<>'convert_pdf_page' "
            "ORDER BY o.created_at DESC,o.operation_id DESC LIMIT 1) " + ACTIVE_PDF_SQL,
            identity,
        )
        row = cursor.fetchone()
        if row is None:
            raise SourceNotFound(identity[2])
        return PdfVersionPlan(*row)

    def _page_jobs(self, cursor, identity: tuple[str, str, str, int]) -> list[PdfPageJob]:
        cursor.execute(
            "SELECT r.page_number,r.method,r.markdown IS NOT NULL,r.is_current,r.operation_id,"
            "o.status,COALESCE((o.stage_state->>'retryable')::boolean,o.status='cancelled'),"
            "COALESCE((o.stage_state->>'pdf_auto')::boolean,false),"
            "NOT (o.stage_state ? 'pdf_root_operation_id') "
            "FROM pdf_page_renditions r JOIN operations o USING (tenant_id,user_id,operation_id) "
            "WHERE (r.tenant_id,r.user_id,r.source_id,r.source_version)=(%s,%s,%s,%s) "
            "ORDER BY r.is_current DESC,r.completed_at DESC NULLS LAST,r.operation_id DESC",
            identity,
        )
        return [PdfPageJob(*row) for row in cursor.fetchall()]

    def _replacement(self, plan: PdfVersionPlan, jobs: list[PdfPageJob]) -> dict | None:
        if plan.replacement_id is None:
            return None
        targeted = [
            job
            for job in jobs
            if job.method == plan.replacement_method
            and (plan.replacement_page is None or job.page == plan.replacement_page)
        ]
        running = any(job.status == "running" for job in targeted)
        queued = any(job.status == "accepted" for job in targeted)
        failed = [job for job in targeted if not job.pending and not job.ready]
        info = {
            "scope": "document" if plan.replacement_page is None else "page",
            "method": plan.replacement_method,
            "state": "processing" if running else "pending" if queued else "failed",
            "retryable": bool(failed) and all(job.retryable for job in failed),
            "page_count": plan.page_count if plan.replacement_page is None else 1,
            "ready": sum(job.ready for job in targeted),
            "pending": sum(job.pending for job in targeted),
            "failed": len(failed),
        }
        if plan.replacement_page is not None and targeted:
            info["operation_id"] = targeted[0].operation_id
        return info

    def _summary(self, plan: PdfVersionPlan, jobs: list[PdfPageJob]) -> dict | None:
        if plan.method is None and plan.page_count is None:
            return None
        replacement = self._replacement(plan, jobs)
        current: dict[int, PdfPageJob] = {}
        for job in jobs:
            if job.current or (plan.method is None and job.legacy and job.ready):
                current.setdefault(job.page, job)
        methods = {job.method for job in current.values()}
        initial_work = [job for job in jobs if job.automatic and job.page not in current]
        pending = sum(job.pending for job in initial_work)
        failed = sum(not job.pending and not job.ready for job in initial_work)
        if plan.page_count is None:
            state = "discovering" if plan.indexing_status in {"accepted", "running"} else "failed"
        else:
            state = "pending" if pending else "failed" if failed else "ready"
        result: dict[str, object] = {
            "method": next(iter(methods))
            if len(methods) == 1 and len(current) == plan.page_count
            else plan.method or "local",
            "upload_method": plan.method,
            "page_count": plan.page_count,
            "ready": len(current),
            "pending": pending,
            "failed": failed,
            "state": state,
        }
        if replacement is not None:
            result["replacement"] = replacement
        return result

    def summary(
        self, connection, authority: AuthorizedUser, resource_id: str, *, version: int
    ) -> dict | None:
        identity = (authority.tenant_id, authority.user_id, resource_id, version)
        with connection.transaction():
            cursor = connection.cursor()
            self._admit_read(cursor, authority, resource_id, version)
            return self._summary(
                self._version_plan(cursor, identity), self._page_jobs(cursor, identity)
            )

    def page_state(
        self, connection, authority: AuthorizedUser, resource_id: str, *, version: int, page: int
    ) -> dict:
        identity = (authority.tenant_id, authority.user_id, resource_id, version)
        with connection.transaction():
            cursor = connection.cursor()
            self._admit_read(cursor, authority, resource_id, version)
            plan = self._version_plan(cursor, identity)
            cursor.execute(
                PAGE_RENDITIONS_SQL + " AND (r.is_current "
                "OR (o.stage_state->>'pdf_auto'='true' AND r.markdown IS NULL) "
                "OR (NOT (o.stage_state ? 'pdf_root_operation_id') AND r.markdown IS NOT NULL)) "
                "ORDER BY r.is_current DESC,r.completed_at DESC NULLS LAST,r.operation_id DESC "
                "LIMIT 1",
                (*identity, page),
            )
            current = cursor.fetchone()
            jobs = self._page_jobs(cursor, identity)
            replacement = (
                self._replacement(plan, jobs) if plan.replacement_page in (None, page) else None
            )
            if replacement is not None and plan.replacement_page is None:
                job = next(
                    (
                        item
                        for item in jobs
                        if item.page == page
                        and item.method == plan.replacement_method
                        and not item.ready
                    ),
                    None,
                )
                if job is not None:
                    replacement["operation_id"] = job.operation_id
            return {
                "current": PdfRendition(*current) if current is not None else None,
                "replacement": replacement,
                "summary": self._summary(plan, jobs),
                "legacy_local": plan.method is None and (current is None or current[1] is None),
            }

    def submit_replacement(
        self,
        connection,
        authority: AuthorizedUser,
        resource_id: str,
        *,
        version: int,
        page: int | None,
        method: str,
        page_count: int,
        max_pending_per_user: int,
    ) -> dict:
        if not authority.capabilities >= PDF_CONVERSION_CAPABILITIES:
            raise PermissionError("memory:read and resource:write are required")
        if (
            method not in PDF_CONVERSION_METHODS
            or page_count <= 0
            or (page is not None and not 1 <= page <= page_count)
        ):
            raise ValueError("invalid PDF replacement target")
        key = (authority.tenant_id, authority.user_id)
        identity = (*key, resource_id, version)
        receipt = {
            "scope": "document" if page is None else "page",
            "method": method,
            "version": version,
        }
        with connection.transaction():
            cursor = connection.cursor()
            bind_user(cursor, authority)
            cursor.execute(
                "SELECT 1 FROM users WHERE (tenant_id,user_id)=(%s,%s) "
                "AND state='active' FOR UPDATE",
                key,
            )
            if cursor.fetchone() is None:
                raise SourceNotFound(resource_id)
            require_pdf_capabilities(
                cursor, key, authority.principal_id, "memory:read", "resource:write"
            )
            plan = self._version_plan(cursor, identity)
            if plan.method is not None and plan.page_count is None:
                raise PdfReplacementConflict("PDF page discovery is not complete")
            if plan.page_count is not None and plan.page_count != page_count:
                raise ValueError("PDF physical page count changed")
            jobs = self._page_jobs(cursor, identity)
            replacement = self._replacement(plan, jobs)
            if any(job.pending for job in jobs):
                if replacement and (plan.replacement_method, plan.replacement_page) == (
                    method,
                    page,
                ):
                    return {**receipt, **replacement, "state": "pending"}
                raise PdfReplacementConflict("PDF already has conversion work in progress")
            scope_jobs = [job for job in jobs if page is None or job.page == page]
            target_jobs = [job for job in scope_jobs if job.method == method]
            wanted_pages = page_count if page is None else 1
            if sum(job.current for job in target_jobs) == wanted_pages:
                return {**receipt, "state": "ready"}
            cursor.execute(
                "SELECT o.operation_id FROM operations o JOIN work_units w "
                "USING (tenant_id,user_id,operation_id) JOIN attempts a "
                "USING (tenant_id,user_id,work_unit_id) "
                "WHERE (o.tenant_id,o.user_id,o.source_id,o.source_version)=(%s,%s,%s,%s) "
                "AND o.kind='convert_pdf_page' AND o.stage_state->>'pdf_method'=%s "
                "AND (%s::integer IS NULL OR (o.stage_state->>'pdf_page')::integer=%s) "
                "AND a.disposition='unknown_external_outcome' LIMIT 1",
                (*identity, method, page, page),
            )
            unresolved = cursor.fetchone()
            if unresolved is not None:
                if page is not None:
                    receipt["operation_id"] = unresolved[0]
                return {**receipt, "state": "failed", "retryable": False}
            if sum(job.ready for job in target_jobs) < wanted_pages:
                require_queue_capacity(cursor, authority, max_pending_per_user)
            group = "pdf_replace_" + secrets.token_hex(12)
            cursor.execute(
                "UPDATE source_versions SET pdf_markdown_page_count=%s,pdf_replacement_id=%s,"
                "pdf_replacement_method=%s,pdf_replacement_page=%s "
                "WHERE (tenant_id,user_id,source_id,source_version)=(%s,%s,%s,%s)",
                (page_count, group, method, page, *identity),
            )
            if publish_pdf_replacement(cursor, identity, group):
                return {**receipt, "state": "ready"}
            cursor.execute(
                REPLACEMENT_PAGES_SQL + ENQUEUE_PAGES_SQL, (authority.principal_id, *identity)
            )
            if page is not None:
                receipt["operation_id"] = f"{group}:pdf-page:{page}"
            return {**receipt, "state": "pending"}
