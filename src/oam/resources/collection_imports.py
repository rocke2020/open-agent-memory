"""Durable owner-scoped archive manifests and incremental child scheduling."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import PurePosixPath
from uuid import uuid4

from psycopg.types.json import Jsonb

from oam.auth.credentials import AuthorizedUser
from oam.db.context import bind_user
from oam.db.inspection import RESOURCE_METADATA_EVIDENCE
from oam.db.sources import AcceptSource, SourceNotFound, SourceRepository
from oam.indexing.identity import index_generation
from oam.resources.collections import prepare_archive


def member_source_id(collection_id: str, key: str) -> str:
    return (
        "collection_child_" + hashlib.sha256(json.dumps([collection_id, key]).encode()).hexdigest()
    )


def accept_archive(
    connection, authority, config, collection_id, content, idempotency_key, *, indexing_mode=None
):
    from oam.resources.formats import upload_media_type

    entries = prepare_archive(content)
    prepared = []
    for child in entries:
        try:
            media = upload_media_type(child.content, child.key, None, allow_audio=False).value
            error = None
        except ValueError:
            media, error = "application/octet-stream", "unsupported_format"
        prepared.append((child, media, error))
    if not prepared:
        raise ValueError("collection archive contains no files")
    return _accept_prepared(
        connection,
        authority,
        config,
        collection_id,
        content,
        idempotency_key,
        prepared,
        {},
        indexing_mode=indexing_mode,
    )


def accept_cloud_package(
    connection, authority, config, collection_id, content, idempotency_key, *, indexing_mode=None
):
    from oam.resources.collection_package import parse_cloud_package
    from oam.resources.collections import CollectionChild
    from oam.resources.formats import upload_media_type

    prepared, provenance = [], {}
    for child in parse_cloud_package(content):
        error = child["error"]
        if child["outcome"] == "pending":
            try:
                media = upload_media_type(
                    child["content"], child["filename"], None, allow_audio=False
                ).value
            except ValueError:
                media, error = "application/octet-stream", "unsupported_format"
                child["outcome"] = "unsupported"
        else:
            media = "application/octet-stream"
        prepared.append(
            (
                CollectionChild(
                    child["key"], child["content"], hashlib.sha256(child["content"]).hexdigest()
                ),
                media,
                error,
            )
        )
        provenance[child["key"]] = {
            "filename": child["filename"],
            "cloud_source": child["cloud_source"],
            "outcome": child["outcome"],
        }
    return _accept_prepared(
        connection,
        authority,
        config,
        collection_id,
        content,
        idempotency_key,
        prepared,
        provenance,
        indexing_mode=indexing_mode,
        limited=any(p["outcome"] == "limited" for p in provenance.values()),
        limited_reason="cloud_collection_limit"
        if any(p["outcome"] == "limited" for p in provenance.values())
        else None,
    )


def accept_remote(
    connection, authority, config, collection_id, request, idempotency_key, *, indexing_mode=None
):
    from oam.resources.remote_collection import validate_remote_options, validate_remote_source

    if set(request) - {"source_url", "mode", "options"}:
        raise ValueError("unknown remote import option")
    validate_remote_source(request["source_url"])
    validate_remote_options(request.get("options"))
    original = json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
    return _accept_prepared(
        connection,
        authority,
        config,
        collection_id,
        original,
        idempotency_key,
        [],
        {},
        remote_request=request,
        indexing_mode=indexing_mode,
    )


def _prepare_remote_children(children, request):
    from oam.resources.collections import CollectionChild
    from oam.resources.formats import upload_media_type
    from oam.resources.originals import CollectionSource

    prepared, provenance = [], {}
    fetched_at = datetime.now(UTC).isoformat()
    for child in children:
        declared = (
            "text/plain"
            if request.get("mode") == "git"
            and PurePosixPath(child.filename).suffix.lower() in {".html", ".htm"}
            else child.media_type
        )
        try:
            media = upload_media_type(
                child.content, child.filename, declared, allow_audio=False
            ).value
            error = None
        except ValueError:
            media, error = "application/octet-stream", "unsupported_format"
        entry = CollectionChild(child.key, child.content, hashlib.sha256(child.content).hexdigest())
        prepared.append((entry, media, error))
        safe_provenance = CollectionSource.model_validate(
            {**child.provenance, "fetched_at": fetched_at}
        ).model_dump(mode="json", exclude_none=True)
        provenance[child.key] = {**safe_provenance, "filename": child.filename}
    for failure in getattr(children, "failures", []):
        key = failure["key"]
        prepared.append(
            (
                CollectionChild(key, b"", hashlib.sha256(b"").hexdigest()),
                "application/octet-stream",
                failure["reason"],
            )
        )
        provenance[key] = {
            "source_url": failure["source_url"],
            "fetched_at": fetched_at,
            "filename": "unavailable",
            "outcome": "failed",
        }
    if not prepared:
        raise ValueError("remote collection contains no importable entries")
    return prepared, provenance


def _require_collection_writer(connection, owner, principal):
    if not connection.execute(
        "SELECT oam_collection_authorized(%s,%s,%s)", (*owner, principal)
    ).fetchone()[0]:
        raise PermissionError("collection owner no longer grants resource write")


def process_remote_collection(store):
    from oam.resources.remote_collection import discover_remote

    store.check_retry_claim()
    with store.transaction() as connection:
        store.guard(connection)
        request, principal = connection.execute(
            "SELECT r.request,o.principal_id FROM resource_collection_requests r JOIN operations o "
            "USING(tenant_id,user_id,operation_id) WHERE r.tenant_id=%s AND r.user_id=%s "
            "AND r.operation_id=%s AND NOT r.sealed",
            (*store.key, store.claim.operation_id),
        ).fetchone()
        _require_collection_writer(connection, store.key, principal)
    # No database connection or transaction is held during external acquisition.
    timeout = min(
        store.config.resource.url_fetch_timeout_seconds, max(1, store.model_lease_seconds - 1)
    )
    limits = store.config.resource.model_copy(update={"url_fetch_timeout_seconds": timeout})
    children = discover_remote(
        request["source_url"], request.get("mode", "auto"), request.get("options"), limits
    )
    prepared, provenance = _prepare_remote_children(children, request)
    with store.transaction() as connection:
        store.guard(connection)
        _require_collection_writer(connection, store.key, principal)
        authority = AuthorizedUser(
            "worker", store.key[0], principal, store.key[1], frozenset({"resource:write"})
        )
        from oam.db.sources import AcceptanceReceipt

        receipt = AcceptanceReceipt(store.claim.operation_id, store.source["accepted_seq"], False)
        _write_members(
            connection,
            authority,
            store.source["source_id"],
            receipt,
            prepared,
            provenance,
            bool(getattr(children, "limited", False)),
            getattr(children, "reason", None),
            allow_images=request.get("allow_images", True),
        )
        connection.execute(
            "UPDATE resource_collection_requests SET sealed=true,request='{}'::jsonb "
            "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
            (*store.key, store.claim.operation_id),
        )
        connection.execute(
            "UPDATE attempts SET disposition='succeeded',finished_at=clock_timestamp() "
            "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s",
            (*store.key, store.claim.work_unit_id, store.claim.attempt_id),
        )
        connection.execute(
            "UPDATE work_units SET stage='schedule_collection',status='retry_wait',"
            "owner_id=NULL,lease_expires_at=NULL,attempts_remaining=greatest(attempts_remaining,1),"
            "available_at=clock_timestamp() WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s",
            (*store.key, store.claim.work_unit_id),
        )


def _accept_prepared(
    connection,
    authority,
    config,
    collection_id,
    content,
    idempotency_key,
    prepared,
    provenance,
    limited=False,
    limited_reason=None,
    remote_request=None,
    indexing_mode=None,
):
    if not collection_id or len(collection_id) > 256:
        raise ValueError("collection identifier is invalid")
    identifier = uuid4().hex
    operation_id = "op_" + identifier
    source_id = "collection_" + hashlib.sha256(collection_id.encode()).hexdigest()
    # Preserve the legacy identity when the caller leaves the mode to the server.
    request_hash = hashlib.sha256()
    if indexing_mode is not None:
        request_hash.update(b"\0" + indexing_mode.encode() + b"\0")
    request_hash.update(collection_id.encode() + b"\0")
    request_hash.update(content)
    manifest = {
        "collection_id": collection_id,
        "input_sha256": hashlib.sha256(content).hexdigest(),
        "member_count": len(prepared),
    }

    def prepare_resource(command, config):
        mode = indexing_mode or config.resource.indexing_mode
        original = json.dumps(
            {
                **manifest,
                "indexing_mode": mode,
                "pdf_markdown_method": config.resource.inherited_pdf_method(mode),
            },
            sort_keys=True,
        ).encode()
        return replace(command, original_bytes=original)

    command = AcceptSource(
        source_id=source_id,
        source_version=None,
        input_role="evidence_resource",
        resource_type="evidence",
        media_type="application/json",
        original_bytes=b"",
        evidence_id="envelope_" + identifier,
        content_text=json.dumps({"collection_id": collection_id}),
        learning_eligible=False,
        operation_id=operation_id,
        operation_kind="import_collection",
        schema_version=1,
        idempotency_key=idempotency_key,
        request_hash=request_hash.digest(),
        work_unit_id="work_" + identifier,
        stage="discover_collection" if remote_request is not None else "schedule_collection",
        generation_id=index_generation(config, os.environ),
        attempts_remaining=config.retry.max_attempts,
        max_bytes=config.resource.max_bytes,
    )
    with connection.transaction():
        receipt = SourceRepository().accept(
            connection,
            authority,
            command,
            max_pending_per_user=config.queue.max_pending_per_user,
            indexing_config=config,
            prepare_resource=prepare_resource,
        )
        if not receipt.reused:
            allow_images = "image" in config.resource.library_modalities
            if remote_request is not None:
                connection.execute(
                    "INSERT INTO resource_collection_requests(tenant_id,user_id,operation_id,"
                    "request) "
                    "VALUES (%s,%s,%s,%s)",
                    (
                        authority.tenant_id,
                        authority.user_id,
                        receipt.operation_id,
                        Jsonb({**remote_request, "allow_images": allow_images}),
                    ),
                )
                connection.execute(
                    "UPDATE operations SET stage_state=stage_state||"
                    '\'{"import_phase":"discovering"}\'::jsonb WHERE tenant_id=%s '
                    "AND user_id=%s AND operation_id=%s",
                    (authority.tenant_id, authority.user_id, receipt.operation_id),
                )
            else:
                _write_members(
                    connection,
                    authority,
                    source_id,
                    receipt,
                    prepared,
                    provenance,
                    limited,
                    limited_reason,
                    allow_images=allow_images,
                )
        return {"operation_id": receipt.operation_id, "reused": receipt.reused}


def _write_members(
    connection,
    authority,
    source_id,
    receipt,
    prepared,
    provenance,
    limited,
    limited_reason,
    *,
    allow_images,
):
    connection.execute(
        "UPDATE operations SET stage_state=stage_state||%s::jsonb WHERE tenant_id=%s "
        "AND user_id=%s AND operation_id=%s",
        (
            Jsonb(
                {
                    "import_limited": limited,
                    "import_limited_reason": limited_reason,
                    "import_phase": "indexing",
                }
            ),
            authority.tenant_id,
            authority.user_id,
            receipt.operation_id,
        ),
    )
    for child, media, error in prepared:
        details = provenance.get(child.key, {})
        outcome = details.get("outcome", "skipped" if error else "pending")
        content = child.content
        if not allow_images and media.startswith("image/"):
            content, outcome, error = b"", "denied", "image_uploads_disabled"
            if "outcome" in details:
                details = {**details, "outcome": outcome}
        connection.execute(
            "INSERT INTO resource_collection_members(tenant_id,user_id,operation_id,"
            "child_key,"
            "source_id,original_bytes,media_type,filename,content_sha256,"
            "outcome,error,provenance) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                authority.tenant_id,
                authority.user_id,
                receipt.operation_id,
                child.key,
                member_source_id(source_id, child.key),
                content,
                media,
                details.get("filename", child.key),
                child.sha256,
                outcome,
                error,
                Jsonb(details),
            ),
        )
    # Discovery omissions are reported; existing child sources remain untouched.
    connection.execute(
        "INSERT INTO resource_collection_members(tenant_id,user_id,operation_id,child_key,"
        "source_id,original_bytes,media_type,filename,content_sha256,outcome,provenance) "
        "SELECT DISTINCT ON (m.child_key) m.tenant_id,m.user_id,%s,m.child_key,m.source_id,"
        "''::bytea,m.media_type,m.filename,m.content_sha256,'absent',m.provenance "
        "FROM resource_collection_members m JOIN operations o "
        "ON (o.tenant_id,o.user_id,o.operation_id)=(m.tenant_id,m.user_id,m.operation_id) "
        "LEFT JOIN sources child ON (child.tenant_id,child.user_id,child.source_id)="
        "(m.tenant_id,m.user_id,m.source_id) "
        "WHERE m.tenant_id=%s AND m.user_id=%s AND o.source_id=%s "
        "AND m.operation_id<>%s AND (child.source_id IS NULL OR child.status='active') "
        "ORDER BY m.child_key,o.created_at DESC ON CONFLICT DO NOTHING",
        (
            receipt.operation_id,
            authority.tenant_id,
            authority.user_id,
            source_id,
            receipt.operation_id,
        ),
    )


def collection_status(connection, authority, operation_id):
    with connection.transaction():
        bind_user(connection.cursor(), authority)
        parent = connection.execute(
            "SELECT o.status,o.stage_state FROM operations o "
            "JOIN sources s USING(tenant_id,user_id,source_id) "
            "WHERE o.tenant_id=%s AND o.user_id=%s AND o.operation_id=%s "
            "AND o.kind='import_collection' AND s.status='active'",
            (authority.tenant_id, authority.user_id, operation_id),
        ).fetchone()
        if parent is None:
            raise SourceNotFound("collection import is unavailable")
        rows = connection.execute(
            "SELECT m.child_key,m.source_id,m.child_operation_id,m.outcome,m.error,m.provenance,"
            "COALESCE((m.provenance->>'evidence_source_version')::integer,child_op.source_version) "
            "FROM resource_collection_members m LEFT JOIN operations child_op "
            "ON (child_op.tenant_id,child_op.user_id,child_op.operation_id)="
            "(m.tenant_id,m.user_id,m.child_operation_id) LEFT JOIN sources s "
            "ON (s.tenant_id,s.user_id,s.source_id)=(m.tenant_id,m.user_id,m.source_id) "
            "WHERE m.tenant_id=%s AND m.user_id=%s AND m.operation_id=%s "
            "AND (s.source_id IS NULL OR s.status='active') "
            "ORDER BY child_key",
            (authority.tenant_id, authority.user_id, operation_id),
        ).fetchall()
        return {
            "operation_id": operation_id,
            "status": parent[0],
            "phase": parent[1].get("import_phase", "indexing"),
            "limited": parent[1].get("import_limited", False),
            "limited_reason": parent[1].get("import_limited_reason"),
            "members": [
                dict(
                    zip(
                        (
                            "key",
                            "source_id",
                            "operation_id",
                            "outcome",
                            "error",
                            "provenance",
                            "source_version",
                        ),
                        row,
                        strict=True,
                    )
                )
                for row in rows
            ],
        }


def process_collection(store):
    """Schedule a bounded batch, then relinquish the parent slot while children run."""
    from oam.contracts.resources import ResourceMediaType
    from oam.resources.originals import AcceptedEvidenceResource, stored_resource_indexing_mode

    manifest = json.loads(bytes(store.source["original_bytes"]))
    indexing_mode = stored_resource_indexing_mode(manifest.get("indexing_mode"))
    pdf_markdown_method = manifest.get("pdf_markdown_method")
    with store.transaction() as connection:
        store.guard(connection)
        principal = connection.execute(
            "SELECT principal_id FROM operations WHERE tenant_id=%s "
            "AND user_id=%s AND operation_id=%s",
            (*store.key, store.claim.operation_id),
        ).fetchone()[0]
        _require_collection_writer(connection, store.key, principal)
        authority = AuthorizedUser(
            "worker",
            store.key[0],
            principal,
            store.key[1],
            frozenset({"resource:write", "memory:read"}),
        )
        rows = connection.execute(
            "SELECT child_key,source_id,original_bytes,media_type,filename,"
            "content_sha256,child_operation_id,outcome,provenance FROM resource_collection_members "
            "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s ORDER BY child_key FOR UPDATE",
            (*store.key, store.claim.operation_id),
        ).fetchall()
        admitted = sum(row[7] == "running" for row in rows)
        for key, source_id, raw, media, filename, digest, child_op, outcome, provenance in rows:
            if outcome in (
                "indexed",
                "skipped",
                "failed",
                "absent",
                "denied",
                "unsupported",
                "limited",
            ):
                continue
            if child_op:
                status = connection.execute(
                    "SELECT status FROM operations WHERE tenant_id=%s "
                    "AND user_id=%s AND operation_id=%s",
                    (*store.key, child_op),
                ).fetchone()
                result = (
                    "indexed"
                    if status and status[0] == "succeeded"
                    else "failed"
                    if not status or status[0] in ("partial_failed", "failed_terminal", "cancelled")
                    else "running"
                )
                connection.execute(
                    "UPDATE resource_collection_members SET outcome=%s WHERE "
                    "tenant_id=%s AND user_id=%s AND operation_id=%s AND child_key=%s",
                    (result, *store.key, store.claim.operation_id, key),
                )
                continue
            if admitted >= max(1, store.config.user.concurrency):
                continue
            current = connection.execute(
                "SELECT s.status,s.active_version,v.content_sha256,"
                "EXISTS(SELECT 1 FROM operations ready "
                "WHERE (ready.tenant_id,ready.user_id,ready.source_id,ready.source_version)="
                "(s.tenant_id,s.user_id,s.source_id,s.active_version) "
                "AND ready.stage_state->>'source_searchable'='true'),"
                "(SELECT e.content_text::jsonb->>'indexing_mode' FROM evidence e "
                "WHERE (e.tenant_id,e.user_id,e.source_id,e.source_version)="
                "(s.tenant_id,s.user_id,s.source_id,s.active_version) "
                f"AND {RESOURCE_METADATA_EVIDENCE} ORDER BY e.evidence_id LIMIT 1) "
                "FROM sources s LEFT JOIN source_versions v ON "
                "(s.tenant_id,s.user_id,s.source_id,s.active_version)="
                "(v.tenant_id,v.user_id,v.source_id,v.source_version) "
                "WHERE s.tenant_id=%s AND s.user_id=%s AND s.source_id=%s",
                (*store.key, source_id),
            ).fetchone()
            if current and current[0] != "active":
                connection.execute(
                    "UPDATE resource_collection_members SET outcome='failed',"
                    "error='source_unavailable' "
                    "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s AND child_key=%s",
                    (*store.key, store.claim.operation_id, key),
                )
                continue
            if (
                current
                and current[2] is not None
                and bytes(current[2]).hex() == digest
                and current[3]
                and stored_resource_indexing_mode(current[4]) == indexing_mode
            ):
                connection.execute(
                    "UPDATE resource_collection_members SET outcome='skipped',"
                    "provenance=provenance||jsonb_build_object("
                    "'evidence_source_version',%s::integer) "
                    "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s AND child_key=%s",
                    (current[1], *store.key, store.claim.operation_id, key),
                )
                continue
            identifier = uuid4().hex
            metadata = AcceptedEvidenceResource(
                resource_id=source_id,
                indexing_mode=indexing_mode,
                resource_type="evidence",
                media_type=media,
                source_version=1,
                byte_length=len(raw),
                sha256=digest,
                filename=filename,
                source_url=provenance.get("source_url") or provenance.get("repository_url"),
                file_upload=True,
                cloud_source=provenance.get("cloud_source"),
                collection_source=(
                    {k: v for k, v in provenance.items() if k != "filename"}
                    if provenance and "cloud_source" not in provenance
                    else None
                ),
            )
            child_command = AcceptSource(
                source_id=source_id,
                source_version=None,
                input_role="evidence_resource",
                resource_type="evidence",
                media_type=media,
                original_bytes=bytes(raw),
                evidence_id="envelope_" + identifier,
                content_text=metadata.model_dump_json(),
                learning_eligible=False,
                operation_id="op_" + identifier,
                operation_kind="index_resource",
                schema_version=1,
                idempotency_key=store.claim.operation_id + ":" + digest + ":" + key,
                request_hash=hashlib.sha256(bytes(raw)).digest(),
                work_unit_id="work_" + identifier,
                stage="index_source",
                generation_id=store.generation_id,
                attempts_remaining=store.config.retry.max_attempts,
                expected_active_version=current[1] if current else None,
                pdf_markdown_method=(
                    pdf_markdown_method if media == ResourceMediaType.PDF else None
                ),
            )
            receipt = SourceRepository().accept_candidate(
                connection, authority, child_command, indexing_config=store.config
            )
            connection.execute(
                "UPDATE resource_collection_members SET child_operation_id=%s,outcome='running' "
                "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s AND child_key=%s",
                (receipt.operation_id, *store.key, store.claim.operation_id, key),
            )
            admitted += 1
        pending, failures = connection.execute(
            "SELECT count(*) FILTER(WHERE outcome IN ('pending','running')),"
            "count(*) FILTER(WHERE outcome IN ('failed','denied','limited')) "
            "FROM resource_collection_members "
            "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
            (*store.key, store.claim.operation_id),
        ).fetchone()
        # Child originals now live in source_versions; do not retain duplicate bytes in manifests.
        connection.execute(
            "UPDATE resource_collection_members SET original_bytes=''::bytea "
            "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s "
            "AND (child_operation_id IS NOT NULL OR outcome IN ('skipped','failed'))",
            (*store.key, store.claim.operation_id),
        )
        limited = (
            connection.execute(
                "SELECT stage_state->>'import_limited' FROM operations "
                "WHERE tenant_id=%s AND user_id=%s "
                "AND operation_id=%s",
                (*store.key, store.claim.operation_id),
            ).fetchone()[0]
            == "true"
        )
        store.guard(connection)
        connection.execute(
            "UPDATE attempts SET disposition='succeeded',finished_at=clock_timestamp() "
            "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s",
            (*store.key, store.claim.work_unit_id, store.claim.attempt_id),
        )
        connection.execute(
            "UPDATE work_units SET status=%s,owner_id=NULL,lease_expires_at=NULL,"
            "attempts_remaining=greatest(attempts_remaining,1),"
            "available_at=clock_timestamp()+interval '1 second' "
            "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s",
            (
                "retry_wait"
                if pending
                else "failed_terminal"
                if failures or limited
                else "succeeded",
                *store.key,
                store.claim.work_unit_id,
            ),
        )
        connection.execute(
            "UPDATE operations SET status=%s WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
            (
                "running" if pending else "partial_failed" if failures or limited else "succeeded",
                *store.key,
                store.claim.operation_id,
            ),
        )


def cancel_collection_children(connection, authority, operation_id):
    """Invalidate unfinished child fences in the parent's cancellation transaction."""
    key = (authority.tenant_id, authority.user_id)
    connection.execute(
        "UPDATE operations o SET status='cancelled',cancellation_revision=cancellation_revision+1 "
        "WHERE o.tenant_id=%s AND o.user_id=%s AND o.status IN ('accepted','running') "
        "AND o.operation_id IN (SELECT child_operation_id FROM resource_collection_members "
        "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s)",
        (*key, *key, operation_id),
    )
    connection.execute(
        "UPDATE work_units SET status='cancelled',fence=fence+1,"
        "owner_id=NULL,lease_expires_at=NULL "
        "WHERE tenant_id=%s AND user_id=%s AND status IN ('queued','running','retry_wait') "
        "AND operation_id IN (SELECT m.child_operation_id FROM resource_collection_members m "
        "JOIN operations o ON (o.tenant_id,o.user_id,o.operation_id)="
        "(m.tenant_id,m.user_id,m.child_operation_id) WHERE m.tenant_id=%s AND m.user_id=%s "
        "AND m.operation_id=%s AND o.status='cancelled')",
        (*key, *key, operation_id),
    )


