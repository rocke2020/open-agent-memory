"""Real hierarchical policy and named Profile publication through authenticated HTTP."""

import asyncio
import json

import httpx
import psycopg
import pytest
import yaml
from api_test_app import create_api_only_app
from psycopg.conninfo import make_conninfo
from psycopg_pool import ConnectionPool
from test_core_http import core_database as core_database
from test_core_http import use_created_user_key

from oam.config import load_config
from oam.profiles.scheduling import run_profile_schedule_tick
from oam.workers.index_source import process_one

pytestmark = pytest.mark.integration


async def test_profile_names_are_display_labels_unique_per_user(core_database, tmp_path):
    _, _, admin_headers = core_database
    config_path = tmp_path / "profile-names.yaml"
    config_path.write_text("profile: {refresh_after_consolidation: false}\n", encoding="utf-8")
    app = create_api_only_app(config_path)
    base = "/v1/users/alice/profiles"
    name = "科技新闻 · Café 🔬"
    instruction = "根据记忆，总结最新的科技新闻"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=admin_headers
        ) as client,
    ):
        await use_created_user_key(client, "alice")
        old = await client.post(base, json={"profile_id": "work"})
        assert old.status_code == 201, old.text
        assert old.json() == {"profile_id": "work", "instruction": None}

        responses = await asyncio.gather(
            client.post(base, json={"name": f" {name} ", "instruction": instruction}),
            client.post(base, json={"name": f" {name} ", "instruction": instruction}),
        )
        created, duplicate = sorted(responses, key=lambda response: response.status_code)
        assert created.status_code == 201, created.text
        assert duplicate.status_code == 409, duplicate.text
        profile = created.json()
        profile_id = profile["profile_id"]
        assert profile == {"profile_id": profile_id, "name": name, "instruction": instruction}
        assert profile_id.isascii() and profile_id != "user"
        assert (await client.get(f"{base}/{profile_id}")).json()["instruction"] == instruction
        items = (await client.get(base)).json()["items"]
        assert {item["profile_id"] for item in items} == {"user", "work", profile_id}
        assert profile in items

        export_base = "/v1/users/alice/exports"
        export = await client.post(export_base)
        assert export.status_code == 202, export.text
        export_url = f"{export_base}/{export.json()['export_id']}"
        manifest = (await client.get(export_url)).json()
        records = []
        for part in manifest["parts"]:
            downloaded = await client.get(f"{export_url}/records/{part['index']}")
            assert downloaded.status_code == 200, downloaded.text
            records.extend(json.loads(line) for line in downloaded.text.splitlines())
        exported = next(record for record in records if record.get("profile_id") == profile_id)
        assert exported["name"] == name and exported["instruction"] == instruction

        for repeated_name in ("科技新闻 · Cafe\u0301 🔬", "work"):
            rejected = await client.post(base, json={"name": repeated_name})
            assert rejected.status_code == 409, rejected.text
            assert rejected.json()["detail"]["code"] == "ProfileAlreadyExists"
        distinct = await client.post(base, json={"name": "科技新闻 · café 🔬"})
        assert distinct.status_code == 201, distinct.text
        for invalid in ({}, {"name": "  "}, {"name": "\x00"}, {"name": name, "profile_id": "x"}):
            rejected = await client.post(base, json=invalid)
            assert rejected.status_code == 422, rejected.text

        client.headers.update(admin_headers)
        await use_created_user_key(client, "bob")
        other = await client.post("/v1/users/bob/profiles", json={"name": name})
        assert other.status_code == 201, other.text
        assert other.json()["profile_id"] != profile_id


