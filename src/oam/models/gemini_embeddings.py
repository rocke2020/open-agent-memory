"""Gemini Developer API embedding requests and response normalization."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from oam.models.gemini import (
    gemini_headers,
    gemini_image_part,
    gemini_method_path,
    gemini_model_resource,
)

if TYPE_CHECKING:
    from oam.models.bindings import ResolvedModelBinding
    from oam.models.runtime import ImageEmbeddingInput


def gemini_embedding_request(
    binding: ResolvedModelBinding,
    inputs: tuple[str | ImageEmbeddingInput, ...],
    dimensions: int,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    model = gemini_model_resource(binding.model)
    requests = []
    for item in inputs:
        if isinstance(item, str):
            parts = [{"text": item}]
        else:
            parts = [{"text": item.text}] if item.text else []
            parts.append(gemini_image_part(item.data_url()))
        requests.append(
            {"model": model, "content": {"parts": parts}, "outputDimensionality": dimensions}
        )
    path = gemini_method_path(binding.model, "batchEmbedContents")
    return path, gemini_headers(binding), {"requests": requests}


def normalize_gemini_embeddings(body: dict[str, Any]) -> dict[str, Any]:
    # Gemini returns the vectors in batch order, without explicit indices.
    data = body.get("embeddings")
    if isinstance(data, list):
        data = [
            {"index": index, "embedding": item.get("values")} if isinstance(item, dict) else item
            for index, item in enumerate(data)
        ]
    usage = body.get("usageMetadata")
    if isinstance(usage, dict):
        normalized_usage = {}
        if usage.get("promptTokenCount") is not None:
            normalized_usage["prompt_tokens"] = usage["promptTokenCount"]
        details = usage.get("promptTokenDetails")
        if isinstance(details, list):
            for detail in details:
                if isinstance(detail, dict) and detail.get("modality") == "IMAGE":
                    if detail.get("tokenCount") is not None:
                        normalized_usage["image_tokens"] = detail["tokenCount"]
                    break
        usage = normalized_usage
    return {"data": data, "usage": usage, "error": body.get("error")}
