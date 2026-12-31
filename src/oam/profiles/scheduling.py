"""Optional automatic Profile admission through the existing durable worker path."""

from __future__ import annotations

import logging
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from croniter import croniter
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from oam.auth.credentials import AuthorizedUser
from oam.config import PUBLIC_PROFILE_PACKING, OAMConfig, ProfileConfig
from oam.db.context import bind_user
from oam.db.pools import worker_content_transaction
from oam.operations.repository import (
    PROFILE_REFRESH_ID_SQL,
    OperationNotCancellable,
    OperationRepository,
)
from oam.profiles.schema import schema_fingerprint
from oam.profiles.service import ProfileNotFound, ProfileService

logger = logging.getLogger(__name__)


def schedule_decision(
    settings: ProfileConfig, state: dict, now: datetime, *, changed: bool, ready: bool
) -> str | None:
    if not settings.automatic_refresh_enabled:
        return None

    def due(expression, last):
        if not expression:
            return False
        boundary = croniter(expression, now.astimezone(UTC) + timedelta(microseconds=1)).get_prev(
            datetime
        )
        return last is None or boundary > last

    last, full = state.get("last_success_at"), state.get("last_full_at")
    full_due = due(settings.full_refresh_cron, full) and (
        full is None or last is None or last > full
    )
    if full_due:
        return "full"
    ordinary_due = (
        due(settings.refresh_cron, last) or settings.refresh_after_consolidation and ready
    )
    if changed and ordinary_due:
        return settings.refresh_mode
    return None


class _TransactionPool:
    """Let existing admission reuse the user lock and its enclosing transaction."""

    def __init__(self, connection):
        self.connection_value = connection

    def connection(self):
        return nullcontext(self.connection_value)


def resolve_profile_policy(system: ProfileConfig, *levels: dict) -> ProfileConfig:
    settings = system.model_dump()
    for overrides in levels:
        fields = dict(overrides)
        if "mode" in fields:
            fields["refresh_mode"] = fields.pop("mode")
        if fields.get("refresh_cron"):
            fields["refresh_cron"] = fields["refresh_cron"].strip()
        if fields.get("refresh_cron") and fields.get("refresh_after_consolidation"):
            raise ValueError("Choose either refresh_cron or refresh_after_consolidation")
        if fields.get("refresh_cron"):
            settings["refresh_after_consolidation"] = False
        if fields.get("refresh_after_consolidation"):
            settings["refresh_cron"] = None
        settings.update(fields)
    return ProfileConfig.model_validate(settings)


def _policy_fields(settings: ProfileConfig, *, include_packing: bool) -> dict:
    fields = {
        "mode": settings.refresh_mode,
        "refresh_cron": settings.refresh_cron,
        "full_refresh_cron": settings.full_refresh_cron,
        "refresh_after_consolidation": settings.refresh_after_consolidation,
        "min_refresh_interval_seconds": settings.min_refresh_interval_seconds,
    }
    if include_packing and settings.evidence_packing in PUBLIC_PROFILE_PACKING:
        fields["evidence_packing"] = settings.evidence_packing
    return fields


class ProfileAlreadyExists(ValueError):
    pass


class ProfileRefreshInProgress(RuntimeError):
    """A refresh may still publish using the previous generation settings."""


def _refresh_active(connection, key: tuple[str, str], profile_id: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM operations o WHERE tenant_id=%s AND user_id=%s "
            f"AND kind='refresh_profile' AND {PROFILE_REFRESH_ID_SQL}=%s "  # noqa: S608
            "AND status IN ('accepted','running') LIMIT 1",
            (*key, profile_id),
        ).fetchone()
        is not None
    )


