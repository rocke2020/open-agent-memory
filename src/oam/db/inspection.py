"""Current source and memory inspection under user authority."""

from __future__ import annotations

import json
from dataclasses import asdict

from psycopg.rows import dict_row

from oam.auth.credentials import AuthorizedUser
from oam.contracts.memory import (
    MAX_MEMORY_OFFSET,
    MAX_MEMORY_PAGE_SIZE,
    MEMORY_KIND_BY_TYPE,
    MEMORY_TYPE_BY_KIND,
    MemoryCategory,
    MemoryKind,
    MemorySourceRole,
    MemoryType,
    insight_title,
)
from oam.db.context import bind_user
from oam.db.eligibility import (
    ELIGIBLE_PASSAGE_UNITS,
    ELIGIBLE_SUPPORT,
    ELIGIBLE_UNITS,
    ELIGIBLE_UNITS_CANDIDATE_NO_INSIGHTS,
    INSPECTABLE_PASSAGE,
    SUPPORT_CITATION_FIELDS,
)
from oam.db.inspection_relationships import list_memory_entities, memory_connections
from oam.profiles.resources import map_profile_data, public_profile_data_support
from oam.resources.originals import filename_title, stored_resource_indexing_mode, url_filename

INSPECTION_PAGE_SIZE = 50
RESOURCE_PASSAGE_LIMIT = 200

# Collection operations keep an envelope as their source version. The imported
# documents have their own source versions and are the Resources to browse.
RESOURCE_ORIGINAL_VERSION = """NOT EXISTS (
    SELECT 1 FROM operations archive
    WHERE (archive.tenant_id,archive.user_id,archive.source_id,archive.source_version)=
          (v.tenant_id,v.user_id,v.source_id,v.source_version)
      AND archive.kind='import_collection')"""

# The accepted Resource metadata is stored as evidence with no derived passages.
RESOURCE_METADATA_EVIDENCE = """e.status='active' AND NOT EXISTS (
    SELECT 1 FROM passages p WHERE (p.tenant_id,p.user_id,p.evidence_id)=
    (e.tenant_id,e.user_id,e.evidence_id))"""

_RESOURCE_METADATA = f"""
    SELECT CASE WHEN pg_input_is_valid(e.content_text,'jsonb')
                THEN e.content_text::jsonb END FROM evidence e
    WHERE (e.tenant_id,e.user_id,e.source_id,e.source_version)=
          ({{row}}.tenant_id,{{row}}.user_id,{{row}}.resource_id,{{row}}.active_version)
      AND {RESOURCE_METADATA_EVIDENCE}
    ORDER BY e.evidence_id LIMIT 1"""

_RESOURCE_PASSAGES = """
    FROM passages passage JOIN evidence e USING(tenant_id,user_id,evidence_id)
    WHERE (e.tenant_id,e.user_id,e.source_id,e.source_version)=
          ({row}.tenant_id,{row}.user_id,{row}.resource_id,{row}.active_version)
      AND e.status='active' AND passage.visible_to IS NULL"""

_LATEST_RESOURCE_OPERATION = """
    SELECT operation_id,status,stage_state FROM operations
    WHERE (tenant_id,user_id,source_id,source_version)=
          ({row}.tenant_id,{row}.user_id,{row}.resource_id,{row}.active_version)
      AND kind=CASE WHEN {row}.input_role='profile_resource' THEN 'index_profile_resource'
                    ELSE 'index_resource' END
    ORDER BY created_at DESC,operation_id DESC LIMIT 1"""

