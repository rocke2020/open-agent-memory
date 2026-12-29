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
from oam.profiles.worker import StaleProfileWork, process_profile_claim
from oam.workers.claims import claim_one
from oam.workers.index_source import process_one

pytestmark = pytest.mark.integration


async def test_remove_named_profile_withdraws_revisions_and_cancels_refresh(
    core_database, tmp_path
):
    dsn, tenant, headers = core_database
    selected = tmp_path / "remove-profile.yaml"
    selected.write_text("profile: {refresh_after_consolidation: false}\n", encoding="utf-8")
    config = load_config(selected).config
    queue_dsn = make_conninfo(dsn, options="-c role=oam_queue")
    content_dsn = make_conninfo(dsn, options="-c role=oam_content")
    app = create_api_only_app(selected)
    base = "/v1/users/alice"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "alice")
        created = await client.post(base + "/profiles", json={"name": "Disposable profile"})
        assert created.status_code == 201, created.text
        profile_id = created.json()["profile_id"]
        path = f"{base}/profiles/{profile_id}"
        data = await client.post(
            base + "/profile-data",
            json={
                "profile_data_id": "basic",
                "subtype": "basic-profile/v1",
                "content": {"date_of_birth": "1990-05-10"},
            },
            headers={"Idempotency-Key": "profile-remove-input"},
        )
        assert data.status_code == 202, data.text
        assert process_one(
            config, queue_dsn, content_dsn, models=object(), worker_id="remove-input"
        )
        initial = await client.post(path + "/refresh", json={"mode": "full"})
        assert initial.status_code == 202, initial.text
        assert process_one(config, queue_dsn, content_dsn, models=object(), worker_id="publish")
        assert "1990-05-10" in (await client.get(path)).json()["content"]
        created_export = await client.post(base + "/exports")
        assert created_export.status_code == 202, created_export.text
        export = f"{base}/exports/{created_export.json()['export_id']}"
        assert profile_id in {
            item["profile_id"] for item in (await client.get(export)).json()["profiles"]
        }
        pending = await client.post(path + "/refresh", json={"mode": "full"})
        assert pending.status_code == 202, pending.text
        operation_id = pending.json()["operation_id"]
        assert (await client.get(path)).json()["refresh_operation"] == {
            "operation_id": operation_id,
            "status": "accepted",
            "error": None,
            "error_detail": None,
        }
        assert "refresh_operation" not in (await client.get(base + "/profile")).json()
        with psycopg.connect(queue_dsn) as connection:
            claim = claim_one(
                connection.cursor(),
                worker_id="in-flight",
                attempt_id="in-flight-attempt",
                lease_seconds=60,
                user_concurrency=1,
            )
        assert claim is not None and claim.operation_id == operation_id
        with psycopg.connect(dsn) as connection:
            connection.execute(
                "UPDATE attempts SET disposition='unknown_external_outcome' "
                "WHERE tenant_id=%s AND user_id='alice' AND attempt_id=%s",
                (tenant, claim.attempt_id),
            )

        owner_headers = client.headers.copy()
        client.headers.update(headers)
        await use_created_user_key(client, "bob")
        assert (await client.get(path + "/history")).json()["detail"]["code"] == "UserUnavailable"
        denied = await client.delete(path)
        assert denied.status_code == 404, denied.text
        assert denied.json()["detail"]["code"] == "UserUnavailable"
        client.headers.update(owner_headers)
        assert (await client.get(path)).status_code == 200

        removed = await client.delete(path)
        assert removed.status_code == 204, removed.text
        assert removed.content == b""
        assert (await client.delete(path)).status_code == 204
        assert (await client.delete(base + "/profiles/user")).status_code == 422
        assert (await client.get(path)).status_code == 404
        assert (await client.get(path + "/history")).json()["detail"]["code"] == "ProfileNotFound"
        assert (await client.get(path + "/policy")).status_code == 404
        assert (await client.post(path + "/refresh", json={})).status_code == 404
        assert (await client.get(base + "/profiles")).json()["items"] == [
            {"profile_id": "user", "instruction": None}
        ]
        assert (await client.get(base + "/profile-data/basic")).status_code == 200
        assert (await client.get(export)).status_code == 409
        operation = f"{base}/operations/{operation_id}"
        assert (await client.get(operation)).json()["status"] == "cancelled"
        retry = await client.post(
            operation + "/retry", headers={"Idempotency-Key": "removed-profile-retry"}
        )
        assert retry.status_code == 409, retry.text
        assert retry.json()["detail"]["code"] == "RetryRequiresPlanning"
        assert not process_one(config, queue_dsn, content_dsn, models=object(), worker_id="removed")
        replacement = await client.post(base + "/profiles", json={"name": "Disposable profile"})
        assert replacement.status_code == 201, replacement.text
        assert replacement.json()["profile_id"] != profile_id
        reused = await client.post(base + "/profiles", json={"profile_id": profile_id})
        assert reused.status_code == 201, reused.text
        assert "refresh_operation" not in (await client.get(path)).json()
        refreshed = await client.post(path + "/refresh", json={"mode": "full"})
        assert refreshed.status_code == 202, refreshed.text
        with pytest.raises(StaleProfileWork):
            process_profile_claim(
                config, content_dsn, models=object(), claim=claim, worker_id="in-flight"
            )

    with psycopg.connect(dsn) as connection:
        assert connection.execute(
            "SELECT count(*) FROM profiles "
            "WHERE tenant_id=%s AND user_id='alice' AND profile_id=%s",
            (tenant, profile_id),
        ).fetchone() == (0,)


