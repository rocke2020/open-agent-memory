"""Feedback can change one saved Profile input without changing recall."""

import asyncio
import hashlib
import json
import math

import httpx
import psycopg
import pytest
from api_test_app import create_api_only_app
from psycopg.conninfo import make_conninfo
from test_core_http import SyntheticIndexModels, process_source, use_created_user_key
from test_core_http import core_database as core_database

from oam.config import load_config
from oam.models.runtime import ModelResult, Usage
from oam.workers.index_source import process_one

pytestmark = pytest.mark.integration


class ProfileModels(SyntheticIndexModels):
    def __init__(self):
        super().__init__()
        self.prompts = []

    def embed(self, texts, **kwargs):
        result = super().embed(texts, **kwargs)
        vectors = []
        for text in texts:
            # The query points along the first axis. Only the final two examples
            # compete for the last slot, independently of their generated IDs.
            gap = 0.224 if "topic064" in text else 0.218 if "topic063" in text else 0.0
            x = 1 - gap
            vectors.append((x, math.sqrt(1 - x * x)) + (0.0,) * (self.dimensions - 2))
        return result.model_copy(update={"vectors": tuple(vectors)})

    def generate(self, role, **kwargs):
        if role != "profile":
            return super().generate(role, **kwargs)
        items = json.loads(kwargs["user"])["inputs"]
        self.prompts.append(items)
        last = items[-1]
        support = [last["id"]]
        text = f"- {last['text']} [1]."
        if "Existing blocks:" in kwargs["system"]:
            result = {
                "no_change": False,
                "edits": [{"action": "add", "text": text, "support_ids": support}],
            }
        else:
            result = {"content": text, "support_ids": support}
        return ModelResult(
            content=json.dumps(result),
            usage=Usage(input_tokens=20, output_tokens=10, total_tokens=30, coverage="complete"),
        )


