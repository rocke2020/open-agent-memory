"""Process one requested Profile refresh without a source-bound IndexStore."""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import replace

import httpx
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from oam.auth.credentials import AuthorizedUser
from oam.config import PUBLIC_PROFILE_PACKING, OAMConfig, ProfileConfig
from oam.db.context import bind_user
from oam.db.pools import direct_transaction, worker_content_transaction
from oam.models.protocols import system_for_generation_input
from oam.models.runtime import ModelOutputError
from oam.operations.repository import PROFILE_REFRESH_ID_SQL
from oam.profiles.citations import citation_counts
from oam.profiles.delta import (
    INCREMENTAL_SYSTEM,
    build_incremental_document,
    incremental_candidates,
    incremental_system,
    parse_profile_blocks,
    prune_profile_baseline,
)
from oam.profiles.document import InvalidProfileDocument, build_profile_document
from oam.profiles.inputs import MAX_PROMPT_UNITS, REFILL_LOOKAHEAD, load_profile_inputs
from oam.profiles.preparation import prepare_profile_dependencies
from oam.profiles.prompt import compact_system
from oam.profiles.schema import schema_fingerprint
from oam.profiles.selection import pack_profile_request, rank_profile_candidates
from oam.profiles.service import (
    profile_identity,
    profile_packing,
    profile_query_prefix,
    profile_system_and_query,
)
from oam.tokens import resolve_counter
from oam.workers.claims import ClaimedWork


class StaleProfileWork(RuntimeError):
    """A claimed refresh no longer owns the current target."""


def _latest_snapshot(connection, authority: AuthorizedUser, profile_id: str = "user"):
    """Worker-only baseline, including a closed copy sanitized by removal cleanup."""
    with connection.cursor(row_factory=dict_row) as cursor:
        bind_user(cursor, authority)
        cursor.execute(
            'SELECT profile_revision,content,instruction,support_ids,"references",input_manifest '
            "FROM profiles WHERE tenant_id=%s AND user_id=%s AND profile_id=%s "
            "ORDER BY profile_revision DESC LIMIT 1",
            (authority.tenant_id, authority.user_id, profile_id),
        )
        return cursor.fetchone()


def _snapshot_fingerprint(snapshot) -> str:
    return json.dumps(snapshot, sort_keys=True, default=str)


def _guard(connection, claim: ClaimedWork, worker_id: str) -> None:
    # Match the lock order of refresh admission and cancellation.
    connection.execute(
        "SELECT 1 FROM users WHERE tenant_id=%s AND user_id=%s FOR UPDATE",
        (claim.tenant_id, claim.user_id),
    )
    row = connection.execute(
        "SELECT w.owner_id,w.fence,w.status,w.lease_expires_at>clock_timestamp(),"
        "w.input_digest,o.status,o.cancellation_revision,u.state,u.index_generation_id "
        "FROM work_units w JOIN operations o USING(tenant_id,user_id,operation_id) "
        "JOIN users u USING(tenant_id,user_id) "
        "WHERE w.tenant_id=%s AND w.user_id=%s AND w.work_unit_id=%s "
        "FOR UPDATE OF w,o",
        (claim.tenant_id, claim.user_id, claim.work_unit_id),
    ).fetchone()
    if (
        row is None
        or row[:4] != (worker_id, claim.fence, "running", True)
        or row[5] not in {"accepted", "running"}
        or row[6:8] != (0, "active")
        or row[8] not in {None, claim_generation(connection, claim)}
    ):
        raise StaleProfileWork("Profile lease, policy or user is no longer eligible")


def claim_generation(connection, claim: ClaimedWork) -> str:
    row = connection.execute(
        "SELECT generation_id FROM work_units WHERE tenant_id=%s AND user_id=%s "
        "AND work_unit_id=%s",
        (claim.tenant_id, claim.user_id, claim.work_unit_id),
    ).fetchone()
    if row is None:
        raise StaleProfileWork("Profile work unit is unavailable")
    return row[0]