@pytest.mark.parametrize("worker_runs_first", [False, True])
async def test_legacy_retry_stays_bound_to_its_named_profile(
    core_database, tmp_path, worker_runs_first
):
    dsn, tenant, headers = core_database
    selected = tmp_path / "legacy-profile-retry.yaml"
    selected.write_text("profile: {refresh_after_consolidation: false}\n", encoding="utf-8")
    app = create_api_only_app(selected)
    base = "/v1/users/alice"
    path = base + "/profiles/work"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "alice")
        assert (
            await client.post(base + "/profiles", json={"profile_id": "work"})
        ).status_code == 201
        refresh = await client.post(path + "/refresh", json={"mode": "full"})
        assert refresh.status_code == 202, refresh.text
        original = refresh.json()["operation_id"]
        assert (await client.post(f"{base}/operations/{original}/cancel")).status_code == 200
        # Before named refreshes required re-admission, generic retry copied work but omitted
        # the stage state. A cancelled retry could itself be retried.
        with psycopg.connect(dsn) as connection:
            parent = original
            for retry_id, status in (("first-retry", "cancelled"), ("second-retry", "accepted")):
                connection.execute(
                    "INSERT INTO operations(tenant_id,user_id,operation_id,principal_id,kind,"
                    "schema_version,status,plan_sealed,retry_of_operation_id,stage_state) "
                    "SELECT tenant_id,user_id,%s,principal_id,kind,schema_version,%s,true,%s,'{}' "
                    "FROM operations WHERE tenant_id=%s AND user_id='alice' AND operation_id=%s",
                    (retry_id, status, parent, tenant, original),
                )
                connection.execute(
                    "INSERT INTO work_units(tenant_id,user_id,work_unit_id,operation_id,stage,"
                    "input_digest,generation_id,status,attempts_remaining) "
                    "SELECT tenant_id,user_id,%s,%s,stage,input_digest,generation_id,%s,3 "
                    "FROM work_units WHERE tenant_id=%s AND user_id='alice' AND operation_id=%s",
                    (
                        retry_id,
                        retry_id,
                        "queued" if status == "accepted" else status,
                        tenant,
                        original,
                    ),
                )
                parent = retry_id
        default = await client.get(base + "/profile")
        assert "refresh_operation" not in default.json()
        retry_path = base + "/operations/second-retry"
        default_refresh = await client.post(base + "/profile/refresh", json={"mode": "full"})
        assert default_refresh.status_code == 202, default_refresh.text
        assert (await client.get(retry_path)).json()["status"] == "pending"
        default_operation = f"{base}/operations/{default_refresh.json()['operation_id']}"
        assert (await client.post(default_operation + "/cancel")).status_code == 200
        queue_dsn = make_conninfo(dsn, options="-c role=oam_queue")
        content_dsn = make_conninfo(dsn, options="-c role=oam_content")
        config = load_config(selected).config
        if worker_runs_first:
            with pytest.raises(StaleProfileWork, match="Named Profile retry requires"):
                process_one(config, queue_dsn, content_dsn, models=object(), worker_id="legacy")
            assert (await client.get(retry_path)).json()["status"] == "partial"
            assert (await client.get(base + "/profile")).json()["profile_revision"] is None
        assert (await client.delete(path)).status_code == 204
        expected = "partial" if worker_runs_first else "cancelled"
        assert (await client.get(retry_path)).json()["status"] == expected
        retry = await client.post(retry_path + "/retry", headers={"Idempotency-Key": "third"})
        assert retry.status_code == 409, retry.text
        assert retry.json()["detail"]["code"] == "RetryRequiresPlanning"
        default_retry = await client.post(
            default_operation + "/retry", headers={"Idempotency-Key": "default-retry"}
        )
        assert default_retry.status_code == 201, default_retry.text
        retry_state = default_retry.json()["stage_state"]
        assert retry_state["profile_settings"] == config.profile.model_dump(mode="json")
        assert "instruction" not in retry_state
        assert process_one(config, queue_dsn, content_dsn, models=object(), worker_id="default")
        assert (await client.get(base + "/profile")).json()["refresh_operation"]["status"] == (
            "succeeded"
        )
        retry_replay = await client.post(
            default_operation + "/retry", headers={"Idempotency-Key": "default-retry"}
        )
        assert retry_replay.status_code == 201, retry_replay.text
        assert retry_replay.json()["operation_id"] == default_retry.json()["operation_id"]

        # An unchanged result must leave automation paused while the provider outcome is unknown.
        pending = await client.post(base + "/profile/refresh", json={"mode": "full"})
        pending_id = pending.json()["operation_id"]
        with psycopg.connect(queue_dsn) as connection:
            claim = claim_one(
                connection.cursor(),
                worker_id="ambiguous",
                attempt_id="ambiguous-attempt",
                lease_seconds=60,
                user_concurrency=1,
            )
        assert claim and claim.operation_id == pending_id
        with psycopg.connect(dsn) as connection:
            connection.execute(
                "UPDATE attempts SET disposition='unknown_external_outcome' "
                "WHERE tenant_id=%s AND user_id='alice' AND attempt_id=%s",
                (tenant, claim.attempt_id),
            )
            connection.execute(
                "UPDATE profile_refresh_policies SET paused=true "
                "WHERE tenant_id=%s AND user_id='alice' AND profile_id='user'",
                (tenant,),
            )
        assert (await client.post(base + "/profile/refresh", json={})).json()[
            "status"
        ] == "unchanged"
        assert (await client.get(base + "/profile/policy")).json()["paused"] is True


