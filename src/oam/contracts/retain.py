"""Developer-facing retain inputs; storage identities are assigned by OAM."""

from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, field_validator, model_validator

from oam.config import OAMConfig, PdfMarkdownMethod, ResourceIndexingMode
from oam.contracts.evidence import (
    FrozenContract,
    NonBlank,
    RetainMessages,
    SourceMetadata,
    SourceText,
)
from oam.contracts.evidence import (
    RetainMessage as RetainMessage,
)
from oam.contracts.resources import (
    AUDIO_ALIASES,
    MAX_RESOURCE_LABELS,
    CloudSource,
    DocumentLabels,
    ResourceLabel,
    ResourceMediaType,
    ResourceTemporalAnnotation,
    ResourceTitle,
)
from oam.contracts.search import RecallLevel, SearchIncludeOptions, SearchRequest

RANKED_EVIDENCE_DEFAULT_TOKENS = 8000
RANKED_EVIDENCE_MAX_TOKENS = 16000


class UserRequest(FrozenContract):
    user_id: NonBlank = Field(max_length=256)


class RetainMetadata(SourceMetadata, UserRequest):
    passage_prefix: str | None = Field(
        default=None,
        pattern=r"^[^\x00]*$",
        description="Literal source embedding prefix. Null inherits. An empty string clears it.",
    )


class RetainInteraction(RetainMetadata):
    input_type: Literal["interaction"]
    messages: RetainMessages

    def validate_limits(self, config: OAMConfig) -> None:
        if len(self.messages) > config.ingest.max_messages:
            raise ValueError("interaction exceeds message limit")
        if sum(len(m.content.encode("utf-8")) for m in self.messages) > config.ingest.max_bytes:
            raise ValueError("interaction exceeds byte limit")


class DocumentMetadata(RetainMetadata):
    indexing_mode: ResourceIndexingMode | None = Field(
        default=None, description="Override the server's indexing mode for this Resource version."
    )
    document_id: NonBlank | None = Field(
        default=None, max_length=256, description="ID of an existing resource to update."
    )
    title: ResourceTitle | None = Field(
        default=None,
        description=(
            "For blank upload titles, Light uses the filename or first nonblank text line. "
            "Generative supplies a title during abstract generation."
        ),
    )
    labels: DocumentLabels | None = None
    temporal_annotations: list[ResourceTemporalAnnotation] = Field(default_factory=list)

    @field_validator("title", mode="before")
    @classmethod
    def trim_title(cls, value):
        return (value.strip() or None) if isinstance(value, str) else value


class RetainTextDocument(DocumentMetadata):
    input_type: Literal["document"]
    update_mode: Literal["replace", "append"] = "replace"
    text: SourceText

    def validate_limits(self, config: OAMConfig) -> None:
        if len(self.text.encode("utf-8")) > config.resource.max_bytes:
            raise ValueError("document exceeds byte limit")
        if not self.text.strip():
            raise ValueError("document text must not be blank")


class RetainOriginalDocument(DocumentMetadata):
    update_mode: Literal["replace"] = "replace"
    pdf_markdown_method: PdfMarkdownMethod | None = Field(
        default=None, description="Override the configured reading-copy method for this PDF."
    )


class RetainFileDocument(RetainOriginalDocument):
    cloud_source: CloudSource | None = None
    input_type: Literal["document"]


class RetainURLDocument(RetainOriginalDocument):
    input_type: Literal["document_url"]
    media_type: ResourceMediaType
    url: str = Field(min_length=1, max_length=2048)

    @field_validator("media_type", mode="before")
    @classmethod
    def normalize_audio_alias(cls, value: object) -> object:
        return AUDIO_ALIASES.get(value, value) if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_pdf_markdown_override(self):
        if self.pdf_markdown_method is not None and self.media_type != ResourceMediaType.PDF:
            raise ValueError("pdf_markdown_method requires a PDF original")
        return self

    def validate_limits(self, config: OAMConfig) -> None:
        """The fetched original receives the Resource limits after URL admission."""


RetainJSON = Annotated[
    RetainInteraction | RetainTextDocument | RetainURLDocument,
    Field(discriminator="input_type"),
]
RETAIN_JSON = TypeAdapter(RetainJSON)


class RecallIncludeOptions(SearchIncludeOptions):
    ranked_pages: bool = Field(default=False, strict=True)


class RecallRequest(SearchRequest):
    user_id: NonBlank = Field(max_length=256)
    include: RecallIncludeOptions = Field(default_factory=RecallIncludeOptions)
    order_by: Literal["relevance", "source_updated_at_desc"] = Field(
        default="relevance",
        description="Choose relevance search or browse dated Evidence Resources newest first.",
    )
    resource_labels: list[ResourceLabel] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_RESOURCE_LABELS,
        description="Require every listed label when ordering Resources by source update time.",
    )

    @model_validator(mode="after")
    def validate_resource_order(self) -> "RecallRequest":
        if self.order_by == "relevance":
            if self.resource_labels is not None:
                raise ValueError("resource_labels requires source_updated_at_desc")
        elif not self.include.chunks or self.include.ranked_pages:
            raise ValueError("source_updated_at_desc requires chunks without ranked pages")
        elif self.time_window or self.reference_time or self.reference_timezone:
            raise ValueError("source_updated_at_desc cannot be combined with calendar options")
        return self

    def validate_limits(self, config: OAMConfig) -> None:
        super().validate_limits(config)
        if self.include.ranked_pages:
            if self.resolve_defaults(config).recall_level != RecallLevel.NORMAL:
                raise ValueError("include.ranked_pages requires Normal recall")
            if self.context_limit(config) > RANKED_EVIDENCE_MAX_TOKENS:
                raise ValueError(
                    f"include.ranked_pages allows up to {RANKED_EVIDENCE_MAX_TOKENS} context tokens"
                )

    def context_limit(self, config: OAMConfig) -> int:
        if self.include.ranked_pages and "context_max_tokens" not in self.overrides:
            return RANKED_EVIDENCE_DEFAULT_TOKENS
        return super().context_limit(config)
