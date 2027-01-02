from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, get_args

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveFloat,
    PositiveInt,
    StrictBool,
    ValidationError,
    field_serializer,
    field_validator,
    model_validator,
)

from oam import paths

MAX_EMBEDDING_DIMENSIONS = 16_000
MIN_GENERATION_OUTPUT_TOKENS = 1024
DEFAULT_INDEXING_COMPLETION_TOKENS = 64_000


class ConfigurationError(ValueError):
    """The public OAM behavior configuration is invalid."""


class FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


SafePositiveInt = Annotated[int, Field(strict=True, gt=0, le=2**53 - 1)]


class TokenizerConfig(FrozenModel):
    type: Literal["oam-unicode-quarter-v1", "o200k_base", "cl100k_base", "tokenizer_json"]
    file_env: str | None = Field(default=None, min_length=1)
    add_special_tokens: StrictBool = False

    @model_validator(mode="after")
    def validate_asset(self) -> TokenizerConfig:
        if (self.type == "tokenizer_json") != bool(self.file_env):
            raise ValueError(
                "tokenizer_json requires file_env; named counters do not accept file_env"
            )
        if self.add_special_tokens and self.type != "tokenizer_json":
            raise ValueError("add_special_tokens applies only to tokenizer_json")
        return self


PdfParser = Literal["builtin", "mineru"]
PdfMarkdownMethod = Literal["local", "vlm", "mineru"]
ResourceIndexingMode = Literal["light", "generative"]


class ResourceConfig(FrozenModel):
    indexing_mode: ResourceIndexingMode = "light"
    generate_abstract: StrictBool = True
    asr_endpoint_env: str = Field(default="VLM_BASE_URL", min_length=1)
    asr_api_key_env: str = Field(default="VLM_API_KEY", min_length=1)
    max_audio_seconds: PositiveInt = 3600
    audio_decode_timeout_seconds: PositiveInt = 60
    pdf_parser: PdfParser = "builtin"
    pdf_markdown_method: PdfMarkdownMethod = "local"
    plain_text_embedding_opening: StrictBool = False
    passage_embedding_format: Literal["plain", "title_text"] = "plain"
    library_modalities: tuple[Literal["text"]] | tuple[Literal["text"], Literal["image"]] = (
        "text",
        "image",
    )
    pdf_layout_text_grouping: StrictBool = False
    page_decision_enabled: StrictBool = True
    page_reranker_enabled: StrictBool = False
    page_reranker_mode: Literal["text", "text_image"] = "text"
    pdf_visual_rerank_gate: StrictBool = False
    max_output_tokens: PositiveInt | None = None
    max_bytes: PositiveInt
    url_fetch_timeout_seconds: PositiveInt
    pdf_child_timeout_seconds: PositiveInt
    max_pdf_pages: PositiveInt
    max_images: PositiveInt
    max_input_pixels_per_image: PositiveInt
    max_pixels_per_image: PositiveInt
    max_total_pixels: PositiveInt

    def inherited_pdf_method(self, indexing_mode: ResourceIndexingMode) -> PdfMarkdownMethod:
        if indexing_mode == "light" and self.pdf_markdown_method == "vlm":
            return "local"
        return self.pdf_markdown_method


class APIConfig(FrozenModel):
    max_concurrent_requests: PositiveInt
    max_concurrent_writes: PositiveInt
    max_request_bytes: PositiveInt

    @model_validator(mode="after")
    def validate_write_capacity(self) -> APIConfig:
        if self.max_concurrent_writes >= self.max_concurrent_requests:
            raise ValueError("write capacity must leave capacity for reads")
        return self


class IngestionChunkConfig(FrozenModel):
    target_estimated_tokens: PositiveInt
    max_estimated_tokens: PositiveInt
    extractable_overlap_estimated_tokens: NonNegativeInt = 0
    previous_context_estimated_tokens: PositiveInt

    @model_validator(mode="after")
    def validate_target(self) -> IngestionChunkConfig:
        if self.target_estimated_tokens > self.max_estimated_tokens:
            raise ValueError("target_estimated_tokens cannot exceed max_estimated_tokens")
        return self


