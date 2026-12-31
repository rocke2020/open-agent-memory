"""Exercise the same-origin collection picker without a database or a managed service."""

from functools import partial
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlparse

import pytest
from test_inspector_ui import WEB, QuietHandler, playwright


@pytest.fixture
def inspector(tmp_path, request):
    browser_args = getattr(request, "param", [])
    (tmp_path / "ui").symlink_to(WEB, target_is_directory=True)
    with ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(QuietHandler, directory=str(tmp_path))
    ) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with (
                playwright.sync_playwright() as api,
                api.chromium.launch(headless=True, args=browser_args) as browser,
            ):
                page = browser.new_page(locale="en-US")
                page.set_default_timeout(2000)
                # The API serves the Inspector shell at bookmarked collection URLs too.
                page.route(
                    "**/ui/{alice,bob,dsh}?**", lambda route: route.fulfill(path=WEB / "index.html")
                )
                yield page, f"http://127.0.0.1:{server.server_port}/ui/"
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("mode", ["none", "shared_key", "web"])
def test_picker_opens_and_switches_collections_with_deployment_access(inspector, mode):
    page, url = inspector
    expected_key = "Bearer root-fixture" if mode == "shared_key" else None
    requests = []
    asserted_identities = []
    errors = []
    pending_details = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def respond(route):
        parsed = urlparse(route.request.url)
        credential = route.request.headers.get("authorization")
        requests.append((parsed.path, credential))
        asserted_identities.extend(
            {"x-oam-user", "x-oam-tenant"}.intersection(route.request.headers)
        )
        if parsed.path == "/v1/capabilities":
            route.fulfill(json=capabilities(mode))
            return
        if mode == "web" and not has_session(route):
            route.fulfill(status=401, json={"detail": {"code": "Unauthorized"}})
            return
        if credential != expected_key:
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
            elif action == "memory-stats":
                data = {"resource_count": 0}
            elif action == "resources":
                data = {"items": [], "next_after": None}
            else:
                assert action == "profile"
                data = {"profile_revision": None, "updated_at": None}
        route.fulfill(json=data)

    page.route("**/v1/**", respond)
    page.route("**/ui/session", web_session)
    page.goto(f"{url}?tenant=ignored")
    if mode == "web":
        entry = page.get_by_label("Web access key", exact=True)
        entry.wait_for()
        assert requests[-1] == ("/v1/users", None)
        assert page.locator("#status").inner_text() == ""
        entry.fill("wrong-key")
        page.get_by_role("button", name="Unlock collections").click()
        page.get_by_text("Request failed (Unauthorized).", exact=True).wait_for()
        assert entry.input_value() == ""
        entry.fill("web-fixture")
        page.get_by_role("button", name="Unlock collections").click()
        page.get_by_role("button", name="alice", exact=True).wait_for()
        assert entry.input_value() == ""
        assert "web-fixture" not in page.evaluate(
            "() => JSON.stringify([location.href, localStorage, sessionStorage, document.cookie])"
        )
        page.reload()
    if mode == "shared_key":
        assert not any(path == "/v1/users" for path, _ in requests)
        page.get_by_label("Shared API key", exact=True).fill("root-fixture")
        page.get_by_role("button", name="Unlock collections", exact=True).click()

    page.get_by_role("heading", name="Memory collections", exact=True).wait_for()
    page.get_by_role("button", name="alice", exact=True).click()
    page.get_by_role("heading", name="Home", exact=True).wait_for()
    page.locator('[data-view="memories"]').click()
    items = page.locator("#item-list")
    items.get_by_text("Evidence owned by alice", exact=True).wait_for()
    assert page.locator("#scope-label").inner_text() == "alice"
    detail_path = "/v1/users/alice/memories/shared-id"
    with page.expect_request(lambda request: urlparse(request.url).path == detail_path):
        items.get_by_role("button", name="Evidence owned by alice", exact=True).click()
    page.get_by_role("button", name="Switch collection", exact=True).click()
    assert items.get_by_text("Evidence owned by alice", exact=True).is_visible()
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    search = page.get_by_role("searchbox", name="Search collections", exact=True)
    assert search.evaluate("element => element === document.activeElement")
    search.press("Escape")
    playwright.expect(page.get_by_role("button", name="Switch collection")).to_be_focused()
    page.get_by_role("button", name="Switch collection").click()
    search.fill("not-found")
    page.get_by_text("No matching collections.", exact=True).wait_for()
    search.fill("bo")
    page.get_by_role("button", name="bob", exact=True).click()
    items.get_by_text("Evidence owned by bob", exact=True).wait_for()
    assert urlparse(page.url).path == "/ui/bob"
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
    assert not asserted_identities

    if mode == "web":
        page.reload()
        items.get_by_text("Evidence owned by bob", exact=True).wait_for()
        assert page.locator("#connection").is_hidden()
        assert page.locator("#switch-collection-label").inner_text() == "bob"
        with page.expect_response("**/ui/session") as logout:
            page.get_by_role("button", name="Sign out", exact=True).click()
        assert logout.value.request.method == "DELETE"
        entry.wait_for()
        assert page.locator("#collection-picker-items").inner_text() == ""
        assert page.get_by_text("Evidence owned by bob", exact=True).count() == 0
        page.reload()
        entry.wait_for()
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


def capabilities(mode):
    if mode == "web":
        return {"auth_mode": "shared_key", "features": {"inspector_web_login": True}}
    return {"auth_mode": mode, "features": {}}


