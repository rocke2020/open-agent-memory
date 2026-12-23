"""A real admission, durable worker, citation and withdrawal path with synthetic model I/O."""

import json
from pathlib import Path

import httpx
import psycopg
import pytest
from api_test_app import create_api_only_app
from psycopg.conninfo import make_conninfo
from test_core_http import SyntheticIndexModels, use_created_user_key
from test_core_http import core_database as core_database

from oam.config import load_config
from oam.models.runtime import ModelResult, Usage
from oam.workers.index_source import process_one

pytestmark = pytest.mark.integration
ROOT = Path(__file__).parents[2]
PATIENT = "This is my father's medical report."
FINDING = "The patient was diagnosed with diabetes in 2024."
MEASURE = "HbA1c 7.2% on 2026-06-12."
UNSUPPORTED = "He probably needs different medication."
REPLY = "Your father was diagnosed with diabetes in 2024."
REQUEST = "Please schedule a follow-up."
ACTION = "I booked the July appointment."
INDEPENDENT = "I prefer afternoon calls."
CLAIM = "The user's father was diagnosed with diabetes in 2024."


class ReportModels(SyntheticIndexModels):
    def __init__(self):
        super().__init__()
        self.verifications = []

    def generate(self, role, **kwargs):
        data = json.loads(kwargs["user"])
        if "resource_passages" not in data:
            output = super().generate(role, **kwargs)
            if role == "extraction" and INDEPENDENT in kwargs["user"]:
                parsed = json.loads(output.content)
                rows = []
                for fact in parsed["facts"]:
                    if fact["quote"] == "I confirm " + PATIENT + " " + INDEPENDENT:
                        rows.extend(
                            dict(fact, quote=text, text=text)
                            for text in ("I confirm " + PATIENT[:-1], INDEPENDENT)
                        )
                    else:
                        rows.append(fact)
                parsed["facts"] = rows
                return output.model_copy(update={"content": json.dumps(parsed)})
            return output
        self.verifications.append(data)
        passage = data["resource_passages"][0]
        assert FINDING in passage["text"]
        subject = PATIENT
        actual = data["user"]["content"]
        correction = "Correction" in actual
        if correction:
            subject = "Correction, that is my uncle's report."
        rows = []
        for claim, quote, support in (
            (CLAIM, REPLY, FINDING),
            ("The user's father had HbA1c 7.2% on 2026-06-12.", MEASURE, MEASURE),
            (UNSUPPORTED, UNSUPPORTED, "Change medication."),
        ):
            rows.append(
                {
                    "text": claim.replace("father", "uncle") if correction else claim,
                    "quote": quote.replace("father", "uncle") if correction else quote,
                    "entailed": True,
                    "resource_support": [{"passage_id": passage["passage_id"], "quote": support}],
                }
            )
        result = {
            "subjects": [
                {
                    "source_id": passage["source_id"],
                    "status": "correction" if correction else "explicit",
                    "scope": "other",
                    "quote": subject,
                }
            ],
            "facts": rows,
            "actions": [
                {"quote": ACTION, "request": REQUEST, "delivered": True},
                {"quote": UNSUPPORTED, "request": REQUEST, "delivered": True},
            ]
            if REQUEST in actual
            else [],
        }
        if actual == "When was he diagnosed?":
            assert data["prior_subjects"][passage["source_id"]]["quote"] == PATIENT
            result["subjects"][0]["status"] = "prior"
        return ModelResult(
            content=json.dumps(result),
            usage=Usage(input_tokens=85, output_tokens=64, total_tokens=149, coverage="complete"),
        )


def pair(ref, *, correction=False, action=False):
    return [
        {
            "role": "user",
            "content": "Correction, that is my uncle's report."
            if correction
            else PATIENT + (" " + REQUEST if action else ""),
            "learning_eligible": True,
            "event_time": "2026-12-23T01:00:00Z",
        },
        {
            "role": "tool",
            "content": "lookup(" + UNSUPPORTED + ")",
            "learning_eligible": True,
            "event_time": "2026-12-23T01:00:04Z",
        },
        {
            "role": "assistant",
            "content": " ".join(
                [REPLY.replace("father", "uncle") if correction else REPLY, MEASURE, UNSUPPORTED]
            )
            + (" " + ACTION if action else ""),
            "learning_eligible": True,
            "event_time": "2026-12-23T01:00:05Z",
            "resource_refs": [ref],
        },
    ]


