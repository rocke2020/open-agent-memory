"""Wire representations for configured generation protocols."""

from __future__ import annotations

from typing import Any

from oam.config import (
    DEFAULT_INDEXING_COMPLETION_TOKENS,
    MIN_GENERATION_OUTPUT_TOKENS,
    ModelsConfig,
)
from oam.models.bindings import ResolvedModelBinding
from oam.models.gemini import (
    gemini_generation_request,
    gemini_generation_usage,
    normalize_gemini_generation,
)

DEFAULT_MESSAGES_OUTPUT_BOUND = 128_000
DEFAULT_ANTHROPIC_COMPLETION_TOKENS = 8192
DEFAULT_ANTHROPIC_PROFILE_COMPLETION_TOKENS = 4096
OUTPUT_TARGET_PERCENT = 85
PROFILE_OUTPUT_TARGET_TOKENS = 3300


def provider_output_bound(protocol: str, declared: int | None) -> int | None:
    """Upper bound for reservations, independent of the workload's prompt target."""
    if protocol == "anthropic_messages":
        return declared or DEFAULT_MESSAGES_OUTPUT_BOUND
    return declared if protocol in {"openai_chat", "gemini_generate_content"} else None


def _guidance_limit(
    protocol: str, role: str, workload: int | None, declared: int | None, *, vision: bool = False
) -> int | None:
    if protocol != "anthropic_messages":
        return workload
    if workload is None:
        if role == "planner":
            workload = MIN_GENERATION_OUTPUT_TOKENS
        elif role == "profile":
            workload = DEFAULT_ANTHROPIC_PROFILE_COMPLETION_TOKENS
        elif not vision and role in {"extraction", "insights"}:
            workload = DEFAULT_INDEXING_COMPLETION_TOKENS
        else:
            workload = DEFAULT_ANTHROPIC_COMPLETION_TOKENS
    return min(workload, declared or DEFAULT_MESSAGES_OUTPUT_BOUND)


def _generation_system(system: str, role: str, cap: int | None) -> str:
    target = PROFILE_OUTPUT_TARGET_TOKENS if role == "profile" else None
    if cap is not None:
        relative_target = cap * OUTPUT_TARGET_PERCENT // 100
        target = relative_target if target is None else min(target, relative_target)
    if target is None:
        return system
    guidance = (
        f"Aim to use at most {target} tokens total for reasoning and the final answer. "
        "Follow any shorter task-specific length guidance."
    )
    return f"{system}\n\n{guidance}" if system else guidance


def system_for_generation_input(
    models: ModelsConfig, role: str, system: str, max_output_tokens: int | None
) -> str:
    """Include the final text request's output guidance when estimating its input size."""
    if models.vlm is None:
        return system
    return _generation_system(
        system,
        role,
        _guidance_limit(
            models.vlm.protocol, role, max_output_tokens, models.vlm.provider_output_token_bound
        ),
    )


def rerank_request(
    binding: ResolvedModelBinding,
    query: str,
    documents: tuple[str, ...],
    images: tuple[str | None, ...] | None = None,
) -> tuple[str, dict[str, Any]]:
    if binding.protocol != "dashscope_rerank":
        return "/rerank", {"model": binding.model, "query": query, "documents": list(documents)}
    native_path = "/services/rerank/text-rerank/text-rerank"
    path = "" if binding.endpoint.endswith(native_path) else native_path
    return path, {
        "model": binding.model,
        "input": {
            "query": {"text": query},
            "documents": [
                {"text": text, **({"image": images[i]} if images and images[i] else {})}
                for i, text in enumerate(documents)
            ],
        },
        "parameters": {"top_n": len(documents), "return_documents": False},
    }


def generation_request(
    binding: ResolvedModelBinding,
    system: str,
    user: str,
    max_tokens: int | None,
    image_url: str | None = None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    headers = {"content-type": "application/json"}
    guidance = _guidance_limit(
        binding.protocol,
        binding.role,
        max_tokens,
        binding.provider_output_token_bound,
        vision=image_url is not None,
    )
    system = _generation_system(system, binding.role, guidance)
    if binding.protocol == "gemini_generate_content":
        return gemini_generation_request(binding, system, user, image_url)
    if binding.protocol == "anthropic_messages":
        if binding._api_key is not None:
            headers["x-api-key"] = binding._api_key
        headers["anthropic-version"] = "2023-06-01"
        content: list[dict[str, Any]] = [{"type": "text", "text": user}]
        if image_url:
            prefix, data = image_url.split(",", 1)
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": prefix[5:].split(";", 1)[0],
                        "data": data,
                    },
                }
            )
        body: dict[str, Any] = {
            "model": binding.model,
            "system": system,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": provider_output_bound(
                binding.protocol, binding.provider_output_token_bound
            ),
        }
        if binding.reasoning_mode == "effort":
            if binding.reasoning_effort == "none":
                raise ValueError("anthropic_messages does not support effort none")
            body["output_config"] = {"effort": binding.reasoning_effort}
        return "/v1/messages", headers, body
    if binding._api_key is not None:
        headers["authorization"] = f"Bearer {binding._api_key}"
    if binding.protocol == "openai_responses":
        parts: list[dict[str, Any]] = [{"type": "input_text", "text": user}]
        if image_url:
            parts.append({"type": "input_image", "image_url": image_url})
        body = {
            "model": binding.model,
            "instructions": system,
            "input": [{"role": "user", "content": parts}],
            "text": {"format": {"type": "json_object"}},
            "store": False,
        }
        if binding.reasoning_mode == "effort":
            body["reasoning"] = {"effort": binding.reasoning_effort}
        return "/responses", headers, body
    if binding.protocol != "openai_chat":
        raise ValueError("unsupported generation protocol")
    chat_content: str | list[dict[str, Any]] = user
    if image_url:
        chat_content = [
            {"type": "text", "text": user},
            {"type": "image_url", "image_url": {"url": image_url}},
        ]
    body = {
        "model": binding.model,
        "messages": ([{"role": "system", "content": system}] if system else [])
        + [{"role": "user", "content": chat_content}],
        "response_format": {"type": "json_object"},
        **binding.chat_parameters(),
    }
    return "/chat/completions", headers, body


