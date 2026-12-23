"""Interaction references must survive unchanged across capture, replay and batching."""

import json
import re
import sqlite3
from contextlib import closing, nullcontext
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from test_source_repository import RecordingConnection

from oam.api.runtime import AuthorizationFailed, DatabaseRuntime
from oam.auth.credentials import AuthorizedUser
from oam.config import ModelsConfig, load_config
from oam.contracts.conversation_batching import ConversationTurnAppend
from oam.contracts.evidence import EvidenceAppendRequest, ResourceRef
from oam.contracts.retain import RetainInteraction
from oam.db.conversation_batching import (
    MESSAGES,
    ConversationMessageTooLarge,
    InteractionLimits,
    append_turn,
)
from oam.db.interaction_admission import interaction_command
from oam.db.sources import SourceNotFound, SourceRepository, require_resource_refs
from oam.workers.conversation_batching import _admit_part, _take_part

USER = dict(
    role="user", content="My report", event_time="2026-12-23T01:00:00Z", learning_eligible=True
)
REPLY = dict(
    role="assistant", content="Diagnosis", event_time="2026-12-23T01:00:01Z", learning_eligible=True
)
TOOL = {**USER, "role": "tool", "content": "Search completed"}
REF = {"source_id": "report", "source_version": 4, "passage_id": "p-4"}
LINKED = {**REPLY, "resource_refs": [REF]}
OWNER = AuthorizedUser(
    "key", "tenant", "user:lin", "lin", frozenset({"memory:append", "memory:read"})
)


@pytest.fixture(scope="module")
def config():
    return load_config(Path(__file__).parents[2] / "configs/oam.yaml").config.model_copy(
        update={"models": ModelsConfig()}
    )


def interaction(rows):
    return RetainInteraction.model_validate(
        dict(user_id="lin", input_type="interaction", messages=rows)
    )


def turn(rows):
    return ConversationTurnAppend.model_validate(dict(conversation_id="session", messages=rows))


def test_legacy_requests_keep_both_original_retry_hashes(config):
    rows = [USER, REPLY]
    command = interaction_command(config, {}, interaction(rows))
    assert (
        command.request_hash.hex()
        == "30337ac89704ef8d1719af8df9ca479a304ec90f74ea74cebe3d626d5ab1462c"
    )
    assert (
        sha256(turn(rows).model_dump_json().encode()).hexdigest()
        == "767bf910bd4eabc15c0dfa859c0cfe89aec75497ccd27650b9f8eaa4adb7a183"
    )
    assert b"resource_refs" not in command.original_bytes


def test_batched_turn_split_keeps_tool_and_linked_reply_with_original_user(config):
    rows = [USER, REPLY, USER, TOOL, LINKED]
    payload = MESSAGES.dump_json(turn(rows).messages)
    result = [("turn", "owner", payload)]
    connection = SimpleNamespace(execute=lambda *_: result)
    (part,) = _take_part(connection, ("tenant", "lin", 1), InteractionLimits(4, 10000, 10000))
    assert [m.content for m in part.messages] == ["My report", "Diagnosis"]
    assert [m.role.value for m in part.remainder] == ["user", "tool", "assistant"]
    # A document may have vanished by transfer time. The append-only materializer
    # must still save the accepted transcript with the same untrusted reference.
    worker = replace(OWNER, capabilities=frozenset({"memory:append"}))
    storage = RecordingConnection([(1, None), None, (1, {}), (0,), None, ("source",)])
    remaining = replace(part, messages=part.remainder, remainder=[])
    _admit_part(storage, worker, [remaining], config, {})
    original = next(
        args[5]
        for query, args in storage.cursor_value.calls
        if query.startswith("INSERT INTO source_versions")
    )
    restored = EvidenceAppendRequest.model_validate_json(original)
    assert restored.messages[2].resource_refs[0].model_dump() == REF


@pytest.mark.parametrize("parse", [interaction, turn])
@pytest.mark.parametrize(
    "before",
    [
        [],
        [TOOL],
        [USER, REPLY],
        [USER, dict(TOOL, learning_eligible=False)],
        [dict(USER, learning_eligible=False)],
    ],
)
def test_cannot_attach_reply_to_unrelated_or_ineligible_user(parse, before):
    with pytest.raises(ValidationError):
        parse([*before, LINKED])


@pytest.mark.parametrize(
    "refs",
    [
        [],
        None,
        [dict(REF, source_version=True)],
        [dict(REF, passage_id=" ")],
        [dict(REF, passage_id="p\0")],
        [dict(REF, path="local")],
    ],
)
def test_invalid_reference_values_are_rejected(refs):
    with pytest.raises(ValidationError):
        turn([USER, dict(REPLY, resource_refs=refs)])


