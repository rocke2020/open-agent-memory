"""Move bounded staged interaction parts into the existing source queue."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from threading import Event

from psycopg import Connection
from psycopg_pool import ConnectionPool

from oam.auth.credentials import AuthorizedUser
from oam.config import OAMConfig
from oam.contracts.retain import RetainInteraction, RetainMessage
from oam.db.conversation_batching import (
    MESSAGES,
    ConversationMessageTooLarge,
    InteractionLimits,
    lock_conversation_user,
    part_sizes,
)
from oam.db.interaction_admission import interaction_command
from oam.db.pools import worker_content_transaction
from oam.db.queue_admission import QueueAdmissionFull
from oam.db.sources import SourceRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PartSlice:
    turn_id: str
    principal_id: str
    messages: list[RetainMessage]
    remainder: list[RetainMessage]


def _take_part(connection: Connection, batch: tuple[str, str, int], limits: InteractionLimits):
    rows = connection.execute(
        "SELECT turn_id,principal_id,messages FROM conversation_turns "
        "WHERE (tenant_id,user_id,batch_id)=(%s,%s,%s) AND messages IS NOT NULL "
        "ORDER BY position LIMIT %s",
        (*batch, limits.max_messages),
    )
    part: list[PartSlice] = []
    count = content_bytes = wire_bytes = 0
    for turn_id, principal_id, payload in rows:
        turn = MESSAGES.validate_json(payload)
        sizes = part_sizes(turn)
        turn_content = sum(size[1] for size in sizes)
        turn_wire = sum(size[2] for size in sizes)
        turn_fits = limits.fits(len(turn), turn_content, turn_wire)
        if turn_fits:
            if not limits.fits(
                count + len(turn), content_bytes + turn_content, wire_bytes + turn_wire
            ):
                break
            part.append(PartSlice(turn_id, principal_id, turn, []))
            count += len(turn)
            content_bytes += turn_content
            wire_bytes += turn_wire
            continue

        # Split a turn larger than one part, preserving its message order.
        take = 0
        for length, body_bytes, encoded_bytes in sizes:
            if not limits.fits(
                count + length, content_bytes + body_bytes, wire_bytes + encoded_bytes
            ):
                break
            take += length
            count += length
            content_bytes += body_bytes
            wire_bytes += encoded_bytes
        if take:
            part.append(PartSlice(turn_id, principal_id, turn[:take], turn[take:]))
        elif not part:
            raise ConversationMessageTooLarge("staged message exceeds current interaction limits")
        break
    return part


def _materialize_one(
    config: OAMConfig,
    content_pool: ConnectionPool,
    environment: Mapping[str, str],
    batch: tuple[str, str, int],
) -> int:
    tenant_id, user_id, _ = batch
    authority = AuthorizedUser(
        credential_id="conversation-batching",
        tenant_id=tenant_id,
        user_id=user_id,
        principal_id="conversation-batching",
        capabilities=frozenset({"memory:append"}),
    )
    with worker_content_transaction(content_pool) as connection:
        if not lock_conversation_user(connection, authority):
            return 0
        due = connection.execute(
            "SELECT EXISTS(SELECT 1 FROM conversation_batches b "
            "WHERE (b.tenant_id,b.user_id,b.batch_id)=(%s,%s,%s) "
            "AND b.state <> 'done' AND b.due_at <= clock_timestamp() AND NOT EXISTS ("
            "SELECT 1 FROM conversation_batches prior WHERE "
            "(prior.tenant_id,prior.user_id,prior.conversation_id)="
            "(b.tenant_id,b.user_id,b.conversation_id) "
            "AND prior.state <> 'done' AND prior.batch_id < b.batch_id))",
            batch,
        ).fetchone()
        if due is None or not due[0]:
            return 0

        try:
            part = _take_part(connection, batch, InteractionLimits.for_user(config, user_id))
            if part:
                _admit_part(connection, authority, part, config, environment)
        except (QueueAdmissionFull, ConversationMessageTooLarge) as exc:
            delay, reason = (
                (5, "source_queue_full")
                if isinstance(exc, QueueAdmissionFull)
                else (60, "interaction_limits")
            )
            connection.execute(
                "UPDATE conversation_batches SET state='frozen',blocked_reason=%s,"
                "due_at=clock_timestamp() + make_interval(secs => %s) "
                "WHERE (tenant_id,user_id,batch_id)=(%s,%s,%s)",
                (reason, delay, *batch),
            )
            return 0

        connection.execute(
            "UPDATE conversation_batches SET blocked_reason=NULL,due_at=clock_timestamp(),"
            "state=CASE WHEN EXISTS(SELECT 1 FROM conversation_turns t WHERE "
            "(t.tenant_id,t.user_id,t.batch_id)=(%s,%s,%s) AND t.messages IS NOT NULL) "
            "THEN 'frozen' ELSE 'done' END WHERE (tenant_id,user_id,batch_id)=(%s,%s,%s)",
            (*batch, *batch),
        )
        return int(bool(part))


def _admit_part(
    connection: Connection,
    authority: AuthorizedUser,
    part: list[PartSlice],
    config: OAMConfig,
    environment: Mapping[str, str],
) -> None:
    owner = AuthorizedUser(
        credential_id=authority.credential_id,
        tenant_id=authority.tenant_id,
        user_id=authority.user_id,
        principal_id=part[0].principal_id,
        capabilities=authority.capabilities,
    )
    body = RetainInteraction(
        user_id=owner.user_id,
        input_type="interaction",
        messages=[message for item in part for message in item.messages],
    )
    command = interaction_command(config, environment, body, staged=True)
    receipt = SourceRepository().accept(
        connection,
        owner,
        command,
        max_pending_per_user=config.queue.max_pending_per_user,
        indexing_config=config,
    )
    for item in part:
        turn = (owner.tenant_id, owner.user_id, item.turn_id)
        connection.execute(
            "INSERT INTO conversation_turn_parts "
            "(tenant_id,user_id,turn_id,accepted_seq,operation_id,source_id) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (*turn, receipt.accepted_seq, receipt.operation_id, command.source_id),
        )
        connection.execute(
            "UPDATE conversation_turns SET messages=%s,estimated_units=0 "
            "WHERE (tenant_id,user_id,turn_id)=(%s,%s,%s)",
            (MESSAGES.dump_json(item.remainder) if item.remainder else None, *turn),
        )


def run_conversation_batching_tick(
    config: OAMConfig,
    queue_pool: ConnectionPool,
    content_pool: ConnectionPool,
    environment: Mapping[str, str],
    *,
    stop_event: Event | None = None,
) -> int:
    with queue_pool.connection() as connection:
        batches = connection.execute(
            "SELECT tenant_id,user_id,batch_id FROM oam_due_conversation_batches()"
        ).fetchall()
    admitted = 0
    for batch in batches:
        if stop_event is not None and stop_event.is_set():
            break
        try:
            admitted += _materialize_one(config, content_pool, environment, batch)
        except Exception as error:
            logger.warning(
                "conversation_batch_admission_failed",
                extra={"batch_id": batch[2], "error_type": type(error).__name__},
            )
    return admitted
