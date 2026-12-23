"""Interaction and host contracts for versioned Resource support."""

import json

import httpx
import pytest
from pydantic import ValidationError
from test_hermes_provider import accepted
from test_hermes_provider import host as host
from test_index_source_documents import LocalModels, MemoryStore
from test_retain_api import ROOT, RetainRuntime

from oam.api.app import create_app
from oam.contracts.evidence import EvidenceAppendRequest
from oam.contracts.retain import RetainInteraction
from oam.db.interaction_admission import interaction_command
from oam.indexing.extraction import FactExtraction
from oam.models.runtime import Usage
from oam.retrieval.context import render_context
from oam.workers.index_source import _index_interaction, _resource

PROMPT = "This is my father's medical report. Please summarize it."
FINDING = "The patient was diagnosed with diabetes in 2024."
UNSUPPORTED = "He probably needs different medication."
REPLY = "Your father was diagnosed with diabetes in 2024. " + UNSUPPORTED
REPORT = {"source_id": "report", "source_version": 3}
PASSAGE = {**REPORT, "passage_id": "report-p3"}


def messages():
    return [
        dict(
            role="user", content=PROMPT, event_time="2026-12-23T01:00:00Z", learning_eligible=True
        ),
        dict(
            role="assistant",
            content=REPLY,
            event_time="2026-12-23T01:00:05Z",
            learning_eligible=True,
            resource_refs=[dict(PASSAGE)],
        ),
    ]


class Capture(RetainRuntime):
    """Replace persistence only. The actual HTTP handlers parse the supplied bytes."""

    def retain(self, secret, body, idempotency_key, **upload):
        self.body, self.upload = body, upload
        return {
            "operation_id": "op",
            "source_id": "report",
            "revision": 3,
            "readiness": {"accepted": True, "memory_ready": False},
        }

    def append_conversation_turn(self, secret, user_id, body, idempotency_key):
        self.body = body
        return {"turn_id": "turn-1", "status": "buffered"}


@pytest.fixture
async def api():
    runtime = Capture()
    app = create_app(ROOT / "configs/oam.yaml", runtime=runtime)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://synthetic",
        headers={"Authorization": "Bearer synthetic", "Idempotency-Key": "turn-1"},
    ) as client:
        yield client, runtime


@pytest.mark.parametrize("buffered", [False, True], ids=["retain", "conversation-turns"])
@pytest.mark.parametrize("source", ["upload", "recall"])
async def test_message_preserves_actual_resource_version_and_passage(api, buffered, source):
    client, runtime = api
    rows = messages()
    expected = dict(PASSAGE)
    if source == "upload":
        original = FINDING.encode()
        response = await client.post(
            "/v1/users/lin/resources",
            data={"metadata": json.dumps({"input_type": "document", "update_mode": "replace"})},
            files={"original": ("report.txt", original, "text/plain")},
            headers={"Idempotency-Key": "file-1"},
        )
        assert response.status_code == 202, response.text
        assert runtime.upload["content"] == original
        receipt = response.json()
        assert receipt["readiness"]["accepted"] is True
        expected = {"source_id": receipt["source_id"], "source_version": receipt["revision"]}
        rows[1]["resource_refs"] = [dict(expected)]
    if buffered:
        res = await client.post(
            "/v1/users/lin/conversation-turns", json={"conversation_id": "chat-1", "messages": rows}
        )
    else:
        res = await client.post(
            "/v1/retain", json={"input_type": "interaction", "user_id": "lin", "messages": rows}
        )
    assert res.status_code == 202, res.text
    assert runtime.body.messages[1].model_dump(mode="json", exclude_none=True)["resource_refs"] == [
        expected
    ]
    assert [m.learning_eligible for m in runtime.body.messages] == [True, True]