async def exported_profile(client, profile_id):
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
    return next(record for record in records if record.get("profile_id") == profile_id)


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

        exported = await exported_profile(client, profile_id)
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
            history = await client.get(base + "/profiles/work/history")
            assert history.status_code == 200, history.text
            assert [item["updated_at"] for item in history.json()["items"]] == [
                named.json()["updated_at"]
            ]
            assert history.json()["items"][0]["changed_at"] == newer_named.json()["updated_at"]
            assert (await client.get(base + "/profile/history")).json()["items"] == []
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


async def test_structured_profile_publication_and_failed_replacement(core_database, tmp_path):
    from oam.models.runtime import ModelResult, Usage
    from oam.profiles.document import InvalidProfileDocument
    from oam.tokens import resolve_counter

    dsn, tenant, headers = core_database
    selected = tmp_path / "schema.yaml"
    selected.write_text("profile: {refresh_after_consolidation: false}\n")
    config = load_config(selected).config
    queue = make_conninfo(dsn, options="-c role=oam_queue")
    content = make_conninfo(dsn, options="-c role=oam_content")
    app = create_api_only_app(selected)
    base = "/v1/users/alice"
    path = base + "/profiles/events"
    schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "topic": {"type": "string"},
                        "year": {"type": "integer", "maximum": 1e20},
                    },
                    "required": ["topic", "year"],
                },
            },
        },
        "required": ["items"],
    }
    good = {"items": [{"topic": "Birth", "year": 1990}]}
    request = {"instruction": "List events", "response_schema": schema}

    class Models:
        ingestion_counter = resolve_counter(config.tokenizer, {})
        output = good
        calls = 0

        def generate(self, role, *, user, system, **kwargs):
            self.calls += 1
            payload = json.loads(user)
            assert role == "profile" and "response_schema" in system
            assert payload["response_schema"] == schema
            assert payload["instruction"] == "List events"
            return ModelResult(
                content=json.dumps(
                    {"content": self.output, "support_ids": [payload["exact_fields"][0]["id"]]}
                ),
                usage=Usage(input_tokens=100, output_tokens=30),
            )

    models = Models()

    def process():
        assert process_one(config, queue, content, models=models, worker_id="schema")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "alice")
        app.state.runtime.models = models
        created = await client.post(base + "/profiles", json={"profile_id": "events", **request})
        assert created.status_code == 201, created.text
        assert created.json()["response_schema"] == schema
        assert (await client.get(path)).json()["response_schema"] == schema
        no_evidence = await client.post(path + "/refresh", json={})
        assert no_evidence.status_code == 202
        with pytest.raises(InvalidProfileDocument, match="evidence"):
            process()
        assert models.calls == 0
        empty = (await client.get(path)).json()
        assert empty["profile_revision"] is None
        assert empty["refresh_operation"]["status"] == "partial_failed"
        assert process_one(config, queue, content, models=models, worker_id="schema") is False
        data = await client.post(
            base + "/profile-data",
            json={
                "profile_data_id": "basic",
                "subtype": "basic-profile/v1",
                "content": {"date_of_birth": "1990-05-10"},
            },
            headers={"Idempotency-Key": "schema-input"},
        )
        assert data.status_code == 202, data.text
        process()
        accepted = await client.post(path + "/refresh", json=request)
        assert (await client.post(path + "/refresh", json=request)).json() == accepted.json()
        assert accepted.status_code == 202, accepted.text
        process()
        view = (await client.get(path)).json()
        assert view["structured_output"] == json.loads(view["content"]) == good
        assert view["freshness"] == "current" and view["references"]
        exported = await exported_profile(client, "events")
        assert exported["response_schema"] == schema
        assert json.loads(exported["content"]) == good
        assert "structured_output" not in (await client.get(path + "?max_tokens=0")).json()
        unchanged = await client.post(path + "/refresh", json=request)
        assert unchanged.status_code == 200 and unchanged.json()["structured_output"] == good
        assert models.calls == 1
        generated = await client.post(base + "/profile/generate", json=request)
        assert generated.status_code == 200, generated.text
        assert generated.json()["structured_output"] == good
        assert generated.json()["generation_calls"] == 1
        assert "response_schema" not in (await client.get(base + "/profile")).json()

        models.output = {"items": [{"year": 1990}]}
        assert (await client.post(base + "/profile/generate", json=request)).status_code == 502
        failed = await client.post(path + "/refresh", json={"mode": "full"})
        assert failed.status_code == 202
        failed_operation = base + "/operations/" + failed.json()["operation_id"]
        calls_before_failure = models.calls
        for attempt in range(config.retry.max_attempts):
            with pytest.raises(InvalidProfileDocument, match=r"items\[0\].*topic"):
                process()
            previous = (await client.get(path)).json()
            assert previous["profile_revision"] == view["profile_revision"]
            assert previous["structured_output"] == good
            operation = (await client.get(failed_operation)).json()
            if attempt + 1 < config.retry.max_attempts:
                assert operation["status"] == "processing"
                assert "topic" in operation["stage_state"]["last_retry_error"]["error_detail"]
                assert operation["stage_state"]["retry_count"] == attempt + 1
                assert "error_detail" not in operation["stage_state"]
            else:
                assert operation["status"] == "partial"
                assert operation["stage_state"]["retry_count"] == attempt
                assert "topic" in operation["stage_state"]["error_detail"]
        assert models.calls == calls_before_failure + config.retry.max_attempts
        with psycopg.connect(dsn) as connection:
            attempts = connection.execute(
                "SELECT disposition,usage FROM attempts WHERE tenant_id=%s "
                "AND work_unit_id=(SELECT work_unit_id FROM work_units WHERE operation_id=%s) "
                "ORDER BY ordinal",
                (tenant, failed.json()["operation_id"]),
            ).fetchall()
        assert len(attempts) == config.retry.max_attempts
        assert {disposition for disposition, _ in attempts} == {"failed"}
        assert all(usage["output_tokens"] == 30 for _, usage in attempts)

        other = {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
        }
        change = await client.post(path + "/refresh", json={"response_schema": other})
        assert change.status_code == 202, change.text
        pending = (await client.get(path)).json()
        assert pending["response_schema"] == other and pending["freshness"] == "dirty"
        assert "structured_output" not in pending
        assert (await client.post(path + "/refresh", json={})).json() == change.json()
        cleared = await client.post(path + "/refresh", json={"response_schema": None})
        assert cleared.status_code == 202 and cleared.json() != change.json()
        assert "response_schema" not in (await client.get(path)).json()
        cancelled = await client.get(base + "/operations/" + change.json()["operation_id"])
        assert cancelled.json()["status"] == "cancelled"
        assert (await client.delete(path)).status_code == 204
        removed = await client.get(base + "/operations/" + failed.json()["operation_id"])
        assert removed.status_code == 200
        assert {
            "response_schema",
            "instruction",
            "error_detail",
            "last_retry_error",
            "retry_count",
        }.isdisjoint(removed.json()["stage_state"])


