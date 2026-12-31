import json
from pathlib import Path

import httpx
import pytest

from oam.api.app import create_app

ROOT = Path(__file__).parents[2]


async def test_profile_history_routes_select_one_profile_and_bound_the_page():
    class Runtime:
        def get_profile_history(self, actor, user_id, profile_id, *, after, limit):
            assert user_id == "alice"
            return {
                "items": [
                    {
                        "profile_revision": 1,
                        "previous_content": f"Previous {profile_id}",
                        "updated_at": None,
                        "changed_at": None,
                        "instruction": None,
                        "references": [],
                        "omitted": [],
                    }
                ],
                "next_after": None,
                "policy_epoch": 1,
            }

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test/v1/users/alice/",
        headers={"Authorization": "Bearer synthetic"},
    ) as client:
        for path, name in [("profile/history", "user"), ("profiles/work/history", "work")]:
            response = await client.get(path)
            assert response.status_code == 200
            assert response.json()["items"][0]["previous_content"] == f"Previous {name}"
            for invalid in ({"limit": 0}, {"limit": 51}, {"after": 0}, {"after": 2**31}):
                assert (await client.get(path, params=invalid)).status_code == 422


@pytest.mark.parametrize(
    "kind,status,code",
    [
        ("unavailable", 502, "ProfileGenerationUnavailable"),
        ("deadline", 504, "ProfileGenerationDeadlineExceeded"),
        ("changed", 409, "ProfileGenerationChanged"),
    ],
)
async def test_transient_generation_failures_have_specific_http_codes(kind, status, code):
    from oam.profiles.generation import (
        ProfileGenerationChanged,
        ProfileGenerationDeadlineExceeded,
        ProfileGenerationUnavailable,
    )

    errors = {
        "unavailable": ProfileGenerationUnavailable,
        "deadline": ProfileGenerationDeadlineExceeded,
        "changed": ProfileGenerationChanged,
    }

    class Runtime:
        def generate_profile(self, *args, **kwargs):
            raise errors[kind]("Synthetic failure")

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
        headers={"Authorization": "Bearer synthetic"},
    ) as client:
        response = await client.post(
            "/v1/users/alice/profile/generate", json={"instruction": "Work profile"}
        )
    assert response.status_code == status
    assert response.json()["detail"]["code"] == code


async def test_transient_profile_and_policy_routes_do_not_call_refresh() -> None:
    class Runtime:
        def generate_profile(self, actor, user_id, instruction, *, response_schema=None):
            return {"content": "Work [1]", "references": [{"support_id": "fact-work"}]}

        def get_profile_policy(self, actor, user_id):
            return {"policy": {"refresh_cron": None}, "paused": False}

        def patch_profile_policy(self, actor, user_id, patch, profile_id=None):
            return {"overrides": patch}

        def refresh_profile(self, *args):
            raise AssertionError("transient generation must not refresh the personal Profile")

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer synthetic"},
    ) as client:
        generated = await client.post(
            "/v1/users/alice/profile/generate", json={"instruction": "Work profile"}
        )
        assert generated.status_code == 200
        assert generated.json()["references"] == [{"support_id": "fact-work"}]
        assert generated.headers["cache-control"] == "no-store"
        assert (
            await client.post("/v1/users/alice/profile/generate", json={"instruction": " "})
        ).status_code == 422
        assert (await client.get("/v1/users/alice/profile/policy")).status_code == 200
        patched = await client.patch(
            "/v1/users/alice/profile/policy", json={"refresh_cron": "0 3 * * *"}
        )
        assert patched.status_code == 200
        assert patched.json()["overrides"] == {"refresh_cron": "0 3 * * *"}
        assert "patch" in app.openapi()["paths"]["/v1/users/{user_id}/profile/policy"]