@pytest.mark.parametrize(
    "change", ["user", "disabled", "version", "empty", "invented", "duplicate"]
)
async def test_reject_invalid_binding(api, change):
    client, runtime = api
    rows = messages()
    assistant = rows[1]
    refs = assistant["resource_refs"]
    if change == "user":
        rows[0]["resource_refs"] = assistant.pop("resource_refs")
    elif change == "disabled":
        assistant["learning_eligible"] = False
    elif change == "version":
        refs[0]["source_version"] = 0
    elif change == "empty":
        refs[0]["source_id"] = " "
    elif change == "invented":
        refs[0]["quote"] = "The assistant supplied its own evidence."
    else:
        refs.append(dict(PASSAGE))
    response = await client.post(
        "/v1/retain", json={"user_id": "lin", "input_type": "interaction", "messages": rows}
    )
    assert response.status_code == 422
    assert not hasattr(runtime, "body")


def command(rows):
    try:
        body = RetainInteraction.model_validate(
            dict(user_id="lin", input_type="interaction", messages=rows)
        )
    except ValidationError as error:
        if any(
            "resource_refs" in item["loc"] and item["type"] == "extra_forbidden"
            for item in error.errors()
        ):
            pytest.fail("RetainMessage still rejects resource_refs before indexing", pytrace=False)
        raise
    config = MemoryStore(content=b"", input_role="interaction").config
    return interaction_command(config, {}, body, idempotency_key="one")


def test_resource_version_affects_retry_identity_and_is_retained():
    rows = messages()
    first = command(rows)
    assert first.request_hash == command(rows).request_hash
    raw = json.loads(first.original_bytes)
    assert raw["messages"][1]["resource_refs"] == [PASSAGE]
    rows[1]["resource_refs"][0]["source_version"] = 4
    assert first.request_hash != command(rows).request_hash


@pytest.mark.parametrize("linked", [False, True], ids=["unlinked-control", "pending-report"])
def test_no_unsupported_raw_reply_in_automatic_recall(linked):
    rows = messages()
    if linked:
        rows[1]["resource_refs"] = [dict(REPORT)]
    else:
        rows[1].pop("resource_refs")
    request = EvidenceAppendRequest.model_validate_json(command(rows).original_bytes)
    store = MemoryStore(content=b"", input_role="interaction")
    store.source["source_id"] = request.source_id
    store.config = store.config.model_copy(
        update={"extraction": store.config.extraction.model_copy(update={"reference_max_facts": 0})}
    )
    _index_interaction(store.config, store, LocalModels(), request)
    searchable = [unit["text"] for unit in store.units if unit["kind"] == "passage"]
    assert PROMPT in searchable
    assert any(UNSUPPORTED in text for text in searchable) is (not linked)


def test_upload_alone_indexes_the_document_without_learning_a_personal_fact():
    store = MemoryStore(content=FINDING.encode())
    store.source["source_id"] = "report"
    _resource(store, LocalModels())
    (item,) = store.units
    assert (item["kind"], item["text"]) == ("resource_passage", FINDING)
    assert item["unit_id"] == item["passage_id"]
    assert {k: item["locator"][k] for k in REPORT} == REPORT
    assert not any(sql.startswith("INSERT INTO memories") for sql, _ in store.statements)


def test_replay_preserves_separate_support_for_each_verified_finding():
    # Checkpoint after verification. Never reuse one citation for a whole reply.
    supports = [
        {**PASSAGE, "parse_revision": 1, "page": 3, "quote": FINDING},
        {
            **REPORT,
            "passage_id": "report-p5",
            "parse_revision": 1,
            "page": 5,
            "quote": "HbA1c 7.2% on 2026-06-12.",
        },
    ]
    subject = {"message_id": "u", "quote": "This is my father's medical report."}
    rows = [
        {
            "output_index": 0,
            "text": "The user's father was diagnosed with diabetes in 2024.",
            "quote": "Your father was diagnosed with diabetes in 2024.",
        },
        {
            "output_index": 1,
            "text": "The user's father's HbA1c was 7.2% on 2026-06-12.",
            "quote": "His HbA1c was 7.2% on June 12, 2026.",
        },
    ]
    for row, original in zip(rows, supports, strict=True):
        row.update(subject_support=subject, resource_support=[original])
    checkpoint = FactExtraction.model_validate(
        {"facts": rows, "outcome": "facts", "usage": Usage()}
    )
    restored = FactExtraction.model_validate_json(checkpoint.model_dump_json())
    records = restored.model_dump(mode="json", exclude_none=True)["facts"]
    assert [f["resource_support"] for f in records] == [[supports[0]], [supports[1]]]
    assert all(f["subject_support"] == subject for f in records)


