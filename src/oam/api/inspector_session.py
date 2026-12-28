"""Browser sign-in for the bundled Inspector, independent of API bearers."""

import json
from dataclasses import dataclass, field
from hmac import compare_digest, digest
from time import time

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from oam.auth.modes import MAX_INSPECTOR_LOGIN_BYTES, InspectorAccess

COOKIE = "oam_inspector_session"
CLOCK_SKEW_SECONDS = 60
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
        age = int(time()) - int(issued)
        return -CLOCK_SKEW_SECONDS <= age <= SESSION_SECONDS and compare_digest(
            signature, self._sign(issued)
        )


def _secure(request: Request) -> bool:
    forwarded = request.headers.get("x-forwarded-proto")
    if forwarded:
        return forwarded.partition(",")[0].strip().lower() == "https"
    return request.url.scheme == "https"


def denied(status: int) -> JSONResponse:
    code = "AuthenticationFailed" if status == 401 else "InspectorAccessDenied"
    return JSONResponse({"detail": {"code": code, "retryable": False}}, status_code=status)


async def exchange(request: Request, login: InspectorLogin | None) -> Response:
    # Already-open Inspectors through 0.3.11 expect an empty 204 on success.
    response = (
        Response(status_code=204)
        if request.headers.get("x-oam-inspector") == "session"
        else JSONResponse({"success": True})
    )
    secure = _secure(request)
    if request.method == "DELETE":
        response.delete_cookie(COOKIE, secure=secure, httponly=True, samesite="lax")
        # Clear the pre-0.3.12 cookie too during a rolling upgrade.
        response.delete_cookie(
            "oam_inspector", path="/v1/", secure=secure, httponly=True, samesite="lax"
        )
        return response
    if login is None:
        return JSONResponse({"detail": {"code": "CapabilityUnavailable"}}, status_code=503)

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
        return JSONResponse({"detail": {"code": "InvalidRequest"}}, status_code=400)
    response.set_cookie(
        COOKIE,
        login.issue(),
        max_age=SESSION_SECONDS,
        secure=secure,
        httponly=True,
        samesite="lax",
    )
    return response
