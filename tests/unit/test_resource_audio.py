import shutil
import struct
import subprocess
import wave
from io import BytesIO

import pytest

from oam.resources.formats import upload_media_type
from oam.resources.types import ResourceLimitError
from oam.resources.url_fetch import _validate_content

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="requires FFmpeg")


def _right_channel_wav(seconds: int) -> bytes:
    result = BytesIO()
    with wave.open(result, "wb") as out:
        out.setparams((2, 2, 16000, 0, "NONE", ""))
        out.writeframes(struct.pack("<hh", 0, 10000) * (seconds * 16000))
    return result.getvalue()


@pytest.mark.parametrize(
    ("suffix", "mime", "encoder", "muxer"),
    [
        ("mp3", "audio/mpeg", "libmp3lame", "mp3"),
        ("wav", "audio/wav", "pcm_s16le", "wav"),
        ("ogg", "audio/ogg", "vorbis", "ogg"),
        ("flac", "audio/flac", "flac", "flac"),
        ("aac", "audio/aac", "aac", "adts"),
        ("m4a", "audio/mp4", "aac", "mp4"),
        ("opus", "audio/opus", "libopus", "ogg"),
        ("ac3", "audio/ac3", "ac3", "ac3"),
    ],
)
def test_supported_audio_is_admitted_and_decoded(tmp_path, suffix, mime, encoder, muxer):
    from oam.config import ResourceConfig

    path = tmp_path / f"recording.{suffix}"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            "pipe:0",
            "-c:a",
            encoder,
            "-strict",
            "experimental",
            "-f",
            muxer,
            str(path),
        ],
        input=_right_channel_wav(1),
        check=True,
    )
    original = path.read_bytes()
    assert upload_media_type(original, path.name, "application/octet-stream") == mime
    assert _validate_content(original, mime, len(original)) == original
    detected = "audio/ogg" if mime == "audio/opus" else mime
    assert upload_media_type(original, "recording", "application/octet-stream") == detected

    from oam.resources.audio import audio_clips

    limits = ResourceConfig.model_construct(
        max_bytes=len(original), max_audio_seconds=5, audio_decode_timeout_seconds=10
    )
    [(start, end, clip)] = list(audio_clips(original, mime, limits))
    assert start == 0
    assert 900 <= end <= 1200
    with wave.open(BytesIO(clip)) as decoded:
        assert (decoded.getnchannels(), decoded.getsampwidth(), decoded.getframerate()) == (
            1,
            2,
            16000,
        )
        assert decoded.readframes(decoded.getnframes()).strip(b"\x00")


def test_audio_decoder_enforces_recording_limit_before_yielding():
    from oam.config import ResourceConfig
    from oam.resources.audio import audio_clips

    original = _right_channel_wav(121)
    limits = ResourceConfig.model_construct(
        max_bytes=len(original), max_audio_seconds=120, audio_decode_timeout_seconds=10
    )
    with pytest.raises(ResourceLimitError):
        next(audio_clips(original, "audio/wav", limits))


def test_audio_clips_keep_contiguous_sample_ranges():
    from oam.config import ResourceConfig
    from oam.resources.audio import audio_clips

    original = _right_channel_wav(121)
    limits = ResourceConfig.model_construct(
        max_bytes=len(original), max_audio_seconds=121, audio_decode_timeout_seconds=10
    )
    clips = list(audio_clips(original, "audio/wav", limits))
    assert [(start, end) for start, end, _ in clips] == [(0, 120000), (120000, 121000)]
    for start, end, clip in clips:
        with wave.open(BytesIO(clip)) as decoded:
            assert decoded.getnframes() == (end - start) * 16


def test_wrong_bytes_are_refused_even_with_an_audio_extension():
    with pytest.raises(ValueError):
        upload_media_type(b"RIFFfakeWAVE\x00", "note.wav", "audio/x-wav")


def test_mpeg4_video_disguised_as_audio_is_refused(tmp_path):
    path = tmp_path / "video.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=size=32x32:rate=2",
            "-f",
            "lavfi",
            "-i",
            "anullsrc",
            "-t",
            "1",
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )
    with pytest.raises(ValueError):
        upload_media_type(path.read_bytes(), "note.m4a", "audio/mp4")


def test_wav_alias_keeps_canonical_media_type():
    assert upload_media_type(_right_channel_wav(1), "note.wav", "audio/x-wav") == "audio/wav"


def test_url_audio_alias_is_normalized_before_fetch():
    from oam.contracts.retain import RetainURLDocument

    document = RetainURLDocument.model_validate(
        {
            "input_type": "document_url",
            "user_id": "listener",
            "url": "https://example.org/note.wav",
            "media_type": "audio/x-wav",
        }
    )
    assert document.media_type == "audio/wav"


