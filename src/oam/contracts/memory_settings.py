"""The deployment defaults operators can edit for future work."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from oam.contracts.search import RecallLevel

MAX_SAFE_JSON_INTEGER = 2**53 - 1
ContextTokens = Annotated[int, Field(strict=True, gt=0, le=MAX_SAFE_JSON_INTEGER)]


class MemorySettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    expected_revision: Annotated[int, Field(strict=True, ge=0)]
    default_recall_level: RecallLevel | None = None
    fast_context_max_tokens: ContextTokens | None = None
    normal_context_max_tokens: ContextTokens | None = None
    deep_context_max_tokens: ContextTokens | None = None
    chunk_ingestion_target_estimated_tokens: ContextTokens | None = None
    chunk_ingestion_max_estimated_tokens: ContextTokens | None = None
    index_generation_token_budget: ContextTokens | None = None
