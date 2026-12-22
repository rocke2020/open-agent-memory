"""Same-origin sign-in for the bundled Inspector, independent of API bearers."""

import json
from dataclasses import dataclass, field
from hmac import compare_digest, digest
from time import time

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from oam.auth.modes import MAX_INSPECTOR_LOGIN_BYTES, InspectorAccess

COOKIE = "oam_inspector"
COOKIE_PATH = "/v1/"
SESSION_SECONDS = 24 * 60 * 60


@dataclass(frozen=True, slots=True)
class InspectorLogin:
    key: bytes = field(repr=False)
    access: InspectorAccess

    def _sign(self, issued: str) -> str:
        binding = self.access.root_digest + self.access.tenant_id.encode()
        message = b"oam-inspector-v1:" + issued.encode() + b":" + binding
        return digest(self.key, message, "sha256").hex()

    def issue(self) -> str:
        issued = str(int(time()))
        return f"{issued}.{self._sign(issued)}"

    def valid(self, cookie: str) -> bool:
        issued, _, signature = cookie.partition(".")
        if not (cookie.isascii() and len(issued) <= 12 and issued.isdecimal()):
            return False
        return 0 <= time() - int(issued) < SESSION_SECONDS and compare_digest(
            signature, self._sign(issued)
        )


def same_origin(request: Request) -> bool:
    # A custom header also prevents a simple cross-origin form or image request.
    headers = request.headers
    return (
        headers.get("x-oam-inspector") == "session"
        and "authorization" not in headers
        and headers.get("sec-fetch-site", "same-origin") == "same-origin"
        and headers.get("origin") in (None, f"{request.url.scheme}://{request.url.netloc}")
    )


def denied(status: int) -> JSONResponse:
    code = "AuthenticationFailed" if status == 401 else "InspectorAccessDenied"
    return JSONResponse({"detail": {"code": code, "retryable": False}}, status_code=status)


async def exchange(request: Request, login: InspectorLogin | None) -> Response:
    if login is None:
        return Response(status_code=404)
    if not same_origin(request):
        return denied(403)
    response = Response(status_code=204)
    secure = request.url.scheme == "https"
    if request.method == "DELETE":
        response.delete_cookie(
            COOKIE, path=COOKIE_PATH, secure=secure, httponly=True, samesite="strict"
        )
        return response

    # Never echo submitted credentials in framework validation errors.
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_INSPECTOR_LOGIN_BYTES:
            return Response(status_code=413)
        body.extend(chunk)
    try:
        payload = json.loads(body)
        key = payload.get("key") if isinstance(payload, dict) else None
        if not isinstance(key, str) or not compare_digest(key.encode(), login.key):
            return denied(401)
    except (ValueError, RecursionError):
        return denied(401)
    response.set_cookie(
        COOKIE,
        login.issue(),
        max_age=SESSION_SECONDS,
        path=COOKIE_PATH,
        secure=secure,
        httponly=True,
        samesite="strict",
    )
    return response