def _renew_profile_lease(connection, config: OAMConfig, claim: ClaimedWork, worker_id: str) -> None:
    renewed = connection.execute(
        "UPDATE work_units SET lease_expires_at=clock_timestamp() + "
        "(%s * interval '1 second') WHERE tenant_id=%s AND user_id=%s "
        "AND work_unit_id=%s AND owner_id=%s AND fence=%s AND status='running' "
        "AND lease_expires_at>clock_timestamp() RETURNING work_unit_id",
        (
            config.profile.attempt_timeout_seconds + config.lease.heartbeat_seconds,
            claim.tenant_id,
            claim.user_id,
            claim.work_unit_id,
            worker_id,
            claim.fence,
        ),
    ).fetchone()
    if renewed is None:
        raise StaleProfileWork("Profile lease expired before generation")


def process_profile_claim(
    config: OAMConfig,
    content_dsn: str,
    *,
    models,
    pool: ConnectionPool | None = None,
    claim: ClaimedWork,
    worker_id: str,
) -> None:
    started = time.monotonic()
    authority = AuthorizedUser(
        "worker",
        claim.tenant_id,
        "worker",
        claim.user_id,
        frozenset({"memory:read", "memory:append"}),
    )
    counter = getattr(models, "ingestion_counter", None)
    if counter is None:
        counter = resolve_counter(config.tokenizer, os.environ)
    key = (claim.tenant_id, claim.user_id)
    generation = None
    usage = {}
    embedding_usage = {}
    model_stage = None
    profile_id = "user"
    scope_identity: str | None = None
    response_schema: dict | None = None
    generation_calls = 0
    interrupted = False

    def transaction():
        if pool is None:
            return direct_transaction(psycopg.connect(content_dsn))
        return worker_content_transaction(
            pool, timeout=config.database.pool_acquire_timeout_seconds
        )

    def receipt_usage(values):
        # A lost Profile attempt can include both selection and generation.
        return {**values, "coverage": "partial"} if interrupted else values

    try:
        with transaction() as connection:
            bind_user(connection.cursor(), authority)
            _guard(connection, claim, worker_id)
            generation = claim_generation(connection, claim)
            (
                digest,
                dependencies,
                scope_identity,
                instruction,
                requested_mode,
                profile_id,
                principal_id,
                interrupted,
                profile_settings,
                response_schema,
                packing_override,
            ) = connection.execute(
                "SELECT w.input_digest,w.dependency_ids,o.stage_state->>'scope_identity',"
                "o.stage_state->>'instruction',o.stage_state->>'mode',"
                f"{PROFILE_REFRESH_ID_SQL},o.principal_id,"  # noqa: S608
                "EXISTS (SELECT 1 FROM attempts a WHERE (a.tenant_id,a.user_id,a.work_unit_id)="
                "(w.tenant_id,w.user_id,w.work_unit_id) AND a.disposition='failed' "
                "AND a.usage->>'coverage'='partial'),o.stage_state->'profile_settings',"
                "o.stage_state->'response_schema',o.stage_state->>'evidence_packing' "
                "FROM work_units w JOIN operations o "
                "USING(tenant_id,user_id,operation_id) "
                "WHERE w.tenant_id=%s AND w.user_id=%s AND w.work_unit_id=%s",
                (*key, claim.work_unit_id),
            ).fetchone()
            if profile_settings is not None:
                config = config.model_copy(
                    update={"profile": ProfileConfig.model_validate(profile_settings)}
                )
            if profile_id != "user" and scope_identity is None:
                raise StaleProfileWork("Named Profile retry requires a fresh refresh request")
            baseline = _latest_snapshot(connection, authority, profile_id)
            baseline_fingerprint = _snapshot_fingerprint(baseline)
            inputs = load_profile_inputs(
                connection,
                authority,
                generation,
                insights_enabled=config.index.insights_enabled,
                include_manifest=True,
                stored_support_ids=set(baseline["support_ids"]) if baseline else None,
            )
            requested_mode = "incremental" if requested_mode in {None, "auto"} else requested_mode
            if scope_identity is not None and scope_identity != inputs.scope_identity.hex():
                raise StaleProfileWork("Profile source scope changed before generation")
            source_ids = inputs.waiting_source_ids
            if dependencies and source_ids:
                next_dependencies = prepare_profile_dependencies(
                    connection, replace(authority, principal_id=principal_id), config, source_ids
                )
                connection.execute(
                    "UPDATE work_units SET status='queued',dependency_ids=%s,"
                    "owner_id=NULL,lease_expires_at=NULL,fence=fence+1,"
                    "attempts_remaining=attempts_remaining+1,updated_at=clock_timestamp() "
                    "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s "
                    "AND owner_id=%s AND fence=%s AND status='running'",
                    (next_dependencies, *key, claim.work_unit_id, worker_id, claim.fence),
                )
                connection.execute(
                    "UPDATE attempts SET disposition='succeeded',"
                    "response_ref='profile_inputs_prepared',finished_at=clock_timestamp() "
                    "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s "
                    "AND attempt_id=%s AND owner_id=%s AND fence=%s",
                    (*key, claim.work_unit_id, claim.attempt_id, worker_id, claim.fence),
                )
                print(
                    json.dumps(
                        {
                            "stage": "profile_inputs_waiting",
                            "operation_id": claim.operation_id,
                            "dependencies": len(next_dependencies),
                            "duration_ms": round((time.monotonic() - started) * 1000, 2),
                        }
                    ),
                    flush=True,
                )
                return

            def identity_for(identity: bytes) -> bytes:
                return profile_identity(
                    identity,
                    instruction,
                    config.profile.max_input_tokens,
                    profile_query_prefix(config),
                    counter.identity,
                    config.profile.max_memory_tokens,
                    response_schema,
                    profile_id=profile_id,
                    evidence_packing=config.profile.evidence_packing,
                )

            target_identity = identity_for(inputs.identity)
            manifest = dict(inputs.manifest)
            if response_schema is not None:
                manifest["schema_fingerprint"] = schema_fingerprint(response_schema)
            recipe = identity_for(bytes(32))
            manifest["recipe"] = hashlib.sha256(recipe + INCREMENTAL_SYSTEM.encode()).hexdigest()
            candidate_ids = None
            candidate_keys: set[str] = set()
            pruned_blocks = 0
            actual_mode, fallback_reason = "full", None
            if requested_mode != "full":
                fallback_reason = "incompatible_baseline"
                if (
                    baseline
                    and baseline["content"]
                    and instruction is None
                    and not inputs.exact_fields
                ):
                    remaining = incremental_candidates(baseline.get("input_manifest"), manifest)
                    if remaining is not None:
                        try:
                            baseline, pruned_blocks = prune_profile_baseline(
                                baseline,
                                manifest,
                                inputs.stored_support_inputs,
                                max_content_bytes=max(
                                    config.profile.max_content_bytes,
                                    len(baseline["content"].encode()),
                                ),
                            )
                            blocks = parse_profile_blocks(
                                baseline["content"], baseline["support_ids"]
                            )
                        except ValueError:
                            pass
                        else:
                            candidate_keys = remaining
                            candidate_ids = [
                                identifier
                                for identifier in inputs.supported
                                if hashlib.sha256(identifier.encode()).hexdigest() in remaining
                            ]
                            actual_mode, fallback_reason = "incremental", None
            full_system, query = profile_system_and_query(instruction, response_schema)
            system = incremental_system(blocks) if actual_mode == "incremental" else full_system
            if dependencies:
                if inputs.waiting_source_ids:
                    raise StaleProfileWork("New Profile inputs are still processing")
                connection.execute(
                    "UPDATE work_units SET input_digest=%s,dependency_ids='{}',"
                    "updated_at=clock_timestamp() WHERE tenant_id=%s AND user_id=%s "
                    "AND work_unit_id=%s AND owner_id=%s AND fence=%s AND status='running'",
                    (target_identity, *key, claim.work_unit_id, worker_id, claim.fence),
                )
            elif target_identity != bytes(digest):
                raise StaleProfileWork("Profile inputs changed before generation")
            connection.execute(
                "UPDATE operations SET status='running',updated_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s",
                (*key, claim.operation_id),
            )
            needs_model = (
                bool(candidate_ids)
                if actual_mode == "incremental"
                else bool(inputs.prompt_inputs or instruction and inputs.exact_fields)
            )
            if response_schema is not None and not needs_model:
                raise InvalidProfileDocument("Structured Profile requires eligible evidence")
            if needs_model:
                _renew_profile_lease(connection, config, claim, worker_id)
                connection.execute(
                    "UPDATE attempts SET disposition='unknown_external_outcome',"
                    "request_ref='profile' "
                    "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s",
                    (*key, claim.work_unit_id, claim.attempt_id),
                )
        if needs_model:
            selection_started = time.monotonic()
            eligible_count = len(inputs.supported)
            packing = profile_packing(
                profile_id, instruction, packing_override or config.profile.evidence_packing
            )
            selection_db_ms = 0.0
            refill_candidates: list[dict] = []
            truncated_memory_ids: set[str] = set()
            counts: dict[str, int] = {}
            distances: dict[str, float] = {}
            if eligible_count:
                prefix = profile_query_prefix(config)
                model_stage = "embedding"
                embedding = models.embed(
                    (prefix + query,), timeout_seconds=config.profile.attempt_timeout_seconds
                )
                embedding_usage = embedding.usage.model_dump(mode="json")
                model_stage = None

                def select_candidates(candidate_scope):
                    nonlocal selection_db_ms, refill_candidates, truncated_memory_ids
                    refill = actual_mode == "full" and packing == "compact_refill"
                    db_started = time.monotonic()
                    with transaction() as connection:
                        bind_user(connection.cursor(), authority)
                        _guard(connection, claim, worker_id)
                        size = eligible_count if candidate_scope is None else len(candidate_scope)
                        counts = {}
                        if profile_id == "user" and instruction is None and size > 1:
                            counts = citation_counts(connection, authority, generation)
                        distances = rank_profile_candidates(
                            connection,
                            embedding.vectors[0],
                            (REFILL_LOOKAHEAD if refill else MAX_PROMPT_UNITS + int(bool(counts))),
                            candidate_ids=candidate_scope,
                        )
                        ranked = load_profile_inputs(
                            connection,
                            authority,
                            generation,
                            insights_enabled=config.index.insights_enabled,
                            selected_unit_ids=list(distances),
                            refill=refill,
                            include_manifest=True,
                        )
                        if ranked.manifest != inputs.manifest:
                            raise StaleProfileWork("Profile support changed during selection")
                        if identity_for(ranked.identity) != target_identity:
                            raise StaleProfileWork("Profile inputs changed during selection")
                        _renew_profile_lease(connection, config, claim, worker_id)
                    selection_db_ms += (time.monotonic() - db_started) * 1000
                    truncated_memory_ids = ranked.truncated_memory_ids
                    if refill:
                        # Hydration may skip an oversized linked unit. Keep the rank boundary.
                        tail = set(list(distances)[MAX_PROMPT_UNITS:])
                        refill_candidates = [u for u in ranked.prompt_inputs if u["id"] in tail]
                        return (
                            [u for u in ranked.prompt_inputs if u["id"] not in tail],
                            distances,
                            counts,
                        )
                    return ranked.prompt_inputs, distances, counts

                candidates, distances, counts = select_candidates(candidate_ids)
            else:
                candidates = []

            def pack_candidates():
                return pack_profile_request(
                    candidates,
                    distances=distances,
                    citation_counts=counts,
                    exact_fields=inputs.exact_fields,
                    instruction=instruction,
                    response_schema=response_schema,
                    system=system_for_generation_input(
                        config.models, "profile", system, config.profile.max_output_tokens
                    ),
                    max_input_tokens=config.profile.max_input_tokens,
                    max_memory_tokens=config.profile.max_memory_tokens,
                    counter=counter,
                    packing=packing if actual_mode == "full" else "standard",
                    refill_candidates=refill_candidates,
                    truncated_memory_ids=truncated_memory_ids,
                )

            try:
                packed = pack_candidates()
            except ValueError:
                if actual_mode != "incremental":
                    raise
                actual_mode, fallback_reason = "full", "incremental_input_budget"
                system = full_system
                candidates, distances, counts = select_candidates(None)
                packed = pack_candidates()
            selected_inputs = packed.inputs
            examined_before = (
                {
                    key
                    for key in baseline["input_manifest"]["examined"]
                    if manifest["units"].get(key) == baseline["input_manifest"]["units"].get(key)
                }
                if actual_mode == "incremental"
                else set()
            )
            examined = examined_before | {
                hashlib.sha256(item["id"].encode()).hexdigest() for item in selected_inputs
            }
            uncovered = eligible_count - len(examined)
            input_coverage = {
                "unexamined": uncovered - packed.uncovered,
                "budget_omitted": packed.uncovered,
                "selected": len(examined),
            }
            print(
                json.dumps(
                    {
                        "stage": "profile_selection",
                        "operation_id": claim.operation_id,
                        "eligible": eligible_count,
                        "candidates": len(candidates) + len(refill_candidates),
                        "citation_replaced": packed.citation_replaced,
                        "selection_db_ms": round(selection_db_ms, 2),
                        "packing": packing if actual_mode == "full" else "standard",
                        "grouped_facts": packed.grouped_facts,
                        "refilled": packed.refilled,
                        "packing_fallback": packed.packing_fallback,
                        "selected": len(selected_inputs),
                        "unexamined": input_coverage["unexamined"],
                        "mode": actual_mode,
                        "fallback_reason": fallback_reason,
                        "previously_examined": len(examined_before),
                        "budget_omitted": packed.uncovered,
                        "memory_tokens": packed.memory_tokens,
                        "memory_limit": config.profile.max_memory_tokens,
                        "input_tokens": packed.input_tokens,
                        "input_limit": config.profile.max_input_tokens,
                        "duration_ms": round((time.monotonic() - selection_started) * 1000, 2),
                    }
                ),
                flush=True,
            )
            model_stage = "profile"
            result = models.generate(
                "profile",
                system=compact_system(system) if packed.grouped_facts else system,
                user=packed.user,
                max_output_tokens=config.profile.max_output_tokens,
                timeout_seconds=config.profile.attempt_timeout_seconds,
            )
            content = result.content
            usage = result.usage.model_dump(mode="json")
            model_stage = None
            generation_calls = 1
            if (
                actual_mode == "full"
                and profile_id == "user"
                and instruction is None
                and packing in PUBLIC_PROFILE_PACKING
            ):
                manifest["packing"] = {
                    "requested": packing,
                    "applied": "compact" if packed.grouped_facts else "standard",
                    "grouped_facts": packed.grouped_facts,
                    "memory_tokens": packed.memory_tokens,
                    "input_tokens": usage.get("input_tokens"),
                    "fallback_reason": packed.packing_fallback,
                }
        else:
            content, usage, generation_calls = None, {}, 0
            embedding_usage = {}
            selected_inputs, uncovered = [], 0
            examined = (
                {
                    key
                    for key in baseline["input_manifest"]["examined"]
                    if manifest["units"].get(key) == baseline["input_manifest"]["units"].get(key)
                }
                if actual_mode == "incremental"
                else set()
            )
            uncovered = len(inputs.supported) - len(examined)
            input_coverage = {
                "unexamined": uncovered,
                "budget_omitted": 0,
                "selected": len(examined),
            }
        manifest["examined"] = sorted(examined)
        manifest["pending"] = sorted(candidate_keys - examined)
        if fallback_reason == "incremental_input_budget":
            manifest["fallback_reason"] = fallback_reason
        if actual_mode == "incremental":
            document = build_incremental_document(
                content if needs_model else '{"no_change":true,"edits":[]}',
                baseline,
                selected_inputs,
                max_content_bytes=config.profile.max_content_bytes,
            )
        else:
            document = build_profile_document(
                content,
                selected_inputs,
                inputs.exact_fields,
                instruction=instruction if needs_model else None,
                max_content_bytes=config.profile.max_content_bytes,
                append_exact_values=instruction is None,
                response_schema=response_schema,
            )
        with transaction() as connection:
            bind_user(connection.cursor(), authority)
            _guard(connection, claim, worker_id)
            current = load_profile_inputs(
                connection,
                authority,
                generation,
                insights_enabled=config.index.insights_enabled,
                include_manifest=True,
            )
            current_baseline = _latest_snapshot(connection, authority, profile_id)
            if _snapshot_fingerprint(current_baseline) != baseline_fingerprint:
                raise StaleProfileWork("Profile baseline changed during generation")
            if current.manifest != inputs.manifest:
                raise StaleProfileWork("Profile support changed during generation")
            if identity_for(current.identity) != target_identity:
                raise StaleProfileWork("Profile inputs changed during generation")
            user = connection.execute(
                "SELECT published_seq FROM users WHERE tenant_id=%s AND user_id=%s FOR UPDATE",
                key,
            ).fetchone()
            revision = connection.execute(
                "SELECT COALESCE(MAX(profile_revision),0)+1 FROM profiles "
                "WHERE tenant_id=%s AND user_id=%s AND profile_id=%s",
                (*key, profile_id),
            ).fetchone()[0]
            visible_from = user[0] + 1
            connection.execute(
                "UPDATE profiles SET visible_to=%s WHERE tenant_id=%s AND user_id=%s "
                "AND profile_id=%s AND visible_to IS NULL",
                (visible_from, *key, profile_id),
            )
            connection.execute(
                "INSERT INTO profiles(tenant_id,user_id,profile_id,profile_revision,sections,"
                'content,instruction,support_ids,"references",input_identity,policy_epoch,'
                "generation_id,visible_from,published_at,input_manifest,input_coverage) "
                "VALUES (%s,%s,%s,%s,'{}'::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,"
                "clock_timestamp(),%s,%s)",
                (
                    *key,
                    profile_id,
                    revision,
                    document["content"],
                    instruction,
                    Jsonb(document["support_ids"]),
                    Jsonb(document["references"]),
                    target_identity,
                    inputs.policy_epoch,
                    generation,
                    visible_from,
                    Jsonb(manifest),
                    Jsonb(input_coverage),
                ),
            )
            connection.execute(
                "UPDATE users SET published_seq=%s WHERE tenant_id=%s AND user_id=%s",
                (visible_from, *key),
            )
            connection.execute(
                "UPDATE profile_refresh_policies SET last_success_at=clock_timestamp(),"
                "last_full_at=CASE WHEN %s='full' THEN clock_timestamp() ELSE last_full_at END,"
                "pending_mode=CASE WHEN %s='full' THEN NULL ELSE pending_mode END,paused=false "
                "WHERE tenant_id=%s AND user_id=%s AND profile_id=%s",
                (actual_mode, actual_mode, *key, profile_id),
            )
            connection.execute(
                "UPDATE work_units SET status='succeeded',updated_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s",
                (*key, claim.work_unit_id),
            )
            connection.execute(
                "UPDATE attempts SET disposition='succeeded',usage=%s,"
                "finished_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s",
                (Jsonb(usage), *key, claim.work_unit_id, claim.attempt_id),
            )
            connection.execute(
                "UPDATE operations SET status='succeeded',stage_state=stage_state||%s,"
                "updated_at=clock_timestamp() WHERE tenant_id=%s AND user_id=%s "
                "AND operation_id=%s",
                (
                    Jsonb(
                        {
                            "profile_id": profile_id,
                            "mode": actual_mode,
                            "requested_mode": requested_mode or "incremental",
                            "fallback_reason": fallback_reason,
                            "pruned_blocks": pruned_blocks,
                            "profile_current": not inputs.pending_inputs and not uncovered,
                            "pending_inputs": inputs.pending_inputs,
                            "failed_inputs": inputs.failed_inputs,
                            "blocked_inputs": inputs.blocked_inputs,
                            "uncovered_inputs": uncovered,
                            "generation_calls": generation_calls,
                            "usage": receipt_usage(usage),
                            "embedding_usage": receipt_usage(embedding_usage),
                        }
                    ),
                    *key,
                    claim.operation_id,
                ),
            )
        print(
            json.dumps(
                {
                    "stage": "profile_refresh_published",
                    "operation_id": claim.operation_id,
                    "profile_id": profile_id,
                    "mode": actual_mode,
                    "fallback_reason": fallback_reason,
                    "pruned_blocks": pruned_blocks,
                    "generation_calls": generation_calls,
                    "uncovered_inputs": uncovered,
                    "duration_ms": round((time.monotonic() - started) * 1000, 2),
                }
            ),
            flush=True,
        )
    except Exception as error:
        if isinstance(error, ModelOutputError) and error.usage is not None:
            if model_stage == "embedding":
                embedding_usage = error.usage.model_dump(mode="json")
            elif model_stage == "profile":
                usage = error.usage.model_dump(mode="json")
        attempt_usage: dict[str, object] = dict(usage)
        if embedding_usage:
            attempt_usage["embedding_usage"] = embedding_usage
        retryable = (
            response_schema is not None
            and generation_calls > 0
            and isinstance(error, InvalidProfileDocument)
        )
        with transaction() as connection:
            bind_user(connection.cursor(), authority)
            connection.execute(
                "SELECT 1 FROM users WHERE tenant_id=%s AND user_id=%s FOR UPDATE", key
            )
            owned = connection.execute(
                "UPDATE work_units SET status=CASE WHEN %s AND attempts_remaining>0 "
                "THEN 'queued' ELSE 'failed_terminal' END,updated_at=clock_timestamp() "
                "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND owner_id=%s "
                "AND fence=%s AND status='running' AND lease_expires_at>clock_timestamp() "
                "RETURNING status",
                (
                    retryable,
                    *key,
                    claim.work_unit_id,
                    worker_id,
                    claim.fence,
                ),
            ).fetchone()
            retrying = owned is not None and owned[0] == "queued"
            # Direct cancellation fences publication but still owes the caller known usage.
            # An expired or replaced owner must leave settlement to the queue.
            if (
                not owned
                and not connection.execute(
                    "SELECT 1 FROM work_units WHERE tenant_id=%s AND user_id=%s "
                    "AND work_unit_id=%s AND status='cancelled' AND fence=%s",
                    (*key, claim.work_unit_id, claim.fence + 1),
                ).fetchone()
            ):
                raise
            if not (
                isinstance(error, httpx.RequestError)
                and not isinstance(error, httpx.ConnectTimeout)
                and model_stage != "embedding"
            ):
                connection.execute(
                    "UPDATE attempts SET disposition='failed',usage=COALESCE(%s,usage),"
                    "finished_at=clock_timestamp() "
                    "WHERE tenant_id=%s AND user_id=%s AND work_unit_id=%s AND attempt_id=%s "
                    "AND owner_id=%s AND fence=%s AND finished_at IS NULL",
                    (
                        Jsonb(attempt_usage) if attempt_usage else None,
                        *key,
                        claim.work_unit_id,
                        claim.attempt_id,
                        worker_id,
                        claim.fence,
                    ),
                )
            elif attempt_usage:
                connection.execute(
                    "UPDATE attempts SET usage=%s WHERE tenant_id=%s AND user_id=%s "
                    "AND work_unit_id=%s AND attempt_id=%s AND owner_id=%s AND fence=%s "
                    "AND finished_at IS NULL",
                    (
                        Jsonb(attempt_usage),
                        *key,
                        claim.work_unit_id,
                        claim.attempt_id,
                        worker_id,
                        claim.fence,
                    ),
                )
            if owned and not retrying and (profile_id == "user" or scope_identity is not None):
                connection.execute(
                    "UPDATE profile_refresh_policies SET paused=true FROM operations failed "
                    "WHERE profile_refresh_policies.tenant_id=failed.tenant_id "
                    "AND profile_refresh_policies.user_id=failed.user_id "
                    "AND profile_refresh_policies.profile_id="
                    "COALESCE(failed.stage_state->>'profile_id','user') "
                    "AND failed.tenant_id=%s AND failed.user_id=%s AND failed.operation_id=%s "
                    "AND NOT EXISTS (SELECT 1 FROM operations o "
                    "WHERE (o.tenant_id,o.user_id)=(failed.tenant_id,failed.user_id) "
                    "AND o.kind='refresh_profile' AND o.created_at>failed.created_at "
                    f"AND {PROFILE_REFRESH_ID_SQL}="  # noqa: S608
                    "profile_refresh_policies.profile_id)",
                    (*key, claim.operation_id),
                )
            if owned:
                if retrying:
                    retry_state: dict[str, object] = {
                        "error": type(error).__name__,
                        "error_detail": str(error),
                    }
                    if usage or interrupted:
                        retry_state["usage"] = receipt_usage(usage)
                    if embedding_usage or interrupted:
                        retry_state["embedding_usage"] = receipt_usage(embedding_usage)
                    connection.execute(
                        "UPDATE operations SET status='running',updated_at=clock_timestamp(),"
                        "stage_state=(stage_state||%s::jsonb)||jsonb_build_object("
                        "'retry_count',COALESCE((stage_state->>'retry_count')::int,0)+1) "
                        "WHERE tenant_id=%s AND user_id=%s AND operation_id=%s "
                        "AND status IN ('accepted','running')",
                        (Jsonb({"last_retry_error": retry_state}), *key, claim.operation_id),
                    )
                else:
                    failure_state: dict[str, object] = {"error": type(error).__name__}
                    if isinstance(error, InvalidProfileDocument):
                        failure_state["error_detail"] = str(error)
                    if usage or interrupted:
                        failure_state["usage"] = receipt_usage(usage)
                    if embedding_usage or interrupted:
                        failure_state["embedding_usage"] = receipt_usage(embedding_usage)
                    connection.execute(
                        "UPDATE operations SET status='partial_failed',"
                        "stage_state=stage_state||%s,"
                        "updated_at=clock_timestamp() WHERE tenant_id=%s AND user_id=%s "
                        "AND operation_id=%s",
                        (Jsonb(failure_state), *key, claim.operation_id),
                    )
        raise
