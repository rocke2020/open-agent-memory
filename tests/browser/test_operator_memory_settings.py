"""Inspector behavior for user and operator memory settings."""

from urllib.parse import urlparse

from test_inspector_languages import inspector_browser as inspector_browser


def test_administrator_can_save_default_recall_settings(inspector_browser):
    browser, url = inspector_browser
    baseline = {
        "default_recall_level": "deep",
        "fast_context_max_tokens": 1800,
        "normal_context_max_tokens": 2700,
        "deep_context_max_tokens": 3600,
    }
    patches = []

    def respond(route):
        request = route.request
        path = urlparse(request.url).path
        if path == "/v1/capabilities":
            assert "authorization" not in request.headers
            route.fulfill(
                json={
                    "features": {
                        "operator_memory_settings": True,
                        "administrator_memory_settings": True,
                    }
                }
            )
            return
        assert path == "/v1/operator/memory-settings"
        assert request.headers.get("authorization") == "Bearer synthetic-admin-key"
        overrides = {}
        if request.method == "PATCH":
            patches.append(request.post_data_json)
            overrides = {"default_recall_level": "normal"}
        route.fulfill(
            json={
                "revision": 1 + len(patches),
                "baseline": baseline,
                "overrides": overrides,
                "effective": baseline | overrides,
            }
        )

    context = browser.new_context(locale="en-US", viewport={"width": 320, "height": 844})
    try:
        page = context.new_page()
        page.set_default_timeout(5000)
        page.route("**/v1/**", respond)
        page.goto(url)
        entry = page.get_by_role("button", name="Administrator sign-in", exact=True)
        entry.wait_for(timeout=1500)
        entry.click()
        form = page.get_by_role("region", name="Administrator sign-in")
        key = form.get_by_label("API credential", exact=True)
        key.fill("synthetic-admin-key")
        form.get_by_role("button", name="Sign in", exact=True).click()
        settings = page.get_by_role("region", name="OAM Configs", exact=True)
        mode = settings.get_by_label("Default recall mode", exact=True)
        mode.wait_for()
        assert mode.input_value() == "deep"
        mode.select_option("normal")
        settings.get_by_role("button", name="Save changes", exact=True).click()
        page.get_by_text("Settings saved.", exact=True).wait_for()
        assert patches == [{"expected_revision": 1, "default_recall_level": "normal"}]
        assert mode.input_value() == "normal"

        page.get_by_role("button", name="Sign out", exact=True).click()
        assert not settings.is_visible()
        assert entry.is_visible()
    finally:
        context.close()