def has_session(route):
    assert "x-oam-inspector" not in route.request.headers
    assert "authorization" not in route.request.headers
    return route.request.header_value("cookie") == "session=active"


def seed_session(page, url):
    page.context.add_cookies(
        [
            {
                "name": "session",
                "value": "active",
                "domain": urlparse(url).hostname,
                "path": "/",
                "httpOnly": True,
                "sameSite": "Lax",
            }
        ]
    )


def web_session(route):
    request = route.request
    assert "x-oam-inspector" not in request.headers
    assert "authorization" not in request.headers
    if request.method == "POST":
        assert request.headers["content-type"] == "application/json"
        if request.post_data_json != {"key": "web-fixture"}:
            route.fulfill(status=401, json={"detail": {"code": "Unauthorized"}})
            return
        cookie = "session=active"
    else:
        assert request.method == "DELETE"
        cookie = "session=; Max-Age=0"
    route.fulfill(
        json={"success": True}, headers={"Set-Cookie": f"{cookie}; HttpOnly; SameSite=Lax; Path=/"}
    )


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


@pytest.mark.parametrize(
    ("inspector", "initial_opacity"),
    [
        pytest.param([], "0", id="mouse"),
        # Blink pointer types 6 = coarse (2) and fine (4), with a mouse as the primary pointer.
        pytest.param(["--blink-settings=availablePointerTypes=6"], "1", id="hybrid"),
    ],
    indirect=["inspector"],
)
def test_copy_full_collection_name_keeps_picker_and_selection(inspector, initial_opacity):
    page, url = inspector
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    name = "project-" + "0123456789" * 8 + "-end"
    items = [{"user_id": user, "last_write_at": None} for user in ("alice", name)]
    page.route("**/v1/capabilities", lambda route: route.fulfill(json=capabilities("none")))
    page.route(
        "**/v1/users?**",
        lambda route: route.fulfill(json={"items": items, "total": 2, "limit": 50, "offset": 0}),
    )
    page.route("**/v1/users/*/**", lambda route: route.fulfill(json={"items": [], "total": 0}))
    page.goto(url)
    alice = page.get_by_role("button", name="alice", exact=True)
    row = page.get_by_role("listitem").filter(has=alice)
    copy = row.get_by_role("button", name="Copy name", exact=True)
    playwright.expect(copy).to_have_css("opacity", initial_opacity)
    alice.hover()
    playwright.expect(copy).to_have_css("opacity", "1")
    playwright.expect(copy).to_have_attribute("title", "Copy name")
    copy.click()
    row.get_by_text("Copied", exact=True).wait_for()
    assert page.evaluate("navigator.clipboard.readText()") == "alice"
    assert page.url == url

    alice.click()
    page.locator("#switch-collection").wait_for()
    page.locator("#language").select_option("zh-CN")
    page.locator("#switch-collection").click()
    search = page.get_by_role("searchbox")
    search.fill("project")
    target = page.get_by_role("button", name=name, exact=True)
    assert target.locator("span").evaluate("node => node.scrollWidth > node.clientWidth")
    target.press("Tab")
    copy = page.get_by_role("button", name="复制名称", exact=True)
    playwright.expect(copy).to_be_focused()
    playwright.expect(copy).to_have_css("opacity", "1")
    assert copy.get_attribute("title") == "复制名称"
    copy.press("Enter")
    copy.get_by_text("已复制", exact=True).wait_for()
    assert page.evaluate("navigator.clipboard.readText()") == name
    assert search.input_value() == "project"
    assert urlparse(page.url).path == "/ui/alice"

    page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: undefined})")
    copy.click()
    copy.get_by_text("复制失败", exact=True).wait_for()
    assert search.is_visible()
    assert page.locator("#switch-collection-label").inner_text() == "alice"


def test_switcher_fits_dated_collection_ids_on_one_line(inspector):
    page, url = inspector
    user = "default-1234567890123456789"
    users = [
        user,
        "engineering-group-qa-west-collection-0001",
        "engineering-group-qa-west-collection-0002",
    ]
    timestamp = "2026-11-12T08:30:00Z"
    items = [{"user_id": name, "last_write_at": timestamp} for name in users]
    page.clock.set_fixed_time("2026-11-12T10:35:00Z")
    page.route("**/v1/capabilities", lambda route: route.fulfill(json=capabilities("none")))
    page.route(
        "**/v1/users?**",
        lambda route: route.fulfill(json={"items": items, "total": 3, "limit": 50, "offset": 0}),
    )
    page.route(
        "**/v1/users/*/**",
        lambda route: route.fulfill(json={"items": [], "total": 12, "updated_at": timestamp}),
    )
    page.route(
        "**/memory-stats?count_only=true",
        lambda route: route.fulfill(json={"memory_count": 12, "resource_count": 0}),
    )
    page.goto(url)
    row = page.get_by_role("button", name=users[1], exact=True)
    playwright.expect(row.locator("time")).to_have_text("2h ago")
    row.get_by_text("12", exact=True).wait_for()
    page.get_by_role("button", name=user, exact=True).click()
    page.clock.set_fixed_time("2026-11-12T11:35:00Z")
    picker = page.locator("#collection-switcher")
    for width in (1280, 390, 320):
        page.set_viewport_size({"width": width, "height": 720})
        page.get_by_role("button", name="Switch collection").click()
        if width >= 390:
            assert page.locator("#switch-collection-label").evaluate(
                "node => node.scrollWidth <= node.clientWidth"
            )
        updated = picker.locator("time").first
        playwright.expect(updated).to_have_text("3h ago")
        assert updated.get_attribute("datetime") == timestamp
        assert "2026" in updated.get_attribute("title")
        picker.get_by_role("button", name=user, exact=True).get_by_text("12", exact=True).wait_for()
        for name in users if width >= 390 else [user]:
            label = picker.get_by_text(name, exact=True)
            assert label.evaluate("""node => {
                const text = document.createRange();
                text.selectNodeContents(node);
                return text.getClientRects().length === 1 && node.scrollWidth <= node.clientWidth;
            }"""), (width, name)
        assert picker.evaluate("node => node.scrollWidth <= node.clientWidth")
        page.keyboard.press("Escape")