@pytest.mark.parametrize("pending", [False, True])
async def test_resource_facts_are_supported_and_withdrawn(core_database, pending):
    dsn, tenant, admin = core_database
    app = create_api_only_app(ROOT / "configs/oam.yaml")
    config = load_config(ROOT / "configs/oam.yaml").config
    models = ReportModels()

    def work():
        return process_one(
            config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=models,
            worker_id="linked",
        )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local", headers=admin
        ) as api,
    ):
        await use_created_user_key(api, "lin")
        app.state.runtime.models = models
        path = "/v1/users/lin/resources"
        uploaded = await api.post(
            path,
            headers={"Idempotency-Key": "document"},
            json={"input_type": "document", "text": FINDING + " " + MEASURE},
        )
        assert uploaded.status_code == 202, uploaded.text
        report = uploaded.json()["source_id"]
        ref = {"source_id": report, "source_version": 1}
        if pending:
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "UPDATE work_units SET available_at='infinity' WHERE tenant_id=%s", (tenant,)
                )
        else:
            assert work()
            with psycopg.connect(dsn) as conn:
                ref["passage_id"] = conn.execute(
                    "SELECT passage_id FROM search_units WHERE kind='resource_passage'"
                ).fetchone()[0]

        async def retain(key, *, question=None, **options):
            messages = pair(ref, **options)
            if question:
                messages[0]["content"] = question
            result = await api.post(
                "/v1/retain",
                headers={"Idempotency-Key": key},
                json={
                    "input_type": "interaction",
                    "user_id": "lin",
                    "messages": messages,
                },
            )
            assert result.status_code == 202, result.text
            return result.json()["source_id"]

        for attempt, bad in enumerate(
            (dict(ref, source_version=99), dict(ref, passage_id="foreign"))
        ):
            rejected = await api.post(
                "/v1/users/lin/conversation-turns",
                headers={"Idempotency-Key": f"invalid-{attempt}"},
                json={"conversation_id": "chat", "messages": pair(bad)},
            )
            assert rejected.status_code == 404, rejected.text

        source = await retain("chat", action=not pending)
        assert source == await retain("chat", action=not pending)
        assert work()
        if pending:
            assert not work()
            with psycopg.connect(dsn) as conn:
                state = conn.execute(
                    "SELECT w.status,w.attempts_remaining FROM work_units w JOIN operations o "
                    "USING(tenant_id,user_id,operation_id) WHERE o.source_id=%s",
                    (source,),
                ).fetchall()
                assert state == [("queued", 4)]
                assert conn.execute("SELECT canonical_claim FROM memories").fetchall() == [
                    (PATIENT,)
                ]
                conn.execute(
                    "UPDATE work_units SET available_at=now() WHERE tenant_id=%s", (tenant,)
                )
            assert work() and work()
        assert work()
        assert len(models.verifications) == 1
        assert not any(UNSUPPORTED in text for batch in models.embedding_batches for text in batch)

        async def recall(level="fast", budget=8000):
            result = await api.post(
                "/v1/recall",
                json={
                    "user_id": "lin",
                    "query": "When was my father diagnosed?",
                    "recall_level": level,
                    "overrides": {"context_max_tokens": budget},
                },
            )
            assert result.status_code == 200, result.text
            payload = result.json()
            assert UNSUPPORTED not in payload["context"]
            return [item for item in payload["items"] if item["kind"] == "fact"]

        for mode in ("fast", "normal", "deep"):
            facts = await recall(mode)
            diagnosis = next(f for f in facts if f["text"] == CLAIM)
            docs = [c for c in diagnosis["citations"] if c.get("support_kind") == "resource"]
            assert len(docs) == 1
            assert docs[0]["source_id"] == report
            assert docs[0]["passage_id"] and FINDING in json.dumps(docs[0])
            assert PATIENT in json.dumps(diagnosis["citations"])
            assert any("7.2%" in f["text"] for f in facts)
        assert CLAIM not in {f["text"] for f in await recall(budget=64)}
        if pending:
            followup = await retain("followup", question="When was he diagnosed?")
            assert work() and work()
            with psycopg.connect(dsn) as conn:
                witnesses = conn.execute(
                    "SELECT DISTINCT sp.support_kind,e.source_id FROM support sp "
                    "JOIN evidence e USING(tenant_id,user_id,evidence_id) "
                    "JOIN search_units u USING(tenant_id,user_id,memory_id) "
                    "WHERE u.source_id=%s AND u.content_text=%s",
                    (followup, CLAIM),
                ).fetchall()
            assert set(witnesses) == {
                ("subject", source),
                ("source", followup),
                ("resource", report),
            }
        await retain("correction", correction=True)
        assert work() and work()
        after = {f["text"] for f in await recall()}
        assert CLAIM not in after and CLAIM.replace("father", "uncle") in after
        previous = await api.get(
            f"/v1/users/lin/memories/{diagnosis['memory_id']}?memory_type=basic"
        )
        assert previous.status_code == 404
        if pending:
            removal = await api.delete(f"{path}/{report}")
            assert removal.status_code == 202, removal.text
            assert work()
            with psycopg.connect(dsn) as conn:
                assert not conn.execute(
                    "SELECT 1 FROM index_stage_results WHERE "
                    "starts_with(stage_key,'extract_resource:')"
                ).fetchall()
            assert all("diabetes" not in f["text"] for f in await recall())
            return
        replacement = await api.post(
            path,
            headers={"Idempotency-Key": "replace"},
            json={
                "input_type": "document",
                "document_id": report,
                "text": "New edition.",
                "update_mode": "replace",
            },
        )
        assert replacement.status_code == 202, replacement.text
        from oam.exports.repository import ExportRepository

        with psycopg.connect(dsn) as conn:
            conn.execute(
                "SELECT set_config('oam.tenant_id',%s,true),set_config('oam.user_id','lin',true)",
                (tenant,),
            )
            records = ExportRepository._projection_records(conn, (tenant, "lin"))
            assert not any(
                row["kind"] == "passage"
                and row["locator"].get("support_only")
                and ("diabetes" in row["text"] or "7.2%" in row["text"])
                for row in records
            )
        remaining = await recall()
        assert all(PATIENT not in f["text"] for f in remaining)
        assert any(f["text"] == "Assistant: " + ACTION for f in remaining)
        assert all("diabetes" not in f["text"] and "7.2%" not in f["text"] for f in remaining)


