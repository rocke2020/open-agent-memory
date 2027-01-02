"""Identity of the content-producing recipe, independent of recall tuning."""

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path

import jieba  # type: ignore[import-untyped]

from oam.config import DEFAULT_INDEXING_COMPLETION_TOKENS, OAMConfig
from oam.models.bindings import resolve_model_binding
from oam.models.embedding_inputs import configured_embedding_admission
from oam.models.embedding_text import passage_prefix
from oam.tokens import ESTIMATOR

_JIEBA_VERSION = "0.42.1"
_DICTIONARY_SHA256 = "7197c3211ddd98962b036cdf40324d1ea2bfaa12bd028e68faa70111a88e12a8"
# Preserve the historical generation identity. Jieba still determines mention
# boundaries and Resource abstract reuse. Lexical projections migrate separately.
FTS_RECIPE = f"jieba-{_JIEBA_VERSION}-{_DICTIONARY_SHA256}-hmm-false-english-simple-v1"

if (
    jieba.__version__ != _JIEBA_VERSION
    or hashlib.sha256(Path(jieba.__file__).with_name("dict.txt").read_bytes()).hexdigest()
    != _DICTIONARY_SHA256
):
    raise RuntimeError("installed Chinese indexing dictionary differs from the pinned recipe")

jieba.setLogLevel(30)

INDEX_RECIPE = "oam-source-fact-insight-v96"
RESOURCE_VISION_RECIPE = "oam-vision-downscale-v1"
LEGACY_RESOURCE_COMPLETION_TOKENS = 4096
PLAIN_TEXT_OPENING_WORDS = 40
PLAIN_TEXT_OPENING_GENERATION_PREFIX = "gen_opening_v1_"
RESOURCE_PAGE_EMBEDDING_GENERATION_SUFFIX = "_resource_pages_v1"
TEXT_RESOURCE_PAGE_EMBEDDING_GENERATION_SUFFIX = (
    "_text_only" + RESOURCE_PAGE_EMBEDDING_GENERATION_SUFFIX
)
PDF_LAYOUT_GENERATION_SUFFIX = "_pdf_layout_v3" + RESOURCE_PAGE_EMBEDDING_GENERATION_SUFFIX
INSIGHT_RETRIEVAL_RECIPE = "oam-incremental-insight-v3"
INSIGHT_MODEL_RECIPE = "oam-insight-model-v1"


def pdf_layout_enabled(generation_id: str, *, opted_in: bool) -> bool:
    return opted_in or generation_id.endswith(PDF_LAYOUT_GENERATION_SUFFIX)


def index_generation(config: OAMConfig, environment: Mapping[str, str]) -> str:
    roles = {}
    roles_to_hash: tuple[str, ...] = (
        "extraction",
        "insights",
        "embedding",
        "abstract",
    )
    if not config.index.insights_enabled:
        roles_to_hash = tuple(role for role in roles_to_hash if role != "insights")
    for role in roles_to_hash:
        binding = resolve_model_binding(config.models, role, environment)
        if binding is not None:
            role_identity: dict[str, object] = {
                "protocol": binding.protocol,
                "reasoning_effort": binding.reasoning_effort,
                "thinking": binding.thinking,
            }
            if binding.reasoning_mode != "legacy_chat":
                role_identity["reasoning_mode"] = binding.reasoning_mode
            if binding.reasoning_split is not None:
                role_identity["reasoning_split"] = binding.reasoning_split
            # VLM_BASE_URL, VLM_API_KEY, and VLM_MODEL select the transport at
            # runtime. Route and provider naming are deliberately excluded from
            # content-generation identity so an equivalent binding can resume
            # the same indexed generation.
            if role == "embedding":
                role_identity.update({"model": binding.model, "endpoint": binding.endpoint})
            roles[role] = role_identity
    extraction = config.extraction.model_dump(mode="json")
    # Default transport ceilings can change without moving existing indexed content.
    if extraction["max_output_tokens"] is None:
        extraction["max_output_tokens"] = DEFAULT_INDEXING_COMPLETION_TOKENS
    references_enabled = bool(config.extraction.reference_max_facts)
    grouping_enabled = config.extraction.group_max_passages > 1
    if not grouping_enabled:
        extraction.pop("group_max_passages")
        extraction.pop("group_max_estimated_output_tokens")
    if not references_enabled:
        extraction.pop("reference_max_facts")
        extraction.pop("reference_max_input_tokens")
    identity = {
        "recipe": INDEX_RECIPE,
        "fts_recipe": FTS_RECIPE,
        "estimator": ESTIMATOR,
        "chunk": config.chunk.ingestion.model_dump(mode="json"),
        "extraction": extraction,
        "resource_max_output_tokens": (
            config.resource.max_output_tokens or LEGACY_RESOURCE_COMPLETION_TOKENS
        ),
        "resource_vision": {
            "recipe": RESOURCE_VISION_RECIPE,
            "max_pixels_per_image": config.resource.max_pixels_per_image,
        },
        "index": config.index.model_copy(
            update={
                "insight_max_output_tokens": (
                    config.index.insight_max_output_tokens or DEFAULT_INDEXING_COMPLETION_TOKENS
                )
            }
        ).model_dump(
            mode="json",
            exclude={
                "insight_consolidation_delay_hours",
                "insight_generation_concurrency",
                "insight_review",
                "insight_review_effort",
                "insight_review_max_facts",
                "insight_review_max_input_tokens",
                "insight_seed_policy",
                "insight_source_batch",
                "generation_token_budget",
            }
            | (
                set()
                if config.index.insights_enabled
                else {"insight_seed_max", "insight_candidate_max", "insight_max_output_tokens"}
            ),
        ),
        "roles": roles,
    }
    generation_prefix = "gen_"
    if (prefix := passage_prefix(config, environment)) is not None:
        identity["indexed_text_prefix"] = prefix
    if config.resource.plain_text_embedding_opening:
        identity["plain_text_embedding"] = f"source-opening-{PLAIN_TEXT_OPENING_WORDS}-words-v1"
        generation_prefix = PLAIN_TEXT_OPENING_GENERATION_PREFIX
    if config.resource.passage_embedding_format != "plain":
        identity["passage_embedding_format"] = config.resource.passage_embedding_format
    generation_suffix = ""
    if config.resource_page_embeddings_enabled:
        if config.resource.pdf_layout_text_grouping:
            generation_suffix = PDF_LAYOUT_GENERATION_SUFFIX
        else:
            generation_suffix = RESOURCE_PAGE_EMBEDDING_GENERATION_SUFFIX
        identity["resource_page_embeddings"] = generation_suffix
    admission = configured_embedding_admission(config, environment)
    ingestion_counter = admission.counter.identity
    limits = [
        bound
        for bound in (admission.max_input_tokens, admission.max_request_tokens)
        if bound is not None
    ]
    effective_limit = min(limits) if limits else None
    # Preserve the existing recipe identity when the explicit legacy path is unchanged.
    if (
        ingestion_counter != ESTIMATOR
        or admission.counter.identity != ESTIMATOR
        or effective_limit is not None
    ):
        identity["ingestion_counter"] = ingestion_counter
        identity["embedding_input"] = {
            "counter": admission.counter.identity,
            "max_input_tokens": effective_limit,
        }
    if config.index.insights_enabled:
        identity["insight_retrieval_recipe"] = INSIGHT_RETRIEVAL_RECIPE
    return (
        generation_prefix
        + hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        + generation_suffix
    )
