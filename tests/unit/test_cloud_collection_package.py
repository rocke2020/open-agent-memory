import io
import json
import zipfile

import pytest

from oam.resources.collection_package import parse_cloud_package


def package(manifest):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("oam-collection.json", json.dumps(manifest))
        archive.writestr("files/1.md", "Owner evidence")
    return output.getvalue()


def test_cloud_package_requires_explicit_provenance_and_reports_denied():
    source = {
        "provider": "feishu",
        "source_url": "https://tenant.feishu.cn/docx/object",
        "object_id": "object",
        "fetched_at": "2026-12-06T08:00:00Z",
    }
    manifest = {
        "version": 1,
        "children": [
            {"key": "object", "file": "files/1.md", "cloud_source": source, "outcome": "pending"}
        ],
    }
    children = parse_cloud_package(package(manifest))
    assert children[0]["content"] == b"Owner evidence"
    assert children[0]["cloud_source"]["object_id"] == "object"
    manifest["children"][0]["cloud_source"]["source_url"] = (
        "https://user:secret@tenant.feishu.cn/docx/object"
    )
    with pytest.raises(ValueError):
        parse_cloud_package(package(manifest))


@pytest.mark.parametrize(
    "change", ["unknown_field", "missing_original", "duplicate_key", "wrong_identity"]
)
def test_cloud_package_rejects_malformed_manifest(change):
    source = {
        "provider": "feishu",
        "source_url": "https://tenant.feishu.cn/docx/object",
        "object_id": "object",
        "fetched_at": "2026-12-06T08:00:00Z",
    }
    child = {"key": "object", "file": "files/1.md", "cloud_source": source}
    manifest = {"version": 1, "children": [child]}
    if change == "unknown_field":
        child["token"] = "never accepted"
    elif change == "missing_original":
        child["file"] = "files/missing.md"
    elif change == "duplicate_key":
        manifest["children"].append(child.copy())
    else:
        child["key"] = "different-object"
    with pytest.raises(ValueError):
        parse_cloud_package(package(manifest))
