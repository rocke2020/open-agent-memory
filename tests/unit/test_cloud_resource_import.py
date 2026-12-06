import importlib.util
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path("integrations/resource-import").resolve()))

spec = importlib.util.spec_from_file_location(
    "cloud_import", Path("integrations/resource-import/cloud_import.py")
)
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)


def test_feishu_wiki_resolves_actual_docx_and_denied_business_payload():
    paths = []

    def handler(request):
        paths.append(request.url.path)
        assert request.headers["Authorization"] == "Bearer local-user-token"
        if "get_node" in request.url.path:
            return httpx.Response(
                200, json={"code": 0, "data": {"node": {"obj_token": "actual", "obj_type": "docx"}}}
            )
        return httpx.Response(200, json={"code": 0, "data": {"content": "expected evidence"}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        snapshot = module.fetch_feishu(
            "https://tenant.feishu.cn/wiki/node", "local-user-token", client=client
        )
    assert snapshot.content == b"expected evidence"
    assert snapshot.cloud_source["object_id"] == "actual"
    assert paths[-1].endswith("/actual/raw_content")
    with (
        httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200, json={"code": 999, "data": {"content": "not allowed"}}
                )
            )
        ) as client,
        pytest.raises(module.ImportFailure),
    ):
        module.fetch_feishu("https://tenant.feishu.cn/docx/id", "local-user-token", client=client)


def test_dingtalk_requires_complete_business_outcome():
    assert module.validate_dws_result({"ok": True, "complete": True, "status": "success"}) is None
    for value in [
        {"ok": True, "complete": False, "status": "running"},
        {"ok": False, "complete": True, "status": "success"},
    ]:
        with pytest.raises(module.ImportFailure):
            module.validate_dws_result(value)


def test_dws_acquires_actual_file_and_save_resume_preserves_snapshot(tmp_path):
    def connector(command, **options):
        from types import SimpleNamespace

        assert command[:3] == ["dws", "doc", "+export"]
        Path(options["cwd"], "snapshot.md").write_text("# evidence")
        return SimpleNamespace(
            returncode=0,
            stdout=b'{"ok":true,"complete":true,"status":"success","data":{"jobId":"j","localPath":"snapshot.md","sizeBytes":10}}',
        )

    snapshot = module.fetch_dingtalk("https://alidocs.dingtalk.com/i/nodes/document", run=connector)
    module.save_snapshot(snapshot, tmp_path / "saved")
    assert module.load_snapshot(tmp_path / "saved") == snapshot


