"""Config-owned scheduling through authenticated API and real durable workers."""

import httpx
import psycopg
import pytest
import yaml
from api_test_app import create_api_only_app
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from test_core_http import core_database as core_database
from test_core_http import use_created_user_key

from oam.config import load_config
from oam.profiles.scheduling import run_profile_schedule_tick
from oam.workers.index_source import process_one

pytestmark = pytest.mark.integration


async def test_server_profile_schedule_publishes_exact_data_and_enforces_floor(
    core_database, tmp_path
):
    dsn, tenant, headers = core_database
    config_path = tmp_path / "scheduled.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "profile": {
                    "refresh_after_consolidation": True,
                    "min_refresh_interval_seconds": 86400,
                }
            }
        ),
        encoding="utf-8",
    )
    config = load_config(config_path).config
    queue_dsn = make_conninfo(dsn, options="-c role=oam_queue")
    content_dsn = make_conninfo(dsn, options="-c role=oam_content")
    app = create_api_only_app(config_path)

    def due():
        with psycopg.connect(dsn) as connection:
            connection.execute(
                "UPDATE profile_refresh_policies SET next_check_at=clock_timestamp() "
                "WHERE tenant_id=%s",
                (tenant,),
            )

    with ConnectionPool(queue_dsn) as queue, ConnectionPool(content_dsn) as content:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
            ) as client,
        ):
            await use_created_user_key(client, "scheduled")
            assert run_profile_schedule_tick(config, queue, content) == 0  # Blank user.
            effective = await client.get("/v1/users/scheduled/profile/policy")
            assert effective.status_code == 200, effective.text
            assert effective.json()["policy"]["refresh_after_consolidation"] is True
            assert effective.json()["policy"]["min_refresh_interval_seconds"] == 86400
            body = {
                "profile_data_id": "basic",
                "subtype": "basic-profile/v1",
                "content": {"date_of_birth": "1990-05-10"},
            }
            created = await client.post(
                "/v1/users/scheduled/profile-data", json=body, headers={"Idempotency-Key": "first"}
            )
            assert created.status_code == 202, created.text
            assert process_one(
                config, queue_dsn, content_dsn, models=object(), worker_id="exact-input"
            )
            with psycopg.connect(dsn) as connection:
                connection.execute(
                    "UPDATE profile_refresh_policies SET policy=%s WHERE tenant_id=%s",
                    (
                        Jsonb(
                            {
                                "mode": "full",
                                "min_refresh_interval_seconds": 0,
                                "refresh_after_consolidation": False,
                            }
                        ),
                        tenant,
                    ),
                )
            due()
            assert run_profile_schedule_tick(config, queue, content) == 1
            with psycopg.connect(dsn) as connection:
                assert connection.execute(
                    "SELECT stage_state->>'mode' FROM operations WHERE tenant_id=%s "
                    "AND kind='refresh_profile'",
                    (tenant,),
                ).fetchall() == [("incremental",)]
            assert process_one(
                config, queue_dsn, content_dsn, models=object(), worker_id="exact-profile"
            )
            profile = await client.get("/v1/users/scheduled/profile")
            assert profile.status_code == 200, profile.text
            assert "1990-05-10" in profile.json()["content"]
            due()
            assert run_profile_schedule_tick(config, queue, content) == 0  # No change.
            changed = await client.put(
                "/v1/users/scheduled/profile-data/basic",
                json={**body, "content": {"date_of_birth": "1991-05-10"}},
                headers={"Idempotency-Key": "second", "If-Match": "1"},
            )
            assert changed.status_code == 202, changed.text
            assert process_one(
                config, queue_dsn, content_dsn, models=object(), worker_id="exact-revision"
            )
            due()
            assert run_profile_schedule_tick(config, queue, content) == 0  # 24-hour floor.
            with psycopg.connect(dsn) as connection:
                connection.execute(
                    "UPDATE profile_refresh_policies "
                    "SET last_success_at=clock_timestamp()-interval '25 hours',"
                    "last_admitted_at=clock_timestamp()-interval '25 hours' WHERE tenant_id=%s",
                    (tenant,),
                )
            due()
            assert run_profile_schedule_tick(config, queue, content) == 1
            assert process_one(
                config, queue_dsn, content_dsn, models=object(), worker_id="exact-republish"
            )
            profile = await client.get("/v1/users/scheduled/profile")
            assert "1991-05-10" in profile.json()["content"]
            effective = await client.get("/v1/users/scheduled/profile/policy")
            assert effective.json()["policy"]["mode"] == "incremental"
            assert effective.json()["policy"]["min_refresh_interval_seconds"] == 86400
