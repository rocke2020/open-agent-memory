"""The deployment defaults operators can edit for future work."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from oam.config import SafePositiveInt
from oam.contracts.search import RecallLevel


class MemorySettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    expected_revision: Annotated[int, Field(strict=True, ge=0)]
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
