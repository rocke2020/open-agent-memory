"""Bounded model requests for indexing and non-generative recall scoring."""

from __future__ import annotations

import base64
import logging
import math
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from copy import copy
from dataclasses import dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from threading import BoundedSemaphore, Event
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID, uuid4

import httpx
from pydantic import BaseModel, ConfigDict, SerializerFunctionWrapHandler, model_serializer

from oam.capacity import CapacityUnavailable, PostgresCapacity
from oam.config import MIN_GENERATION_OUTPUT_TOKENS, OAMConfig, ResourceConfig
from oam.models.bindings import ResolvedModelBinding, resolve_model_binding
from oam.models.embedding_inputs import EmbeddingInputLimitError, configured_embedding_admission
from oam.models.embedding_text import BUNDLED_GEMMA_MODEL, GEMMA_DOCUMENT_PREFIX, query_prefix
from oam.models.gemini_embeddings import gemini_embedding_request, normalize_gemini_embeddings
from oam.models.protocols import generation_request, normalize_generation, rerank_request
from oam.tokens import resolve_counter

if TYPE_CHECKING:
    from oam.models.decision import DecisionQuestion, DecisionResult

logger = logging.getLogger(__name__)


def retryable_model_http_error(error: BaseException) -> bool:
    return isinstance(error, httpx.TransportError) or (
        isinstance(error, httpx.HTTPStatusError)
        and (error.response.status_code == 429 or 500 <= error.response.status_code < 600)
    )


def retry_after_seconds(response: httpx.Response) -> int | float:
    value = response.headers.get("Retry-After", "").strip()
    if response.status_code not in {429, 503} or not value:
        return 0
    try:
        if value.isascii() and value.isdecimal():
            return int(value)
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
        return max(0, date.timestamp() - time.time())
    except (TypeError, ValueError, OverflowError):
        return 0


class ModelOutputError(ValueError):
    """A model response cannot be consumed as a valid runtime result."""

    def __init__(self, message: str, *, usage: Usage | None = None):
        super().__init__(message)
        self.usage = usage


class ModelOutputTooLongError(ModelOutputError):
    """The provider terminated generation at its completion-token limit."""


class ModelEmptyContentError(ModelOutputError):
    """Generation stopped with no visible answer, possibly after reasoning."""


class ModelEnvelopeError(ModelOutputError):
    """The provider returned a successful HTTP response with a broken JSON envelope."""


class FrozenResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Usage(FrozenResult):
    """Reported token totals; reasoning is a subset of completion, never an addend."""

    input_tokens: int | None = None
    image_tokens: int | None = None
    cached_input_tokens: int | None = None
    uncached_input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    reasoning_tokens: int | None = None
    coverage: Literal["complete", "partial", "unavailable"] = "unavailable"

    @model_serializer(mode="wrap")
    def serialize_usage(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        values = handler(self)
        if self.image_tokens is None:
            values.pop("image_tokens", None)
        return values


# A local refusal adds no provider usage fields when combined with other calls.
UNDISPATCHED_USAGE = Usage(
    input_tokens=0,
    cached_input_tokens=0,
    uncached_input_tokens=0,
    cache_creation_input_tokens=0,
    output_tokens=0,
    total_tokens=0,
    reasoning_tokens=0,
    coverage="complete",
)


class ModelDispatchUnavailable(httpx.ConnectTimeout):
    """Local model capacity expired before an HTTP request was sent."""

    def __init__(self, message: str, *, request: httpx.Request | None = None):
        super().__init__(message, request=request)
        self.usage = UNDISPATCHED_USAGE


class ModelResult(FrozenResult):
    content: str
    usage: Usage


class EmbeddingResult(FrozenResult):
    vectors: tuple[tuple[float, ...], ...]
    usage: Usage


@dataclass(frozen=True)
class ImageEmbeddingInput:
    png: bytes
    image_tokens: int
    text: str | None = None

    def __post_init__(self) -> None:
        if not self.png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("image embedding requires PNG bytes")
        if type(self.image_tokens) is not int or self.image_tokens <= 0:
            raise ValueError("image embedding requires a positive image-token budget")

    def message(self) -> dict[str, Any]:
        content: list[dict[str, Any]] = [{"type": "text", "text": self.text}] if self.text else []
        content.append({"type": "image_url", "image_url": {"url": self.data_url()}})
        return {"role": "user", "content": content}

    def data_url(self) -> str:
        return "data:image/png;base64," + base64.b64encode(self.png).decode("ascii")


class RerankResult(FrozenResult):
    scores: tuple[float, ...]
    usage: Usage


class RuntimeModels:
    def __init__(
        self,
        config: OAMConfig,
        environment: Mapping[str, str],
        http: httpx.Client,
        *,
        background: bool = False,
        admission: PostgresCapacity | None = None,
        stop_event: Event | None = None,
    ) -> None:
        self.config = config
        self._environment = dict(environment)
        self.embedding_query_prefix = query_prefix(config, self._environment)
        self.ingestion_counter = resolve_counter(config.tokenizer, self._environment)
        self.embedding_admission = configured_embedding_admission(config, self._environment)
        self._http = http
        self._background = background
        self._admission = admission
        self._stop_event = stop_event
        self._llm_slots = BoundedSemaphore(config.provider.llm_concurrency)
        self._embedding_slots = BoundedSemaphore(
            config.provider.embedding_concurrency
            - (config.provider.embedding_search_reserved if background else 0)
        )
        self._rerank_slots = BoundedSemaphore(config.provider.rerank_concurrency)

    def for_attempt(self, owner: UUID) -> RuntimeModels:
        """Share pools, limits and shutdown signals while isolating permit ownership."""
        if not self._background or not isinstance(self._admission, PostgresCapacity):
            return self
        bound = copy(self)
        bound._admission = copy(self._admission)
        bound._admission.owner_id = owner
        return bound

    def transcribe_audio(
        self, wav_bytes: bytes, *, resource: ResourceConfig, timeout_seconds: float
    ) -> dict[str, str | int]:
        from oam.resources.asr import asr_url, parse_asr_response
        from oam.resources.types import ResourceParseError

        endpoint = self._environment.get(resource.asr_endpoint_env, "").strip()
        api_key = self._environment.get(resource.asr_api_key_env, "").strip()
        if not endpoint or not api_key:
            raise ModelDispatchUnavailable("ASR requires a configured endpoint and API key")
        try:
            url = asr_url(endpoint)
        except ResourceParseError as exc:
            raise ModelDispatchUnavailable(str(exc)) from exc
        response = self._dispatch(
            "asr",
            "deepseek",
            {"Authorization": f"Bearer {api_key}"},
            timeout_seconds,
            lambda headers, remaining: self._http.post(
                url,
                headers=headers,
                files={"file": ("clip.wav", wav_bytes, "audio/wav")},
                timeout=remaining,
                follow_redirects=False,
            ),
        )
        try:
            return parse_asr_response(response)
        except ResourceParseError as exc:
            raise ModelOutputError(str(exc), usage=Usage()) from exc

    @property
    def decision_configured(self) -> bool:
        return resolve_model_binding(self.config.models, "decision", self._environment) is not None

    def decide(
        self,
        state: str,
        questions: dict[str, DecisionQuestion],
        *,
        timeout_seconds: float,
    ) -> DecisionResult:
        from oam.models.decision import (
            decision_path,
            decision_request,
            parse_decision_response,
        )

        binding = self._binding("decision", "decision")
        payload = decision_request(binding.model, state, questions)
        call_id = uuid4().hex
        body = self._post(
            binding, decision_path(binding.endpoint), payload, timeout_seconds, call_id=call_id
        )
        try:
            result = parse_decision_response(body, questions)
        except ModelOutputError as exc:
            logger.info(
                "model_result role=decision outcome=invalid model=%s call_id=%s usage=%s",
                binding.model,
                call_id,
                exc.usage.model_dump() if exc.usage else None,
            )
            raise
        logger.info(
            "model_result role=decision outcome=success model=%s call_id=%s questions=%d usage=%s",
            binding.model,
            call_id,
            len(questions),
            result.usage.model_dump(),
        )
        return result

    def generate(
        self,
        role: str,
        *,
        system: str,
        user: str,
        max_output_tokens: int | None,
        timeout_seconds: float,
        reasoning_effort: Literal["low", "high"] | None = None,
    ) -> ModelResult:
        if max_output_tokens is not None and (
            type(max_output_tokens) is not int or max_output_tokens < MIN_GENERATION_OUTPUT_TOKENS
        ):
            raise ValueError("generation output token limits must be at least 1024")
        if not system.strip() or not user.strip():
            raise ValueError("generation requires nonempty system and user content")
        binding = self._binding(role, "text").with_effort(reasoning_effort)
        path, headers, payload = generation_request(binding, system, user, max_output_tokens)
        call_id = uuid4().hex
        body = self._post(binding, path, payload, timeout_seconds, headers=headers, call_id=call_id)
        return self._generation_result(binding, body, call_id)

    def generate_vision(
        self,
        image: bytes,
        *,
        media_type: str,
        system: str,
        user: str,
        max_output_tokens: int | None,
        timeout_seconds: float,
        before_dispatch: Callable[[], None] | None = None,
    ) -> ModelResult:
        if max_output_tokens is not None and (
            type(max_output_tokens) is not int or max_output_tokens < MIN_GENERATION_OUTPUT_TOKENS
        ):
            raise ValueError("generation output token limits must be at least 1024")
        if not image or media_type not in {"image/png", "image/jpeg"}:
            raise ValueError("vision requires nonempty PNG or JPEG bytes")
        if not system.strip() or not user.strip():
            raise ValueError("vision requires nonempty system and user content")
        binding = self._binding("extraction", "vision")
        encoded = base64.b64encode(image).decode("ascii")
        image_url = f"data:{media_type};base64,{encoded}"
        path, headers, payload = generation_request(
            binding, system, user, max_output_tokens, image_url
        )
        call_id = uuid4().hex
        body = self._post(
            binding,
            path,
            payload,
            timeout_seconds,
            headers=headers,
            call_id=call_id,
            before_dispatch=before_dispatch,
        )
        return self._generation_result(binding, body, call_id)

    def _generation_result(
        self, binding: ResolvedModelBinding, body: dict[str, Any], call_id: str
    ) -> ModelResult:
        normalized = normalize_generation(binding, body)
        choices = normalized.get("choices")
        choice = (
            choices[0]
            if isinstance(choices, list) and choices and isinstance(choices[0], dict)
            else {}
        )
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        finish_reason = choice.get("finish_reason")
        if finish_reason not in (
            "stop",
            "length",
            "content_filter",
            "tool_calls",
            "function_call",
            "error",
        ):
            finish_reason = "unknown"
        reasoning = message.get("reasoning_content")
        reasoning_chars = (
            len(reasoning)
            if binding.protocol == "openai_chat" and isinstance(reasoning, str)
            else None
        )
        try:
            result = _generation_result(normalized)
        except ModelOutputError as exc:
            logger.error(
                "model_result protocol=%s role=%s outcome=%s finish_reason=%s "
                "completion_tokens=%s reasoning_chars=%s input_tokens=%s cached_input_tokens=%s "
                "uncached_input_tokens=%s cache_creation_input_tokens=%s model=%s call_id=%s "
                "reasoning_tokens=%s total_tokens=%s",
                binding.protocol,
                binding.role,
                type(exc).__name__,
                finish_reason,
                exc.usage.output_tokens if exc.usage else None,
                reasoning_chars,
                exc.usage.input_tokens if exc.usage else None,
                exc.usage.cached_input_tokens if exc.usage else None,
                exc.usage.uncached_input_tokens if exc.usage else None,
                exc.usage.cache_creation_input_tokens if exc.usage else None,
                binding.model,
                call_id,
                exc.usage.reasoning_tokens if exc.usage else None,
                exc.usage.total_tokens if exc.usage else None,
            )
            raise
        logger.info(
            "model_result protocol=%s role=%s outcome=success finish_reason=%s "
            "completion_tokens=%s reasoning_chars=%s input_tokens=%s cached_input_tokens=%s "
            "uncached_input_tokens=%s cache_creation_input_tokens=%s model=%s call_id=%s "
            "reasoning_tokens=%s total_tokens=%s",
            binding.protocol,
            binding.role,
            finish_reason,
            result.usage.output_tokens,
            reasoning_chars,
            result.usage.input_tokens,
            result.usage.cached_input_tokens,
            result.usage.uncached_input_tokens,
            result.usage.cache_creation_input_tokens,
            binding.model,
            call_id,
            result.usage.reasoning_tokens,
            result.usage.total_tokens,
        )
        return result

    def embed(
        self,
        inputs: tuple[str | ImageEmbeddingInput, ...],
        *,
        timeout_seconds: float,
        preserve_input: bool = False,
        legacy_passage_format: bool = False,
        binding: ResolvedModelBinding | None = None,
    ) -> EmbeddingResult:
        """Return one vector per text or image input, in input order."""
        texts = tuple(item for item in inputs if isinstance(item, str))
        images = tuple(item for item in inputs if isinstance(item, ImageEmbeddingInput))
        if len(texts) + len(images) != len(inputs):
            raise EmbeddingInputLimitError("embedding requires text or image inputs")
        admission = self.embedding_admission
        if texts or not images:
            if preserve_input:
                admission.validate(texts)
            else:
                texts = admission.prepare(texts)

        capability = "image_embeddings" if images else "embeddings"
        if binding is None:
            binding = self._binding("embedding", capability)
        elif binding.role != "embedding" or capability not in binding.capabilities:
            raise ValueError(f"embedding binding requires {capability} capability")
        if images:
            admission.validate_token_counts(
                tuple(admission.counter.count(text) for text in texts)
                + tuple(
                    image.image_tokens + admission.counter.count(image.text or "")
                    for image in images
                )
            )
        path = "/embeddings"
        headers = None
        native_gemini = binding.protocol == "gemini_embed_content"
        if native_gemini:
            prepared = iter(texts)
            ordered_inputs = tuple(
                item if isinstance(item, ImageEmbeddingInput) else next(prepared) for item in inputs
            )
            path, headers, payload = gemini_embedding_request(
                binding, ordered_inputs, self.config.index.embedding_dimensions
            )
        elif binding.protocol == "kinfra_multimodal":
            if len(inputs) != 1:
                raise EmbeddingInputLimitError("multimodal embedding requires one input")
            path = "/embeddings/multimodal"
            blocks = (
                images[0].message()["content"] if images else [{"type": "text", "text": texts[0]}]
            )
            payload = {"input": blocks}
        elif not images:
            if legacy_passage_format and binding.model == BUNDLED_GEMMA_MODEL:
                # The previous bundled encoder formatted these inputs after runtime admission.
                texts = tuple(
                    text if text.startswith(("task: ", "title: ")) else GEMMA_DOCUMENT_PREFIX + text
                    for text in texts
                )
            payload = {"input": list(texts)}
        elif len(inputs) == 1:
            # Existing image-capable endpoints accept the single-image messages envelope.
            image = images[0]
            payload = {"messages": [image.message()], "image_tokens": image.image_tokens}
        else:
            image_tokens = images[0].image_tokens
            if any(image.image_tokens != image_tokens for image in images):
                raise EmbeddingInputLimitError(
                    "embedding batch requires one shared image-token budget"
                )
            prepared = iter(texts)
            payload = {
                "input": [
                    item.message() if isinstance(item, ImageEmbeddingInput) else next(prepared)
                    for item in inputs
                ],
                "image_tokens": image_tokens,
            }
        if not native_gemini:
            payload = {"model": binding.model, **payload}
        body = self._post(binding, path, payload, timeout_seconds, headers=headers)
        if native_gemini:
            body = normalize_gemini_embeddings(body)
        raw_usage = body.get("usage")
        if binding.protocol == "kinfra_multimodal" and isinstance(raw_usage, dict):
            details = raw_usage.get("prompt_tokens_details")
            if isinstance(details, dict) and "image_tokens" in details:
                raw_usage = {**raw_usage, "image_tokens": details["image_tokens"]}
        usage = _usage(raw_usage, generates=False)
        try:
            vectors = _embedding_vectors(body, len(inputs), self.config.index.embedding_dimensions)
        except ModelOutputError as exc:
            raise ModelOutputError(str(exc), usage=usage) from exc
        return EmbeddingResult(vectors=vectors, usage=usage)

    def rerank(
        self,
        query: str,
        documents: tuple[str, ...],
        *,
        timeout_seconds: float,
        images: tuple[str | None, ...] | None = None,
    ) -> RerankResult:
        _require_texts(documents)
        if not query.strip():
            raise ValueError("reranking query cannot be empty")
        binding = self._binding("reranker", "rerank")
        native = binding.protocol == "dashscope_rerank"
        if images is not None:
            if not native or len(images) != len(documents):
                raise ValueError("rerank images require the native protocol and aligned documents")
            prefix = "data:image/jpeg;base64,"
            for image in images:
                if image is None:
                    continue
                if not isinstance(image, str) or not image.startswith(prefix):
                    raise ValueError("rerank image must be an inline JPEG")
                try:
                    content = base64.b64decode(image[len(prefix) :], validate=True)
                except ValueError as exc:
                    raise ValueError("rerank image contains invalid base64") from exc
                if not content.startswith(b"\xff\xd8"):
                    raise ValueError("rerank image must contain JPEG bytes")
        path, payload = rerank_request(binding, query, documents, images)
        body = self._post(
            binding,
            path,
            payload,
            timeout_seconds,
        )
        usage = _usage(body.get("usage"), generates=False, separate_image_input=native)
        try:
            scores = _rerank_scores(body, len(documents), native=native)
        except ModelOutputError as exc:
            raise ModelOutputError(str(exc), usage=usage) from exc
        return RerankResult(scores=scores, usage=usage)

    def _binding(self, role: str, capability: str) -> ResolvedModelBinding:
        binding = resolve_model_binding(self.config.models, role, self._environment)
        if binding is None:
            raise ValueError(f"model role {role!r} is not configured")
        if capability not in binding.capabilities:
            raise ValueError(f"model role {role!r} does not provide {capability}")
        return binding

    def _post(
        self,
        binding: ResolvedModelBinding,
        path: str,
        payload: dict[str, Any],
        timeout_seconds: float,
        *,
        headers: dict[str, str] | None = None,
        call_id: str | None = None,
        before_dispatch: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if headers is None:
            headers = {"content-type": "application/json"}
            if binding._api_key is not None:
                headers["authorization"] = f"Bearer {binding._api_key}"
        response = self._dispatch(
            binding.role,
            binding.protocol,
            headers,
            timeout_seconds,
            lambda headers, remaining: self._http.post(
                f"{binding.endpoint}{path}", headers=headers, json=payload, timeout=remaining
            ),
            call_id=call_id,
            before_dispatch=before_dispatch,
        )
        response.raise_for_status()
        try:
            body = response.json()
        except ValueError as exc:
            reason = "model endpoint returned invalid JSON"
            cause = exc
        else:
            if isinstance(body, dict):
                return body
            reason = "model endpoint returned a non-object response"
            cause = None
        logger.error(
            "model_result protocol=%s role=%s outcome=invalid_response reason=%s call_id=%s",
            binding.protocol,
            binding.role,
            reason,
            call_id,
        )
        raise ModelEnvelopeError(reason, usage=Usage()) from cause

    def _dispatch(
        self,
        role: str,
        protocol: str,
        headers: dict[str, str],
        timeout_seconds: float,
        send: Callable[[dict[str, str], float], httpx.Response],
        *,
        call_id: str | None = None,
        before_dispatch: Callable[[], None] | None = None,
    ) -> httpx.Response:
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("model timeout must be positive and finite")
        deadline = time.monotonic() + timeout_seconds
        kind = "embedding" if role == "embedding" else "llm"
        slots = (
            self._rerank_slots
            if role == "reranker"
            else self._embedding_slots
            if kind == "embedding"
            else self._llm_slots
        )
        acquired = False
        permit = None
        sent = False

        def remaining_time():
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (self._stop_event is not None and self._stop_event.is_set()):
                raise ModelDispatchUnavailable("model dispatch deadline expired or worker stopped")
            return remaining

        try:
            if not slots.acquire(timeout=remaining_time()):
                raise ModelDispatchUnavailable("model capacity wait expired before dispatch")
            acquired = True
            if self._admission is not None and role != "reranker":
                permit = self._admission.acquire_model(
                    kind, background=self._background, timeout=remaining_time()
                )
                permit.dispatched()
                headers["X-Request-ID"] = str(permit.permit_id)
            remaining = remaining_time()
            if before_dispatch is not None:
                before_dispatch()
                remaining = remaining_time()
            started = time.monotonic()
            try:
                sent = True
                response = send(headers, remaining)
            except httpx.TransportError as exc:
                logger.error(
                    "model_dispatch protocol=%s role=%s outcome=%s duration_ms=%.0f call_id=%s "
                    "local_call_finished=true response_usage=unknown",
                    protocol,
                    role,
                    type(exc).__name__,
                    (time.monotonic() - started) * 1000,
                    call_id,
                )
                if permit is not None:
                    permit.complete()
                raise
            except BaseException as exc:
                logger.info(
                    "model_dispatch protocol=%s role=%s outcome=%s duration_ms=%.0f call_id=%s",
                    protocol,
                    role,
                    type(exc).__name__,
                    (time.monotonic() - started) * 1000,
                    call_id,
                )
                if permit is not None:
                    permit.uncertain()
                raise
            else:
                logger.log(
                    logging.INFO if response.is_success else logging.ERROR,
                    "model_dispatch protocol=%s role=%s status=%s duration_ms=%.0f call_id=%s",
                    protocol,
                    role,
                    response.status_code,
                    (time.monotonic() - started) * 1000,
                    call_id,
                )
                if permit is not None:
                    permit.complete()
        except CapacityUnavailable as exc:
            if not sent:
                raise ModelDispatchUnavailable(str(exc)) from exc
            raise
        finally:
            try:
                if permit is not None and not sent:
                    with suppress(CapacityUnavailable):
                        permit.complete()
            finally:
                if acquired:
                    slots.release()
        return response


def _generation_result(body: dict[str, Any]) -> ModelResult:
    usage = _usage(body.get("usage"))
    if body.get("error") is not None:
        raise ModelOutputError(
            "provider rejected generation or returned unsupported output", usage=usage
        )
    choices = body.get("choices")
    # A malformed sibling cannot turn an explicit rejection into a retry.
    if isinstance(choices, list):
        for item in choices:
            if not isinstance(item, dict):
                continue
            message = item.get("message")
            if isinstance(message, dict) and (
                message.get("refusal") or message.get("tool_calls") or message.get("function_call")
            ):
                raise ModelOutputError("generation returned a refusal or tool call", usage=usage)
            if item.get("finish_reason") not in (None, "stop", "length"):
                raise ModelOutputError("generation did not stop normally", usage=usage)
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise ModelEnvelopeError("generation requires one response choice", usage=usage)
    choice = choices[0]
    finish = choice.get("finish_reason")
    if finish == "length":
        raise ModelOutputTooLongError("generation reached its completion-token limit", usage=usage)
    message = choice.get("message")
    if not isinstance(message, dict):
        raise ModelEnvelopeError("generation has no message object", usage=usage)
    if finish is None:
        raise ModelEnvelopeError("generation has no finish reason", usage=usage)
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise ModelEnvelopeError("generation content must be text or null", usage=usage)
    if content is None or not content.strip():
        reasoning = message.get("reasoning_content")
        if reasoning is not None and not isinstance(reasoning, str):
            raise ModelEnvelopeError("generation reasoning must be text or null", usage=usage)
        if "content" not in message and not (reasoning or "").strip():
            raise ModelEnvelopeError("generation message has no content field", usage=usage)
        raise ModelEmptyContentError("generation stopped with empty content", usage=usage)
    return ModelResult(content=content, usage=usage)


def _require_texts(texts: tuple[str, ...]) -> None:
    if not texts or any(not isinstance(text, str) or not text.strip() for text in texts):
        raise ValueError("model input requires nonempty text items")


def _finite_number(value: object) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ModelOutputError("model scores and vectors must contain finite numbers")
    return float(value)


def _indexed(raw: object, count: int) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw, list) or len(raw) != count:
        raise ModelOutputError("model response has the wrong item count")
    indexed: dict[int, dict[str, Any]] = {}
    for item in raw:
        if not isinstance(item, dict):
            raise ModelOutputError("model response items must be objects")
        index = item.get("index")
        if type(index) is not int or not 0 <= index < count or index in indexed:
            raise ModelOutputError("model response requires unique in-range integer indices")
        indexed[index] = item
    return tuple(indexed[index] for index in range(count))


def _embedding_vectors(
    body: dict[str, Any], count: int, dimensions: int | None
) -> tuple[tuple[float, ...], ...]:
    if body.get("error") is not None:
        raise ModelOutputError("provider rejected embedding")
    vectors = []
    for item in _indexed(body.get("data"), count):
        raw = item.get("embedding")
        if not isinstance(raw, list) or (dimensions is not None and len(raw) != dimensions):
            raise ModelOutputError("embedding dimension differs from configured dimension")
        vector = tuple(_finite_number(value) for value in raw)
        if not any(vector):
            raise ModelOutputError("zero embedding cannot support cosine retrieval")
        vectors.append(vector)
    return tuple(vectors)


def _usage(raw: object, *, generates: bool = True, separate_image_input: bool = False) -> Usage:
    if raw is None or raw == {}:
        return Usage()
    if not isinstance(raw, dict):
        raise ModelOutputError("usage must be an object")

    def count(value: object) -> int | None:
        if value is None:
            return None
        if type(value) is not int or value < 0:
            raise ModelOutputError("usage counts must be nonnegative integers")
        return value

    input_tokens = count(raw.get("prompt_tokens", raw.get("input_tokens")))
    image_tokens = count(raw.get("image_tokens"))
    output_tokens = count(raw.get("completion_tokens", raw.get("output_tokens")))
    if not generates and output_tokens is None:
        output_tokens = 0
    total_tokens = count(raw.get("total_tokens"))
    if (
        separate_image_input
        and image_tokens
        and input_tokens is not None
        and output_tokens is not None
        and total_tokens == input_tokens + image_tokens + output_tokens
    ):
        input_tokens += image_tokens
    input_details = raw.get("prompt_tokens_details", raw.get("input_tokens_details"))
    if input_details is not None and not isinstance(input_details, dict):
        raise ModelOutputError("input token details must be an object")
    cached = count(raw.get("cached_input_tokens"))
    uncached = count(raw.get("uncached_input_tokens"))
    cache_creation = count(raw.get("cache_creation_input_tokens"))
    if cached is None and isinstance(input_details, dict):
        cached = count(input_details.get("cached_tokens"))
        if cached is not None and input_tokens is not None:
            if cached > input_tokens:
                raise ModelOutputError("cached tokens exceed input tokens")
            uncached = input_tokens - cached
    if input_tokens is not None and cached is not None and cached > input_tokens:
        raise ModelOutputError("cached tokens exceed input tokens")
    details = raw.get("completion_tokens_details", raw.get("output_tokens_details"))
    if details is None:
        details = {}
    if not isinstance(details, dict):
        raise ModelOutputError("completion token details must be an object")
    reasoning_tokens = count(details.get("reasoning_tokens", raw.get("reasoning_tokens")))
    if input_tokens is not None and output_tokens is not None:
        combined = input_tokens + output_tokens
        if total_tokens is not None and total_tokens != combined:
            raise ModelOutputError("usage total conflicts with input plus output")
        total_tokens = combined
    if (
        reasoning_tokens is not None
        and output_tokens is not None
        and reasoning_tokens > output_tokens
    ):
        raise ModelOutputError("reasoning tokens exceed completion tokens")
    available = (input_tokens, output_tokens, total_tokens)
    coverage = "complete" if all(value is not None for value in available) else "partial"
    return Usage(
        input_tokens=input_tokens,
        image_tokens=image_tokens,
        cached_input_tokens=cached,
        uncached_input_tokens=uncached,
        cache_creation_input_tokens=cache_creation,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        reasoning_tokens=reasoning_tokens,
        coverage=coverage,
    )


def _rerank_scores(body: dict[str, Any], count: int, *, native: bool) -> tuple[float, ...]:
    output = body.get("output") if native else body
    if not isinstance(output, dict):
        raise ModelOutputError("rerank response has invalid output")
    ordered = _indexed(output.get("results"), count)
    scores = tuple(_finite_number(item.get("relevance_score")) for item in ordered)
    if native and any(not 0 <= score <= 1 for score in scores):
        raise ModelOutputError("native rerank scores must be between zero and one")
    return scores
