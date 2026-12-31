"""Read currently eligible, source-backed inputs for an explicit Profile refresh."""

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Any

from psycopg.rows import dict_row

from oam.auth.credentials import AuthorizedUser
from oam.db.context import bind_user
from oam.db.eligibility import ELIGIBLE_SUPPORT, ELIGIBLE_UNITS
from oam.profiles.resources import map_profile_data

PROFILE_INPUT_SCHEMA_VERSION = 8
MAX_PROMPT_UNITS = 64
REFILL_LOOKAHEAD = 96
MAX_PASSAGES_PER_MEMORY = 4
MAX_PASSAGES_PER_UNIT = 8
MAX_FACT_TEXT_CHARS = 2000
MAX_PASSAGE_TEXT_CHARS = 1000

# A generated Profile is a description of the user. Exclude other subjects
# even when the supplied unit is an Insight synthesizing several L1 facts.
PROFILE_UNIT_FILTER = """
u.origin='memory' AND u.kind IN ('fact','insight')
AND NOT EXISTS (
    SELECT 1 FROM support sp
    WHERE (sp.tenant_id,sp.user_id)=(u.tenant_id,u.user_id)
      AND sp.support_kind='subject'
      AND COALESCE(sp.span->>'subject_scope','')<>'self'
      AND (sp.memory_id=u.memory_id OR EXISTS (
          SELECT 1 FROM insight_support isp
          WHERE (isp.tenant_id,isp.user_id,isp.insight_id,isp.insight_revision,isp.memory_id)=
                (u.tenant_id,u.user_id,u.insight_id,u.insight_revision,sp.memory_id)
      ))
)
""".strip()

ELIGIBLE_PROFILE_UNITS_SQL = f"""
/* profile:eligible */
WITH eligible AS NOT MATERIALIZED ({ELIGIBLE_UNITS})
SELECT u.unit_id,u.kind,u.origin,u.memory_id,u.insight_id,u.insight_revision,
       i.subtype AS insight_subtype,u.content_text
FROM eligible u
LEFT JOIN insights i ON
  (i.tenant_id,i.user_id,i.insight_id,i.revision)=
  (u.tenant_id,u.user_id,u.insight_id,u.insight_revision)
WHERE {PROFILE_UNIT_FILTER}
ORDER BY u.kind,u.unit_id
""".strip()

ACTIVE_PROFILE_RESOURCES_SQL = """
/* profile:resources */
SELECT s.source_id,sv.source_version,sv.media_type,sv.original_bytes
FROM sources s
JOIN source_versions sv ON
  (sv.tenant_id,sv.user_id,sv.source_id,sv.source_version)=
  (s.tenant_id,s.user_id,s.source_id,s.active_version)
WHERE s.tenant_id=%s AND s.user_id=%s
  AND s.input_role='profile_resource' AND s.resource_type='profile'
  AND s.status='active' AND sv.status='active'
ORDER BY s.source_id
""".strip()

PROFILE_SOURCE_SCOPE_SQL = """
/* profile:source_scope */
SELECT input_role,source_id,active_version
FROM sources
WHERE tenant_id=%s AND user_id=%s AND status='active'
  AND input_role IN ('interaction','profile_resource')
ORDER BY input_role,source_id
""".strip()

