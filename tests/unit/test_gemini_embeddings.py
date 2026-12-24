"""Native Gemini embeddings keep independent text and image inputs separate."""

import json

import httpx
import pytest

from oam.config import ModelsConfig, load_config
from oam.models.client import OpenAICompatibleProbeClient
from oam.models.preflight import PreflightStatus, run_model_preflight
from oam.models.runtime import ImageEmbeddingInput, ModelOutputError, RuntimeModels

ENV = {
    "OAM_EMBEDDING_MODEL": "models/selected-embedder",
    "OAM_EMBEDDING_URL": "https://gemini.example.test/v1beta",
    "OAM_EMBEDDING_KEY": "synthetic-key",
}
PATH = "/v1beta/models/selected-embedder:batchEmbedContents"
PNG = b"\x89PNG\r\n\x1a\n"


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "gemini.yaml"
    path.write_text(
        "index:\n  embedding_dimensions: 2\n"
        "models:\n  embedding:\n"
        "    protocol: gemini_embed_content\n"
        "    capabilities: [embeddings, image_embeddings]\n",
        encoding="utf-8",
    )
    return load_config(path, environment={}).config


def test_gemini_embed_keeps_batch_items_in_input_order(config):
    def serve(request):
        assert request.url.path == PATH
        assert request.headers["x-goog-api-key"] == "synthetic-key"
        assert "authorization" not in request.headers
        body = json.loads(request.content)
        image_part = {"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo="}}
        expected_parts = [
            [{"text": "first"}],
            [{"text": "Caption"}, image_part],
            [{"text": "last"}],
            [image_part],
        ]
        assert body == {
            "requests": [
                {
                    "model": "models/selected-embedder",
                    "content": {"parts": parts},
                    "outputDimensionality": 2,
                }
                for parts in expected_parts
            ]
        }
        return httpx.Response(
            200,
            json={
                "embeddings": [
                    {"values": [1, 0]},
                    {"values": [1, 1]},
                    {"values": [0, 1]},
                    {"values": [0.5, 1]},
                ],
                "usageMetadata": {
                    "promptTokenCount": 12,
                    "promptTokenDetails": [{"modality": "IMAGE", "tokenCount": 8}],
                },
            },
        )

    with httpx.Client(transport=httpx.MockTransport(serve)) as http:
        result = RuntimeModels(config, ENV, http).embed(
            ("first", ImageEmbeddingInput(PNG, 8, "Caption"), "last", ImageEmbeddingInput(PNG, 2)),
            timeout_seconds=2,
        )

    assert result.vectors == ((1.0, 0.0), (1.0, 1.0), (0.0, 1.0), (0.5, 1.0))
    assert result.usage.input_tokens == result.usage.total_tokens == 12
    assert result.usage.image_tokens == 8
    assert result.usage.output_tokens == 0


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({"embeddings": []}, "wrong item count"),
        ({"embeddings": [{"values": [1]}]}, "dimension differs"),
        ({"embeddings": [{"values": [0, 0]}]}, "zero embedding"),
        ({"embeddings": [{"values": [True, 1]}]}, "finite numbers"),
        ({"embeddings": [{"values": [0, 1]}], "error": {}}, "provider rejected embedding"),
    ],
)
def test_gemini_embed_rejects_invalid_responses_with_reported_usage(config, payload, reason):
    def serve(_request):
        return httpx.Response(200, json={**payload, "usageMetadata": {"promptTokenCount": 12}})

    with (
        httpx.Client(transport=httpx.MockTransport(serve)) as http,
        pytest.raises(ModelOutputError, match=reason) as error,
    ):
        RuntimeModels(config, ENV, http).embed(("query",), timeout_seconds=2)

    assert error.value.usage is not None
    assert error.value.usage.total_tokens == 12


@pytest.mark.parametrize(("max_items", "text_sizes"), [(None, [2]), (1, [1, 1])])
def test_gemini_preflight_reuses_native_batch_for_text_and_image(config, max_items, text_sizes):
    config = config.model_copy(
        update={
            "models": config.models.model_copy(
                update={
                    "embedding": config.models.embedding.model_copy(
                        update={"max_request_items": max_items}
                    )
                }
            )
        }
    )
    sent = []

    def serve(request):
        assert request.url.path == PATH
        assert request.headers["x-goog-api-key"] == "synthetic-key"
        batch = json.loads(request.content)["requests"]
        sent.append(batch)
        return httpx.Response(200, json={"embeddings": [{"values": [0.5, 0.5]} for _ in batch]})

    with httpx.Client(transport=httpx.MockTransport(serve)) as http:
        probe = OpenAICompatibleProbeClient(http=http, config=config, environment=ENV)
        report = run_model_preflight(
            ModelsConfig(embedding=config.models.embedding),
            ENV,
            probe,
            required_roles=frozenset({"embedding"}),
        )
        result = RuntimeModels(config, ENV, http).embed(("one",), timeout_seconds=2)

    assert next(role for role in report.roles if role.role == "embedding").status is (
        PreflightStatus.PASSED
    )
    *text_batches, image_batch, single_batch = sent
    assert [len(batch) for batch in text_batches] == text_sizes
    assert all("text" in item["content"]["parts"][0] for batch in text_batches for item in batch)
    [image] = image_batch
    assert image["content"]["parts"][1]["inlineData"]["mimeType"] == "image/png"
    assert single_batch[0]["content"]["parts"] == [{"text": "one"}]
    assert result.usage.coverage == "unavailable"