async def test_structured_profile_retry_recovers_and_stops_on_cancellation(core_database, tmp_path):
    from oam.models.runtime import ModelResult, Usage
    from oam.profiles.document import InvalidProfileDocument
    from oam.tokens import resolve_counter

    dsn, tenant, headers = core_database
    selected = tmp_path / "schema-retry.yaml"
    selected.write_text("profile: {refresh_after_consolidation: false}\n")
    config = load_config(selected).config
    queue = make_conninfo(dsn, options="-c role=oam_queue")
    content = make_conninfo(dsn, options="-c role=oam_content")
    app = create_api_only_app(selected)
    base = "/v1/users/alice"
    path = base + "/profiles/events"
    schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"topic": {"type": "string"}},
                    "required": ["topic"],
                },
            }
        },
        "required": ["items"],
    }
    good = {"items": [{"topic": "Birth"}]}
    request = {"instruction": "List events", "response_schema": schema}

    class Models:
        ingestion_counter = resolve_counter(config.tokenizer, {})
        output = good
        calls = 0

        def generate(self, role, *, user, system, **kwargs):
            self.calls += 1
            payload = json.loads(user)
            assert role == "profile" and "response_schema" in system
            assert payload["response_schema"] == schema
            return ModelResult(
                content=json.dumps(
                    {"content": self.output, "support_ids": [payload["exact_fields"][0]["id"]]}
                ),
                usage=Usage(input_tokens=100, output_tokens=30),
            )

    models = Models()

    def process():
        assert process_one(config, queue, content, models=models, worker_id="schema-retry")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "alice")
        app.state.runtime.models = models
        created = await client.post(base + "/profiles", json={"profile_id": "events", **request})
        assert created.status_code == 201, created.text
        data = await client.post(
            base + "/profile-data",
            json={
                "profile_data_id": "basic",
                "subtype": "basic-profile/v1",
                "content": {"date_of_birth": "1990-05-10"},
            },
            headers={"Idempotency-Key": "schema-retry-input"},
        )
        assert data.status_code == 202, data.text
        process()
        accepted = await client.post(path + "/refresh", json={})
        assert accepted.status_code == 202, accepted.text
        operation_path = base + "/operations/" + accepted.json()["operation_id"]

        models.output = {"items": [{}]}
        with pytest.raises(InvalidProfileDocument, match=r"items\[0\].*topic"):
            process()
        retrying = (await client.get(operation_path)).json()
        assert retrying["status"] == "processing"
        assert retrying["stage_state"]["retry_count"] == 1
        assert "items[0].topic" in retrying["stage_state"]["last_retry_error"]["error_detail"]
        assert (await client.get(path + "/policy")).json()["paused"] is False
        assert (await client.get(path)).json()["profile_revision"] is None
        with psycopg.connect(dsn) as connection:
            assert connection.execute(
                "SELECT status FROM work_units WHERE tenant_id=%s AND operation_id=%s",
                (tenant, accepted.json()["operation_id"]),
            ).fetchone() == ("queued",)

        models.output = good
        process()
        view = (await client.get(path)).json()
        assert view["structured_output"] == good
        finished = (await client.get(operation_path)).json()
        assert finished["status"] == "succeeded"
        assert finished["stage_state"]["retry_count"] == 1
        with psycopg.connect(dsn) as connection:
            attempts = connection.execute(
                "SELECT ordinal,disposition,usage FROM attempts WHERE tenant_id=%s "
                "AND work_unit_id=(SELECT work_unit_id FROM work_units WHERE operation_id=%s) "
                "ORDER BY ordinal",
                (tenant, accepted.json()["operation_id"]),
            ).fetchall()
        assert [(ordinal, disposition) for ordinal, disposition, _ in attempts] == [
            (1, "failed"),
            (2, "succeeded"),
        ]
        assert all(usage["output_tokens"] == 30 for _, _, usage in attempts)
        assert models.calls == 2

        models.output = {"items": [{}]}
        next_refresh = await client.post(path + "/refresh", json={"mode": "full"})
        assert next_refresh.status_code == 202, next_refresh.text
        with pytest.raises(InvalidProfileDocument, match=r"items\[0\].*topic"):
            process()
        next_operation = base + "/operations/" + next_refresh.json()["operation_id"]
        cancelled = await client.post(next_operation + "/cancel")
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        assert process_one(config, queue, content, models=models, worker_id="schema-retry") is False
        assert (await client.get(path)).json()["profile_revision"] == view["profile_revision"]


