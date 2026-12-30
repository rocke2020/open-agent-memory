"""Public source controls use the same user-bound runtime as retain."""

import json
from pathlib import Path

import httpx
import pytest

from oam.api.app import create_app
from oam.db.sources import SourceVersionConflict

ROOT = Path(__file__).parents[2]


@pytest.mark.parametrize("identity", ["chat-1", "search"])
async def test_delete_source_returns_exclusion_and_cleanup_receipt(identity):
    class Runtime:
        def delete_source(self, actor, user_id, source_id, *, resource_only):
            assert (user_id, source_id, resource_only) == ("lin", identity, False)
            return {
                "source_id": source_id,
                "status": "excluded",
                "excluded_versions": [1, 2],
                "policy_epoch": 4,
                "cleanup_operation_id": "op_cleanup",
                "cleanup_status": "accepted",
            }

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.delete(
            f"/v1/users/lin/evidence/{identity}",
            headers={"Authorization": "Bearer synthetic"},
        )

    assert response.status_code == 202
    assert response.json()["status"] == "excluded"
    assert response.json()["cleanup_operation_id"] == "op_cleanup"


async def test_delete_memory_uses_typed_exact_id_route_and_receipt():
    class Runtime:
        def delete_memory(self, actor, user_id, memory_id):
            assert (user_id, memory_id) == ("lin", "mem_42")
            return {
                "target_kind": "memory",
                "memory_id": memory_id,
                "status": "excluded",
                "policy_epoch": 8,
                "operation_id": "op_remove_memory",
                "cleanup_status": "accepted",
            }

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.delete(
            "/v1/users/lin/memories/mem_42",
            headers={"Authorization": "Bearer synthetic"},
        )

    assert response.status_code == 202
    assert response.json() == {
        "target_kind": "memory",
        "memory_id": "mem_42",
        "status": "excluded",
        "policy_epoch": 8,
        "operation_id": "op_remove_memory",
        "cleanup_status": "accepted",
    }


async def test_delete_insight_uses_typed_exact_id_route_and_receipt():
    class Runtime:
        def delete_insight(self, actor, user_id, insight_id):
            assert (user_id, insight_id) == ("lin", "ins_7")
            return {
                "target_kind": "insight",
                "insight_id": insight_id,
                "status": "excluded",
                "policy_epoch": 9,
                "operation_id": "op_remove_insight",
                "cleanup_status": "accepted",
            }

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.delete(
            "/v1/users/lin/insights/ins_7",
            headers={"Authorization": "Bearer synthetic"},
        )

    assert response.status_code == 202
    assert response.json()["insight_id"] == "ins_7"


async def test_resource_revision_requires_expected_active_version():
    class Runtime:
        def authenticate(self, actor):
            return None

        def preflight_revision(self, actor, user_id, resource_id, expected_version, key):
            return None

        def revise_resource(self, actor, user_id, resource_id, body, key, expected_version):
            assert (user_id, resource_id, key, expected_version) == ("lin", "report", "r2", 1)
            assert body.text == "Updated report."
            return {"source_id": resource_id, "revision": 2, "operation_id": "op_r2"}

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        url = "/v1/users/lin/resources/report"
        body = {
            "user_id": "lin",
            "input_type": "document",
            "document_id": "report",
            "update_mode": "replace",
            "text": "Updated report.",
        }
        missing = await client.put(
            url, json=body, headers={"Authorization": "Bearer synthetic", "Idempotency-Key": "r2"}
        )
        result = await client.put(
            url,
            json=body,
            headers={
                "Authorization": "Bearer synthetic",
                "Idempotency-Key": "r2",
                "If-Match": "1",
            },
        )

    assert missing.status_code == 422
    assert result.status_code == 202
    assert result.json()["revision"] == 2


async def test_resource_revision_accepts_bounded_file_original():
    class Runtime:
        def authenticate(self, actor):
            return None

        def preflight_revision(self, actor, user_id, resource_id, expected_version, key):
            return None

        def revise_resource(
            self, actor, user_id, resource_id, body, key, expected_version, **upload
        ):
            assert (user_id, resource_id, expected_version) == ("lin", "scan", 1)
            assert upload["content"] == b"synthetic png"
            assert upload["media_type"] == "image/png"
            return {"source_id": resource_id, "revision": 2, "operation_id": "op_scan"}

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.put(
            "/v1/users/lin/resources/scan",
            headers={
                "Authorization": "Bearer synthetic",
                "Idempotency-Key": "scan-v2",
                "If-Match": "1",
            },
            data={
                "metadata": '{"user_id":"lin","input_type":"document",'
                '"document_id":"scan","update_mode":"replace"}'
            },
            files={"original": ("scan.png", b"synthetic png", "image/png")},
        )

    assert response.status_code == 202
    assert response.json()["revision"] == 2


async def test_stale_revision_rejects_before_upload_body_is_consumed():
    consumed = False

    class Runtime:
        def authenticate(self, actor):
            return None

        def preflight_revision(self, actor, user_id, resource_id, expected_version, key):
            raise SourceVersionConflict(resource_id)

        def revise_resource(self, *args, **kwargs):
            raise AssertionError("stale revision reached acceptance")

    async def body():
        nonlocal consumed
        consumed = True
        yield b"file bytes"

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.put(
            "/v1/users/lin/resources/scan",
            content=body(),
            headers={
                "Authorization": "Bearer synthetic",
                "Idempotency-Key": "stale",
                "If-Match": "1",
                "Content-Type": "application/octet-stream",
            },
        )

    assert response.status_code == 409
    assert not consumed