def test_directory_loads_only_visible_counts_and_keeps_search_usable(inspector):
    page, url = inspector
    page.set_viewport_size({"width": 1024, "height": 600})
    page.clock.set_fixed_time("2026-11-12T08:52:00Z")
    items = [{"user_id": f"user-{i}", "last_write_at": "2026-11-12T08:30:00Z"} for i in range(50)]
    pending = []

    def respond(route):
        path = urlparse(route.request.url).path
        if path == "/v1/capabilities":
            return route.fulfill(json=capabilities("shared_key"))
        assert route.request.headers.get("authorization") == "Bearer root-fixture"
        if path == "/v1/users":
            return route.fulfill(json={"items": items, "total": 50, "limit": 50, "offset": 0})
        assert (
            path.endswith("/memory-stats")
            and urlparse(route.request.url).query == "count_only=true"
        )
        pending.append(route)
        if path.endswith("/user-49/memory-stats"):
            route.fulfill(json={"memory_count": 0, "resource_count": 9})

    page.route("**/v1/**", respond)
    page.goto(url)
    page.get_by_label("Shared API key").fill("root-fixture")
    with page.expect_request("**/user-1/memory-stats?count_only=true"):
        page.get_by_role("button", name="Unlock collections").click()
    page.get_by_role("searchbox").fill("user-49")
    last = page.get_by_role("button", name="user-49", exact=True)
    last.get_by_text("22m ago").wait_for()
    assert len(pending) == 2
    with page.expect_request("**/user-49/memory-stats?count_only=true"):
        pending[0].fulfill(json={"memory_count": 2, "resource_count": -1})
    last.get_by_text("9", exact=True).wait_for()
    assert len(pending) == 3
    pending[1].fulfill(status=503)
    page.get_by_role("searchbox").fill("")
    for user in ("user-0", "user-1"):
        row = page.get_by_role("button", name=user, exact=True)
        playwright.expect(row.locator("data")).to_have_text("—")


def test_switcher_sums_cached_memories_and_library_and_refreshes_initially_empty_rows(inspector):
    page, url = inspector
    page.clock.set_fixed_time("2026-11-12T08:52:00Z")
    items = [
        {"user_id": "alice", "last_write_at": "2026-11-12T08:30:00Z"},
        {"user_id": "bob", "last_write_at": None},
    ]
    page.route("**/v1/capabilities", lambda route: route.fulfill(json=capabilities("none")))
    page.route(
        "**/v1/users?**",
        lambda route: route.fulfill(json={"items": items, "total": 2, "limit": 50, "offset": 0}),
    )
    page.route("**/v1/users/*/**", lambda route: route.fulfill(json={"items": [], "total": 5}))
    page.route("**/alice/memory-stats", lambda r: r.fulfill(json={"resource_count": 7}))
    page.route(
        "**/alice/memory-stats?count_only=true",
        lambda r: r.fulfill(json={"memory_count": 2, "resource_count": 4}),
    )
    page.route(
        "**/bob/memory-stats?count_only=true",
        lambda r: r.fulfill(json={"memory_count": 0, "resource_count": 3}),
    )
    page.goto(url)
    alice = page.get_by_role("button", name="alice", exact=True)
    bob = page.get_by_role("button", name="bob", exact=True)
    playwright.expect(alice.locator("data")).to_have_text("6")
    assert alice.locator("data").get_attribute("title") == "Memories from messages 2 + Library 4"
    bob.get_by_text("0", exact=True).wait_for()
    page.clock.set_fixed_time("2026-11-12T08:54:00Z")
    items[1]["last_write_at"] = "2026-11-12T08:53:00Z"
    alice.click()
    switch = page.get_by_role("button", name="Switch collection")
    switch.wait_for()
    page.clock.set_fixed_time("2026-11-12T08:54:55Z")
    switch.click()
    playwright.expect(alice.locator("data")).to_have_text("12")
    assert alice.locator("data").get_attribute("title") == "Memories from messages 5 + Library 7"
    bob.get_by_text("3", exact=True).wait_for()
    bob.get_by_text("1m ago", exact=True).wait_for()
    page.keyboard.press("Escape")
    page.clock.set_fixed_time("2026-11-12T08:55:05Z")
    switch.click()
    playwright.expect(alice.locator("data")).to_have_text("6")


