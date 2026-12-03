"""Completed-turn admission and staged delivery receipts."""

from datetime import datetime
from typing import Literal

from pydantic import Field

from oam.contracts.evidence import FrozenContract, NonBlank
from oam.contracts.retain import RetainMessage


class ConversationTurnAppend(FrozenContract):
    conversation_id: NonBlank = Field(max_length=256)
    messages: list[RetainMessage] = Field(min_length=1)


class ConversationTurnReceipt(FrozenContract):
    turn_id: str
    status: Literal["buffered"] = "buffered"


class ConversationTurnPart(FrozenContract):
    source_id: str
    operation_id: str


class ConversationTurnStatus(FrozenContract):
    turn_id: str
    conversation_id: str
    received_at: datetime
    status: Literal["pending", "frozen", "blocked", "materialized", "withdrawn"]
    blocked_reason: str | None
    parts: list[ConversationTurnPart]
