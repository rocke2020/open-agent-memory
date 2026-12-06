"""Resolve a file's canonical type before it enters durable Resource storage."""

from __future__ import annotations

import re
from io import BytesIO
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile

from PIL import Image, UnidentifiedImageError

from oam.contracts.resources import AUDIO_ALIASES, ResourceMediaType
from oam.resources.audio import AUDIO_TYPES, validate_audio
from oam.resources.image_assets import IMAGE_TYPES
from oam.resources.structured_files import STRUCTURED_TYPES

MARKDOWN_SUFFIXES = frozenset((".md", ".markdown", ".mdown", ".mkd"))
_TEXT_SUFFIXES = (
    frozenset(
        [
            ".txt",
            ".text",
            ".rst",
            ".adoc",
            ".py",
            ".pyi",
            ".java",
            ".cpp",
            ".cc",
            ".c",
            ".cu",
            ".cuh",
            ".h",
            ".hpp",
            ".inl",
            ".cs",
            ".js",
            ".ts",
            ".jsx",
            ".tsx",
            ".go",
            ".rs",
            ".rb",
            ".php",
            ".swift",
            ".kt",
            ".scala",
            ".m",
            ".hs",
            ".lua",
            ".pl",
            ".r",
            ".sql",
            ".sh",
            ".bash",
            ".zsh",
            ".fish",
            ".ps1",
            ".bat",
            ".cmd",
            ".yml",
            ".yaml",
            ".toml",
            ".json",
            ".xml",
            ".css",
            ".scss",
            ".less",
            ".sass",
            ".vue",
            ".svelte",
            ".elm",
            ".clj",
            ".cljs",
            ".edn",
            ".ex",
            ".exs",
            ".erl",
            ".hrl",
            ".fs",
            ".fsx",
            ".fsi",
            ".dart",
            ".groovy",
            ".gradle",
            ".julia",
            ".nim",
            ".odin",
            ".zig",
            ".v",
            ".sv",
            ".vhd",
            ".vhdl",
            ".tex",
            ".bib",
            ".asm",
            ".s",
            ".inc",
            ".make",
            ".mk",
            ".cmake",
            ".proto",
            ".thrift",
            ".avdl",
            ".graphql",
            ".gql",
            ".prisma",
        ]
    )
    | MARKDOWN_SUFFIXES
)
_BINARY_CONTROL = re.compile(rb"[\x00-\x08\x0b\x0e-\x1f\x7f]")


_FORMATS = {
    **IMAGE_TYPES,
    **AUDIO_TYPES,
    **STRUCTURED_TYPES,
    ".html": "text/html",
    ".htm": "text/html",
    ".pdf": "application/pdf",
}
_MIME_TYPES = {**{kind.lower(): kind for kind in _FORMATS.values()}, **AUDIO_ALIASES}
_IMAGE_FORMATS = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "TIFF": "image/tiff",
    "WEBP": "image/webp",
    "GIF": "image/gif",
    "BMP": "image/bmp",
    "DIB": "image/bmp",
    "ICO": "image/x-icon",
    "ICNS": "image/icns",
    "SGI": "image/sgi",
    "JPEG2000": "image/jp2",
}


