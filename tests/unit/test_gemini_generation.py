import json

import httpx
import pytest

from oam.config import ConfigurationError, load_config
from oam.models.client import OpenAICompatibleProbeClient
from oam.models.runtime import ModelOutputError, RuntimeModels

GEMINI_ENV = {
    "VLM_BASE_URL": "https://gemini.example.test/v1beta",
    "VLM_MODEL": "gemini-fixture",
    "VLM_API_KEY": "fixture-key",
}


def _gemini_config(tmp_path, reasoning_mode="provider_default"):
    path = tmp_path / "gemini.yaml"
    path.write_text(
        "models:\n  vlm:\n    protocol: gemini_generate_content\n"
        f"    reasoning_mode: {reasoning_mode}\n    provider_output_token_bound: 65536\n"
    )
    return load_config(path, environment={}).config


def test_gemini_text_and_vision_share_native_wire_and_usage(tmp_path):
    config = _gemini_config(tmp_path)
    payloads = []

    def respond(request):
        assert request.url.path == "/v1beta/models/gemini-fixture:generateContent"
        assert request.headers["x-goog-api-key"] == "fixture-key"
        assert "authorization" not in request.headers
        payload = json.loads(request.content)
        assert payload["generationConfig"] == {"responseMimeType": "application/json"}
        payloads.append(payload)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {"thought": True, "text": "private reasoning"},
                                {
                                    "thought": False,
                                    "thoughtSignature": "AQ==",
                                    "text": '{"left":"red","right":"blue"}',
                                },
                            ]
                        },
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 50,
                    "cachedContentTokenCount": 30,
                    "candidatesTokenCount": 10,
                    "thoughtsTokenCount": 20,
                    "totalTokenCount": 80,
                },
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        models = RuntimeModels(config, GEMINI_ENV, http)
        result = models.generate(
            "extraction",
            system="Extract JSON",
            user="Describe",
            max_output_tokens=None,
            timeout_seconds=5,
        )
        assert result.content == '{"left":"red","right":"blue"}'
        assert result.usage.input_tokens == 50
        assert result.usage.cached_input_tokens == 30
        assert result.usage.uncached_input_tokens == 20
        assert result.usage.output_tokens == 30
        assert result.usage.reasoning_tokens == 20
        assert result.usage.total_tokens == 80
        binding = models._binding("extraction", "vision")
        probe = OpenAICompatibleProbeClient(http=http, config=config, environment=GEMINI_ENV)
        assert probe.probe_vision(binding, max_output_tokens=1024).finish_reason == "stop"
    assert payloads[0]["systemInstruction"]["parts"] == [{"text": "Extract JSON"}]
    assert payloads[0]["contents"][0]["parts"] == [{"text": "Describe"}]
    assert payloads[1]["contents"][0]["parts"][1]["inlineData"]["mimeType"] == "image/png"


@pytest.mark.parametrize("finish_reason", ["SAFETY", "MAX_TOKENS", "STOP"])
def test_gemini_rejects_blocked_truncated_and_reasoning_only_responses(tmp_path, finish_reason):
    config = _gemini_config(tmp_path)
    candidate = {"finishReason": finish_reason}
    if finish_reason == "STOP":
        candidate["content"] = {"parts": [{"thought": True, "text": "analysis"}]}
    response = {
        "candidates": [candidate],
        "usageMetadata": {
            "promptTokenCount": 50,
            "thoughtsTokenCount": 20,
            "totalTokenCount": 70,
        },
    }
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))
        ) as http,
        pytest.raises(ModelOutputError) as error,
    ):
        RuntimeModels(config, GEMINI_ENV, http).generate(
            "extraction",
            system="Extract JSON",
            user="Describe",
            max_output_tokens=None,
            timeout_seconds=5,
        )
    assert error.value.usage.reasoning_tokens == 20
    assert error.value.usage.output_tokens == 20


@pytest.mark.parametrize(
    "content",
    [
        {"role": "user", "parts": [{"text": "{}"}]},
        {"role": "model", "parts": [{"thought": "true", "text": "{}"}]},
    ],
)
def test_gemini_rejects_malformed_answer_content(tmp_path, content):
    config = _gemini_config(tmp_path)
    response = {"candidates": [{"finishReason": "STOP", "content": content}]}
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))
        ) as http,
        pytest.raises(ModelOutputError),
    ):
        RuntimeModels(config, GEMINI_ENV, http).generate(
            "extraction",
            system="Extract JSON",
            user="Describe",
            max_output_tokens=None,
            timeout_seconds=5,
        )


def test_native_gemini_requires_provider_default_reasoning(tmp_path):
    with pytest.raises(ConfigurationError, match="gemini_generate_content.*provider_default"):
        _gemini_config(tmp_path, "effort")
