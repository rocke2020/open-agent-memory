import base64
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Event, Lock

import httpx
import pytest
from PIL import Image

from oam.config import ModelsConfig, load_config
from oam.models.bindings import ResolvedModelBinding, resolve_model_binding
from oam.models.protocols import generation_request, system_for_generation_input
from oam.models.runtime import (
    ModelEmptyContentError,
    ModelEnvelopeError,
    ModelOutputError,
    ModelOutputTooLongError,
    RuntimeModels,
    retry_after_seconds,
)


def test_retry_after_accepts_legacy_http_date_as_utc(monkeypatch):
    previous = os.environ.get("TZ")
    try:
        monkeypatch.setenv("TZ", "Asia/Shanghai")
        time.tzset()
        monkeypatch.setattr(time, "time", lambda: 1795780800)
        date = httpx.Response(503, headers={"Retry-After": "Fri Nov 27 12:02:00 2026"})
        assert retry_after_seconds(date) == 120
    finally:
        if previous is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", previous)
        time.tzset()


@pytest.mark.parametrize("effort", ["none", "low", "high", "max"])
def test_canonical_extraction_preserves_reasoning_effort_on_the_wire(effort):
    base = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    efforts = base.models.reasoning_effort.model_copy(update={"extraction": effort})
    configured = base.model_copy(
        update={"models": base.models.model_copy(update={"reasoning_effort": efforts})}
    )
    seen = []

    def respond(request):
        assert str(request.url) == "https://model.example/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer synthetic"
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"outcome":"no_facts","facts":[]}'},
                    }
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        result = RuntimeModels(
            configured,
            {
                "VLM_MODEL": "structured-model",
                "VLM_BASE_URL": "https://model.example/v1",
                "VLM_API_KEY": "synthetic",
            },
            http,
        ).generate(
            "extraction",
            system="Extract supported memory.",
            user="Hello.",
            max_output_tokens=configured.extraction.max_output_tokens,
            timeout_seconds=2,
        )
    assert json.loads(result.content) == {"outcome": "no_facts", "facts": []}
    assert seen[0]["model"] == "structured-model"
    if effort == "none":
        assert "reasoning_effort" not in seen[0]
        assert seen[0]["thinking"] == {"type": "disabled"}
    else:
        assert seen[0]["reasoning_effort"] == effort
        assert seen[0]["thinking"] == {"type": "enabled"}
    assert "max_tokens" not in seen[0]


def runtime_config():
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    models = ModelsConfig.model_validate(
        {
            "reasoning_effort": {
                "extraction": "none",
                "insights": "none",
                "abstract": "none",
            },
            **{
                role: {
                    "protocol": "openai_chat" if role == "vlm" else "openai_compatible",
                    "model": f"synthetic-{alias}",
                    "endpoint_env": "MODEL_URL",
                    "api_key_env": "MODEL_KEY",
                    "capabilities": ["text", "vision"] if role == "vlm" else [capability],
                }
                for role, alias, capability in (
                    ("vlm", "chat", "text"),
                    ("embedding", "vector", "embeddings"),
                    ("reranker", "rank", "rerank"),
                )
            },
        }
    )
    return config.model_copy(
        update={
            "models": models,
            "index": config.index.model_copy(update={"embedding_dimensions": 2}),
        }
    )


def test_shared_runtime_caps_overlapping_model_requests():
    base = runtime_config()
    config = base.model_copy(
        update={"provider": base.provider.model_copy(update={"llm_concurrency": 2})}
    )
    release = Event()
    two_active = Event()
    lock = Lock()
    active = 0
    maximum = 0

    def respond(request):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
            if active == 2:
                two_active.set()
        release.wait(2)
        with lock:
            active -= 1
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        models = RuntimeModels(
            config, {"MODEL_URL": "https://models.example.test/v1", "MODEL_KEY": "synthetic"}, http
        )
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [
                executor.submit(
                    models.generate,
                    "extraction",
                    system="Extract.",
                    user="Fact.",
                    max_output_tokens=1024,
                    timeout_seconds=3,
                )
                for _ in range(4)
            ]
            try:
                assert two_active.wait(1), "model calls did not overlap"
                assert maximum == 2
            finally:
                release.set()
            assert all(future.result(timeout=2).content == "{}" for future in futures)
    assert maximum == 2


