"""Gemini Developer API request parts and generation response normalization."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from oam.models.bindings import ResolvedModelBinding


def gemini_model_resource(model: str) -> str:
    return f"models/{model.removeprefix('models/')}"


def gemini_method_path(model: str, method: str) -> str:
    model_id = quote(model.removeprefix("models/"), safe="")
    return f"/models/{model_id}:{method}"


def gemini_headers(binding: ResolvedModelBinding) -> dict[str, str]:
    headers = {"content-type": "application/json"}
    if binding._api_key is not None:
        headers["x-goog-api-key"] = binding._api_key
    return headers


def gemini_image_part(data_url: str) -> dict[str, Any]:
    metadata, data = data_url.removeprefix("data:").split(",", 1)
    mime_type = metadata.removesuffix(";base64")
    return {"inlineData": {"mimeType": mime_type, "data": data}}


def gemini_generation_request(
    binding: ResolvedModelBinding, system: str, user: str, image_url: str | None
) -> tuple[str, dict[str, str], dict[str, Any]]:
    parts: list[dict[str, Any]] = [{"text": user}]
    if image_url is not None:
        parts.append(gemini_image_part(image_url))
    payload: dict[str, Any] = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    return gemini_method_path(binding.model, "generateContent"), gemini_headers(binding), payload


def gemini_generation_usage(raw: object) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("Gemini usage metadata must be an object")

    def count(field: str) -> int | None:
        value = raw.get(field)
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError("Gemini usage counts must be nonnegative integers")
        return value

    prompt = count("promptTokenCount")
    tool_prompt = count("toolUsePromptTokenCount")
    input_tokens = prompt + (tool_prompt or 0) if prompt is not None else None
    visible = count("candidatesTokenCount")
    thoughts = count("thoughtsTokenCount")
    total = count("totalTokenCount")
    output_tokens = visible + (thoughts or 0) if visible is not None else None
    if output_tokens is None and input_tokens is not None and total is not None:
        output_tokens = total - input_tokens
    return {
        "input_tokens": input_tokens,
        "input_tokens_details": {"cached_tokens": count("cachedContentTokenCount")},
        "output_tokens": output_tokens,
        "reasoning_tokens": thoughts,
        "total_tokens": total,
    }


def normalize_gemini_generation(body: dict[str, Any]) -> dict[str, Any]:
    feedback = body.get("promptFeedback")
    if feedback is not None and (
        not isinstance(feedback, dict)
        or feedback.get("blockReason") not in (None, "BLOCK_REASON_UNSPECIFIED")
    ):
        raise ValueError("Gemini blocked the prompt")
    candidates = body.get("candidates")
    if not isinstance(candidates, list) or len(candidates) != 1:
        raise TypeError("expected one Gemini candidate")
    candidate = candidates[0]
    finish_reason = candidate["finishReason"]
    if finish_reason == "MAX_TOKENS":
        choice = {"finish_reason": "length", "message": {}}
    elif finish_reason == "STOP":
        model_content = candidate["content"]
        if not isinstance(model_content, dict):
            raise TypeError("Gemini candidate content must be an object")
        if model_content.get("role", "model") != "model":
            raise ValueError("Gemini returned content from an unexpected role")
        parts = model_content["parts"]
        if not isinstance(parts, list):
            raise TypeError("Gemini candidate parts must be an array")
        content: list[str] = []
        for part in parts:
            if not isinstance(part, dict):
                raise TypeError("Gemini candidate parts must be objects")
            thought = part.get("thought", False)
            if not isinstance(thought, bool):
                raise ValueError("Gemini thought flag must be a boolean")
            if thought:
                continue
            if not isinstance(part.get("text"), str):
                raise ValueError("Gemini returned a non-text answer part")
            content.append(part["text"])
        choice = {"finish_reason": "stop", "message": {"content": "".join(content)}}
    else:
        raise ValueError("Gemini generation did not complete")
    return {"choices": [choice], "usage": body.get("usage")}
