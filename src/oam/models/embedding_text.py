"""Text formatting for embeddings, independent of the stored and lexical text."""

import os
from collections.abc import Mapping

from oam.config import OAMConfig

GEMMA_SEARCH_PREFIX = "task: search result | query: "
GEMMA_DOCUMENT_PREFIX = "title: none | text: "
BUNDLED_GEMMA_MODEL = "embeddinggemma-2-onnx-q4"
GEMMA_MODELS = frozenset({"google/embeddinggemma-2", "embeddinggemma-2", BUNDLED_GEMMA_MODEL})
_DEFAULT_QUERY_PREFIXES = dict.fromkeys(GEMMA_MODELS, GEMMA_SEARCH_PREFIX)


def _model_id(config: OAMConfig, environment: Mapping[str, str]) -> str:
    binding = config.models.embedding
    if binding is None:
        return ""
    return binding.model or environment.get(binding.model_env or "", "").strip()


def query_prefix(config: OAMConfig, environment: Mapping[str, str] = os.environ) -> str:
    binding = config.models.embedding
    if binding is not None and binding.query_prefix is not None:
        return binding.query_prefix
    return _DEFAULT_QUERY_PREFIXES.get(_model_id(config, environment), "")


def passage_prefix(
    config: OAMConfig,
    environment: Mapping[str, str] = os.environ,
    *,
    title_aware_resource: bool = False,
) -> str | None:
    binding = config.models.embedding
    if binding is not None and binding.passage_prefix is not None:
        return binding.passage_prefix
    if not title_aware_resource and _model_id(config, environment) in GEMMA_MODELS:
        return GEMMA_DOCUMENT_PREFIX
    return None


def document_prefix(title: str | None = None) -> str:
    return f"title: {title or 'none'} | text: "
