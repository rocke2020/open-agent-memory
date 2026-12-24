from __future__ import annotations

import base64
import logging
from collections.abc import Mapping
from importlib.resources import files
from io import BytesIO
from typing import Any

import httpx
from PIL import Image

from oam.config import EmbeddingModelBinding, OAMConfig, TokenizerConfig
from oam.models.bindings import ResolvedModelBinding
from oam.models.decision import (
    DecisionQuestion,
    DecisionResult,
    decision_path,
    decision_request,
    parse_decision_response,
)
from oam.models.embedding_inputs import configured_embedding_admission, embedding_admission
from oam.models.preflight import (
    ChatProbeOutput,
    EmbeddingProbeOutput,
    RerankProbeOutput,
    VisionProbeOutput,
)
from oam.models.protocols import generation_request, normalize_generation, rerank_request
from oam.models.runtime import (
    ImageEmbeddingInput,
    ModelOutputError,
    RuntimeModels,
    _embedding_vectors,
    _rerank_scores,
    _usage,
)

logger = logging.getLogger(__name__)

_VISION_PROBE_SIZE = 512
_CHAT_PROBE_PROMPT = (
    files("oam.models")
    .joinpath("preflight-chat-prompt.txt")
    .read_text(encoding="utf-8")
    .rstrip("\n")
)
_VISION_PROBE_PROMPT = (
    files("oam.models")
    .joinpath("preflight-vision-prompt.txt")
    .read_text(encoding="utf-8")
    .rstrip("\n")
)
_RERANK_PROBE_QUERY = (
    files("oam.models")
    .joinpath("preflight-rerank-query.txt")
    .read_text(encoding="utf-8")
    .rstrip("\n")
)