def test_first_resource_updates_count_and_write_time_on_immediate_switch(inspector):
    page, url = inspector
    page.clock.set_fixed_time("2026-11-12T08:52:00Z")
    item = {"user_id": "alice", "last_write_at": None}

    def respond(route):
        path = urlparse(route.request.url).path
        if path == "/v1/capabilities":
            return route.fulfill(json=capabilities("none"))
        if path == "/v1/users":
            return route.fulfill(json={"items": [item], "total": 1, "offset": 0, "limit": 50})
        if path.endswith("/resources") and route.request.method == "POST":
            item["last_write_at"] = "2026-11-12T08:51:58Z"
            return route.fulfill(status=202, json={"operation_id": "op", "revision": 1})
        if path.endswith("/memory-stats"):
            counts = {"resource_count": int(item["last_write_at"] is not None)}
            if urlparse(route.request.url).query == "count_only=true":
                counts["memory_count"] = 0
            return route.fulfill(json=counts)
        if path.endswith("/library-settings"):
            return route.fulfill(json={"effective": {"indexing_mode": "light"}})
        route.fulfill(json={"items": [], "total": 0})

    page.route("**/v1/**", respond)
    page.goto(url)
    alice = page.get_by_role("button", name="alice", exact=True)
    alice.click()
    page.locator('[data-view="resources"]').click()
    page.get_by_role("button", name="Add Resource", exact=True).click()
    page.get_by_role("combobox", name="Input", exact=True).select_option("text")
    page.get_by_label("Original text", exact=True).fill("New notes")
    page.locator(".resource-form button[type=submit]").click()
    page.get_by_role("heading", name="Durable operation").wait_for()
    page.get_by_role("button", name="Switch collection").click()
    alice.get_by_text("now", exact=True).wait_for()
    playwright.expect(alice.locator("data")).to_have_text("1")
    assert alice.locator("time").get_attribute("datetime") == item["last_write_at"]


def test_picker_updates_after_removing_a_memory_from_a_filtered_list(inspector):
    page, url = inspector
    item = {"unit_id": "u1", "memory_id": "m1", "kind": "fact", "text": "Notebook", "citations": []}
    total = 3

    def respond(route):
        nonlocal total
        request = urlparse(route.request.url)
        if request.path == "/v1/capabilities":
            return route.fulfill(json=capabilities("none"))
        if request.path == "/v1/users":
            users = [{"user_id": "alice", "last_write_at": "2026-11-12T08:30:00Z"}]
            return route.fulfill(json={"items": users, "total": 1, "offset": 0, "limit": 50})
        if request.path.endswith("/memory-stats"):
            return route.fulfill(json={"memory_count": total, "resource_count": 4})
        if request.path.endswith("/memories/m1"):
            if route.request.method == "DELETE":
                total = 2
                return route.fulfill(json={"operation_id": "op1", "cleanup_status": "accepted"})
            return route.fulfill(json=item)
        if request.path.endswith("/memories") and "memory_type=basic" in request.query:
            if "category=fact" in request.query:
                return route.fulfill(
                    json={"items": [item] if total == 3 else [], "total": total - 2}
                )
            return route.fulfill(json={"items": [item], "total": total})
        route.fulfill(json={"items": []})

    page.route("**/v1/**", respond)
    page.goto(url)
    alice = page.get_by_role("button", name="alice", exact=True)
    alice.get_by_text("7", exact=True).wait_for()
    alice.click()
    page.locator('[data-view="memories"]').click()
    page.locator('[data-category="fact"]').click()
    page.get_by_text("1 of 1 shown", exact=True).wait_for()
    page.locator("#item-list .list-item").click()
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response("**/memories?*category=fact*"):
        page.get_by_role("button", name="Remove Memory Unit", exact=True).click()
    page.get_by_role("button", name="Switch collection").click()
    alice.get_by_text("6", exact=True).wait_for()


def test_selecting_collection_navigates_to_user_home_url(inspector):
    page, url = inspector

    def respond(route):
        parsed = urlparse(route.request.url)
        if parsed.path == "/v1/capabilities":
            route.fulfill(json={"auth_mode": "none"})
        elif parsed.path == "/v1/users":
            route.fulfill(
                json={
                    "items": [{"user_id": "ac-probe-1797934816", "last_write_at": None}],
                    "total": 1,
                    "limit": 50,
                    "offset": 0,
                }
            )
        elif parsed.path in (
            "/v1/users/ac-probe-1797934816/memories",
            "/v1/users/ac-probe-1797934816/resources",
        ):
            route.fulfill(json={"items": [], "next_after": None})
        elif parsed.path == "/v1/users/ac-probe-1797934816/profile":
            route.fulfill(json={"profile_revision": None, "updated_at": None})
        elif parsed.path == "/v1/users/ac-probe-1797934816/memory-stats":
            route.fulfill(json={"resource_count": 0})
        else:
            raise AssertionError(f"Unexpected request: {route.request.url}")

    page.route("**/v1/**", respond)
    page.goto(f"{url}?view=memories")
    page.get_by_role("button", name="ac-probe-1797934816", exact=True).click()
    page.get_by_role("heading", name="Home", exact=True).wait_for()

    assert page.url.endswith("/ui/ac-probe-1797934816?view=home")