async def test_inspection_reads_current_resources_memories_and_original_bytes():
    class Runtime:
        def list_resources(self, actor, user_id, *, after, labels, query, file_type, status):
            assert (user_id, after, labels, query, file_type, status) == (
                "lin",
                None,
                [],
                "",
                None,
                None,
            )
            return {"items": [{"resource_id": "report", "active_version": 2}], "next_after": None}

        def get_resource(self, actor, user_id, resource_id, *, page=None, include_page_count=False):
            assert (user_id, resource_id) == ("lin", "report")
            return {
                "resource_id": "report",
                "active_version": 2,
                "abstract_status": "pending",
                "passages": [{"locator": {"page": 12}}] if page == 12 else [],
            }

        def get_resource_original(self, actor, user_id, resource_id):
            assert (user_id, resource_id) == ("lin", "report")
            return b"<script>alert(1)</script>", "text/html"

        def list_memories(self, actor, user_id, *, after, memory_type, limit, offset):
            assert (user_id, after) == ("lin", None)
            return {
                "items": [{"id": "fact_1", "kind": "fact", "citations": []}],
                "next_after": None,
            }

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        headers = {"Authorization": "Bearer synthetic"}
        resources = await client.get("/v1/users/lin/resources", headers=headers)
        detail = await client.get("/v1/users/lin/resources/report", headers=headers)
        page = await client.get("/v1/users/lin/resources/report?page=12", headers=headers)
        invalid_page = await client.get("/v1/users/lin/resources/report?page=0", headers=headers)
        original = await client.get("/v1/users/lin/resources/report/original", headers=headers)
        memories = await client.get("/v1/users/lin/memories", headers=headers)

    assert resources.json()["items"][0]["active_version"] == 2
    assert detail.json()["abstract_status"] == "pending"
    assert detail.json()["passages"] == []
    assert page.json()["passages"] == [{"locator": {"page": 12}}]
    assert invalid_page.status_code == 422
    assert original.content == b"<script>alert(1)</script>"
    assert original.headers["content-disposition"].startswith("attachment;")
    assert memories.json()["items"][0]["kind"] == "fact"


async def test_home_stats_requires_bearer_and_returns_scoped_counts():
    class Runtime:
        def memory_stats(self, actor, user_id, *, count_only=False):
            assert user_id == "lin"
            if count_only:
                return {"memory_count": 8, "resource_count": 2}
            return {
                "memory_categories": {"fact": 5, "preference": 2, "experience": 1},
                "link_types": {"semantic": 4, "temporal": 1, "entity": 3, "causal": 0},
                "resource_count": 2,
            }

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        headers = {"Authorization": "Bearer synthetic"}
        stats = await client.get("/v1/users/lin/memory-stats", headers=headers)
        fixture = ROOT / "conformance/fixtures/contracts/memory-count.json"
        request = json.loads(fixture.read_text(encoding="utf-8"))
        count = await client.request(
            request["method"], request["path"], params=request["query"], headers=headers
        )
        assert (await client.get("/v1/users/lin/memory-stats?count_only=true")).status_code == 401
        unauthenticated = await client.get("/v1/users/lin/memory-stats")

    assert stats.status_code == 200
    assert stats.json()["memory_categories"]["preference"] == 2
    assert count.json() == {"memory_count": 8, "resource_count": 2}
    assert unauthenticated.status_code == 401


@pytest.mark.parametrize("identity", ["chat-1", "search"])
async def test_memory_source_detail_uses_authorized_evidence_route(identity):
    class Runtime:
        def get_evidence(self, actor, user_id, source_id):
            assert (user_id, source_id) == ("lin", identity)
            return {
                "source_id": source_id,
                "active_version": 1,
                "original": {"messages": [{"content": "Supported source text"}]},
                "passages": [{"passage_id": "p1", "text": "Supported source text"}],
            }

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/v1/users/lin/evidence/{identity}", headers={"Authorization": "Bearer synthetic"}
        )

    assert response.status_code == 200
    assert response.json()["original"]["messages"][0]["content"] == "Supported source text"


async def test_memory_category_filter_is_validated_and_forwarded():
    class Runtime:
        def list_memories(self, actor, user_id, *, category, **kwargs):
            return {"items": [{"category": category}], "total": 1}

    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for category in ("fact", "preference", "experience"):
            response = await client.get(
                f"/v1/users/lin/memories?category={category}",
                headers={"Authorization": "Bearer synthetic"},
            )
            assert response.status_code == 200
            assert response.json()["items"][0]["category"] == category
        invalid = await client.get(
            "/v1/users/lin/memories?category=insight",
            headers={"Authorization": "Bearer synthetic"},
        )
        assert invalid.status_code == 422


async def test_memory_source_role_filter_is_validated_and_forwarded():
    class Runtime:
        def list_memories(self, actor, user_id, *, source_role, **kwargs):
            return {"items": [{"locator": {"role": source_role}}], "total": 1}

    fixture = ROOT / "conformance/fixtures/contracts/memory-list-by-role.json"
    request = json.loads(fixture.read_text(encoding="utf-8"))
    app = create_app(ROOT / "configs/oam.yaml", runtime=Runtime())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for query in (request["query"], {**request["query"], "source_role": "user"}):
            response = await client.request(
                request["method"],
                request["path"],
                params=query,
                headers={"Authorization": "Bearer synthetic"},
            )
            assert response.status_code == 200
            assert response.json()["items"][0]["locator"]["role"] == query["source_role"]
        invalid = await client.get(
            "/v1/users/lin/memories?source_role=insight",
            headers={"Authorization": "Bearer synthetic"},
        )
        assert invalid.status_code == 422
