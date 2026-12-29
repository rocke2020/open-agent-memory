"""Query task formatting is configured once and never changes document inputs."""

import json
from contextlib import contextmanager

import httpx
import pytest
from test_query_time_recall import CONFIG, DatedRepository, DatedService

from oam.config import ConfigurationError, load_config
from oam.contracts.search import SearchRequest
from oam.indexing.identity import index_generation
from oam.models.runtime import RuntimeModels
from oam.paths import default_config_path
from oam.retrieval.service import RecallService


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize("prefix", ["", "Instruct: Retrieve relevant evidence.\nQuery: "])
def test_fresh_config_formats_only_recall_embedding_input(tmp_path, mode, prefix):
    path = tmp_path / "runtime.yaml"
    path.write_text(json.dumps({"models": {"embedding": {"query_prefix": prefix}}}))
    selected = load_config(path)
    assert selected.sha256 != load_config(CONFIG_PATH).sha256
    environment = {
        "OAM_EMBEDDING_MODEL": "synthetic",
        "OAM_EMBEDDING_URL": "http://model.test",
        "OAM_EMBEDDING_KEY": "synthetic",
        "VLM_MODEL": "synthetic",
        "VLM_BASE_URL": "http://model.test",
        "VLM_API_KEY": "synthetic",
    }
    assert index_generation(selected.config, environment) == index_generation(CONFIG, environment)
    requests = []
    query = "What changed about the apple harvest in 2025?"

    class Repository(DatedRepository):
        def lexical(self, text, limit):
            assert text == query
            return super().lexical(text, limit)

        def anchors(self, text, limit):
            assert text == query
            return super().anchors(text, limit)

    class Service(RecallService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            assert request.query == query
            yield Repository(request)

    def respond(request):
        body = json.loads(request.content)
        requests.append(body["input"])
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 0, "embedding": [1.0] * selected.config.index.embedding_dimensions}
                ],
                "usage": {"prompt_tokens": 9, "total_tokens": 9},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        models = RuntimeModels(selected.config, environment, client)
        service = Service(selected.config, None, models, generation_id="generation")
        result = service.search(object(), SearchRequest(query=query, recall_level=mode))
        models.embed(("Unchanged indexed document.",), timeout_seconds=1)
    assert requests == [[prefix + query], ["Unchanged indexed document."]]
    assert "Apple harvest was good." in result["context"]


@pytest.mark.parametrize("prefix", [1, True, [], {}])
def test_embedding_query_prefix_rejects_non_text(tmp_path, prefix):
    path = tmp_path / "runtime.yaml"
    path.write_text(json.dumps({"models": {"embedding": {"query_prefix": prefix}}}))
    with pytest.raises(ConfigurationError):
        load_config(path)


CONFIG_PATH = default_config_path()


@pytest.mark.parametrize(
    ("model", "request_override", "expected"),
    [
        ("google/embeddinggemma-2", {}, "task: search result | query: "),
        ("embeddinggemma-2", {}, "task: search result | query: "),
        ("embeddinggemma-2-onnx-q4", {}, "task: search result | query: "),
        ("google/embeddinggemma-2", {"query_prefix": None}, "task: search result | query: "),
        ("google/embeddinggemma-2", {"query_prefix": ""}, ""),
        ("google/embeddinggemma-2", {"query_prefix": "lookup: "}, "lookup: "),
        ("Qwen/Qwen3-Embedding-0.6B", {}, ""),
        ("custom-embedding", {}, ""),
    ],
)
def test_model_default_and_request_override_reach_only_query_embedding(
    model, request_override, expected
):
    query = "What changed about the apple harvest in 2025?"
    sent = []

    class Service(RecallService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            assert request.query == query
            yield DatedRepository(request)

    def respond(request):
        sent.extend(json.loads(request.content)["input"])
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [1.0] * CONFIG.index.embedding_dimensions}]},
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        models = RuntimeModels(
            CONFIG,
            {
                "OAM_EMBEDDING_MODEL": model,
                "OAM_EMBEDDING_URL": "http://embedding.test",
                "OAM_EMBEDDING_KEY": "fixture",
            },
            http,
        )
        service = Service(CONFIG, None, models, generation_id="generation")
        result = service.search(object(), SearchRequest(query=query, **request_override))
    assert sent == [expected + query]
    assert "Apple harvest was good." in result["context"]


