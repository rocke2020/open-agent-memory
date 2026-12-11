import base64
import runpy
import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from oam.config import EmbeddingModelBinding, ModelCapability, ModelsConfig, load_config
from oam.models.embedding_inputs import EmbeddingInputLimitError
from oam.models.runtime import ImageEmbeddingInput, RuntimeModels


@pytest.fixture(scope="module")
def gemma_service():
    script = Path(__file__).parents[2] / "tools/serve_gemma_embeddings.py"
    return runpy.run_path(str(script))


@pytest.fixture(scope="module")
def create_app(gemma_service):
    return gemma_service["create_app"]


@pytest.mark.parametrize("device", ["cpu", "mps", None])
def test_gemma_encoder_keeps_bfloat16_through_encoding(
    gemma_service, monkeypatch, tmp_path, device
):
    encoder = MagicMock()
    encoder.encode.return_value.tolist.return_value = [[1.0]]
    load = MagicMock(return_value=encoder)
    monkeypatch.setitem(
        sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=load)
    )
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(bfloat16="bfloat16"))

    encode = gemma_service["local_encoder"](tmp_path, device)
    assert encode(["a passage"], None) == [[1.0]]
    load.assert_called_once_with(
        str(tmp_path),
        device=device,
        local_files_only=True,
        model_kwargs={"torch_dtype": "bfloat16"},
    )
    assert encoder.encode.call_args.kwargs.get("convert_to_tensor") is True


def test_gemma_service_embeds_complete_text_and_titled_png_in_one_space(create_app):
    query = "task: search result | query: What is shown on the page?"
    page = "title: none | text: Markdown heading\n\n| Asset | Value |"
    observation = "title: Report | text: Net assets were $5 million."
    png = BytesIO()
    Image.new("RGB", (2, 1), (0, 100, 200)).save(png, "PNG")
    data_url = "data:image/png;base64," + base64.b64encode(png.getvalue()).decode("ascii")
    seen = []

    def encode(inputs, image_tokens):
        if image_tokens is None:
            seen.append(inputs)
        else:
            [asset] = inputs
            seen.append((asset["text"], asset["image"].getpixel((0, 0)), image_tokens))
        return [[0.0] * index + [1.0] + [0.0] * (767 - index) for index in range(len(inputs))]

    client = TestClient(create_app(encode, model="test-model"))
    text = client.post(
        "/v1/embeddings", json={"model": "test-model", "input": [page, observation, query]}
    )
    assert text.status_code == 200
    assert [row["index"] for row in text.json()["data"]] == [0, 1, 2]
    assert [row["embedding"][:3] for row in text.json()["data"]] == [
        [1, 0, 0],
        [0, 1, 0],
        [0, 0, 1],
    ]
    body = {
        "model": "test-model",
        "image_tokens": 560,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "title: Report | text: "},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
    }
    visual = client.post("/v1/embeddings", json=body)
    assert visual.status_code == 200
    assert visual.json()["model"] == "test-model"
    assert len(visual.json()["data"][0]["embedding"]) == 768
    assert seen == [
        [page, observation, query],
        ("title: Report | text: <|image|>", (0, 100, 200), 560),
    ]

    for bad_data in ("broken", "é"):
        body["messages"][0]["content"][1]["image_url"]["url"] = "data:image/png;base64," + bad_data
        assert client.post("/v1/embeddings", json=body).status_code == 422
    assert len(seen) == 2


@pytest.mark.parametrize("vectors", [[], [[0.0] * 768], [[float("nan")] * 768], [[1.0]]])
def test_gemma_service_rejects_vectors_that_cannot_support_retrieval(vectors, create_app):
    client = TestClient(create_app(lambda *_: vectors, model="test-model"))
    response = client.post("/v1/embeddings", json={"model": "test-model", "input": ["evidence"]})
    assert response.status_code == 502


