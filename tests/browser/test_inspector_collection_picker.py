"""Exercise the same-origin collection picker without a database or a managed service."""

import json
from functools import partial
from html import escape
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlparse

import pytest
from test_inspector_ui import WEB, QuietHandler, playwright


@pytest.fixture
def inspector(tmp_path):
    (tmp_path / "ui").symlink_to(WEB, target_is_directory=True)
    with ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(QuietHandler, directory=str(tmp_path))
    ) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with playwright.sync_playwright() as api, api.chromium.launch(headless=True) as browser:
                page = browser.new_page(locale="en-US")
                page.set_default_timeout(2000)
                yield page, f"http://127.0.0.1:{server.server_port}/ui/"
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("mode", ["none", "shared_key"])
def test_picker_opens_and_switches_collections_with_deployment_access(inspector, mode):
    page, url = inspector
    expected_key = "Bearer root-fixture" if mode == "shared_key" else None
    requests = []
    errors = []
    pending_details = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def respond(route):
        parsed = urlparse(route.request.url)
        credential = route.request.headers.get("authorization")
        requests.append((parsed.path, credential))
        if parsed.path == "/v1/capabilities":
            route.fulfill(json={"auth_mode": mode, "features": {}})
            return
        # The installation behind the shared key owns a tenant distinct from "default".
        # Supplying a guessed tenant must not be necessary for either directory mode.
        if credential != expected_key or route.request.headers.get("x-oam-tenant") is not None:
            route.fulfill(status=401, json={"detail": {"code": "Unauthorized"}})
            return
        if parsed.path == "/v1/users":
            offset = int(parse_qs(parsed.query).get("offset", ["0"])[0])
            data = {
                "items": [{"user_id": ["alice", "bob"][offset], "last_write_at": None}],
                "total": 2,
                "limit": 1,
                "offset": offset,
            }
        elif parsed.path == "/v1/users/alice/memories/shared-id":
            pending_details.append(route)
            return
        else:
            _, _, _, user, action = parsed.path.split("/")
            if action == "memories":
                data = {
                    "items": [
                        {
                            "memory_id": "shared-id",
                            "unit_id": "shared-id",
                            "kind": "fact",
                            "text": f"Evidence owned by {user}",
                            "citations": [],
                        }
                    ],
                    "next_after": None,
                }
            elif action == "resources":
                data = {"items": [], "next_after": None}
            else:
                assert action == "profile"
                data = {"profile_revision": None, "updated_at": None}
        route.fulfill(json=data)

    page.route("**/v1/**", respond)
    page.goto(url)
    if mode == "shared_key":
        assert not any(path == "/v1/users" for path, _ in requests)
        page.get_by_label("Shared API key", exact=True).fill("root-fixture")
        page.get_by_role("button", name="Unlock collections", exact=True).click()

    page.get_by_role("heading", name="Memory collections", exact=True).wait_for()
    page.get_by_role("button", name="alice", exact=True).click()
    page.get_by_text("Evidence owned by alice", exact=True).wait_for()
    assert page.locator("#scope-label").inner_text() == "alice"
    detail_path = "/v1/users/alice/memories/shared-id"
    with page.expect_request(lambda request: urlparse(request.url).path == detail_path):
        page.get_by_role("button", name="Evidence owned by alice", exact=True).click()
    page.get_by_role("button", name="Switch collection", exact=True).click()
    assert page.get_by_text("Evidence owned by alice", exact=True).is_visible()
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    search = page.get_by_role("searchbox", name="Search collections", exact=True)
    assert search.evaluate("element => element === document.activeElement")
    search.fill("bo")
    page.get_by_role("button", name="bob", exact=True).click()
    page.get_by_text("Evidence owned by bob", exact=True).wait_for()
    with page.expect_response(
        lambda response: urlparse(response.url).path == detail_path
    ) as late_response:
        pending_details[0].fulfill(
            json={
                "memory_id": "shared-id",
                "unit_id": "shared-id",
                "kind": "fact",
                "text": "Late private detail from alice",
                "citations": [],
            }
        )
    late_response.value.finished()
    page.evaluate("() => new Promise(requestAnimationFrame)")
    assert page.get_by_text("Evidence owned by alice", exact=True).count() == 0
    assert page.get_by_text("Late private detail from alice", exact=True).count() == 0
    assert not errors

    if mode == "shared_key":
        page.get_by_role("button", name="Sign out", exact=True).click()
        page.get_by_label("Shared API key", exact=True).wait_for()
        assert page.locator("#switch-collection-label").text_content() == ""
        assert not page.get_by_text("Evidence owned by bob", exact=True).is_visible()
        assert page.get_by_label("Shared API key", exact=True).input_value() == ""
        assert not any(
            "root-fixture" in value
            for value in page.evaluate(
                "() => [location.href, JSON.stringify(localStorage), "
                "JSON.stringify(sessionStorage)]"
            )
        )
        page.reload()
        assert page.get_by_label("Shared API key", exact=True).input_value() == ""
    assert all(key == expected_key for path, key in requests if path != "/v1/capabilities")


