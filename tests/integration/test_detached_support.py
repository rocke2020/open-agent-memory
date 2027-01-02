"""Withdrawing an old support must not undo a published correction."""

from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb
from test_memory_removal import (
    INSIGHT,
    REMOVED_MEMORY,
    SURVIVING_MEMORY,
    USER,
    _client,
    _content,
    _items,
)
from test_memory_removal import core_database as core_database
from test_memory_removal import removal_database as removal_database
from test_memory_removal_cleanup import _seed_copies
from test_recall_repository import add_fact

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("route", ["evidence", "memories"])
async def test_withdraw_detached_support_keeps_current_revision(removal_database, route):
    database = removal_database
    key = database.tenant, USER
    _seed_copies(database)
    with _content(database.dsn, database.tenant) as connection:
        authority = SimpleNamespace(tenant_id=database.tenant, user_id=USER)
        add_fact(connection, authority, "detached", "This fact describes another schedule.")
        generation = connection.execute(
            "SELECT index_generation_id FROM users WHERE tenant_id=%s AND user_id=%s", key
        ).fetchone()[0]
        for table in ("passages", "memories", "search_units"):
            connection.execute(
                f"UPDATE {table} SET generation_id=%s WHERE tenant_id=%s AND user_id=%s "
                "AND generation_id='generation'",
                (generation, *key),
            )
        # Only the superseded revision cited the extra support.
        connection.execute(
            "INSERT INTO insight_support VALUES (%s,%s,%s,1,'detached',1)", (*key, INSIGHT)
        )
        connection.execute(
            "UPDATE insights SET input_digest=%s WHERE insight_id=%s AND revision=2",
            (b"r" * 32, INSIGHT),
        )
        # A previous repair receipt still remembers the original support.
        prior = {
            "next_revision": {INSIGHT: 1},
            "support": {INSIGHT: [{"revision": 1, "memory_id": "detached", "support_revision": 1}]},
        }
        connection.execute(
            "INSERT INTO operations(tenant_id,user_id,operation_id,principal_id,kind,"
            "schema_version,status,stage_state,removal_target_kind,removal_target_id) "
            "VALUES (%s,%s,'prior-removal',%s,'remove_memory',1,'succeeded',%s,'memory','prior')",
            (*key, f"user:{USER}", Jsonb({"repair_inputs": prior})),
        )

    async with _client(database.headers) as client:
        before = await _items(client)
        assert {"detached", f"{INSIGHT}:r2"} <= before
        response = await client.delete(f"/v1/users/{USER}/{route}/detached")
        assert response.status_code == 202, response.text
        assert await _items(client) == before - {"detached"}
        database.cleanup()
        assert await _items(client) == before - {"detached"}

    with _content(database.dsn, database.tenant) as connection:
        assert connection.execute(
            "SELECT revision,visible_to FROM insights WHERE insight_id=%s", (INSIGHT,)
        ).fetchall() == [(2, None)]
        assert connection.execute(
            "SELECT insight_revision,memory_id FROM insight_support WHERE insight_id=%s "
            "ORDER BY memory_id",
            (INSIGHT,),
        ).fetchall() == [(2, REMOVED_MEMORY), (2, SURVIVING_MEMORY)]
        assert connection.execute(
            "SELECT insight_revision FROM search_units WHERE insight_id=%s", (INSIGHT,)
        ).fetchall() == [(2,)]
        assert connection.execute(
            "SELECT count(*) FROM operations WHERE stage_state ? 'insight_repairs'"
        ).fetchone() == (0,)
        # The original synthesis was checkpointed under a different source.
        assert connection.execute(
            "SELECT count(*) FROM index_stage_results "
            "WHERE output->>'text'='old selected synthesis'"
        ).fetchone() == (0,)
        assert connection.execute(
            "SELECT count(*) FROM index_stage_results WHERE stage_key=%s",
            (f"repair:{INSIGHT}:2:0:synthesis",),
        ).fetchone() == (1,)
