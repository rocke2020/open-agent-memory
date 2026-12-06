"""DeepSeek's clip-level speech recognition HTTP contract."""

from urllib.parse import urlsplit

import httpx

from oam.resources.types import ResourceParseError


def asr_url(endpoint: str) -> str:
    endpoint = endpoint.rstrip("/")
    try:
        url = urlsplit(endpoint)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.port == 0
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
        ):
            raise ValueError
    except ValueError:
        raise ResourceParseError("ASR endpoint must be an HTTP(S) base URL") from None
    version = "" if url.path.endswith("/v1") else "/v1"
    return f"{endpoint}{version}/tools/asr"


def parse_asr_response(response: httpx.Response) -> dict[str, str | int]:
    response.raise_for_status()
    try:
        result = response.json()
    except ValueError:
        raise ResourceParseError("ASR response is not valid JSON") from None
    if not isinstance(result, dict):
        raise ResourceParseError("ASR response must be an object")
    transcript = result.get("text")
    duration_ms = result.get("duration_ms")
    if (
        not isinstance(transcript, str)
        or "\x00" in transcript
        or type(duration_ms) is not int
        or duration_ms < 0
    ):
        raise ResourceParseError("ASR response requires text and a nonnegative integer duration_ms")
    try:
        transcript.encode("utf-8")
    except UnicodeEncodeError:
        raise ResourceParseError("ASR response contains invalid Unicode text") from None
    return {"text": transcript.strip(), "duration_ms": duration_ms}