PENDING_PROFILE_INPUTS_SQL = """
/* profile:pending */
SELECT DISTINCT s.source_id,s.active_version AS source_version,
  CASE
    WHEN EXISTS (
      SELECT 1 FROM l2_batch_members bm JOIN users bu USING(tenant_id,user_id)
      WHERE (bm.tenant_id,bm.user_id,bm.source_id,bm.source_version)=
            (s.tenant_id,s.user_id,s.source_id,s.active_version)
        AND bm.generation_id=bu.index_generation_id AND bm.status='pending'
    ) THEN 'pending'
    WHEN EXISTS (
      SELECT 1 FROM l2_batch_members bm JOIN users bu USING(tenant_id,user_id)
      WHERE (bm.tenant_id,bm.user_id,bm.source_id,bm.source_version)=
            (s.tenant_id,s.user_id,s.source_id,s.active_version)
        AND bm.generation_id=bu.index_generation_id AND bm.status='failed'
    ) THEN 'failed'
    WHEN EXISTS (
      SELECT 1 FROM operations o JOIN work_units w
        USING(tenant_id,user_id,operation_id)
      WHERE (o.tenant_id,o.user_id,o.source_id,o.source_version)=
            (s.tenant_id,s.user_id,s.source_id,s.active_version)
        AND o.kind IN ('index_interaction','consolidate')
        AND o.status IN ('accepted','running')
        AND w.status IN ('queued','running','retry_wait')
    ) THEN 'pending'
    WHEN EXISTS (
      SELECT 1 FROM operations o JOIN work_units w
        USING(tenant_id,user_id,operation_id)
      WHERE (o.tenant_id,o.user_id,o.source_id,o.source_version)=
            (s.tenant_id,s.user_id,s.source_id,s.active_version)
        AND o.kind='consolidate'
        AND w.status IN ('failed_terminal','cancelled')
    ) THEN 'failed'
    WHEN EXISTS (
      SELECT 1 FROM operations o JOIN work_units w
        USING(tenant_id,user_id,operation_id)
      WHERE (o.tenant_id,o.user_id,o.source_id,o.source_version)=
            (s.tenant_id,s.user_id,s.source_id,s.active_version)
        AND o.kind='index_interaction'
        AND w.status IN ('failed_terminal','cancelled')
    ) THEN 'blocked'
    ELSE 'pending'
  END AS coverage_state
FROM sources s
JOIN source_versions sv ON
  (sv.tenant_id,sv.user_id,sv.source_id,sv.source_version)=
  (s.tenant_id,s.user_id,s.source_id,s.active_version)
LEFT JOIN evidence e ON
  (e.tenant_id,e.user_id,e.source_id,e.source_version)=
  (s.tenant_id,s.user_id,s.source_id,s.active_version)
  AND e.status='active' AND e.learning_eligible
WHERE s.tenant_id=%s AND s.user_id=%s
  AND s.input_role='interaction' AND s.status='active' AND sv.status='active'
  AND (e.evidence_id IS NOT NULL OR EXISTS (
    SELECT 1 FROM operations o JOIN work_units w
      USING(tenant_id,user_id,operation_id)
    WHERE (o.tenant_id,o.user_id,o.source_id,o.source_version)=
          (s.tenant_id,s.user_id,s.source_id,s.active_version)
      AND o.kind='index_interaction'
      AND w.status IN ('queued','running','retry_wait','failed_terminal','cancelled')
  ))
  AND NOT EXISTS (
    SELECT 1 FROM operations o
    JOIN work_units w ON
      (w.tenant_id,w.user_id,w.operation_id)=(o.tenant_id,o.user_id,o.operation_id)
    WHERE (o.tenant_id,o.user_id,o.source_id,o.source_version)=
          (s.tenant_id,s.user_id,s.source_id,s.active_version)
      AND o.status='succeeded'
      AND ((%s AND o.kind IN ('index_interaction','consolidate')
      AND o.stage_state->>'insights_ready'='true' AND NOT EXISTS (
        SELECT 1 FROM l2_batch_members bm JOIN users bu USING(tenant_id,user_id)
        WHERE (bm.tenant_id,bm.user_id,bm.source_id,bm.source_version)=
              (o.tenant_id,o.user_id,o.source_id,o.source_version)
          AND bm.generation_id=bu.index_generation_id AND bm.status IN ('pending','failed')
      ) AND NOT EXISTS (
        SELECT 1 FROM operations repair JOIN work_units repair_work
          USING(tenant_id,user_id,operation_id)
        WHERE (repair.tenant_id,repair.user_id,repair.source_id,repair.source_version)=
              (o.tenant_id,o.user_id,o.source_id,o.source_version)
          AND repair.kind='consolidate' AND repair.stage_state->>'insight_repairs' IS NOT NULL
          AND ((repair.status IN ('accepted','running')
                AND repair_work.status IN ('queued','running','retry_wait'))
               OR repair_work.status IN ('failed_terminal','cancelled'))
      )) OR (NOT %s AND o.kind='index_interaction'
              AND o.stage_state->>'memory_ready'='true'))
  )
ORDER BY s.source_id
""".strip()

INSIGHT_SUPPORT_SQL = """
/* profile:insight_support */
SELECT insight_id,insight_revision,memory_id
FROM insight_support
WHERE tenant_id=%s AND user_id=%s AND insight_id=ANY(%s)
ORDER BY insight_id,insight_revision,memory_id
""".strip()