async def test_default_profile_schema_survives_scheduling_and_requires_fresh_admission(
    core_database, tmp_path
):
    dsn, _, headers = core_database
    selected = tmp_path / "schema.yaml"
    selected.write_text("profile: {min_refresh_interval_seconds: 0}\n")
    config = load_config(selected).config
    queue_dsn = make_conninfo(dsn, options="-c role=oam_queue")
    content_dsn = make_conninfo(dsn, options="-c role=oam_content")
    app = create_api_only_app(selected)
    base = "/v1/users/alice"
    schema = {"type": "object", "required": ["year"], "properties": {"year": {"type": "integer"}}}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "alice")
        refresh = base + "/profile/refresh"
        invalid = await client.post(refresh, json={"response_schema": schema})
        assert invalid.status_code == 422
        data = await client.post(
            base + "/profile-data",
            json={
                "profile_data_id": "basic",
                "subtype": "basic-profile/v1",
                "content": {"date_of_birth": "1990-05-10"},
            },
            headers={"Idempotency-Key": "default-input"},
        )
        assert data.status_code == 202
        assert process_one(config, queue_dsn, content_dsn, models=object(), worker_id="prepare")
        active = await client.post(
            refresh, json={"instruction": "Birth year", "response_schema": schema}
        )
        assert active.status_code == 202, active.text
        operation = base + "/operations/" + active.json()["operation_id"]
        assert (await client.post(operation + "/cancel")).status_code == 200
        retry = await client.post(operation + "/retry", headers={"Idempotency-Key": "reply"})
        assert retry.status_code == 409, retry.text
        assert retry.json()["detail"]["code"] == "RetryRequiresPlanning"
        with ConnectionPool(queue_dsn) as queue, ConnectionPool(content_dsn) as content:
            assert run_profile_schedule_tick(config, queue, content) == 1
        automatic = (await client.get(base + "/profile")).json()["refresh_operation"]
        queued = await client.get(base + "/operations/" + automatic["operation_id"])
        assert queued.json()["stage_state"]["response_schema"] == schema
        reset = await client.post(refresh, json={"reset_instruction": True})
        assert reset.status_code == 202, reset.text
        assert process_one(config, queue_dsn, content_dsn, models=object(), worker_id="reset")
        current = (await client.get(base + "/profile")).json()
        assert current["instruction"] is None and "response_schema" not in current
        assert "1990-05-10" in current["content"]