def test_empty_local_picker_explains_how_collections_appear(inspector):
    page, url = inspector
    page.route("**/v1/capabilities", lambda route: route.fulfill(json={"auth_mode": "none"}))
    page.route(
        "**/v1/users?**",
        lambda route: route.fulfill(json={"items": [], "total": 0, "limit": 50, "offset": 0}),
    )
    page.goto(url)
    page.get_by_text("No memory collections yet.", exact=True).wait_for()
    assert not page.get_by_role("button", name="Load more collections").is_visible()


def test_pending_directory_page_remains_available_after_switching_in_same_directory(inspector):
    page, url = inspector
    pending = []

    def respond(route):
        endpoint = urlparse(route.request.url)
        if endpoint.path == "/v1/capabilities":
            route.fulfill(json={"auth_mode": "none"})
        elif endpoint.path == "/v1/users":
            if parse_qs(endpoint.query)["offset"] == ["2"]:
                pending.append(route)
                return
            route.fulfill(
                json={"items": [{"user_id": "alice"}, {"user_id": "bob"}], "offset": 0, "total": 3}
            )
        else:
            route.fulfill(json={"items": [], "next_after": None})

    page.route("**/v1/**", respond)
    page.goto(url)
    page.get_by_role("button", name="alice", exact=True).click()
    toggle = page.get_by_role("button", name="Switch collection", exact=True)
    toggle.click()
    search = page.get_by_role("searchbox", name="Search collections")
    with page.expect_request(lambda request: "offset=2" in request.url):
        search.fill("bob")
    page.get_by_role("button", name="bob", exact=True).click()
    playwright.expect(toggle).to_have_text("bob▾")
    toggle.click()
    search.fill("charlie")
    assert len(pending) == 1
    pending[0].fulfill(json={"items": [{"user_id": "charlie"}], "offset": 2, "total": 3})
    page.get_by_role("button", name="charlie", exact=True).click()
    playwright.expect(toggle).to_have_text("charlie▾")


@pytest.mark.parametrize(
    ("mode", "link_tenant", "expected_tenant"),
    [
        ("api_key", "ignored", None),
        ("dev", None, "default"),
        ("trusted", "selected-tenant", "selected-tenant"),
        ("shared_key", "ignored", None),
    ],
)
def test_personal_sign_in_keeps_existing_scoped_access(
    inspector, mode, link_tenant, expected_tenant
):
    page, url = inspector
    paths = []
    credential = "Bearer alice-fixture" if mode in {"api_key", "shared_key"} else None

    def respond(route):
        path = urlparse(route.request.url).path
        paths.append(path)
        if path == "/v1/capabilities":
            route.fulfill(json={"auth_mode": mode})
            return
        headers = route.request.headers
        if (
            not path.startswith("/v1/users/alice/")
            or headers.get("authorization") != credential
            or headers.get("x-oam-tenant") != expected_tenant
            or headers.get("x-oam-user") != "alice"
        ):
            route.fulfill(status=401, json={"detail": {"code": "Unauthorized"}})
            return
        route.fulfill(json={"items": [], "next_after": None})

    page.route("**/v1/**", respond)
    page.goto(f"{url}?tenant={link_tenant}" if link_tenant else url)
    if mode == "shared_key":
        page.get_by_label("Shared API key", exact=True).fill("wrong-key")
        page.get_by_role("button", name="Unlock collections", exact=True).click()
        page.get_by_text("Request failed (Unauthorized).", exact=True).wait_for()
        page.get_by_role("button", name="Personal memory sign-in", exact=True).click()
    assert page.get_by_label("Tenant", exact=True).count() == 0
    page.get_by_label("User ID", exact=True).fill("alice")
    if credential:
        page.get_by_label("API credential", exact=True).fill("alice-fixture")
    page.get_by_role("button", name="Connect", exact=True).click()
    playwright.expect(page.locator("#scope-label")).to_have_text("alice")
    assert paths.count("/v1/users") == int(mode == "shared_key")
    assert page.get_by_role("button", name="Switch collection", exact=True).is_hidden()
    page.get_by_role("button", name="Switch user", exact=True).click()
    assert page.locator("#workspace").is_hidden()
    assert page.get_by_label("API credential", exact=True).input_value() == ""
    assert page.get_by_label("User ID", exact=True).evaluate("el => el === document.activeElement")