PASSAGE_SUPPORT_SQL = f"""
/* profile:passages */
WITH eligible AS NOT MATERIALIZED ({ELIGIBLE_SUPPORT})
SELECT sp.memory_id,sp.passage_id,sp.source_id,sp.source_version,sp.event_time,
       sp.support_kind,sp.span,p.locator,
       CASE WHEN sp.support_kind IN ('resource','statement') OR sp.span->>'support_only'='true'
            THEN NULL ELSE p.normalized_text END AS normalized_text
FROM eligible sp
JOIN passages p ON
  (p.tenant_id,p.user_id,p.passage_id)=(sp.tenant_id,sp.user_id,sp.passage_id)
WHERE sp.memory_id=ANY(%s)
ORDER BY sp.memory_id,sp.passage_id
""".strip()


@dataclass(frozen=True)
class ProfileInputs:
    identity: bytes
    scope_identity: bytes
    supported: dict[str, dict[str, Any]]
    exact_fields: tuple[dict[str, Any], ...]
    pending_inputs: int
    failed_inputs: int
    blocked_inputs: int
    waiting_source_ids: tuple[str, ...]
    policy_epoch: int
    prompt_inputs: list[dict[str, Any]]
    eligible_support_ids: set[str]
    uncovered_inputs: int
    stored_support_inputs: list[dict[str, Any]] = dataclass_field(default_factory=list)
    manifest: dict[str, Any] = dataclass_field(default_factory=dict)
    truncated_memory_ids: set[str] = dataclass_field(default_factory=set)
    failed_source_ids: tuple[str, ...] = ()


def _identity(payload: dict[str, Any]) -> bytes:
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode()).digest()


