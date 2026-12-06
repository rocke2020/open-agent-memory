import wave
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from shutil import which
from types import SimpleNamespace

import httpx
import pytest

from oam.api.app import create_app
from oam.api.runtime import DatabaseRuntime
from oam.db.inspection import SourceInspector

PATH = "/v1/users/lin/resources/r/original"


def _app(monkeypatch, content, media_type):
    calls = []

    class Runtime:
        config = SimpleNamespace(
            resource=SimpleNamespace(
                max_bytes=len(content), max_audio_seconds=140, audio_decode_timeout_seconds=5
            )
        )
        get_resource_original = DatabaseRuntime.get_resource_original

        def __init__(self):
            self.pool = SimpleNamespace(connection=self.connect)

        @contextmanager
        def connect(self):
            yield object()

        def _authorize(self, connection, actor, user_id, permission):
            assert (user_id, permission) == ("lin", "memory:read")
            return object()

    def original(self, connection, authority, resource_id, *, expected_version):
        calls.append(expected_version)
        return (content, media_type) if expected_version in {None, 2} else None

    monkeypatch.setattr(SourceInspector, "get_original", original)
    app = create_app(Path("configs/oam.yaml"), runtime=Runtime())
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer synthetic"},
    ), calls


@pytest.mark.skipif(which("ffmpeg") is None, reason="requires FFmpeg")
async def test_audio_preview_is_version_bound_clip_and_original_bytes_stay_exact(monkeypatch):
    source = BytesIO()
    with wave.open(source, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", ""))
        wav.writeframes(bytes(120 * 8000 * 2) + b"\x00\x20" * 8000)
    content = source.getvalue()
    client, calls = _app(monkeypatch, content, "audio/wav")
    async with client:
        clip = await client.get(f"{PATH}?version=2&audio_start_ms=120000")
        old_clip = await client.get(f"{PATH}?version=1&audio_start_ms=120000")
        beyond_end = await client.get(f"{PATH}?version=2&audio_start_ms=240000")
        original = await client.get(PATH)
    assert clip.status_code == 200
    assert clip.headers["Content-Type"] == "audio/wav"
    with wave.open(BytesIO(clip.content)) as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
        assert wav.getnframes() == 16000
        assert wav.readframes(wav.getnframes()).strip(b"\x00")
    assert old_clip.status_code == 404
    assert beyond_end.status_code == 404
    assert original.content == content
    assert calls == [2, 1, 2, None]


async def test_audio_preview_rejects_missing_version_bad_start_asset_and_non_audio(monkeypatch):
    client, calls = _app(monkeypatch, b"hello", "text/plain")
    async with client:
        for query in [
            "audio_start_ms=0",
            "version=2&audio_start_ms=-1",
            "version=2&audio_start_ms=ABC",
            "version=2&audio_start_ms=1",
            "version=2&audio_start_ms=0&asset=page:1",
        ]:
            assert (await client.get(f"{PATH}?{query}")).status_code == 422
        assert (await client.get(f"{PATH}?version=2&audio_start_ms=0")).status_code == 404
    assert calls == [2]