@pytest.mark.parametrize("buffered", [True, False])
def test_resource_binding_requires_read_authority_in_addition_to_append(
    config, monkeypatch, buffered
):
    def authorize(self, connection, actor, user_id, capability, **kwargs):
        if capability != "memory:append":
            raise AuthorizationFailed
        return AuthorizedUser("key", "tenant", "user:lin", "lin", frozenset({capability}))

    monkeypatch.setattr(DatabaseRuntime, "_authorize", authorize)
    runtime = object.__new__(DatabaseRuntime)
    runtime.config = config
    runtime.pool = SimpleNamespace(connection=lambda: nullcontext(RecordingConnection([])))
    with pytest.raises(AuthorizationFailed):
        if buffered:
            runtime.append_conversation_turn("key", "lin", turn([USER, LINKED]), "retry")
        else:
            runtime.retain("key", interaction([USER, LINKED]), "retry")


@pytest.mark.parametrize("buffered", [True, False])
def test_foreign_or_stale_references_rejected_but_original_receipt_replays(config, buffered):
    rows = [USER, LINKED]
    connection = RecordingConnection([(1, None), None, None])
    if buffered:
        body = turn(rows)
        with pytest.raises(SourceNotFound):
            append_turn(connection, OWNER, config, body, "retry")
        prior = ("turn", sha256(body.model_dump_json().encode()).digest())
        replay = RecordingConnection([(1, None), prior])
        assert append_turn(replay, OWNER, config, body, "retry").turn_id == "turn"
    else:
        command = interaction_command(config, {}, interaction(rows), idempotency_key="retry")
        with pytest.raises(SourceNotFound):
            SourceRepository().accept(connection, OWNER, command)
        replay = RecordingConnection([(1, None), ("op", command.request_hash, 1)])
        assert SourceRepository().accept(replay, OWNER, command).reused
    assert not any(q.startswith("INSERT") for q, _ in connection.cursor_value.calls)


def test_oversized_linked_pair_cannot_be_buffered_and_permanently_blocked(config):
    config = config.model_copy(
        update={"ingest": config.ingest.model_copy(update={"max_messages": 2})}
    )
    connection = RecordingConnection([(1, None), None, (True,), (1, {})])
    with pytest.raises(ConversationMessageTooLarge):
        append_turn(connection, OWNER, config, turn([USER, TOOL, LINKED]), "retry")


def test_all_requested_passages_must_belong_to_the_current_authorized_document():
    # Exercise the admission predicate over statement-local rows, translating only
    # PostgreSQL's JSON recordset and parameter syntax.
    fixture = """
        WITH users(tenant_id,user_id,index_generation_id) AS (VALUES
            ('tenant','lin','current'), ('other','lin','current'), ('tenant','sam','current')),
        sources(tenant_id,user_id,source_id,active_version,status,input_role) AS (VALUES
            ('tenant','lin','report',4,'active','evidence_resource'),
            ('tenant','lin','pending',1,'active','evidence_resource'),
            ('tenant','lin','chat',1,'active','interaction'),
            ('tenant','lin','old',1,'deleting','evidence_resource'),
            ('other','lin','foreign',1,'active','evidence_resource'),
            ('tenant','sam','private',1,'active','evidence_resource')),
        source_versions(tenant_id,user_id,source_id,source_version,status) AS (
            SELECT tenant_id,user_id,source_id,active_version,'active' FROM sources
            UNION ALL SELECT 'tenant','lin','report',3,'active'),
        evidence(tenant_id,user_id,evidence_id,source_id,source_version,status) AS (VALUES
            ('tenant','lin','document','report',4,'active'),
            ('tenant','lin','previous','report',3,'active'),
            ('tenant','lin','excluded','report',4,'excluded')),
        passages(tenant_id,user_id,passage_id,evidence_id,visible_to,generation_id) AS (VALUES
            ('tenant','lin','p-4','document',NULL,'current'),
            ('tenant','lin','p-3','previous',NULL,'current'),
            ('tenant','lin','hidden','document',12,'current'),
            ('tenant','lin','stale','document',NULL,'old'),
            ('tenant','lin','blocked','excluded',NULL,'current'))
    """

    def check(db, *refs):
        cursor = RecordingConnection([(1,)]).cursor()
        require_resource_refs(cursor, OWNER, tuple(ResourceRef.model_validate(r) for r in refs))
        [(query, (values, tenant, user))] = cursor.calls
        query = re.sub(
            r"jsonb_to_recordset\(%s::jsonb\)\s+AS r\([^)]*\)",
            """(SELECT value->>'source_id' AS source_id, value->>'source_version' AS source_version,
                       value->>'passage_id' AS passage_id FROM json_each(?)) AS r""",
            query,
        )
        return db.execute(
            fixture + query.replace("%s", "?"), (json.dumps(values.obj), tenant, user)
        ).fetchone()

    with closing(sqlite3.connect(":memory:")) as db:
        pending = {"source_id": "pending", "source_version": 1}
        assert check(db, REF, pending)
        for source in ("foreign", "private", "chat", "old"):
            assert not check(db, REF, dict(pending, source_id=source)), source
        assert not check(db, REF, dict(REF, source_version=3, passage_id="p-3"))
        for passage in ("p-3", "hidden", "blocked", "stale"):
            assert not check(db, REF, dict(REF, passage_id=passage)), passage
