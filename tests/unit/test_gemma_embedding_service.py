import base64
import runpy
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image


@pytest.fixture(scope="module")
def create_app():
    script = Path(__file__).parents[2] / "tools/serve_gemma_embeddings.py"
    return runpy.run_path(str(script))["create_app"]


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