@pytest.mark.parametrize("conflict", [False, True])
async def test_later_correction_survives_concurrent_initial_publication(core_database, conflict):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from oam.indexing.store import StaleIndexWork

    dsn, _, admin = core_database
    config = load_config(ROOT / "configs/oam.yaml").config
    app = create_api_only_app(ROOT / "configs/oam.yaml")
    entered, resume = Event(), Event()

    class ConcurrentReports(ReportModels):
        def generate(self, role, **kwargs):
            output = super().generate(role, **kwargs)
            envelope = json.loads(kwargs["user"])
            if "resource_passages" in envelope and "Correction" in envelope["user"]["content"]:
                if not envelope["prior_subjects"]:
                    entered.set()
                    assert resume.wait(10)
                if conflict:
                    data = json.loads(output.content)
                    data["subjects"][0]["status"] = "conflict"
                    data["facts"] = []
                    return output.model_copy(update={"content": json.dumps(data)})
            return output

    models = ConcurrentReports()

    def work(owner):
        return process_one(
            config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=models,
            worker_id=owner,
        )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local", headers=admin
        ) as api,
    ):
        await use_created_user_key(api, "lin")
        app.state.runtime.models = models
        doc = await api.post(
            "/v1/users/lin/resources",
            headers={"Idempotency-Key": "file"},
            json={"input_type": "document", "text": FINDING + " " + MEASURE},
        )
        assert doc.status_code == 202 and work("document")
        ref = {"source_id": doc.json()["source_id"], "source_version": 1}
        for key in ["old", "new"]:
            saved = await api.post(
                "/v1/retain",
                headers={"Idempotency-Key": key},
                json={
                    "input_type": "interaction",
                    "user_id": "lin",
                    "messages": pair(ref, correction=key == "new"),
                },
            )
            assert saved.status_code == 202
            if key == "old":
                with psycopg.connect(dsn) as conn:
                    conn.execute(
                        "UPDATE work_units SET available_at='infinity' WHERE operation_id=%s",
                        (saved.json()["operation_id"],),
                    )
        with ThreadPoolExecutor(max_workers=1) as pool:
            newer = pool.submit(work, "newer")
            try:
                assert entered.wait(10)
                with psycopg.connect(dsn) as conn:
                    conn.execute("UPDATE work_units SET available_at=now() WHERE status='queued'")
                assert work("older")
            finally:
                resume.set()
            with pytest.raises(StaleIndexWork):
                newer.result(timeout=10)
        with psycopg.connect(dsn) as conn:
            assert conn.execute(
                "SELECT attempts_remaining FROM work_units "
                "WHERE status='queued' AND stage='index_source'"
            ).fetchall() == [(3,)]

        assert work("resume") and work("resume")
        assert models.verifications[-1]["prior_subjects"][ref["source_id"]]["quote"] == PATIENT
        read = await api.post("/v1/recall", json={"user_id": "lin", "query": "diagnosed"})
        assert read.status_code == 200
        facts = {item["text"] for item in read.json()["items"] if item["kind"] == "fact"}
        assert CLAIM not in facts
        assert (CLAIM.replace("father", "uncle") in facts) is (not conflict)