async def test_structured_refresh_replaces_different_schema_while_waiting_for_inputs(
    core_database, tmp_path
):
    _, _, headers = core_database
    selected = tmp_path / "schema.yaml"
    selected.write_text("profile: {refresh_after_consolidation: false}\n")
    app = create_api_only_app(selected)
    base = "/v1/users/alice"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "alice")
        data = await client.post(
            base + "/profile-data",
            json={
                "profile_data_id": "basic",
                "subtype": "basic-profile/v1",
                "content": {"date_of_birth": "1990-05-10"},
            },
            headers={"Idempotency-Key": "dep-input"},
        )
        assert data.status_code == 202

        async def submit(value):
            schema = {"type": "object", "properties": {"flag": {"const": value}}}
            response = await client.post(
                base + "/profile/refresh", json={"instruction": "Flag", "response_schema": schema}
            )
            assert response.status_code == 202, response.text
            return response.json()["operation_id"]

        first = await submit(True)
        second = await submit(1)
        assert (await client.get(base + "/operations/" + first)).json()["status"] == "cancelled"
        assert second != first and await submit(1) == second


async def test_append_only_cancellation_cannot_read_profile_inputs(core_database, tmp_path):
    dsn, tenant, headers = core_database
    selected = tmp_path / "schema.yaml"
    selected.write_text("profile: {refresh_after_consolidation: false}\n")
    app = create_api_only_app(selected)
    base = "/v1/users/alice"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "alice")
        response = await client.post(
            base + "/profile/refresh",
            json={
                "instruction": "Private instruction",
                "response_schema": {"type": "object", "description": "Private schema"},
            },
        )
        assert response.status_code == 202
        operation = base + "/operations/" + response.json()["operation_id"]
        with psycopg.connect(dsn) as connection:
            connection.execute(
                "UPDATE grants SET capabilities=ARRAY['memory:append'] "
                "WHERE tenant_id=%s AND user_id='alice'",
                (tenant,),
            )
        assert (await client.get(operation)).status_code == 404
        receipt = await client.post(operation + "/cancel")
        assert receipt.status_code == 200 and receipt.json()["status"] == "cancelled"
        assert "Private" not in receipt.text