@pytest.mark.parametrize("text", ["Passage body", "chunk: Passage body"])
def test_bundled_encoder_tokenizes_literal_oam_input(text):
    from oam.gemma_embeddings_api import InvalidEmbeddingInput
    from oam.standalone_embeddings import LocalEncoder

    tokenizer = MagicMock()
    tokenizer.encode.return_value = SimpleNamespace(ids=[0] * 8192)
    encoder = LocalEncoder.__new__(LocalEncoder)
    encoder._tokenizer = tokenizer
    encoder._no_media = None

    with pytest.raises(InvalidEmbeddingInput, match="context"):
        encoder([text], None)

    tokenizer.encode.assert_called_once_with(text, add_special_tokens=False)


def test_gemma_service_returns_one_vector_per_mixed_batch_item(create_app):
    png = BytesIO()
    Image.new("RGB", (1, 1), (10, 20, 30)).save(png, "PNG")
    url = "data:image/png;base64," + base64.b64encode(png.getvalue()).decode("ascii")

    def encode(inputs, image_tokens):
        first, image, joint, last = inputs
        assert first == "First passage" and last == "Last passage"
        assert image["image"].getpixel((0, 0)) == (10, 20, 30)
        assert joint["text"] == "A caption<|image|>"
        assert joint["image"].getpixel((0, 0)) == (10, 20, 30)
        assert image_tokens == 560
        return [[float(index + 1)] + [0.0] * 767 for index in range(4)]

    image = {"type": "image_url", "image_url": {"url": url}}
    with TestClient(create_app(encode, model="test-model")) as client:
        response = client.post(
            "/v1/embeddings",
            json={
                "model": "test-model",
                "input": [
                    "First passage",
                    {"role": "user", "content": [image]},
                    {"role": "user", "content": [{"type": "text", "text": "A caption"}, image]},
                    "Last passage",
                ],
                "image_tokens": 560,
            },
        )

    assert response.status_code == 200, response.text
    assert [(row["index"], row["embedding"][0]) for row in response.json()["data"]] == [
        (0, 1.0),
        (1, 2.0),
        (2, 3.0),
        (3, 4.0),
    ]


def test_runtime_embeds_mixed_items_in_one_request_to_gemma(create_app):
    png = BytesIO()
    Image.new("RGB", (1, 1)).save(png, "PNG")
    batch = ("first passage", ImageEmbeddingInput(png.getvalue(), 560, "caption"), "last passage")
    binding = EmbeddingModelBinding(
        model="test-model",
        endpoint_env="EMBEDDING_URL",
        capabilities=frozenset({ModelCapability.EMBEDDINGS, ModelCapability.IMAGE_EMBEDDINGS}),
        max_request_items=3,
    )
    base = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    config = base.model_copy(
        update={
            "models": ModelsConfig(embedding=binding),
            "index": base.index.model_copy(update={"embedding_dimensions": 768}),
        }
    )
    calls = []

    def encode(inputs, image_tokens):
        first, visual, last = inputs
        assert (first, visual["text"], last, image_tokens) == (
            "first passage",
            "caption<|image|>",
            "last passage",
            560,
        )
        return [[float(index + 1)] + [0.0] * 767 for index in range(3)]

    with TestClient(create_app(encode, model="test-model")) as provider:

        def send(request):
            calls.append(request.url.path)
            response = provider.post(
                request.url.path, content=request.content, headers=request.headers
            )
            return httpx.Response(response.status_code, json=response.json())

        with httpx.Client(transport=httpx.MockTransport(send)) as client:
            models = RuntimeModels(config, {"EMBEDDING_URL": "https://gemma.example/v1"}, client)
            result = models.embed(batch, timeout_seconds=2)
            with pytest.raises(EmbeddingInputLimitError, match="request item limit"):
                models.embed((*batch, batch[1]), timeout_seconds=2)

    assert [vector[0] for vector in result.vectors] == [1.0, 2.0, 3.0]
    assert calls == ["/v1/embeddings"]