@pytest.mark.parametrize("document_id", [None, "existing"])
def test_submission_retains_cloud_source_and_owner_token_separately(document_id):
    snapshot = module.Snapshot(
        b"body",
        "document.txt",
        "text/plain",
        {
            "provider": "feishu",
            "object_id": "o",
            "source_url": "https://tenant.feishu.cn/docx/o",
            "fetched_at": "2026-12-06T00:00:00+00:00",
        },
    )

    def handler(request):
        assert request.url.path == "/v1/users/u/resources"
        assert b'"user_id"' not in request.content
        assert request.headers["Authorization"] == "Bearer oam-owner"
        assert request.headers["Idempotency-Key"] == "stable-key"
        assert (b'"document_id": "existing"' in request.content) == (document_id is not None)
        assert b"cloud_source" in request.content
        assert b'"object_id": "o"' in request.content
        assert b"cloud-user-token" not in request.content
        return httpx.Response(202, json={"operation_id": "operation"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert (
            module.submit(
                snapshot,
                client=client,
                target="http://127.0.0.1:8080",
                oam_token="oam-owner",
                user_id="u",
                document_id=document_id,
                idempotency_key="stable-key",
            )["operation_id"]
            == "operation"
        )


def test_owner_exported_artifact_keeps_original_and_explicit_provenance(tmp_path):
    artifact = tmp_path / "sheet.xlsx"
    artifact.write_bytes(b"owner authorized original")
    snapshot = module.from_exported_file(
        artifact,
        provider="feishu",
        source_url="https://tenant.feishu.cn/sheets/object",
        object_id="object",
        fetched_at="2026-12-06T08:00:00+08:00",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    assert snapshot.content == artifact.read_bytes()
    assert snapshot.cloud_source["fetched_at"] == "2026-12-06T08:00:00+08:00"
    with pytest.raises(module.ImportFailure):
        module.from_exported_file(
            artifact,
            provider="feishu",
            source_url="https://tenant.feishu.cn/sheets/object",
            object_id="object",
            fetched_at="2026-12-06T08:00:00",
            media_type="application/octet-stream",
        )


def test_native_docx_blocks_keep_heading_and_native_block_id():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "items": [
                        {
                            "block_id": "heading-id",
                            "block_type": 3,
                            "heading1": {"elements": [{"text_run": {"content": "Native heading"}}]},
                        },
                        {
                            "block_id": "paragraph-id",
                            "block_type": 2,
                            "text": {"elements": [{"text_run": {"content": "Native evidence"}}]},
                        },
                    ],
                    "has_more": False,
                },
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        snapshot = module.fetch_feishu(
            "https://tenant.feishu.cn/docx/actual", "owner", client=client, native_blocks=True
        )
    assert b"# Native heading [block:heading-id]" in snapshot.content
    assert b"[block:paragraph-id]" in snapshot.content
    assert b"Native evidence" in snapshot.content


def test_sheets_preserves_sheet_id_and_cell_coordinates():
    def handler(request):
        if request.url.path.endswith("/sheets/query"):
            data = {
                "sheets": [
                    {
                        "sheet_id": "s1",
                        "title": "Budget",
                        "grid_properties": {"row_count": 2, "column_count": 2},
                    }
                ]
            }
        else:
            data = {
                "valueRange": {"range": "s1!A1:B2", "values": [["Item", "Cost"], ["Travel", 42]]}
            }
        return httpx.Response(200, json={"code": 0, "data": data})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        snapshot = module.fetch_feishu(
            "https://tenant.feishu.cn/sheets/book", "owner", client=client
        )
    assert b"sheet:s1" in snapshot.content
    assert b"A2" in snapshot.content and b"Travel" in snapshot.content
    assert b"B2" in snapshot.content and b"42" in snapshot.content


def test_bitable_keeps_native_record_identity():
    def handler(request):
        data = (
            {"items": [{"table_id": "table", "name": "Records"}], "has_more": False}
            if request.url.path.endswith("/tables")
            else {
                "items": [{"record_id": "record", "fields": {"Status": "Ready"}}],
                "has_more": False,
            }
        )
        return httpx.Response(200, json={"code": 0, "data": data})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        snapshot = module.fetch_feishu("https://tenant.feishu.cn/base/app", "owner", client=client)
    assert b"table:table record:record" in snapshot.content
    assert b"Status" in snapshot.content and b"Ready" in snapshot.content


def test_dws_rejects_reported_artifact_mismatch():
    from types import SimpleNamespace

    def connector(command, **options):
        Path(options["cwd"], "snapshot.md").write_bytes(b"actual")
        return SimpleNamespace(
            returncode=0,
            stdout=b'{"ok":true,"complete":true,"status":"success","data":{"localPath":"snapshot.md","sizeBytes":999}}',
        )

    with pytest.raises(module.ImportFailure):
        module.fetch_dingtalk("https://alidocs.dingtalk.com/i/nodes/id", run=connector)


def test_drive_collection_packages_stable_id_and_unsupported_outcome():
    import importlib
    import io
    import json
    from zipfile import ZipFile

    sys.path.insert(0, str(Path("integrations/resource-import").resolve()))
    collection = importlib.import_module("cloud_collection")

    def handler(request):
        if request.url.path.endswith("/drive/v1/files"):
            data = {
                "files": [
                    {"token": "real-id", "type": "docx", "name": "renamable title"},
                    {"token": "mind", "type": "mindnote"},
                ],
                "has_more": False,
            }
        else:
            data = {
                "items": [
                    {"block_id": "b", "text": {"elements": [{"text_run": {"content": "Evidence"}}]}}
                ],
                "has_more": False,
            }
        return httpx.Response(200, json={"code": 0, "data": data})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        snapshot = collection.fetch_collection(
            "https://tenant.feishu.cn/folder/root", "owner", client=client
        )
    with ZipFile(io.BytesIO(snapshot.content)) as archive:
        manifest = json.loads(archive.read("oam-collection.json"))
        assert manifest["children"][0]["key"] == "real-id"
        assert manifest["children"][0]["outcome"] == "pending"
        assert manifest["children"][1]["outcome"] == "unsupported"
        assert b"Evidence" in archive.read(manifest["children"][0]["file"])


def test_cloud_budget_aborts_byte_item_and_request_exhaustion():
    from cloud_budget import AcquisitionBudget, BudgetExceeded  # type: ignore[import-not-found]

    def handler(request):
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "items": [
                        {
                            "block_id": "b",
                            "text": {"elements": [{"text_run": {"content": "evidence"}}]},
                        }
                    ],
                    "has_more": False,
                },
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        for budget in [
            AcquisitionBudget(max_bytes=8),
            AcquisitionBudget(max_items=0),
            AcquisitionBudget(max_requests=0),
            AcquisitionBudget(seconds=0),
        ]:
            with pytest.raises(BudgetExceeded):
                module.fetch_feishu(
                    "https://tenant.feishu.cn/docx/id",
                    "owner",
                    client=client,
                    native_blocks=True,
                    budget=budget,
                )


def test_legacy_feishu_doc_export_checks_named_job_status_and_size():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(200, json={"code": 0, "data": {"ticket": "ticket"}})
        if request.url.path.endswith("/download"):
            return httpx.Response(200, content=b"exported")
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"result": {"job_status": 0, "file_token": "file", "file_size": 8}},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        snapshot = module.fetch_feishu("https://tenant.feishu.cn/doc/old", "owner", client=client)
    assert snapshot.content == b"exported"
    assert snapshot.filename.endswith(".docx")


