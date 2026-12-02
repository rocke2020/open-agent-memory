"""Saved Profile selection keeps default requests and discards stale named reads."""

import json
from functools import partial
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlparse
from urllib.request import urlopen

import pytest
from test_inspector_ui import WEB, QuietHandler

playwright = pytest.importorskip("playwright.sync_api")


def test_named_profile_create_select_refresh_and_late_read(tmp_path):
    try:
        with urlopen("http://127.0.0.1:9222/json/version", timeout=5) as response:
            websocket = json.load(response)["webSocketDebuggerUrl"]
    except OSError:
        pytest.skip("Existing debug Chrome is unavailable")
    (tmp_path / "ui").symlink_to(WEB, target_is_directory=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(tmp_path)))
    Thread(target=server.serve_forever, daemon=True).start()
    calls, held = [], []

    def respond(route):
        path = urlparse(route.request.url).path
        calls.append((route.request.method, path, route.request.post_data))
        if path.endswith("/policy"):
            data = {"policy": {"min_refresh_interval_seconds": 86400}, "overrides": {}}
        elif path.endswith("/profiles"):
            data = (
                {"profile_id": "work"}
                if route.request.method == "POST"
                else {"items": [{"profile_id": "user"}, {"profile_id": "work"}]}
            )
        elif path.endswith("/profiles/work/refresh"):
            data = {"status": "unchanged"}
        elif path.endswith("/profiles/work"):
            held.append(route)
            return
        elif path.endswith("/profile"):
            data = {
                "profile_revision": 1,
                "content": "Default saved Profile",
                "instruction": "Default private instruction",
                "references": [],
            }
        else:
            data = {"items": []}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(data))

    try:
        with playwright.sync_playwright() as api:
            browser = api.chromium.connect_over_cdp(websocket)
            context = browser.new_context(locale="en-US")
            page = context.new_page()
            page.set_default_timeout(3000)
            page.route("**/v1/**", respond)
            page.goto(f"http://127.0.0.1:{server.server_port}/ui/")
            page.locator("#user").fill("synthetic")
            page.locator("#connect-form button").click()
            page.locator('[data-view="profiles"]').click()
            page.get_by_text("Default saved Profile", exact=True).wait_for()
            page.locator("#list-profiles").click()
            page.locator("#saved-profile").select_option("work")
            page.wait_for_timeout(50)
            assert page.locator("#profile-instruction").input_value() == ""
            page.locator("#saved-profile").select_option("user")
            page.get_by_text("Default saved Profile", exact=True).wait_for()
            held.pop().fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {"profile_revision": 1, "content": "Late work Profile", "references": []}
                ),
            )
            assert page.get_by_text("Late work Profile", exact=True).count() == 0
            page.locator("#saved-profile-settings > summary").click()
            page.locator("#new-profile-id").fill("work")
            page.locator("#new-profile-instruction").fill("Professional summary")
            page.locator("#new-profile-id").press("Enter")
            page.wait_for_timeout(50)
            assert page.locator("#profile-instruction").input_value() == ""
            held.pop().fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {"profile_revision": 1, "content": "Work Profile", "references": []}
                ),
            )
            page.get_by_text("Work Profile", exact=True).wait_for()
            page.locator("#refresh-profile").click()
            page.wait_for_timeout(50)
            assert any(
                method == "POST" and path.endswith("/profiles/work/refresh")
                for method, path, _ in calls
            )
            create = next(
                json.loads(body)
                for method, path, body in calls
                if method == "POST" and path.endswith("/profiles")
            )
            assert create == {"profile_id": "work", "instruction": "Professional summary"}
            page.locator("#profile-policy-settings > summary").click()
            page.locator("#load-profile-policy").click()
            playwright.expect(page.locator("#profile-policy-effective")).to_contain_text("86400")
            page.locator("#profile-policy-patch").fill(
                '{"min_refresh_interval_seconds":0,"refresh_cron":null}'
            )
            page.locator("#save-profile-policy").click()
            page.wait_for_timeout(50)
            page.locator("#profile-policy-scope").select_option("user")
            page.locator("#profile-policy-patch").fill('{"refresh_after_consolidation":false}')
            page.locator("#save-profile-policy").click()
            page.wait_for_timeout(50)
            patches = [
                (path, json.loads(body)) for method, path, body in calls if method == "PATCH"
            ]
            assert patches == [
                (
                    "/v1/users/synthetic/profiles/work/policy",
                    {"min_refresh_interval_seconds": 0, "refresh_cron": None},
                ),
                ("/v1/users/synthetic/profile/policy", {"refresh_after_consolidation": False}),
            ]
            page.locator("#language").select_option("zh-CN")
            playwright.expect(page.locator("#save-profile-policy")).to_have_text("应用设置")
            page.locator("#sign-out").click()
            assert page.locator("#new-profile-id").input_value() == ""
            assert page.locator("#new-profile-instruction").input_value() == ""
            assert page.locator("#profile-policy-effective").inner_text() == ""
            assert page.locator("#profile-policy-patch").input_value() == "{}"
            context.close()
    finally:
        server.shutdown()
        server.server_close()