@pytest.mark.parametrize("condition", ["ready", "failed", "image", "withdrawn"])
async def test_buffered_binding_resume_and_cleanup(core_database, condition):
    import os

    from psycopg_pool import ConnectionPool

    from oam.workers.conversation_batching import run_conversation_batching_tick

    dsn, tenant, admin = core_database
    config = load_config(ROOT / "configs/oam.yaml").config
    app = create_api_only_app(ROOT / "configs/oam.yaml")
    queue = make_conninfo(dsn, options="-c role=oam_queue")
    content = make_conninfo(dsn, options="-c role=oam_content")
    models = ReportModels()

    def work():
        return process_one(config, queue, content, models=models, worker_id="buffered")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local", headers=admin
        ) as api,
    ):
        await use_created_user_key(api, "lin")
        app.state.runtime.models = models
        body = (FINDING + " " + MEASURE).encode()
        doc = await api.post(
            "/v1/users/lin/resources",
            headers={"Idempotency-Key": "file"},
            data={"metadata": json.dumps({"input_type": "document"})},
            files={"original": ("lab.txt", body, "text/plain")},
        )
        assert doc.status_code == 202, doc.text
        report = doc.json()["source_id"]
        ref = {"source_id": report, "source_version": doc.json()["revision"]}
        route = "/v1/users/lin/conversation-turns"

        async def append():
            response = await api.post(
                route,
                headers={"Idempotency-Key": "turn"},
                json={"conversation_id": "chat", "messages": pair(ref)},
            )
            assert response.status_code == 202, response.text
            return response.json()["turn_id"]

        turn = await append()
        assert turn == await append()
        with psycopg.connect(dsn) as conn:
            conn.execute("UPDATE conversation_batches SET due_at=now()")
            conn.execute("UPDATE work_units SET available_at='infinity'")
        with ConnectionPool(queue) as q, ConnectionPool(content) as c:
            assert run_conversation_batching_tick(config, q, c, os.environ) == 1
        status = (await api.get(f"{route}/{turn}")).json()
        (part,) = status["parts"]
        assert work()
        assert not work()
        with psycopg.connect(dsn) as conn:
            original = conn.execute(
                "SELECT original_bytes FROM source_versions WHERE source_id=%s",
                (part["source_id"],),
            ).fetchone()[0]
            assert json.loads(bytes(original))["messages"][-1]["resource_refs"] == [ref]
            if condition == "failed":
                conn.execute(
                    "UPDATE work_units SET status='failed_terminal' WHERE operation_id=%s",
                    (doc.json()["operation_id"],),
                )
                conn.execute(
                    "UPDATE operations SET status='partial_failed' WHERE operation_id=%s",
                    (doc.json()["operation_id"],),
                )
            else:
                conn.execute(
                    "UPDATE work_units SET available_at=now() WHERE operation_id=%s",
                    (doc.json()["operation_id"],),
                )
        if condition == "withdrawn":
            assert (await api.delete("/v1/users/lin/resources/" + report)).status_code == 202
        elif condition != "failed":
            assert work()
            if condition == "image":
                with psycopg.connect(dsn) as conn:
                    conn.execute("""UPDATE passages SET locator=locator||'{"content_kind":"image"}'
                                 WHERE passage_id LIKE 'resource_passage_%%'""")
        if condition == "ready":
            from unittest.mock import patch

            from oam.indexing.store import StaleResourceSubject

            with (
                patch("oam.indexing.links.build_temporal_links", side_effect=StaleResourceSubject),
                pytest.raises(StaleResourceSubject),
            ):
                work()
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "UPDATE work_units SET available_at='infinity' WHERE operation_id=%s",
                    (part["operation_id"],),
                )
        else:
            for _ in range(3):
                if not work():
                    break
            receipt = (await api.get(f"/v1/users/lin/operations/{part['operation_id']}")).json()
            assert receipt["readiness"]["memory_ready"] is True
            assert receipt["stage_state"]["resource_verification"] == "partial"
        assert len(models.verifications) == int(condition == "ready")
        result = await api.post("/v1/recall", json={"user_id": "lin", "query": UNSUPPORTED})
        assert result.status_code == 200 and UNSUPPORTED not in result.json()["context"]
        facts = [f for f in result.json()["items"] if f["kind"] == "fact"]
        assert any(f["text"] == PATIENT for f in facts) == (condition != "ready")
        if condition == "ready":
            diagnosis = next(f for f in facts if f["text"] == CLAIM)
            response = await api.delete("/v1/users/lin/memories/" + diagnosis["memory_id"])
            assert response.status_code == 202
            assert work()
            with psycopg.connect(dsn) as conn:
                assert not conn.execute(
                    "SELECT 1 FROM index_stage_results WHERE "
                    "starts_with(stage_key,'extract_resource:')"
                ).fetchall()
                # The retry must still recognize published spans after cleanup
                # has scrubbed the original extraction checkpoint.
                conn.execute(
                    "UPDATE work_units SET available_at=now() WHERE operation_id=%s",
                    (part["operation_id"],),
                )
            assert work() and work()
            receipt = (await api.get(f"/v1/users/lin/operations/{part['operation_id']}")).json()
            assert receipt["stage_state"]["resource_verification"] == "partial"
            assert len(models.verifications) == 1
            assert turn == await append()
            result = await api.post("/v1/recall", json={"user_id": "lin", "query": "diabetes"})
            assert CLAIM not in result.json()["context"]
            assert any("7.2%" in f["text"] and f["kind"] == "fact" for f in result.json()["items"])
        else:
            assert {item["text"] for item in facts} == {PATIENT}
        assert (await api.get("/v1/capabilities")).json()["features"][
            "resource_backed_facts"
        ] is True


