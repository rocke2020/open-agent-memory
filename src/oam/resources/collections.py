"""Bounded archive discovery; entries are data and are never extracted or executed."""

from __future__ import annotations

import hashlib
import io
import stat
import struct
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath


@dataclass(frozen=True)
class ArchiveLimits:
    max_files: int = 1000
    max_total_bytes: int = 64 * 1024 * 1024
    max_file_bytes: int = 16 * 1024 * 1024


@dataclass(frozen=True)
class CollectionChild:
    key: str
    content: bytes
    sha256: str


def prepare_archive(
    content: bytes, limits: ArchiveLimits | None = None
) -> tuple[CollectionChild, ...]:
    """Freeze ZIP file entries with stable path identity independent of content."""
    limits = limits or ArchiveLimits()
    if min(limits.max_files, limits.max_total_bytes, limits.max_file_bytes) < 1:
        raise ValueError("archive limits must be positive")
    if len(content) > limits.max_total_bytes:
        raise ValueError("archive input exceeds limit")
    # Bound central-directory records before ZipFile allocates a ZipInfo per member.
    end = content.rfind(b"PK\x05\x06", max(0, len(content) - 65557))
    if end < 0 or len(content) - end < 22:
        raise ValueError("invalid ZIP archive")
    _, disk, central_disk, disk_count, total_count, directory_size, _, comment_size = (
        struct.unpack_from("<4s4H2LH", content, end)
    )
    if (
        disk
        or central_disk
        or disk_count != total_count
        or total_count > limits.max_files
        or end + 22 + comment_size != len(content)
    ):
        raise ValueError("archive member limit or structure is invalid")
    position, count = end - directory_size, 0
    if position < 0:
        raise ValueError("invalid ZIP directory")
    while position < end:
        count += 1
        if count > limits.max_files:
            raise ValueError("archive member count exceeds limit")
        if position + 46 > end or content[position : position + 4] != b"PK\x01\x02":
            raise ValueError("invalid ZIP directory")
        lengths = struct.unpack_from("<HHH", content, position + 28)
        position += 46 + sum(lengths)
    if position != end:
        raise ValueError("invalid ZIP directory")
    try:
        zipped = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise ValueError("invalid ZIP archive") from exc
    with zipped:
        if len(zipped.infolist()) > limits.max_files:
            raise ValueError("archive member count exceeds limit")
        entries = []
        seen = set()
        total = 0
        for info in zipped.infolist():
            name = info.filename
            path = PurePosixPath(name)
            if (
                not name
                or "\\" in name
                or ":" in name
                or path.is_absolute()
                or ".." in path.parts
                or any(ord(c) < 32 for c in name)
            ):
                raise ValueError("unsafe archive path")
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR)):
                raise ValueError("unsupported archive member")
            if info.is_dir():
                continue
            key = path.as_posix()
            if key in seen:
                raise ValueError("duplicate archive path")
            seen.add(key)
            total += info.file_size
            if (
                len(seen) > limits.max_files
                or info.file_size > limits.max_file_bytes
                or total > limits.max_total_bytes
            ):
                raise ValueError("archive exceeds limit")
            if info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                raise ValueError("unsupported archive compression")
            if info.flag_bits & 1:
                raise ValueError("encrypted archive is unsupported")
            entries.append((key, info))
        children = []
        for key, info in sorted(entries):
            try:
                with zipped.open(info) as stream:
                    body = stream.read(min(limits.max_file_bytes, limits.max_total_bytes) + 1)
            except (zipfile.BadZipFile, RuntimeError, OSError, EOFError) as error:
                raise ValueError("invalid archive member") from error
            if len(body) != info.file_size or len(body) > limits.max_file_bytes:
                raise ValueError("archive entry exceeds limit")
            children.append(CollectionChild(key, body, hashlib.sha256(body).hexdigest()))
        return tuple(children)


def collection_url_identity(url: str) -> str:
    """Private URL identity; callers must never publish this query-bearing value."""
    from urllib.parse import urlunsplit

    from oam.resources.url_fetch import _validate_url

    parsed = _validate_url(url)
    host = parsed.hostname.lower()
    if ":" in host:
        host = "[" + host + "]"
    authority = host if parsed.port in (None, 443) else f"{host}:{parsed.port}"
    return urlunsplit(("https", authority, parsed.path or "/", parsed.query, ""))