async def test_named_profiles_inherit_policy_and_publish_independent_revisions(
    core_database, tmp_path
):
    dsn, tenant, headers = core_database
    selected = tmp_path / "named.yaml"
    selected.write_text(
        yaml.safe_dump(
            {
                "profile": {
                    "refresh_after_consolidation": False,
                    "min_refresh_interval_seconds": 86400,
                }
            }
        ),
        encoding="utf-8",
    )
    config = load_config(selected).config
    queue_dsn = make_conninfo(dsn, options="-c role=oam_queue")
    content_dsn = make_conninfo(dsn, options="-c role=oam_content")
    app = create_api_only_app(selected)
    base = "/v1/users/alice"
    with ConnectionPool(queue_dsn) as queue, ConnectionPool(content_dsn) as content:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
            ) as client,
        ):
            await use_created_user_key(client, "alice")
            response = await client.post(base + "/profiles", json={"profile_id": "work"})
            assert response.status_code == 201, response.text
            response = await client.get(base + "/profiles")
            assert response.status_code == 200, response.text
            assert {item["profile_id"] for item in response.json()["items"]} == {"user", "work"}
            response = await client.patch(
                base + "/profile/policy",
                json={"refresh_after_consolidation": True, "min_refresh_interval_seconds": 7200},
            )
            assert response.status_code == 200, response.text
            inherited = await client.get(base + "/profiles/work/policy")
            assert inherited.json()["policy"]["refresh_after_consolidation"] is True
            assert inherited.json()["policy"]["min_refresh_interval_seconds"] == 7200
            response = await client.patch(
                base + "/profiles/work/policy", json={"min_refresh_interval_seconds": 0}
            )
            assert response.status_code == 200, response.text
            assert response.json()["policy"]["min_refresh_interval_seconds"] == 0
            response = await client.patch(
                base + "/profile/policy", json={"min_refresh_interval_seconds": 3600}
            )
            assert response.status_code == 200, response.text
            inherited = await client.get(base + "/profiles/work/policy")
            assert inherited.json()["policy"]["min_refresh_interval_seconds"] == 0
            response = await client.patch(
                base + "/profiles/work/policy", json={"min_refresh_interval_seconds": None}
            )
            assert response.status_code == 200, response.text
            assert response.json()["policy"]["min_refresh_interval_seconds"] == 3600
            response = await client.post(
                base + "/profile-data",
                json={
                    "profile_data_id": "basic",
                    "subtype": "basic-profile/v1",
                    "content": {"date_of_birth": "1990-05-10"},
                },
                headers={"Idempotency-Key": "named-basic"},
            )
            assert response.status_code == 202, response.text
            assert process_one(
                config, queue_dsn, content_dsn, models=object(), worker_id="named-input"
            )
            assert run_profile_schedule_tick(config, queue, content) == 2
            assert process_one(
                config, queue_dsn, content_dsn, models=object(), worker_id="named-first"
            )
            assert process_one(
                config, queue_dsn, content_dsn, models=object(), worker_id="named-second"
            )
            singular = await client.get(base + "/profile")
            named = await client.get(base + "/profiles/work")
            assert singular.status_code == named.status_code == 200
            assert "1990-05-10" in singular.json()["content"]
            assert "1990-05-10" in named.json()["content"]
            with psycopg.connect(dsn) as connection:
                clocks = connection.execute(
                    "SELECT profile_id,last_success_at,last_admitted_at "
                    "FROM profile_refresh_policies "
                    "WHERE tenant_id=%s ORDER BY profile_id",
                    (tenant,),
                ).fetchall()
                assert [row[0] for row in clocks] == ["user", "work"]
                assert all(row[1] and row[2] for row in clocks)
            # Explicit full refresh of one Profile must not alter the other's clock/revision.
            response = await client.post(base + "/profiles/work/refresh", json={"mode": "full"})
            assert response.status_code == 202, response.text
            assert process_one(
                config, queue_dsn, content_dsn, models=object(), worker_id="named-manual"
            )
            with psycopg.connect(dsn) as connection:
                after = connection.execute(
                    "SELECT profile_id,last_success_at,last_admitted_at "
                    "FROM profile_refresh_policies "
                    "WHERE tenant_id=%s ORDER BY profile_id",
                    (tenant,),
                ).fetchall()
                assert after[0] == clocks[0]
                assert after[1][1] > clocks[1][1]
            same_default = await client.get(base + "/profile")
            newer_named = await client.get(base + "/profiles/work")
            assert same_default.json()["profile_revision"] == singular.json()["profile_revision"]
            assert newer_named.json()["profile_revision"] > named.json()["profile_revision"]
            response = await client.patch(
                base + "/profile/policy",
                json={"refresh_after_consolidation": None, "min_refresh_interval_seconds": None},
            )
            assert response.status_code == 200, response.text
            assert response.json()["policy"]["refresh_after_consolidation"] is False
            inherited = await client.get(base + "/profiles/work/policy")
            assert inherited.json()["policy"]["min_refresh_interval_seconds"] == 86400

            for path in ("/profile", "/profiles/work"):
                changed = await client.post(
                    base + path + "/refresh", json={"instruction": "New format"}
                )
                assert changed.status_code == 202
                current = (await client.get(base + path)).json()
                assert current["instruction"] == "New format" and current["freshness"] == "dirty"
            receipt = await client.post(base + "/exports")
            assert receipt.status_code == 202
            manifest = (await client.get(base + "/exports/" + receipt.json()["export_id"])).json()
            assert [(item["profile_id"], item["freshness"]) for item in manifest["profiles"]] == [
                ("user", "dirty"),
                ("work", "dirty"),
            ]


