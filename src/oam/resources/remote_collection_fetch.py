"""Deadline-bounded public HTTPS fetch using the Resource DNS pinning boundary."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from urllib.parse import quote, urljoin

from oam.resources.url_fetch import (
    ResourceFetchUnavailable,
    ResourceURLRejected,
    _PinnedHTTPSConnection,
    _resolve_public_address,
    _validate_url,
)


def _download(
    url: str, max_bytes: int, timeout: float, approved_origins=(), _hops=0, follow_redirects=True
) -> tuple[bytes, str]:
    parsed = _validate_url(url)
    host = parsed.hostname.encode("idna").decode("ascii")
    port = parsed.port or 443
    connection = _PinnedHTTPSConnection(host, _resolve_public_address(host, port), port, timeout)
    target = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if parsed.query:
        target += "?" + quote(parsed.query, safe="=&%/:?+,$@!;*'()-._~")
    try:
        connection.request(
            "GET",
            target,
            headers={
                "Accept-Encoding": "identity",
                "Connection": "close",
                "User-Agent": "OAM-Resource/1",
            },
        )
        response = connection.getresponse()
        if response.status in {301, 302, 303, 307, 308}:
            if _hops >= 5:
                raise ResourceURLRejected("Remote collection redirect limit exceeded")
            location = response.getheader("Location")
            if not location:
                raise ResourceURLRejected("Remote collection redirect lacks a location")
            next_url = urljoin(url, location)
            destination = _validate_url(next_url)
            origin = (parsed.scheme, parsed.hostname.lower(), parsed.port or 443)
            allowed = {origin}
            for value in approved_origins:
                item = _validate_url(value)
                allowed.add((item.scheme, item.hostname.lower(), item.port or 443))
            if (
                destination.scheme,
                destination.hostname.lower(),
                destination.port or 443,
            ) not in allowed:
                raise ResourceURLRejected("Remote collection redirect origin is unapproved")
            if not follow_redirects:
                return next_url.encode(), "application/x-oam-redirect"
            connection.close()
            return _download(next_url, max_bytes, timeout, approved_origins, _hops + 1)
        if parsed.path == "/robots.txt" and response.status in {401, 403, 404, 410}:
            policy = "Disallow: /" if response.status in {401, 403} else "Allow: /"
            return ("User-agent: *\n" + policy + "\n").encode(), "text/plain"
        if response.status != 200:
            raise ResourceFetchUnavailable(
                f"Remote collection request returned HTTP {response.status}"
            )
        if response.getheader("Content-Encoding", "identity").lower() != "identity":
            raise ResourceURLRejected("Compressed transfer is unsupported")
        body = response.read(max_bytes + 1)
        if not body or len(body) > max_bytes:
            raise ResourceURLRejected("Remote collection body exceeds limit or is empty")
        length = response.getheader("Content-Length")
        if length is not None and int(length) != len(body):
            raise ResourceFetchUnavailable("Remote collection body is incomplete")
        return body, response.getheader("Content-Type", "application/octet-stream").split(";")[
            0
        ].strip().lower()
    finally:
        connection.close()


def fetch_public(
    url: str, *, max_bytes: int, timeout_seconds: float, approved_origins=(), follow_redirects=True
) -> tuple[bytes, str]:
    _validate_url(url)
    try:
        result = subprocess.run(
            [sys.executable, "-m", __name__],
            input=json.dumps(
                {
                    "url": url,
                    "max_bytes": max_bytes,
                    "timeout": timeout_seconds,
                    "approved_origins": approved_origins,
                    "follow_redirects": follow_redirects,
                }
            ).encode(),
            capture_output=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ResourceFetchUnavailable("Remote collection fetch timed out") from exc
    if result.returncode:
        raise ResourceFetchUnavailable("Remote collection fetch failed")
    decoded = json.loads(result.stdout)
    body = base64.b64decode(decoded["content"], validate=True)
    if len(body) > max_bytes:
        raise ResourceURLRejected("Remote collection body exceeds limit")
    return body, decoded["media_type"]


if __name__ == "__main__":
    try:
        request = json.loads(sys.stdin.buffer.read(16384))
        body, media_type = _download(
            request["url"],
            request["max_bytes"],
            request["timeout"],
            request.get("approved_origins", []),
            follow_redirects=request.get("follow_redirects", True),
        )
        sys.stdout.write(
            json.dumps({"content": base64.b64encode(body).decode(), "media_type": media_type})
        )
    except Exception:
        raise SystemExit(2) from None
