"""Killable local decoding boundary shared by indexing and citation opening."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
import tempfile
from dataclasses import asdict

from oam.config import ResourceConfig
from oam.contracts.resources import ResourceMediaType
from oam.resources.structured_files import PRESENTATION_TYPES, StructuredUnit
from oam.resources.types import ResourceLimitError, ResourceParseError

PAGED_MEDIA_TYPES = PRESENTATION_TYPES | {ResourceMediaType.PDF}


def _run_decoder(
    content: bytes,
    filename: str,
    media_type: str,
    limits: ResourceConfig,
    *,
    option: str | None = None,
) -> bytes:
    if not content or len(content) > limits.max_bytes:
        raise ResourceLimitError("Resource input byte limit exceeded")
    cap = limits.max_bytes * 4
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "oam.resources.assets_isolated",
                    filename,
                    media_type,
                    limits.model_dump_json(),
                    *([option] if option else []),
                ],
                input=content,
                stdout=output,
                stderr=errors,
                timeout=limits.pdf_child_timeout_seconds,
                check=False,
                env={},
                cwd="/",
            )
        except subprocess.TimeoutExpired as exc:
            raise ResourceParseError("Resource decoder timed out") from exc
        if result.returncode == 2:
            raise ResourceLimitError("Resource decoder exceeded limits")
        if result.returncode:
            raise ResourceParseError("Resource decoder failed")
        output.seek(0)
        encoded = output.read(cap + 1)
    if not encoded or len(encoded) > cap:
        raise ResourceLimitError("Resource decoder transfer limit exceeded")
    return encoded


def count_resource_pages(content: bytes, media_type: str, limits: ResourceConfig) -> int:
    if media_type not in PAGED_MEDIA_TYPES:
        raise ResourceParseError("Resource media type has no physical page count")
    encoded = _run_decoder(content, "", media_type, limits, option="--count-pages")
    try:
        count = int(encoded)
    except ValueError as exc:
        raise ResourceParseError("Resource decoder returned an invalid page count") from exc
    if count < 0:
        raise ResourceParseError("Resource decoder returned an invalid page count")
    return count


def check_markdown_image(content: bytes, media_type: str, limits: ResourceConfig) -> int:
    """Return decoded pixel count without transferring or storing a second rendition."""
    return int(_run_decoder(content, "", media_type, limits, option="--image-pixels"))


def parse_assets(
    content: bytes, filename: str, media_type: str, limits: ResourceConfig
) -> list[StructuredUnit]:
    encoded = _run_decoder(content, filename, media_type, limits)
    try:
        data = json.loads(encoded)
        if not isinstance(data, list) or len(data) > limits.max_bytes:
            raise ValueError("invalid unit list")
        units = []
        total = 0
        for item in data:
            encoded_png = item.pop("png", None)
            png = base64.b64decode(encoded_png, validate=True) if encoded_png else None
            unit = StructuredUnit(**item, png=png)
            if (
                not isinstance(unit.text, str)
                or not isinstance(unit.locator, str)
                or not isinstance(unit.location, dict)
            ):
                raise ValueError("invalid unit")
            total += len(unit.text.encode()) + len(png or b"")
            if total > limits.max_bytes:
                raise ResourceLimitError("Resource decoded byte limit exceeded")
            units.append(unit)
        return units
    except (ValueError, TypeError, KeyError) as exc:
        raise ResourceParseError("Resource decoder returned malformed units") from exc


def _main():
    import resource

    filename, media_type, config, *options = sys.argv[1:]
    limits = ResourceConfig.model_validate_json(config)
    cap = limits.max_bytes * 4
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (cap, cap))
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (1_073_741_824, 1_073_741_824))
    resource.setrlimit(
        resource.RLIMIT_CPU, (limits.pdf_child_timeout_seconds, limits.pdf_child_timeout_seconds)
    )
    content = sys.stdin.buffer.read(limits.max_bytes + 1)
    if len(content) > limits.max_bytes:
        raise ResourceLimitError("input too large")
    if options == ["--image-pixels"]:
        from io import BytesIO

        from PIL import Image

        formats = {
            "image/png": "PNG",
            "image/jpeg": "JPEG",
            "image/gif": "GIF",
            "image/webp": "WEBP",
        }
        with Image.open(BytesIO(content), formats=[formats[media_type]]) as image:
            pixels = image.width * image.height
            if pixels > min(limits.max_input_pixels_per_image, limits.max_total_pixels):
                raise ResourceLimitError("Markdown image pixel limit exceeded")
            image.load()
        print(pixels)
        return
    if options == ["--count-pages"]:
        if media_type == ResourceMediaType.PDF:
            from oam.resources.originals import OriginalDescriptor
            from oam.resources.pdf import parse_pdf

            original = OriginalDescriptor.from_bytes(ResourceMediaType.PDF, content)
            count = parse_pdf(original, limits, include_text=False).page_count
        else:
            from oam.resources.structured_files import presentation_page_count

            count = presentation_page_count(content, media_type, limits)
        print(count)
        return
    from oam.resources.image_assets import IMAGE_TYPES, iter_image_assets
    from oam.resources.structured_files import parse_structured

    if media_type in set(IMAGE_TYPES.values()) | {"image/vnd.microsoft.icon"}:
        units = (
            StructuredUnit("", a.locator, a.location, a.png)
            for a in iter_image_assets(content, media_type, limits)
        )
    else:
        units = parse_structured(content, filename, media_type, limits)
    result = []
    total = 0
    for unit in units:
        total += len(unit.text.encode()) + len(unit.png or b"")
        if total > limits.max_bytes:
            raise ResourceLimitError("decoded bytes exceed limit")
        item = asdict(unit)
        item["png"] = base64.b64encode(unit.png).decode() if unit.png else None
        result.append(item)
    encoded = json.dumps(result).encode()
    if len(encoded) > cap:
        raise ResourceLimitError("transfer exceeds limit")
    sys.stdout.buffer.write(encoded)


if __name__ == "__main__":
    try:
        _main()
    except ResourceLimitError:
        sys.exit(2)
    except Exception:
        sys.exit(1)
