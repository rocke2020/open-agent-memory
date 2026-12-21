"""TokenHub fuses all content blocks in one request into one embedding."""

import json

import httpx
import pytest

from oam.config import ModelsConfig, load_config
from oam.models.client import OpenAICompatibleProbeClient
from oam.models.embedding_inputs import EmbeddingInputLimitError
from oam.models.preflight import PreflightStatus, run_model_preflight
from oam.models.runtime import ImageEmbeddingInput, ModelOutputError, RuntimeModels

ENV = {
    "OAM_EMBEDDING_MODEL": "operator-selected-model",
    "OAM_EMBEDDING_URL": "https://example.invalid/v1/",
    "OAM_EMBEDDING_KEY": "synthetic-key",
}


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "native.yaml"
    path.write_text(
        "index:\n  embedding_dimensions: 2048\n"
        "models:\n  embedding:\n"
        "    protocol: kinfra_multimodal\n    capabilities: [embeddings, image_embeddings]\n"
        "    max_request_items: 12\n"
    )
    return load_config(path).config


def response(vector):
    return httpx.Response(
        200,
        json={
            "data": [{"index": 0, "embedding": vector}],
            "usage": {
                "prompt_tokens": 284,
                "total_tokens": 284,
                "prompt_tokens_details": {"text_tokens": 28, "image_tokens": 256},
            },
        },
    )


def test_native_text_image_and_combined_requests_preserve_one_input(config):
    sent = []

    def serve(request):
        assert request.url == "https://example.invalid/v1/embeddings/multimodal"
        assert request.headers["authorization"] == "Bearer synthetic-key"
        sent.append(json.loads(request.content))
        return response([0.0] * 2047 + [1.0])

    with httpx.Client(transport=httpx.MockTransport(serve)) as http:
        models = RuntimeModels(config, ENV, http)
        png = b"\x89PNG\r\n\x1a\n"
        image = ImageEmbeddingInput(png, 560)
        text = "A full query, including the last word."
        models.embed((text,), timeout_seconds=2, preserve_input=True)
        models.embed((image,), timeout_seconds=2)
        result = models.embed((ImageEmbeddingInput(png, 560, "Caption"),), timeout_seconds=2)
        assert result.vectors == ((0.0,) * 2047 + (1.0,),)
        assert result.usage.image_tokens == 256
        assert result.usage.input_tokens == result.usage.total_tokens == 284
        for inputs in ((text, "other"), (image, text), (image, image)):
            with pytest.raises(EmbeddingInputLimitError):
                models.embed(inputs, timeout_seconds=2)
    block = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}
    assert sent == [
        {"model": ENV["OAM_EMBEDDING_MODEL"], "input": blocks}
        for blocks in (
            [{"type": "text", "text": text}],
            [block],
            [{"type": "text", "text": "Caption"}, block],
        )
    ]


@pytest.mark.parametrize("failure", ["short", "zero", "index", "error"])
def test_native_malformed_success_is_rejected_with_usage(config, failure):
    def serve(request):
        body = response([1.0] * 2048).json()
        row = body["data"][0]
        if failure == "short":
            row["embedding"].pop()
        elif failure == "zero":
            row["embedding"] = [0.0] * 2048
        elif failure == "index":
            row["index"] = 1
        else:
            body["error"] = {"message": "rejected"}
        return httpx.Response(200, json=body)

    with (
        httpx.Client(transport=httpx.MockTransport(serve)) as http,
        pytest.raises(ModelOutputError) as error,
    ):
        RuntimeModels(config, ENV, http).embed(("query",), timeout_seconds=2)
    assert error.value.usage.total_tokens == 284


def test_preflight_uses_native_path_for_each_independent_input(config):
    sent = []

    def serve(request):
        assert request.url.path == "/v1/embeddings/multimodal"
        sent.append([block["type"] for block in json.loads(request.content)["input"]])
        return response([0.5] * 2048)

    with httpx.Client(transport=httpx.MockTransport(serve)) as http:
        report = run_model_preflight(
            ModelsConfig(embedding=config.models.embedding),
            ENV,
            OpenAICompatibleProbeClient(http=http, config=config, environment=ENV),
            required_roles=frozenset({"embedding"}),
        )
    embedding = next(role for role in report.roles if role.role == "embedding")
    assert embedding.status == PreflightStatus.PASSED
    assert sent == [["text"], ["text"], ["text", "image_url"]]
