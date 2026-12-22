from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    AwareDatetime,
    Field,
    PositiveInt,
    StringConstraints,
    TypeAdapter,
    field_validator,
)

from oam.config import OAMConfig, PdfMarkdownMethod
from oam.contracts.evidence import FrozenContract, NonBlank, SourceInputMetadata, TemporalAnnotation

MAX_RESOURCE_LABELS = 32
MAX_RESOURCE_TITLE_CHARS = 256
ResourceDisplayTitle = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        max_length=MAX_RESOURCE_TITLE_CHARS,
        pattern=r"^[^\x00]*$",
    ),
]
ResourceTitle = Annotated[ResourceDisplayTitle, StringConstraints(min_length=1)]
RESOURCE_TITLE = TypeAdapter(ResourceTitle)

RESERVED_LABEL_NAMESPACES = ("source:", "owner:")


def _check_reserved_label(label: str) -> str:
    for prefix in RESERVED_LABEL_NAMESPACES:
        if label.startswith(prefix) and not label[len(prefix) :]:
            raise ValueError(f"{prefix} label requires a non-empty value")
    return label


def _normalize_document_labels(labels: list[str]) -> list[str]:
    if any(label.startswith("owner:") for label in labels):
        raise ValueError("owner labels cannot be assigned through public resource requests")
    return list(dict.fromkeys(labels))


# Commas separate labels in the Inspector. Control characters are invalid in label text.
ResourceLabel = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=128, pattern=r"^[^,\p{Cc}]+$"
    ),
    AfterValidator(_check_reserved_label),
]


DocumentLabels = Annotated[
    list[ResourceLabel],
    Field(max_length=MAX_RESOURCE_LABELS),
    AfterValidator(_normalize_document_labels),
]


class ResourceLabelsRequest(FrozenContract):
    labels: DocumentLabels


class ResourceTitleRequest(FrozenContract):
    title: ResourceDisplayTitle


class PdfConversionRequest(FrozenContract):
    method: PdfMarkdownMethod


class ResourceMediaType(StrEnum):
    TEXT = "text/plain"
    HTML = "text/html"
    PDF = "application/pdf"
    PNG = "image/png"
    JPEG = "image/jpeg"
    GIF = "image/gif"
    BMP = "image/bmp"
    WEBP = "image/webp"
    SVG = "image/svg+xml"
    TIFF = "image/tiff"
    ICO = "image/x-icon"
    ICNS = "image/icns"
    SGI = "image/sgi"
    JP2 = "image/jp2"
    CSV = "text/csv"
    DOC = "application/msword"
    DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    DOCM = "application/vnd.ms-word.document.macroEnabled.12"
    XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    XLSM = "application/vnd.ms-excel.sheet.macroEnabled.12"
    PPT = "application/vnd.ms-powerpoint"
    PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    PPTM = "application/vnd.ms-powerpoint.presentation.macroEnabled.12"
    PPSX = "application/vnd.openxmlformats-officedocument.presentationml.slideshow"
    PPSM = "application/vnd.ms-powerpoint.slideshow.macroEnabled.12"
    ODT = "application/vnd.oasis.opendocument.text"
    ODS = "application/vnd.oasis.opendocument.spreadsheet"
    ODP = "application/vnd.oasis.opendocument.presentation"
    ODG = "application/vnd.oasis.opendocument.graphics"
    EPUB = "application/epub+zip"
    RTF = "application/rtf"
    XLS = "application/vnd.ms-excel"
    XLSB = "application/vnd.ms-excel.sheet.binary.macroEnabled.12"
    MP3 = "audio/mpeg"
    WAV = "audio/wav"
    OGG = "audio/ogg"
    FLAC = "audio/flac"
    AAC = "audio/aac"
    M4A = "audio/mp4"
    OPUS = "audio/opus"
    AC3 = "audio/ac3"


AUDIO_ALIASES = {
    "audio/mp3": "audio/mpeg",
    "audio/x-mp3": "audio/mpeg",
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/vnd.wave": "audio/wav",
    "application/ogg": "audio/ogg",
    "audio/x-flac": "audio/flac",
    "audio/x-aac": "audio/aac",
    "audio/aacp": "audio/aac",
    "audio/m4a": "audio/mp4",
    "audio/x-m4a": "audio/mp4",
    "application/mp4": "audio/mp4",
    "audio/x-opus+ogg": "audio/opus",
    "audio/x-ac3": "audio/ac3",
}


class CloudSource(FrozenContract):
    """Owner-supplied provenance of an exported file, stored with its accepted revision."""

    provider: Literal["dingtalk", "feishu", "lark"]
    source_url: NonBlank = Field(max_length=2048)
    object_id: NonBlank = Field(max_length=512)
    revision: NonBlank | None = Field(default=None, max_length=256)
    fetched_at: AwareDatetime

    @field_validator("source_url")
    @classmethod
    def clean_source_link(cls, value: str) -> str:
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or any(ord(c) < 32 for c in value)
        ):
            raise ValueError(
                "cloud source must be an HTTPS link without credentials, query, or fragment"
            )
        return value


class ResourceTemporalAnnotation(TemporalAnnotation):
    locator: NonBlank


class EvidenceResourceCreate(SourceInputMetadata):
    resource_id: str = Field(min_length=1)
    media_type: ResourceMediaType
    filename: str = Field(min_length=1)
    byte_length: PositiveInt
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_url: str | None = None
    resource_type: Literal["evidence"] = "evidence"
    temporal_annotations: list[ResourceTemporalAnnotation] = Field(default_factory=list)

    def validate_source_quotes(self, blocks: Mapping[str, str]) -> None:
        for annotation in self.temporal_annotations:
            if annotation.locator not in blocks:
                raise ValueError("annotation locator does not identify a parsed source block")
            annotation.validate_quote(blocks[annotation.locator])

    def validate_limits(self, config: OAMConfig) -> None:
        if self.byte_length > config.resource.max_bytes:
            raise ValueError(f"resource exceeds {config.resource.max_bytes} bytes")