@pytest.mark.parametrize("mode", ["full", "incremental"])
async def test_report_only_final_eligible_facts_once_and_swap_last_slot(
    core_database, tmp_path, mode
):
    dsn, tenant, headers = core_database
    path = tmp_path / "config.yaml"
    path.write_text("index: {insights_enabled: false}\n")
    config = load_config(path).config
    queue = make_conninfo(dsn, options="-c role=oam_queue")
    content = make_conninfo(dsn, options="-c role=oam_content")
    models = ProfileModels()
    app = create_api_only_app(path)
    base = "/v1/users/lin"
    report = base + "/memory-citations"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "lin")
        app.state.runtime.models = models

        async def retain(batch, numbers):
            messages = [
                {
                    "role": "user",
                    "content": f"I prefer example topic{i:03d} in code reviews.",
                    "event_time": "2026-10-01T00:00:00Z",
                    "learning_eligible": True,
                }
                for i in numbers
            ]
            result = await client.post(
                "/v1/retain",
                json={"user_id": "lin", "input_type": "interaction", "messages": messages},
                headers={"Idempotency-Key": f"batch-{batch}"},
            )
            assert result.status_code == 202, result.text
            assert process_source(
                config, queue, content, models=models, worker_id=f"source-{batch}"
            )

        async def refresh(request_mode="full"):
            response = await client.post(base + "/profile/refresh", json={"mode": request_mode})
            assert response.status_code == 202, response.text
            assert process_one(config, queue, content, models=models, worker_id="profile")
            op = await client.get(base + "/operations/" + response.json()["operation_id"])
            assert op.json()["status"] == "succeeded", op.text
            assert op.json()["stage_state"]["mode"] == request_mode
            return (await client.get(base + "/profile")).json()

        if mode == "incremental":
            await retain("baseline", [999])
            saved = await refresh()
        for batch in range(5):
            await retain(batch, range(batch * 13, (batch + 1) * 13))
        with psycopg.connect(dsn) as db:
            facts = db.execute(
                "SELECT unit_id, content_text FROM search_units WHERE tenant_id=%s "
                "AND user_id='lin' AND kind='fact' AND content_text NOT LIKE '%%topic999%%' "
                "ORDER BY content_text",
                (tenant,),
            ).fetchall()
        assert len(facts) == 65
        target, text = facts[-1]

        async def recall():
            response = await client.post(
                "/v1/recall", json={"user_id": "lin", "query": text.split()[3]}
            )
            assert response.status_code == 200, response.text
            data = response.json()
            assert target in {i["unit_id"] for i in data["items"]}, data["context"]
            return data

        first = await recall()
        body = {"trace_id": first["trace_id"], "unit_ids": [target, target]}
        if mode == "incremental":
            for result in (first, await recall()):
                reply = await client.post(report, json={**body, "trace_id": result["trace_id"]})
                assert reply.status_code == 200, reply.text
            updated = await refresh("incremental")
            assert updated["support_ids"] == [*saved["support_ids"], target]
            assert updated["selection_coverage"] == {
                "selected": 65,
                "unexamined": 1,
                "budget_omitted": 0,
            }
            with psycopg.connect(dsn) as db:
                pending = db.execute(
                    "SELECT input_manifest->'pending' FROM profiles WHERE tenant_id=%s "
                    "AND user_id='lin' AND profile_id='user' AND visible_to IS NULL",
                    (tenant,),
                ).fetchone()[0]
            assert pending == [hashlib.sha256(facts[-2][0].encode()).hexdigest()]
            return

        original = next(i["unit_id"] for i in first["items"] if i["kind"] == "passage")
        for bad in [original, "unknown"]:
            rejected = await client.post(report, json={**body, "unit_ids": [target, bad]})
            assert rejected.status_code == 404 and rejected.json()["detail"] == {
                "code": "TraceUnavailable"
            }, rejected.text

        async def redact_candidate(trace_id):
            # A different item in the recall can become unavailable, e.g. an old Insight.
            with psycopg.connect(dsn) as db:
                db.execute(
                    """UPDATE traces SET decisions=jsonb_set(decisions,'{arms,withdrawn}',
                      '["no-longer-eligible"]') WHERE tenant_id=%s AND user_id='lin'
                      AND trace_id=%s""",
                    (tenant, trace_id),
                )
            redacted = await client.get(base + "/debug/traces/" + trace_id)
            assert redacted.json()["status"] == "policy_redacted"

        hidden = await recall()
        await redact_candidate(hidden["trace_id"])
        assert (
            await client.post(report, json={**body, "trace_id": hidden["trace_id"]})
        ).status_code == 404
        copies = await asyncio.gather(*(client.post(report, json=body) for _ in range(2)))
        for copy in copies:
            assert copy.json() == {"status": "recorded", "credited_units": 1}, copy.text
        other = next(
            i["unit_id"] for i in first["items"] if i["kind"] == "fact" and i["unit_id"] != target
        )
        assert (await client.post(report, json={**body, "unit_ids": [other]})).status_code == 409
        assert (await client.post(report.replace("lin/", "other/"), json=body)).status_code == 404
        assert (await client.post(report, json={**body, "unit_ids": []})).status_code == 422
        before = await refresh()
        assert before["support_ids"] == [facts[-2][0]]
        second = await recall()
        assert first["context"] == second["context"]
        response = await client.post(report, json={**body, "trace_id": second["trace_id"]})
        assert response.status_code == 200, response.text
        unchanged = await client.post(base + "/profile/refresh", json={"mode": "incremental"})
        assert unchanged.json()["status"] == "unchanged", unchanged.text
        after = await refresh()
        assert after["support_ids"] == [target]
        assert (
            after["selection_coverage"]
            == before["selection_coverage"]
            == {"selected": 64, "unexamined": 1, "budget_omitted": 0}
        )
        assert text in after["content"]
        assert len(models.prompts) == 2
        assert models.prompts[0][:-1] == models.prompts[1][:-1]
        unreported = await recall()
        assert unreported["context"] == first["context"]

        # Losing access to the trace cancels past credit even if the cited fact survives.
        await redact_candidate(second["trace_id"])
        retry = await client.post(report, json={**body, "trace_id": second["trace_id"]})
        restored = await refresh()
        assert (retry.status_code, restored["support_ids"]) == (404, before["support_ids"])

        # Content expiry alone leaves accepted metadata valid until metadata expires.
        third = await recall()
        assert (
            await client.post(report, json={**body, "trace_id": third["trace_id"]})
        ).status_code == 200
        with psycopg.connect(dsn) as db:
            db.execute(
                "UPDATE traces SET created_at=now()-interval '8 days' "
                "WHERE tenant_id=%s AND user_id='lin' AND trace_id=ANY(%s)",
                (tenant, [first["trace_id"], unreported["trace_id"]]),
            )
        late = await client.post(report, json={**body, "trace_id": unreported["trace_id"]})
        assert late.status_code == 404
        assert (await client.post(report, json=body)).status_code == 200
        assert (await refresh())["support_ids"] == [target]
        with psycopg.connect(dsn) as db:
            db.execute(
                "UPDATE traces SET created_at=now()-interval '31 days',"
                "expires_at=now()-interval '1 day' "
                "WHERE tenant_id=%s AND user_id='lin' AND trace_id=%s",
                (tenant, first["trace_id"]),
            )
        assert (await client.post(report, json=body)).status_code == 404
        assert (await refresh())["support_ids"] == before["support_ids"]