@pytest.mark.parametrize("mode", ["none", "shared_key", "api_key"])
def test_user_path_opens_named_collection(inspector, mode):
    page, url = inspector
    requested_users = []

    def respond(route):
        parsed = urlparse(route.request.url)
        if parsed.path == "/v1/capabilities":
            route.fulfill(json={"auth_mode": mode, "features": {}})
        elif parsed.path == "/v1/users":
            if (
                mode == "shared_key"
                and route.request.headers.get("authorization") != "Bearer root-fixture"
            ):
                route.fulfill(status=403, json={"detail": {"code": "Forbidden"}})
                return
            offset = int(parse_qs(parsed.query).get("offset", ["0"])[0])
            if mode in {"none", "shared_key"} and offset == 0:
                items = [{"user_id": f"user-{index}", "last_write_at": None} for index in range(50)]
                total = 51
            elif mode in {"none", "shared_key"}:
                items = [{"user_id": "dsh", "last_write_at": None}]
                total = 51
            else:
                items = [{"user_id": "dsh", "last_write_at": None}]
                total = 1
            route.fulfill(
                json={
                    "items": items,
                    "total": total,
                    "limit": 50,
                    "offset": offset,
                }
            )
        elif parsed.path.startswith("/v1/users/dsh/"):
            requested_users.append(parsed.path)
            expected_key = {"shared_key": "root-fixture", "api_key": "dsh-fixture"}.get(mode)
            if expected_key:
                assert route.request.headers.get("authorization") == f"Bearer {expected_key}"
            route.fulfill(json={"items": [], "next_after": None})
        else:
            raise AssertionError(f"Unexpected request: {route.request.url}")

    page.route("**/v1/**", respond)
    page.goto(f"{url}dsh?view=memories")
    if mode == "shared_key":
        page.get_by_label("Shared API key", exact=True).fill("dsh-fixture")
        page.get_by_role("button", name="Unlock collections", exact=True).click()
        page.get_by_text("Request failed (Forbidden).", exact=True).wait_for()
        assert not requested_users
        page.get_by_label("Shared API key", exact=True).fill("root-fixture")
        page.get_by_role("button", name="Unlock collections", exact=True).click()
    elif mode == "api_key":
        page.get_by_label("User ID", exact=True).wait_for()
        assert page.locator("#user").input_value() == "dsh"
        page.get_by_label("API credential", exact=True).fill("dsh-fixture")
        page.get_by_role("button", name="Connect", exact=True).click()
    page.locator("#workspace").wait_for(state="visible")
    assert page.url.endswith("/ui/dsh?view=memories")
    assert "/v1/users/dsh/memories" in requested_users
    assert page.locator("#switch-collection-label").inner_text() == (
        "Switch user" if mode == "api_key" else "dsh"
    )
    if mode == "shared_key":
        page.get_by_role("button", name="Switch collection", exact=True).click()
        page.get_by_role("button", name="user-0", exact=True).wait_for()
        assert page.get_by_label("User ID", exact=True).is_hidden()


def test_user_path_stops_after_directory_page_failure(inspector):
    page, url = inspector
    users_requests = []

    def respond(route):
        parsed = urlparse(route.request.url)
        if parsed.path == "/v1/capabilities":
            route.fulfill(json={"auth_mode": "none", "features": {}})
        elif parsed.path == "/v1/users":
            offset = int(parse_qs(parsed.query).get("offset", ["0"])[0])
            users_requests.append(offset)
            if offset == 0:
                route.fulfill(
                    json={
                        "items": [
                            {"user_id": f"user-{index}", "last_write_at": None}
                            for index in range(50)
                        ],
                        "total": 51,
                        "limit": 50,
                        "offset": 0,
                    }
                )
            else:
                route.fulfill(status=503, json={"detail": {"code": "DirectoryUnavailable"}})
        else:
            raise AssertionError(f"Unexpected request: {route.request.url}")

    page.route("**/v1/**", respond)
    page.goto(f"{url}dsh?view=memories")
    page.get_by_text("Request failed (DirectoryUnavailable).", exact=True).wait_for()
    assert users_requests == [0, 50]


def test_manual_choice_supersedes_pending_shared_bookmark(inspector):
    page, url = inspector
    pending = []

    def respond(route):
        endpoint = urlparse(route.request.url)
        if endpoint.path == "/v1/capabilities":
            route.fulfill(json=capabilities("shared_key"))
        elif endpoint.path == "/v1/users":
            if parse_qs(endpoint.query)["offset"] == ["1"]:
                pending.append(route)
                return
            route.fulfill(json={"items": [{"user_id": "alice"}], "offset": 0, "total": 2})
        else:
            route.fulfill(json={"items": [], "next_after": None})

    page.route("**/v1/**", respond)
    page.goto(f"{url}dsh?view=memories")
    page.get_by_label("Shared API key", exact=True).fill("root-fixture")
    with page.expect_request(lambda request: "offset=1" in request.url):
        page.get_by_role("button", name="Unlock collections").click()
    page.get_by_role("button", name="alice", exact=True).click()
    page.wait_for_url("**/ui/alice?view=home")
    toggle = page.get_by_role("button", name="Switch collection", exact=True)
    toggle.click()
    pending[0].fulfill(json={"items": [{"user_id": "dsh"}], "offset": 1, "total": 2})
    page.get_by_role("button", name="dsh", exact=True).wait_for()
    playwright.expect(toggle).to_have_text("alice▾")
    assert page.url.endswith("/ui/alice?view=home")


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