def test_dev_switcher_searches_exact_shortcuts_without_admin_access(inspector):
    page, url = inspector
    entries = [
        {"user_id": "dsh", "tenant_id": "default", "label": "DSH"},
        {"user_id": "openclaw", "tenant_id": "other"},
        {"user_id": "dsh", "tenant_id": "sandbox", "label": "Sandbox DSH"},
    ]
    page.route(
        lambda request_url: request_url.split("?", 1)[0] == url,
        lambda route: route.fulfill(
            content_type="text/html",
            body=(WEB / "index.html")
            .read_text()
            .replace("__OAM_DEV_COLLECTIONS__", escape(json.dumps(entries), quote=True)),
        ),
    )
    observed = []

    def respond(route):
        path = urlparse(route.request.url).path
        if path == "/v1/capabilities":
            route.fulfill(json={"auth_mode": "dev"})
            return
        headers = route.request.headers
        tenant, user = headers.get("x-oam-tenant"), headers.get("x-oam-user")
        observed.append((path, tenant, user, headers.get("authorization")))
        if user is None or not path.startswith(f"/v1/users/{user}/"):
            route.fulfill(status=401)
            return
        items = []
        if path.endswith("/memories"):
            items.append(
                {
                    "memory_id": "test-memory",
                    "unit_id": "test-unit",
                    "kind": "fact",
                    "text": f"Evidence for {tenant}/{user}",
                    "citations": [],
                }
            )
        route.fulfill(json={"items": items, "next_after": None})

    page.route("**/v1/**", respond)
    page.goto(url)
    page.get_by_role("button", name="DSH", exact=True).click()
    page.get_by_text("Evidence for default/dsh", exact=True).wait_for()
    toggle = page.get_by_role("button", name="Switch collection", exact=True)
    toggle.click()
    search = page.get_by_role("searchbox", name="Search collections")
    playwright.expect(page.get_by_role("button", name="DSH", exact=True)).to_have_attribute(
        "aria-current", "true"
    )
    search.press("Escape")
    playwright.expect(toggle).to_be_focused()
    assert page.get_by_text("Evidence for default/dsh", exact=True).is_visible()
    toggle.click()
    toggle.click()
    playwright.expect(search).to_be_hidden()
    toggle.click()
    search.fill("not-found")
    page.get_by_text("No matching collections.", exact=True).wait_for()
    search.fill("openclaw")
    page.get_by_role("button", name="openclaw", exact=True).click()
    page.get_by_text("Evidence for other/openclaw", exact=True).wait_for()
    toggle.click()
    search.fill("sandbox")
    page.get_by_role("button", name="Sandbox DSH", exact=True).click()
    page.get_by_text("Evidence for sandbox/dsh", exact=True).wait_for()
    assert not page.get_by_text("Evidence for other/openclaw", exact=True).is_visible()
    assert all(path != "/v1/users" and key is None for path, _, _, key in observed)
    assert {pair[1:3] for pair in observed} == {
        ("default", "dsh"),
        ("other", "openclaw"),
        ("sandbox", "dsh"),
    }

    page.get_by_role("button", name="Home", exact=True).click()
    home = page.locator("#inspector-home")
    recent = home.locator(".home-record")
    playwright.expect(recent).to_have_text("Evidence for sandbox/dsh")
    page.reload()
    playwright.expect(recent).to_have_text("Evidence for sandbox/dsh")
    assert urlparse(page.url).query == "view=home"

    entries.pop()
    page.reload()
    page.get_by_role("heading", name="Memory collections", exact=True).wait_for()
    page.get_by_role("button", name="DSH", exact=True).click()
    playwright.expect(recent).to_have_text("Evidence for default/dsh")
    page.get_by_role("button", name="Sign out", exact=True).click()
    page.reload()
    playwright.expect(page.get_by_role("button", name="DSH", exact=True)).to_be_visible()
    playwright.expect(home).to_be_hidden()


