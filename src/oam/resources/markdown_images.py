"""Match explicitly supplied image bytes to relative Markdown destinations."""

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import unquote

from oam.config import ResourceConfig
from oam.resources.assets_isolated import check_markdown_image
from oam.resources.image_assets import IMAGE_TYPES

# Skip inline code. Destinations with spaces can be enclosed in angle brackets.
_INLINE = re.compile(
    r"`+[^`]*`+|(?<!\\)!\[[^\[\]\n]*\]\(\s*(?:<([^>\n]+)>|((?:[^\s()]|\([^\s()]*\))+))"
    r"""(?:\s+(?:"[^"\n]*"|'[^'\n]*'))?\s*\)"""
)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


@dataclass(frozen=True)
class MarkdownImage:
    path: str
    media_type: str
    content: bytes


def _references(original: bytes):
    fence = ""
    for line in original.decode("utf-8-sig").splitlines():
        if marker := _FENCE.match(line):
            value, tail = marker.groups()
            if not fence:
                fence = value
            elif value.startswith(fence) and not tail.strip():
                fence = ""
            continue
        if fence or line.startswith(("    ", "\t")):
            continue
        for match in _INLINE.finditer(line):
            target = match[1] or match[2]
            if not target:
                continue
            path = unquote(re.split(r"[?#]", target, maxsplit=1)[0]).removeprefix("./")
            # The public asset query accepts 500 characters including "markdown:".
            if (
                0 < len(path) <= 491
                and not re.search(r"[:\\\x00-\x1f]", path)
                and not {"", ".", ".."}.intersection(path.split("/"))
            ):
                yield path


def validate_images(
    original: bytes, files: list[tuple[str, bytes]], limits: ResourceConfig
) -> tuple[MarkdownImage, ...]:
    if (
        len(files) > limits.max_images
        or len(original) + sum(len(b) for _, b in files) > limits.max_bytes
    ):
        raise ValueError("Markdown image count or byte limit exceeded")
    references = set(_references(original))
    result: dict[str, MarkdownImage] = {}
    total = 0
    for name, content in files:
        # A browser's picker supplies only a basename. Never guess between two matches.
        if "/" in name:
            exact = name.removeprefix("./")
            matches = [exact] if exact in references else []
        else:
            matches = [p for p in references if p == name or p.endswith("/" + name)]
        if len(matches) != 1 or matches[0] in result:
            raise ValueError("missing, ambiguous or duplicate Markdown image reference")
        path = matches[0]
        media = IMAGE_TYPES.get(PurePosixPath(path).suffix.lower())
        if media not in {"image/png", "image/jpeg", "image/gif", "image/webp"}:
            raise ValueError("unsupported Markdown image type")
        total += check_markdown_image(content, media, limits)
        if total > limits.max_total_pixels:
            raise ValueError("Markdown image pixel limit exceeded")
        result[path] = MarkdownImage(path, media, content)
    return tuple(result[path] for path in sorted(result))
