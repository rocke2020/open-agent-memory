from pathlib import Path

import pytest

from oam.api import inspector_session
from oam.api.app import create_app
from oam.auth.modes import InspectorAccess
from oam.config import ConfigurationError


def test_signed_cookie_expires_and_cannot_move_between_tenants_or_replicas_with_other_keys(
    monkeypatch,
):
    now = 1800000000
    monkeypatch.setattr(inspector_session, "time", lambda: now)
    access = InspectorAccess(b"d" * 32, "tenant-a")
    login = inspector_session.InspectorLogin(b"w" * 32, access)
    cookie = login.issue()
    assert inspector_session.InspectorLogin(b"w" * 32, access).valid(cookie)
    assert not inspector_session.InspectorLogin(b"r" * 32, access).valid(cookie)
    assert not inspector_session.InspectorLogin(
        b"w" * 32, InspectorAccess(b"d" * 32, "tenant-b")
    ).valid(cookie)
    assert not inspector_session.InspectorLogin(
        b"w" * 32, InspectorAccess(b"e" * 32, "tenant-a")
    ).valid(cookie)
    for malformed in ("", ".", cookie + "x", "invalid", "9" * 5000 + ".abc", "123.£"):
        assert not login.valid(malformed)
    now += 86399
    assert login.valid(cookie)
    now += 1
    assert not login.valid(cookie)


@pytest.mark.parametrize(
    "web, root", [("short", "root"), ("x" * 32, None), ("w" * 32, "w" * 32), ("o" * 32, "root")]
)
def test_invalid_web_login_config_fails_before_exposing_collections(monkeypatch, web, root):
    if root is None:
        monkeypatch.delenv("OAM_ROOT_API_KEY", raising=False)
    else:
        monkeypatch.setenv("OAM_ROOT_API_KEY", root)
    monkeypatch.setenv("OAM_WEB_ACCESS_KEY", web)
    monkeypatch.setenv("OAM_OPERATOR_API_KEY", "o" * 32)
    with pytest.raises(ConfigurationError, match="OAM_WEB_ACCESS_KEY"):
        create_app(Path(__file__).parents[2] / "deploy/standalone/oam.yaml")


@pytest.mark.parametrize(
    "key",
    ["a" * 4087, '"' * 2044, "a" * 20 + "\n" + "b" * 20, "a" * 20 + "\r" + "b" * 20],
    ids=["over-login-limit", "escaped-over-limit", "line-feed", "carriage-return"],
)
def test_rejects_web_keys_the_browser_cannot_submit(monkeypatch, key):
    monkeypatch.setenv("OAM_ROOT_API_KEY", "root")
    monkeypatch.setenv("OAM_WEB_ACCESS_KEY", key)
    with pytest.raises(ConfigurationError, match="OAM_WEB_ACCESS_KEY"):
        create_app(Path(__file__).parents[2] / "deploy/standalone/oam.yaml")
