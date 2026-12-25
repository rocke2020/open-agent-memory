from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from pydantic import AwareDatetime, field_validator, model_validator

from oam.config import PdfParser, ResourceIndexingMode
from oam.contracts.evidence import FrozenContract
from oam.contracts.resources import (
    MAX_RESOURCE_TITLE_CHARS,
    CloudSource,
    EvidenceResourceCreate,
    ResourceMediaType,
)


class CollectionSource(FrozenContract):
    source_url: str | None = None
    repository_url: str | None = None
    commit: str | None = None
    path: str | None = None
    feed_url: str | None = None
    feed_entry_id: str | None = None
    fetched_at: AwareDatetime

    @field_validator("source_url", "repository_url", "feed_url", "feed_entry_id")
    @classmethod
    def public_reference(cls, value):
        if value is not None and value.startswith(("http://", "https://")):
            from oam.resources.url_fetch import safe_source_url

            return safe_source_url(value)
        return value


def url_filename(url: str) -> str:
    return PurePosixPath(unquote(urlsplit(url).path)).name


def filename_title(filename: str | None, resource_id: str) -> str:
    """Use only the filename, including its extension, within the title limit."""
    if not isinstance(filename, str) or "\x00" in filename:
        return resource_id
    name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return name[:MAX_RESOURCE_TITLE_CHARS].rstrip() or resource_id


def stored_resource_indexing_mode(value: str | None) -> ResourceIndexingMode:
    """Preserve the processing choice of previously accepted work."""
    if value == "light":
        return "light"
    if value in (None, "default", "generative"):
        return "generative"
    raise ValueError("invalid stored Resource indexing mode")


class AcceptedEvidenceResource(EvidenceResourceCreate):
    """Stored upload metadata with the resolved indexing choices for this revision."""

    indexing_mode: ResourceIndexingMode = "generative"
    pdf_parser: PdfParser = "builtin"

    @field_validator("indexing_mode", mode="before")
    @classmethod
    def read_indexing_mode(cls, value: str | None) -> ResourceIndexingMode:
        return stored_resource_indexing_mode(value)

    @model_validator(mode="after")
    def require_next_version(self):
        # Failed unpublished candidates retain immutable revision numbers.
        if self.source_version <= (self.expected_active_version or 0):
            raise ValueError("accepted source version must advance its predecessor")
        return self

    file_upload: bool = False
    cloud_source: CloudSource | None = None
    collection_source: CollectionSource | None = None


@dataclass(frozen=True, slots=True)
class OriginalDescriptor:
    """Immutable accepted bytes plus their media type and content digest."""

    media_type: ResourceMediaType
    content: bytes
    sha256: str

    def __post_init__(self) -> None:
        content = bytes(self.content)
        object.__setattr__(self, "content", content)
        expected = hashlib.sha256(content).hexdigest()
        if self.sha256 != expected:
            raise ValueError("sha256 does not match original bytes")

    @classmethod
    def from_bytes(
        cls,
        media_type: ResourceMediaType | str,
        content: bytes,
    ) -> OriginalDescriptor:
        immutable_content = bytes(content)
        return cls(
            media_type=ResourceMediaType(media_type),
            content=immutable_content,
            sha256=hashlib.sha256(immutable_content).hexdigest(),
        )

    @property
    def byte_length(self) -> int:
        return len(self.content)