EVIDENCE_PREVIEW_CHARS = 240
_EVIDENCE_PAGE = f"""
WITH candidates AS (
    SELECT s.tenant_id,s.user_id,s.source_id,s.active_version,s.created_at,u.unit_id,u.passage_id,
           (u.locator->>'message_index')::int AS message_index,
           (u.locator->>'passage_index')::int AS passage_index,
           u.locator->>'role' AS role,
           CASE WHEN %(query)s::text='' OR s.source_id=%(query)s THEN NULL
                ELSE strpos(lower(u.content_text),lower(%(query)s)) END AS hit
    FROM ({ELIGIBLE_PASSAGE_UNITS}) u
    JOIN sources s USING (tenant_id,user_id,source_id)
    WHERE u.kind='passage' AND u.origin='memory' AND s.active_version=u.source_version
), matched AS (
    SELECT DISTINCT ON (source_id,active_version) *
    FROM candidates WHERE hit IS NULL OR hit>0
    ORDER BY source_id,active_version,
             CASE WHEN hit IS NULL AND role='user' THEN 0 ELSE 1 END,
             message_index,passage_index,passage_id
), boundary AS (
    SELECT created_at FROM matched WHERE source_id=%(after)s::text
    UNION ALL SELECT NULL WHERE %(after)s::text IS NULL
), page AS (
    SELECT m.* FROM matched m CROSS JOIN boundary b
    WHERE b.created_at IS NULL OR (m.created_at,m.source_id)<(b.created_at,%(after)s)
    ORDER BY m.created_at DESC,m.source_id DESC LIMIT %(take)s
), counts AS (
    SELECT sp.source_id,count(DISTINCT sp.memory_id) AS memory_count
    FROM page JOIN ({ELIGIBLE_SUPPORT}) sp USING (tenant_id,user_id,source_id)
    JOIN ({ELIGIBLE_UNITS_CANDIDATE_NO_INSIGHTS}) f USING (tenant_id,user_id,memory_id)
    WHERE f.kind='fact'
    GROUP BY sp.source_id
)
SELECT page.source_id,page.active_version,page.created_at,page.passage_id,
       page.message_index,page.role,
       substr(u.content_text,greatest(1,least(
           coalesce(page.hit,1)-greatest(0,%(width)s-length(%(query)s))/2,
           length(u.content_text)-%(width)s+1)),%(width)s) AS preview,
       coalesce(counts.memory_count,0) AS memory_count
FROM boundary LEFT JOIN page ON true
LEFT JOIN search_units u USING (tenant_id,user_id,unit_id)
LEFT JOIN counts ON counts.source_id=page.source_id
ORDER BY page.created_at DESC,page.source_id DESC
"""

# Use the same time for backfilled records, cursor boundaries and displayed rows.
_MEMORY_SOURCE_JOIN = "LEFT JOIN sources s USING (tenant_id,user_id,source_id)"
_MEMORY_SOURCE_TIME = "COALESCE(u.source_created_at,s.created_at)"
_MEMORY_DISPLAY_TIME = f"COALESCE(u.mentioned_at,{_MEMORY_SOURCE_TIME},u.created_at)"

_MEMORY_ITEMS = f"""
SELECT u.unit_id,u.kind,u.memory_id,u.insight_id,u.insight_revision,
       i.subtype,m.category,u.origin,u.content_text AS text,
       u.locator - 'related_existing_ids' - 'name_change' AS locator,u.created_at,u.mentioned_at,
       {_MEMORY_SOURCE_TIME} AS source_created_at,{_MEMORY_DISPLAY_TIME} AS display_time,
       (SELECT min(lower(t.time_span)) FROM unit_times t
        WHERE (t.tenant_id,t.user_id,t.unit_id)=(u.tenant_id,u.user_id,u.unit_id)
          AND t.role='event') AS occurred_start,
       COALESCE((SELECT jsonb_agg({SUPPORT_CITATION_FIELDS} || jsonb_build_object(
           'source_id',e.source_id,'source_version',e.source_version,
           'evidence_id',sp.evidence_id,'passage_id',sp.passage_id,'span',sp.span)
           ORDER BY e.source_id,sp.passage_id)
           FROM support sp JOIN evidence e USING(tenant_id,user_id,evidence_id)
           WHERE sp.tenant_id=u.tenant_id AND sp.user_id=u.user_id
           AND sp.memory_id=ANY(CASE WHEN u.kind='insight' THEN
               ARRAY(SELECT memory_id FROM insight_support isp
                     WHERE isp.tenant_id=u.tenant_id AND isp.user_id=u.user_id
                     AND isp.insight_id=u.insight_id
                     AND isp.insight_revision=u.insight_revision)
               ELSE ARRAY[u.memory_id] END)), '[]'::jsonb) AS citations,
       COALESCE((SELECT jsonb_agg(jsonb_build_object(
           'memory_id',isp.memory_id,'support_revision',isp.support_revision)
           ORDER BY isp.memory_id)
           FROM insight_support isp WHERE isp.tenant_id=u.tenant_id
           AND isp.user_id=u.user_id AND isp.insight_id=u.insight_id
           AND isp.insight_revision=u.insight_revision), '[]'::jsonb) AS supports,
       ARRAY(SELECT DISTINCT isp.insight_id FROM insight_support isp
             JOIN ({ELIGIBLE_UNITS}) parent ON (parent.tenant_id,parent.user_id,parent.insight_id,
                 parent.insight_revision)=(isp.tenant_id,isp.user_id,isp.insight_id,isp.insight_revision)
             WHERE isp.tenant_id=u.tenant_id AND isp.user_id=u.user_id
             AND isp.memory_id=u.memory_id AND parent.kind='insight'
             ORDER BY isp.insight_id) AS affected_insight_ids
FROM selected u {_MEMORY_SOURCE_JOIN}
LEFT JOIN memories m ON
    (m.tenant_id,m.user_id,m.memory_id)=(u.tenant_id,u.user_id,u.memory_id)
LEFT JOIN insights i ON
    (i.tenant_id,i.user_id,i.insight_id,i.revision)=
    (u.tenant_id,u.user_id,u.insight_id,u.insight_revision)
"""