class ProfilePolicyService:
    def __init__(self, config: OAMConfig, pool):
        self.config, self.pool = config, pool

    def list_profiles(self, authority: AuthorizedUser) -> dict:
        if not authority.allows("memory:read"):
            raise PermissionError("Profile read is denied")
        with self.pool.connection() as connection, connection.transaction():
            bind_user(connection.cursor(), authority)
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    "SELECT profile_id,instruction,name,response_schema "
                    "FROM profile_refresh_policies "
                    "WHERE tenant_id=%s AND user_id=%s ORDER BY profile_id != 'user',profile_id",
                    (authority.tenant_id, authority.user_id),
                )
                items = cursor.fetchall()
                for item in items:
                    if item["response_schema"] is None:
                        del item["response_schema"]
                    if item["name"] is None:
                        del item["name"]
                return {"items": items}

    def create(
        self,
        authority: AuthorizedUser,
        profile_id: str | None,
        instruction: str | None,
        *,
        name: str | None = None,
        response_schema: dict | None = None,
    ) -> dict:
        if not authority.allows("memory:append") or not authority.allows("memory:read"):
            raise PermissionError("Profile creation is denied")
        profile_id = profile_id or f"profile_{uuid4().hex}"
        with self.pool.connection() as connection, connection.transaction():
            bind_user(connection.cursor(), authority)
            row = connection.execute(
                "INSERT INTO profile_refresh_policies "
                "(tenant_id,user_id,profile_id,instruction,name,response_schema) "
                "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING profile_id",
                (
                    authority.tenant_id,
                    authority.user_id,
                    profile_id,
                    instruction,
                    name,
                    Jsonb(response_schema) if response_schema is not None else None,
                ),
            ).fetchone()
            if not row:
                raise ProfileAlreadyExists(profile_id)
        result: dict = {"profile_id": profile_id, "instruction": instruction}
        if response_schema is not None:
            result["response_schema"] = response_schema
        if name is not None:
            result["name"] = name
        return result

    def remove(self, authority: AuthorizedUser, profile_id: str) -> None:
        if not authority.allows("source:delete") or not authority.allows("memory:append"):
            raise PermissionError("Profile removal is denied")
        if profile_id == "user":
            raise ValueError("The built-in Profile cannot be removed")
        key = (authority.tenant_id, authority.user_id)
        with self.pool.connection() as connection, connection.transaction():
            bind_user(connection.cursor(), authority)
            # Take the same lock as refresh admission and publication.
            connection.execute(
                "SELECT 1 FROM users WHERE tenant_id=%s AND user_id=%s FOR UPDATE", key
            )
            removed = connection.execute(
                "DELETE FROM profile_refresh_policies WHERE tenant_id=%s AND user_id=%s "
                "AND profile_id=%s",
                (*key, profile_id),
            )
            if not removed.rowcount:
                return
            active = connection.execute(
                "SELECT operation_id FROM operations o WHERE tenant_id=%s AND user_id=%s "
                f"AND kind='refresh_profile' AND {PROFILE_REFRESH_ID_SQL}=%s "  # noqa: S608
                "AND status IN ('accepted','running')",
                (*key, profile_id),
            ).fetchall()
            operations = OperationRepository()
            for (operation_id,) in active:
                try:
                    operations.cancel(connection, authority, operation_id)
                except OperationNotCancellable:
                    # A worker may have marked the operation terminal before cancellation.
                    continue
            connection.execute(
                "DELETE FROM profiles WHERE tenant_id=%s AND user_id=%s AND profile_id=%s",
                (*key, profile_id),
            )
            connection.execute(
                "UPDATE operations SET stage_state="
                "stage_state-'instruction'-'response_schema'-'error_detail'"
                "-'last_retry_error'-'retry_count' "
                "WHERE tenant_id=%s AND user_id=%s AND kind='refresh_profile' "
                "AND stage_state->>'profile_id'=%s AND stage_state ? 'instruction'",
                (*key, profile_id),
            )
            # Withdraw retained exports built from the previous set of profiles.
            connection.execute(
                "UPDATE users SET projection_epoch=projection_epoch+1 "
                "WHERE tenant_id=%s AND user_id=%s",
                key,
            )

    def policy(
        self, authority: AuthorizedUser, profile_id: str | None = None, patch: dict | None = None
    ) -> dict:
        if not authority.allows("memory:read") or (
            patch is not None and not authority.allows("memory:append")
        ):
            raise PermissionError("Profile policy access is denied")
        key = (authority.tenant_id, authority.user_id)
        with self.pool.connection() as connection, connection.transaction():
            bind_user(connection.cursor(), authority)
            with connection.cursor(row_factory=dict_row) as cursor:
                # Serialize parent and child edits in the same order as worker admission.
                locking = " FOR UPDATE" if patch is not None else " FOR SHARE"
                cursor.execute(
                    "SELECT profile_refresh_overrides FROM users WHERE tenant_id=%s AND user_id=%s"
                    + locking,
                    key,
                )
                user = cursor.fetchone()
                if not user:
                    raise PermissionError("User unavailable")
                user_overrides = user["profile_refresh_overrides"]
                cursor.execute(
                    "SELECT overrides,paused,pending_mode,last_success_at,last_full_at,"
                    "instruction,response_schema "
                    "FROM profile_refresh_policies WHERE tenant_id=%s "
                    "AND user_id=%s AND profile_id=%s",
                    (*key, profile_id if profile_id is not None else "user"),
                )
                row = cursor.fetchone()
                if not row:
                    raise ProfileNotFound(profile_id)
                overrides = dict(user_overrides if profile_id is None else row["overrides"])
                instruction, schema = row["instruction"], row["response_schema"]
                if patch is not None and profile_id is not None:
                    patch = patch.copy()
                    instruction = patch.pop("instruction", instruction)
                    schema = patch.pop("response_schema", schema if instruction else None)
                    if schema is not None and instruction is None:
                        raise ValueError("response_schema requires an instruction")
                    changed = instruction != row["instruction"] or schema_fingerprint(
                        schema
                    ) != schema_fingerprint(row["response_schema"])
                    if changed and _refresh_active(connection, key, profile_id):
                        raise ProfileRefreshInProgress(profile_id)
                include_packing = profile_id is None or (
                    profile_id == "user" and instruction is None
                )
                if patch is not None:
                    if not include_packing and patch.get("evidence_packing") is not None:
                        raise ValueError(
                            "evidence_packing requires default instructions on the Default Profile"
                        )
                    if patch.get("refresh_cron") and "refresh_after_consolidation" not in patch:
                        overrides.pop("refresh_after_consolidation", None)
                    if patch.get("refresh_after_consolidation") and "refresh_cron" not in patch:
                        overrides.pop("refresh_cron", None)
                    for name, value in patch.items():
                        if value is None:
                            overrides.pop(name, None)
                        else:
                            overrides[name] = value
                parent = self.config.profile
                if profile_id is not None:
                    parent = resolve_profile_policy(parent, user_overrides)
                settings = resolve_profile_policy(parent, overrides)
                if patch is not None and profile_id is None:
                    cursor.execute(
                        "UPDATE users SET profile_refresh_overrides=%s "
                        "WHERE tenant_id=%s AND user_id=%s",
                        (Jsonb(overrides), *key),
                    )
                elif patch is not None:
                    cursor.execute(
                        "UPDATE profile_refresh_policies SET overrides=%s,"
                        "instruction=%s,response_schema=%s,next_check_at=clock_timestamp() "
                        "WHERE tenant_id=%s AND user_id=%s AND profile_id=%s",
                        (
                            Jsonb(overrides),
                            instruction,
                            Jsonb(schema) if schema is not None else None,
                            *key,
                            profile_id,
                        ),
                    )
                return {
                    **(
                        {"instruction": instruction, "response_schema": schema}
                        if profile_id is not None
                        else {}
                    ),
                    "baseline": _policy_fields(parent, include_packing=include_packing),
                    "policy": _policy_fields(settings, include_packing=include_packing),
                    "overrides": overrides,
                    "paused": row["paused"],
                    "pending_mode": row["pending_mode"],
                    "last_success_at": row["last_success_at"].isoformat()
                    if row["last_success_at"]
                    else None,
                    "last_full_at": row["last_full_at"].isoformat()
                    if row["last_full_at"]
                    else None,
                }


