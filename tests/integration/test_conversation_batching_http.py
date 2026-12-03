"""Turn receipt and materialization through scoped database roles."""

import asyncio
import os
from datetime import timedelta

import httpx
import psycopg
import pytest
import yaml
from api_test_app import create_api_only_app
from psycopg.conninfo import make_conninfo
from psycopg_pool import ConnectionPool
from test_core_http import ROOT
from test_core_http import core_database as core_database

pytestmark = pytest.mark.integration
ROUTE = "/v1/users/alice/conversation-turns"
MESSAGE = {
    "role": "user",
    "content": "Use the signed report.",
    "event_time": "2026-12-03T00:00:00Z",
    "learning_eligible": True,
}


async def test_concurrent_append_replay_transfers_ordered_originals_once(core_database, tmp_path):
    dsn, tenant, admin_headers = core_database
    path = tmp_path / "oam.yaml"
    path.write_text(
        yaml.safe_dump({"ingest": {"conversation_batching": {"enabled": True, "max_turns": 2}}})
    )
    app = create_api_only_app(path)
    replica = create_api_only_app(path)
    async with (
        app.router.lifespan_context(app),
        replica.router.lifespan_context(replica),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://one") as one,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=replica), base_url="http://two") as two,
    ):
        user = await one.post("/v1/users", headers=admin_headers, json={"user_id": "alice"})
        assert user.status_code == 201, user.text
        auth = {"Authorization": f"Bearer {user.json()['secret']}"}

        async def append(client, key, messages):
            return await client.post(
                ROUTE,
                headers={**auth, "Idempotency-Key": key},
                json={"conversation_id": "session", "messages": messages},
            )

        results = await asyncio.gather(
            append(one, "first", [MESSAGE]), append(two, "first", [MESSAGE])
        )
        assert [result.status_code for result in results] == [202, 202], [
            result.text for result in results
        ]
        first = results[0].json()
        assert first["status"] == "buffered"
        assert results[1].json() == first
        first_route = f"{ROUTE}/{first['turn_id']}"
        assert (await one.get(first_route, headers=auth)).json()["status"] == "pending"

        changed = {**MESSAGE, "content": "Signed report checked."}
        assert (await append(two, "first", [changed])).status_code == 409
        second = await append(one, "second", [changed])
        assert second.status_code == 202, second.text
        assert (await two.get(first_route, headers=auth)).json()["status"] == "frozen"

        from oam.config import load_config
        from oam.workers.conversation_batching import run_conversation_batching_tick

        config = load_config(path).config
        with (
            ConnectionPool(make_conninfo(dsn, options="-c role=oam_queue")) as queue,
            ConnectionPool(make_conninfo(dsn, options="-c role=oam_content")) as content,
        ):
            counts = await asyncio.gather(
                asyncio.to_thread(
                    run_conversation_batching_tick, config, queue, content, os.environ
                ),
                asyncio.to_thread(
                    run_conversation_batching_tick, config, queue, content, os.environ
                ),
            )
        assert sum(counts) == 1
        status = (await one.get(first_route, headers=auth)).json()
        assert status["status"] == "materialized"
        assert len(status["parts"]) == 1
        assert (await append(two, "first", [MESSAGE])).json() == first
        assert (await one.delete(first_route, headers=auth)).status_code == 409

        with psycopg.connect(dsn) as connection:
            rows = connection.execute(
                "SELECT source_id, original_bytes FROM source_versions "
                "WHERE tenant_id=%s AND user_id='alice'",
                (tenant,),
            ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == status["parts"][0]["source_id"]
        from oam.contracts.evidence import EvidenceAppendRequest

        evidence = EvidenceAppendRequest.model_validate_json(rows[0][1])
        assert [item.content for item in evidence.messages] == [
            MESSAGE["content"],
            changed["content"],
        ]


async def test_default_window_stays_anchored_to_first_turn(core_database):
    dsn, tenant, admin = core_database
    path = ROOT / "configs/oam.yaml"
    app = create_api_only_app(path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://one") as client,
    ):
        auth = await _user_headers(client, admin, "alice")
        first = await _append(client, auth, "one", [MESSAGE])
        assert first.status_code == 202, first.text
        first_route = f"{ROUTE}/{first.json()['turn_id']}"

        def deadlines():
            with psycopg.connect(dsn) as connection:
                return connection.execute(
                    "SELECT b.due_at - min(t.received_at), b.state "
                    "FROM conversation_batches b JOIN conversation_turns t "
                    "USING (tenant_id,user_id,batch_id) WHERE b.tenant_id=%s "
                    "GROUP BY b.batch_id,b.due_at,b.state ORDER BY b.batch_id",
                    (tenant,),
                ).fetchall()

        assert deadlines() == [(timedelta(seconds=180), "pending")]
        with psycopg.connect(dsn) as connection:
            connection.execute(
                "UPDATE memory_settings SET overrides="
                """'{"conversation_batching_window_seconds":75}'"""
            )
        second = await _append(client, auth, "two", [{**MESSAGE, "content": "Keep the appendix."}])
        assert second.status_code == 202, second.text
        assert await asyncio.to_thread(_tick, dsn, path) == 0
        assert deadlines() == [(timedelta(seconds=180), "pending")]
        assert (await _append(client, auth, "one", [MESSAGE])).json() == first.json()
        assert (await client.delete(first_route, headers=auth)).json()["status"] == "withdrawn"
        assert deadlines() == [(timedelta(seconds=180), "pending")]
        with psycopg.connect(dsn) as connection:
            connection.execute(
                "UPDATE conversation_batches SET due_at=clock_timestamp() WHERE tenant_id=%s",
                (tenant,),
            )
        later = await _append(client, auth, "three", [MESSAGE])
        assert later.status_code == 202, later.text
        assert deadlines()[1] == (timedelta(seconds=75), "pending")
        assert _tick(dsn, path) == 1
        second_status = await client.get(f"{ROUTE}/{second.json()['turn_id']}", headers=auth)
        assert second_status.json()["status"] == "materialized"
        later_status = await client.get(f"{ROUTE}/{later.json()['turn_id']}", headers=auth)
        assert later_status.json()["status"] == "pending"


@pytest.fixture
def batching_config(tmp_path):
    def write(
        *,
        max_turns=30,
        idle_seconds=1800,
        max_estimated_tokens=100_000,
        max_messages=128,
        pending=1000,
    ):
        path = tmp_path / "batching.yaml"
        path.write_text(
            yaml.safe_dump(
                {
                    "ingest": {
                        "max_messages": max_messages,
                        "conversation_batching": {
                            "enabled": True,
                            "max_turns": max_turns,
                            "idle_seconds": idle_seconds,
                            "max_estimated_tokens": max_estimated_tokens,
                        },
                    },
                    "queue": {"max_pending_per_user": pending},
                    "worker": {"embedded_enabled": False},
                }
            )
        )
        return path

    return write


async def _user_headers(client, admin, user_id):
    response = await client.post("/v1/users", headers=admin, json={"user_id": user_id})
    assert response.status_code == 201, response.text
    return {"Authorization": f"Bearer {response.json()['secret']}"}


async def _append(client, auth, key, messages, *, conversation="session"):
    return await client.post(
        ROUTE,
        headers={**auth, "Idempotency-Key": key},
        json={"conversation_id": conversation, "messages": messages},
    )


def _tick(dsn, path):
    from oam.config import load_config
    from oam.workers.conversation_batching import run_conversation_batching_tick

    with (
        ConnectionPool(make_conninfo(dsn, options="-c role=oam_queue")) as queue,
        ConnectionPool(make_conninfo(dsn, options="-c role=oam_content")) as content,
    ):
        return run_conversation_batching_tick(load_config(path).config, queue, content, os.environ)


async def test_split_turn_resumes_after_worker_restarts_and_source_queue_refusal(
    core_database, batching_config
):
    dsn, tenant, admin = core_database
    path = batching_config(max_turns=1, max_messages=2, pending=1)
    app = create_api_only_app(path)
    messages = [
        {**MESSAGE, "content": "first"},
        {**MESSAGE, "content": "second 🚀", "learning_eligible": False},
        {**MESSAGE, "content": "third"},
    ]
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        auth = await _user_headers(client, admin, "alice")
        retained = await _append(client, auth, "long", messages)
        assert retained.status_code == 202, retained.text
        turn = retained.json()["turn_id"]
        route = f"{ROUTE}/{turn}"
        full = await _append(client, auth, "too-many", [MESSAGE])
        assert full.status_code == 429, full.text
        assert _tick(dsn, path) == 1
        partial = (await client.get(route, headers=auth)).json()
        assert partial["status"] == "frozen"
        assert len(partial["parts"]) == 1
        assert (await client.delete(route, headers=auth)).status_code == 409
        assert _tick(dsn, path) == 0
        blocked = (await client.get(route, headers=auth)).json()
        assert blocked["status"] == "blocked"
        assert blocked["blocked_reason"] == "source_queue_full"
        assert blocked["parts"] == partial["parts"]

        op_id = partial["parts"][0]["operation_id"]
        cancelled = await client.post(f"/v1/users/alice/operations/{op_id}/cancel", headers=auth)
        assert cancelled.status_code == 200, cancelled.text
        # Move only the synthetic backoff deadline so the fresh worker can retry now.
        with psycopg.connect(dsn) as connection:
            connection.execute(
                "UPDATE conversation_batches SET due_at=clock_timestamp() WHERE tenant_id=%s",
                (tenant,),
            )
        assert _tick(dsn, path) == 1
        transferred = (await client.get(route, headers=auth)).json()
        assert transferred["status"] == "materialized"
        assert transferred["parts"][:1] == partial["parts"]
        assert len(transferred["parts"]) == 2

    from oam.contracts.evidence import EvidenceAppendRequest

    with psycopg.connect(dsn) as connection:
        originals = connection.execute(
            "SELECT v.original_bytes FROM conversation_turn_parts p "
            "JOIN source_versions v USING (tenant_id,user_id,source_id) "
            "WHERE p.tenant_id=%s AND p.turn_id=%s ORDER BY p.accepted_seq",
            (tenant, turn),
        ).fetchall()
        remaining = connection.execute(
            "SELECT messages FROM conversation_turns WHERE tenant_id=%s AND turn_id=%s",
            (tenant, turn),
        ).fetchone()[0]
    assert remaining is None
    batches = [EvidenceAppendRequest.model_validate_json(original) for (original,) in originals]
    assert [[message.content for message in batch.messages] for batch in batches] == [
        ["first", "second 🚀"],
        ["third"],
    ]
    assert [message.learning_eligible for batch in batches for message in batch.messages] == [
        True,
        False,
        True,
    ]


async def test_idle_snapshot_survives_setting_change_and_worker_runs_offline(
    core_database, batching_config
):
    from test_core_http import SyntheticIndexModels

    from oam.config import load_config
    from oam.workers.runner import WorkerRunner

    dsn, tenant, admin = core_database
    path = batching_config(max_turns=3, idle_seconds=1800)
    app = create_api_only_app(path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        auth = await _user_headers(client, admin, "alice")
        other = await _user_headers(client, admin, "bob")
        first = await _append(client, auth, "first", [MESSAGE])
        assert first.status_code == 202, first.text
        first_route = f"{ROUTE}/{first.json()['turn_id']}"
        assert (await client.get(first_route, headers=other)).status_code == 404
        bob_route = first_route.replace("/alice/", "/bob/")
        assert (await client.get(bob_route, headers=other)).status_code == 404
        offline = await _append(client, auth, "first", [MESSAGE], conversation="offline")
        assert offline.status_code == 202, offline.text
        offline_route = f"{ROUTE}/{offline.json()['turn_id']}"

        with psycopg.connect(dsn) as connection:
            connection.execute(
                "UPDATE memory_settings SET overrides="
                """'{"conversation_batching_max_turns":1,"conversation_batching_idle_seconds":30}'"""
            )
        second = await _append(client, auth, "second", [MESSAGE])
        assert second.status_code == 202, second.text
        assert (await client.get(first_route, headers=auth)).json()["status"] == "pending"
        third = await _append(client, auth, "first", [MESSAGE], conversation="other")
        assert third.status_code == 202, third.text
        third_route = f"{ROUTE}/{third.json()['turn_id']}"
        assert (await client.get(third_route, headers=auth)).json()["status"] == "frozen"
        assert (await client.delete(third_route, headers=auth)).json()["status"] == "withdrawn"
        assert (await client.delete(third_route, headers=auth)).json()["status"] == "withdrawn"

        with psycopg.connect(dsn) as connection:
            connection.execute(
                "UPDATE conversation_batches SET due_at=clock_timestamp() "
                "WHERE tenant_id=%s AND conversation_id='session' AND state='pending'",
                (tenant,),
            )
        # At a stale deadline a new append opens its own batch before the worker resumes.
        next_turn = await _append(client, auth, "after-deadline", [MESSAGE])
        assert next_turn.status_code == 202, next_turn.text
        assert (await client.get(first_route, headers=auth)).json()["status"] == "frozen"

        with psycopg.connect(dsn) as connection:
            connection.execute(
                "UPDATE memory_settings SET overrides="
                """'{"conversation_batching_enabled":false}'"""
            )
        capabilities = (await client.get("/v1/capabilities")).json()
        assert capabilities["conversation_batching"] == {
            "supported": True,
            "enabled": False,
            "default_capture": True,
        }
        assert (await _append(client, auth, "first", [MESSAGE])).json() == first.json()
        fixed = await _append(client, auth, "fixed", [MESSAGE])
        assert fixed.status_code == 202, fixed.text
        fixed_route = f"{ROUTE}/{fixed.json()['turn_id']}"
        assert (await client.get(fixed_route, headers=auth)).json()["status"] == "pending"
        assert (await client.get(offline_route, headers=auth)).json()["status"] == "pending"

    # Only the worker sees this conversation after its deadline.
    with psycopg.connect(dsn) as connection:
        connection.execute(
            "UPDATE conversation_batches SET due_at=clock_timestamp() "
            "WHERE tenant_id=%s AND conversation_id='offline'",
            (tenant,),
        )
    config = load_config(path).config
    models = SyntheticIndexModels()
    for _ in range(6):
        runner = WorkerRunner(
            config,
            make_conninfo(dsn, options="-c role=oam_queue"),
            make_conninfo(dsn, options="-c role=oam_content"),
            os.environ,
        )
        runner.models = models
        assert runner.run_once() == 0
    assert "extraction" in models.generation_calls
    app = create_api_only_app(path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        first_status = (await client.get(first_route, headers=auth)).json()
        later = (await client.get(f"{ROUTE}/{next_turn.json()['turn_id']}", headers=auth)).json()
        assert first_status["status"] == later["status"] == "materialized"
        assert first_status["parts"][0]["source_id"] != later["parts"][0]["source_id"]
        assert (await client.get(third_route, headers=auth)).json()["parts"] == []
        assert (await client.get(offline_route, headers=auth)).json()["status"] == "materialized"
        op_id = first_status["parts"][0]["operation_id"]
        operation = await client.get(f"/v1/users/alice/operations/{op_id}", headers=auth)
        assert operation.status_code == 200, operation.text
        assert operation.json()["status"] == "succeeded", operation.text


async def test_token_trigger_rounds_once_across_turns(core_database, batching_config):
    _, _, admin = core_database
    path = batching_config(max_estimated_tokens=2)
    app = create_api_only_app(path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        auth = await _user_headers(client, admin, "alice")
        for index, character in enumerate("abcde"):
            response = await _append(client, auth, str(index), [{**MESSAGE, "content": character}])
            assert response.status_code == 202, response.text
            status = await client.get(f"{ROUTE}/{response.json()['turn_id']}", headers=auth)
            assert status.json()["status"] == ("frozen" if character == "e" else "pending")


async def test_withdrawal_and_materialization_have_one_winner(core_database, batching_config):
    dsn, _, admin = core_database
    path = batching_config(max_turns=1)
    app = create_api_only_app(path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        auth = await _user_headers(client, admin, "alice")
        response = await _append(client, auth, "race", [MESSAGE])
        assert response.status_code == 202, response.text
        route = f"{ROUTE}/{response.json()['turn_id']}"
        withdrawn, admitted = await asyncio.gather(
            client.delete(route, headers=auth), asyncio.to_thread(_tick, dsn, path)
        )
        final = (await client.get(route, headers=auth)).json()
        assert (withdrawn.status_code, admitted, final["status"], len(final["parts"])) in {
            (200, 0, "withdrawn", 0),
            (409, 1, "materialized", 1),
        }
