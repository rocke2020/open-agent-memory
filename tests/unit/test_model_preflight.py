import base64
import json
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest

from oam.config import (
    EmbeddingModelBinding,
    ModelBinding,
    ModelCapability,
    ModelsConfig,
    ReasoningEfforts,
    load_config,
)
from oam.models.bindings import ResolvedModelBinding
from oam.models.client import OpenAICompatibleProbeClient
from oam.models.preflight import (
    ChatProbeOutput,
    EmbeddingProbeOutput,
    PreflightStatus,
    RerankProbeOutput,
    VisionProbeOutput,
    run_model_preflight,
)


@pytest.mark.parametrize(
    ("image_embedding", "image_vector"),
    [(False, None), (True, [0.25, 0.75]), (True, [0.25])],
)
def test_preflight_checks_configured_png_embedding_over_the_same_endpoint(
    image_embedding, image_vector
):
    embedding = EmbeddingModelBinding.model_validate(
        {
            "protocol": "openai_compatible",
            "model": "synthetic-embedder",
            "endpoint_env": "EMBEDDING_URL",
            "api_key_env": "EMBEDDING_KEY",
            "capabilities": ["embeddings", "image_embeddings"]
            if image_embedding
            else ["embeddings"],
        }
    )
    models = ModelsConfig(embedding=embedding)
    base = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    config = base.model_copy(
        update={
            "models": models,
            "index": base.index.model_copy(update={"embedding_dimensions": 2}),
        }
    )
    environment = {"EMBEDDING_URL": "https://embedding.example/v1", "EMBEDDING_KEY": "synthetic"}
    calls = []

    def handler(request):
        assert str(request.url) == "https://embedding.example/v1/embeddings"
        assert request.headers["authorization"] == "Bearer synthetic"
        body = json.loads(request.content)
        assert body["model"] == "synthetic-embedder"
        if "input" in body:
            calls.append("text")
            assert len(body["input"]) == 2
            vectors = [[0.1, 0.2], [0.3, 0.4]]
        else:
            calls.append("image")
            assert image_embedding and body["image_tokens"] == 560
            [message] = body["messages"]
            [caption, image] = message["content"]
            assert caption["text"].startswith("title: ") and caption["text"].endswith(" | text: ")
            assert base64.b64decode(image["image_url"]["url"].split(",", 1)[1]).startswith(
                b"\x89PNG"
            )
            vectors = [image_vector]
        return httpx.Response(
            200, json={"data": [{"index": i, "embedding": v} for i, v in enumerate(vectors)]}
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        report = run_model_preflight(
            models,
            environment,
            OpenAICompatibleProbeClient(
                http=http, config=config, environment={"EMBEDDING_URL": "https://other.example/v1"}
            ),
            required_roles=frozenset({"embedding"}),
        )
    result = next(role for role in report.roles if role.role == "embedding")
    assert calls == (["text", "image"] if image_embedding else ["text"])
    assert ("image_embeddings:" in result.detail) is image_embedding
    assert report.runnable is (image_vector != [0.25])


def _models() -> ModelsConfig:
    return ModelsConfig(
        vlm=ModelBinding(
            protocol="openai_chat",
            model="chat-model",
            endpoint_env="CHAT_URL",
            capabilities=frozenset({ModelCapability.TEXT, ModelCapability.VISION}),
        ),
        embedding=EmbeddingModelBinding(
            protocol="openai_compatible",
            model="embedding-model",
            endpoint_env="EMBEDDING_URL",
            capabilities=frozenset({ModelCapability.EMBEDDINGS}),
        ),
        reasoning_effort=ReasoningEfforts(
            extraction="low",
            insights="low",
            abstract="low",
            profile="low",
        ),
    )


@dataclass
class FakeProbeClient:
    chat: ChatProbeOutput = ChatProbeOutput(
        content='{"ok": true, "message": "visible capability probe"}',
        finish_reason="stop",
    )
    embedding: EmbeddingProbeOutput = EmbeddingProbeOutput(
        vectors=((0.25, -0.5, 0.75), (0.5, 0.0, -0.5))
    )
    vision: VisionProbeOutput = VisionProbeOutput(
        content='{"left":"red","right":"blue"}',
        finish_reason="stop",
    )
    rerank: RerankProbeOutput = RerankProbeOutput(scores=(0.1, 0.9))
    requested_output_tokens: list[int] = field(default_factory=list)

    def probe_decision(self, binding: ResolvedModelBinding):
        raise AssertionError("disabled decision role must not be probed")

    def probe_chat(
        self, binding: ResolvedModelBinding, *, max_output_tokens: int
    ) -> ChatProbeOutput:
        self.requested_output_tokens.append(max_output_tokens)
        return self.chat

    def probe_embeddings(
        self, binding: ResolvedModelBinding, texts: tuple[str, ...]
    ) -> EmbeddingProbeOutput:
        return self.embedding

    def probe_image_embeddings(self, binding: ResolvedModelBinding) -> EmbeddingProbeOutput:
        raise AssertionError("disabled image embeddings must not be probed")

    def probe_vision(
        self, binding: ResolvedModelBinding, *, max_output_tokens: int
    ) -> VisionProbeOutput:
        self.requested_output_tokens.append(max_output_tokens)
        return self.vision

    def probe_rerank(
        self, binding: ResolvedModelBinding, documents: tuple[str, ...]
    ) -> RerankProbeOutput:
        return self.rerank


def test_preflight_probes_every_required_role_and_never_reports_credentials() -> None:
    client = FakeProbeClient()
    report = run_model_preflight(
        _models(),
        {
            "CHAT_URL": "https://models.example.test/v1",
            "EMBEDDING_URL": "https://embeddings.example.test/v1",
        },
        client,
    )

    assert report.runnable is True
    assert {result.role for result in report.roles if result.status is PreflightStatus.PASSED} == {
        "abstract",
        "embedding",
        "extraction",
        "insights",
        "profile",
    }
    assert all(limit >= 1_024 for limit in client.requested_output_tokens)
    assert "credential" not in str(report).lower()


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (ChatProbeOutput(content="", finish_reason="stop"), "empty visible content"),
        (
            ChatProbeOutput(
                content=None,
                reasoning_content="internal reasoning only",
                finish_reason="stop",
            ),
            "reasoning-only",
        ),
        (
            ChatProbeOutput(content='{"ok": true}', finish_reason="length"),
            "length termination",
        ),
        (ChatProbeOutput(content="not-json", finish_reason="stop"), "malformed JSON"),
    ],
)
def test_chat_preflight_rejects_unusable_visible_output(
    response: ChatProbeOutput, reason: str
) -> None:
    report = run_model_preflight(
        _models(),
        {
            "CHAT_URL": "https://models.example.test/v1",
            "EMBEDDING_URL": "https://embeddings.example.test/v1",
        },
        FakeProbeClient(chat=response),
    )

    extraction = next(result for result in report.roles if result.role == "extraction")
    assert extraction.status is PreflightStatus.FAILED
    assert reason in extraction.detail
    assert report.runnable is False