def clone_collection_retry(connection, authority, original_operation_id, operation_id):
    """Reuse completed members and retry only retained child originals."""
    connection.execute(
        "INSERT INTO resource_collection_requests(tenant_id,user_id,operation_id,request,sealed) "
        "SELECT tenant_id,user_id,%s,request,false FROM resource_collection_requests "
        "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s AND NOT sealed "
        "ON CONFLICT DO NOTHING",
        (operation_id, authority.tenant_id, authority.user_id, original_operation_id),
    )
    connection.execute(
        "UPDATE operations target SET stage_state=target.stage_state||jsonb_build_object("
        "'import_limited',COALESCE(source.stage_state->'import_limited','false'::jsonb),"
        "'import_limited_reason',source.stage_state->'import_limited_reason') "
        "FROM operations source "
        "WHERE target.tenant_id=%s AND target.user_id=%s AND target.operation_id=%s "
        "AND (source.tenant_id,source.user_id,source.operation_id)=(%s,%s,%s)",
        (
            authority.tenant_id,
            authority.user_id,
            operation_id,
            authority.tenant_id,
            authority.user_id,
            original_operation_id,
        ),
    )
    connection.execute(
        "INSERT INTO resource_collection_members(tenant_id,user_id,operation_id,"
        "child_key,source_id,"
        "original_bytes,media_type,filename,content_sha256,child_operation_id,"
        "outcome,error,provenance) "
        "SELECT m.tenant_id,m.user_id,%s,m.child_key,m.source_id,"
        "CASE WHEN m.child_operation_id IS NOT NULL AND m.outcome NOT IN ('indexed','skipped') "
        "THEN COALESCE(v.original_bytes,m.original_bytes) ELSE m.original_bytes END,"
        "m.media_type,m.filename,m.content_sha256,"
        "CASE WHEN m.outcome='indexed' THEN m.child_operation_id ELSE NULL END,"
        "CASE WHEN m.child_operation_id IS NOT NULL AND m.outcome NOT IN ('indexed','skipped') "
        "THEN 'pending' ELSE m.outcome END,"
        "CASE WHEN m.child_operation_id IS NOT NULL THEN NULL ELSE m.error END,m.provenance "
        "FROM resource_collection_members m LEFT JOIN operations o ON "
        "(o.tenant_id,o.user_id,o.operation_id)=(m.tenant_id,m.user_id,m.child_operation_id) "
        "LEFT JOIN source_versions v ON (v.tenant_id,v.user_id,v.source_id,v.source_version)="
        "(o.tenant_id,o.user_id,o.source_id,o.source_version) "
        "WHERE m.tenant_id=%s AND m.user_id=%s AND m.operation_id=%s ON CONFLICT DO NOTHING",
        (operation_id, authority.tenant_id, authority.user_id, original_operation_id),
    )