def test_wiki_descendants_require_opt_in_and_preserve_root_and_child_ids():
    import io
    import json
    from zipfile import ZipFile

    import cloud_collection  # type: ignore[import-not-found]

    def handler(request):
        if request.url.path.endswith("/get_node"):
            data = {"node": {"space_id": "space", "obj_token": "root-object", "obj_type": "docx"}}
        elif request.url.path.endswith("/nodes"):
            data = {
                "items": [
                    {
                        "node_token": "child-node",
                        "obj_token": "child-object",
                        "obj_type": "docx",
                        "has_child": False,
                    }
                ],
                "has_more": False,
            }
        else:
            data = {
                "items": [
                    {"block_id": "b", "text": {"elements": [{"text_run": {"content": "text"}}]}}
                ],
                "has_more": False,
            }
        return httpx.Response(200, json={"code": 0, "data": data})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(module.ImportFailure):
            cloud_collection.fetch_collection(
                "https://tenant.feishu.cn/wiki/root", "owner", client=client
            )
        snapshot = cloud_collection.fetch_collection(
            "https://tenant.feishu.cn/wiki/root", "owner", client=client, include_descendants=True
        )
    with ZipFile(io.BytesIO(snapshot.content)) as archive:
        children = json.loads(archive.read("oam-collection.json"))["children"]
        assert [child["key"] for child in children] == ["root-object", "child-object"]
        assert all(child["outcome"] == "pending" for child in children)


def test_feishu_accepts_compressed_content_once():
    import gzip

    def handler(request):
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            content=gzip.compress(b'{"code":0,"data":{"content":"expected evidence"}}'),
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        snapshot = module.fetch_feishu("https://tenant.feishu.cn/docx/id", "user", client=client)
    assert snapshot.content == b"expected evidence"


def test_collection_submission_requires_an_operation_receipt():
    snapshot = module.Snapshot(
        b"package", "archive.zip", "application/vnd.oam.cloud-collection+zip", {}
    )
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(202, json={}))
        ) as client,
        pytest.raises(module.ImportFailure, match="receipt"),
    ):
        module.submit(
            snapshot,
            client=client,
            target="https://oam.example.org",
            oam_token="test",
            user_id="u",
            document_id="d",
            idempotency_key="k",
        )