@pytest.mark.parametrize(
    ("vectors", "reason"),
    [
        ((), "no vectors"),
        (((0.1, 0.2), (0.3,)), "inconsistent dimensions"),
        (((0.1, float("nan")), (0.3, 0.4)), "non-finite"),
    ],
)
def test_embedding_preflight_rejects_invalid_vectors(
    vectors: tuple[tuple[float, ...], ...], reason: str
) -> None:
    report = run_model_preflight(
        _models(),
        {
            "CHAT_URL": "https://models.example.test/v1",
            "EMBEDDING_URL": "https://embeddings.example.test/v1",
        },
        FakeProbeClient(embedding=EmbeddingProbeOutput(vectors=vectors)),
    )

    embedding = next(result for result in report.roles if result.role == "embedding")
    assert embedding.status is PreflightStatus.FAILED
    assert reason in embedding.detail


@pytest.mark.parametrize(
    "response",
    [
        VisionProbeOutput(content="", finish_reason="stop"),
        VisionProbeOutput(content="image", finish_reason="length"),
        VisionProbeOutput(content="I cannot see images.", finish_reason="stop"),
        VisionProbeOutput(content="A generic description of an image.", finish_reason="stop"),
        VisionProbeOutput(content='{"left":"blue","right":"red"}', finish_reason="stop"),
    ],
)
def test_vision_preflight_requires_meaningful_complete_visible_output(
    response: VisionProbeOutput,
) -> None:
    report = run_model_preflight(
        _models(),
        {
            "CHAT_URL": "https://models.example.test/v1",
            "EMBEDDING_URL": "https://embeddings.example.test/v1",
        },
        FakeProbeClient(vision=response),
    )

    vision = next(result for result in report.roles if result.role == "extraction")
    assert vision.status is PreflightStatus.FAILED


