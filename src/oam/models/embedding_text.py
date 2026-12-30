"""Text formatting for embeddings, independent of the stored and lexical text."""

import os
import re
from collections.abc import Mapping
from pathlib import PurePosixPath

from oam.config import OAMConfig
from oam.contracts.resources import MAX_RESOURCE_TITLE_CHARS

GEMMA_SEARCH_PREFIX = "task: search result | query: "
GEMMA_DOCUMENT_PREFIX = "title: none | text: "
BUNDLED_GEMMA_MODEL = "embeddinggemma-2-onnx-q4"
GEMMA_MODELS = frozenset({"google/embeddinggemma-2", "embeddinggemma-2", BUNDLED_GEMMA_MODEL})
_DEFAULT_QUERY_PREFIXES = dict.fromkeys(GEMMA_MODELS, GEMMA_SEARCH_PREFIX)
_GENERIC_STEMS = frozenset(
    [
        "document",
        "file",
        "untitled",
        "image",
        "img",
        "dsc",
        "dscn",
        "pxl",
        "scan",
        "screenshot",
        "photo",
        "export",
        "copy",
    ]
)
_OPENING_UNITS = re.compile(r"[\u3400-\u9fff]|[^\s\u3400-\u9fff]+")
_OPENING_LIMIT = 40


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


def resource_title_hint(filename: str, first_passage: str, *, single_passage: bool) -> str:
    """Prefer a descriptive basename. A short, single passage is already its own opening."""
    stem = PurePosixPath(filename.replace("\\", "/")).stem
    name = re.sub(r"[\s_-]+", " ", stem).strip()
    # Filter short letter codes such as "lb-0605" while retaining names like "财报".
    words = re.findall(r"[^\W\d_]{3,}|[\u3400-\u9fff]{2}", name.casefold())
    if not re.fullmatch(r"[a-fA-F0-9]{8,}", name.replace(" ", "")) and any(
        word not in _GENERIC_STEMS for word in words
    ):
        return name[:MAX_RESOURCE_TITLE_CHARS].rstrip()

    # Count unspaced Han text character by character. Bound even a single long token.
    sample = first_passage[:MAX_RESOURCE_TITLE_CHARS]
    units = list(_OPENING_UNITS.finditer(sample))
    if len(units) > _OPENING_LIMIT:
        sample = sample[: units[_OPENING_LIMIT - 1].end()]
    elif single_passage and sample == first_passage:
        return ""
    return " ".join(sample.split())