def test_background_embedding_runs_while_the_llm_budget_is_saturated():
    base = runtime_config()
    config = base.model_copy(
        update={
            "provider": base.provider.model_copy(
                update={"llm_concurrency": 8, "embedding_search_reserved": 0}
            )
        }
    )
    release = Event()
    saturated = Event()
    exceeded = Event()
    lock = Lock()
    active = 0

    def respond(request):
        nonlocal active
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1, 0]}]})
        with lock:
            active += 1
            if active == 8:
                saturated.set()
            if active > 8:
                exceeded.set()
        try:
            assert release.wait(3), "test did not release the saturated LLM budget"
            return httpx.Response(
                200, json={"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}
            )
        finally:
            with lock:
                active -= 1

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        models = RuntimeModels(
            config,
            {"MODEL_URL": "https://models.example.test/v1", "MODEL_KEY": "synthetic"},
            http,
            background=True,
        )
        with ThreadPoolExecutor(max_workers=10) as executor:
            llm_calls = [
                executor.submit(
                    models.generate,
                    "extraction",
                    system="Extract.",
                    user="Fact.",
                    max_output_tokens=1024,
                    timeout_seconds=2,
                )
                for _ in range(9)
            ]
            try:
                assert saturated.wait(1), "the LLM budget did not saturate"
                embedding = executor.submit(models.embed, ("Fact.",), timeout_seconds=1)
                assert embedding.result(timeout=0.5).vectors == ((1.0, 0.0),)
                assert not exceeded.is_set(), "LLM admission exceeded its independent budget"
                assert all(not call.done() for call in llm_calls)
            finally:
                release.set()
            assert all(call.result(timeout=2).content == "{}" for call in llm_calls)


@pytest.mark.parametrize("effort", ["low", "high", "max"])
def test_explicit_reasoning_effort_reaches_generation_request_and_index_identity(effort):
    from oam.indexing.identity import index_generation

    base = runtime_config()
    values = base.models.model_dump(mode="json")
    values["reasoning_effort"]["extraction"] = effort
    configured = base.model_copy(update={"models": ModelsConfig.model_validate(values)})
    environment = {"MODEL_URL": "https://model.example/v1", "MODEL_KEY": "synthetic"}
    seen = []

    def respond(request):
        seen.append(json.loads(request.content))
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        RuntimeModels(configured, environment, http).generate(
            "extraction",
            system="Extract.",
            user="A fact.",
            max_output_tokens=configured.extraction.max_output_tokens,
            timeout_seconds=2,
        )
    assert seen[0]["reasoning_effort"] == effort
    assert seen[0]["thinking"] == {"type": "enabled"}
    assert "max_tokens" not in seen[0]
    assert index_generation(base, environment) != index_generation(configured, environment)


def test_runtime_generation_preserves_visible_content_and_does_not_add_reasoning_twice():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"facts":[]}', "reasoning_content": "hidden"},
                    }
                ],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 40,
                    "total_tokens": 140,
                    "completion_tokens_details": {"reasoning_tokens": 30},
                },
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        result = RuntimeModels(
            runtime_config(),
            {"MODEL_URL": "https://models.example.test/v1", "MODEL_KEY": "synthetic-secret"},
            http,
        ).generate(
            "extraction",
            system="Extract supported facts.",
            user="I prefer quiet rooms.",
            max_output_tokens=1024,
            timeout_seconds=4.5,
        )

    assert result.content == '{"facts":[]}'
    assert result.usage.model_dump() == {
        "input_tokens": 100,
        "output_tokens": 40,
        "total_tokens": 140,
        "reasoning_tokens": 30,
        "cached_input_tokens": None,
        "uncached_input_tokens": None,
        "cache_creation_input_tokens": None,
        "coverage": "complete",
    }
    payload = json.loads(requests[0].content)
    system, user = payload["messages"]
    assert system["role"] == "system"
    assert system["content"].startswith("Extract supported facts.\n\n")
    assert "870 tokens total" in system["content"]
    assert user == {"role": "user", "content": "I prefer quiet rooms."}
    assert payload["model"] == "synthetic-chat"
    assert {"max_tokens", "max_completion_tokens", "max_output_tokens"}.isdisjoint(payload)
    assert 0 < requests[0].extensions["timeout"]["read"] <= 4.5
    assert requests[0].headers["authorization"] == "Bearer synthetic-secret"