def _check_format(content: bytes, kind: str) -> None:
    if kind in AUDIO_TYPES.values():
        validate_audio(content, kind)
        return
    if kind == "application/pdf":
        valid = content.startswith(b"%PDF-")
    elif kind == "application/rtf":
        valid = content.lstrip().startswith(b"{\\rtf")
    elif kind == "image/svg+xml":
        valid = re.search(rb"<(?:[\w-]+:)?svg[\s>/]", content[:65536]) is not None
    elif kind.startswith("image/"):
        try:
            with Image.open(BytesIO(content), formats=list(_IMAGE_FORMATS)) as image:
                valid = _IMAGE_FORMATS.get(image.format or "") == kind
        except (
            UnidentifiedImageError,
            ValueError,
            OSError,
            SyntaxError,
            Image.DecompressionBombError,
        ):
            valid = False
    elif kind in {"text/html", "text/csv"}:
        if kind == "text/csv" and (
            _BINARY_CONTROL.search(content) or not content.decode("utf-8-sig").strip()
        ):
            raise ValueError("invalid CSV text")
        return
    elif kind in {
        "application/msword",
        "application/vnd.ms-excel",
        "application/vnd.ms-powerpoint",
    }:
        valid = content.startswith(bytes.fromhex("D0CF11E0A1B11AE1"))
    else:
        try:
            with ZipFile(BytesIO(content)) as z:
                if kind.startswith("application/vnd.oasis.") or kind == "application/epub+zip":
                    valid = (
                        z.getinfo("mimetype").file_size < 128
                        and z.read("mimetype") == kind.encode()
                    )
                else:
                    part = (
                        "ppt/presentation.xml"
                        if "presentation" in kind.lower() or "powerpoint" in kind.lower()
                        else "word/document.xml"
                        if "word" in kind.lower()
                        else "xl/workbook.bin"
                        if "binary" in kind.lower()
                        else "xl/workbook.xml"
                    )
                    valid = part in z.NameToInfo
        except (BadZipFile, KeyError, RuntimeError, OSError):
            valid = False
    if not valid:
        raise ValueError("original bytes do not match the declared media type")


def upload_media_type(
    content: bytes, filename: str, declared: str | None, *, allow_audio: bool = True
) -> ResourceMediaType:
    name = PurePosixPath(filename.lower())
    hint = (declared or "").partition(";")[0].strip().lower()
    by_suffix = _FORMATS.get(name.suffix)
    if (hint == "text/plain" and by_suffix not in AUDIO_TYPES.values()) or (
        not by_suffix
        and (
            name.suffix in _TEXT_SUFFIXES
            or name.name in {"readme", "license", "makefile", "dockerfile"}
            or hint in {"text/markdown", "text/x-markdown"}
        )
    ):
        if (
            not content.decode("utf-8-sig").strip()
            or _BINARY_CONTROL.search(content)
            or (name.suffix == ".ts" and len(content) >= 376 and content[0] == content[188] == 0x47)
        ):
            raise ValueError("document must contain nonempty UTF-8 text")
        return ResourceMediaType.TEXT
    declared_type = _MIME_TYPES.get(hint)
    if by_suffix == "audio/opus" and declared_type == "audio/ogg":
        declared_type = by_suffix
    if by_suffix == "audio/ogg" and declared_type == "audio/opus":
        by_suffix = declared_type
    if declared_type and by_suffix and declared_type != by_suffix:
        raise ValueError("document media type conflicts with filename")
    selected = declared_type or by_suffix
    if not selected and hint.strip(" ") not in {"", "application/octet-stream"}:
        raise ValueError("unsupported document media type")
    if not selected:
        for signature, kind in [
            (b"%PDF-", "application/pdf"),
            (b"\x89PNG\r\n\x1a\n", "image/png"),
            (b"\xff\xd8\xff", "image/jpeg"),
            (b"OggS", "audio/ogg"),
            (b"fLaC", "audio/flac"),
            (b"ID3", "audio/mpeg"),
            (b"\x0b\x77", "audio/ac3"),
        ]:
            if content.startswith(signature):
                selected = kind
                break
    if not selected:
        if content[:4] in {b"RIFF", b"RF64"} and content[8:12] == b"WAVE":
            selected = "audio/wav"
        elif content[4:8] == b"ftyp":
            selected = "audio/mp4"
        elif len(content) >= 2 and content[0] == 0xFF and content[1] & 0xE0 == 0xE0:
            # ADTS sync words encode zero in the layer field. MPEG Audio Layer III uses one.
            selected = "audio/aac" if content[1] & 0x06 == 0 else "audio/mpeg"
        else:
            raise ValueError("unsupported document media type")
    if not allow_audio and selected in AUDIO_TYPES.values():
        raise ValueError("unsupported document media type")
    _check_format(content, selected)
    return ResourceMediaType(selected)
