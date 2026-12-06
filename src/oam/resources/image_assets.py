"""Bounded, deterministic PNG projections of retained image originals."""

from __future__ import annotations

import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from defusedxml import ElementTree as ET
from PIL import Image, ImageOps

from oam.config import ResourceConfig
from oam.resources.limits import downscaled_dimensions
from oam.resources.types import ResourceLimitError, ResourceParseError

IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".tiff": "image/tiff",
    ".tif": "image/tiff",
    ".ico": "image/x-icon",
    ".dib": "image/bmp",
    ".icns": "image/icns",
    ".sgi": "image/sgi",
    ".jp2": "image/jp2",
}
_FORMATS = {
    "image/png": {"PNG"},
    "image/jpeg": {"JPEG"},
    "image/gif": {"GIF"},
    "image/bmp": {"BMP", "DIB"},
    "image/webp": {"WEBP"},
    "image/tiff": {"TIFF"},
    "image/x-icon": {"ICO"},
    "image/vnd.microsoft.icon": {"ICO"},
    "image/icns": {"ICNS"},
    "image/sgi": {"SGI"},
    "image/jp2": {"JPEG2000"},
}


@dataclass(frozen=True)
class ImageAsset:
    png: bytes
    locator: str
    location: dict


def _svg(content: bytes, limits: ResourceConfig) -> bytes:
    import resvg_py

    text = content.decode("utf-8")
    root = ET.fromstring(text, forbid_dtd=True)
    if root.tag != "{http://www.w3.org/2000/svg}svg":
        raise ResourceParseError("SVG root namespace is required")
    for element in root.iter():
        name = element.tag.rsplit("}", 1)[-1]
        if name in {"image", "feImage", "foreignObject", "script"}:
            raise ResourceParseError("SVG embedded resources are disabled")
        values = list(element.attrib.values())
        if name == "style":
            values.append(element.text or "")
        for value in values:
            # Gradients, clipping paths and masks can refer to the same document.
            local = re.sub(r"""url\(\s*(['"]?)#[\w:.-]+\1\s*\)""", "", value, flags=re.I)
            if re.search(r"url\s*\(|@import|@font-face|\\", local, re.I):
                raise ResourceParseError("SVG external resources are disabled")
        for key, value in element.attrib.items():
            if (
                key.rsplit("}", 1)[-1] == "href" and not value.startswith("#")
            ) or key == "{http://www.w3.org/XML/1998/namespace}base":
                raise ResourceParseError("SVG external resources are disabled")
    # Set explicit bounded output size before allocating a raster.
    viewbox = root.get("viewBox", "").replace(",", " ").split()

    def dimension(name, fallback):
        value = root.get(name)
        if value is None:
            return float(fallback)
        if not re.fullmatch(r"\d+(?:\.\d+)?(?:px)?", value):
            raise ResourceParseError("SVG requires numeric pixel dimensions")
        return float(value.removesuffix("px"))

    width = dimension("width", viewbox[2] if len(viewbox) == 4 else 300)
    height = dimension("height", viewbox[3] if len(viewbox) == 4 else 150)
    if (
        width <= 0
        or height <= 0
        or width * height > min(limits.max_input_pixels_per_image, limits.max_total_pixels)
    ):
        raise ResourceLimitError("SVG original-image pixel limit exceeded")
    dimensions = downscaled_dimensions(
        max(1, int(width)), max(1, int(height)), limits.max_pixels_per_image
    )
    # resvg's default font families are absent from the slim Linux image.
    has_dejavu = Path("/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf").is_file()
    return resvg_py.svg_to_bytes(
        svg_string=ET.tostring(root, encoding="unicode"),
        width=dimensions[0],
        height=dimensions[1],
        font_family="serif" if has_dejavu else None,
        serif_family="DejaVu Serif" if has_dejavu else None,
        sans_serif_family="DejaVu Sans" if has_dejavu else None,
        monospace_family="DejaVu Sans Mono" if has_dejavu else None,
    )


def iter_image_assets(content: bytes, media_type: str, limits: ResourceConfig):
    if len(content) > limits.max_bytes:
        raise ResourceLimitError("Resource image byte limit exceeded")
    try:
        if media_type == "image/svg+xml":
            content = _svg(content, limits)
            media_type = "image/png"
        with Image.open(BytesIO(content)) as image:
            if image.format not in _FORMATS.get(media_type, set()):
                raise ResourceParseError("declared image type does not match bytes")
            count = getattr(image, "n_frames", 1) if image.format == "TIFF" else 1
            if count > limits.max_images:
                raise ResourceLimitError("Resource image count limit exceeded")
            total = 0
            for index in range(count):
                image.seek(index)
                pixels = image.width * image.height
                total += pixels
                if pixels > limits.max_input_pixels_per_image or total > limits.max_total_pixels:
                    raise ResourceLimitError("Resource image pixel limit exceeded")
                with ImageOps.exif_transpose(image) as oriented:
                    converted = oriented.convert(
                        "RGBA"
                        if "A" in oriented.getbands() or "transparency" in oriented.info
                        else "RGB"
                    )
                    converted.thumbnail(
                        downscaled_dimensions(*converted.size, limits.max_pixels_per_image),
                        Image.Resampling.LANCZOS,
                    )
                    output = BytesIO()
                    converted.save(output, format="PNG")
                page = index + 1
                is_tiff = image.format == "TIFF"
                yield ImageAsset(
                    output.getvalue(),
                    f"page:{page:04d}" if is_tiff else "image:0001",
                    {"kind": "page", "page": page} if is_tiff else {"kind": "image", "image": 1},
                )
    except (ResourceParseError, ResourceLimitError):
        raise
    except (OSError, ValueError, SyntaxError, ET.ParseError, Image.DecompressionBombError) as exc:
        raise ResourceParseError("image Resource is malformed or unreadable") from exc