@pytest.mark.parametrize("completion_limit", [None, 1024])
def test_runtime_vision_uses_extraction_binding_and_preserves_image_bytes(completion_limit):
    image = BytesIO()
    Image.new("RGB", (12, 8), "white").save(image, format="PNG")

    def respond(request):
        payload = json.loads(request.content)
        assert payload["model"] == "synthetic-chat"
        system = payload["messages"][0]["content"]
        if completion_limit is None:
            assert "max_tokens" not in payload
            assert system == "Extract cited details."
        else:
            assert {"max_tokens", "max_completion_tokens", "max_output_tokens"}.isdisjoint(payload)
            assert "870 tokens total" in system
        content = payload["messages"][1]["content"]
        assert content[0] == {"type": "text", "text": "Read the report table."}
        prefix, encoded = content[1]["image_url"]["url"].split(",", 1)
        assert prefix == "data:image/png;base64"
        assert base64.b64decode(encoded) == image.getvalue()
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"blocks":[{"text":"Glucose 92 mg/dL"}]}'},
                    }
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        result = RuntimeModels(
            runtime_config(),
            {"MODEL_URL": "https://models.example.test/v1", "MODEL_KEY": "synthetic"},
            http,
        ).generate_vision(
            image.getvalue(),
            media_type="image/png",
            system="Extract cited details.",
            user="Read the report table.",
            max_output_tokens=completion_limit,
            timeout_seconds=2,
        )

    assert json.loads(result.content) == {"blocks": [{"text": "Glucose 92 mg/dL"}]}


@pytest.mark.parametrize(
    ("role", "image_url", "limit", "target"),
    [
        ("extraction", None, None, 54400),
        ("extraction", "data:image/png;base64,YQ==", None, 6963),
        ("insights", None, None, 54400),
        ("profile", None, None, 3300),
        ("abstract", None, None, 6963),
        ("planner", None, None, 870),
        ("profile", None, 4096, 3300),
        ("profile", None, 2048, 1740),
    ],
)
def test_messages_keeps_long_allowance_independent_of_prompt(role, image_url, limit, target):
    binding = ResolvedModelBinding(
        role=role,
        alias="vlm",
        protocol="anthropic_messages",
        model="synthetic-chat",
        endpoint="https://models.example.test",
        capabilities=frozenset(),
        credential_configured=False,
    )
    _, _, payload = generation_request(binding, "Use concise JSON.", "Input", limit, image_url)
    assert payload["max_tokens"] == 128_000
    assert payload["system"].startswith("Use concise JSON.\n\n")
    assert f"{target} tokens total" in payload["system"]


@pytest.mark.parametrize("protocol", ["openai_chat", "anthropic_messages"])
def test_local_reservation_uses_provider_bound_independent_of_prompt_guidance(protocol):
    from oam.indexing.budget import _request_upper_tokens

    base = runtime_config()
    vlm = base.models.vlm.model_copy(
        update={
            "protocol": protocol,
            "reasoning_mode": "provider_default",
            "provider_output_token_bound": 65536,
        }
    )
    models = base.models.model_copy(update={"vlm": vlm})
    binding = resolve_model_binding(
        models, "extraction", {"MODEL_URL": "https://model.test", "MODEL_KEY": "test"}
    )
    request = {"system": "Extract.", "user": "Input."}
    _, _, body = generation_request(binding, **request, max_tokens=16384)
    if protocol == "openai_chat":
        assert {"max_tokens", "max_completion_tokens", "max_output_tokens"}.isdisjoint(body)
    else:
        assert body["max_tokens"] == 65536
    assert (
        _request_upper_tokens(binding, request, 16384)
        == len(json.dumps(body, ensure_ascii=False).encode()) + 65536
    )


@pytest.mark.parametrize("protocol", ["openai_chat", "openai_responses"])
def test_legacy_extraction_limit_only_guides_the_prompt(protocol):
    config = runtime_config()
    vlm = config.models.vlm.model_copy(
        update={"protocol": protocol, "reasoning_mode": "provider_default"}
    )
    models = config.models.model_copy(update={"vlm": vlm})
    binding = resolve_model_binding(
        models, "extraction", {"MODEL_URL": "https://model.test", "MODEL_KEY": "test"}
    )
    _, _, body = generation_request(binding, "Extract.", "Input.", 16384)
    assert {"max_tokens", "max_completion_tokens", "max_output_tokens"}.isdisjoint(body)
    system = body["messages"][0]["content"] if protocol == "openai_chat" else body["instructions"]
    assert "13926 tokens total for reasoning and the final answer" in system
    assert system == system_for_generation_input(models, "extraction", "Extract.", 16384)


