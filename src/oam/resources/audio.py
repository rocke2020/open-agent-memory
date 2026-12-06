"""Validate supported recording containers and produce bounded WAV clips."""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
import wave
from collections.abc import Generator
from io import BytesIO
from typing import BinaryIO

from oam.config import ResourceConfig
from oam.resources.types import ResourceLimitError, ResourceParseError

AUDIO_TYPES = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".m4a": "audio/mp4",
    ".opus": "audio/opus",
    ".ac3": "audio/ac3",
}
_DEMUXERS = {
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/ogg": "ogg",
    "audio/flac": "flac",
    "audio/aac": "aac",
    "audio/mp4": "mov",
    "audio/opus": "ogg",
    "audio/ac3": "ac3",
}
_CODECS = {
    "audio/mpeg": {"mp3"},
    "audio/ogg": {"vorbis", "opus"},
    "audio/flac": {"flac"},
    "audio/aac": {"aac"},
    "audio/opus": {"opus"},
    "audio/ac3": {"ac3"},
}
_SAMPLE_RATE = 16000
_SAMPLE_BYTES = 2
AUDIO_CLIP_MS = 120_000
_CLIP_BYTES = AUDIO_CLIP_MS * _SAMPLE_RATE * _SAMPLE_BYTES // 1000


def _input(media_type: str) -> list[str]:
    demuxer = _DEMUXERS[media_type]
    # fd: reads a seekable stdin and exposes neither file paths nor network protocols.
    mov_options = ["-enable_drefs", "0"] if demuxer == "mov" else []
    return [
        "-v",
        "error",
        "-max_alloc",
        "67108864",
        "-max_streams",
        "16",
        "-protocol_whitelist",
        "fd",
        "-f",
        demuxer,
        *mov_options,
        "-i",
        "fd:",
    ]


def _run(command: list[str], original: BinaryIO, output: int | BinaryIO, timeout: float) -> bytes:
    try:
        result = subprocess.run(
            command,
            stdin=original,
            stdout=output,
            stderr=subprocess.DEVNULL,
            timeout=max(0.001, timeout),
            check=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise ResourceLimitError("Audio processing timed out") from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ResourceParseError("Audio processing failed") from exc
    return result.stdout or b""


def _probe(original: BinaryIO, media_type: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout

    def read_streams(*selection: str) -> list[dict]:
        original.seek(0)
        data = _run(
            [
                "ffprobe",
                *_input(media_type),
                *selection,
                "-read_intervals",
                "%+#32",
                "-count_frames",
                "-show_entries",
                "stream=codec_type,codec_name,sample_rate,channels,nb_read_frames"
                ":stream_disposition=attached_pic",
                "-of",
                "json",
            ],
            original,
            subprocess.PIPE,
            deadline - time.monotonic(),
        )
        return json.loads(data).get("streams", [])

    streams = read_streams()
    audio_streams = [stream for stream in streams if stream.get("codec_type") == "audio"]
    if not audio_streams or any(
        stream.get("codec_type") == "video"
        and not stream.get("disposition", {}).get("attached_pic")
        for stream in streams
    ):
        raise ResourceParseError(
            "Recording must contain audio and may only include still cover art"
        )
    codecs = _CODECS.get(media_type)
    if codecs and any(stream.get("codec_name") not in codecs for stream in audio_streams):
        raise ResourceParseError("Audio codec does not match the declared media type")
    first_audio = audio_streams[0]
    # Another track can occupy the entire packet window before the primary audio starts.
    if len(streams) > 1 and not int(first_audio.get("nb_read_frames", 0)):
        selected = read_streams("-select_streams", "a:0")
        if selected:
            first_audio = selected[0]
    if any(
        int(first_audio.get(field, 0)) <= 0
        for field in ("sample_rate", "channels", "nb_read_frames")
    ):
        raise ResourceParseError("Recording contains no decodable audio frames")


def _check_header(content: bytes, media_type: str) -> None:
    if media_type == "audio/wav" and (
        content[:4] not in {b"RIFF", b"RF64"} or content[8:12] != b"WAVE"
    ):
        raise ResourceParseError("Recording is missing the WAV container header")
    if media_type in {"audio/ogg", "audio/opus"} and not content.startswith(b"OggS"):
        raise ResourceParseError("Recording is missing the Ogg container header")
    if media_type == "audio/flac" and not content.startswith((b"fLaC", b"ID3")):
        raise ResourceParseError("Recording is missing the FLAC container header")
    if media_type == "audio/mp4" and content[4:8] != b"ftyp":
        raise ResourceParseError("Recording is missing the MPEG-4 container header")


def validate_audio(content: bytes, media_type: str) -> None:
    _check_header(content, media_type)
    with tempfile.TemporaryFile() as original:
        original.write(content)
        _probe(original, media_type, 5)


def audio_clips(
    content: bytes, media_type: str, limits: ResourceConfig
) -> Generator[tuple[int, int, bytes]]:
    """Yield sample-aligned clips only after the complete recording fits within budget."""
    if len(content) > limits.max_bytes:
        raise ResourceLimitError("Recording exceeds the Resource byte limit")
    _check_header(content, media_type)
    deadline = time.monotonic() + limits.audio_decode_timeout_seconds
    max_pcm_bytes = limits.max_audio_seconds * _SAMPLE_RATE * _SAMPLE_BYTES
    with tempfile.TemporaryFile() as original, tempfile.TemporaryFile() as pcm:
        original.write(content)
        _probe(original, media_type, deadline - time.monotonic())
        original.seek(0)
        _run(
            [
                "ffmpeg",
                "-nostdin",
                "-xerror",
                "-copyts",
                *_input(media_type),
                "-map",
                "0:a:0",
                "-af",
                "aresample=16000:async=1:min_hard_comp=0:first_pts=0",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                "-f",
                "s16le",
                "-t",
                f"{limits.max_audio_seconds}.001",
                "-fs",
                str(max_pcm_bytes + _SAMPLE_BYTES),
                "pipe:1",
            ],
            original,
            pcm,
            deadline - time.monotonic(),
        )
        size = pcm.tell()
        if not size:
            raise ResourceParseError("Recording contains no decodable samples")
        if size > max_pcm_bytes:
            raise ResourceLimitError("Recording exceeds the Resource audio duration limit")
        pcm.seek(0)
        for offset in range(0, size, _CLIP_BYTES):
            clip = pcm.read(_CLIP_BYTES)
            wav = BytesIO()
            with wave.open(wav, "wb") as writer:
                writer.setparams((1, _SAMPLE_BYTES, _SAMPLE_RATE, 0, "NONE", ""))
                writer.writeframes(clip)
            # Round end up to keep short final samples within the cited interval.
            bytes_per_ms = _SAMPLE_RATE * _SAMPLE_BYTES // 1000
            yield (
                offset // bytes_per_ms,
                (offset + len(clip) + bytes_per_ms - 1) // bytes_per_ms,
                wav.getvalue(),
            )