def admit_scheduled_profile(
    config: OAMConfig, pool, tenant_id: str, user_id: str, profile_id: str = "user"
) -> bool:
    if not config.profile.enabled:
        return False
    authority = AuthorizedUser(
        "worker", tenant_id, f"user:{user_id}", user_id, frozenset({"memory:read", "memory:append"})
    )
    key = (tenant_id, user_id)
    with worker_content_transaction(pool) as connection:
        bind_user(connection.cursor(), authority)
        user = connection.execute(
            "SELECT profile_refresh_overrides FROM users WHERE tenant_id=%s AND user_id=%s "
            "AND state='active' FOR UPDATE",
            key,
        ).fetchone()
        if user is None:
            return False
        grant = connection.execute(
            "SELECT oam_authorize_user(%s,%s,%s,'memory:read'),"
            "oam_authorize_user(%s,%s,%s,'memory:append')",
            (
                tenant_id,
                authority.principal_id,
                user_id,
                tenant_id,
                authority.principal_id,
                user_id,
            ),
        ).fetchone()
        if not grant or not all(grant):
            return False
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                "SELECT overrides,paused,pending_mode,last_full_at,last_admitted_at,"
                "COALESCE(last_success_at, (SELECT s.published_at FROM profiles s "
                "WHERE (s.tenant_id,s.user_id,s.profile_id)=(p.tenant_id,p.user_id,p.profile_id) "
                "AND s.visible_to IS NULL ORDER BY s.profile_revision DESC LIMIT 1)) "
                "AS last_success_at, clock_timestamp() AS checked_at "
                "FROM profile_refresh_policies p WHERE tenant_id=%s AND user_id=%s "
                "AND profile_id=%s FOR UPDATE OF p",
                (*key, profile_id),
            )
            state = cursor.fetchone()
        if not state or state["paused"]:
            return False
        settings = resolve_profile_policy(config.profile, user[0], state["overrides"])
        if not settings.automatic_refresh_enabled:
            return False
        now = state["checked_at"]
        floor = max(
            (
                value
                for value in (state["last_admitted_at"], state["last_success_at"])
                if value is not None
            ),
            default=None,
        )
        if floor and (now - floor).total_seconds() < settings.min_refresh_interval_seconds:
            return False
        service = ProfileService(config, _TransactionPool(connection))
        view, eligible = service.read_with_eligibility(
            authority, config.profile.max_response_tokens, profile_id=profile_id
        )
        # The pending count includes terminal Insight failures.
        ready = view["pending_inputs"] == view["failed_inputs"]
        # Uncovered unchanged inputs do not cause repeated generation.
        changed = view["freshness"] in {"missing", "dirty", "stale"}
        mode = schedule_decision(settings, state, now, changed=changed, ready=ready)
        # A stale default Profile can still clear retracted claims without generation.
        if not eligible and (view["freshness"] != "stale" or view.get("instruction") is not None):
            mode = None
        if mode != state["pending_mode"]:
            connection.execute(
                "UPDATE profile_refresh_policies SET pending_mode=%s "
                "WHERE tenant_id=%s AND user_id=%s AND profile_id=%s",
                (mode, *key, profile_id),
            )
        if mode is None:
            return False
        if not ready or _refresh_active(connection, key, profile_id):
            return False
        outcome = service.refresh(authority, mode=mode, profile_id=profile_id)
        connection.execute(
            "UPDATE profile_refresh_policies SET pending_mode=NULL,last_admitted_at=%s "
            "WHERE tenant_id=%s AND user_id=%s AND profile_id=%s",
            (now, *key, profile_id),
        )
        logger.info(
            "profile_auto_admission",
            extra={
                "tenant_id": tenant_id,
                "user_id": user_id,
                "profile_id": profile_id,
                "mode": mode,
                "outcome": outcome["status"],
            },
        )
        return outcome["status"] == "accepted"


