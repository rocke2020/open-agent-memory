"""Saved Profile selection keeps default requests and discards stale named reads."""

import json
from functools import partial
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlparse

import pytest
from test_inspector_ui import WEB, QuietHandler

playwright = pytest.importorskip("playwright.sync_api")


def test_named_profile_create_select_refresh_and_late_read(tmp_path):
    (tmp_path / "ui").symlink_to(WEB, target_is_directory=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(tmp_path)))
    Thread(target=server.serve_forever, daemon=True).start()
    calls, held, pending_list = [], [], []
    deletion_attempts = []
    policies = {}
    refresh = {"operation_id": "work-refresh", "status": "accepted"}
    long_name = "🔬" * 128
    saved = [
        {"profile_id": "user"},
        {"profile_id": "work", "name": "健康"},
        {"profile_id": "custom-default", "name": "Default Profile"},
        {"profile_id": "long-name", "name": long_name},
    ]

    def respond(route):
        path = urlparse(route.request.url).path
        calls.append((route.request.method, path, route.request.post_data))
        status = 200
        if route.request.method == "DELETE":
            assert path.endswith("/profiles/generated-news-id")
            deletion_attempts.append(path)
            if len(deletion_attempts) == 1:
                route.fulfill(status=503, json={"detail": {"code": "CapacityUnavailable"}})
                return
            saved[:] = [item for item in saved if item["profile_id"] != "generated-news-id"]
            route.fulfill(status=204, body="")
            return
        if path.endswith("/policy"):
            parent = {
                "mode": "incremental",
                "refresh_cron": None,
                "full_refresh_cron": "0 3 * * *",
                "refresh_after_consolidation": True,
                "min_refresh_interval_seconds": 86400,
            }
            if "/profiles/" in path:
                parent.update(refresh_after_consolidation=False, refresh_cron="0 2 * * *")
            else:
                parent["evidence_packing"] = "standard"
            overrides = policies.setdefault(path, {} if "/profile/" in path else {"mode": "full"})
            if route.request.method == "PATCH":
                for key, value in route.request.post_data_json.items():
                    if value is None:
                        overrides.pop(key, None)
                    else:
                        overrides[key] = value
            effective = parent | overrides
            effective["full_refresh_cron"] = effective["full_refresh_cron"] or None
            data = {"baseline": parent, "policy": effective, "overrides": overrides}
        elif path.endswith("/profiles"):
            if route.request.method != "POST":
                if not pending_list:
                    pending_list.append(route)
                    return
                data = {"items": saved}
            elif json.loads(route.request.post_data).get("name") == "健康":
                status, data = 409, {"detail": {"code": "ProfileAlreadyExists"}}
            else:
                status, data = (
                    201,
                    {
                        "profile_id": "generated-news-id",
                        "name": "科技新闻小结",
                        "instruction": "根据记忆，总结最新的科技新闻",
                    },
                )
                saved.append(data)
        elif path.endswith("/profiles/generated-news-id/refresh"):
            data = {"status": "unchanged"}
        elif path.endswith("/profiles/custom-default"):
            data = {"profile_revision": None, "freshness": "missing", "refresh_operation": refresh}
        elif path.endswith("/operations/work-refresh"):
            refresh.update(status="partial_failed", error="InvalidProfileDocument")
            data = {"status": "partial"}
        elif path.endswith(("/profiles/work", "/profiles/generated-news-id")):
            held.append(route)
            return
        elif path.endswith("/profiles/long-name"):
            data = {"profile_revision": 1, "references": []}
        elif path.endswith("/profile"):
            data = {
                "profile_revision": 1,
                "content": "Default saved Profile",
                "instruction": "Default private instruction",
                "references": [],
            }
        else:
            data = {"items": []}
        route.fulfill(status=status, content_type="application/json", body=json.dumps(data))

    try:
        with playwright.sync_playwright() as api, api.chromium.launch(headless=True) as browser:
            context = browser.new_context(locale="en-US")
            page = context.new_page()
            page.set_default_timeout(3000)
            page.route("**/v1/**", respond)
            page.goto(f"http://127.0.0.1:{server.server_port}/ui/")
            page.locator("#user").fill("synthetic")
            page.locator("#connect-form button").click()
            page.get_by_role("button", name="Profiles", exact=True).click(timeout=1000)
            page.get_by_text("Default saved Profile", exact=True).wait_for()
            profiles = page.locator("#saved-profile-list")
            profiles.locator('button[data-profile-id="user"]').click()
            assert pending_list
            pending_list[0].fulfill(
                status=200, content_type="application/json", body=json.dumps({"items": saved})
            )
            playwright.expect(
                profiles.get_by_role("button", name="Default Profile Built-in", exact=True)
            ).to_have_attribute("aria-current", "true")
            playwright.expect(
                profiles.get_by_role("button", name="Default Profile", exact=True)
            ).to_have_attribute("aria-current", "false")
            assert page.get_by_role("button", name="Remove Profile", exact=True).is_hidden()
            profiles.get_by_role("button", name="健康", exact=True).click()
            page.wait_for_timeout(50)
            assert page.locator("#profile-instruction").input_value() == ""
            profiles.get_by_role("button", name="Default Profile Built-in", exact=True).click()
            page.get_by_text("Default saved Profile", exact=True).wait_for()
            held.pop().fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {"profile_revision": 1, "content": "Late work Profile", "references": []}
                ),
            )
            assert page.get_by_text("Late work Profile", exact=True).count() == 0
            page.get_by_role("button", name="Add Profile", exact=True).click()
            name = page.get_by_label("Profile name", exact=True)
            instruction = page.locator("#new-profile-instruction")
            name.fill("🔬" * 65)
            assert name.input_value() == "🔬" * 65
            name.fill("a" * 129)
            name.press("Enter")
            playwright.expect(page.get_by_role("alert")).to_contain_text("128 characters")
            name.fill("健康")
            instruction.fill("根据记忆，总结最新的科技新闻")
            name.press("Enter")
            playwright.expect(page.get_by_role("alert")).to_contain_text("already exists")
            assert name.input_value() == "健康"
            assert instruction.input_value() == "根据记忆，总结最新的科技新闻"
            name.fill("科技新闻小结")
            name.press("Enter")
            new_profile = profiles.get_by_role("button", name="科技新闻小结", exact=True)
            playwright.expect(new_profile).to_have_attribute("aria-current", "true")
            playwright.expect(page.locator("#detail-title")).to_have_text("科技新闻小结")
            assert "generated-news-id" not in profiles.inner_text()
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
                method == "POST" and path.endswith("/profiles/generated-news-id/refresh")
                for method, path, _ in calls
            )
            creates = [
                json.loads(body)
                for method, path, body in calls
                if method == "POST" and path.endswith("/profiles")
            ]
            assert creates[-1] == {
                "name": "科技新闻小结",
                "instruction": "根据记忆，总结最新的科技新闻",
            }
            assert page.locator("#profile-policy-settings").is_visible()
            page.locator("#profile-policy-settings > summary").click()
            fields = page.locator("#profile-policy-fields")
            playwright.expect(fields.locator(".config-setting")).to_have_count(5)
            assert not fields.locator("textarea, pre").count()
            schedules = fields.locator(".profile-schedules")
            assert schedules.locator("input").count() == 2
            hint = schedules.locator(".form-note[id]")
            assert "0 3 * * * runs daily at 03:00 UTC" in hint.inner_text()
            for schedule in schedules.locator("input").all():
                assert schedule.get_attribute("aria-describedby") == hint.get_attribute("id")
            page.locator("#language").select_option("zh-CN")
            assert fields.inner_text().count("每天 UTC 03:00") == 1
            page.locator("#language").select_option("en")
            after = fields.get_by_label("Refresh after consolidation", exact=True)
            cron = fields.get_by_label("Refresh schedule (UTC cron)", exact=True)
            after.check()
            assert cron.input_value() == ""
            fields.get_by_role("button", name="Reset Refresh after consolidation").click()
            assert cron.input_value() == "0 2 * * *"
            fields.get_by_role("button", name="Reset Refresh mode").click()
            assert fields.get_by_label("Refresh mode", exact=True).input_value() == "incremental"
            interval = fields.get_by_label("Minimum refresh interval (seconds)", exact=True)
            interval.fill("-1")
            page.locator("#save-profile-policy").click()
            assert not any(method == "PATCH" for method, *_ in calls)
            interval.fill("0")
            fields.get_by_label("Full refresh schedule (UTC cron)", exact=True).fill("")
            page.locator("#save-profile-policy").click()
            playwright.expect(page.locator("#profile-policy-status")).to_have_text(
                "Settings saved."
            )
            save_policy = page.locator("#save-profile-policy")
            playwright.expect(save_policy).to_be_disabled()
            interval.fill("30")
            with page.expect_response("**/profiles/generated-news-id/policy"):
                save_policy.click()
            playwright.expect(save_policy).to_be_disabled()
            fields.get_by_role("button", name="Reset Full refresh schedule").click()
            with page.expect_response("**/profiles/generated-news-id/policy"):
                save_policy.click()
            playwright.expect(fields.locator("[name=full_refresh_cron]")).to_have_value("0 3 * * *")
            page.locator("#profile-policy-scope").select_option("user")
            playwright.expect(interval).to_have_value("86400")
            fields.get_by_label("Evidence packing", exact=True).select_option("compact")
            fields.get_by_label("Refresh after consolidation", exact=True).uncheck()
            page.locator("#save-profile-policy").click()
            playwright.expect(page.locator("#profile-policy-status")).to_have_text(
                "Settings saved."
            )
            patches = [
                (path, json.loads(body)) for method, path, body in calls if method == "PATCH"
            ]
            assert patches == [
                (
                    "/v1/users/synthetic/profiles/generated-news-id/policy",
                    {"min_refresh_interval_seconds": 0, "mode": None, "full_refresh_cron": ""},
                ),
                (
                    "/v1/users/synthetic/profiles/generated-news-id/policy",
                    {"min_refresh_interval_seconds": 30},
                ),
                (
                    "/v1/users/synthetic/profiles/generated-news-id/policy",
                    {"full_refresh_cron": None},
                ),
                (
                    "/v1/users/synthetic/profile/policy",
                    {"refresh_after_consolidation": False, "evidence_packing": "compact"},
                ),
            ]
            remove = page.get_by_role("button", name="Remove Profile", exact=True)
            remove.wait_for()

            def cancel_remove(dialog):
                assert "科技新闻小结" in dialog.message
                dialog.dismiss()

            page.once("dialog", cancel_remove)
            remove.click()
            assert not any(method == "DELETE" for method, _, _ in calls)
            assert new_profile.is_visible()
            page.once("dialog", lambda dialog: dialog.accept())
            remove.click()
            page.get_by_text("Request failed (CapacityUnavailable).", exact=True).wait_for()
            assert new_profile.is_visible()
            assert not remove.is_disabled()
            page.once("dialog", lambda dialog: dialog.accept())
            remove.click()
            playwright.expect(new_profile).to_have_count(0)
            playwright.expect(
                profiles.get_by_role("button", name="Default Profile Built-in", exact=True)
            ).to_have_attribute("aria-current", "true")
            page.get_by_text("Default saved Profile", exact=True).wait_for()
            assert remove.is_hidden()
            assert [path for method, path, _ in calls if method == "DELETE"] == [
                "/v1/users/synthetic/profiles/generated-news-id",
                "/v1/users/synthetic/profiles/generated-news-id",
            ]
            profiles.get_by_role("button", name="Default Profile", exact=True).click()
            page.locator("#detail").get_by_text("Pending", exact=True).wait_for()
            assert not page.locator("#detail").get_by_text("Not created", exact=True).is_visible()
            playwright.expect(page.locator("#detail")).to_contain_text(
                "InvalidProfileDocument", timeout=7000
            )
            assert not page.locator("#detail").get_by_text("Not created", exact=True).is_visible()
            page.locator("#language").select_option("zh-CN")
            playwright.expect(page.locator("#save-profile-policy")).to_have_text("应用设置")
            playwright.expect(
                profiles.get_by_role("button", name="默认画像 内置", exact=True)
            ).to_be_visible()
            page.set_viewport_size({"width": 320, "height": 844})
            profiles.get_by_role("button", name=long_name, exact=True).click()
            playwright.expect(page.locator("#detail-title")).to_have_text(long_name)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.locator("#sign-out").click()
            assert page.locator("#new-profile-name").input_value() == ""
            assert page.locator("#new-profile-instruction").input_value() == ""
            assert page.locator("#profile-policy-fields").inner_text() == ""
            context.close()
    finally:
        server.shutdown()
        server.server_close()
