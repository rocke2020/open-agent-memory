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


def test_markdown_admission_accepts_only_referenced_bounded_raster_files():
    from io import BytesIO

    from PIL import Image

    from oam.config import load_config
    from oam.resources.markdown_images import validate_images

    limits = load_config("configs/oam.yaml").config.resource
    output = BytesIO()
    Image.new("RGB", (3, 4)).save(output, format="PNG")
    png = output.getvalue()
    text = (
        b'![photo](<./a/b c.png> "caption")\n'
        b"![bad](%2e%2e/x.png) ![abs](/y.png) ![remote](https://example.org/z.png)\n"
        b"```\n![code](q.png)\n```\n`![code](r.png)`\n![fake](fake.jpg)\n"
        b"![unsafe](unsafe.svg) ![other](c/b%20c.png)"
    )
    valid = ("a/b c.png", png)
    assert validate_images(text, [valid], limits)[0].content == png
    for path in [
        "../x.png",
        "x.png",
        "y.png",
        "z.png",
        "q.png",
        "r.png",
        "b c.png",
        "fake.jpg",
        "unsafe.svg",
        "unused.png",
    ]:
        with pytest.raises(ValueError):
            validate_images(text, [(path, png)], limits)
    with pytest.raises(ValueError):
        validate_images(text, [valid, valid], limits)
    for bound in [
        {"max_bytes": len(text) + len(png) - 1},
        {"max_input_pixels_per_image": 11},
        {"max_total_pixels": 23},
        {"max_images": 1},
    ]:
        with pytest.raises(ValueError):
            validate_images(text, [valid, ("c/b c.png", png)], limits.model_copy(update=bound))


@pytest.mark.parametrize("format_name,suffix", [("JPEG", "jpg"), ("GIF", "gif")])
def test_markdown_images_must_decode_and_explicit_relative_paths_disambiguate(format_name, suffix):
    from io import BytesIO

    from PIL import Image

    from oam.config import load_config
    from oam.resources.markdown_images import validate_images

    limits = load_config("configs/oam.yaml").config.resource
    output = BytesIO()
    Image.new("RGB", (64, 64), "red").save(output, format=format_name)
    data = output.getvalue()
    name = f"cover.{suffix}"
    text = f"![a]({name}) ![b](pics/{name})".encode()
    with pytest.raises(ValueError):
        validate_images(text, [(f"pics/{name}", data[:-24])], limits)
    with pytest.raises(ValueError):
        validate_images(text, [(name, data)], limits)
    images = validate_images(text, [("./" + name, data), ("pics/" + name, data)], limits)
    assert {image.path for image in images} == {name, "pics/" + name}
