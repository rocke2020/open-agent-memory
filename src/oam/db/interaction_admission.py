"""Build the same immutable interaction source for both admission paths."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from secrets import token_hex

from oam.config import OAMConfig
from oam.contracts.evidence import EvidenceAppendRequest, EvidenceMessage, resource_references
from oam.contracts.retain import RetainInteraction
from oam.db.sources import AcceptSource
from oam.indexing.identity import index_generation


def interaction_command(
    config: OAMConfig,
    environment: Mapping[str, str],
    body: RetainInteraction,
    *,
    idempotency_key: str | None = None,
    expected_active_version: int | None = None,
    staged: bool = False,
) -> AcceptSource:
    body.validate_limits(config)
    identifier = token_hex(16)
    source_id = f"src_{identifier}"
    caller = body.model_dump(
        mode="json", exclude={"passage_prefix"} if body.passage_prefix is None else None
    )
    if expected_active_version is not None:
        caller["expected_active_version"] = expected_active_version
    request_bytes = json.dumps(
        caller, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    envelope = EvidenceAppendRequest(
        source_id=source_id,
        messages=[
            EvidenceMessage(message_id=str(index), **message.model_dump())
            for index, message in enumerate(body.messages)
        ],
        source_created_at=body.source_created_at,
        source_updated_at=body.source_updated_at,
        reference_timezone=body.reference_timezone,
    )
    return AcceptSource(
        source_id=source_id,
        source_version=None,
        input_role="interaction",
        resource_type=None,
        media_type="application/json",
        original_bytes=envelope.model_dump_json().encode(),
        evidence_id=f"envelope_{identifier}",
        content_text=None,
        learning_eligible=False,
        operation_id=f"op_{identifier}",
        operation_kind="index_interaction",
        schema_version=1,
        idempotency_key=(
            idempotency_key if idempotency_key is not None else f"conversation-part:{identifier}"
        ),
        request_hash=hashlib.sha256(request_bytes).digest(),
        work_unit_id=f"work_{identifier}",
        stage="index_source",
        generation_id=index_generation(config, environment),
        attempts_remaining=config.retry.max_attempts,
        expected_active_version=expected_active_version,
        passage_prefix=body.passage_prefix,
        # Staging already admitted these refs. Later withdrawal must not strand a transcript.
        refs_to_check=() if staged else resource_references(body.messages),
    )