@pytest.mark.parametrize("protocol", ["openai_chat", "openai_responses"])
def test_profile_default_prompt_target_is_counted_and_sent(protocol):
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    assert config.models.vlm is not None
    vlm = config.models.vlm.model_copy(
        update={"protocol": protocol, "reasoning_mode": "provider_default"}
    )
    models = config.models.model_copy(update={"vlm": vlm})
    binding = resolve_model_binding(
        models,
        "profile",
        {
            "VLM_MODEL": "synthetic",
            "VLM_BASE_URL": "https://models.example.test/v1",
            "VLM_API_KEY": "synthetic",
        },
    )
    assert binding is not None
    cap = config.profile.max_output_tokens
    system = "Write a source-backed Profile."
    _, _, payload = generation_request(binding, system, "Profile evidence", cap)
    if protocol == "openai_chat":
        assert {"max_tokens", "max_completion_tokens", "max_output_tokens"}.isdisjoint(payload)
        sent_system = payload["messages"][0]["content"]
    else:
        assert "max_tokens" not in payload and "max_output_tokens" not in payload
        sent_system = payload["instructions"]
    assert sent_system.startswith(system + "\n\n")
    assert "3300 tokens total" in sent_system
    assert system_for_generation_input(models, "profile", system, cap) == sent_system


@pytest.mark.parametrize(
    ("finish_reason", "message"),
    [
        ("length", {"content": "incomplete"}),
        ("stop", {"content": " ", "reasoning_content": "hidden only"}),
        ("stop", {"content": "visible", "refusal": "refused"}),
        ("content_filter", {"content": "blocked"}),
        (None, {"content": "unknown termination"}),
    ],
)
def test_generation_rejects_unusable_or_nonterminal_visible_output(finish_reason, message):
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "choices": [{"finish_reason": finish_reason, "message": message}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140},
                },
            )
        )
    ) as http:
        runtime = RuntimeModels(
            runtime_config(), {"MODEL_URL": "http://model.test", "MODEL_KEY": "k"}, http
        )
        with pytest.raises(ModelOutputError) as captured:
            runtime.generate(
                "extraction", system="s", user="u", max_output_tokens=1024, timeout_seconds=1
            )
        assert captured.value.usage.model_dump() == {
            "input_tokens": 100,
            "output_tokens": 40,
            "total_tokens": 140,
            "reasoning_tokens": None,
            "cached_input_tokens": None,
            "uncached_input_tokens": None,
            "cache_creation_input_tokens": None,
            "coverage": "complete",
        }


@pytest.mark.parametrize(
    "message",
    [
        {"content": ""},
        {"content": " \n\t"},
        {"content": None},
        {"content": "", "reasoning_content": "hidden only"},
        {"content": None, "reasoning_content": "hidden only"},
        {"reasoning_content": "hidden only"},
    ],
)
def test_completed_empty_generation_has_a_distinct_metered_error(message):
    from oam.models.runtime import _generation_result

    with pytest.raises(ModelEmptyContentError) as captured:
        _generation_result(
            {
                "choices": [{"finish_reason": "stop", "message": message}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 0, "total_tokens": 10},
            }
        )
    assert captured.value.usage.total_tokens == 10
    assert captured.value.usage.coverage == "complete"


@pytest.mark.parametrize(
    ("finish_reason", "message"),
    [
        ("stop", {"content": "", "refusal": "refused"}),
        ("stop", {"content": "", "reasoning_content": "hidden", "refusal": "refused"}),
        ("stop", {"content": "", "reasoning_content": {"invalid": True}}),
        ("stop", {"content": "", "reasoning_content": []}),
        ("stop", {"reasoning_content": "  "}),
        ("stop", {"content": "", "reasoning_content": "hidden", "function_call": {"name": "f"}}),
        ("stop", {"reasoning_content": "hidden", "tool_calls": [{"id": "call-1"}]}),
        ("stop", {"content": None, "tool_calls": [{"id": "call-1"}]}),
        ("stop", {}),
        ("stop", {"content": 0}),
        ("length", {"content": ""}),
        ("content_filter", {"content": ""}),
    ],
)
def test_other_invalid_generation_is_not_classified_as_completed_empty(finish_reason, message):
    from oam.models.runtime import _generation_result

    with pytest.raises(ModelOutputError) as captured:
        _generation_result({"choices": [{"finish_reason": finish_reason, "message": message}]})
    assert not isinstance(captured.value, ModelEmptyContentError)


def test_generation_rejects_low_output_budget_and_invalid_deadline_before_dispatch():
    def forbidden(request):
        pytest.fail("Invalid admission must not dispatch HTTP")

    with httpx.Client(transport=httpx.MockTransport(forbidden)) as http:
        runtime = RuntimeModels(
            runtime_config(), {"MODEL_URL": "http://model.test", "MODEL_KEY": "k"}, http
        )
        for tokens, timeout in [(100, 1), (1024, 0), (1024, float("nan"))]:
            with pytest.raises(ValueError):
                runtime.generate(
                    "extraction",
                    system="s",
                    user="u",
                    max_output_tokens=tokens,
                    timeout_seconds=timeout,
                )