async def test_profile_policy_saves_generation_settings_without_refresh(core_database, tmp_path):
    from oam.models.runtime import ModelResult, Usage
    from oam.tokens import resolve_counter

    dsn, _, headers = core_database
    selected = tmp_path / "policy.yaml"
    selected.write_text("profile: {refresh_after_consolidation: false}\n")
    config = load_config(selected).config
    app = create_api_only_app(selected)
    path = "/profiles/user/policy"
    schedule = {"refresh_after_consolidation": True, "min_refresh_interval_seconds": 43200}
    schema = {"type": "object", "required": ["year"]}
    generation = {"instruction": "Return birth year", "response_schema": schema}

    class Models:
        ingestion_counter = resolve_counter(config.tokenizer, {})

        def generate(self, role, *, user, system, **kwargs):
            payload = json.loads(user)
            assert payload["instruction"] == generation["instruction"]
            assert payload["response_schema"] == schema
            support = payload["exact_fields"][0]
            assert support["value"] == "1990-05-10"
            return ModelResult(
                content=json.dumps({"content": {"year": 1990}, "support_ids": [support["id"]]}),
                usage=Usage(input_tokens=100, output_tokens=30),
            )

    queue = make_conninfo(dsn, options="-c role=oam_queue")
    content = make_conninfo(dsn, options="-c role=oam_content")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "alice")
        client.base_url = "http://test/v1/users/alice/"
        assert (await client.post("/profiles", json={"profile_id": "work"})).status_code == 201
        assert (await client.patch(path, json={"response_schema": schema})).status_code == 422
        saved = await client.patch(path, json={**schedule, **generation})
        assert saved.status_code == 200, saved.text
        assert saved.json()["overrides"] == schedule
        assert (await client.get(path)).json() == saved.json()
        sibling = (await client.get("/profiles/work/policy")).json()
        assert sibling["instruction"] is None and sibling["response_schema"] is None
        assert not sibling["policy"]["refresh_after_consolidation"]
        assert "instruction" not in (await client.get("/profile/policy")).json()
        with ConnectionPool(queue) as jobs, ConnectionPool(content) as sources:
            assert run_profile_schedule_tick(config, jobs, sources) == 0
        assert "refresh_operation" not in (await client.get("/profile")).json()
        data = await client.post(
            "/profile-data",
            json={
                "profile_data_id": "basic",
                "subtype": "basic-profile/v1",
                "content": {"date_of_birth": "1990-05-10"},
            },
            headers={"Idempotency-Key": "basic"},
        )
        assert data.status_code == 202, data.text
        assert process_one(config, queue, content, models=object(), worker_id="input")
        assert (await client.patch(path, json=schedule)).status_code == 200
        with ConnectionPool(queue) as jobs, ConnectionPool(content) as sources:
            assert run_profile_schedule_tick(config, jobs, sources) == 1
        assert (await client.patch(path, json=generation)).status_code == 200
        pending = await client.patch(path, json={"instruction": "Other format"})
        assert pending.status_code == 409
        assert pending.json()["detail"]["code"] == "ProfileRefreshInProgress"
        assert process_one(config, queue, content, models=Models(), worker_id="scheduled")
        original = (await client.get("/profile")).json()
        assert original["structured_output"] == {"year": 1990}
        assert original["freshness"] == "current"
        clock = (await client.get(path)).json()["last_success_at"]
        assert clock is not None
        changed = await client.patch(path, json={"instruction": "Extract the year"})
        assert changed.json()["response_schema"] == schema
        assert changed.json()["last_success_at"] == clock
        assert changed.json()["overrides"] == schedule
        current = (await client.get("/profile")).json()
        assert current["freshness"] == "dirty"
        assert current["profile_revision"] == original["profile_revision"]
        assert current["refresh_operation"] == original["refresh_operation"]
        with ConnectionPool(queue) as jobs, ConnectionPool(content) as sources:
            assert run_profile_schedule_tick(config, jobs, sources) == 0
        cleared = await client.patch(path, json={"response_schema": None})
        assert cleared.json()["response_schema"] is None
        assert cleared.json()["instruction"] == "Extract the year"
        assert (await client.patch(path, json={"response_schema": schema})).status_code == 200
        reset = await client.patch(path, json={"instruction": None})
        assert reset.json()["response_schema"] is None and reset.json()["instruction"] is None