@pytest.mark.parametrize("mode", ["none", "shared_key"])
def test_operator_can_sign_out_after_leaving_a_collection(inspector, mode):
    page, url = inspector
    directory_key = "Bearer root-fixture" if mode == "shared_key" else None

    def respond(route):
        path = urlparse(route.request.url).path
        credential = route.request.headers.get("authorization")
        if path == "/v1/capabilities":
            route.fulfill(json={"auth_mode": mode, "features": {"operator_memory_settings": True}})
        elif path == "/v1/operator/memory-settings":
            assert credential == "Bearer operator-fixture"
            defaults = {
                "default_recall_level": "fast",
                "fast_context_max_tokens": 1800,
                "normal_context_max_tokens": 2700,
                "deep_context_max_tokens": 3600,
            }
            route.fulfill(
                json={"revision": 1, "baseline": defaults, "overrides": {}, "effective": defaults}
            )
        else:
            assert credential == directory_key
            if path == "/v1/users":
                route.fulfill(
                    json={
                        "items": [{"user_id": "alice", "last_write_at": None}],
                        "total": 1,
                        "limit": 50,
                        "offset": 0,
                    }
                )
            else:
                assert path.startswith("/v1/users/alice/")
                route.fulfill(json={"items": [], "next_after": None})

    page.route("**/v1/**", respond)
    page.goto(url)
    if mode == "shared_key":
        page.get_by_label("Shared API key", exact=True).fill("root-fixture")
        page.get_by_role("button", name="Unlock collections", exact=True).click()

    alice = page.get_by_role("button", name="alice", exact=True)
    alice.wait_for()
    operator = page.get_by_role("button", name="Operator sign-in", exact=True)
    playwright.expect(operator).to_have_count(1)
    region = page.get_by_role("region", name="Memory collections")
    playwright.expect(region.get_by_role("button", name="alice", exact=True)).to_be_visible()
    playwright.expect(region.get_by_role("button", name="Operator sign-in")).to_have_count(0)
    playwright.expect(page.get_by_role("button", name="Refresh", exact=True)).to_have_count(0)
    alice.click()
    page.set_viewport_size({"width": 320, "height": 640})
    page.get_by_role("button", name="Switch collection", exact=True).click()
    switcher = page.get_by_role("dialog", name="Switch collection", exact=True)
    actions = switcher.locator(".collection-actions")
    assert actions.get_by_role("button", name="alice", exact=True).count() == 0
    playwright.expect(switcher.get_by_role("button", name="Refresh", exact=True)).to_have_count(0)
    playwright.expect(switcher.get_by_role("button", name="alice", exact=True)).to_have_attribute(
        "aria-current", "true"
    )
    actions.get_by_role("button", name="Operator sign-in", exact=True).click()
    page.get_by_label("Operator credential", exact=True).fill("operator-fixture")
    page.get_by_role("button", name="Sign in", exact=True).click()
    account = page.locator("#account")
    playwright.expect(page.locator("#scope-label")).to_have_text("Operator")
    assert account.get_by_role("button", name="Sign out", exact=True).is_visible()
    assert not account.get_by_role("button", name="Switch collection", exact=True).is_visible()
    account.get_by_role("button", name="Sign out", exact=True).click()
    assert not page.locator("#operator-workspace").is_visible()

    if mode == "none":
        page.get_by_role("button", name="alice", exact=True).wait_for()
    else:
        assert page.get_by_label("Shared API key", exact=True).input_value() == ""


@pytest.mark.parametrize("action", ["load_more", "open"])
def test_rejected_shared_credential_locks_the_directory(inspector, action):
    page, url = inspector
    active = True

    def respond(route):
        path = urlparse(route.request.url).path
        if path == "/v1/capabilities":
            route.fulfill(json={"auth_mode": "shared_key"})
        elif active and path == "/v1/users":
            route.fulfill(json={"items": [{"user_id": "alice"}], "total": 2, "offset": 0})
        else:
            route.fulfill(status=401, json={"detail": {"code": "AuthenticationFailed"}})

    page.route("**/v1/**", respond)
    page.goto(url)
    page.get_by_label("Shared API key", exact=True).fill("root-fixture")
    page.get_by_role("button", name="Unlock collections").click()
    alice = page.get_by_role("button", name="alice", exact=True)
    alice.wait_for()
    active = False
    control = (
        page.get_by_role("button", name="Load more collections") if action == "load_more" else alice
    )
    control.click()
    playwright.expect(page.get_by_label("Shared API key", exact=True)).to_be_visible()
    assert page.locator("#collection-picker-items").inner_text() == ""
    assert page.get_by_label("Shared API key", exact=True).input_value() == ""