def test_missing_usage_remains_unknown_and_http_errors_are_logged(caplog):
    responses = iter(
        [
            httpx.Response(
                200, json={"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}
            ),
            httpx.Response(429, json={"error": {"message": "limited"}}),
        ]
    )
    with httpx.Client(transport=httpx.MockTransport(lambda request: next(responses))) as http:
        runtime = RuntimeModels(
            runtime_config(), {"MODEL_URL": "http://model.test", "MODEL_KEY": "k"}, http
        )
        result = runtime.generate(
            "extraction", system="s", user="u", max_output_tokens=1024, timeout_seconds=1
        )
        assert result.usage.input_tokens is None
        assert result.usage.total_tokens is None
        assert result.usage.coverage == "unavailable"
        with pytest.raises(httpx.HTTPStatusError) as captured:
            runtime.generate(
                "extraction", system="s", user="u", max_output_tokens=1024, timeout_seconds=1
            )
        assert captured.value.response.status_code == 429
    assert "role=extraction status=429" in caplog.text


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"not JSON", "invalid JSON"),
        (b"<html>Gateway</html>", "invalid JSON"),
        (b"[]", "a non-object response"),
    ],
)
def test_generation_logs_unusable_http_response(body, message, caplog):
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body))
    ) as http:
        runtime = RuntimeModels(
            runtime_config(), {"MODEL_URL": "http://model.test", "MODEL_KEY": "k"}, http
        )
        with pytest.raises(ModelEnvelopeError, match=message) as caught:
            runtime.generate(
                "extraction", system="s", user="u", max_output_tokens=1024, timeout_seconds=1
            )
    assert caught.value.usage.total_tokens is None
    assert f"role=extraction outcome=invalid_response reason=model endpoint returned {message}" in (
        caplog.text
    )


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"choices": []},
        {"choices": None},
        {"choices": [None]},
        {"choices": [{"finish_reason": "stop"}]},
        {"choices": [{"finish_reason": "stop", "message": None}]},
        {"choices": [{"message": {"content": "{}"}}]},
        {"choices": [{"finish_reason": "stop", "message": {}}]},
        {"choices": [{"finish_reason": "stop", "message": {"content": 0}}]},
    ],
)
def test_broken_generation_envelope_retains_reported_usage(body):
    from oam.models.runtime import _generation_result

    with pytest.raises(ModelEnvelopeError) as caught:
        _generation_result({**body, "usage": {"prompt_tokens": 10, "completion_tokens": 4}})
    assert caught.value.usage.total_tokens == 14


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"message": "rejected"}},
        {"choices": [{"finish_reason": "content_filter"}]},
        {"choices": [{"finish_reason": "tool_calls", "message": {}}]},
        {"choices": [{"finish_reason": "stop", "message": {"refusal": "no"}}]},
        {"choices": [None, {"message": {"refusal": "no"}}]},
        {"choices": [{"finish_reason": "stop", "message": {"tool_calls": [{"id": "x"}]}}]},
        {"choices": [], "usage": {"prompt_tokens": -1}},
    ],
)
def test_provider_rejection_and_invalid_accounting_are_not_envelope_retries(body):
    from oam.models.runtime import _generation_result

    with pytest.raises(ModelOutputError) as caught:
        _generation_result(body)
    assert type(caught.value) is ModelOutputError


@pytest.mark.parametrize(
    "finish_reason",
    ["provider-private-marker\nforged log line", {"detail": "provider-private-marker"}],
)
def test_generation_error_log_omits_unrecognized_finish_reason(finish_reason, caplog):
    body = {
        "choices": [{"finish_reason": finish_reason, "message": {"content": "{}"}}],
    }
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))
    ) as http:
        runtime = RuntimeModels(
            runtime_config(), {"MODEL_URL": "http://model.test", "MODEL_KEY": "k"}, http
        )
        with pytest.raises(ModelOutputError):
            runtime.generate(
                "extraction", system="s", user="u", max_output_tokens=1024, timeout_seconds=1
            )
    assert "role=extraction outcome=ModelOutputError finish_reason=unknown" in caplog.text
    assert "provider-private-marker" not in caplog.text


