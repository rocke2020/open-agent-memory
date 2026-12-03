"""Exercise buffered conversation admission, production worker, and cited recall."""

import os
from unittest.mock import patch

import httpx
import pytest
import yaml
from api_test_app import create_api_only_app
from psycopg.conninfo import make_conninfo
from test_core_http import SyntheticIndexModels
from test_core_http import core_database as core_database

from oam.config import load_config
from oam.workers.runner import WorkerRunner

pytestmark = pytest.mark.integration


async def test_server_batched_turns_share_one_extraction_and_recall_source(core_database, tmp_path):
    dsn, _, admin = core_database
    path = tmp_path / "oam.yaml"
    path.write_text(
        yaml.safe_dump({"ingest": {"conversation_batching": {"enabled": True, "max_turns": 2}}})
    )
    config = load_config(path).config
    app = create_api_only_app(path)
    models = SyntheticIndexModels()
    queue = make_conninfo(dsn, options="-c role=oam_queue")
    content = make_conninfo(dsn, options="-c role=oam_content")
    statements = ["Lin prefers concise explanations.", "Lin prefers a morning summary."]
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://batching"
        ) as api,
    ):
        created = await api.post("/v1/users", headers=admin, json={"user_id": "lin"})
        assert created.status_code == 201, created.text
        api.headers["Authorization"] = f"Bearer {created.json()['secret']}"
        for ordinal, statement in enumerate(statements):
            buffered = await api.post(
                "/v1/users/lin/conversation-turns",
                headers={"Idempotency-Key": f"turn-{ordinal}"},
                json={
                    "conversation_id": "synthetic-chat",
                    "messages": [
                        {
                            "role": "user",
                            "content": statement,
                            "event_time": "2026-12-03T00:00:00Z",
                            "learning_eligible": True,
                        }
                    ],
                },
            )
            assert buffered.status_code == 202, buffered.text
            assert buffered.json()["status"] == "buffered"
        turn_id = buffered.json()["turn_id"]
        with patch("oam.workers.runner.RuntimeModels", return_value=models):
            assert WorkerRunner(config, queue, content, os.environ).run_once() == 0
            assert WorkerRunner(config, queue, content, os.environ).run_once() == 0
        moved = (await api.get(f"/v1/users/lin/conversation-turns/{turn_id}")).json()
        assert moved["status"] == "materialized"
        assert len(moved["parts"]) == 1
        source = moved["parts"][0]
        operation = await api.get(f"/v1/users/lin/operations/{source['operation_id']}")
        assert operation.status_code == 200, operation.text
        assert operation.json()["readiness"]["memory_ready"] is True
        app.state.runtime.models = models
        result = await api.post("/v1/recall", json={"user_id": "lin", "query": "Lin prefers"})
        assert result.status_code == 200, result.text
        facts = [item for item in result.json()["items"] if item["kind"] == "fact"]
        assert {fact["text"] for fact in facts} == set(statements)
        assert {fact["citations"][0]["source_id"] for fact in facts} == {source["source_id"]}
        assert models.generation_calls == ["extraction"]
