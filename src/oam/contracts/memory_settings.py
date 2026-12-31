"""The deployment defaults operators can edit for future work."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from oam.config import (
    MIN_GENERATION_OUTPUT_TOKENS,
    PdfMarkdownMethod,
    ProfileEvidencePacking,
    ResourceIndexingMode,
    SafePositiveInt,
)
from oam.contracts.search import RecallLevel

# Transient Profile generation passes the deadline to PostgreSQL in milliseconds.
MAX_STATEMENT_TIMEOUT_SECONDS = (2**31 - 1) / 1000


class MemorySettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    expected_revision: Annotated[int, Field(strict=True, ge=0)]
    profile_enabled: StrictBool | None = None
    profile_max_input_tokens: SafePositiveInt | None = None
    profile_max_memory_tokens: SafePositiveInt | None = None
    profile_max_response_tokens: SafePositiveInt | None = None
    profile_max_content_bytes: SafePositiveInt | None = None
    profile_max_output_tokens: (
        Annotated[SafePositiveInt, Field(ge=MIN_GENERATION_OUTPUT_TOKENS)] | None
    ) = None
    profile_attempt_timeout_seconds: (
        Annotated[
            float, Field(strict=True, gt=0, le=MAX_STATEMENT_TIMEOUT_SECONDS, allow_inf_nan=False)
        ]
        | None
    ) = None
    profile_refresh_mode: Literal["incremental", "full"] | None = None
    profile_evidence_packing: ProfileEvidencePacking | None = None
    profile_refresh_cron: str | None = None
    profile_full_refresh_cron: str | None = None
    profile_refresh_after_consolidation: StrictBool | None = None
    profile_min_refresh_interval_seconds: (
        Annotated[int, Field(strict=True, ge=0, le=2**53 - 1)] | None
    ) = None
    profile_schedule_poll_seconds: SafePositiveInt | None = None
    profile_schedule_batch_size: SafePositiveInt | None = None
    default_recall_level: RecallLevel | None = None
    fast_context_max_tokens: SafePositiveInt | None = None
    normal_context_max_tokens: SafePositiveInt | None = None
    deep_context_max_tokens: SafePositiveInt | None = None
    chunk_ingestion_target_estimated_tokens: SafePositiveInt | None = None
    chunk_ingestion_max_estimated_tokens: SafePositiveInt | None = None
    index_generation_token_budget: SafePositiveInt | None = None
    conversation_batching_enabled: StrictBool | None = None
    conversation_batching_window_seconds: SafePositiveInt | None = None
    conversation_batching_max_turns: SafePositiveInt | None = None
    conversation_batching_idle_seconds: SafePositiveInt | None = None
    conversation_batching_max_estimated_tokens: SafePositiveInt | None = None


class LibrarySettingsPatch(BaseModel):
    """Library preferences for one user. Null restores the YAML default."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    expected_revision: Annotated[int, Field(strict=True, ge=0)]
    indexing_mode: ResourceIndexingMode | None = None
    generate_abstract: StrictBool | None = None
    pdf_markdown_method: PdfMarkdownMethod | None = None


class RetrievalSettingsPatch(BaseModel):
    """Changed search fields for this collection. A null value restores inheritance."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    expected_revision: int = Field(ge=0)
    overrides: dict[str, bool | int | float | str | list[float] | None] = Field(min_length=1)
