import pytest

from oam.resources import originals


@pytest.mark.parametrize(
    "name,hint",
    [
        ("digest.ts", "video/mp2t"),
        ("digest.go", "application/octet-stream"),
        ("README.md", None),
        ("odd.unknown", "text/plain; charset=utf-8"),
    ],
)
def test_intake_canonicalizes_text_originals(name, hint):
    from oam.resources import formats

    assert (
        formats.upload_media_type(b"  schedule()\r\n", name, hint)
        is originals.ResourceMediaType.TEXT
    )


@pytest.mark.parametrize("content", [b"\0abc", b"\xff", b" \n\t", b"G" + b"\0" * 187 + b"G" * 188])
def test_binary_and_empty_source_rejected(content):
    from oam.resources import formats

    with pytest.raises(ValueError):
        formats.upload_media_type(content, "digest.ts", "text/plain")


def test_client_cloud_snapshot_preserves_source_but_rejects_auth_parameters():
    from oam.contracts.retain import RetainFileDocument

    source = {
        "provider": "feishu",
        "object_id": "wiki-id",
        "revision": "r7",
        "source_url": "https://example.feishu.cn/wiki/wiki-id",
        "fetched_at": "2026-12-06T10:00:00Z",
    }
    fields = {
        "document_id": "notes",
        "input_type": "document",
        "update_mode": "replace",
        "user_id": "owner",
    }
    parsed = RetainFileDocument.model_validate({**fields, "cloud_source": source})
    assert parsed.cloud_source.object_id == "wiki-id"
    with pytest.raises(ValueError):
        RetainFileDocument.model_validate(
            {
                **fields,
                "cloud_source": {
                    **source,
                    "source_url": source["source_url"] + "?access_token=private",
                },
            }
        )


def test_single_file_url_checks_actual_container_against_declared_format():
    from io import BytesIO
    from zipfile import ZipFile

    from oam.resources.structured_files import STRUCTURED_TYPES
    from oam.resources.url_fetch import ResourceURLRejected, _validate_content

    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("ppt/presentation.xml", "<presentation/>")
    pptx = buffer.getvalue()
    assert _validate_content(pptx, STRUCTURED_TYPES[".pptx"], 4096) == pptx
    with pytest.raises(ResourceURLRejected):
        _validate_content(pptx, STRUCTURED_TYPES[".xlsx"], 4096)
    assert _validate_content(b"const x = 2", "text/plain", 128) == b"const x = 2"
