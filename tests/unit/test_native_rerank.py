import base64
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from oam.config import ModelsConfig, load_config
from oam.models.runtime import ModelDispatchUnavailable, ModelOutputError, RuntimeModels

NATIVE_PATH = "/services/rerank/text-rerank/text-rerank"
JPEG = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xd9").decode()
ENV = {"RANK_URL": "https://ranking.test/api/v1", "RANK_KEY": "synthetic-key"}


def configuration(protocol="dashscope_rerank"):
    base = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    models = ModelsConfig.model_validate(
        {
            "reranker": {
                "protocol": protocol,
                "model": "operator-selected-model",
                "endpoint_env": "RANK_URL",
                "api_key_env": "RANK_KEY",
                "capabilities": ["rerank"],
            }
        }
    )
    return base.model_copy(update={"models": models})


def response_body():
    return {
        "output": {
            "results": [
                {"index": 1, "relevance_score": 0.8},
                {"index": 0, "relevance_score": 0.2},
            ]
        },
        "usage": {"input_tokens": 12, "image_tokens": 5, "total_tokens": 12},
    }


@pytest.mark.parametrize("with_image", [False, True])
@pytest.mark.parametrize("full_endpoint", [False, True])
def test_native_rerank_preserves_order_wire_projection_and_image_usage(with_image, full_endpoint):
    def respond(request):
        assert str(request.url) == ENV["RANK_URL"] + NATIVE_PATH
        assert request.headers["authorization"] == "Bearer synthetic-key"
        assert 0 < request.extensions["timeout"]["read"] <= 1
        assert json.loads(request.content) == {
            "model": "operator-selected-model",
            "input": {
                "query": {"text": "complete original query"},
                "documents": [
                    {"text": "first page"},
                    {"text": "second page", **({"image": JPEG} if with_image else {})},
                ],
            },
            "parameters": {"top_n": 2, "return_documents": False},
        }
        body = response_body()
        body["usage"]["image_tokens"] = 5 if with_image else 0
        return httpx.Response(200, json=body)

    environment = {**ENV, "RANK_URL": ENV["RANK_URL"] + (NATIVE_PATH if full_endpoint else "")}
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        models = RuntimeModels(configuration(), environment, http)
        result = models.rerank(
            "complete original query",
            ("first page", "second page"),
            images=(None, JPEG) if with_image else None,
            timeout_seconds=1,
        )
    assert result.scores == (0.2, 0.8)
    assert result.usage.input_tokens == result.usage.total_tokens == 12
    assert result.usage.image_tokens == (5 if with_image else 0)
    assert result.usage.output_tokens == 0


@pytest.mark.parametrize("role", ["embedding", "vlm"])
def test_native_rerank_protocol_is_restricted_to_the_reranker_role(role):
    values = configuration().models.model_dump(mode="json")
    values[role] = values.pop("reranker")
    with pytest.raises(ValidationError):
        ModelsConfig.model_validate(values)


def test_native_rerank_accepts_separately_reported_image_input_tokens():
    body = response_body()
    body["usage"] = {"input_tokens": 251, "image_tokens": 1600, "total_tokens": 1851}
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=body))
    with httpx.Client(transport=transport) as http:
        models = RuntimeModels(configuration(), ENV, http)
        result = models.rerank("q", ("a", "b"), images=(None, JPEG), timeout_seconds=1)
    assert result.scores == (0.2, 0.8)
    assert result.usage.input_tokens == result.usage.total_tokens == 1851
    assert result.usage.image_tokens == 1600


def test_native_rerank_uses_reranker_capacity_and_skips_llm_permits():
    def no_permit(*args, **kwargs):
        pytest.fail("reranking used generation capacity")

    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=response_body())

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        models = RuntimeModels(
            configuration(), ENV, http, admission=SimpleNamespace(acquire_model=no_permit)
        )
        for _ in range(models.config.provider.llm_concurrency):
            assert models._llm_slots.acquire(blocking=False)
        try:
            assert models.rerank("q", ("a", "b"), timeout_seconds=0.1).scores == (0.2, 0.8)
        finally:
            for _ in range(models.config.provider.llm_concurrency):
                models._llm_slots.release()
        for _ in range(models.config.provider.rerank_concurrency):
            assert models._rerank_slots.acquire(blocking=False)
        try:
            with pytest.raises(ModelDispatchUnavailable):
                models.rerank("q", ("a", "b"), timeout_seconds=0.01)
        finally:
            for _ in range(models.config.provider.rerank_concurrency):
                models._rerank_slots.release()
    assert len(calls) == 1


