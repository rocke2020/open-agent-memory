import base64
import json
from io import BytesIO

import httpx
import pytest
from PIL import Image

from oam.config import (
    EmbeddingModelBinding,
    ModelBinding,
    ModelCapability,
    ModelsConfig,
    ReasoningEfforts,
    VLMModelBinding,
)
from oam.models.bindings import resolve_model_binding
from oam.models.client import ModelProtocolError, OpenAICompatibleProbeClient


def _binding(effort="low", *, role="extraction"):
    model_source = {
        "model": "synthetic-model",
        "endpoint_env": "MODEL_URL",
        "api_key_env": "MODEL_KEY",
    }
    models = ModelsConfig(
        embedding=EmbeddingModelBinding(
            protocol="openai_compatible",
            capabilities=frozenset({ModelCapability.EMBEDDINGS}),
            **model_source,
        ),
        reranker=ModelBinding(
            protocol="openai_compatible",
            capabilities=frozenset({ModelCapability.RERANK}),
            **model_source,
        ),
        reasoning_effort=ReasoningEfforts(extraction=effort),
        vlm=VLMModelBinding(
            protocol="openai_chat",
            **model_source,
        ),
    )
    binding = resolve_model_binding(
        models,
        role,
        {"MODEL_URL": "https://models.example.test/v1", "MODEL_KEY": "secret"},
    )
    assert binding is not None
    return binding


@pytest.mark.parametrize("effort", ["none", "low", "high", "max"])
def test_openai_compatible_client_uses_visible_chat_content_and_prompt_guidance(effort) -> None:
    seen_payload: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer secret"
        seen_payload.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": '{"ok":true,"message":"visible"}',
                            "reasoning_content": "hidden",
                        },
                    }
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http:
        result = OpenAICompatibleProbeClient(http=http).probe_chat(
            _binding(effort), max_output_tokens=1_024
        )

    assert result.content == '{"ok":true,"message":"visible"}'
    assert result.reasoning_content == "hidden"
    assert {"max_tokens", "max_completion_tokens", "max_output_tokens"}.isdisjoint(seen_payload)
    assert seen_payload["model"] == "synthetic-model"
    if effort == "none":
        assert "reasoning_effort" not in seen_payload
        assert seen_payload["thinking"] == {"type": "disabled"}
    else:
        assert seen_payload["reasoning_effort"] == effort
        assert seen_payload["thinking"] == {"type": "enabled"}


def test_openai_compatible_client_decodes_embedding_and_rerank_responses() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": 1, "embedding": [0.3, 0.4]},
                        {"index": 0, "embedding": [0.1, 0.2]},
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 1, "relevance_score": 0.9},
                    {"index": 0, "relevance_score": 0.2},
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = OpenAICompatibleProbeClient(http=http)
        binding = _binding(role="embedding")
        embeddings = client.probe_embeddings(binding, ("first", "second"))
        reranked = client.probe_rerank(_binding(role="reranker"), ("first", "second"))

    assert embeddings.vectors == ((0.1, 0.2), (0.3, 0.4))
    assert reranked.scores == (0.2, 0.9)


def test_openai_compatible_vision_probe_sends_a_real_image_part() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        system, user = payload["messages"]
        assert system["role"] == "system"
        assert "870 tokens total" in system["content"]
        assert user["role"] == "user"
        content = user["content"]
        assert content[1]["type"] == "image_url"
        prefix, encoded = content[1]["image_url"]["url"].split(",", 1)
        assert prefix == "data:image/png;base64"
        with Image.open(BytesIO(base64.b64decode(encoded))) as image:
            pixels = image.convert("RGB")
            assert pixels.size == (512, 512)
            assert pixels.getpixel((128, 256)) == (255, 0, 0)
            assert pixels.getpixel((384, 256)) == (0, 0, 255)
        assert "left" in content[0]["text"]
        assert "right" in content[0]["text"]
        assert "red" not in content[0]["text"].lower()
        assert "blue" not in content[0]["text"].lower()
        assert {"max_tokens", "max_completion_tokens", "max_output_tokens"}.isdisjoint(payload)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"left":"red","right":"blue"}'},
                    }
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        result = OpenAICompatibleProbeClient(http=http).probe_vision(
            _binding(), max_output_tokens=1_024
        )

    assert result.content == '{"left":"red","right":"blue"}'


@pytest.mark.parametrize("message", [None, [], "malformed"])
def test_chat_client_rejects_non_object_messages_as_protocol_errors(message) -> None:
    with (
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"choices": [{"message": message}]})
            )
        ) as http,
        pytest.raises(ModelProtocolError, match="choices shape"),
    ):
        OpenAICompatibleProbeClient(http=http).probe_chat(_binding(), max_output_tokens=1_024)


@pytest.mark.parametrize(
    "indices",
    [(0, 0), (0, 2), (0, -1), (0, "1"), (0, True), (0, None)],
)
def test_embedding_client_rejects_invalid_response_indices(indices) -> None:
    data = [{"index": index, "embedding": [0.1, 0.2]} for index in indices]
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"data": data}))
        ) as http,
        pytest.raises(ModelProtocolError, match="data shape"),
    ):
        OpenAICompatibleProbeClient(http=http).probe_embeddings(
            _binding(role="embedding"), ("first", "second")
        )


@pytest.mark.parametrize("finish_reason", ["tool_calls", "error", None])
def test_chat_preflight_rejects_non_stop_termination(finish_reason):
    from oam.models.preflight import _validate_chat

    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={
                    "choices": [
                        {"finish_reason": finish_reason, "message": {"content": '{"ok":true}'}}
                    ]
                },
            )
        )
    ) as http:
        result = OpenAICompatibleProbeClient(http=http).probe_chat(
            _binding(), max_output_tokens=1024
        )
        with pytest.raises(ValueError):
            _validate_chat(result)


@pytest.mark.parametrize("protocol", ["openai_responses", "anthropic_messages"])
def test_preflight_uses_selected_generation_protocol(protocol):
    models = ModelsConfig.model_validate(
        {
            "reasoning_effort": {"extraction": "low"},
            "vlm": {
                "protocol": protocol,
                "reasoning_mode": "provider_default",
                "model": "synthetic",
                "endpoint_env": "MODEL_URL",
                "api_key_env": "MODEL_KEY",
                "capabilities": ["text", "vision"],
            },
        }
    )
    binding = resolve_model_binding(
        models, "extraction", {"MODEL_URL": "https://model.example", "MODEL_KEY": "test"}
    )
    assert binding is not None
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if protocol == "openai_responses":
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": '{"ok":true}'}],
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={"stop_reason": "end_turn", "content": [{"type": "text", "text": '{"ok":true}'}]},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        result = OpenAICompatibleProbeClient(http=http).probe_chat(binding, max_output_tokens=1024)
    assert result.content == '{"ok":true}'
    assert result.finish_reason == "stop"
    assert seen == (["/responses"] if protocol == "openai_responses" else ["/v1/messages"])