class MemoryNotFound(LookupError):
    """The requested typed learned record is not currently readable."""


class SourcePolicyChanged(RuntimeError):
    """Current source policy changed while an inspection response was assembled."""


class SourceInspector:
    @staticmethod
    def _admit(connection, authority: AuthorizedUser) -> int:
        if not authority.allows("memory:read"):
            raise PermissionError("memory:read is required")
        bind_user(connection.cursor(), authority)
        row = connection.execute(
            "SELECT policy_epoch FROM users WHERE tenant_id=%s AND user_id=%s AND state='active'",
            (authority.tenant_id, authority.user_id),
        ).fetchone()
        if row is None:
            raise PermissionError("user is unavailable")
        return int(row[0])

    @staticmethod
    def _check_policy(connection, authority: AuthorizedUser, admitted_epoch: int) -> None:
        row = connection.execute(
            "SELECT policy_epoch FROM users WHERE tenant_id=%s AND user_id=%s "
            "AND state='active' FOR SHARE",
            (authority.tenant_id, authority.user_id),
        ).fetchone()
        if row is None or row[0] != admitted_epoch:
            raise SourcePolicyChanged("source policy changed during inspection")

    @staticmethod
    def _collection_row(item: dict, input_role: str, metadata: dict | None = None) -> dict:
        item.pop("resource_type", None)
        if input_role == "profile_resource":
            item.pop("labels", None)
            item.pop("title", None)
            item["profile_data_id"] = item.pop("resource_id")
        elif item["title"] is None:
            # Keep NULL in storage so the worker can still publish a generated title.
            metadata = metadata if isinstance(metadata, dict) else {}
            filename = metadata.get("filename")
            if filename == "document":
                # Pasted text and pathless URLs use a synthetic name in the stored metadata.
                if metadata.get("source_url"):
                    if not metadata.get("collection_source") and not url_filename(
                        metadata["source_url"]
                    ):
                        filename = None
                elif item["media_type"] == "text/plain" and not metadata.get("file_upload"):
                    filename = None
            item["title"] = filename_title(filename, item["resource_id"])
        return item

    def list_resources(
        self,
        connection,
        authority: AuthorizedUser,
        *,
        after: str | None,
        input_role: str = "evidence_resource",
        labels: list[str] | None = None,
        query: str | None = None,
        file_type: str | None = None,
        status: str | None = None,
    ) -> dict:
        query = query.strip() or None if query is not None else None
        newest_first = input_role == "evidence_resource"
        order = "added_at DESC,resource_id DESC" if newest_first else "resource_id"
        boundary = (
            "(%s::timestamptz IS NULL OR (added_at,resource_id)<(%s::timestamptz,%s))"
            if newest_first
            else "resource_id>%s"
        )
        with connection.transaction():
            epoch = self._admit(connection, authority)
            cursor_time = None
            if newest_first and after:
                cursor_row = connection.execute(
                    "SELECT created_at FROM sources WHERE tenant_id=%s AND user_id=%s "
                    "AND input_role=%s AND source_id=%s",
                    (authority.tenant_id, authority.user_id, input_role, after),
                ).fetchone()
                if cursor_row is None:
                    raise ValueError("invalid resource cursor")
                cursor_time = cursor_row[0]
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    "WITH available AS MATERIALIZED ("
                    "SELECT s.tenant_id,s.user_id,s.source_id AS resource_id,"
                    "s.resource_type,s.active_version,s.labels,s.title,"
                    "s.created_at AS added_at,v.received_at,"
                    "v.media_type,v.byte_length,encode(v.content_sha256,'hex') AS sha256,"
                    "s.input_role "
                    "FROM sources s JOIN source_versions v ON "
                    "(v.tenant_id,v.user_id,v.source_id,v.source_version)="
                    "(s.tenant_id,s.user_id,s.source_id,s.active_version) "
                    "WHERE s.tenant_id=%s AND s.user_id=%s AND s.status='active' "
                    f"AND s.input_role=%s AND v.status='active' AND {RESOURCE_ORIGINAL_VERSION}),"
                    "filtered AS (SELECT a.* FROM available a WHERE a.labels @> %s::text[] "
                    "AND (%s::text IS NULL OR %s=CASE "
                    "WHEN a.media_type='application/pdf' THEN 'pdf' "
                    "WHEN starts_with(a.media_type,'text/') THEN 'text' "
                    "WHEN starts_with(a.media_type,'image/') THEN 'image' "
                    "WHEN starts_with(a.media_type,'audio/') THEN 'audio' ELSE 'other' END) "
                    "AND (%s::text IS NULL OR %s=(SELECT status FROM "
                    f"({_LATEST_RESOURCE_OPERATION.format(row='a')}) latest)) "
                    "AND (%s::text IS NULL OR strpos(lower(a.title),lower(%s))>0 "
                    f"OR strpos(lower(({_RESOURCE_METADATA.format(row='a')})->>'filename'),"
                    "lower(%s))>0 "
                    f"OR EXISTS (SELECT 1 {_RESOURCE_PASSAGES.format(row='a')} "
                    "AND (passage.passage_id=%s OR "
                    "strpos(lower(passage.normalized_text),lower(%s))>0)))),"
                    # Look ahead by one ID, then fetch passage counts only for the returned page.
                    f"matches AS (SELECT * FROM filtered WHERE {boundary} "
                    f"ORDER BY {order} LIMIT %s),"
                    f"page AS (SELECT *,lead(resource_id) OVER (ORDER BY {order}) AS next_id "
                    f"FROM matches ORDER BY {order} LIMIT %s) "
                    "SELECT totals.updated_at,(SELECT count(*) FROM filtered) AS total,"
                    "p.resource_id,p.resource_type,p.active_version,"
                    "p.added_at,p.next_id,CASE WHEN p.input_role='evidence_resource' THEN "
                    f"(SELECT count(*) {_RESOURCE_PASSAGES.format(row='p')}) END AS passage_count,"
                    "p.media_type,p.byte_length,p.sha256,p.labels,p.title,"
                    "CASE WHEN p.title IS NULL AND p.input_role='evidence_resource' THEN ("
                    f"{_RESOURCE_METADATA.format(row='p')}) END AS metadata,"
                    "o.operation_id,o.status AS operation_status,o.stage_state "
                    "FROM (SELECT max(received_at) AS updated_at FROM available) totals "
                    "LEFT JOIN page p ON true "
                    f"LEFT JOIN LATERAL ({_LATEST_RESOURCE_OPERATION.format(row='p')}) o ON true "
                    f"ORDER BY {order}",
                    (
                        authority.tenant_id,
                        authority.user_id,
                        input_role,
                        labels or [],
                        file_type,
                        file_type,
                        status,
                        status,
                        query,
                        query,
                        query,
                        query,
                        query,
                        *((cursor_time, cursor_time, after) if newest_first else (after or "",)),
                        INSPECTION_PAGE_SIZE + 1,
                        INSPECTION_PAGE_SIZE,
                    ),
                )
                rows = cursor.fetchall()
            items = []
            for row in rows:
                if row["resource_id"] is None:
                    continue
                item = self._collection_row(self._resource_row(row), input_role, row["metadata"])
                if input_role == "evidence_resource":
                    item.update(added_at=row["added_at"], passage_count=row["passage_count"])
                items.append(item)
            self._check_policy(connection, authority, epoch)
            return {
                "items": items,
                **({"total": rows[0]["total"]} if input_role == "evidence_resource" else {}),
                "updated_at": rows[0]["updated_at"],
                "next_after": rows[-1]["resource_id"] if rows[-1]["next_id"] is not None else None,
                "policy_epoch": epoch,
            }

    def get_resource(
        self,
        connection,
        authority: AuthorizedUser,
        resource_id: str,
        *,
        input_role: str = "evidence_resource",
        page: int | None = None,
    ) -> dict | None:
        with connection.transaction():
            epoch = self._admit(connection, authority)
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    "SELECT s.source_id AS resource_id,s.resource_type,s.active_version,"
                    "s.labels,s.title,v.media_type,v.byte_length,"
                    "encode(v.content_sha256,'hex') AS sha256,"
                    "o.operation_id,o.status AS operation_status,o.stage_state "
                    "FROM sources s JOIN source_versions v ON "
                    "(v.tenant_id,v.user_id,v.source_id,v.source_version)="
                    "(s.tenant_id,s.user_id,s.source_id,s.active_version) "
                    "LEFT JOIN LATERAL (SELECT operation_id,status,stage_state FROM operations "
                    "WHERE tenant_id=s.tenant_id AND user_id=s.user_id AND source_id=s.source_id "
                    "AND source_version=s.active_version "
                    "AND kind IN ('index_resource','index_profile_resource') "
                    "ORDER BY created_at DESC,operation_id DESC LIMIT 1) o ON true "
                    "WHERE s.tenant_id=%s AND s.user_id=%s AND s.source_id=%s "
                    "AND s.status='active' "
                    "AND s.input_role=%s "
                    "AND v.status='active'",
                    (authority.tenant_id, authority.user_id, resource_id, input_role),
                )
                row = cursor.fetchone()
            if row is None:
                self._check_policy(connection, authority, epoch)
                return None
            details = self._resource_row(row)
            version = details["active_version"]
            if details["resource_type"] == "profile":
                original = connection.execute(
                    "SELECT original_bytes FROM source_versions WHERE tenant_id=%s "
                    "AND user_id=%s AND source_id=%s AND source_version=%s "
                    "AND status='active'",
                    (authority.tenant_id, authority.user_id, resource_id, version),
                ).fetchone()
                if original is None:
                    raise SourcePolicyChanged("Profile Data changed during inspection")
                profile_resource = json.loads(bytes(original[0]))
                details["subtype"] = profile_resource["subtype"]
                details["mapped_fields"] = [
                    asdict(field)
                    for field in map_profile_data(profile_resource, resource_version=version)
                ]
                for field in details["mapped_fields"]:
                    field["support"] = public_profile_data_support(field["support"])
                self._check_policy(connection, authority, epoch)
                return self._collection_row(details, input_role)
            if details["media_type"] == "text/plain":
                images = connection.execute(
                    "SELECT path FROM resource_markdown_images WHERE tenant_id=%s AND user_id=%s "
                    "AND source_id=%s AND source_version=%s ORDER BY path",
                    (authority.tenant_id, authority.user_id, resource_id, version),
                ).fetchall()
                if images:
                    details["markdown_images"] = [image[0] for image in images]
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    "SELECT p.passage_id,p.locator,p.normalized_text AS text "
                    "FROM passages p JOIN evidence e USING(tenant_id,user_id,evidence_id) "
                    "CROSS JOIN LATERAL (SELECT COALESCE(p.locator->'page',p.locator->'slide') "
                    "AS page_number) position "
                    "WHERE e.tenant_id=%s AND e.user_id=%s AND e.source_id=%s "
                    "AND e.source_version=%s AND e.status='active' AND p.visible_to IS NULL "
                    "AND (%s::numeric IS NULL OR page_number=to_jsonb(%s::numeric)) "
                    "ORDER BY page_number, "
                    "CASE WHEN page_number IS NOT NULL THEN p.locator->'block_ordinal' END, "
                    "CASE WHEN page_number IS NOT NULL THEN p.locator->'start' END, "
                    "CASE WHEN page_number IS NOT NULL THEN p.locator->'image' END, "
                    "CASE WHEN page_number IS NULL THEN "
                    "substring(p.locator->>'block' FROM '^text:([0-9]+)$')::numeric END, "
                    "p.passage_id LIMIT %s",
                    (
                        authority.tenant_id,
                        authority.user_id,
                        resource_id,
                        version,
                        page,
                        page,
                        RESOURCE_PASSAGE_LIMIT + 1,
                    ),
                )
                passages = cursor.fetchall()
            details["passages"] = [dict(item) for item in passages[:RESOURCE_PASSAGE_LIMIT]]
            details["passages_truncated"] = len(passages) > RESOURCE_PASSAGE_LIMIT
            metadata = connection.execute(
                "SELECT e.content_text FROM evidence e WHERE e.tenant_id=%s AND e.user_id=%s "
                "AND e.source_id=%s AND e.source_version=%s "
                f"AND {RESOURCE_METADATA_EVIDENCE} "
                "ORDER BY e.evidence_id LIMIT 1",
                (authority.tenant_id, authority.user_id, resource_id, version),
            ).fetchone()
            if metadata is not None and metadata[0] is not None:
                try:
                    stored = json.loads(metadata[0])
                    if isinstance(stored, dict) and "indexing_mode" in stored:
                        stored["indexing_mode"] = stored_resource_indexing_mode(
                            stored["indexing_mode"]
                        )
                    details["metadata"] = stored
                except (TypeError, ValueError):
                    details["metadata"] = None
            self._check_policy(connection, authority, epoch)
            return self._collection_row(details, input_role, details.get("metadata"))

    def get_original(
        self,
        connection,
        authority: AuthorizedUser,
        resource_id: str,
        *,
        input_role: str = "evidence_resource",
        expected_version: int | None = None,
        markdown_path: str | None = None,
    ) -> tuple[bytes, str] | None:
        with connection.transaction():
            epoch = self._admit(connection, authority)
            select = "SELECT v.original_bytes,v.media_type "
            join = ""
            params: tuple[str, ...] = ()
            if markdown_path is not None:
                if expected_version is None or input_role != "evidence_resource":
                    raise ValueError("Markdown image requires a Resource revision")
                select = "SELECT i.original_bytes,i.media_type "
                join = (
                    "JOIN resource_markdown_images i ON "
                    "(i.tenant_id,i.user_id,i.source_id,i.source_version)="
                    "(v.tenant_id,v.user_id,v.source_id,v.source_version) AND i.path=%s "
                )
                params = (markdown_path,)
            row = connection.execute(
                select + "FROM sources s JOIN source_versions v "
                "ON (v.tenant_id,v.user_id,v.source_id,v.source_version)="
                "(s.tenant_id,s.user_id,s.source_id,s.active_version) "
                + join
                + "WHERE s.tenant_id=%s AND s.user_id=%s AND s.source_id=%s "
                "AND s.status='active' "
                "AND s.input_role=%s "
                "AND v.status='active' AND (%s::integer IS NULL OR s.active_version=%s)",
                (
                    *params,
                    authority.tenant_id,
                    authority.user_id,
                    resource_id,
                    input_role,
                    expected_version,
                    expected_version,
                ),
            ).fetchone()
            self._check_policy(connection, authority, epoch)
            return None if row is None else (bytes(row[0]), str(row[1]))

    def get_interaction(self, connection, authority: AuthorizedUser, source_id: str) -> dict | None:
        with connection.transaction():
            epoch = self._admit(connection, authority)
            row = connection.execute(
                "SELECT s.active_version,v.original_bytes,v.byte_length,"
                "encode(v.content_sha256,'hex') FROM sources s JOIN source_versions v ON "
                "(v.tenant_id,v.user_id,v.source_id,v.source_version)="
                "(s.tenant_id,s.user_id,s.source_id,s.active_version) "
                "WHERE s.tenant_id=%s AND s.user_id=%s AND s.source_id=%s "
                "AND s.status='active' AND s.input_role='interaction' AND v.status='active'",
                (authority.tenant_id, authority.user_id, source_id),
            ).fetchone()
            if row is None:
                self._check_policy(connection, authority, epoch)
                return None
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    "SELECT p.passage_id,p.locator,p.normalized_text AS text "
                    "FROM passages p JOIN evidence e USING(tenant_id,user_id,evidence_id) "
                    "WHERE e.tenant_id=%s AND e.user_id=%s AND e.source_id=%s "
                    "AND e.source_version=%s AND e.status='active' "
                    f"AND {INSPECTABLE_PASSAGE} "
                    "AND p.visible_to IS NULL ORDER BY p.passage_id LIMIT %s",
                    (
                        authority.tenant_id,
                        authority.user_id,
                        source_id,
                        row[0],
                        RESOURCE_PASSAGE_LIMIT + 1,
                    ),
                )
                passages = cursor.fetchall()
            self._check_policy(connection, authority, epoch)
            return {
                "source_id": source_id,
                "active_version": row[0],
                "byte_length": row[2],
                "sha256": row[3],
                "original": json.loads(bytes(row[1])),
                "passages": [dict(item) for item in passages[:RESOURCE_PASSAGE_LIMIT]],
                "passages_truncated": len(passages) > RESOURCE_PASSAGE_LIMIT,
                "policy_epoch": epoch,
            }

    def search_evidence(
        self, connection, authority: AuthorizedUser, *, query: str, after: str | None, limit: int
    ) -> dict:
        with connection.transaction():
            epoch = self._admit(connection, authority)
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    _EVIDENCE_PAGE,
                    {
                        "query": query,
                        "after": after,
                        "take": limit + 1,
                        "width": EVIDENCE_PREVIEW_CHARS,
                    },
                )
                rows = cursor.fetchall()
            self._check_policy(connection, authority, epoch)
            # A valid boundary always returns a row, even for an empty page.
            if not rows:
                raise ValueError("invalid evidence cursor")
            items = rows[:limit] if rows[0]["source_id"] is not None else []
            return {
                "items": items,
                "next_after": items[-1]["source_id"] if len(rows) > limit else None,
                "policy_epoch": epoch,
            }

    def list_memories(
        self,
        connection,
        authority: AuthorizedUser,
        *,
        after: str | None,
        memory_type: MemoryType | None = None,
        category: MemoryCategory | None = None,
        source_role: MemorySourceRole | None = None,
        source_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict:
        page_size = INSPECTION_PAGE_SIZE if limit is None else limit
        if not 1 <= page_size <= MAX_MEMORY_PAGE_SIZE or not 0 <= offset <= MAX_MEMORY_OFFSET:
            raise ValueError("invalid memory page bounds")
        if (memory_type is not None and memory_type not in MEMORY_KIND_BY_TYPE) or (
            after and offset
        ):
            raise ValueError("invalid memory type or mixed pagination")
        if category is not None and category not in ("fact", "preference", "experience"):
            raise ValueError("invalid memory category")
        kind = None if memory_type is None else MEMORY_KIND_BY_TYPE[memory_type]
        with connection.transaction():
            epoch = self._admit(connection, authority)
            cursor_time = None
            if after:
                cursor_row = connection.execute(
                    f"SELECT {_MEMORY_DISPLAY_TIME} FROM search_units u {_MEMORY_SOURCE_JOIN} "
                    "WHERE u.tenant_id=%s AND u.user_id=%s AND u.unit_id=%s",
                    (authority.tenant_id, authority.user_id, after),
                ).fetchone()
                if cursor_row is None:
                    raise ValueError("invalid memory cursor")
                cursor_time = cursor_row[0]
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    f"WITH eligible AS NOT MATERIALIZED ({ELIGIBLE_UNITS}) "
                    ",filtered AS MATERIALIZED ("
                    "SELECT u.tenant_id,u.user_id,u.unit_id,u.created_at,"
                    f"{_MEMORY_DISPLAY_TIME} AS display_time FROM eligible u {_MEMORY_SOURCE_JOIN} "
                    "WHERE u.kind IN ('fact','insight') AND (%s::text IS NULL OR u.kind=%s) "
                    "AND (%s::text IS NULL OR (u.kind='fact' AND u.locator->>'role'=%s)) "
                    "AND (%s::text IS NULL OR EXISTS (SELECT 1 FROM memories m "
                    "WHERE (m.tenant_id,m.user_id,m.memory_id)="
                    "(u.tenant_id,u.user_id,u.memory_id) "
                    "AND m.category=%s)) "
                    "AND (%s::text IS NULL OR (u.kind='fact' AND EXISTS ("
                    f"SELECT 1 FROM ({ELIGIBLE_SUPPORT}) support WHERE "
                    "(support.tenant_id,support.user_id,support.memory_id)="
                    "(u.tenant_id,u.user_id,u.memory_id) "
                    "AND support.source_id=%s)))),"
                    "page AS (SELECT tenant_id,user_id,unit_id FROM filtered "
                    "WHERE (%s::timestamptz IS NULL OR "
                    "(display_time,unit_id)<(%s::timestamptz,%s)) "
                    "ORDER BY display_time DESC,unit_id DESC LIMIT %s OFFSET %s),"
                    "selected AS (SELECT u.* FROM page JOIN search_units u "
                    "USING(tenant_id,user_id,unit_id)) "
                    "SELECT totals.total,totals.updated_at,item.* FROM "
                    "(SELECT count(*) AS total,max(created_at) AS updated_at FROM filtered) "
                    f"totals LEFT JOIN LATERAL ({_MEMORY_ITEMS}) item ON true "
                    "ORDER BY item.display_time DESC,item.unit_id DESC",
                    (
                        kind,
                        kind,
                        source_role,
                        source_role,
                        category,
                        category,
                        source_id,
                        source_id,
                        cursor_time,
                        cursor_time,
                        after or "",
                        page_size + 1,
                        offset,
                    ),
                )
                rows = cursor.fetchall()
            total = rows[0]["total"]
            records = [
                {k: v for k, v in row.items() if k not in {"total", "updated_at"}}
                for row in rows
                if row["unit_id"]
            ]
            items = records[:page_size]
            entities_by_unit = list_memory_entities(
                connection, [item["unit_id"] for item in items if item["kind"] == "fact"]
            )
            for item in items:
                item["memory_type"] = MEMORY_TYPE_BY_KIND[item["kind"]]
                if item["kind"] == "insight":
                    item["title"] = insight_title(item["locator"], item["text"])
                else:
                    item["entities"] = entities_by_unit.get(item["unit_id"], [])
            has_more = len(records) > page_size
            self._check_policy(connection, authority, epoch)
            return {
                "items": items,
                "total": total,
                "updated_at": rows[0]["updated_at"],
                "limit": page_size,
                "offset": None if after else offset,
                "next_offset": offset + page_size if has_more and not after else None,
                "next_after": items[-1]["unit_id"] if has_more else None,
                "policy_epoch": epoch,
            }

    def get_memory(
        self,
        connection,
        authority: AuthorizedUser,
        memory_id: str,
        *,
        kind: MemoryKind,
    ) -> dict | None:
        if kind not in ("fact", "insight"):
            raise ValueError("invalid memory kind")
        identity_column = "memory_id" if kind == "fact" else "insight_id"
        with connection.transaction():
            epoch = self._admit(connection, authority)
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    f"WITH eligible AS NOT MATERIALIZED ({ELIGIBLE_UNITS}),"
                    "selected AS (SELECT * FROM eligible WHERE kind=%s "
                    f"AND {identity_column}=%s) {_MEMORY_ITEMS}",
                    (kind, memory_id),
                )
                row = cursor.fetchone()
            if row is not None:
                if kind == "insight":
                    row["title"] = insight_title(row["locator"], row["text"])
                row.update(memory_connections(connection, row))
            self._check_policy(connection, authority, epoch)
            return (
                None
                if row is None
                else {**row, "memory_type": MEMORY_TYPE_BY_KIND[kind], "policy_epoch": epoch}
            )

    @staticmethod
    def _resource_row(row) -> dict:
        state = row["stage_state"] or {}
        return {
            "labels": row["labels"],
            "title": row["title"],
            "resource_id": row["resource_id"],
            "resource_type": row["resource_type"],
            "active_version": row["active_version"],
            "media_type": row["media_type"],
            "byte_length": row["byte_length"],
            "sha256": row["sha256"],
            "operation_id": row["operation_id"],
            "operation_status": row["operation_status"],
            "source_searchable": state.get("source_searchable", False),
            "abstract_status": state.get("abstract_state", "pending"),
            "abstract": state.get("abstract") if state.get("abstract_state") == "current" else None,
        }