@pytest.mark.parametrize("mode", ["shared_key", "web"])
def test_shared_sign_in_never_offers_personal_credentials(inspector, mode):
    page, url = inspector
    config = capabilities(mode)
    config["features"]["operator_memory_settings"] = True
    page.route("**/v1/capabilities", lambda route: route.fulfill(json=config))
    page.route(
        "**/v1/users?**",
        lambda route: route.fulfill(status=401, json={"detail": {"code": "Unauthorized"}}),
    )
    page.route("**/ui/session", web_session)
    page.goto(url)
    key = page.get_by_label("Web access key" if mode == "web" else "Shared API key", exact=True)
    personal = page.get_by_role("button", name="Personal memory sign-in", exact=True)
    key.wait_for()
    assert personal.is_hidden()
    key.fill("wrong-key")
    page.get_by_role("button", name="Unlock collections").click()
    page.get_by_text("Request failed (Unauthorized).", exact=True).wait_for()
    assert personal.is_hidden()
    page.get_by_role("button", name="Operator sign-in").click()
    page.get_by_label("Operator credential").wait_for()
    assert personal.is_hidden()
    page.get_by_role("button", name="Back", exact=True).click()
    key.wait_for()
    assert page.get_by_label("User ID", exact=True).is_hidden()


def test_shared_page_retries_failed_discovery_without_personal_sign_in(inspector):
    page, url = inspector
    shell = (
        (WEB / "index.html").read_text(encoding="utf-8").replace("__OAM_AUTH_MODE__", "shared_key")
    )
    page.route(url, lambda route: route.fulfill(content_type="text/html", body=shell))
    page.route("**/v1/capabilities", lambda route: route.fulfill(json=capabilities("web")))
    page.route("**/v1/capabilities", lambda route: route.fulfill(status=503), times=1)
    page.route("**/v1/users?**", lambda route: route.fulfill(status=401))
    page.goto(url)
    retry = page.get_by_role("button", name="Retry", exact=True)
    retry.wait_for()
    assert page.get_by_label("User ID", exact=True).is_hidden()
    retry.click()
    page.get_by_label("Web access key", exact=True).wait_for()
    assert page.get_by_label("User ID", exact=True).is_hidden()


@pytest.mark.parametrize("mode", ["api_key", None, "discovery_failure"])
def test_personal_sign_in_uses_key_and_user_path_without_identity_headers(inspector, mode):
    page, url = inspector
    paths = []
    asserted_identities = []

    def respond(route):
        path = urlparse(route.request.url).path
        paths.append(path)
        if path == "/v1/capabilities":
            if mode == "discovery_failure":
                route.fulfill(status=503, json={})
            else:
                route.fulfill(json=capabilities(mode) if mode else {})
            return
        headers = route.request.headers
        asserted_identities.extend({"x-oam-user", "x-oam-tenant"}.intersection(headers))
        if (
            not path.startswith("/v1/users/alice/")
            or headers.get("authorization") != "Bearer alice-fixture"
        ):
            route.fulfill(status=401, json={"detail": {"code": "Unauthorized"}})
            return
        route.fulfill(json={"items": [], "next_after": None})

    page.route("**/v1/**", respond)
    if mode == "discovery_failure":
        seed_session(page, url)
        page.route("**/ui/session", web_session)
    page.goto(f"{url}?tenant=ignored")
    assert page.get_by_label("Tenant", exact=True).count() == 0
    page.get_by_label("User ID", exact=True).fill("alice")
    page.get_by_label("API credential", exact=True).fill("alice-fixture")
    page.get_by_role("button", name="Connect", exact=True).click()
    playwright.expect(page.locator("#scope-label")).to_have_text("alice")
    assert not asserted_identities
    assert "/v1/users" not in paths
    assert page.get_by_role("button", name="Switch collection", exact=True).is_hidden()
    if mode == "discovery_failure":
        page.get_by_role("button", name="Sign out", exact=True).click()
        page.get_by_label("User ID", exact=True).wait_for()
        assert not page.context.cookies()
        return
    page.get_by_role("button", name="Switch user", exact=True).click()
    assert page.locator("#workspace").is_hidden()
    assert page.get_by_label("API credential", exact=True).input_value() == ""
    assert page.get_by_label("User ID", exact=True).evaluate("el => el === document.activeElement")


@pytest.mark.parametrize("mode", ["none", "shared_key", "web"])
def test_operator_can_sign_out_after_leaving_a_collection(inspector, mode):
    page, url = inspector
    directory_key = "Bearer root-fixture" if mode == "shared_key" else None

    def respond(route):
        path = urlparse(route.request.url).path
        credential = route.request.headers.get("authorization")
        if path == "/v1/capabilities":
            config = capabilities(mode)
            config["features"]["operator_memory_settings"] = True
            route.fulfill(json=config)
        elif path == "/v1/operator/memory-settings":
            assert credential == "Bearer operator-fixture"
            assert "x-oam-inspector" not in route.request.headers
            assert not route.request.header_value("cookie")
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
            if mode == "web" and not has_session(route):
                route.fulfill(status=401, json={"detail": {"code": "Unauthorized"}})
                return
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
    page.route("**/ui/session", web_session)
    page.goto(url)
    if mode == "web":
        page.get_by_label("Web access key", exact=True).fill("web-fixture")
        page.get_by_role("button", name="Unlock collections").click()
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
    assert page.url == url

    if mode == "none":
        page.get_by_role("button", name="alice", exact=True).wait_for()
    elif mode == "web":
        page.reload()
        page.get_by_label("Web access key", exact=True).wait_for()
    else:
        assert page.get_by_label("Shared API key", exact=True).input_value() == ""