@pytest.mark.parametrize("capability", ["chat", "vision"])
@pytest.mark.parametrize(
    ("finish_reason", "refusal", "reason"),
    [("content_filter", None, "content_filter"), ("stop", "I cannot comply.", "refusal")],
)
def test_preflight_rejects_filtered_or_refused_wire_output(
    capability: str, finish_reason: str, refusal: str | None, reason: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": 0, "embedding": [0.1, 0.2]},
                        {"index": 1, "embedding": [0.3, 0.4]},
                    ]
                },
            )
        vision = isinstance(json.loads(request.content)["messages"][-1]["content"], list)
        filtered = vision == (capability == "vision")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": finish_reason if filtered else "stop",
                        "message": {
                            "content": (
                                '{"left":"red","right":"blue"}' if vision else '{"ok":true}'
                            ),
                            "refusal": refusal if filtered else None,
                        },
                    }
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        report = run_model_preflight(
            _models(),
            {
                "CHAT_URL": "https://models.example.test/v1",
                "EMBEDDING_URL": "https://embeddings.example.test/v1",
            },
            OpenAICompatibleProbeClient(http=http),
        )

    result = next(result for result in report.roles if result.role == "extraction")
    assert result.status is PreflightStatus.FAILED
    assert reason in result.detail
    assert report.runnable is False


@dataclass
class TransportFailingProbeClient(FakeProbeClient):
    probed_capabilities: list[str] = field(default_factory=list)

    def probe_chat(
        self, binding: ResolvedModelBinding, *, max_output_tokens: int
    ) -> ChatProbeOutput:
        self.probed_capabilities.append("chat")
        request = httpx.Request("POST", binding.endpoint)
        raise httpx.ConnectError("transport contained top-secret-key", request=request)

    def probe_embeddings(
        self, binding: ResolvedModelBinding, texts: tuple[str, ...]
    ) -> EmbeddingProbeOutput:
        self.probed_capabilities.append("embeddings")
        return super().probe_embeddings(binding, texts)

    def probe_vision(
        self, binding: ResolvedModelBinding, *, max_output_tokens: int
    ) -> VisionProbeOutput:
        self.probed_capabilities.append("vision")
        return super().probe_vision(binding, max_output_tokens=max_output_tokens)


def test_transport_failure_is_redacted_per_role_and_later_probes_continue() -> None:
    client = TransportFailingProbeClient()

    report = run_model_preflight(
        _models(),
        {
            "CHAT_URL": "https://models.example.test/v1",
            "EMBEDDING_URL": "https://embeddings.example.test/v1",
        },
        client,
    )

    extraction = next(result for result in report.roles if result.role == "extraction")
    embedding = next(result for result in report.roles if result.role == "embedding")
    assert extraction.status is PreflightStatus.FAILED
    assert "text: model request failed: ConnectError" in extraction.detail
    assert "vision: visible image colors correctly identified" in extraction.detail
    assert "top-secret-key" not in str(report)
    assert embedding.status is PreflightStatus.PASSED
    assert "embeddings" in client.probed_capabilities
    assert "vision" in client.probed_capabilities


def test_disabled_feature_role_failure_does_not_block_required_preflight() -> None:
    class ProfileFailingProbeClient(FakeProbeClient):
        def probe_chat(self, binding, *, max_output_tokens):
            if binding.role == "profile":
                raise ValueError("Profile probe failed")
            return super().probe_chat(binding, max_output_tokens=max_output_tokens)

    report = run_model_preflight(
        _models(),
        {
            "CHAT_URL": "https://models.example.test/v1",
            "EMBEDDING_URL": "https://embeddings.example.test/v1",
        },
        ProfileFailingProbeClient(),
        required_roles=frozenset({"extraction", "embedding", "abstract"}),
    )

    profile = next(result for result in report.roles if result.role == "profile")
    assert profile.status is PreflightStatus.FAILED
    assert report.runnable is True