@pytest.mark.parametrize("case", ["incomplete", "cleanup", "correction"])
async def test_linked_dependencies_do_not_outlive_their_evidence(core_database, case):
    dsn, _, admin = core_database
    config = load_config(ROOT / "configs/oam.yaml").config
    app = create_api_only_app(ROOT / "configs/oam.yaml")
    models = ReportModels()

    def work():
        return process_one(
            config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            models=models,
            worker_id="dependencies",
        )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local", headers=admin
        ) as api,
    ):
        await use_created_user_key(api, "lin")
        app.state.runtime.models = models
        route = "/v1/users/lin/resources"
        refs = []
        for key in ["A", "B"] if case == "incomplete" else ["A"]:
            doc = await api.post(
                route,
                headers={"Idempotency-Key": key},
                json={"input_type": "document", "text": FINDING + " " + MEASURE + " " + key},
            )
            assert doc.status_code == 202 and work()
            refs.append({"source_id": doc.json()["source_id"], "source_version": 1})

        async def save(key):
            messages = pair(refs[0], correction=key == "correction")
            messages[-1]["resource_refs"] = refs
            if key == "initial":
                messages[0]["content"] = "I confirm " + PATIENT + " " + INDEPENDENT
            saved = await api.post(
                "/v1/retain",
                headers={"Idempotency-Key": key},
                json={"input_type": "interaction", "user_id": "lin", "messages": messages},
            )
            assert saved.status_code == 202, saved.text
            return saved.json()["operation_id"]

        operation = await save("initial")
        if case == "incomplete":
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "UPDATE operations SET status='partial_failed' WHERE source_id=%s",
                    (refs[-1]["source_id"],),
                )
        assert work()
        if case == "cleanup":
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "UPDATE work_units SET available_at='infinity' "
                    "WHERE stage='index_semantic_links'"
                )
            assert (await api.delete(route + "/" + refs[0]["source_id"])).status_code == 202
            assert work()
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "UPDATE work_units SET available_at=now() WHERE stage='index_semantic_links'"
                )
        assert work()
        receipt = (await api.get(f"/v1/users/lin/operations/{operation}")).json()
        assert receipt["stage_state"]["semantic_links_status"] == "succeeded"
        if case == "correction":
            await save("correction")
            assert work() and work()
        response = await api.post("/v1/recall", json={"user_id": "lin", "query": "father report"})
        assert response.status_code == 200
        payload = response.json()
        facts = [item["text"] for item in payload["items"] if item["kind"] == "fact"]
        assert INDEPENDENT in facts
        assert CLAIM not in facts
        if case == "incomplete":
            assert receipt["stage_state"]["resource_verification"] == "partial"
            assert any(
                d["code"] == "resource_unavailable"
                for d in receipt["stage_state"]["extraction_diagnostics"]
            )
        else:
            assert PATIENT[:-1] not in payload["context"]
