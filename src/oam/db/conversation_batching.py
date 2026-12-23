"""Durable turn staging serialized with ordinary user source admission."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from secrets import token_hex
from typing import Literal

from psycopg import Connection
from pydantic import TypeAdapter

from oam.auth.credentials import AuthorizedUser
from oam.config import OAMConfig
from oam.contracts.conversation_batching import (
    ConversationTurnAppend,
    ConversationTurnReceipt,
    ConversationTurnStatus,
)
from oam.contracts.evidence import RetainMessages, resource_references, resource_user_index
from oam.contracts.retain import RetainInteraction, RetainMessage
from oam.db.context import bind_user
from oam.db.memory_settings import read_memory_settings
from oam.db.queue_admission import QueueAdmissionFull
from oam.db.sources import LOCK_USER_SQL, IdempotencyConflict, require_resource_refs
from oam.tokens import estimate_units, estimated_tokens

# The operation queue limit also caps the number of untransferred turns per user.
MAX_PENDING_TURN_BYTES = 64 * 1024 * 1024
MESSAGES = TypeAdapter(RetainMessages)


class ConversationTurnUnavailable(LookupError):
    pass


class ConversationTurnTransferred(RuntimeError):
    pass


class ConversationMessageTooLarge(ValueError):
    pass


@dataclass(frozen=True)
class InteractionLimits:
    max_messages: int
    max_bytes: int
    message_wire_budget: int

    @classmethod
    def for_user(cls, config: OAMConfig, user_id: str) -> InteractionLimits:
        empty_body = RetainInteraction.model_construct(
            user_id=user_id, input_type="interaction", messages=[]
        )
        overhead = len(empty_body.model_dump_json(exclude_none=True).encode())
        return cls(
            config.ingest.max_messages,
            config.ingest.max_bytes,
            config.api.max_request_bytes - overhead,
        )

    def fits(self, count: int, content_bytes: int, encoded_bytes: int) -> bool:
        return (
            count <= self.max_messages
            and content_bytes <= self.max_bytes
            and encoded_bytes - 1 <= self.message_wire_budget
        )


def part_sizes(messages: list[RetainMessage]) -> list[tuple[int, int, int]]:
    """A linked reply and its original user must fit in the same interaction."""
    ends = {
        resource_user_index(messages, index): index + 1
        for index, message in enumerate(messages)
        if message.resource_refs
    }
    sizes = []
    start = 0
    while start < len(messages):
        end = ends.get(start, start + 1)
        group = messages[start:end]
        # Include one delimiter per message and remove the final delimiter in fits().
        content = sum(len(message.content.encode()) for message in group)
        wire = sum(len(message.model_dump_json().encode()) + 1 for message in group)
        sizes.append((len(group), content, wire))
        start = end
    return sizes


def lock_conversation_user(connection: Connection, authority: AuthorizedUser) -> bool:
    bind_user(connection, authority)
    return (
        connection.execute(LOCK_USER_SQL, (authority.tenant_id, authority.user_id)).fetchone()
        is not None
    )


def _deadline(received_at: datetime, seconds: int) -> datetime:
    highest = datetime.max.replace(tzinfo=UTC)
    if seconds >= (highest - received_at).total_seconds():
        return highest
    return received_at + timedelta(seconds=seconds)


def append_turn(
    connection: Connection,
    authority: AuthorizedUser,
    config: OAMConfig,
    body: ConversationTurnAppend,
    idempotency_key: str,
) -> ConversationTurnReceipt:
    scope = (authority.tenant_id, authority.user_id)
    conversation = (*scope, body.conversation_id)
    request_hash = hashlib.sha256(body.model_dump_json().encode()).digest()
    if not lock_conversation_user(connection, authority):
        raise PermissionError("user is unavailable")
    replay = connection.execute(
        "SELECT turn_id,request_hash FROM conversation_turns WHERE "
        "(tenant_id,user_id,conversation_id,idempotency_key)=(%s,%s,%s,%s)",
        (*conversation, idempotency_key),
    ).fetchone()
    if replay is not None:
        if bytes(replay[1]) != request_hash:
            raise IdempotencyConflict("turn key already has another payload")
        return ConversationTurnReceipt(turn_id=replay[0])

    require_resource_refs(connection.cursor(), authority, resource_references(body.messages))
    settings = read_memory_settings(connection, for_share=True).conversation_batching(config)
    limits = InteractionLimits.for_user(config, authority.user_id)
    if any(not limits.fits(*size) for size in part_sizes(body.messages)):
        raise ConversationMessageTooLarge("a message or linked reply exceeds interaction limits")
    payload = MESSAGES.dump_json(body.messages)
    capacity = connection.execute(
        "SELECT count(*),COALESCE(sum(pending_bytes),0) FROM conversation_turns "
        "WHERE (tenant_id,user_id)=(%s,%s) AND messages IS NOT NULL",
        scope,
    ).fetchone()
    assert capacity is not None
    pending_count, pending_bytes = capacity
    if (
        pending_count >= config.queue.max_pending_per_user
        or pending_bytes + len(payload) > MAX_PENDING_TURN_BYTES
    ):
        if len(payload) > MAX_PENDING_TURN_BYTES:
            raise ConversationMessageTooLarge("the completed turn exceeds staging byte capacity")
        raise QueueAdmissionFull("user turn staging capacity is full")

    clock = connection.execute("SELECT clock_timestamp()").fetchone()
    assert clock is not None
    now = clock[0]
    open_batch = connection.execute(
        "SELECT batch_id,max_turns,idle_seconds,max_estimated_tokens,due_at,fixed_window "
        "FROM conversation_batches WHERE (tenant_id,user_id,conversation_id)=(%s,%s,%s) "
        "AND state='pending'",
        conversation,
    ).fetchone()
    if open_batch is not None and now >= open_batch[4]:
        connection.execute(
            "UPDATE conversation_batches SET state='frozen' "
            "WHERE (tenant_id,user_id,batch_id)=(%s,%s,%s)",
            (*scope, open_batch[0]),
        )
        open_batch = None

    if open_batch is None:
        fixed_window = not settings.enabled
        max_turns, idle_seconds, max_tokens = (
            settings.max_turns,
            settings.idle_seconds,
            settings.max_estimated_tokens,
        )
        inserted = connection.execute(
            "INSERT INTO conversation_batches "
            "(tenant_id,user_id,conversation_id,state,max_turns,idle_seconds,max_estimated_tokens,"
            "due_at,fixed_window) "
            "VALUES (%s,%s,%s,'pending',%s,%s,%s,%s,%s) RETURNING batch_id",
            (
                *conversation,
                max_turns,
                idle_seconds,
                max_tokens,
                _deadline(now, settings.window_seconds if fixed_window else idle_seconds),
                fixed_window,
            ),
        ).fetchone()
        assert inserted is not None
        batch_id = inserted[0]
    else:
        batch_id, max_turns, idle_seconds, max_tokens, _, fixed_window = open_batch

    turn_id = f"turn_{token_hex(16)}"
    batch = (*scope, batch_id)
    connection.execute(
        "INSERT INTO conversation_turns "
        "(tenant_id,user_id,batch_id,turn_id,conversation_id,idempotency_key,principal_id,request_hash,"
        "received_at,messages,estimated_units) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            *batch,
            turn_id,
            body.conversation_id,
            idempotency_key,
            authority.principal_id,
            request_hash,
            now,
            payload,
            sum(estimate_units(message.content) for message in body.messages),
        ),
    )
    if not fixed_window:
        count, units, _ = _pending_batch(connection, batch)
        freeze = count >= max_turns or estimated_tokens(units) >= max_tokens
        connection.execute(
            "UPDATE conversation_batches SET state=%s,due_at=%s "
            "WHERE (tenant_id,user_id,batch_id)=(%s,%s,%s)",
            (
                "frozen" if freeze else "pending",
                now if freeze else _deadline(now, idle_seconds),
                *batch,
            ),
        )
    return ConversationTurnReceipt(turn_id=turn_id)


def _pending_batch(connection: Connection, batch: tuple[str, str, int]):
    summary = connection.execute(
        "SELECT count(*),COALESCE(sum(estimated_units),0),max(received_at) "
        "FROM conversation_turns WHERE (tenant_id,user_id,batch_id)=(%s,%s,%s) "
        "AND messages IS NOT NULL",
        batch,
    ).fetchone()
    assert summary is not None
    return summary


def turn_status(
    connection: Connection,
    authority: AuthorizedUser,
    turn_id: str,
    *,
    withdraw: bool,
) -> ConversationTurnStatus:
    scope = (authority.tenant_id, authority.user_id)
    if withdraw:
        if not lock_conversation_user(connection, authority):
            raise PermissionError("user is unavailable")
    else:
        bind_user(connection, authority)
    if withdraw:
        _withdraw_turn(connection, scope, turn_id)
    row = connection.execute(
        "SELECT t.conversation_id,t.received_at,t.withdrawn,t.messages IS NULL,"
        "b.state,b.blocked_reason,"
        "COALESCE((SELECT jsonb_agg(jsonb_build_object('source_id',p.source_id,"
        "'operation_id',p.operation_id) "
        "ORDER BY p.accepted_seq) FROM conversation_turn_parts p WHERE "
        "(p.tenant_id,p.user_id,p.turn_id)=(t.tenant_id,t.user_id,t.turn_id)),'[]') "
        "FROM conversation_turns t JOIN conversation_batches b USING (tenant_id,user_id,batch_id) "
        "WHERE (t.tenant_id,t.user_id,t.turn_id)=(%s,%s,%s)",
        (*scope, turn_id),
    ).fetchone()
    if row is None:
        raise ConversationTurnUnavailable
    conversation_id, received_at, withdrawn, complete, batch_state, blocked_reason, parts = row
    state: Literal["pending", "frozen", "blocked", "materialized", "withdrawn"]
    if withdrawn or complete:
        blocked_reason = None
        state = "withdrawn" if withdrawn else "materialized"
    else:
        state = "blocked" if blocked_reason else batch_state
    return ConversationTurnStatus(
        turn_id=turn_id,
        conversation_id=conversation_id,
        received_at=received_at,
        status=state,
        blocked_reason=blocked_reason,
        parts=parts,
    )


def _withdraw_turn(connection: Connection, scope: tuple[str, str], turn_id: str) -> None:
    row = connection.execute(
        "SELECT t.batch_id,t.withdrawn,b.state,b.idle_seconds,b.fixed_window,"
        "EXISTS(SELECT 1 FROM conversation_turn_parts p WHERE "
        "(p.tenant_id,p.user_id,p.turn_id)=(t.tenant_id,t.user_id,t.turn_id)) "
        "FROM conversation_turns t JOIN conversation_batches b USING (tenant_id,user_id,batch_id) "
        "WHERE (t.tenant_id,t.user_id,t.turn_id)=(%s,%s,%s)",
        (*scope, turn_id),
    ).fetchone()
    if row is None:
        raise ConversationTurnUnavailable
    batch_id, withdrawn, batch_state, idle_seconds, fixed_window, transferred = row
    if withdrawn:
        return
    if transferred:
        raise ConversationTurnTransferred
    connection.execute(
        "UPDATE conversation_turns SET messages=NULL,estimated_units=0,withdrawn=true "
        "WHERE (tenant_id,user_id,turn_id)=(%s,%s,%s)",
        (*scope, turn_id),
    )
    batch = (*scope, batch_id)
    count, _, latest = _pending_batch(connection, batch)
    if count == 0:
        connection.execute(
            "UPDATE conversation_batches SET state='done',blocked_reason=NULL "
            "WHERE (tenant_id,user_id,batch_id)=(%s,%s,%s)",
            batch,
        )
    elif batch_state == "pending" and not fixed_window:
        connection.execute(
            "UPDATE conversation_batches SET due_at=%s "
            "WHERE (tenant_id,user_id,batch_id)=(%s,%s,%s)",
            (_deadline(latest, idle_seconds), *batch),
        )