def _messages_usage(raw: object) -> object:
    usage = raw
    if isinstance(usage, dict):
        usage = dict(usage)
        usage["uncached_input_tokens"] = usage.get("input_tokens")
        usage["cached_input_tokens"] = usage.get("cache_read_input_tokens")
        cache_fields = ("cache_read_input_tokens", "cache_creation_input_tokens")
        for field in ("input_tokens", "output_tokens", *cache_fields):
            value = usage.get(field)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("invalid Messages usage count")
        if any(usage.get(field) is None for field in cache_fields):
            usage["input_tokens"] = None
        elif usage.get("input_tokens") is not None:
            usage["input_tokens"] += sum(usage.get(field, 0) for field in cache_fields)
        details = usage.get("output_tokens_details")
        if isinstance(details, dict) and "thinking_tokens" in details:
            value = details["thinking_tokens"]
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("invalid Messages reasoning count")
            usage["output_tokens_details"] = {**details, "reasoning_tokens": value}
    return usage


def normalize_generation(binding: ResolvedModelBinding, body: dict[str, Any]) -> dict[str, Any]:
    normalized = body
    try:
        if binding.protocol == "anthropic_messages":
            normalized = {**body, "usage": _messages_usage(body.get("usage"))}
        elif binding.protocol == "gemini_generate_content":
            normalized = {**body, "usage": gemini_generation_usage(body.get("usageMetadata"))}
        if body.get("error") is not None:
            raise ValueError("provider reported a generation error")
        return _normalize_generation(binding, normalized)
    except ValueError:
        # A rejected output must not look like an accidentally missing choice.
        return {"error": True, "choices": [], "usage": normalized.get("usage")}
    except (KeyError, TypeError, AttributeError):
        return {"choices": [], "usage": normalized.get("usage")}


def _normalize_generation(binding: ResolvedModelBinding, body: dict[str, Any]) -> dict[str, Any]:
    if binding.protocol == "gemini_generate_content":
        return normalize_gemini_generation(body)
    if binding.protocol == "openai_chat":
        choices = body.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            return body
        if choices[0].get("finish_reason") != "stop":
            return body
        message = choices[0].get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), str):
            return body
        chat_content = message["content"].lstrip()
        if not chat_content.startswith("<think>"):
            return body
        end = chat_content.find("</think>", len("<think>"))
        if end < 0 or "<think>" in chat_content[len("<think>") : end]:
            raise ValueError("malformed reasoning prefix")
        answer = chat_content[end + len("</think>") :]
        message = {**message, "content": answer}
        return {**body, "choices": [{**choices[0], "message": message}]}
    usage = body.get("usage")
    if binding.protocol == "openai_responses":
        # Check all explicit refusals before reporting missing status, role or
        # malformed siblings. Those structural failures would otherwise retry.
        output = body.get("output")
        if isinstance(output, list) and any(
            isinstance(part, dict) and part.get("type") == "refusal"
            for item in output
            if isinstance(item, dict) and isinstance(item.get("content"), list)
            for part in item["content"]
        ):
            raise ValueError("provider refused generation")
        status = body.get("status")
        if status is None or (status == "completed" and not isinstance(body.get("output"), list)):
            raise TypeError("missing response status or output")
        if status not in ("completed", "incomplete"):
            raise ValueError("response did not complete")
        details = body.get("incomplete_details") or {}
        if status == "incomplete":
            if details.get("reason") != "max_output_tokens":
                raise ValueError("incomplete response")
            return {"choices": [{"finish_reason": "length", "message": {}}], "usage": usage}
        content: list[str] = []
        reasoning = any(
            isinstance(item, dict) and item.get("type") == "reasoning"
            for item in body.get("output", [])
        )
        for item in body.get("output", []):
            if item["type"] not in {"reasoning", "message"}:
                raise ValueError("unexpected response output")
            if item.get("type") == "message":
                if item["role"] != "assistant" or item.get("status", "completed") != "completed":
                    raise ValueError("response message is not final assistant output")
                for part in item.get("content", []):
                    if part["type"] != "output_text":
                        raise ValueError("unexpected response content")
                    content.append(part.get("text", ""))
    else:
        stop = body.get("stop_reason")
        if stop is None:
            raise TypeError("missing messages stop reason")
        if stop == "max_tokens":
            return {"choices": [{"finish_reason": "length", "message": {}}], "usage": usage}
        if stop != "end_turn":
            raise ValueError("messages generation did not complete")
        if not isinstance(body.get("content"), list):
            raise TypeError("missing messages content")
        reasoning = any(
            isinstance(part, dict) and part.get("type") in {"thinking", "redacted_thinking"}
            for part in body.get("content", [])
        )
        if any(
            part["type"] not in {"text", "thinking", "redacted_thinking"}
            for part in body.get("content", [])
        ):
            raise ValueError("unexpected messages content")
        content = [
            part.get("text", "") for part in body.get("content", []) if part.get("type") == "text"
        ]
    return {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "content": "".join(content),
                    "refusal": False,
                    "reasoning_content": "present" if reasoning else None,
                },
            }
        ],
        "usage": usage,
    }