@pytest.mark.parametrize("action", ["lock", "expire", "failed_logout"])
def test_web_session_lock_and_expiration_clear_collection_data(inspector, action):
    page, url = inspector

    def respond(route):
        path = urlparse(route.request.url).path
        if path == "/v1/capabilities":
            route.fulfill(json=capabilities("web"))
        elif not has_session(route):
            route.fulfill(status=401, json={"detail": {"code": "Unauthorized"}})
        elif path == "/v1/users":
            route.fulfill(json={"items": [{"user_id": "alice"}], "total": 1, "offset": 0})
        else:
            route.fulfill(json={"items": [], "next_after": None})

    page.route("**/v1/**", respond)
    page.route("**/ui/session", web_session)
    page.goto(url)
    entry = page.get_by_label("Web access key", exact=True)
    entry.fill("web-fixture")
    page.get_by_role("button", name="Unlock collections").click()
    if action == "failed_logout":
        page.route(
            "**/ui/session", lambda route: route.fulfill(content_type="text/html", body="Login")
        )
    if action != "expire":
        page.locator("#lock-collections").click()
    else:
        page.get_by_role("button", name="alice", exact=True).click()
        page.locator("#workspace").wait_for()
        page.context.clear_cookies()
        page.locator('[data-view="configs"]').click()
    entry.wait_for()
    assert page.locator("#workspace").is_hidden()
    assert page.locator("#collection-picker-items").inner_text() == ""
    assert page.locator("#switch-collection-label").text_content() == ""
    if action == "failed_logout":
        assert "Sign-out failed" in page.locator("#status").inner_text()
    else:
        assert not page.context.cookies()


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


@pytest.mark.parametrize("resume, denial", [(False, 503), (False, 401), (True, None)])
@pytest.mark.parametrize("delete_fails", [False, True])
def test_web_directory_failure_ends_session_or_warns(inspector, resume, denial, delete_fails):
    page, url = inspector

    def directory(route):
        if not has_session(route):
            route.fulfill(status=401, json={"detail": {"code": "AuthenticationFailed"}})
        elif resume:
            route.abort()
        else:
            route.fulfill(status=denial, json={"detail": {"code": "DirectoryUnavailable"}})

    def session(route):
        if delete_fails and route.request.method == "DELETE":
            route.abort()
        else:
            web_session(route)

    page.route("**/v1/capabilities", lambda route: route.fulfill(json=capabilities("web")))
    page.route("**/v1/users?**", directory)
    page.route("**/ui/session", session)
    if resume:
        seed_session(page, url)
    page.goto(url)
    entry = page.get_by_label("Web access key", exact=True)
    if not resume:
        entry.fill("web-fixture")
        page.get_by_role("button", name="Unlock collections").click()
    entry.wait_for()
    assert page.locator("#workspace").is_hidden()
    assert page.locator("#collection-picker-items").inner_text() == ""
    assert bool(page.context.cookies()) == delete_fails
    status = page.locator("#status").inner_text()
    if delete_fails:
        assert "Sign-out failed" in status
    else:
        assert ("Unable to reach" if resume else "DirectoryUnavailable") in status


@pytest.mark.parametrize(
    ("method", "mode"), [("GET", "shared_key"), ("PATCH", "shared_key"), ("GET", "web")]
)
def test_late_settings_denial_does_not_close_new_collection(inspector, method, mode):
    page, url = inspector
    pending = []

    def respond(route):
        path = urlparse(route.request.url).path
        if path == "/v1/capabilities":
            route.fulfill(json=capabilities(mode))
        elif path == "/v1/users":
            route.fulfill(
                json={"items": [{"user_id": "alice"}, {"user_id": "bob"}], "total": 2, "offset": 0}
            )
        elif path == "/v1/users/alice/retrieval-settings":
            if route.request.method == method:
                pending.append(route)
                return
            values = {"fast.context_max_tokens": 500}
            route.fulfill(
                json={"revision": 0, "baseline": values, "effective": values, "overrides": {}}
            )
        else:
            route.fulfill(json={"items": []})

    page.route("**/v1/**", respond)
    page.goto(url)
    if mode == "shared_key":
        page.get_by_label("Shared API key", exact=True).fill("root-fixture")
        page.get_by_role("button", name="Unlock collections").click()
    page.get_by_role("button", name="alice", exact=True).click()
    with page.expect_request(lambda r: r.url.endswith("retrieval-settings") and r.method == method):
        page.locator('[data-view="configs"]').click()
        if method == "PATCH":
            page.get_by_text("Fast retrieval settings", exact=True).click()
            page.locator('[name="fast.context_max_tokens"]').fill("600")
            page.locator(".retrieval-settings").get_by_role("button", name="Save changes").click()
    page.locator('[data-view="retrieve"]').click()
    page.get_by_role("button", name="Switch collection").click()
    page.get_by_role("button", name="bob", exact=True).click()
    page.locator("#switch-collection-label").get_by_text("bob", exact=True).wait_for()
    with page.expect_response("**/retrieval-settings") as response:
        pending[0].fulfill(status=401, json={"detail": {"code": "AuthenticationFailed"}})
    response.value.finished()
    page.evaluate("() => new Promise(requestAnimationFrame)")
    assert page.locator("#workspace").is_visible()
    assert page.locator("#switch-collection-label").inner_text() == "bob"


