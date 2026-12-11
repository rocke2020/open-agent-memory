"""Text formatting for embeddings, independent of the stored and lexical text."""

import os
from collections.abc import Mapping

from oam.config import OAMConfig

GEMMA_SEARCH_PREFIX = "task: search result | query: "
GEMMA_DOCUMENT_PREFIX = "title: none | text: "
BUNDLED_GEMMA_MODEL = "embeddinggemma-2-onnx-q4"
GEMMA_MODELS = frozenset({"google/embeddinggemma-2", "embeddinggemma-2", BUNDLED_GEMMA_MODEL})


def _uses_gemma_format(config: OAMConfig, environment: Mapping[str, str]) -> bool:
    binding = config.models.embedding
    if binding is None:
        return False
    model = binding.model or environment.get(binding.model_env or "", "").strip()
    return model in GEMMA_MODELS


def query_prefix(config: OAMConfig, environment: Mapping[str, str] = os.environ) -> str:
    binding = config.models.embedding
    if binding is not None and binding.query_prefix is not None:
        return binding.query_prefix
    return GEMMA_SEARCH_PREFIX if _uses_gemma_format(config, environment) else ""


def passage_prefix(
    config: OAMConfig,
    environment: Mapping[str, str] = os.environ,
    *,
    title_aware_resource: bool = False,
) -> str | None:
    binding = config.models.embedding
    if binding is not None and binding.passage_prefix is not None:
        return binding.passage_prefix
    if not title_aware_resource and _uses_gemma_format(config, environment):
        return GEMMA_DOCUMENT_PREFIX
    return None


def document_prefix(title: str | None = None) -> str:
    return f"title: {title or 'none'} | text: "