def _vision_probe_png() -> bytes:
    image = Image.new("RGB", (_VISION_PROBE_SIZE, _VISION_PROBE_SIZE), (255, 0, 0))
    image.paste((0, 0, 255), (_VISION_PROBE_SIZE // 2, 0, _VISION_PROBE_SIZE, _VISION_PROBE_SIZE))
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


_VISION_PROBE_PNG = _vision_probe_png()
_VISION_PROBE_PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(_VISION_PROBE_PNG).decode(
    "ascii"
)


class ModelProtocolError(ValueError):
    """An OpenAI-compatible endpoint returned an unusable wire response."""


class OpenAICompatibleProbeClient:
    """Small real HTTP adapter used by deployment preflight."""

    def __init__(
        self,
        *,
        http: httpx.Client,
        config: OAMConfig | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        self._http = http
        self._config = config
        self._environment = dict(environment or {})
        self._embedding_admission = (
            configured_embedding_admission(config, self._environment) if config else None
        )

    def probe_chat(
        self, binding: ResolvedModelBinding, *, max_output_tokens: int
    ) -> ChatProbeOutput:
        path, headers, payload = generation_request(
            binding, "", _CHAT_PROBE_PROMPT, max_output_tokens
        )
        return self._probe_generation(binding, path, headers, payload)

    def probe_decision(self, binding: ResolvedModelBinding) -> DecisionResult:
        questions = {
            "color": DecisionQuestion(
                type="choice",
                instructions="Choose the color explicitly stated for the left block.",
                criteria={"red": "The left block is red.", "blue": "The left block is blue."},
            ),
            "positive": DecisionQuestion(type="noul", instructions="Is the left block red?"),
            "negative": DecisionQuestion(type="noul", instructions="Is the left block blue?"),
            "level": DecisionQuestion(
                type="score",
                instructions="How many of the two blocks are red?",
                criteria=["Zero blocks are red.", "One block is red.", "Two blocks are red."],
            ),
        }
        payload = decision_request(
            binding.model, "The left block is red. The right block is blue.", questions
        )
        result = parse_decision_response(
            self._post(binding, decision_path(binding.endpoint), payload), questions
        )
        logger.info(
            "model_preflight role=decision model=%s usage=%s",
            binding.model,
            result.usage.model_dump(),
        )
        return result

    def probe_embeddings(
        self, binding: ResolvedModelBinding, texts: tuple[str, ...]
    ) -> EmbeddingProbeOutput:
        if not texts:
            raise ModelProtocolError("embedding probe requires at least one input")
        if binding.protocol in {"gemini_embed_content", "kinfra_multimodal"}:
            if self._config is None:
                raise ModelProtocolError(
                    "multimodal embedding probe requires runtime configuration"
                )
            runtime = RuntimeModels(self._config, self._environment, self._http)
            timeout = self._config.model.attempt_timeout_seconds
            return EmbeddingProbeOutput(
                vectors=tuple(
                    vector
                    for _, batch in runtime.embedding_admission.text_batches(
                        texts, allow_trimming=True
                    )
                    for vector in runtime.embed(
                        batch, timeout_seconds=timeout, binding=binding
                    ).vectors
                )
            )
        admission = self._embedding_admission or embedding_admission(
            EmbeddingModelBinding(
                protocol="openai_compatible",
                model=binding.model,
                endpoint_env="UNUSED_EMBEDDING_URL",
                capabilities=binding.capabilities,
            ),
            TokenizerConfig(type="o200k_base"),
        )
        if self._config is not None and self._config.models.embedding is not None:
            admission = embedding_admission(
                self._config.models.embedding.model_copy(
                    update={"model": binding.model, "model_env": None}
                ),
                self._config.tokenizer,
                self._environment,
            )
        return EmbeddingProbeOutput(
            vectors=tuple(
                vector
                for _, batch in admission.text_batches(texts, allow_trimming=True)
                for vector in self._probe_compatible_embedding_batch(
                    binding, admission.prepare(batch)
                )
            )
        )

    def _probe_compatible_embedding_batch(
        self, binding: ResolvedModelBinding, texts: tuple[str, ...]
    ) -> tuple[tuple[float, ...], ...]:
        payload = {"model": binding.model, "input": list(texts)}
        body = self._post(binding, "/embeddings", payload)
        dimensions = self._config.index.embedding_dimensions if self._config is not None else None
        try:
            return _embedding_vectors(body, len(texts), dimensions)
        except ModelOutputError as exc:
            raise ModelProtocolError(
                f"embedding response has an invalid data shape ({exc})"
            ) from exc

    def probe_image_embeddings(self, binding: ResolvedModelBinding) -> EmbeddingProbeOutput:
        if self._config is None:
            raise ModelProtocolError("image embedding probe requires the runtime configuration")
        runtime = RuntimeModels(self._config, self._environment, self._http)
        embedded = runtime.embed(
            (ImageEmbeddingInput(_VISION_PROBE_PNG, 560, "title: Synthetic color page | text: "),),
            timeout_seconds=self._config.model.attempt_timeout_seconds,
            binding=binding,
        )
        return EmbeddingProbeOutput(vectors=embedded.vectors)

    def probe_vision(
        self, binding: ResolvedModelBinding, *, max_output_tokens: int
    ) -> VisionProbeOutput:
        path, headers, payload = generation_request(
            binding, "", _VISION_PROBE_PROMPT, max_output_tokens, _VISION_PROBE_PNG_DATA_URL
        )
        output = self._probe_generation(binding, path, headers, payload)
        return VisionProbeOutput(
            content=output.content,
            finish_reason=output.finish_reason,
            reasoning_content=output.reasoning_content,
        )

    def _probe_generation(
        self,
        binding: ResolvedModelBinding,
        path: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> ChatProbeOutput:
        body = normalize_generation(binding, self._post(binding, path, payload, headers=headers))
        usage = _usage(body.get("usage"))
        logger.info(
            "model_preflight protocol=%s role=%s model=%s input_tokens=%s cached_input_tokens=%s "
            "uncached_input_tokens=%s cache_creation_input_tokens=%s "
            "output_tokens=%s reasoning_tokens=%s",
            binding.protocol,
            binding.role,
            binding.model,
            usage.input_tokens,
            usage.cached_input_tokens,
            usage.uncached_input_tokens,
            usage.cache_creation_input_tokens,
            usage.output_tokens,
            usage.reasoning_tokens,
        )
        return self._chat_output(body)

    def probe_rerank(
        self, binding: ResolvedModelBinding, documents: tuple[str, ...]
    ) -> RerankProbeOutput:
        path, payload = rerank_request(binding, _RERANK_PROBE_QUERY, documents)
        body = self._post(binding, path, payload)
        try:
            scores = _rerank_scores(
                body, len(documents), native=binding.protocol == "dashscope_rerank"
            )
        except ModelOutputError as exc:
            raise ModelProtocolError("rerank response has an invalid results shape") from exc
        return RerankProbeOutput(scores=scores)

    def _post(
        self,
        binding: ResolvedModelBinding,
        path: str,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if headers is None:
            headers = {"content-type": "application/json"}
            if binding._api_key is not None:
                headers["authorization"] = f"Bearer {binding._api_key}"
        response = self._http.post(
            f"{binding.endpoint}{path}",
            headers=headers,
            json=payload,
        )
        response.raise_for_status()
        try:
            body = response.json()
        except ValueError as exc:
            raise ModelProtocolError("model endpoint did not return JSON") from exc
        if not isinstance(body, dict):
            raise ModelProtocolError("model endpoint returned a non-object JSON response")
        return body

    @staticmethod
    def _chat_output(body: dict[str, Any]) -> ChatProbeOutput:
        try:
            choices = body["choices"]
            if not isinstance(choices, list) or len(choices) != 1:
                raise TypeError
            choice = choices[0]
            message = choice["message"]
            if not isinstance(message, dict):
                raise TypeError
            content = message.get("content")
            reasoning_content = message.get("reasoning_content")
            finish_reason = choice.get("finish_reason")
        except (KeyError, IndexError, TypeError) as exc:
            raise ModelProtocolError("chat response has an invalid choices shape") from exc
        if message.get("refusal"):
            raise ModelProtocolError("chat response contains a refusal")
        if content is not None and not isinstance(content, str):
            raise ModelProtocolError("chat visible content must be a string or null")
        if reasoning_content is not None and not isinstance(reasoning_content, str):
            raise ModelProtocolError("chat reasoning content must be a string or null")
        if finish_reason is not None and not isinstance(finish_reason, str):
            raise ModelProtocolError("chat finish reason must be a string or null")
        return ChatProbeOutput(
            content=content,
            finish_reason=finish_reason,
            reasoning_content=reasoning_content,
        )
