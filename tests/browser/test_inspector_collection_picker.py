"""Exercise the same-origin collection picker without a database or a managed service."""

from functools import partial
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
    assert not page.get_by_text("Evidence owned by alice", exact=True).is_visible()
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.get_by_role("button", name="Load more collections", exact=True).click()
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


@pytest.mark.parametrize("mode", ["api_key", "dev", "trusted", "shared_key"])
def test_personal_sign_in_keeps_existing_scoped_access(inspector, mode):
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
            or headers.get("x-oam-tenant") != "selected-tenant"
            or headers.get("x-oam-user") != "alice"
        ):
            route.fulfill(status=401, json={"detail": {"code": "Unauthorized"}})
            return
        route.fulfill(json={"items": [], "next_after": None})

    page.route("**/v1/**", respond)
    page.goto(url)
    if mode == "shared_key":
        page.get_by_label("Shared API key", exact=True).fill("wrong-key")
        page.get_by_role("button", name="Unlock collections", exact=True).click()
        page.get_by_text("Request failed (Unauthorized).", exact=True).wait_for()
        page.get_by_role("button", name="Personal memory sign-in", exact=True).click()
    page.get_by_label("Tenant", exact=True).fill("selected-tenant")
    page.get_by_label("User ID", exact=True).fill("alice")
    if credential:
        page.get_by_label("API credential", exact=True).fill("alice-fixture")
    page.get_by_role("button", name="Connect", exact=True).click()
    page.get_by_text("selected-tenant / alice", exact=True).wait_for()
    assert paths.count("/v1/users") == int(mode == "shared_key")
    assert page.get_by_role("button", name="Switch collection", exact=True).is_hidden()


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

    page.get_by_role("button", name="alice", exact=True).click()
    page.get_by_role("button", name="Switch collection", exact=True).click()
    page.get_by_role("button", name="Operator sign-in", exact=True).click()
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


@pytest.mark.parametrize("action", ["reload", "open"])
def test_rejected_shared_credential_locks_the_directory(inspector, action):
    page, url = inspector
    active = True

    def respond(route):
        path = urlparse(route.request.url).path
        if path == "/v1/capabilities":
            route.fulfill(json={"auth_mode": "shared_key"})
        elif active and path == "/v1/users":
            route.fulfill(json={"items": [{"user_id": "alice"}], "total": 1, "offset": 0})
        else:
            route.fulfill(status=401, json={"detail": {"code": "AuthenticationFailed"}})

    page.route("**/v1/**", respond)
    page.goto(url)
    page.get_by_label("Shared API key", exact=True).fill("root-fixture")
    page.get_by_role("button", name="Unlock collections").click()
    alice = page.get_by_role("button", name="alice", exact=True)
    alice.wait_for()
    active = False
    control = page.locator("#reload-collections") if action == "reload" else alice
    control.click()
    playwright.expect(page.get_by_label("Shared API key", exact=True)).to_be_visible()
    assert page.locator("#collection-picker-items").inner_text() == ""
    assert page.get_by_label("Shared API key", exact=True).input_value() == ""