async def test_profile_read_and_refresh_http_status_contract() -> None:
    calls = []

    class Runtime:
        def get_profile(self, actor, user_id, max_tokens):
            return {"content": None, "freshness": "missing", "generation_calls": 0}

        def refresh_profile(self, actor, user_id, instruction, reset_instruction, mode):
            calls.append(mode)
            return {"status": "accepted", "operation_id": "op_profile"}

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer synthetic"},
    ) as client:
        read = await client.get("/v1/users/alice/profile")
        accepted = await client.post("/v1/users/alice/profile/refresh", json={"mode": "full"})
        incremental = await client.post("/v1/users/alice/profile/refresh", json={})
        invalid = await client.post("/v1/users/alice/profile/refresh", json={"mode": "auto"})

    assert read.status_code == 200
    assert read.json()["freshness"] == "missing"
    assert accepted.status_code == 202
    assert accepted.json() == {"status": "accepted", "operation_id": "op_profile"}
    assert incremental.status_code == 202
    assert invalid.status_code == 422
    assert calls == ["full", "incremental"]


async def test_unchanged_profile_refresh_returns_200_without_operation() -> None:
    class Runtime:
        def refresh_profile(self, actor, user_id, instruction, reset_instruction, mode):
            return {
                "status": "unchanged",
                "profile_revision": 3,
                "generation_calls": 0,
                "content": "## Main content\n\nReady\n\n## References\n\n1. Chat",
            }

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer synthetic"},
    ) as client:
        response = await client.post("/v1/users/alice/profile/refresh", json={})

    assert response.status_code == 200
    assert response.json()["generation_calls"] == 0


async def test_profile_response_budget_is_independent_of_recall(tmp_path: Path) -> None:
    calls = []

    class Runtime:
        def get_profile(self, actor, user_id, max_tokens):
            calls.append(max_tokens)
            return {"content": "Ready", "freshness": "current", "generation_calls": 0}

    config = tmp_path / "oam.yaml"
    config.write_text(
        "search:\n  normal:\n    context_max_tokens: 1\nprofile:\n  max_response_tokens: 7\n"
    )
    app = create_app(config, runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer synthetic"},
    ) as client:
        default = await client.get("/v1/users/alice/profile")
        accepted = await client.get("/v1/users/alice/profile?max_tokens=7")
        rejected = await client.get("/v1/users/alice/profile?max_tokens=8")

    assert default.status_code == accepted.status_code == 200
    assert rejected.status_code == 422
    assert calls == [7, 7]


async def test_profile_data_and_document_resources_have_separate_admission() -> None:
    accepted = []

    class Runtime:
        def authenticate(self, actor):
            pass

        def retain_profile_data(self, actor, user_id, body, idempotency_key, *, expected_version):
            accepted.append(("profile", user_id, body.profile_data_id, expected_version))
            return {"operation_id": "op_profile", "revision": 1}

        def retain(self, actor, body, idempotency_key, **upload):
            accepted.append(("evidence", body.user_id, body.document_id, None))
            return {"operation_id": "op_evidence", "revision": 1}

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer synthetic", "Idempotency-Key": "resource-1"},
    ) as client:
        profile = await client.post(
            "/v1/users/alice/profile-data",
            json={
                "profile_data_id": "basic",
                "subtype": "basic-profile/v1",
                "content": {"date_of_birth": "1990-05-10"},
            },
        )
        assert profile.status_code == 202, profile.text
        evidence = await client.post(
            "/v1/users/alice/resources",
            json={
                "input_type": "document",
                "document_id": "report",
                "update_mode": "replace",
                "text": "A report.",
            },
        )
        old_resource = await client.post(
            "/v1/users/alice/resources",
            json={
                "resource_id": "basic",
                "resource_type": "profile",
                "subtype": "basic-profile/v1",
                "content": {"date_of_birth": "1990-05-10"},
            },
        )
        old_evidence = await client.post(
            "/v1/retain",
            json={
                "user_id": "alice",
                "input_type": "document",
                "document_id": "legacy",
                "update_mode": "replace",
                "text": "old",
            },
        )
        evidence_with_revision = await client.post(
            "/v1/users/alice/resources",
            data={
                "metadata": json.dumps(
                    {
                        "input_type": "document",
                        "document_id": "report-file",
                        "update_mode": "replace",
                    }
                )
            },
            files={"original": ("report.txt", b"A report.", "text/plain")},
            headers={"If-Match": "1"},
        )
        metadata_as_file = await client.post(
            "/v1/users/alice/resources",
            files={"metadata": ("metadata.json", b"{}", "application/json")},
        )

    assert profile.status_code == 202
    assert evidence.status_code == 202
    assert old_resource.status_code == 422
    assert old_evidence.status_code == 422
    assert evidence_with_revision.status_code == 422
    assert metadata_as_file.status_code == 422
    assert metadata_as_file.json()["detail"]["code"] == "InvalidResourceRequest"
    assert accepted == [
        ("profile", "alice", "basic", None),
        ("evidence", "alice", "report", None),
    ]