def _exact_fields(rows: list[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    exact: list[dict[str, Any]] = []
    for row in rows:
        if row["media_type"] != "application/json":
            raise ValueError("Profile Data original must be JSON")
        try:
            resource = json.loads(bytes(row["original_bytes"]))
        except (TypeError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("Profile Data original is invalid JSON") from exc
        if (
            not isinstance(resource, dict)
            or resource.get("profile_data_id", resource.get("resource_id")) != row["source_id"]
        ):
            raise ValueError("Profile Data identity does not match its source")
        mapped = map_profile_data(resource, resource_version=row["source_version"])
        for field in mapped:
            support = field.support
            exact.append(
                {
                    "section": field.section,
                    "key": field.key,
                    "value": field.value,
                    "qualifier": field.qualifier or "",
                    "assertion_kind": field.assertion_kind,
                    "supports": [
                        {
                            "kind": "profile_resource",
                            "resource_id": support.resource_id,
                            "resource_version": support.resource_version,
                            "subtype": support.subtype,
                            "source_revision": support.source_revision,
                            "as_of": support.as_of.isoformat() if support.as_of else None,
                            "content_path": support.content_path,
                        }
                    ],
                }
            )
    return tuple(exact)


def _prompt_inputs(
    cursor,
    authority: AuthorizedUser,
    units: list[dict],
    *,
    limit=MAX_PROMPT_UNITS,
    truncated_memory_ids: set[str] | None = None,
):
    selected = units[:limit] if limit is not None else units
    insight_keys = {
        (row["insight_id"], row["insight_revision"]) for row in selected if row["kind"] == "insight"
    }
    insight_memory_ids: dict[tuple[str, int], list[str]] = defaultdict(list)
    if insight_keys:
        cursor.execute(
            INSIGHT_SUPPORT_SQL,
            (authority.tenant_id, authority.user_id, sorted({key[0] for key in insight_keys})),
        )
        for row in cursor.fetchall():
            key = (row["insight_id"], row["insight_revision"])
            if key in insight_keys:
                insight_memory_ids[key].append(row["memory_id"])
    memory_ids = {row["memory_id"] for row in selected if row["kind"] == "fact"}
    for identifiers in insight_memory_ids.values():
        memory_ids.update(identifiers)
    passages: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if memory_ids:
        cursor.execute(PASSAGE_SUPPORT_SQL, (sorted(memory_ids),))
        for row in cursor.fetchall():
            citations = passages[row["memory_id"]]
            span = row.get("span", {})
            linked = row.get("support_kind") in ("resource", "statement") or span.get(
                "support_only"
            )
            if linked or len(citations) < MAX_PASSAGES_PER_MEMORY:
                text = span["quote"] if linked else row["normalized_text"][:MAX_PASSAGE_TEXT_CHARS]
                citations.append(
                    {
                        "passage_id": row["passage_id"],
                        "source_id": row["source_id"],
                        "source_version": row["source_version"],
                        "event_time": row["event_time"].isoformat() if row["event_time"] else None,
                        "text": text,
                        "locator": row["locator"],
                        **({"support_kind": row["support_kind"]} if linked else {}),
                    }
                )
            elif truncated_memory_ids is not None:
                # This earlier cap is invisible to the per-unit truncation flag.
                truncated_memory_ids.add(row["memory_id"])
    result = []
    for row in selected:
        if row["kind"] == "fact":
            support_memory_ids = [row["memory_id"]]
        else:
            support_memory_ids = insight_memory_ids[(row["insight_id"], row["insight_revision"])]
        source_passages = [
            passage for memory_id in support_memory_ids for passage in passages[memory_id]
        ]
        if not source_passages:
            raise ValueError("Profile input lost its eligible source passages")
        full_text = row["content_text"]
        linked_unit = any(p.get("support_kind") == "resource" for p in source_passages)
        if linked_unit and len(source_passages) > MAX_PASSAGES_PER_UNIT:
            continue
        text = (
            full_text[:MAX_FACT_TEXT_CHARS]
            if row["kind"] == "fact" and not linked_unit
            else full_text
        )
        item = {
            "kind": row["kind"],
            "id": row["unit_id"],
            "text": text,
            "text_truncated": len(text) < len(full_text),
            "support_memory_ids": support_memory_ids,
            "source_passages": source_passages[:MAX_PASSAGES_PER_UNIT],
            "source_passages_truncated": len(source_passages) > MAX_PASSAGES_PER_UNIT,
        }
        if row["kind"] == "insight":
            item["insight_id"] = row["insight_id"]
            item["subtype"] = row["insight_subtype"]
            item["revision"] = row["insight_revision"]
        result.append(item)
    return result


def load_profile_inputs(
    connection,
    authority: AuthorizedUser,
    generation_id: str,
    *,
    insights_enabled: bool,
    stored_support_ids: set[str] | None = None,
    selected_unit_ids: list[str] | None = None,
    include_manifest: bool = False,
    refill: bool = False,
) -> ProfileInputs:
    """Load current Profile inputs in one caller-owned PostgreSQL connection."""
    if not authority.allows("memory:read"):
        raise PermissionError("memory:read is required")
    if not generation_id:
        raise ValueError("generation_id is required")
    with connection.transaction():
        cursor = connection.cursor(row_factory=dict_row)
        bind_user(cursor, authority)
        cursor.execute(
            "/* profile:state */ SELECT state,policy_epoch,index_generation_id FROM users "
            "WHERE tenant_id=%s AND user_id=%s",
            (authority.tenant_id, authority.user_id),
        )
        state = cursor.fetchone()
        if state is None or state["state"] != "active":
            raise PermissionError("user is not active")
        if state["index_generation_id"] not in {None, generation_id}:
            raise ValueError("index generation changed")
        cursor.execute(ELIGIBLE_PROFILE_UNITS_SQL)
        units = cursor.fetchall()
        cursor.execute(ACTIVE_PROFILE_RESOURCES_SQL, (authority.tenant_id, authority.user_id))
        resources = cursor.fetchall()
        exact_fields = _exact_fields(resources)
        cursor.execute(PROFILE_SOURCE_SCOPE_SQL, (authority.tenant_id, authority.user_id))
        source_scope = cursor.fetchall()
        cursor.execute(
            PENDING_PROFILE_INPUTS_SQL,
            (authority.tenant_id, authority.user_id, insights_enabled, insights_enabled),
        )
        pending = cursor.fetchall()
        manifest: dict[str, Any] = {}
        if include_manifest:
            insight_ids = sorted({row["insight_id"] for row in units if row["kind"] == "insight"})
            cursor.execute(
                INSIGHT_SUPPORT_SQL, (authority.tenant_id, authority.user_id, insight_ids)
            )
            insight_support: dict[tuple[str, int], list[str]] = defaultdict(list)
            for support in cursor.fetchall():
                insight_support[(support["insight_id"], support["insight_revision"])].append(
                    support["memory_id"]
                )
            memory_ids = {row["memory_id"] for row in units if row["kind"] == "fact"}
            memory_ids.update(mid for mids in insight_support.values() for mid in mids)
            cursor.execute(
                f"/* profile:manifest_support */ SELECT sp.memory_id,sp.passage_id,"
                f"sp.source_id,sp.source_version FROM ({ELIGIBLE_SUPPORT}) sp "
                "WHERE sp.memory_id=ANY(%s) ORDER BY sp.memory_id,sp.passage_id",
                (sorted(memory_ids),),
            )
            provenance: dict[str, list[list[Any]]] = defaultdict(list)
            for support in cursor.fetchall():
                provenance[support["memory_id"]].append(
                    [support["source_id"], support["source_version"], support["passage_id"]]
                )
            unit_hashes = {}
            for row in units:
                mids = (
                    [row["memory_id"]]
                    if row["kind"] == "fact"
                    else insight_support[(row["insight_id"], row["insight_revision"])]
                )
                identifier = hashlib.sha256(row["unit_id"].encode()).hexdigest()
                unit_hashes[identifier] = _identity(
                    {
                        "unit": [
                            row["unit_id"],
                            row["kind"],
                            row["memory_id"],
                            row["insight_id"],
                            row["insight_revision"],
                            row["insight_subtype"],
                            row["content_text"],
                        ],
                        "support": [[mid, provenance[mid]] for mid in mids],
                    }
                ).hex()
            manifest = {
                "units": unit_hashes,
                "sources": {
                    hashlib.sha256(
                        f"{row['input_role']}\0{row['source_id']}".encode()
                    ).hexdigest(): row["active_version"]
                    for row in source_scope
                },
                "exact": _identity(
                    {"sources": [[row["source_id"], row["source_version"]] for row in resources]}
                ).hex(),
            }
        profile_units = units
        if selected_unit_ids is None:
            selected_units = profile_units
        else:
            by_id = {row["unit_id"]: row for row in profile_units}
            selected_units = [by_id[unit_id] for unit_id in selected_unit_ids if unit_id in by_id]
        truncated_memory_ids: set[str] = set()
        # Only a ranked selection can carry the extra candidate for a cutoff comparison.
        prompt_inputs = _prompt_inputs(
            cursor,
            authority,
            selected_units,
            limit=(
                REFILL_LOOKAHEAD
                if refill
                else MAX_PROMPT_UNITS + 1
                if selected_unit_ids is not None
                else MAX_PROMPT_UNITS
            ),
            truncated_memory_ids=truncated_memory_ids,
        )
        stored_support_inputs = (
            _prompt_inputs(
                cursor,
                authority,
                [row for row in units if row["unit_id"] in stored_support_ids],
                limit=None,
            )
            if stored_support_ids
            else []
        )

    supported: dict[str, dict[str, Any]] = {}
    for row in units:
        identifier = row["unit_id"]
        if row["kind"] == "fact":
            supported[identifier] = {
                "kind": "fact",
                "id": identifier,
                "memory_id": row["memory_id"],
            }
        else:
            supported[identifier] = {
                "kind": "insight",
                "id": identifier,
                "insight_id": row["insight_id"],
                "revision": row["insight_revision"],
            }
    eligible_support_ids = set(supported)
    eligible_support_ids.update(
        f"profile_resource:{row['source_id']}:{row['source_version']}" for row in resources
    )
    identity = _identity(
        {
            "schema_version": PROFILE_INPUT_SCHEMA_VERSION,
            "generation_id": generation_id,
            "policy_epoch": state["policy_epoch"],
            "memory": [
                [
                    row["unit_id"],
                    row["kind"],
                    row["memory_id"],
                    row["insight_id"],
                    row["insight_revision"],
                    row["insight_subtype"],
                    row["content_text"],
                ]
                for row in units
            ],
            "profile_resources": [[row["source_id"], row["source_version"]] for row in resources],
            "pending": [
                [row["source_id"], row["source_version"], row["coverage_state"]] for row in pending
            ],
        }
    )
    return ProfileInputs(
        identity=identity,
        scope_identity=_identity(
            {
                "schema_version": PROFILE_INPUT_SCHEMA_VERSION,
                "generation_id": generation_id,
                "policy_epoch": state["policy_epoch"],
                "sources": [
                    [row["input_role"], row["source_id"], row["active_version"]]
                    for row in source_scope
                ],
            }
        ),
        supported=supported,
        exact_fields=exact_fields,
        pending_inputs=len(pending),
        failed_inputs=sum(row["coverage_state"] == "failed" for row in pending),
        blocked_inputs=sum(row["coverage_state"] == "blocked" for row in pending),
        waiting_source_ids=tuple(
            row["source_id"] for row in pending if row["coverage_state"] in {"pending", "blocked"}
        ),
        failed_source_ids=tuple(
            row["source_id"] for row in pending if row["coverage_state"] == "failed"
        ),
        policy_epoch=state["policy_epoch"],
        prompt_inputs=prompt_inputs,
        eligible_support_ids=eligible_support_ids,
        uncovered_inputs=len(profile_units) - len(prompt_inputs),
        stored_support_inputs=stored_support_inputs,
        manifest=manifest,
        truncated_memory_ids=truncated_memory_ids,
    )