def test_decoder_preserves_mpeg4_audio_start_offset(tmp_path):
    from oam.config import ResourceConfig
    from oam.resources.audio import audio_clips

    path = tmp_path / "late.m4a"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-itsoffset", "1", "-i", "pipe:0", "-c:a", "aac", str(path)],
        input=_right_channel_wav(1),
        check=True,
    )
    content = path.read_bytes()
    limits = ResourceConfig.model_construct(
        max_bytes=len(content), max_audio_seconds=5, audio_decode_timeout_seconds=10
    )
    [(start, end, clip)] = list(audio_clips(content, "audio/mp4", limits))
    assert start == 0
    assert 1900 <= end <= 2100
    with wave.open(BytesIO(clip)) as decoded:
        assert decoded.readframes(14400) == bytes(28800)
        assert decoded.readframes(decoded.getnframes()).strip(b"\x00")


def test_mpeg4_with_attached_cover_is_audio(tmp_path):
    from PIL import Image

    image = tmp_path / "cover.png"
    Image.new("RGB", (16, 16), "red").save(image)
    path = tmp_path / "cover.m4a"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            "pipe:0",
            "-i",
            str(image),
            "-map",
            "0:a",
            "-map",
            "1:v",
            "-c:a",
            "aac",
            "-c:v",
            "png",
            "-disposition:v",
            "attached_pic",
            str(path),
        ],
        input=_right_channel_wav(1),
        check=True,
    )
    assert upload_media_type(path.read_bytes(), path.name, None) == "audio/mp4"


def test_ogg_accepts_opus_with_generic_mime_but_opus_requires_its_codec(tmp_path):
    path = tmp_path / "recording.opus"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", "-c:a", "libopus", str(path)],
        input=_right_channel_wav(1),
        check=True,
    )
    content = path.read_bytes()
    assert upload_media_type(content, path.name, "audio/ogg") == "audio/opus"
    assert upload_media_type(content, "recording.ogg", "audio/ogg") == "audio/ogg"
    assert _validate_content(content, "audio/ogg", len(content)) == content

    vorbis_path = tmp_path / "recording.ogg"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            "pipe:0",
            "-c:a",
            "vorbis",
            "-strict",
            "experimental",
            str(vorbis_path),
        ],
        input=_right_channel_wav(1),
        check=True,
    )
    with pytest.raises(ValueError, match="codec"):
        upload_media_type(vorbis_path.read_bytes(), "recording.opus", "audio/opus")


@pytest.mark.parametrize(
    ("suffix", "header"),
    [
        ("mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00"),
        ("wav", b"RIFF\x00\x00\x00\x00WAVE"),
        ("ogg", b"OggS\x00"),
        ("flac", b"fLaC"),
        ("aac", b"\xff\xf1\x50\x80\x00\x1f\xfc"),
        ("m4a", b"\x00\x00\x00\x18ftypM4A "),
        ("opus", b"OggS\x00"),
        ("ac3", b"\x0b\x77"),
    ],
)
def test_audio_admission_requires_more_than_a_plausible_filename_or_header(suffix, header):
    for supplied in (b"this is text", bytes(2048), header + bytes(2048)):
        with pytest.raises(ValueError):
            upload_media_type(supplied, f"bad.{suffix}", None)


def test_flac_streaminfo_without_valid_audio_is_refused(tmp_path):
    path = tmp_path / "recording.flac"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", "-c:a", "flac", str(path)],
        input=_right_channel_wav(1),
        check=True,
    )
    original = path.read_bytes()
    # Retain the signature and complete STREAMINFO block, then replace all audio frames.
    corrupt = original[:4] + b"\x80" + original[5:42] + bytes(2048)
    with pytest.raises(ValueError):
        upload_media_type(corrupt, path.name, None)


def test_id3_tagged_flac_is_admitted(tmp_path):
    path = tmp_path / "recording.flac"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", "-c:a", "flac", str(path)],
        input=_right_channel_wav(1),
        check=True,
    )
    original = b"ID3\x04\x00\x00\x00\x00\x00\x00" + path.read_bytes()
    assert upload_media_type(original, path.name, None) == "audio/flac"


def test_multitrack_m4a_admits_a_delayed_first_track(tmp_path):
    from oam.config import load_config
    from oam.resources.audio import audio_clips

    path = tmp_path / "two-tracks.m4a"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=500:duration=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=300:duration=4",
            "-filter_complex",
            "[0:a]asetpts=PTS+3/TB[late]",
            "-map",
            "[late]",
            "-map",
            "1:a",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )
    content = path.read_bytes()
    assert upload_media_type(content, path.name, None) == "audio/mp4"
    limits = load_config("configs/defaults.yaml").config.resource
    [(start, end, clip)] = audio_clips(content, "audio/mp4", limits)
    assert start == 0 and 3900 < end < 4100
    with wave.open(BytesIO(clip)) as decoded:
        assert decoded.readframes(16000 * 2) == bytes(16000 * 2 * 2)
        assert decoded.readframes(decoded.getnframes()).strip(b"\x00")