@pytest.mark.parametrize("mode", ["none", "shared_key", "web"])
def test_create_collection_from_empty_directory_and_switcher(inspector, mode):
    page, url = inspector
    users = []
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def respond(route):
        request = route.request
        path = urlparse(request.url).path
        if path == "/v1/capabilities":
            return route.fulfill(json=capabilities(mode))
        if mode == "web":
            if not has_session(route):
                return route.fulfill(status=401, json={"detail": {"code": "Unauthorized"}})
        else:
            assert request.headers.get("authorization") == (
                "Bearer root-fixture" if mode == "shared_key" else None
            )
        if path == "/v1/collections":
            assert request.method == "POST"
            user = request.post_data_json["user_id"]
            if user in users:
                return route.fulfill(
                    status=409, json={"detail": {"code": "CollectionAlreadyExists"}}
                )
            users.append(user)
            return route.fulfill(status=201, json={"user_id": user})
        if path == "/v1/users":
            if mode == "none" and users:
                return route.fulfill(status=503)
            items = [{"user_id": user, "last_write_at": None} for user in users]
            return route.fulfill(
                json={"items": items, "total": len(items), "limit": 50, "offset": 0}
            )
        assert path.split("/")[3] in users
        if path.endswith("/memory-stats"):
            return route.fulfill(json={"resource_count": 0})
        if path.endswith("/profile"):
            return route.fulfill(json={"profile_revision": None, "updated_at": None})
        return route.fulfill(json={"items": [], "next_after": None})

    page.route("**/v1/**", respond)
    if mode == "web":
        seed_session(page, url)
    page.goto(url)
    if mode == "shared_key":
        page.get_by_label("Shared API key").fill("root-fixture")
        page.get_by_role("button", name="Unlock collections").click()
    page.get_by_text("No memory collections yet.", exact=True).wait_for()
    for user in ("alice", "bob"):
        page.get_by_role("button", name="New collection").click()
        dialog = page.get_by_role("dialog", name="New collection")
        field = dialog.get_by_label("Collection ID (user_id)")
        if user == "bob":
            field.fill("alice")
            dialog.get_by_role("button", name="Create", exact=True).click()
            dialog.get_by_role("alert").get_by_text("already exists").wait_for()
            assert page.url.endswith("/ui/alice?view=memories")
        field.fill(f" {user} ")
        field.press("Enter")
        page.wait_for_url(f"**/ui/{user}?view=home")
        page.get_by_role("heading", name="Home", exact=True).wait_for()
        if user == "alice":
            page.locator('[data-view="memories"]').click()
        else:
            for navigate, expected in ((page.go_back, "alice"), (page.go_forward, "bob")):
                navigate()
                page.wait_for_url(f"**/ui/{expected}?view=home")
                playwright.expect(page.locator("#switch-collection-label")).to_have_text(expected)
        page.get_by_role("button", name="Switch collection").click()
        page.get_by_role("button", name=user, exact=True).wait_for()
        assert not page.get_by_text("No memory collections yet.").is_visible()
    page.get_by_role("button", name="alice", exact=True).click()
    page.wait_for_url("**/ui/alice?view=home")
    if mode == "web":
        page.get_by_role("button", name="Switch collection").click()
        page.get_by_role("button", name="New collection").click()
        page.context.clear_cookies()
        field.fill("expired")
        field.press("Enter")
        page.get_by_label("Web access key", exact=True).wait_for()
        assert dialog.is_hidden() and page.locator("#workspace").is_hidden()
    assert users == ["alice", "bob"]
    assert not errors


def test_new_collection_remains_available_across_directory_pages(inspector):
    page, url = inspector
    users = ["alice", "bob"]

    def respond(route):
        request = route.request
        parsed = urlparse(request.url)
        if parsed.path == "/v1/capabilities":
            return route.fulfill(json=capabilities("none"))
        if parsed.path == "/v1/collections":
            users.append(request.post_data_json["user_id"])
            users.sort()
            return route.fulfill(status=201, json=request.post_data_json)
        if parsed.path == "/v1/users":
            offset = int(parse_qs(parsed.query)["offset"][0])
            return route.fulfill(
                json={
                    "items": [{"user_id": users[offset], "last_write_at": None}],
                    "offset": offset,
                    "total": len(users),
                    "limit": 1,
                }
            )
        if parsed.path.endswith("/memory-stats"):
            return route.fulfill(json={"resource_count": 0})
        if parsed.path.endswith("/profile"):
            return route.fulfill(json={"profile_revision": None})
        return route.fulfill(json={"items": [], "next_after": None})

    page.route("**/v1/**", respond)
    page.goto(url)
    page.get_by_role("button", name="alice", exact=True).wait_for()
    for name in ("zulu", "aaron"):
        page.get_by_role("button", name="New collection").click()
        field = page.get_by_label("Collection ID (user_id)")
        field.fill(name)
        field.press("Enter")
        page.wait_for_url(f"**/ui/{name}?view=home")
        page.get_by_role("button", name="Switch collection").click()
        page.get_by_role("button", name=name, exact=True).wait_for()
    page.get_by_role("searchbox").fill("bob")
    page.get_by_role("button", name="bob", exact=True).wait_for()
    page.get_by_role("searchbox").fill("")
    page.get_by_role("button", name="Load more collections").wait_for(state="hidden")
    assert sorted(page.locator("#collection-picker-items button span").all_inner_texts()) == users