@pytest.mark.parametrize("field", [r'"description":"\ud800"', '"minimum":1e999'])
async def test_unencodable_schema_values_return_client_error_without_echoing_input(field):
    app = create_app(ROOT / "configs/oam.yaml", runtime=object())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
        headers={"Authorization": "Bearer synthetic"},
    ) as client:
        body = '{"instruction":"List","response_schema":{"type":"object",' + field + "}}"
        response = await client.post(
            "/v1/users/alice/profile/generate",
            content=body,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422
        assert "response_schema" in response.text


async def test_only_individual_profile_policy_accepts_generation_settings():
    class Runtime:
        def patch_profile_policy(self, actor, user_id, patch, profile_id=None):
            return {"profile_id": profile_id, **patch}

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test/v1/users/alice/",
        headers={"Authorization": "Bearer synthetic"},
    ) as client:
        path = "profiles/user/policy"
        body = {"instruction": "  Return birth year  ", "response_schema": {"type": "object"}}
        result = await client.patch(path, json=body)
        assert result.status_code == 200, result.text
        assert result.json() == {**body, "profile_id": "user", "instruction": "Return birth year"}
        assert (await client.patch("profile/policy", json=body)).status_code == 422
        for invalid in (
            {"instruction": "  "},
            {"instruction": "a\x00b"},
            {"response_schema": {"type": "array"}},
            {"response_schema": {"type": "object", "$ref": "remote"}},
        ):
            assert (await client.patch(path, json=invalid)).status_code == 422


async def test_both_profile_refresh_modes_accept_public_packing_options(tmp_path):
    from datetime import UTC, datetime

    from oam.operations.repository import OperationRecord
    from oam.operations.state import OperationStatus

    config = tmp_path / "test.yaml"
    config.write_text(
        "profile: {evidence_packing: compact_refill}\nmodels:\n  embedding: null\n"
        "  reasoning_effort: {extraction: null, insights: null, abstract: null, profile: null}\n"
    )
    calls = []
    settings = {"evidence_packing": "compact_refill", "max_input_tokens": 2048}

    class Runtime:
        def refresh_profile(self, *args, **options):
            calls.append(options)
            return {"status": "accepted", "operation_id": "op"}

        def get(self, *args):
            return OperationRecord(
                "op",
                "refresh_profile",
                OperationStatus.RUNNING,
                None,
                True,
                0,
                None,
                None,
                None,
                datetime.now(UTC),
                datetime.now(UTC),
                {"profile_settings": settings},
            )

    app = create_app(config, runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test/v1/",
        headers={"Authorization": "Bearer synthetic"},
    ) as client:
        path = "users/alice/profile/refresh"
        for name, route in (("compact", path), ("standard", "users/alice/profiles/user/refresh")):
            for mode in ("incremental", "full"):
                result = await client.post(route, json={"mode": mode, "evidence_packing": name})
                assert result.status_code == 202, result.text
                assert calls[-1] == {"evidence_packing": name}
        for data in [
            {"mode": "full", "evidence_packing": "compact_refill"},
            {"mode": "incremental", "evidence_packing": "compact_refill"},
            {"mode": "incremental", "instruction": "Work", "evidence_packing": "compact"},
            {"mode": "full", "instruction": "Work", "evidence_packing": "compact"},
        ]:
            rejected = await client.post(path, json=data)
            assert rejected.status_code == 422 and "compact_refill" not in rejected.text
        assert len(calls) == 4
        assert "compact_refill" not in json.dumps(app.openapi())
        caps = await client.get("capabilities")
        assert caps.status_code == 200 and "compact_refill" not in caps.text
        operation = await client.get("users/alice/operations/op")
        assert operation.status_code == 200 and "compact_refill" not in operation.text
        assert operation.json()["stage_state"]["profile_settings"] == {"max_input_tokens": 2048}
        assert settings["evidence_packing"] == "compact_refill"