def test_embedding_and_reranking_restore_input_order_and_preserve_actual_query():
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(
                200,
                json={
                    "data": [{"index": 1, "embedding": [0, 1]}, {"index": 0, "embedding": [1, 0]}],
                    "usage": {
                        "prompt_tokens": 9,
                        "completion_tokens": 0,
                        "total_tokens": 9,
                        "completion_tokens_details": None,
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 1, "relevance_score": 0.8},
                    {"index": 0, "relevance_score": 0.2},
                ],
                "usage": {"total_tokens": 7},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        runtime = RuntimeModels(
            runtime_config(), {"MODEL_URL": "http://model.test", "MODEL_KEY": "k"}, http
        )
        embedded = runtime.embed(("first", "second"), timeout_seconds=1)
        ranked = runtime.rerank("actual query", ("first", "second"), timeout_seconds=1)
    assert embedded.vectors == ((1.0, 0.0), (0.0, 1.0))
    assert embedded.usage.total_tokens == 9
    assert embedded.usage.output_tokens == 0
    assert ranked.scores == (0.2, 0.8)
    assert ranked.usage.coverage == "partial"
    assert requests[0]["input"] == ["first", "second"]
    assert requests[1]["query"] == "actual query"
    assert requests[1]["documents"] == ["first", "second"]


@pytest.mark.parametrize("indices", [(0, 0), (0, 2), (0, True), (0, "1"), (0,)])
@pytest.mark.parametrize("method", ["embed", "rerank"])
def test_scoring_responses_require_exact_unique_integer_indices(indices, method):
    body = (
        {"data": [{"index": index, "embedding": [1, 0]} for index in indices]}
        if method == "embed"
        else {"results": [{"index": index, "relevance_score": 0.5} for index in indices]}
    )
    body["usage"] = {"prompt_tokens": 9, "total_tokens": 9}
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    ) as http:
        runtime = RuntimeModels(
            runtime_config(), {"MODEL_URL": "http://model.test", "MODEL_KEY": "k"}, http
        )
        with pytest.raises(ModelOutputError) as captured:
            if method == "embed":
                runtime.embed(("a", "b"), timeout_seconds=1)
            else:
                runtime.rerank("q", ("a", "b"), timeout_seconds=1)
        assert captured.value.usage.input_tokens == 9
        assert captured.value.usage.output_tokens == 0
        assert captured.value.usage.total_tokens == 9
        assert captured.value.usage.coverage == "complete"


@pytest.mark.parametrize("vector", [[1], [1, 2, 3], [0, 0], [True, 1], ["NaN", 1]])
def test_embedding_rejects_wrong_dimensions_zero_vectors_and_nonfinite_components(vector):
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "data": [{"index": 0, "embedding": vector}],
                    "usage": {"prompt_tokens": 9, "total_tokens": 9},
                },
            )
        )
    ) as http:
        runtime = RuntimeModels(
            runtime_config(), {"MODEL_URL": "http://model.test", "MODEL_KEY": "k"}, http
        )
        with pytest.raises(ModelOutputError) as captured:
            runtime.embed(("a",), timeout_seconds=1)
        assert captured.value.usage.total_tokens == 9
        assert captured.value.usage.coverage == "complete"


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": -1},
        {"prompt_tokens": True},
        {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 9},
        {"completion_tokens": 3, "completion_tokens_details": {"reasoning_tokens": 4}},
        {"completion_tokens_details": []},
    ],
)
def test_generation_rejects_inconsistent_token_accounting(usage):
    body = {"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}], "usage": usage}
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    ) as http:
        runtime = RuntimeModels(
            runtime_config(), {"MODEL_URL": "http://model.test", "MODEL_KEY": "k"}, http
        )
        with pytest.raises(ModelOutputError) as captured:
            runtime.generate(
                "extraction", system="s", user="u", max_output_tokens=1024, timeout_seconds=1
            )
        assert captured.value.usage is None


def test_generation_invalid_content_without_usage_keeps_metering_unavailable():
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"choices": []}))
    ) as http:
        runtime = RuntimeModels(
            runtime_config(), {"MODEL_URL": "http://model.test", "MODEL_KEY": "k"}, http
        )
        with pytest.raises(ModelOutputError) as captured:
            runtime.generate(
                "extraction", system="s", user="u", max_output_tokens=1024, timeout_seconds=1
            )
        assert captured.value.usage.total_tokens is None
        assert captured.value.usage.coverage == "unavailable"


@pytest.mark.parametrize("split", [None, False, True])
def test_chat_reasoning_split_preserves_explicit_boolean_on_wire(split):
    base = runtime_config()
    values = base.models.model_dump(mode="json")
    values["vlm"]["reasoning_split"] = split
    configured = base.model_copy(update={"models": ModelsConfig.model_validate(values)})
    seen = []

    def respond(request):
        seen.append(json.loads(request.content))
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        RuntimeModels(
            configured, {"MODEL_URL": "https://model.example/v1", "MODEL_KEY": "test"}, http
        ).generate(
            "extraction",
            system="Return JSON.",
            user="Hello.",
            max_output_tokens=1024,
            timeout_seconds=2,
        )
    if split is None:
        assert "reasoning_split" not in seen[0]
    else:
        assert seen[0]["reasoning_split"] is split