class ExtractionConfig(FrozenModel):
    max_input_tokens: PositiveInt
    group_max_estimated_output_tokens: PositiveInt
    max_output_tokens: PositiveInt | None = None
    max_facts_per_group: PositiveInt
    group_max_passages: PositiveInt
    reference_max_facts: NonNegativeInt
    reference_max_input_tokens: PositiveInt


class SearchTier(FrozenModel):
    context_max_tokens: PositiveInt
    entity_semantic_graph: Literal["off", "light", "full", "corroborated"]
    channel_candidates: PositiveInt
    personal_evidence_candidates: NonNegativeInt = 0
    fused_candidates: PositiveInt
    temporal_nodes: PositiveInt
    source_seed_results: PositiveInt
    max_results: PositiveInt

    @model_validator(mode="after")
    def validate_caps(self) -> SearchTier:
        if self.max_results > self.fused_candidates:
            raise ValueError("max_results cannot exceed fused_candidates")
        return self


class NormalSearchTier(SearchTier):
    rerank_candidates: PositiveInt | None = None

    @model_validator(mode="after")
    def validate_rerank_cap(self) -> NormalSearchTier:
        if self.rerank_candidates and self.rerank_candidates > self.fused_candidates:
            raise ValueError("rerank_candidates cannot exceed fused_candidates")
        return self


class NormalArmWeights(FrozenModel):
    lexical: PositiveFloat
    dense: PositiveFloat
    graph: PositiveFloat
    temporal: PositiveFloat


class SearchConfig(FrozenModel):
    default_recall_level: Literal["fast", "normal", "deep"]
    max_query_tokens: PositiveInt
    max_queries: PositiveInt
    query_concurrency: PositiveInt
    rrf_k: PositiveInt
    lexical_ranking: Literal["per_term", "whole_query"]
    resource_document_guidance: bool = False
    partial_match_gate: Literal["off", "user_fact_exchange"]
    adjacent_user_context: bool
    adjacent_user_context_max_chars: int = Field(gt=0, strict=True)
    causal_graph: bool
    fact_source_bodies: Literal[
        "required", "ranked", "ranked_deduplicated", "assistant_deduplicated"
    ]
    lexical_ranker: Literal["bm25", "fts"]
    fts_rank_weights: tuple[float, float, float, float]
    query_entity_boost: float = Field(ge=0, le=1)
    normal_arm_weights: NormalArmWeights
    graph_seed_min_similarity: float = Field(ge=0, le=1)
    graph_seed_max: PositiveInt
    relation_hops: Literal[2] = 2
    relation_candidates: PositiveInt
    entity_candidates_per_entity: PositiveInt
    entities_per_seed: PositiveInt
    links_per_seed: PositiveInt
    temporal_seed_max: PositiveInt
    temporal_coverage_buckets: PositiveInt
    temporal_neighbors: PositiveInt
    temporal_semantic_floor: float = Field(ge=0, le=1)
    ann_iterative_scan: Literal["strict_order"] = "strict_order"
    ann_scan_max_tuples: PositiveInt
    fast: SearchTier
    normal: NormalSearchTier
    deep: NormalSearchTier

    @field_validator("fts_rank_weights")
    @classmethod
    def validate_fts_rank_weights(cls, weights: tuple[float, float, float, float]):
        if any(not math.isfinite(weight) or not 0 <= weight <= 1 for weight in weights):
            raise ValueError("FTS rank weights must be finite values between 0 and 1")
        return weights


class RecallConfig(FrozenModel):
    turn_deadline_seconds: PositiveFloat
    fast_deadline_seconds: PositiveFloat
    normal_deadline_seconds: PositiveFloat
    deep_deadline_seconds: PositiveFloat


class ChunkConfig(FrozenModel):
    ingestion: IngestionChunkConfig


ProfileEvidencePacking = Literal["standard", "compact"]
PUBLIC_PROFILE_PACKING = get_args(ProfileEvidencePacking)


