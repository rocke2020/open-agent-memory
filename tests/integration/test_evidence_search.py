"""Inspect searchable interaction sources without relying on learned memories."""

import logging

import pytest
from test_core_http import core_database as core_database
from test_memory_removal import SOURCE, USER, _client, _content
from test_memory_removal import removal_database as removal_database
from test_source_temporal_http import NoFactModels, interaction, process
from test_source_temporal_http import temporal_client as temporal_client

from oam.db.inspection import SourceInspector

pytestmark = pytest.mark.integration
PATH = "/v1/users/scope/evidence/search"


async def test_search_finds_original_without_facts_and_excludes_context(temporal_client, caplog):
    client, app, config, dsn, _ = temporal_client
    body = interaction("昨天下午咖啡喝多了。")
    user = body["messages"][0]
    marker = "下午 Coffee%_"
    body["messages"] = [
        {**user, "role": "assistant", "content": "Opening"},
        user,
        {**user, "content": "前" * 290 + marker + "后" * 150},
        {**user, "content": marker},
        {**user, "role": "assistant", "content": "Hidden", "learning_eligible": False},
    ]
    receipt = await client.post("/v1/retain", json=body, headers={"Idempotency-Key": "coffee"})
    assert receipt.status_code == 202, receipt.text
    models = NoFactModels()
    assert process(config, dsn, models)
    app.state.runtime.models = models
    before = (models.embedding_calls, len(models.generation_calls))
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    response = await client.post(PATH, json={})
    assert response.status_code == 200, response.text
    page = response.json()
    (row,) = page["items"]
    assert row["memory_count"] == 0 and page["next_after"] is None
    assert row["role"] == "user" and row["message_index"] == 1
    assert row["preview"] == user["content"]
    for query in (row["source_id"], "  咖啡  ", " "):
        assert (await client.post(PATH, json={"query": query})).json() == page
    detail = (await client.get(f"/v1/users/scope/evidence/{row['source_id']}")).json()
    assert detail["policy_epoch"] == page["policy_epoch"]
    assert detail["active_version"] == row["active_version"]
    assert detail["original"]["messages"][-1]["content"] == "Hidden"
    result = (await client.post(PATH, json={"query": marker.lower()})).json()
    (match,) = result["items"]
    assert match["message_index"] == 2 and match["source_id"] == row["source_id"]
    assert len(match["preview"]) == 240 and marker in match["preview"]
    assert any(
        p["passage_id"] == match["passage_id"] and p["locator"]["message_index"] == 2
        for p in detail["passages"]
    )
    for query in ("Hidden", "Co_fee", "C%e", row["source_id"][:-1]):
        assert (await client.post(PATH, json={"query": query})).json()["items"] == []
    assert before == (models.embedding_calls, len(models.generation_calls))
    assert "operation=evidence_search" in caplog.text and "returned=1" in caplog.text
    assert marker not in caplog.text and marker.lower() not in caplog.text


async def test_evidence_cursor_uses_matching_current_sources(temporal_client):
    client, _, config, dsn, tenant = temporal_client
    models = NoFactModels()
    for text in ("olive", "lemon", "pear"):
        receipt = await client.post(
            "/v1/retain", json=interaction(text), headers={"Idempotency-Key": text}
        )
        assert receipt.status_code == 202
        assert process(config, dsn, models)
        assert process(config, dsn, models)
    with _content(dsn, tenant, "scope") as connection:
        connection.execute("UPDATE sources SET created_at='2026-01-01T00:00:00Z'")
    all_rows = (await client.post(PATH, json={})).json()["items"]
    ids = [item["source_id"] for item in all_rows]
    assert len(set(ids)) == 3 and ids == sorted(ids, reverse=True)
    first = (await client.post(PATH, json={"limit": 1})).json()
    assert first["items"] == all_rows[:1] and first["next_after"] == ids[0]
    after = {"after": first["next_after"]}
    rest = (await client.post(PATH, json=after)).json()
    assert rest["items"] == all_rows[1:] and rest["next_after"] is None
    last = {"query": all_rows[-1]["preview"], "limit": 1}
    assert (await client.post(PATH, json=last)).json()["items"] == all_rows[-1:]
    assert (await client.post(PATH, json={**last, **after})).status_code == 422
    with _content(dsn, tenant, "scope") as connection:
        connection.execute("UPDATE sources SET status='deleted' WHERE source_id=%s", (ids[0],))
        connection.execute(
            "UPDATE source_versions SET status='superseded' WHERE source_id=%s", (ids[1],)
        )
    stale = await client.post(PATH, json=after)
    assert stale.status_code == 422 and stale.json()["detail"]["code"] == "InvalidRequest"
    assert (await client.post(PATH, json={})).json()["items"] == all_rows[-1:]


async def test_evidence_count_uses_distinct_current_l1_support_in_scope(removal_database):
    db = removal_database
    path = f"/v1/users/{USER}/evidence/search"
    with _content(db.dsn, db.tenant) as connection:
        connection.execute("""
            INSERT INTO passages(tenant_id,user_id,passage_id,evidence_id,parse_revision,
                locator,normalized_text,generation_id,visible_from)
            SELECT tenant_id,user_id,'extra',evidence_id,parse_revision,locator,
                normalized_text,generation_id,visible_from FROM passages
        """)
        connection.execute("""
            INSERT INTO support(tenant_id,user_id,memory_id,evidence_id,passage_id,
                support_kind,span)
            SELECT tenant_id,user_id,memory_id,evidence_id,'extra',support_kind,span FROM support
        """)
    async with _client(db.headers) as client:
        assert (await client.post(path, json={}, headers=db.other_headers)).status_code == 404
        assert (await client.post(path, json={"query": "other-" + SOURCE})).json()["items"] == []
        assert (await client.post(path, json={"after": "other-" + SOURCE})).status_code == 422
        for expected in (4, 0):
            if not expected:
                with _content(db.dsn, db.tenant) as connection:
                    connection.execute("UPDATE memories SET visible_to=10")
            (row,) = (await client.post(path, json={})).json()["items"]
            result = await client.get(
                f"/v1/users/{USER}/memories", params={"source_id": SOURCE, "memory_type": "basic"}
            )
            assert row["source_id"] == SOURCE
            assert row["memory_count"] == result.json()["total"] == expected


async def test_invalid_evidence_search_inputs(temporal_client):
    client, *_ = temporal_client
    for body in (
        {"limit": 0},
        {"limit": 201},
        {"limit": True},
        {"after": ""},
        {"query": "\x00"},
        {"query": "x" * 1025},
        {"user_id": "other"},
    ):
        assert (await client.post(PATH, json=body)).status_code == 422
    assert (await client.post(PATH, json={"limit": 200, "query": "x" * 1024})).status_code == 200


async def test_evidence_page_discarded_when_policy_changes(removal_database, monkeypatch):
    admit = SourceInspector._admit

    def change_policy(connection, authority):
        epoch = admit(connection, authority)
        connection.execute("UPDATE users SET policy_epoch=policy_epoch+1")
        return epoch

    monkeypatch.setattr(SourceInspector, "_admit", staticmethod(change_policy))
    async with _client(removal_database.headers) as client:
        result = await client.post(f"/v1/users/{USER}/evidence/search", json={})
        assert result.status_code == 503
        assert result.json() == {"detail": {"code": "SourcePolicyChanged"}}