@pytest.mark.parametrize("protocol", ["openai_responses", "anthropic_messages"])
@pytest.mark.parametrize("vision", [False, True])
def test_generation_protocol_wire_contract_and_visible_result(protocol, vision):
    base = runtime_config()
    values = base.models.model_dump(mode="json")
    values["vlm"]["protocol"] = protocol
    values["vlm"]["reasoning_mode"] = "provider_default"
    configured = base.model_copy(update={"models": ModelsConfig.model_validate(values)})
    observed = []

    def respond(request):
        payload = json.loads(request.content)
        observed.append(payload)
        if protocol == "openai_responses":
            assert request.url.path == "/v1/responses"
            assert request.headers["authorization"] == "Bearer test"
            assert "max_output_tokens" not in payload
            assert payload["instructions"] == "Return JSON."
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "{}"}],
                        }
                    ],
                    "usage": {"input_tokens": 4, "output_tokens": 3, "total_tokens": 7},
                },
            )
        assert request.url.path == "/v1/messages"
        assert request.headers["x-api-key"] == "test"
        assert request.headers["anthropic-version"]
        assert payload["max_tokens"] == 128_000
        return httpx.Response(
            200,
            json={
                "type": "message",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "{}"}],
                "usage": {
                    "input_tokens": 4,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "output_tokens": 3,
                },
            },
        )

    endpoint = (
        "https://model.example/v1" if protocol == "openai_responses" else "https://model.example"
    )
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        models = RuntimeModels(configured, {"MODEL_URL": endpoint, "MODEL_KEY": "test"}, http)
        if vision:
            result = models.generate_vision(
                b"image",
                media_type="image/png",
                system="Return JSON.",
                user="Describe image.",
                max_output_tokens=None,
                timeout_seconds=2,
            )
        else:
            result = models.generate(
                "extraction",
                system="Return JSON.",
                user="Hello.",
                max_output_tokens=None,
                timeout_seconds=2,
            )
    assert result.content == "{}"
    assert result.usage.input_tokens == 4
    assert result.usage.output_tokens == 3
    serialized = json.dumps(observed[0])
    assert ("aW1hZ2U=" in serialized) is vision


@pytest.mark.parametrize(
    "protocol,body,expected_error",
    [
        (
            "openai_responses",
            {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": None,
            },
            ModelOutputTooLongError,
        ),
        (
            "anthropic_messages",
            {"stop_reason": "max_tokens", "content": None},
            ModelOutputTooLongError,
        ),
        ("openai_chat", {"choices": []}, ModelEnvelopeError),
        ("openai_chat", {"error": {"message": "rejected"}}, ModelOutputError),
        ("anthropic_messages", {"stop_reason": "refusal", "content": None}, ModelOutputError),
        (
            "anthropic_messages",
            {"stop_reason": "tool_use", "content": [{"type": "tool_use"}]},
            ModelOutputError,
        ),
        ("openai_responses", {"status": "failed", "output": None}, ModelOutputError),
        (
            "openai_responses",
            {
                "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}],
                "usage": {"input_tokens": 10, "output_tokens": 2},
            },
            ModelOutputError,
        ),
        (
            "openai_responses",
            {
                "status": "completed",
                "output": [
                    None,
                    {"type": "message", "content": [{"type": "refusal", "refusal": "no"}]},
                ],
            },
            ModelOutputError,
        ),
        (
            "openai_chat",
            {
                "choices": [
                    {"finish_reason": "stop", "message": {"content": "<think>private</think> "}}
                ]
            },
            ModelEmptyContentError,
        ),
        (
            "openai_chat",
            {"choices": [{"finish_reason": "stop", "message": {"content": "<think>unfinished"}}]},
            ModelOutputError,
        ),
        (
            "openai_responses",
            {"status": "completed", "output": [{"type": "reasoning"}]},
            ModelEmptyContentError,
        ),
        (
            "openai_responses",
            {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [],
            },
            ModelOutputTooLongError,
        ),
        (
            "openai_responses",
            {
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}],
            },
            ModelOutputError,
        ),
        (
            "anthropic_messages",
            {"stop_reason": "refusal", "content": [{"type": "text", "text": "no"}]},
            ModelOutputError,
        ),
        (
            "anthropic_messages",
            {"stop_reason": "max_tokens", "content": [{"type": "text", "text": "partial"}]},
            ModelOutputTooLongError,
        ),
        (
            "anthropic_messages",
            {
                "stop_reason": "end_turn",
                "content": [{"type": "thinking", "thinking": "not an answer"}],
            },
            ModelEmptyContentError,
        ),
    ],
)
def test_protocols_reject_incomplete_refused_or_reasoning_only_output(
    protocol, body, expected_error
):
    base = runtime_config()
    values = base.models.model_dump(mode="json")
    values["vlm"].update(protocol=protocol, reasoning_mode="provider_default")
    config = base.model_copy(update={"models": ModelsConfig.model_validate(values)})
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))
        ) as http,
        pytest.raises(ModelOutputError) as captured,
    ):
        RuntimeModels(
            config, {"MODEL_URL": "https://model.example", "MODEL_KEY": "test"}, http
        ).generate(
            "extraction",
            system="Return JSON",
            user="Input",
            max_output_tokens=1024,
            timeout_seconds=2,
        )
    assert type(captured.value) is expected_error