class ProfileConfig(FrozenModel):
    # Pre-packing operation snapshots omit this field. New deployments use defaults.yaml.
    evidence_packing: ProfileEvidencePacking | Literal["compact_refill"] = "standard"
    enabled: bool = True
    refresh_mode: Literal["full", "incremental"] = "incremental"
    refresh_cron: str | None = None
    full_refresh_cron: str | None = None
    refresh_after_consolidation: bool = True
    min_refresh_interval_seconds: int = Field(default=86400, ge=0)
    schedule_poll_seconds: int = Field(default=30, ge=1, le=3600)
    schedule_batch_size: int = Field(default=100, ge=1, le=1000)
    max_input_tokens: PositiveInt
    max_memory_tokens: PositiveInt
    max_response_tokens: PositiveInt
    max_content_bytes: PositiveInt
    max_output_tokens: PositiveInt | None = None
    attempt_timeout_seconds: PositiveFloat

    @property
    def automatic_refresh_enabled(self) -> bool:
        return bool(self.refresh_cron or self.full_refresh_cron or self.refresh_after_consolidation)

    @field_validator("refresh_cron", "full_refresh_cron")
    @classmethod
    def valid_cron(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        from croniter import croniter

        value = value.strip()
        if len(value.split()) != 5 or not croniter.is_valid(value):
            raise ValueError("Profile schedules require a valid five-field UTC cron expression")
        return value

    @model_validator(mode="after")
    def exclusive_triggers(self) -> ProfileConfig:
        if self.refresh_cron and self.refresh_after_consolidation:
            raise ValueError("refresh_cron and refresh_after_consolidation are mutually exclusive")
        return self


class PlannerConfig(FrozenModel):
    max_calls: Literal[1] = 1
    max_context_tokens: PositiveInt


class RequestConfig(FrozenModel):
    batch_deadline_seconds: PositiveFloat
    delegated_deadline_seconds: PositiveFloat


class ModelRuntimeConfig(FrozenModel):
    attempt_timeout_seconds: PositiveFloat


class RetryConfig(FrozenModel):
    max_attempts: PositiveInt


class DailyInsightReview(FrozenModel):
    tenant_id: str = Field(pattern=r"\S")
    user_id: str = Field(pattern=r"\S")
    token_budget: SafePositiveInt
    soft_token_budget: SafePositiveInt = 100_000


class WorkerConfig(FrozenModel):
    # Never include other users' schedules in capabilities or indexing checkpoints.
    daily_insight_reviews: tuple[DailyInsightReview, ...] = Field(default=(), exclude=True)
    embedded_enabled: bool
    max_tasks: PositiveInt
    claim_semantic_links: bool = True


class LeaseConfig(FrozenModel):
    seconds: PositiveInt
    heartbeat_seconds: PositiveInt
    shutdown_seconds: PositiveInt


SINGLE_OWNER_URL = "OAM_DATABASE_URL"


class DatabaseConfig(FrozenModel):
    migrate_on_startup: bool
    require_rls: bool
    migration_dsn_env: str = Field(min_length=1)
    api_dsn_env: str = Field(min_length=1)
    worker_queue_dsn_env: str = Field(min_length=1)
    worker_content_dsn_env: str = Field(min_length=1)
    api_pool_max: PositiveInt
    worker_pool_max: PositiveInt = 10
    pool_min_size: PositiveInt = 1
    pool_acquire_timeout_seconds: PositiveFloat = 5.0
    indexing_concurrency: PositiveInt
    vector_index_mode: Literal["small", "large", "growing"]
    vector_index_min_rows: PositiveInt
    vector_index_poll_seconds: PositiveInt

    @model_validator(mode="after")
    def validate_pool_sizes(self) -> DatabaseConfig:
        if not math.isfinite(self.pool_acquire_timeout_seconds):
            raise ValueError("pool_acquire_timeout_seconds must be finite")
        if self.pool_min_size > self.api_pool_max:
            raise ValueError("pool_min_size cannot exceed api_pool_max")
        if self.pool_min_size > self.worker_pool_max:
            raise ValueError("pool_min_size cannot exceed worker_pool_max")
        return self


class MemorySettingsAdministrator(FrozenModel):
    tenant_id: str = Field(min_length=1)
    credential_id: str = Field(min_length=1)


class AuthConfig(FrozenModel):
    mode: Literal["api_key", "standalone"] | None
    root_key_env: str = Field(min_length=1)
    memory_settings_administrator: MemorySettingsAdministrator | None = None
    cache_ttl_seconds: PositiveInt
    cache_max_entries: PositiveInt
    credential_page_size: PositiveInt


class ConversationBatchingConfig(FrozenModel):
    enabled: StrictBool
    window_seconds: SafePositiveInt
    max_turns: SafePositiveInt
    idle_seconds: SafePositiveInt
    max_estimated_tokens: SafePositiveInt


class IngestConfig(FrozenModel):
    max_bytes: PositiveInt
    max_messages: PositiveInt
    conversation_batching: ConversationBatchingConfig


class QueueConfig(FrozenModel):
    max_pending_per_user: PositiveInt


class ProviderConfig(FrozenModel):
    llm_concurrency: PositiveInt
    embedding_concurrency: PositiveInt
    embedding_search_reserved: NonNegativeInt
    rerank_concurrency: PositiveInt

    @model_validator(mode="after")
    def validate_embedding_capacity(self) -> ProviderConfig:
        if self.embedding_search_reserved >= self.embedding_concurrency:
            raise ValueError("embedding reservation must leave capacity for indexing")
        return self


class UserConfig(FrozenModel):
    # Reserved limits still appear in the capabilities response.
    max_reports: PositiveInt = 100
    max_chats: PositiveInt = 1000
    concurrency: PositiveInt


class InsightSourceBatchConfig(FrozenModel):
    seed_max: PositiveInt = Field(le=64)
    input_max_tokens: PositiveInt
    target_max: PositiveInt = Field(le=128)


class IndexConfig(FrozenModel):
    enable_causal_graph: bool
    insights_enabled: bool = True
    insight_review: bool = False
    insight_review_max_facts: PositiveInt = Field(default=64, le=1024)
    insight_review_max_input_tokens: PositiveInt = 8192
    insight_review_effort: Literal["low", "high"] = "high"
    generation_token_budget: PositiveInt | None = None
    insight_consolidation_delay_hours: PositiveFloat
    insight_generation_concurrency: PositiveInt
    insight_seed_policy: Literal["related", "source"]
    insight_source_batch: InsightSourceBatchConfig | None = None
    insight_seed_max: PositiveInt = Field(le=64)
    insight_candidate_max: PositiveInt = Field(le=64)
    insight_max_output_tokens: Annotated[int, Field(ge=1024)] | None = None
    embedding_dimensions: PositiveInt = Field(le=MAX_EMBEDDING_DIMENSIONS)
    semantic_link_min_similarity: float = Field(ge=0, le=1)
    semantic_link_max_neighbors: PositiveInt
    semantic_link_ann_iterative_scan: Literal["strict_order"] = "strict_order"
    semantic_link_ann_scan_max_tuples: PositiveInt
    temporal_link_max_neighbors: PositiveInt
    temporal_link_horizon_seconds: PositiveFloat
    entity_name_max_bytes: PositiveInt
    entity_resolution_candidates: PositiveInt
    entity_search_names_per_entity: PositiveInt
    entity_search_rank_normalization: Literal[0, 1, 2]


class TraceConfig(FrozenModel):
    content_retention_days: PositiveInt
    metadata_retention_days: PositiveInt


class EvidenceConfig(FrozenModel):
    default_retention_days: PositiveInt = 365


class AuditConfig(FrozenModel):
    retention_days: PositiveInt = 90


class ExportConfig(FrozenModel):
    retention_hours: PositiveInt


class BackupConfig(FrozenModel):
    retention_days: PositiveInt = 30


class ModelCapability(StrEnum):
    TEXT = "text"
    VISION = "vision"
    EMBEDDINGS = "embeddings"
    IMAGE_EMBEDDINGS = "image_embeddings"
    RERANK = "rerank"
    DECISION = "decision"


_VLM_CAPABILITIES = frozenset({ModelCapability.TEXT, ModelCapability.VISION})


class ModelBinding(FrozenModel):
    protocol: Literal[
        "openai_chat",
        "openai_responses",
        "anthropic_messages",
        "gemini_generate_content",
        "openai_compatible",
        "kinfra_multimodal",
        "gemini_embed_content",
        "dashscope_rerank",
    ]
    reasoning_split: StrictBool | None = None
    reasoning_mode: Literal["legacy_chat", "effort", "provider_default"] = "legacy_chat"
    model: str | None = Field(default=None, min_length=1)
    model_env: str | None = Field(default=None, min_length=1)
    endpoint_env: str = Field(min_length=1)
    api_key_env: str | None = Field(default=None, min_length=1)
    capabilities: frozenset[ModelCapability]

    @model_validator(mode="after")
    def validate_model_source(self) -> ModelBinding:
        if (self.model is None) == (self.model_env is None):
            raise ValueError("exactly one of model or model_env is required")
        return self

    @field_serializer("capabilities")
    def serialize_capabilities(self, capabilities: frozenset[ModelCapability]) -> list[str]:
        return sorted(capability.value for capability in capabilities)


class VLMModelBinding(ModelBinding):
    provider_output_token_bound: Annotated[int, Field(strict=True, ge=1024)] | None = None
    capabilities: frozenset[ModelCapability] = _VLM_CAPABILITIES

    @field_validator("capabilities")
    @classmethod
    def use_fixed_capabilities(cls, _: frozenset[ModelCapability]) -> frozenset[ModelCapability]:
        # Accept declarations in existing configs while using both VLM modalities.
        return _VLM_CAPABILITIES


class EmbeddingModelBinding(ModelBinding):
    protocol: Literal["openai_compatible", "kinfra_multimodal", "gemini_embed_content"] = (
        "openai_compatible"
    )
    query_prefix: str | None = Field(default=None, pattern=r"^[^\x00]*$")
    passage_prefix: str | None = Field(default=None, pattern=r"^[^\x00]*$")
    tokenizer: TokenizerConfig | Literal["auto", "openai", "qwen"] | None = "auto"
    max_input_tokens: Annotated[int, Field(strict=True, gt=0)] | Literal["auto"] | None = "auto"
    max_request_tokens: Annotated[int, Field(strict=True, gt=0)] | Literal["auto"] | None = "auto"
    max_request_items: Annotated[int, Field(strict=True, gt=0)] | Literal["auto"] | None = "auto"


class DecisionModelBinding(FrozenModel):
    enabled: StrictBool = False
    protocol: Literal["system_one"] = "system_one"
    model_env: str = Field(min_length=1)
    endpoint_env: str = Field(min_length=1)
    api_key_env: str = Field(min_length=1)
    capabilities: frozenset[ModelCapability] = frozenset({ModelCapability.DECISION})


ReasoningEffort = Literal["none", "low", "high", "max"]


class ReasoningEfforts(FrozenModel):
    extraction: ReasoningEffort | None = None
    insights: ReasoningEffort | None = None
    abstract: ReasoningEffort | None = None
    profile: ReasoningEffort | None = None
    planner: ReasoningEffort | None = None


ROLE_CAPABILITIES: dict[str, tuple[ModelCapability, ...]] = {
    "extraction": (ModelCapability.TEXT, ModelCapability.VISION),
    "insights": (ModelCapability.TEXT,),
    "embedding": (ModelCapability.EMBEDDINGS,),
    "abstract": (ModelCapability.TEXT,),
    "profile": (ModelCapability.TEXT,),
    "reranker": (ModelCapability.RERANK,),
    "planner": (ModelCapability.TEXT,),
    "decision": (ModelCapability.DECISION,),
}
REQUIRED_MODEL_ROLES = frozenset({"extraction", "insights", "embedding", "abstract", "profile"})


class ModelsConfig(FrozenModel):
    vlm: VLMModelBinding | None = None
    reasoning_effort: ReasoningEfforts = Field(default_factory=ReasoningEfforts)
    embedding: EmbeddingModelBinding | None = None
    reranker: ModelBinding | None = None
    decision: DecisionModelBinding | None = None

    @field_validator("reranker", mode="before")
    @classmethod
    def default_reranker_capabilities(cls, value: object) -> object:
        if isinstance(value, dict):
            return {"capabilities": [ModelCapability.RERANK], **value}
        return value

    @model_validator(mode="after")
    def validate_roles(self) -> ModelsConfig:
        if self.vlm is not None and self.vlm.protocol not in {
            "openai_chat",
            "openai_responses",
            "anthropic_messages",
            "gemini_generate_content",
        }:
            raise ValueError("models.vlm.protocol must be a generative protocol")
        if (
            self.vlm is not None
            and self.vlm.protocol == "gemini_generate_content"
            and self.vlm.reasoning_mode != "provider_default"
        ):
            raise ValueError("gemini_generate_content requires reasoning_mode: provider_default")
        if self.vlm is not None and self.vlm.protocol != "openai_chat":
            if self.vlm.reasoning_split is not None:
                raise ValueError("reasoning_split requires openai_chat")
            if self.vlm.reasoning_mode == "legacy_chat":
                raise ValueError("legacy_chat reasoning requires openai_chat")
        if (
            self.vlm is not None
            and self.vlm.protocol == "anthropic_messages"
            and self.vlm.reasoning_mode == "effort"
            and any(value == "none" for value in self.reasoning_effort.model_dump().values())
        ):
            raise ValueError("anthropic_messages does not support effort none")
        for role in ("embedding", "reranker"):
            binding = getattr(self, role)
            protocols = (
                {"openai_compatible", "dashscope_rerank"}
                if role == "reranker"
                else {"openai_compatible", "kinfra_multimodal", "gemini_embed_content"}
            )
            if binding is not None and binding.protocol not in protocols:
                raise ValueError(f"models.{role}.protocol must be one of {sorted(protocols)}")
            if binding is not None and (
                binding.reasoning_split is not None or binding.reasoning_mode != "legacy_chat"
            ):
                raise ValueError(f"models.{role} does not support generation reasoning options")
        for role, capabilities in ROLE_CAPABILITIES.items():
            binding = self.binding_for(role)
            if binding is None:
                if (
                    role in ReasoningEfforts.model_fields
                    and getattr(self.reasoning_effort, role) is not None
                ):
                    raise ValueError(f"models.reasoning_effort.{role} requires models.vlm")
                continue
            for capability in capabilities:
                if capability not in binding.capabilities:
                    raise ValueError(f"model role {role} requires capability {capability.value!r}")
        return self

    def required_unbound_roles(self) -> set[str]:
        return {role for role in REQUIRED_MODEL_ROLES if self.binding_for(role) is None}

    def binding_for(self, role: str) -> ModelBinding | DecisionModelBinding | None:
        if role == "decision":
            return self.decision if self.decision is not None and self.decision.enabled else None
        if role in {"embedding", "reranker"}:
            return getattr(self, role)
        if role not in ReasoningEfforts.model_fields:
            raise ValueError(f"unknown model role {role!r}")
        return None if getattr(self.reasoning_effort, role) is None else self.vlm


class OAMConfig(FrozenModel):
    contract_version: Literal["0.0.1"] = "0.0.1"
    tokenizer: TokenizerConfig
    resource: ResourceConfig
    api: APIConfig
    chunk: ChunkConfig
    extraction: ExtractionConfig
    search: SearchConfig
    index: IndexConfig
    recall: RecallConfig
    profile: ProfileConfig
    planner: PlannerConfig
    request: RequestConfig
    model: ModelRuntimeConfig
    retry: RetryConfig
    worker: WorkerConfig
    lease: LeaseConfig
    database: DatabaseConfig
    auth: AuthConfig
    ingest: IngestConfig
    queue: QueueConfig
    provider: ProviderConfig
    user: UserConfig
    trace: TraceConfig
    # Preserve existing overrides and the capabilities response for reserved sections.
    evidence: EvidenceConfig = Field(default_factory=EvidenceConfig)
    audit: AuditConfig = Field(default_factory=AuditConfig)
    export: ExportConfig
    backup: BackupConfig = Field(default_factory=BackupConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)

    @model_validator(mode="after")
    def validate_resource_reranker_mode(self) -> OAMConfig:
        if self.resource.page_reranker_mode == "text_image":
            reranker = self.models.reranker
            if reranker is None or reranker.protocol != "dashscope_rerank":
                raise ValueError(
                    "resource.page_reranker_mode text_image requires a DashScope reranker"
                )
        return self

    @property
    def resource_page_embeddings_enabled(self) -> bool:
        embedding = self.models.embedding
        return embedding is not None and ModelCapability.IMAGE_EMBEDDINGS in embedding.capabilities

    def for_insight_source_batch(self) -> OAMConfig:
        """Apply source-batch packing limits without changing L1 or target lookup limits."""
        batch = self.index.insight_source_batch
        if batch is None:
            return self
        return self.model_copy(
            update={
                "extraction": self.extraction.model_copy(
                    update={"max_input_tokens": batch.input_max_tokens}
                ),
                "index": self.index.model_copy(
                    update={
                        "insight_seed_max": batch.seed_max,
                        "insight_candidate_max": batch.target_max,
                    }
                ),
            }
        )

    @model_validator(mode="after")
    def validate_daily_reviews(self) -> OAMConfig:
        rules = self.worker.daily_insight_reviews
        if rules:
            if len({(r.tenant_id, r.user_id) for r in rules}) != len(rules):
                raise ValueError("duplicate daily Insight review scope")
            self.require_review_budget_support()
        return self

    def require_review_budget_support(self) -> None:
        from oam.models.protocols import provider_output_bound

        if not self.index.insights_enabled:
            raise ValueError("enable L2 indexing in the selected configuration first")
        vlm = self.models.vlm if self.models.reasoning_effort.insights else None
        if (
            vlm is None
            or provider_output_bound(vlm.protocol, vlm.provider_output_token_bound) is None
        ):
            raise ValueError(
                "Budgeted review requires a supported protocol and "
                "models.vlm.provider_output_token_bound"
            )

    def required_model_roles(self) -> frozenset[str]:
        roles = set(REQUIRED_MODEL_ROLES)
        if not self.resource.generate_abstract:
            roles.discard("abstract")
        if not self.index.insights_enabled:
            roles.discard("insights")
        if not self.profile.enabled:
            roles.discard("profile")
        return frozenset(roles)

    def required_unbound_roles(self) -> set[str]:
        return {
            role for role in self.required_model_roles() if self.models.binding_for(role) is None
        }


@dataclass(frozen=True, slots=True)
class ResolvedConfig:
    config: OAMConfig
    source_path: Path
    sha256: str


_DEPLOYMENT_ENV_FIELDS = {
    "OAM_AUTH_MODE": ("auth", "mode"),
    "OAM_DATABASE_MIGRATE_ON_STARTUP": ("database", "migrate_on_startup"),
    "OAM_DATABASE_REQUIRE_RLS": ("database", "require_rls"),
    "OAM_WORKER_EMBEDDED_ENABLED": ("worker", "embedded_enabled"),
    "OAM_EMBEDDING_DIMENSIONS": ("index", "embedding_dimensions"),
    "OAM_EMBEDDING_PROTOCOL": ("models", "embedding", "protocol"),
    "OAM_EMBEDDING_CAPABILITIES": ("models", "embedding", "capabilities"),
    "OAM_LIBRARY_MODALITIES": ("resource", "library_modalities"),
}


def load_config(
    path: str | Path, *, environment: Mapping[str, str] | None = None
) -> ResolvedConfig:
    """Resolve packaged defaults, operator files, and deployment environment overrides."""
    source_path = Path(path).expanduser().resolve()
    operator_path = paths.default_config_path()
    defaults = _read_config_mapping(paths.config_defaults_path())
    operator_values = _overlay_config(defaults, _read_config_mapping(operator_path))
    legacy_images = _pop_legacy_image_switch(operator_values)
    if source_path != operator_path.resolve():
        selected_values = _read_config_mapping(source_path)
        legacy_images = _pop_legacy_image_switch(selected_values, legacy_images)
        operator_values = _overlay_config(operator_values, selected_values)
    runtime_environment = os.environ if environment is None else environment
    effective_values = _overlay_config(operator_values, _deployment_overrides(runtime_environment))
    try:
        config = OAMConfig.model_validate(effective_values)
    except ValidationError as exc:
        raise ConfigurationError(str(exc)) from exc
    if SINGLE_OWNER_URL in runtime_environment:
        if not runtime_environment[SINGLE_OWNER_URL].strip():
            raise ConfigurationError("OAM_DATABASE_URL cannot be blank")
        db = config.database
        fields = (
            "migration_dsn_env",
            "api_dsn_env",
            "worker_queue_dsn_env",
            "worker_content_dsn_env",
        )
        if db.require_rls or any(
            runtime_environment.get(getattr(db, field)) and getattr(db, field) != SINGLE_OWNER_URL
            for field in fields
        ):
            raise ConfigurationError(
                "OAM_DATABASE_URL requires require_rls=false and no role-specific DSNs"
            )
        config = config.model_copy(
            update={"database": db.model_copy(update=dict.fromkeys(fields, SINGLE_OWNER_URL))}
        )
    if not legacy_images and config.resource_page_embeddings_enabled:
        raise ConfigurationError(
            "Remove resource.enable_img_embedding or resource.index_page_embeddings. "
            "For text only, omit image_embeddings from models.embedding.capabilities."
        )
    identity = config.model_dump(mode="json")
    if config.worker.daily_insight_reviews:
        identity["worker"]["daily_insight_reviews"] = [
            rule.model_dump(mode="json") for rule in config.worker.daily_insight_reviews
        ]
    canonical = json.dumps(
        identity,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    return ResolvedConfig(
        config=config,
        source_path=source_path,
        sha256=hashlib.sha256(canonical).hexdigest(),
    )


def _deployment_overrides(environment: Mapping[str, str]) -> dict:
    overrides: dict = {}
    for name, path in _DEPLOYMENT_ENV_FIELDS.items():
        value = environment.get(name, "").strip()
        if not value:
            continue
        parsed: object = value
        if name == "OAM_EMBEDDING_CAPABILITIES":
            parsed = [part.strip() for part in value.split(",")]
        elif name == "OAM_LIBRARY_MODALITIES":
            modalities = sorted(part.strip() for part in value.lower().split(","))
            if modalities not in (["text"], ["image", "text"]):
                raise ConfigurationError("OAM_LIBRARY_MODALITIES must be text or text,image")
            parsed = ["text", "image"] if "image" in modalities else ["text"]
        section = overrides
        for key in path[:-1]:
            section = section.setdefault(key, {})
        section[path[-1]] = parsed
    return overrides


def _pop_legacy_image_switch(values: dict, inherited: bool = True) -> bool:
    # Preserve YAML precedence for old opt-outs without adding a runtime switch.
    resource = values.get("resource")
    if not isinstance(resource, dict):
        return inherited
    value = resource.pop("enable_img_embedding", resource.pop("index_page_embeddings", inherited))
    if not isinstance(value, bool):
        raise ConfigurationError("Legacy resource.enable_img_embedding must be a boolean")
    return value


def _read_config_mapping(path: Path) -> dict:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigurationError(f"cannot load OAM config: {exc}") from exc
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigurationError("OAM config must be a YAML mapping")
    resource = raw.get("resource")
    if isinstance(resource, dict) and "pdf_layout_embeddings" in resource:
        resource.setdefault("pdf_layout_text_grouping", resource.pop("pdf_layout_embeddings"))
    return raw


def _overlay_config(base: dict, overrides: dict) -> dict:
    merged = base.copy()
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _overlay_config(merged[key], value)
        else:
            merged[key] = value
    return merged
