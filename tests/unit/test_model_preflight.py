import base64
import json
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from oam.config import (
    EmbeddingModelBinding,
    ModelCapability,
    ModelsConfig,
    ReasoningEfforts,
    VLMModelBinding,
    load_config,
)
from oam.models.bindings import ResolvedModelBinding
from oam.models.client import OpenAICompatibleProbeClient
from oam.models.preflight import (
    EmbeddingProbeOutput,
    PreflightStatus,
    RerankProbeOutput,
    run_model_preflight,
)


@pytest.mark.parametrize(
    ("image_embedding", "image_vector", "limit", "text_requests"),
    [
        (False, None, {}, [2]),
        (True, [0.25, 0.75], {}, [2]),
        (True, [0.25], {}, [2]),
        (False, None, {"max_request_items": 1}, [1, 1]),
        (False, None, {"max_request_tokens": 9}, [1, 1]),
    ],
)
def test_preflight_checks_configured_png_embedding_over_the_same_endpoint(
    image_embedding, image_vector, limit, text_requests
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
            **limit,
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
            calls.append(len(body["input"]))
            vectors = [[0.1, 0.2]] * len(body["input"])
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
    assert calls == text_requests + (["image"] if image_embedding else [])
    assert ("image_embeddings:" in result.detail) is image_embedding
    assert report.runnable is (image_vector != [0.25])


@pytest.mark.parametrize("invalid", ["wrong-width", "zero", "error-envelope"])
def test_single_item_preflight_rejects_vectors_runtime_cannot_use(tmp_path, invalid):
    path = tmp_path / "operator.yaml"
    path.write_text(
        "index:\n  embedding_dimensions: 2\nmodels:\n  embedding:\n    max_request_items: 1\n"
    )
    config = load_config(path, environment={}).config
    env = {
        "OAM_EMBEDDING_URL": "https://embedding.example/v1",
        "OAM_EMBEDDING_KEY": "synthetic",
        "OAM_EMBEDDING_MODEL": "single-item-embedder",
    }

    def handler(request):
        assert len(json.loads(request.content)["input"]) == 1
        vector = {"wrong-width": [1.0], "zero": [0.0, 0.0]}.get(invalid, [1.0, 0.0])
        body = {"data": [{"index": 0, "embedding": vector}]}
        if invalid == "error-envelope":
            body["error"] = {"message": "the request was rejected"}
        return httpx.Response(200, json=body)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        report = run_model_preflight(
            config.models,
            env,
            OpenAICompatibleProbeClient(http=http, config=config, environment=env),
            required_roles=frozenset({"embedding"}),
        )

    assert not report.runnable


def _models() -> ModelsConfig:
    return ModelsConfig(
        vlm=VLMModelBinding(
            protocol="openai_chat",
            model="chat-model",
            endpoint_env="CHAT_URL",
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
    embedding: EmbeddingProbeOutput = EmbeddingProbeOutput(
        vectors=((0.25, -0.5, 0.75), (0.5, 0.0, -0.5))
    )
    rerank: RerankProbeOutput = RerankProbeOutput(scores=(0.1, 0.9))

    def probe_decision(self, binding: ResolvedModelBinding):
        raise AssertionError("disabled decision role must not be probed")

    def probe_embeddings(
        self, binding: ResolvedModelBinding, texts: tuple[str, ...]
    ) -> EmbeddingProbeOutput:
        return self.embedding

    def probe_image_embeddings(self, binding: ResolvedModelBinding) -> EmbeddingProbeOutput:
        raise AssertionError("disabled image embeddings must not be probed")

    def probe_rerank(
        self, binding: ResolvedModelBinding, documents: tuple[str, ...]
    ) -> RerankProbeOutput:
        return self.rerank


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


class TransportFailingProbeClient(FakeProbeClient):
    def probe_embeddings(
        self, binding: ResolvedModelBinding, texts: tuple[str, ...]
    ) -> EmbeddingProbeOutput:
        request = httpx.Request("POST", binding.endpoint)
        raise httpx.ConnectError("transport contained top-secret-key", request=request)


def test_preflight_redacts_embedding_transport_failure() -> None:
    report = run_model_preflight(
        _models(),
        {
            "CHAT_URL": "https://models.example.test/v1",
            "EMBEDDING_URL": "https://embeddings.example.test/v1",
        },
        TransportFailingProbeClient(),
    )

    extraction = next(result for result in report.roles if result.role == "extraction")
    embedding = next(result for result in report.roles if result.role == "embedding")
    assert extraction.status is PreflightStatus.PASSED
    assert embedding.status is PreflightStatus.FAILED
    assert "embeddings: model request failed: ConnectError" in embedding.detail
    assert "top-secret-key" not in str(report)
    assert report.runnable is False
