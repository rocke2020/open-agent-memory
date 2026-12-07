from fastapi.testclient import TestClient

from oam.personal_embeddings import create_app


def test_personal_embedding_readiness_path() -> None:
    with TestClient(create_app(lambda _: ([], 0))) as client:
        response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_personal_embeddings_returns_ordered_vectors_with_openai_usage() -> None:
    inputs = ["Coffee maker", "咖啡机"]

    def embed(texts: list[str]) -> tuple[list[list[float]], int]:
        vectors = {"Coffee maker": [1.0, 0.0], "咖啡机": [0.0, 1.0]}
        return [vectors[text] + [0.0] * 382 for text in texts], 9

    with TestClient(create_app(embed)) as client:
        response = client.post("/v1/embeddings", json={"model": "oam-local", "input": inputs})

    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "list"
    assert body["model"] == "oam-local"
    assert body["usage"] == {"prompt_tokens": 9, "total_tokens": 9}
    assert [(item["object"], item["index"]) for item in body["data"]] == [
        ("embedding", 0),
        ("embedding", 1),
    ]
    first, second = (item["embedding"] for item in body["data"])
    assert first == [1.0, 0.0] + [0.0] * 382
    assert second == [0.0, 1.0] + [0.0] * 382