@pytest.mark.parametrize(
    "results",
    [
        [],
        [{"index": 0, "relevance_score": 0.5}] * 2,
        [{"index": 0, "relevance_score": 0.5}, {"index": 2, "relevance_score": 0.5}],
        [{"index": False, "relevance_score": 0.5}, {"index": 1, "relevance_score": 0.5}],
        [{"index": 0, "relevance_score": True}, {"index": 1, "relevance_score": 0.5}],
        [{"index": 0, "relevance_score": "0.5"}, {"index": 1, "relevance_score": 0.5}],
        [{"index": 0, "relevance_score": -0.1}, {"index": 1, "relevance_score": 0.5}],
        [{"index": 0, "relevance_score": 1.1}, {"index": 1, "relevance_score": 0.5}],
        [{"index": 0, "relevance_score": float("nan")}, {"index": 1, "relevance_score": 0.5}],
    ],
)
def test_native_rerank_rejects_incomplete_or_invalid_scores_and_keeps_usage(results):
    body = response_body()
    body["output"]["results"] = results
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=json.dumps(body)))
    ) as http:
        models = RuntimeModels(configuration(), ENV, http)
        with pytest.raises(ModelOutputError) as failure:
            models.rerank("q", ("a", "b"), timeout_seconds=1)
    assert failure.value.usage.input_tokens == 12
    assert failure.value.usage.image_tokens == 5


@pytest.mark.parametrize(
    "images",
    [
        (JPEG,),
        (JPEG, None, None),
        (None, "https://remote.test/image.jpg"),
        (None, "data:image/png;base64,/9j/2Q=="),
        (None, "data:image/jpeg;base64,é"),
        (None, "data:image/jpeg;base64,"),
        (None, "data:image/jpeg;base64,bm90IGEganBlZw=="),
    ],
)
def test_native_rerank_rejects_invalid_images_before_dispatch(images):
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("invalid image was dispatched"))
    ) as http:
        models = RuntimeModels(configuration(), ENV, http)
        with pytest.raises(ValueError, match="image"):
            models.rerank("q", ("a", "b"), images=images, timeout_seconds=1)


def test_openai_rerank_rejects_images_instead_of_silently_dropping_them():
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("unsupported image was dispatched"))
    ) as http:
        models = RuntimeModels(configuration("openai_compatible"), ENV, http)
        with pytest.raises(ValueError, match="image"):
            models.rerank("q", ("a", "b"), images=(None, JPEG), timeout_seconds=1)


@pytest.mark.parametrize("full_endpoint", [False, True])
def test_native_rerank_preflight_uses_native_wire_and_orders_scores(full_endpoint):
    from oam.models.bindings import resolve_model_binding
    from oam.models.client import OpenAICompatibleProbeClient

    def respond(request):
        assert str(request.url) == ENV["RANK_URL"] + NATIVE_PATH
        assert request.headers["authorization"] == "Bearer synthetic-key"
        payload = json.loads(request.content)
        assert payload["model"] == "operator-selected-model"
        assert isinstance(payload["input"]["query"]["text"], str)
        assert payload["input"]["documents"] == [{"text": "first"}, {"text": "second"}]
        assert payload["parameters"] == {"top_n": 2, "return_documents": False}
        return httpx.Response(200, json=response_body())

    environment = {**ENV, "RANK_URL": ENV["RANK_URL"] + (NATIVE_PATH if full_endpoint else "")}
    binding = resolve_model_binding(configuration().models, "reranker", environment)
    assert binding is not None
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        result = OpenAICompatibleProbeClient(http=http).probe_rerank(binding, ("first", "second"))
    assert result.scores == (0.2, 0.8)


@pytest.mark.parametrize(
    "body",
    [
        {"results": [{"index": 0, "relevance_score": 0.5}]},
        {"output": None},
        {"output": {"results": []}},
        {"output": {"results": [{"index": 0, "relevance_score": 0.5}] * 2}},
        {"output": {"results": [{"index": False, "relevance_score": 0.5}]}},
        {"output": {"results": [{"index": 0, "relevance_score": "0.5"}]}},
        {"output": {"results": [{"index": 0, "relevance_score": True}]}},
        {"output": {"results": [{"index": 0, "relevance_score": 1.1}]}},
        {"output": {"results": [{"index": 0, "relevance_score": float("nan")}]}},
    ],
)
def test_native_rerank_preflight_rejects_malformed_response(body):
    from oam.models.bindings import resolve_model_binding
    from oam.models.client import ModelProtocolError, OpenAICompatibleProbeClient

    binding = resolve_model_binding(configuration().models, "reranker", ENV)
    assert binding is not None
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, content=json.dumps(body)))
        ) as http,
        pytest.raises(ModelProtocolError),
    ):
        OpenAICompatibleProbeClient(http=http).probe_rerank(binding, ("first",))