@pytest.mark.parametrize("split", [False, True])
def test_chat_reasoning_split_changes_index_identity(split):
    from oam.indexing.identity import index_generation

    base = runtime_config()
    values = base.models.model_dump(mode="json")
    values["vlm"]["reasoning_split"] = split
    changed = base.model_copy(update={"models": ModelsConfig.model_validate(values)})
    environment = {"MODEL_URL": "https://model.example/v1", "MODEL_KEY": "test"}
    assert index_generation(base, environment) != index_generation(changed, environment)


@pytest.mark.parametrize(
    "protocol,body",
    [
        (
            "openai_responses",
            {
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "{}"}]}],
            },
        ),
        ("openai_responses", {"status": "completed", "output": [{}]}),
        ("anthropic_messages", {"stop_reason": "end_turn", "content": [{}]}),
        ("openai_responses", {"status": "completed", "output": [None]}),
        ("openai_responses", {"status": "completed"}),
        ("anthropic_messages", {"stop_reason": "end_turn"}),
        (
            "openai_responses",
            {"status": "incomplete", "incomplete_details": "malformed", "output": []},
        ),
        ("anthropic_messages", {"stop_reason": "end_turn", "content": [None]}),
    ],
)
def test_malformed_protocol_output_is_a_model_error(protocol, body):
    base = runtime_config()
    values = base.models.model_dump(mode="json")
    values["vlm"].update(protocol=protocol, reasoning_mode="provider_default")
    config = base.model_copy(update={"models": ModelsConfig.model_validate(values)})
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))
        ) as http,
        pytest.raises(ModelEnvelopeError),
    ):
        RuntimeModels(
            config, {"MODEL_URL": "https://model.example", "MODEL_KEY": "test"}, http
        ).generate(
            "extraction",
            system="Return JSON",
            user="Input",
            max_output_tokens=1024,
            timeout_seconds=2,
        )


@pytest.mark.parametrize(
    "body",
    [
        {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "output_text", "text": "{}"}],
                }
            ],
        },
        {
            "status": "completed",
            "output": [
                {"type": "function_call", "name": "x"},
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "{}"}],
                },
            ],
        },
        {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "status": "incomplete",
                    "content": [{"type": "output_text", "text": "{}"}],
                }
            ],
        },
    ],
)
def test_responses_rejects_non_final_or_actionable_output(body):
    base = runtime_config()
    values = base.models.model_dump(mode="json")
    values["vlm"].update(protocol="openai_responses", reasoning_mode="provider_default")
    config = base.model_copy(update={"models": ModelsConfig.model_validate(values)})
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))
        ) as http,
        pytest.raises(ModelOutputError),
    ):
        RuntimeModels(
            config, {"MODEL_URL": "https://model.example", "MODEL_KEY": "test"}, http
        ).generate(
            "extraction",
            system="Return JSON",
            user="Input",
            max_output_tokens=1024,
            timeout_seconds=2,
        )


def test_generation_logs_protocol_outcome_without_secret(caplog):
    import logging

    response = {
        "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 3},
    }
    with (
        caplog.at_level(logging.INFO, logger="oam.models.runtime"),
        httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))
        ) as http,
    ):
        RuntimeModels(
            runtime_config(),
            {"MODEL_URL": "https://model.example", "MODEL_KEY": "secret-value"},
            http,
        ).generate(
            "extraction",
            system="Return JSON",
            user="Input",
            max_output_tokens=1024,
            timeout_seconds=2,
        )
    assert "protocol=openai_chat role=extraction outcome=success" in caplog.text
    assert "finish_reason=stop completion_tokens=3" in caplog.text
    assert "secret-value" not in caplog.text
    import re

    call_ids = re.findall(r"call_id=([0-9a-f]{32})", caplog.text)
    assert len(call_ids) == 2 and call_ids[0] == call_ids[1]
