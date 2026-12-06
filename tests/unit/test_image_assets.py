from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from oam.config import load_config
from oam.resources import image_assets
from oam.resources.types import ResourceLimitError, ResourceParseError


def limits(**changes):
    return load_config(Path("configs/oam.yaml")).config.resource.model_copy(update=changes)


def test_tiff_pages_are_physical_and_resolution_is_identical():
    output = BytesIO()
    Image.new("RGB", (12, 8), "red").save(
        output, format="TIFF", save_all=True, append_images=[Image.new("RGB", (12, 8), "blue")]
    )
    assets = list(image_assets.iter_image_assets(output.getvalue(), "image/tiff", limits()))
    assert [a.locator for a in assets] == ["page:0001", "page:0002"]
    assert assets[1].location["page"] == 2
    assert Image.open(BytesIO(assets[1].png)).getpixel((0, 0)) == (0, 0, 255)


def test_svg_external_access_rejected_and_simple_svg_renders():
    for reference in ["file:///etc/passwd", "https://example.com/x.png"]:
        with pytest.raises(ResourceParseError):
            list(
                image_assets.iter_image_assets(
                    (
                        f'<svg xmlns="http://www.w3.org/2000/svg"><image href="{reference}"/></svg>'
                    ).encode(),
                    "image/svg+xml",
                    limits(),
                )
            )
    assets = list(
        image_assets.iter_image_assets(
            b'<svg xmlns="http://www.w3.org/2000/svg" width="20" height="10">'
            b'<rect width="20" height="10" fill="red"/></svg>',
            "image/svg+xml",
            limits(),
        )
    )
    assert Image.open(BytesIO(assets[0].png)).size == (20, 10)


def test_pixel_limit_before_decode():
    output = BytesIO()
    Image.new("RGB", (20, 20)).save(output, format="PNG")
    with pytest.raises(ResourceLimitError):
        list(
            image_assets.iter_image_assets(
                output.getvalue(), "image/png", limits(max_input_pixels_per_image=100)
            )
        )


@pytest.mark.parametrize(
    "format,media_type",
    [
        ("PNG", "image/png"),
        ("JPEG", "image/jpeg"),
        ("GIF", "image/gif"),
        ("BMP", "image/bmp"),
        ("WEBP", "image/webp"),
        ("ICO", "image/x-icon"),
        ("ICNS", "image/icns"),
        ("SGI", "image/sgi"),
        ("JPEG2000", "image/jp2"),
        ("DIB", "image/bmp"),
    ],
)
def test_formats_render_png(format, media_type):
    output = BytesIO()
    Image.new("RGB", (32, 32), "red").save(output, format=format)
    (asset,) = image_assets.iter_image_assets(output.getvalue(), media_type, limits())
    assert Image.open(BytesIO(asset.png)).format == "PNG"
    assert asset.locator == "image:0001"


def test_gif_uses_first_frame():
    output = BytesIO()
    Image.new("RGB", (12, 8), "red").save(
        output, format="GIF", save_all=True, append_images=[Image.new("RGB", (12, 8), "blue")]
    )
    (asset,) = image_assets.iter_image_assets(output.getvalue(), "image/gif", limits())
    assert Image.open(BytesIO(asset.png)).convert("RGB").getpixel((0, 0)) == (255, 0, 0)


@pytest.mark.parametrize("font", [b"", b'font-family="sans-serif"', b'font-family="monospace"'])
def test_svg_local_gradient_and_text_survive_visual_projection(font):
    doc = b"""<svg xmlns="http://www.w3.org/2000/svg" width="160" height="48">
    <defs><linearGradient id="g"><stop stop-color="red"/></linearGradient></defs>
    <rect x="0" y="0" width="8" height="48" fill="url(#g)"/>
    <text x="15" y="32" font-size="24" FONT>Hello</text></svg>""".replace(b"FONT", font)
    (asset,) = image_assets.iter_image_assets(doc, "image/svg+xml", limits())
    alpha = Image.open(BytesIO(asset.png)).convert("RGBA").getchannel("A")
    assert alpha.getpixel((2, 2)) > 0
    assert alpha.crop((14, 0, 160, 48)).getbbox() is not None