def test_user_reads_effective_defaults_and_can_use_or_override_server_mode(inspector_browser):
    browser, url = inspector_browser
    recall_requests = []

    def respond(route):
        path = urlparse(route.request.url).path
        if path == "/v1/capabilities":
            route.fulfill(
                json={
                    "features": {"operator_memory_settings": False},
                    "limits": {
                        "search": {
                            "default_recall_level": "normal",
                            "fast": {"context_max_tokens": 1800},
                            "normal": {"context_max_tokens": 2700},
                            "deep": {"context_max_tokens": 3600},
                        }
                    },
                }
            )
        elif path == "/v1/recall":
            payload = route.request.post_data_json
            recall_requests.append(payload)
            mode = payload.get("recall_level", "normal")
            route.fulfill(
                json={
                    "items": [],
                    "context": f"Context from {mode}",
                    "context_tokens": 3,
                    "diagnostics": {"recall_level": mode},
                }
            )
        elif path in {"/v1/users/alice/memories", "/v1/users/alice/resources"}:
            route.fulfill(json={"items": [], "next_after": None})
        elif path == "/v1/users/alice/profile":
            route.fulfill(json={"profile_revision": None, "updated_at": None})
        else:
            raise AssertionError(f"Unexpected request: {path}")

    context = browser.new_context(locale="en-US", viewport={"width": 320, "height": 844})
    try:
        page = context.new_page()
        page.set_default_timeout(4000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/v1/**", respond)
        page.goto(url)
        assert not page.get_by_role("button", name="Operator sign-in").is_visible()
        page.get_by_label("User ID", exact=True).fill("alice")
        page.get_by_role("button", name="Connect", exact=True).click()
        page.get_by_role("button", name="OAM Configs", exact=True).click()
        settings = page.get_by_role("region", name="OAM Configs")
        settings.get_by_text("2700", exact=True).wait_for()
        assert settings.get_by_text("Normal", exact=True).is_visible()
        assert settings.get_by_text("1800", exact=True).is_visible()
        assert settings.get_by_text("3600", exact=True).is_visible()
        assert not settings.get_by_role("spinbutton").count()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        page.get_by_role("button", name="Retrieve", exact=True).click()
        mode = page.get_by_label("Retrieval mode", exact=True)
        assert mode.locator("option:checked").inner_text() == "Use server default"
        page.locator("#query").fill("Find a supported item")
        page.get_by_role("button", name="Retrieve evidence", exact=True).click()
        detail = page.locator("#detail")
        detail.get_by_text("Context from normal", exact=True).wait_for()
        assert detail.get_by_text("normal", exact=True).is_visible()
        assert "recall_level" not in recall_requests[-1]

        mode.select_option("deep")
        page.get_by_role("button", name="Retrieve evidence", exact=True).click()
        detail.get_by_text("Context from deep", exact=True).wait_for()
        assert recall_requests[-1]["recall_level"] == "deep"

        page.get_by_role("button", name="Memories", exact=True).click()
        page.locator("#search-form button").click()
        detail.get_by_text("Context from fast", exact=True).wait_for()
        assert recall_requests[-1]["recall_level"] == "fast"
        assert not errors
    finally:
        context.close()


def test_operator_saves_and_resets_settings_with_an_independent_credential(inspector_browser):
    browser, url = inspector_browser
    baseline = {
        "default_recall_level": "fast",
        "fast_context_max_tokens": 2**53,
        "normal_context_max_tokens": 2700,
        "deep_context_max_tokens": 3600,
    }
    overrides = {"deep_context_max_tokens": 3900}
    patches = []
    operator_headers = []
    pending_reads = []
    pause_operator_read = False

    def snapshot():
        return {
            "revision": 7 if not patches else 8 if len(patches) == 1 else 9,
            "baseline": baseline,
            "overrides": overrides,
            "effective": baseline | overrides,
        }

    def respond(route):
        path = urlparse(route.request.url).path
        if path == "/v1/capabilities":
            route.fulfill(json={"features": {"operator_memory_settings": True}})
            return
        assert path == "/v1/operator/memory-settings"
        operator_headers.append(route.request.headers)
        if pause_operator_read:
            pending_reads.append(route)
            return
        if route.request.method == "PATCH":
            patch = route.request.post_data_json
            patches.append(patch)
            if len(patches) == 1:
                route.fulfill(status=409, json={"detail": {"code": "MemorySettingsConflict"}})
                return
            overrides["default_recall_level"] = "deep"
            overrides.pop("deep_context_max_tokens")
        route.fulfill(json=snapshot())

    context = browser.new_context(locale="en-US", viewport={"width": 320, "height": 844})
    try:
        page = context.new_page()
        page.set_default_timeout(4000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/v1/**", respond)
        page.goto(url)
        page.get_by_role("button", name="Operator sign-in", exact=True).click()
        key = page.get_by_label("Operator credential", exact=True)
        key.fill("synthetic-operator-key")
        page.get_by_role("button", name="Sign in", exact=True).click()
        settings = page.get_by_role("region", name="OAM Configs")
        mode = settings.get_by_label("Default recall mode", exact=True)
        budget = settings.get_by_label("Deep context budget (tokens)", exact=True)
        save = settings.get_by_role("button", name="Save changes", exact=True)
        mode.select_option("normal")
        assert budget.input_value() == "3900"
        save.click()
        page.get_by_role("status").get_by_text("Settings changed", exact=False).wait_for()
        assert not save.is_enabled()
        assert mode.input_value() == "normal"
        assert patches == [{"expected_revision": 7, "default_recall_level": "normal"}]

        settings.get_by_role("button", name="Reload settings", exact=True).click()
        page.get_by_role("status").get_by_text("Settings loaded.", exact=True).wait_for()
        mode.select_option("deep")
        settings.get_by_role("button", name="Reset Deep context budget (tokens)").click()
        assert budget.input_value() == "3600"
        save.click()
        page.get_by_role("status").get_by_text("Settings saved.", exact=True).wait_for()
        assert patches[-1] == {
            "expected_revision": 8,
            "default_recall_level": "deep",
            "deep_context_max_tokens": None,
        }
        assert mode.input_value() == "deep"
        assert not page.get_by_role("button", name="Memories", exact=True).is_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator("#language").select_option("zh-CN")
        assert page.get_by_label("默认召回模式", exact=True).input_value() == "deep"
        page.locator("#language").select_option("en")
        assert all(
            headers.get("authorization") == "Bearer synthetic-operator-key"
            for headers in operator_headers
        )
        assert all(
            "x-oam-user" not in headers and "x-oam-tenant" not in headers
            for headers in operator_headers
        )
        assert not page.evaluate(
            "key => JSON.stringify({...localStorage, ...sessionStorage}).includes(key)",
            "synthetic-operator-key",
        )

        page.get_by_role("button", name="Sign out", exact=True).click()
        assert not settings.is_visible()
        page.get_by_role("button", name="Operator sign-in", exact=True).click()
        assert key.input_value() == ""

        pause_operator_read = True
        key.fill("synthetic-operator-key")
        with page.expect_request("**/v1/operator/memory-settings"):
            page.get_by_role("button", name="Sign in", exact=True).click()
        page.get_by_role("button", name="Personal memory sign-in", exact=True).click()
        with page.expect_response("**/v1/operator/memory-settings") as response:
            pending_reads[0].fulfill(json=snapshot())
        response.value.finished()
        assert page.get_by_label("User ID", exact=True).is_visible()
        assert not settings.is_visible()
        assert not errors
    finally:
        context.close()