def run_profile_schedule_tick(
    config: OAMConfig, queue_pool, content_pool, *, stop_event=None, on_poll_interval=None
) -> int:
    from oam.db.memory_settings import read_memory_settings

    with worker_content_transaction(content_pool) as connection:
        config = read_memory_settings(connection, for_share=True).with_profile(config)
    if on_poll_interval is not None:
        on_poll_interval(config.profile.schedule_poll_seconds)
    if not config.profile.enabled:
        return 0
    with queue_pool.connection() as connection, connection.transaction():
        rows = connection.execute(
            "SELECT tenant_id,user_id,profile_id FROM oam_due_profile_instances(%s,%s,%s)",
            (
                config.profile.schedule_batch_size,
                config.profile.schedule_poll_seconds,
                config.profile.automatic_refresh_enabled,
            ),
        ).fetchall()
    admitted = 0
    for tenant_id, user_id, profile_id in rows:
        if stop_event is not None and stop_event.is_set():
            break
        try:
            admitted += admit_scheduled_profile(
                config, content_pool, tenant_id, user_id, profile_id
            )
        except Exception as error:
            # One user's temporary capacity/input failure must not starve the rest.
            logger.warning(
                "profile_auto_admission_failed",
                extra={
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "profile_id": profile_id,
                    "error_type": type(error).__name__,
                },
            )
    return admitted
