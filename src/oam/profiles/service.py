"""Stored Profile reads and explicit durable refresh admission."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from types import EllipsisType
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from oam.auth.credentials import AuthorizedUser
from oam.config import PUBLIC_PROFILE_PACKING, OAMConfig
from oam.db.context import bind_user
from oam.db.inspection import SourceInspector
from oam.db.queue_admission import require_queue_capacity
from oam.indexing.identity import index_generation
from oam.models.embedding_text import query_prefix as profile_query_prefix
from oam.operations.repository import PROFILE_REFRESH_ID_SQL, OperationRepository
from oam.profiles.document import render_stored_profile_fields
from oam.profiles.inputs import ProfileInputs, load_profile_inputs
from oam.profiles.preparation import InputsPreparationUnavailable, prepare_profile_dependencies
from oam.profiles.prompt import PROFILE_SYSTEM, REFLECT_SYSTEM, STRUCTURED_SYSTEM, compact_system
from oam.profiles.resources import public_profile_data_support
from oam.profiles.schema import schema_fingerprint
from oam.profiles.selection import PROFILE_PURPOSE
from oam.tokens import estimate_units, estimated_tokens, resolve_counter


class ProfileRefreshUnresolved(RuntimeError):
    """A prior model request has an ambiguous external outcome."""


class ProfileInputsNotReady(RuntimeError):
    """A requested Profile source has not reached the Insight stage."""


class ProfileNotFound(LookupError):
    """The requested named Profile has not been registered."""


def _profile_registration(connection, authority: AuthorizedUser, profile_id: str):
    row = connection.execute(
        "SELECT p.instruction,p.response_schema,COALESCE(p.overrides->>'evidence_packing',"
        "u.profile_refresh_overrides->>'evidence_packing') "
        "FROM profile_refresh_policies p JOIN users u USING (tenant_id,user_id) "
        "WHERE p.tenant_id=%s AND p.user_id=%s AND p.profile_id=%s",
        (authority.tenant_id, authority.user_id, profile_id),
    ).fetchone()
    if row is None and profile_id != "user":
        raise ProfileNotFound(profile_id)
    return row


def _lock_profile_reader(connection, authority: AuthorizedUser, profile_id: str):
    if not authority.allows("memory:read"):
        raise PermissionError("Profile read is denied")
    bind_user(connection.cursor(), authority)
    user = connection.execute(
        "SELECT index_generation_id,policy_epoch FROM users "
        "WHERE tenant_id=%s AND user_id=%s AND state='active' FOR SHARE",
        (authority.tenant_id, authority.user_id),
    ).fetchone()
    if user is None:
        raise PermissionError("user is not active")
    return user, _profile_registration(connection, authority, profile_id)


def _current_snapshot(connection, authority: AuthorizedUser, profile_id: str = "user"):
    with connection.cursor(row_factory=dict_row) as cursor:
        bind_user(cursor, authority)
        cursor.execute(
            'SELECT profile_revision,sections,content,instruction,support_ids,"references",'
            "input_identity,policy_epoch,generation_id,published_at,input_coverage,"
            "input_manifest,profile_id "
            "FROM profiles WHERE tenant_id=%s AND user_id=%s AND profile_id=%s "
            "AND visible_to IS NULL ORDER BY profile_revision DESC LIMIT 1",
            (authority.tenant_id, authority.user_id, profile_id),
        )
        return cursor.fetchone()


def _latest_profile_instruction(
    connection, key: tuple[str, str], profile_id: str = "user"
) -> str | None:
    row = connection.execute(
        "SELECT instruction FROM profiles WHERE tenant_id=%s AND user_id=%s "
        "AND profile_id=%s ORDER BY profile_revision DESC LIMIT 1",
        (*key, profile_id),
    ).fetchone()
    return row[0] if row else None


def profile_system_and_query(
    instruction: str | None, response_schema: dict | None = None
) -> tuple[str, str]:
    if instruction is None:
        if response_schema is not None:
            raise ValueError("response_schema requires an instruction")
        return PROFILE_SYSTEM, PROFILE_PURPOSE
    return (STRUCTURED_SYSTEM if response_schema is not None else REFLECT_SYSTEM), instruction


def _manifest_inputs_changed(previous: dict[str, Any], current: dict[str, Any]) -> bool:
    return any(previous.get(key) != current.get(key) for key in ("units", "sources", "exact"))


def _has_pending_delta(snapshot: dict[str, Any]) -> bool:
    manifest = snapshot.get("input_manifest") or {}
    return bool(manifest.get("pending")) and manifest.get("fallback_reason") != (
        "incremental_input_budget"
    )


def _snapshot_support_unchanged(snapshot: dict[str, Any], current: dict[str, Any]) -> bool:
    previous = snapshot.get("input_manifest") or {}
    old_units, new_units = previous.get("units"), current.get("units")
    if not isinstance(old_units, dict) or not isinstance(new_units, dict):
        return True
    for identifier in snapshot["support_ids"]:
        key = hashlib.sha256(identifier.encode()).hexdigest()
        if key in old_units and old_units[key] != new_units.get(key):
            return False
    return True


def profile_packing(profile_id: str, instruction: str | None, configured: str) -> str:
    # A schema always requires an instruction.
    return configured if profile_id == "user" and instruction is None else "standard"


def profile_identity(
    input_identity: bytes,
    instruction: str | None,
    input_budget: int,
    query_prefix: str,
    tokenizer_identity: str,
    memory_budget: int,
    response_schema: dict | None = None,
    *,
    profile_id: str = "user",
    evidence_packing: str = "standard",
) -> bytes:
    system, query = profile_system_and_query(instruction, response_schema)
    packing = profile_packing(profile_id, instruction, evidence_packing)
    recipe = json.dumps(
        [
            input_identity.hex(),
            system,
            query,
            instruction,
            input_budget,
            query_prefix,
            "profile-token-packing-v1",
            tokenizer_identity,
            memory_budget,
            *([packing, compact_system(system)] if packing != "standard" else []),
            *([schema_fingerprint(response_schema)] if response_schema is not None else []),
        ],
        ensure_ascii=False,
    )
    return hashlib.sha256(recipe.encode("utf-8")).digest()


def profile_identities(
    config: OAMConfig,
    input_identity: bytes,
    instruction: str | None,
    tokenizer_identity: str,
    response_schema: dict | None,
    profile_id: str,
) -> tuple[bytes, ...]:
    """The first digest pins new work. Published Profiles can reuse either lossless layout."""
    packing = profile_packing(profile_id, instruction, config.profile.evidence_packing)
    layouts = [packing]
    if profile_id == "user" and instruction is None and packing in PUBLIC_PROFILE_PACKING:
        layouts.extend(mode for mode in PUBLIC_PROFILE_PACKING if mode != packing)
    return tuple(
        profile_identity(
            input_identity,
            instruction,
            config.profile.max_input_tokens,
            profile_query_prefix(config),
            tokenizer_identity,
            config.profile.max_memory_tokens,
            response_schema,
            profile_id=profile_id,
            evidence_packing=mode,
        )
        for mode in layouts
    )


def stored_profile_support_ids(snapshot: dict[str, Any] | None) -> set[str]:
    if snapshot is None or snapshot["content"] is not None:
        return set()
    return {
        support["id"]
        for fields in snapshot.get("sections", {}).values()
        for field in fields
        for support in field.get("supports", [])
        if "id" in support
    }


def _view(
    config: OAMConfig,
    inputs: ProfileInputs,
    snapshot: dict[str, Any] | None,
    max_tokens: int,
    response_schema: dict | None = None,
) -> dict[str, Any]:
    legacy_unavailable = False
    if snapshot and snapshot["content"] is None and any(snapshot.get("sections", {}).values()):
        try:
            document = render_stored_profile_fields(
                snapshot["sections"],
                inputs.stored_support_inputs,
                inputs.eligible_support_ids,
                max_content_bytes=config.profile.max_content_bytes,
            )
            snapshot = {**snapshot, **document}
        except ValueError:
            legacy_unavailable = True
    supported = (
        snapshot is not None
        and not legacy_unavailable
        and set(snapshot["support_ids"]) <= inputs.eligible_support_ids
        and _snapshot_support_unchanged(snapshot, inputs.manifest)
    )
    content = snapshot["content"] if snapshot and supported else None
    budget_omitted = content is not None and estimated_tokens(estimate_units(content)) > max_tokens
    if budget_omitted:
        content = None
    coverage = snapshot.get("input_coverage") if snapshot else None
    uncovered = (
        coverage["unexamined"] + coverage["budget_omitted"]
        if coverage is not None
        else inputs.uncovered_inputs
    )
    if snapshot is None:
        freshness = "missing"
    elif snapshot["content"] is None and not legacy_unavailable:
        # Source cleanup can erase a published revision once its supporting policy expires.
        freshness = "stale" if snapshot["policy_epoch"] < inputs.policy_epoch else "missing"
    elif not supported:
        freshness = "stale"
    elif inputs.waiting_source_ids or bytes(snapshot["input_identity"]) not in profile_identities(
        config,
        inputs.identity,
        snapshot["instruction"],
        resolve_counter(config.tokenizer, os.environ).identity,
        response_schema,
        snapshot.get("profile_id", "user"),
    ):
        freshness = "dirty"
    elif inputs.failed_inputs:
        freshness = "partial"
    elif uncovered:
        freshness = "uncovered"
    else:
        freshness = "current"
    return {
        "profile_revision": snapshot["profile_revision"] if snapshot else None,
        "updated_at": snapshot["published_at"].isoformat()
        if snapshot and snapshot["published_at"]
        else None,
        "input_identity": inputs.identity.hex(),
        "policy_epoch": inputs.policy_epoch,
        "content": content,
        "instruction": snapshot["instruction"] if snapshot else None,
        "default_prompt": PROFILE_SYSTEM,
        "references": snapshot["references"] if content is not None else [],
        "support_ids": snapshot["support_ids"] if content is not None else [],
        "freshness": freshness,
        "pending_inputs": inputs.pending_inputs,
        "failed_inputs": inputs.failed_inputs,
        "blocked_inputs": inputs.blocked_inputs,
        "uncovered_inputs": uncovered,
        "selection_coverage": coverage,
        "packing": (snapshot.get("input_manifest") or {}).get("packing")
        if content is not None
        else None,
        "omitted": [{"reason": "budget"}] if budget_omitted else [],
        "tokens": estimated_tokens(estimate_units(content)) if content else 0,
        "generation_calls": 0,
    }


def registered_profile_view(config, inputs, snapshot, registration, max_tokens):
    schema = registration[1] if registration else None
    if snapshot is not None and registration is not None:
        snapshot = {**snapshot, "instruction": registration[0]}
    result = _view(config, inputs, snapshot, max_tokens, schema)
    if snapshot is None and registration is not None:
        result["instruction"] = registration[0]
    if schema is not None:
        result["response_schema"] = schema
        if result["content"] is not None and (
            (snapshot.get("input_manifest") or {}).get("schema_fingerprint")
            == schema_fingerprint(schema)
        ):
            result["structured_output"] = json.loads(result["content"])
    return result


def _public_view(config, inputs, snapshot, max_tokens, registration=None) -> dict[str, Any]:
    result = registered_profile_view(config, inputs, snapshot, registration, max_tokens)
    result["references"] = [
        public_profile_data_support(reference)
        if reference.get("kind") == "profile_resource"
        else reference
        for reference in result["references"]
    ]
    return result


class ProfileService:
    def __init__(self, config: OAMConfig, pool):
        self.config = config
        self.pool = pool

    def get(
        self, authority: AuthorizedUser, max_tokens: int, *, profile_id: str = "user"
    ) -> dict[str, Any]:
        view, _ = self.read_with_eligibility(authority, max_tokens, profile_id=profile_id)
        return view

    def read_with_eligibility(
        self, authority: AuthorizedUser, max_tokens: int, *, profile_id: str = "user"
    ) -> tuple[dict[str, Any], bool]:
        with self.pool.connection() as connection, connection.transaction():
            (generation, _), registration = _lock_profile_reader(connection, authority, profile_id)
            snapshot = _current_snapshot(connection, authority, profile_id)
            if generation is None and snapshot:
                generation = snapshot["generation_id"]
            if generation is None:
                generation = index_generation(self.config, os.environ)
            inputs = load_profile_inputs(
                connection,
                authority,
                generation,
                insights_enabled=self.config.index.insights_enabled,
                stored_support_ids=stored_profile_support_ids(snapshot),
                include_manifest=True,
            )
            result = _public_view(self.config, inputs, snapshot, max_tokens, registration)
            # Removal clears the instruction key from old named refreshes, even when null.
            refresh = connection.execute(
                "SELECT jsonb_build_object('operation_id',operation_id,'status',status,"
                "'error',stage_state->>'error','error_detail',stage_state->>'error_detail') "
                "FROM operations o WHERE tenant_id=%s AND user_id=%s AND kind='refresh_profile' "
                f"AND {PROFILE_REFRESH_ID_SQL}=%s "  # noqa: S608
                "AND (%s='user' OR stage_state ? 'instruction') "
                "ORDER BY created_at DESC,operation_id DESC LIMIT 1",
                (authority.tenant_id, authority.user_id, profile_id, profile_id),
            ).fetchone()
            if refresh:
                result["refresh_operation"] = refresh[0]
            SourceInspector._check_policy(connection, authority, inputs.policy_epoch)
            return result, bool(inputs.eligible_support_ids)

    def history(
        self, authority: AuthorizedUser, profile_id: str, *, after: int | None, limit: int
    ) -> dict[str, Any]:
        key = (authority.tenant_id, authority.user_id)
        with self.pool.connection() as connection, connection.transaction():
            (generation, epoch), _ = _lock_profile_reader(connection, authority, profile_id)
            # A removal closes every Profile and may leave a sanitized worker-only baseline.
            # Only a subsequent publication of this same Profile supplies a replacement time.
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    """
                    SELECT p.profile_revision,p.sections,p.content,p.instruction,p.support_ids,
                           p."references",p.input_identity,p.policy_epoch,p.generation_id,
                           p.published_at,p.input_coverage,p.input_manifest,
                           successor.published_at AS changed_at
                    FROM profiles p JOIN profiles successor USING (tenant_id,user_id,profile_id)
                    WHERE p.tenant_id=%s AND p.user_id=%s AND p.profile_id=%s
                      AND p.visible_to IS NOT NULL
                      AND successor.profile_revision=p.profile_revision+1
                      AND (%s::integer IS NULL OR p.profile_revision < %s)
                      AND p.policy_epoch >= COALESCE((
                          SELECT max((stage_state->>'policy_epoch')::bigint) FROM operations
                          WHERE tenant_id=%s AND user_id=%s AND removal_target_kind IS NOT NULL
                      ),0)
                    ORDER BY p.profile_revision DESC LIMIT %s
                    """,
                    (*key, profile_id, after, after, *key, limit + 1),
                )
                rows = cursor.fetchall()
            if not rows:
                return {"items": [], "next_after": None, "policy_epoch": epoch}
            page = rows[:limit]
            inputs = load_profile_inputs(
                connection,
                authority,
                generation or page[0]["generation_id"],
                insights_enabled=self.config.index.insights_enabled,
                selected_unit_ids=[],
                stored_support_ids=set().union(*(stored_profile_support_ids(s) for s in page)),
                include_manifest=True,
            )
            items = []
            for snapshot in page:
                view = _public_view(
                    self.config, inputs, snapshot, self.config.profile.max_response_tokens
                )
                if view["content"] is None and not view["omitted"]:
                    continue
                changed_at = snapshot["changed_at"]
                items.append(
                    {
                        "profile_revision": view["profile_revision"],
                        "updated_at": view["updated_at"],
                        "changed_at": changed_at.isoformat() if changed_at else None,
                        "previous_content": view["content"],
                        "packing": view["packing"],
                        "instruction": view["instruction"],
                        "references": view["references"],
                        "omitted": view["omitted"],
                    }
                )
            SourceInspector._check_policy(connection, authority, epoch)
            return {
                "items": items,
                "next_after": page[-1]["profile_revision"] if len(rows) > limit else None,
                "policy_epoch": epoch,
            }

    def check_policy(self, authority: AuthorizedUser, policy_epoch: int) -> None:
        with self.pool.connection() as connection, connection.transaction():
            bind_user(connection.cursor(), authority)
            SourceInspector._check_policy(connection, authority, policy_epoch)

    def refresh(
        self,
        authority: AuthorizedUser,
        instruction: str | None = None,
        *,
        reset_instruction: bool = False,
        mode: str = "incremental",
        profile_id: str = "user",
        response_schema: dict | None | EllipsisType = ...,
        evidence_packing: str | None = None,
    ) -> dict[str, Any]:
        if not authority.allows("memory:append") or not authority.allows("memory:read"):
            raise PermissionError("Profile refresh is denied")
        if instruction is not None and reset_instruction:
            raise ValueError("instruction and reset_instruction cannot be combined")
        if mode not in {"full", "incremental"}:
            raise ValueError("Invalid Profile refresh mode")
        with self.pool.connection() as connection, connection.transaction():
            with connection.cursor() as cursor:
                bind_user(cursor, authority)
                cursor.execute(
                    "SELECT index_generation_id FROM users "
                    "WHERE tenant_id=%s AND user_id=%s FOR UPDATE",
                    (authority.tenant_id, authority.user_id),
                )
                row = cursor.fetchone()
                generation = (row[0] if row else None) or index_generation(self.config, os.environ)
            registration = _profile_registration(connection, authority, profile_id)
            inputs = load_profile_inputs(
                connection,
                authority,
                generation,
                insights_enabled=self.config.index.insights_enabled,
                include_manifest=True,
            )
            snapshot = _current_snapshot(connection, authority, profile_id)
            if reset_instruction:
                selected_instruction = None
            elif instruction is not None:
                selected_instruction = instruction
            elif registration is not None:
                selected_instruction = registration[0]
            else:
                selected_instruction = (
                    snapshot["instruction"]
                    if snapshot
                    else _latest_profile_instruction(
                        connection, (authority.tenant_id, authority.user_id), profile_id
                    )
                )
            if reset_instruction:
                selected_schema = None
            elif response_schema is ...:
                selected_schema = registration[1] if registration else None
            else:
                selected_schema = response_schema
            if evidence_packing is not None and (
                profile_id != "user"
                or selected_instruction is not None
                or selected_schema is not None
                or evidence_packing not in PUBLIC_PROFILE_PACKING
            ):
                raise ValueError(
                    "evidence_packing requires the built-in Profile with default instructions"
                )
            if profile_id == "user" and selected_instruction is None and registration:
                evidence_packing = evidence_packing or registration[2]
            schema_param = Jsonb(selected_schema) if selected_schema is not None else None
            if instruction is not None or reset_instruction or response_schema is not ...:
                connection.execute(
                    "UPDATE profile_refresh_policies SET instruction=%s,response_schema=%s "
                    "WHERE tenant_id=%s AND user_id=%s AND profile_id=%s",
                    (
                        selected_instruction,
                        schema_param,
                        authority.tenant_id,
                        authority.user_id,
                        profile_id,
                    ),
                )
            identities = profile_identities(
                self.config,
                inputs.identity,
                selected_instruction,
                resolve_counter(self.config.tokenizer, os.environ).identity,
                selected_schema,
                profile_id,
            )
            target_identity = identities[0]
            active_rows = connection.execute(
                "SELECT o.operation_id,o.request_hash,o.stage_state,w.dependency_ids,"
                "w.input_digest "
                "FROM operations o JOIN work_units w "
                "USING(tenant_id,user_id,operation_id) "
                "WHERE o.tenant_id=%s AND o.user_id=%s AND o.kind='refresh_profile' "
                f"AND {PROFILE_REFRESH_ID_SQL}=%s "  # noqa: S608
                "AND o.status IN ('accepted','running') AND w.generation_id=%s "
                "ORDER BY o.created_at DESC,o.operation_id DESC",
                (authority.tenant_id, authority.user_id, profile_id, generation),
            ).fetchall()
            row = None
            selected_fingerprint = schema_fingerprint(selected_schema)
            for active in active_rows:
                active_mode = active[2].get("mode") or "incremental"
                if active_mode == "auto":
                    active_mode = "incremental"
                active_settings = active[2].get("profile_settings") or {}
                if (
                    profile_packing(
                        profile_id,
                        selected_instruction,
                        active[2].get("evidence_packing")
                        or active_settings.get("evidence_packing", "standard"),
                    ),
                    active[2].get("instruction"),
                    schema_fingerprint(active[2].get("response_schema")),
                    active_mode,
                ) != (
                    profile_packing(
                        profile_id,
                        selected_instruction,
                        evidence_packing or self.config.profile.evidence_packing,
                    ),
                    selected_instruction,
                    selected_fingerprint,
                    mode,
                ):
                    OperationRepository().cancel(connection, authority, active[0])
                elif row is None:
                    row = active
            unchanged_inputs = (
                snapshot is not None
                and mode != "full"
                and snapshot["content"] is not None
                and set(snapshot["support_ids"]) <= inputs.eligible_support_ids
                and bytes(snapshot["input_identity"]) in identities
                and not _manifest_inputs_changed(
                    snapshot.get("input_manifest") or {}, inputs.manifest
                )
                and not inputs.waiting_source_ids
                and not _has_pending_delta(snapshot)
                and not (mode == "incremental" and not snapshot.get("input_manifest"))
            )
            dependencies: list[str] = []
            if unchanged_inputs and inputs.failed_source_ids and row is None:
                dependencies = prepare_profile_dependencies(
                    connection,
                    authority,
                    self.config,
                    (),
                    failed_source_ids=inputs.failed_source_ids,
                )
            if unchanged_inputs and not dependencies:
                connection.execute(
                    "UPDATE profile_refresh_policies p SET paused=false "
                    "WHERE p.tenant_id=%s AND p.user_id=%s AND p.profile_id=%s AND NOT EXISTS ("
                    "SELECT 1 FROM attempts a JOIN work_units w "
                    "USING(tenant_id,user_id,work_unit_id) JOIN operations o "
                    "USING(tenant_id,user_id,operation_id) "
                    "WHERE (a.tenant_id,a.user_id)=(p.tenant_id,p.user_id) "
                    "AND o.kind='refresh_profile' "
                    f"AND {PROFILE_REFRESH_ID_SQL}=p.profile_id "  # noqa: S608
                    "AND (p.profile_id='user' OR o.stage_state ? 'instruction') "
                    "AND a.disposition='unknown_external_outcome')",
                    (authority.tenant_id, authority.user_id, profile_id),
                )
                return {
                    "status": "unchanged",
                    **_public_view(
                        self.config,
                        inputs,
                        snapshot,
                        self.config.profile.max_response_tokens,
                        (selected_instruction, selected_schema),
                    ),
                }
            if (
                row
                and row[2].get("scope_identity") == inputs.scope_identity.hex()
                and (bytes(row[1]) in identities or row[3] or bytes(row[4]) in identities)
            ):
                return {"status": "accepted", "operation_id": row[0]}
            unresolved = connection.execute(
                "SELECT 1 FROM operations o JOIN work_units w "
                "USING(tenant_id,user_id,operation_id) JOIN attempts a "
                "USING(tenant_id,user_id,work_unit_id) "
                "WHERE o.tenant_id=%s AND o.user_id=%s AND o.kind='refresh_profile' "
                f"AND {PROFILE_REFRESH_ID_SQL}=%s "  # noqa: S608
                "AND (%s='user' OR o.stage_state ? 'instruction') "
                "AND a.disposition='unknown_external_outcome' AND "
                "((o.stage_state->>'scope_identity'=%s AND "
                "o.stage_state->>'instruction' IS NOT DISTINCT FROM %s AND "
                "o.stage_state->'response_schema' IS NOT DISTINCT FROM %s::jsonb) OR "
                "(NOT (o.stage_state ? 'scope_identity') AND o.request_hash=%s)) "
                "LIMIT 1",
                (
                    authority.tenant_id,
                    authority.user_id,
                    profile_id,
                    profile_id,
                    inputs.scope_identity.hex(),
                    selected_instruction,
                    schema_param,
                    target_identity,
                ),
            ).fetchone()
            if unresolved:
                raise ProfileRefreshUnresolved("Profile attempt requires reconciliation")
            if inputs.waiting_source_ids:
                require_queue_capacity(
                    connection.cursor(), authority, self.config.queue.max_pending_per_user
                )
            if not dependencies and (inputs.waiting_source_ids or inputs.failed_source_ids):
                try:
                    dependencies = prepare_profile_dependencies(
                        connection,
                        authority,
                        self.config,
                        inputs.waiting_source_ids,
                        failed_source_ids=inputs.failed_source_ids,
                    )
                except InputsPreparationUnavailable as error:
                    raise ProfileInputsNotReady(str(error)) from error
            require_queue_capacity(
                connection.cursor(), authority, self.config.queue.max_pending_per_user
            )
            operation_id = "op_profile_" + secrets.token_hex(12)
            work_id = "work_profile_" + secrets.token_hex(12)
            connection.execute(
                "INSERT INTO operations(tenant_id,user_id,operation_id,principal_id,kind,"
                "schema_version,status,request_hash,plan_sealed,stage_state) "
                "VALUES (%s,%s,%s,%s,'refresh_profile',1,'accepted',%s,true,%s)",
                (
                    authority.tenant_id,
                    authority.user_id,
                    operation_id,
                    authority.principal_id,
                    target_identity,
                    Jsonb(
                        {
                            "profile_id": profile_id,
                            "profile_settings": self.config.profile.model_dump(mode="json"),
                            # Personal and one-off choices leave the deployed recipe unchanged.
                            **({"evidence_packing": evidence_packing} if evidence_packing else {}),
                            "pending_inputs": inputs.pending_inputs,
                            "failed_inputs": inputs.failed_inputs,
                            "blocked_inputs": inputs.blocked_inputs,
                            "uncovered_inputs": inputs.uncovered_inputs,
                            "scope_identity": inputs.scope_identity.hex(),
                            "instruction": selected_instruction,
                            **(
                                {"response_schema": selected_schema}
                                if selected_schema is not None
                                else {}
                            ),
                            "mode": mode,
                        }
                    ),
                ),
            )
            connection.execute(
                "INSERT INTO work_units(tenant_id,user_id,work_unit_id,operation_id,stage,"
                "input_digest,generation_id,status,dependency_ids,attempts_remaining) "
                "VALUES (%s,%s,%s,%s,'refresh_profile',%s,%s,'queued',%s,%s)",
                (
                    authority.tenant_id,
                    authority.user_id,
                    work_id,
                    operation_id,
                    target_identity,
                    generation,
                    dependencies,
                    self.config.retry.max_attempts,
                ),
            )
            return {"status": "accepted", "operation_id": operation_id}