@pytest.mark.parametrize("mode", ["fast", "normal", "deep"])
def test_kinfra_recall_sends_raw_query_by_default(mode):
    env = {
        "OAM_EMBEDDING_MODEL": "kinfra-vl-embedding-2b",
        "OAM_EMBEDDING_PROTOCOL": "kinfra_multimodal",
        "OAM_EMBEDDING_DIMENSIONS": "2048",
        "OAM_EMBEDDING_URL": "https://embedding.test/v1",
        "OAM_EMBEDDING_KEY": "fixture",
    }
    config = load_config(CONFIG_PATH, environment=env).config
    sent = []

    def respond(request):
        assert request.url.path == "/v1/embeddings/multimodal"
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0] * 2048}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        models = RuntimeModels(config, env, http)
        service = DatedService(config, None, models, generation_id="generation")
        service.search(object(), SearchRequest(query="科技", recall_level=mode))
    assert sent == [
        {"model": "kinfra-vl-embedding-2b", "input": [{"type": "text", "text": "科技"}]}
    ]


@pytest.mark.parametrize("mode", ["fast", "normal"])
def test_query_prefix_preparation_counts_the_complete_nonadditive_string(tmp_path, mode):
    import tiktoken

    path = tmp_path / "prefix-limit.yaml"
    path.write_text(
        "models:\n  embedding:\n    query_prefix: a\n    max_input_tokens: 1\n"
        "    tokenizer:\n      type: cl100k_base\n"
    )
    config = load_config(path).config
    independent = tiktoken.get_encoding("cl100k_base")
    assert len(independent.encode_ordinary("a")) + len(independent.encode_ordinary("b")) == 2
    assert len(independent.encode_ordinary("ab")) == 1
    sent = []
    lexical_queries = []

    def respond(request):
        sent.append(json.loads(request.content)["input"])
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [1.0] * config.index.embedding_dimensions}]},
        )

    class Repository(DatedRepository):
        def lexical(self, text, limit):
            lexical_queries.append(text)
            return super().lexical(text, limit)

        def anchors(self, text, limit):
            assert text in {"b", "b c"}
            return super().anchors(text, limit)

    class Service(RecallService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield Repository(request)

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        models = RuntimeModels(
            config,
            {
                "OAM_EMBEDDING_MODEL": "synthetic",
                "OAM_EMBEDDING_URL": "http://model.test",
                "OAM_EMBEDDING_KEY": "synthetic",
            },
            http,
        )
        service = Service(config, None, models, generation_id="generation")
        service.search(object(), SearchRequest(query="b", recall_level=mode))
        service.search(object(), SearchRequest(query="b c", recall_level=mode))
    assert sent == [["ab"]]
    assert lexical_queries == ["b", "b c"]


def test_gemma_query_over_budget_keeps_complete_lexical_query(tmp_path):
    path = tmp_path / "operator.yaml"
    path.write_text(
        json.dumps(
            {
                "resource": {"passage_embedding_format": "title_text"},
                "models": {
                    "embedding": {
                        "query_prefix": "task: search result | query: ",
                        "max_input_tokens": 12,
                    }
                },
            }
        )
    )
    cfg = load_config(path).config
    query = "apple harvest " * 20 + "秋收末尾"
    visited = []

    class Repository(DatedRepository):
        def lexical(self, text, limit):
            visited.append(text)
            return super().lexical(text, limit)

    class Service(RecallService):
        @contextmanager
        def _repository(self, authority, request, deadline):
            yield Repository(request)

    with httpx.Client(
        transport=httpx.MockTransport(lambda r: pytest.fail("trimmed embedding dispatched"))
    ) as http:
        models = RuntimeModels(cfg, {}, http)
        result = Service(cfg, None, models, generation_id="generation").search(
            object(), SearchRequest(query=query)
        )
    assert visited == [query]
    assert "embedding" in result["diagnostics"]["degraded"]
    assert result["context"]


def test_single_image_checks_processor_budget_before_sending(tmp_path):
    from oam.models.client import _VISION_PROBE_PNG
    from oam.models.embedding_inputs import EmbeddingInputLimitError
    from oam.models.runtime import ImageEmbeddingInput

    path = tmp_path / "image.yaml"
    path.write_text(
        json.dumps(
            {
                "models": {
                    "embedding": {
                        "model": "fixture",
                        "model_env": None,
                        "endpoint_env": "MODEL_URL",
                        "api_key_env": None,
                        "capabilities": ["embeddings", "image_embeddings"],
                        "max_input_tokens": 256,
                    }
                }
            }
        )
    )
    config = load_config(path).config
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("oversize PNG dispatched"))
    ) as http:
        models = RuntimeModels(config, {"MODEL_URL": "http://example.test"}, http)
        with pytest.raises(EmbeddingInputLimitError):
            models.embed((ImageEmbeddingInput(_VISION_PROBE_PNG, 280),), timeout_seconds=1)