def test_both_subject_and_original_finding_reach_the_answer_context():
    # Exercise the renderer independently of the database and extractor.
    fact = {
        "unit_id": "fact-1",
        "kind": "fact",
        "origin": "memory",
        "text": "The user's father was diagnosed with diabetes in 2024.",
        "citations": [
            {
                "source_id": "turn-1",
                "source_version": 1,
                "span": {"message_id": "u", "role": "user", "quote": PROMPT},
            },
            {
                "source_id": "turn-1",
                "source_version": 1,
                "span": {
                    "message_id": "a",
                    "role": "assistant",
                    "quote": REPLY.split(". ")[0] + ".",
                },
            },
            {**PASSAGE, "page": 3, "quote": FINDING},
        ],
        "time_evidence": [],
        "paths": [],
    }
    rendered = render_context([fact])
    for text in (PROMPT, FINDING, "report-p3", "turn-1", "father"):
        assert text in rendered
    assert UNSUPPORTED not in rendered


@pytest.mark.parametrize(
    "case", ["memory", "evidence", "mixed", "backed-fact", "outage", "missing-citation", "legacy"]
)
def test_hermes_turn_policy(host, monkeypatch, case):
    sent = []
    evidence = {
        "kind": "resource_passage",
        "origin": "evidence",
        "unit_id": "report-p3",
        "citations": [{**REPORT, "page": 3}],
        "text": FINDING,
    }
    memory = {"kind": "fact", "origin": "memory", "text": "Concise summaries."}
    if case == "missing-citation":
        evidence["citations"] = []

    def send(transport, request):
        if request.url.path == "/v1/capabilities":
            return httpx.Response(
                200, json={"features": {"resource_backed_facts": case != "legacy"}}
            )
        if request.url.path == "/v1/recall":
            if case == "outage":
                return httpx.Response(503, json={"detail": "unavailable"})
            items = [memory] if case == "memory" else [evidence]
            if case == "mixed":
                items = [memory, evidence]
            if case == "backed-fact":
                items = [
                    {
                        **memory,
                        "text": FINDING,
                        "citations": [
                            {"source_id": "chat", "source_version": 1, "passage_id": "chat-p1"},
                            {**PASSAGE, "support_kind": "resource", "page": 3},
                        ],
                    }
                ]
            context = "\n".join(f"[{i}] {item['text']}" for i, item in enumerate(items, 1))
            return httpx.Response(
                200, json={"items": items, "context": context, "context_tokens": 30}
            )
        assert request.url.path == "/v1/retain"
        sent.append(json.loads(request.content)["messages"])
        return accepted()

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    provider = host.provider()
    response = provider.prefetch(PROMPT, session_id="first")
    if case in ("mixed", "evidence", "backed-fact", "legacy"):
        assert FINDING in response
    provider.sync_turn(PROMPT, REPLY, session_id="first")
    (pair,) = sent
    user, reply = pair
    assert user["content"] == PROMPT and user["learning_eligible"] is True
    assert reply["content"] == REPLY
    linked = case in ("evidence", "mixed", "backed-fact")
    assert (reply["learning_eligible"], reply.get("resource_refs", [])) == (
        linked or case == "memory",
        [PASSAGE] if linked else [],
    )


def test_dsh_and_openclaw_resource_capture():
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if (
        not node
        or "--experimental-strip-types" not in subprocess.check_output([node, "--help"], text=True)
        and "--no-strip-types" not in subprocess.check_output([node, "--help"], text=True)
    ):
        pytest.skip("Node with TypeScript support is required for host hooks")
    subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            str(Path(__file__).with_name("resource-evidence.mjs")),
        ],
        check=True,
    )
