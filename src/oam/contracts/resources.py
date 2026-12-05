from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, PositiveInt, StringConstraints

from oam.config import OAMConfig
from oam.contracts.evidence import FrozenContract, NonBlank, SourceInputMetadata, TemporalAnnotation

MAX_RESOURCE_LABELS = 32

# Commas separate labels in the Inspector. Control characters are invalid in label text.
ResourceLabel = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=128, pattern=r"^[^,\p{Cc}]+$"
    ),
]


def _unique_labels(labels: list[str]) -> list[str]:
    return list(dict.fromkeys(labels))


DocumentLabels = Annotated[
    list[ResourceLabel], Field(max_length=MAX_RESOURCE_LABELS), AfterValidator(_unique_labels)
]


class ResourceLabelsRequest(FrozenContract):
    labels: DocumentLabels


class ResourceMediaType(StrEnum):
    TEXT = "text/plain"
    HTML = "text/html"
    PDF = "application/pdf"
    PNG = "image/png"
    JPEG = "image/jpeg"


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