async def test_untouched_profile_defaults_inherit_on_incremental_and_24_hours(core_database):
    from test_core_http import ROOT

    dsn, tenant, headers = core_database
    selected = ROOT / "configs/oam.yaml"
    config = load_config(selected).config
    assert config.profile.refresh_after_consolidation is True
    assert config.profile.refresh_mode == "incremental"
    assert config.profile.min_refresh_interval_seconds == 86400
    app = create_api_only_app(selected)
    queue_dsn = make_conninfo(dsn, options="-c role=oam_queue")
    content_dsn = make_conninfo(dsn, options="-c role=oam_content")
    base = "/v1/users/defaults"
    with ConnectionPool(queue_dsn) as queue, ConnectionPool(content_dsn) as content:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
            ) as client,
        ):
            await use_created_user_key(client, "defaults")
            created = await client.post(base + "/profiles", json={"profile_id": "work"})
            assert created.status_code == 201, created.text
            for path in ("/profile/policy", "/profiles/user/policy", "/profiles/work/policy"):
                response = await client.get(base + path)
                assert response.status_code == 200, response.text
                policy = response.json()["policy"]
                assert policy["refresh_after_consolidation"] is True
                assert policy["mode"] == "incremental"
                assert policy["min_refresh_interval_seconds"] == 86400
            with psycopg.connect(dsn) as connection:
                assert connection.execute(
                    "SELECT profile_refresh_overrides FROM users WHERE tenant_id=%s", (tenant,)
                ).fetchall() == [({},)]
                assert connection.execute(
                    "SELECT overrides FROM profile_refresh_policies WHERE tenant_id=%s", (tenant,)
                ).fetchall() == [({},), ({},)]
            body = {
                "profile_data_id": "basic",
                "subtype": "basic-profile/v1",
                "content": {"date_of_birth": "1990-05-10"},
            }
            response = await client.post(
                base + "/profile-data", json=body, headers={"Idempotency-Key": "default-input"}
            )
            assert response.status_code == 202, response.text
            assert process_one(
                config, queue_dsn, content_dsn, models=object(), worker_id="default-input"
            )
            assert run_profile_schedule_tick(config, queue, content) == 2
            for index in range(2):
                assert process_one(
                    config,
                    queue_dsn,
                    content_dsn,
                    models=object(),
                    worker_id=f"default-publish-{index}",
                )
            for path in ("/profile", "/profiles/work"):
                response = await client.get(base + path)
                assert response.status_code == 200, response.text
                assert "1990-05-10" in response.json()["content"]
            revised = await client.put(
                base + "/profile-data/basic",
                json={**body, "content": {"date_of_birth": "1991-05-10"}},
                headers={"Idempotency-Key": "default-revision", "If-Match": "1"},
            )
            assert revised.status_code == 202, revised.text
            assert process_one(
                config, queue_dsn, content_dsn, models=object(), worker_id="default-revision"
            )
            with psycopg.connect(dsn) as connection:
                connection.execute(
                    "UPDATE profile_refresh_policies SET next_check_at=clock_timestamp() "
                    "WHERE tenant_id=%s",
                    (tenant,),
                )
            assert run_profile_schedule_tick(config, queue, content) == 0
            with psycopg.connect(dsn) as connection:
                assert connection.execute(
                    "SELECT profile_id,max(profile_revision) FROM profiles "
                    "WHERE tenant_id=%s GROUP BY profile_id ORDER BY profile_id",
                    (tenant,),
                ).fetchall() == [("user", 1), ("work", 1)]
                assert connection.execute(
                    "SELECT count(*) FROM operations WHERE tenant_id=%s AND kind='refresh_profile'",
                    (tenant,),
                ).fetchone() == (2,)
