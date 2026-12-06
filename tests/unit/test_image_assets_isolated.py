from io import BytesIO

from PIL import Image
from test_image_assets import limits

from oam.resources import assets_isolated


def test_isolated_tiff_keeps_two_distinct_assets():
    stream = BytesIO()
    Image.new("RGB", (8, 8), "red").save(
        stream, format="TIFF", save_all=True, append_images=[Image.new("RGB", (8, 8), "blue")]
    )
    units = assets_isolated.parse_assets(stream.getvalue(), "scan.tiff", "image/tiff", limits())
    assert [u.locator for u in units] == ["page:0001", "page:0002"]
    assert units[0].png != units[1].png


def test_isolated_docx_text_unit():
    from zipfile import ZipFile

    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:p><w:r><w:t>hello original</w:t></w:r></w:p></w:document>",
        )
    units = assets_isolated.parse_assets(
        stream.getvalue(),
        "a.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        limits(),
    )
    assert units[0].text == "hello original"
    assert units[0].png is None