async def test_saved_settings_wait_for_evidence_after_empty_publication(core_database, tmp_path):
    dsn, _, headers = core_database
    selected = tmp_path / "policy.yaml"
    selected.write_text(
        "profile: {refresh_after_consolidation: true, min_refresh_interval_seconds: 0}\n"
    )
    config = load_config(selected).config
    app = create_api_only_app(selected)
    queue = make_conninfo(dsn, options="-c role=oam_queue")
    content = make_conninfo(dsn, options="-c role=oam_content")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        await use_created_user_key(client, "alice")
        client.base_url = "http://test/v1/users/alice/"
        assert (await client.post("profile/refresh", json={})).status_code == 202
        assert process_one(config, queue, content, models=object(), worker_id="empty")
        original = (await client.get("profile")).json()
        assert original["freshness"] == "current" and not original["references"]
        settings = {"instruction": "List events", "response_schema": {"type": "object"}}
        assert (await client.patch("profiles/user/policy", json=settings)).status_code == 200
        assert (await client.get("profile")).json()["freshness"] == "dirty"
        with ConnectionPool(queue) as jobs, ConnectionPool(content) as sources:
            assert run_profile_schedule_tick(config, jobs, sources) == 0
        current = (await client.get("profile")).json()
        assert current["refresh_operation"] == original["refresh_operation"]
