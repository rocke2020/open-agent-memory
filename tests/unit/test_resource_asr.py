import httpx
import pytest

from oam.config import load_config
from oam.models.runtime import ModelDispatchUnavailable, ModelOutputError, RuntimeModels
from oam.resources.types import ResourceParseError


def _transcribe(client, endpoint, wav_bytes):
    config = load_config("configs/defaults.yaml").config
    models = RuntimeModels(config, {"VLM_BASE_URL": endpoint, "VLM_API_KEY": "fake-key"}, client)
    return models.transcribe_audio(wav_bytes, resource=config.resource, timeout_seconds=2)


@pytest.mark.parametrize("endpoint", ["https://asr.example", "https://asr.example/v1/"])
def test_asr_posts_only_the_wav_and_reads_the_named_fields(endpoint):
    def respond(request):
        assert request.url == "https://asr.example/v1/tools/asr"
        assert request.method == "POST"
        assert request.headers["authorization"] == "Bearer fake-key"
        assert request.headers["content-type"].startswith("multipart/form-data;")
        body = request.read()
        assert b'name="file"; filename="clip.wav"' in body
        assert b"audio/wav" in body
        assert b"sample WAV bytes" in body
        assert body.count(b"Content-Disposition: form-data;") == 1
        return httpx.Response(200, json={"text": "Shelf seven.", "duration_ms": 2264})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert _transcribe(client, endpoint, b"sample WAV bytes") == {
            "text": "Shelf seven.",
            "duration_ms": 2264,
        }


@pytest.mark.parametrize(
    "payload",
    [None, {}, {"text": [], "duration_ms": 1}, {"text": "", "duration_ms": True}],
)
def test_asr_rejects_malformed_success_payload(payload):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    with httpx.Client(transport=transport) as client, pytest.raises(ModelOutputError) as failure:
        _transcribe(client, "https://asr.example", b"sample")
    assert failure.value.usage.coverage == "unavailable"


def test_asr_does_not_follow_redirects_even_when_client_follows_them():
    def respond(request):
        assert request.url.host == "asr.example"
        return httpx.Response(307, headers={"Location": "https://elsewhere.example"})

    with (
        httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True) as client,
        pytest.raises(httpx.HTTPStatusError),
    ):
        _transcribe(client, "https://asr.example", b"sample")


def test_audio_passages_reuse_successful_clips_after_failed_clip(monkeypatch):
    from types import SimpleNamespace

    from oam.resources import audio_passages

    config = load_config("configs/defaults.yaml").config
    cached = {}

    def checkpoint(stage, inputs, produce):
        cache_key = (stage, inputs["wav_sha256"])
        if cache_key not in cached:
            cached[cache_key] = produce()
        return cached[cache_key]

    store = SimpleNamespace(
        config=config, checkpoint=checkpoint, claim=SimpleNamespace(operation_id="test-operation")
    )
    monkeypatch.setattr(
        audio_passages,
        "audio_clips",
        lambda *args: iter(((0, 120_000, b"first"), (120_000, 124_000, b"second"))),
    )
    calls = []

    def transcribe(wav_bytes, **kwargs):
        calls.append(wav_bytes)
        if calls == [b"first", b"second"]:
            raise ResourceParseError("ASR failed")
        transcript = "" if wav_bytes == b"first" else "The blue folder is on shelf seven."
        return {"text": transcript, "duration_ms": 1500}

    arguments = (
        store,
        SimpleNamespace(transcribe_audio=transcribe),
        SimpleNamespace(content=b"retained bytes", media_type=SimpleNamespace(value="audio/wav")),
        "meeting.wav",
        {},
    )
    with pytest.raises(ResourceParseError, match="ASR failed"):
        audio_passages.audio_passages(*arguments, counter=None, fits=None)
    blocks, spans = audio_passages.audio_passages(*arguments, counter=None, fits=None)
    assert calls == [b"first", b"second", b"second"]
    assert [block.text for block in blocks] == ["The blue folder is on shelf seven."]
    assert spans[blocks[0].locator]["start_ms"] == 120_000
    assert spans[blocks[0].locator]["end_ms"] == 124_000


def test_worker_runtime_resolves_asr_from_supplied_environment():
    from threading import Event

    config = load_config("configs/defaults.yaml").config
    resource = config.resource.model_copy(
        update={"asr_endpoint_env": "ASR_TEST_BASE", "asr_api_key_env": "ASR_TEST_KEY"}
    )
    environment = {"ASR_TEST_BASE": "https://asr.example/v1", "ASR_TEST_KEY": "worker-key"}
    stop_event = Event()
    calls = []

    def respond(request):
        calls.append(request.url.path)
        assert request.headers["authorization"] == "Bearer worker-key"
        return httpx.Response(200, json={"text": "", "duration_ms": 1000})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        models = RuntimeModels(config, environment, client, stop_event=stop_event)
        assert models.transcribe_audio(b"wav", resource=resource, timeout_seconds=5) == {
            "text": "",
            "duration_ms": 1000,
        }
        stop_event.set()
        with pytest.raises(ModelDispatchUnavailable):
            models.transcribe_audio(b"wav", resource=resource, timeout_seconds=5)
    assert calls == ["/v1/tools/asr"]


def test_asr_rechecks_worker_shutdown_after_shared_admission():
    from threading import Event

    config = load_config("configs/defaults.yaml").config
    stop_event = Event()
    permit_events = []

    class Permit:
        permit_id = "permit-id"

        def dispatched(self):
            permit_events.append("dispatched")

        def complete(self):
            permit_events.append("completed")

    class Admission:
        def acquire_model(self, kind, *, background, timeout):
            assert kind == "llm" and background
            stop_event.set()
            return Permit()

    def respond(request):
        pytest.fail("ASR reached HTTP after worker shutdown")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        models = RuntimeModels(
            config,
            {"VLM_BASE_URL": "https://asr.example", "VLM_API_KEY": "fake-key"},
            client,
            background=True,
            admission=Admission(),
            stop_event=stop_event,
        )
        with pytest.raises(ModelDispatchUnavailable):
            models.transcribe_audio(b"wav", resource=config.resource, timeout_seconds=5)
    assert permit_events[-1] == "completed"
