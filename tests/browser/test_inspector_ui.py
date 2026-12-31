"""Browser check for the same-origin Inspector in headless Chromium."""

import json
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlparse

import pytest

from oam.contracts.retain import RecallRequest
from oam.profiles.prompt import PROFILE_SYSTEM

playwright = pytest.importorskip("playwright.sync_api")
WEB = Path(__file__).parents[2] / "src" / "oam" / "web"


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def stub_operator_discovery(page, *, default_mode="fast"):
    page.route("**/memory-stats", lambda route: route.fulfill(json={"resource_count": 0}))
    page.route(
        "**/v1/capabilities",
        lambda route: route.fulfill(json={"features": {"operator_memory_settings": False}}),
    )
    page.route(
        "**/library-settings",
        lambda route: (
            route.fulfill(json={"effective": {"indexing_mode": "light"}})
            if route.request.method == "GET"
            else route.fallback()
        ),
    )
    if default_mode is not None:
        page.route(
            "**/retrieval-settings",
            lambda route: (
                route.fulfill(json={"effective": {"default_recall_level": default_mode}})
                if route.request.method == "GET"
                else route.fallback()
            ),
        )


@pytest.mark.parametrize("revise", [False, True])
@pytest.mark.parametrize("destination", ["selection", "memories", "resources"])
def test_resource_receipt_preserves_newer_browse_intent(tmp_path, revise, destination):
    (tmp_path / "ui").symlink_to(WEB, target_is_directory=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(tmp_path)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    resources = [
        {
            "resource_id": name,
            "title": f"{name}\nnotes",
            "media_type": "text/html",
            "active_version": 1,
            "abstract": f"Content for {name}.",
        }
        for name in ["first", "second"]
    ]
    writes = []
    details = []
    lists = []
    hold_detail = False
    hold_lists = False
    memory = {
        "memory_id": "memory-one",
        "unit_id": "unit-one",
        "kind": "fact",
        "text": "Memory content.",
        "citations": [],
        "supports": [],
    }

    def respond(route):
        path = urlparse(route.request.url).path
        if route.request.method in {"POST", "PUT"}:
            writes.append(route)
            return
        if path.endswith("/profile"):
            data = {"profile_revision": None, "updated_at": None}
        elif urlparse(path).path.endswith("/memories"):
            data = {"items": [memory] if hold_lists else [], "next_after": None}
        elif path.endswith("/resources"):
            data = {"items": resources, "next_after": None}
        elif path.endswith("/profile-data"):
            data = {"items": [], "next_after": None}
        elif path.endswith("/memories/memory-one"):
            data = memory
        else:
            data = next(item for item in resources if path.endswith("/" + item["resource_id"]))
            if hold_detail:
                details.append((route, data))
                return
        if hold_lists and path.endswith("/" + destination):
            lists.append((route, data))
            return
        route.fulfill(status=200, content_type="application/json", body=json.dumps(data))

    try:
        with playwright.sync_playwright() as api, api.chromium.launch(headless=True) as browser:
            context = browser.new_context(locale="en-US")
            page = context.new_page()
            page.set_default_timeout(3000)
            page.add_init_script("""
                const originalFetch = window.fetch;
                window.completedWrites = 0;
                window.fetch = async (...args) => {
                    const response = await originalFetch(...args);
                    if (["POST", "PUT"].includes(args[1]?.method)) {
                        const originalJson = response.json.bind(response);
                        response.json = async () => {
                            const data = await originalJson();
                            window.completedWrites += 1;
                            return data;
                        };
                    }
                    return response;
                };
            """)
            page.route("**/v1/**", respond)
            stub_operator_discovery(page)
            try:
                page.goto(f"http://127.0.0.1:{server.server_port}/ui/")
                page.locator("#user").fill("alice")
                page.locator("#connect-form button").click()
                page.locator('[data-view="resources"]').click()
                page.locator("#item-list .list-item").first.click()
                detail = page.locator("#detail")
                detail.get_by_text("Content for first.", exact=True).wait_for()
                if revise:
                    detail.get_by_role("button", name="Revise", exact=True).click()
                else:
                    page.get_by_role("button", name="Add Resource", exact=True).click()
                    page.get_by_label("Title (optional)", exact=True).fill("new-resource")
                    page.get_by_role("combobox", name="Input", exact=True).select_option("text")
                page.get_by_label("Original text", exact=True).fill("Updated content.")
                with page.expect_request(
                    lambda request: request.method in {"POST", "PUT"}
                ) as write:
                    page.locator(".resource-form button[type=submit]").click()
                if revise:
                    assert "title" not in write.value.post_data_json
                if destination == "selection":
                    hold_detail = True
                    with page.expect_request(
                        lambda request: urlparse(request.url).path.endswith("/resources/second")
                    ):
                        page.locator("#item-list .list-item").nth(1).click()
                else:
                    hold_lists = True
                    page.clock.set_fixed_time("2030-01-01T00:00:00Z")
                    page.locator('[data-view="retrieve"]').click()
                    with page.expect_request(
                        lambda request: urlparse(request.url).path.endswith("/" + destination)
                    ):
                        page.locator(f'[data-view="{destination}"]').click()
                with page.expect_response(writes[0].request.url) as written:
                    writes.pop().fulfill(
                        status=202,
                        content_type="application/json",
                        body=json.dumps({"revision": 2, "operation_id": "resource-op"}),
                    )
                written.value.finished()
                page.wait_for_function("window.completedWrites === 1")
                for pending, data in details if destination == "selection" else reversed(lists):
                    pending.fulfill(
                        status=200, content_type="application/json", body=json.dumps(data)
                    )
                expected = {
                    "selection": "Content for second.",
                    "memories": "Memory content.",
                    "resources": "Content for first.",
                    "profile-data": "No current Profile Data are available.",
                }[destination]
                if destination in {"memories", "resources"}:
                    page.locator("#item-list .list-item").first.click()
                detail.get_by_text(expected, exact=True).wait_for()
                assert (
                    detail.get_by_role("heading", name="Durable operation", exact=True).count() == 0
                )
            finally:
                context.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_delete_list_refresh_preserves_new_resource_draft(tmp_path):
    (tmp_path / "ui").symlink_to(WEB, target_is_directory=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(tmp_path)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    pending = []
    deleted = False
    resource = {
        "resource_id": "first",
        "title": "First",
        "media_type": "text/html",
        "active_version": 1,
    }

    def respond(route):
        nonlocal deleted
        path = urlparse(route.request.url).path
        if route.request.method == "DELETE":
            deleted = True
            data = {"cleanup_operation_id": "delete-op", "cleanup_status": "queued"}
        elif path.endswith("/resources"):
            if deleted:
                pending.append(route)
                return
            data = {"items": [resource]}
        elif path.endswith("/resources/first"):
            data = resource
        else:
            data = {"items": []}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(data))

    try:
        with playwright.sync_playwright() as api, api.chromium.launch(headless=True) as browser:
            context = browser.new_context(locale="en-US")
            page = context.new_page()
            page.set_default_timeout(3000)
            page.route("**/v1/**", respond)
            stub_operator_discovery(page)
            try:
                page.goto(f"http://127.0.0.1:{server.server_port}/ui/")
                page.locator("#user").fill("alice")
                page.locator("#connect-form button").click()
                page.locator('[data-view="resources"]').click()
                page.locator("#item-list .list-item").first.click()
                page.once("dialog", lambda dialog: dialog.accept())
                with page.expect_request("**/resources"):
                    page.locator("#detail").get_by_role(
                        "button", name="Delete Resource", exact=True
                    ).click()
                page.get_by_role("button", name="Add Resource", exact=True).click()
                draft = page.get_by_label("Title (optional)", exact=True)
                draft.fill("unsaved-owner-input")
                with page.expect_response("**/resources") as refreshed:
                    pending.pop().fulfill(
                        status=200, content_type="application/json", body='{"items":[]}'
                    )
                refreshed.value.finished()
                page.evaluate("() => new Promise(resolve => setTimeout(resolve, 0))")
                assert draft.input_value() == "unsaved-owner-input"
                assert (
                    page.get_by_role("heading", name="Durable operation", exact=True).count() == 0
                )
            finally:
                context.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_memory_source_messages_and_profile_create_flow(tmp_path):
    (tmp_path / "ui").symlink_to(WEB, target_is_directory=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(tmp_path)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    profile_missing = False
    profile_failed = False
    profile_blocked = False
    profile_indexing = False
    profile_overrides = {}
    policy_overrides = {}
    calls = []
    resource = None
    resource_version = 0
    pause_action = False
    paused_actions = []
    pause_resource_list = False
    paused_resource_lists = []
    memory_text = (
        "The user prefers concise replies with a clear first sentence, "
        "specific next steps, and enough context to make an informed decision. "
        "For technical questions, include the relevant command or file, mention any open decision, "
        "and finish with one concrete action the reader can take."
    )

    def respond(route):
        nonlocal \
            profile_missing, \
            profile_failed, \
            profile_blocked, \
            profile_indexing, \
            resource, \
            resource_version
        path = route.request.url
        calls.append((route.request.method, path, route.request.post_data))
        memory_id = None
        if "/memories/" in path and route.request.method == "GET":
            path, memory_id = path.split("/memories/", 1)
            memory_id = memory_id.split("?", 1)[0]
            path += "/memories"
        if path.endswith("/recall"):
            request = RecallRequest.model_validate_json(route.request.post_data)
            assert request.user_id == "alice"
            assert request.query == "brief replies"
            data = {
                "items": [],
                "context": "Please keep replies brief.",
                "context_tokens": 7,
                "diagnostics": {"generative_calls": 0},
            }
        elif urlparse(path).path.endswith("/memories"):
            data = {
                "items": [
                    {
                        "memory_id": "fact-1",
                        "kind": "fact",
                        "origin": "chat",
                        "text": memory_text,
                        "supports": [],
                        "citations": [
                            {"source_id": "chat-1", "source_version": 1, "passage_id": "p1"}
                        ],
                    },
                    {
                        "insight_id": "insight-1",
                        "insight_revision": 1,
                        "kind": "insight",
                        "subtype": "preferences",
                        "origin": "memory",
                        "text": "The user prefers brief replies.",
                        "supports": [],
                        "citations": [],
                    },
                ],
                "next_after": None,
            }
            memory_type = parse_qs(urlparse(path).query).get("memory_type")
            if memory_type:
                kind = "insight" if memory_type == ["insight"] else "fact"
                data["items"] = [item for item in data["items"] if item["kind"] == kind]
        elif "/resources" in path:
            if route.request.method in {"POST", "PUT"}:
                if route.request.method == "PUT":
                    assert route.request.headers["if-match"] == str(resource_version)
                resource = json.loads(route.request.post_data)
                resource_version += 1
                data = {"revision": resource_version, "operation_id": "resource-op"}
            elif path.endswith("/original"):
                data = resource
            elif path.endswith("/resources"):
                data = {
                    "items": [
                        {
                            "resource_id": "res_internal",
                            "title": "report",
                            "media_type": "text/html",
                            "active_version": resource_version,
                        }
                    ]
                    if resource
                    else [],
                    "next_after": None,
                }
                if pause_resource_list:
                    paused_resource_lists.append((route, data))
                    return
            else:
                data = {
                    "resource_id": "res_internal",
                    "title": "report",
                    "media_type": "text/html",
                    "active_version": resource_version,
                    "abstract_status": "ready",
                    "abstract": resource["text"],
                }
        elif path.endswith("/evidence/chat-1"):
            data = {
                "original": {
                    "messages": [{"role": "user", "content": "Please keep replies brief."}]
                }
            }
            if pause_action:
                paused_actions.append((route, data))
                return
        elif path.endswith("/profiles/user/policy"):
            if route.request.method == "PATCH":
                for key, value in route.request.post_data_json.items():
                    if value is None:
                        policy_overrides.pop(key, None)
                    else:
                        policy_overrides[key] = value
            parent = {
                "mode": "incremental",
                "evidence_packing": "standard",
                "refresh_after_consolidation": True,
                "min_refresh_interval_seconds": 86400,
                "refresh_cron": None,
                "full_refresh_cron": None,
            }
            if profile_overrides.get("instruction"):
                parent.pop("evidence_packing")
            data = {
                "baseline": parent,
                "policy": parent | policy_overrides,
                "overrides": policy_overrides,
            }
        elif "/profile/refresh" in path:
            if profile_indexing:
                route.fulfill(
                    status=409,
                    content_type="application/json",
                    body=json.dumps({"detail": {"code": "ProfileInputsNotReady"}}),
                )
                return
            if route.request.post_data_json.get("reset_instruction"):
                profile_overrides["instruction"] = None
            data = {"status": "accepted", "operation_id": "create-op"}
        elif path.endswith("/profiles"):
            data = {"items": [{"profile_id": "user", "instruction": None}]}
        elif path.endswith("/profile") or "/profile?" in path:
            data = {
                "default_prompt": PROFILE_SYSTEM,
                "instruction": None,
                "profile_revision": None if profile_missing else 3,
                "updated_at": None if profile_missing else "2026-09-29T12:30:00+00:00",
                "freshness": "partial"
                if profile_failed
                else "dirty"
                if profile_blocked
                else "missing"
                if profile_missing
                else "current",
                "tokens": 0,
                "pending_inputs": 1
                if profile_failed or profile_blocked
                else 6
                if profile_missing
                else 0,
                "failed_inputs": 1 if profile_failed else 0,
                "blocked_inputs": 1 if profile_blocked else 0,
                "content": None
                if profile_missing
                else "## Main content\n\nThe user is an **engineer**. Keep personal data local [1]."
                "\n\n## References\n\n1. Conversation chat-1",
                "references": []
                if profile_missing
                else [
                    {
                        "kind": "fact",
                        "support_id": "fact-1",
                        "source_id": "chat-1",
                        "passage_id": "p1",
                        "event_time": "2026-09-29T12:30:00+00:00",
                    },
                    {"kind": "profile_data", "profile_data_id": "basic"},
                ],
            }
            data.update(profile_overrides)
        else:
            raise AssertionError(f"Unexpected request: {path}")
        if memory_id:
            data = next(
                item
                for item in data["items"]
                if item.get("memory_id", item.get("insight_id")) == memory_id
            )
        route.fulfill(status=200, content_type="application/json", body=json.dumps(data))

    try:
        with playwright.sync_playwright() as api, api.chromium.launch(headless=True) as browser:
            context = browser.new_context(locale="en-US")
            page = context.new_page()
            page.route("**/v1/**", respond)
            stub_operator_discovery(page)
            try:
                page.goto(f"http://127.0.0.1:{server.server_port}/ui/")
                page.clock.set_fixed_time("2026-10-15T12:30:00Z")
                header = page.locator(".site-header")
                assert header.bounding_box()["height"] <= 72
                repository = header.get_by_role("link", name="GitHub", exact=False)
                assert repository.get_attribute("href") == (
                    "https://github.com/rocke2020/open-agent-memory"
                )
                assert repository.locator("svg").count() == 1
                page.locator("#user").fill("alice")
                page.locator("#connect-form button").click()
                navigation = page.get_by_role("navigation", name="Inspector views")
                navigation.wait_for()
                assert (
                    navigation.bounding_box()["x"]
                    < page.locator("#workspace-grid").bounding_box()["x"]
                )
                assert navigation.bounding_box()["width"] <= 190
                assert header.bounding_box()["height"] <= 72
                assert header.locator("#scope-label").inner_text() == "alice"
                assert header.locator("#collection-updated").is_hidden()
                assert (
                    navigation.get_by_role("button", name="Profile Data", exact=True).count() == 0
                )
                assert page.get_by_role("button", name="Create export", exact=True).count() == 0
                detail = page.locator("#detail")
                sources = page.get_by_role("region", name="Source messages", exact=True)
                page.locator("#item-list .list-item").first.click()
                sources.get_by_text("Please keep replies brief.").wait_for()
                assert detail.get_by_text(memory_text, exact=True).is_visible()
                assert detail.get_by_role("heading", name="fact-1", exact=True).is_visible()
                assert detail.get_by_role("region", name="Entities in this memory").count() == 0
                row = page.locator("#item-list .list-item").first
                assert row.inner_text() == memory_text
                assert row.locator(".item-title").evaluate("""title => {
                    const style = getComputedStyle(title);
                    return style.webkitLineClamp === "2" && title.scrollHeight > title.clientHeight;
                }""")
                assert page.locator("#item-list .list-item").count() == 1
                assert detail.get_by_text("Please keep replies brief.").count() == 0
                assert sources.bounding_box()["y"] > detail.bounding_box()["y"]
                # The compact controls must keep short headings and actions readable.
                assert page.locator("#list-title").bounding_box()["height"] < 45
                assert page.locator("#refresh-list").bounding_box()["height"] < 55
                assert page.locator("#search-form button").bounding_box()["height"] < 55
                page.set_viewport_size({"width": 390, "height": 844})
                assert sources.bounding_box()["y"] > detail.bounding_box()["y"]
                assert header.bounding_box()["height"] <= 112
                assert navigation.bounding_box()["width"] >= 300
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.set_viewport_size({"width": 1440, "height": 1000})
                assert len([call for call in calls if "/evidence/chat-1" in call[1]]) == 1
                pause_action = True
                pending_path = "**/evidence/chat-1"
                with page.expect_request(pending_path):
                    page.get_by_role(
                        "button",
                        name="Inspect source",
                        exact=True,
                    ).click()
                page.locator('[data-collection="insights"]').click()
                page.locator("#item-list .list-item").first.click()
                detail.get_by_text("Subtype", exact=True).wait_for()
                paused_route, payload = paused_actions[0]
                with page.expect_response(pending_path) as pending_response:
                    paused_route.fulfill(
                        status=200, content_type="application/json", body=json.dumps(payload)
                    )
                pending_response.value.finished()
                page.evaluate("() => new Promise(requestAnimationFrame)")
                assert detail.get_by_role("heading", name="insight-1", exact=True).is_visible()
                assert page.locator("#item-list .list-item").count() == 1
                pause_action = False
                assert detail.get_by_text("Subtype", exact=True).is_visible()
                assert detail.get_by_text("preferences", exact=True).is_visible()
                sources.get_by_text("No source messages available.", exact=True).wait_for()
                assert sources.get_by_text("Please keep replies brief.").count() == 0

                page.locator('[data-view="memories"]').click()
                page.locator("#query").fill("brief replies")
                page.locator("#search-form button").click()
                detail.get_by_text("Last search context", exact=True).wait_for()
                assert sources.is_hidden()
                assert "Please keep replies brief." in detail.locator("pre").inner_text()
                assert not any(
                    "/profile" in call[1] and "max_tokens=0" not in call[1] for call in calls
                )
                assert "include_profile" not in json.loads(calls[-1][2])

                pause_resource_list = True
                page.clock.set_fixed_time("2026-10-15T12:31:00Z")
                page.locator('[data-view="resources"]').click()
                page.get_by_role("button", name="Add Resource", exact=True).click()
                assert page.get_by_label("Resource type", exact=True).count() == 0
                assert page.get_by_label("Date of birth", exact=True).count() == 0
                page.get_by_label("Title (optional)", exact=True).fill("report")
                page.get_by_role("combobox", name="Input", exact=True).select_option("text")
                page.get_by_label("Original text", exact=True).fill("The first report.")
                pending_list, empty_list = paused_resource_lists.pop()
                pause_resource_list = False
                with page.expect_response("**/resources"):
                    pending_list.fulfill(
                        status=200, content_type="application/json", body=json.dumps(empty_list)
                    )
                assert page.locator(".resource-form").is_visible()
                page.locator("#language").select_option("zh-CN")
                assert page.locator(".resource-form label input").first.input_value() == "report"
                assert page.locator(".resource-form textarea").input_value() == "The first report."
                page.locator("#language").select_option("en")
                page.get_by_role("button", name="Create Resource", exact=True).click()
                page.locator("#item-list").get_by_role(
                    "button", name="report", exact=False
                ).wait_for()
                page.wait_for_load_state("networkidle")
                assert detail.get_by_role(
                    "heading", name="Durable operation", exact=True
                ).is_visible()
                page.locator("#item-list").get_by_role("button", name="report", exact=False).click()
                detail.get_by_text("The first report.", exact=True).wait_for()
                detail.get_by_role("button", name="Revise", exact=True).click()
                page.get_by_label("Original text", exact=True).fill("The revised report.")
                page.get_by_role("button", name="Create immutable revision", exact=True).click()
                page.locator("#item-list").get_by_role("button", name="report", exact=False).click()
                detail.get_by_text("The revised report.", exact=True).wait_for()
                writes = [
                    call for call in calls if call[0] in {"POST", "PUT"} and "/resources" in call[1]
                ]
                assert [call[0] for call in writes] == ["POST", "PUT"]
                assert json.loads(writes[-1][2]) == {
                    "input_type": "document",
                    "user_id": "alice",
                    "update_mode": "replace",
                    "text": "The revised report.",
                }

                page.locator('[data-view="profiles"]').click()
                detail.locator(".profile-content").wait_for()
                assert page.locator("#profile-budget").count() == 0
                assert page.locator("#profile-form input[type=checkbox]").count() == 0
                page.locator("#saved-profile-list").get_by_role(
                    "button", name="Default Profile Built-in", exact=True
                ).wait_for()
                customization = page.locator("#profile-customization")
                assert not customization.evaluate("element => element.open")
                assert page.locator("#profile-instruction").is_hidden()
                assert page.get_by_role("button", name="Refresh profile", exact=True).is_visible()
                refresh_mode = page.get_by_role("combobox", name="Profile refresh mode", exact=True)
                assert refresh_mode.input_value() == "incremental"
                assert refresh_mode.locator("option").evaluate_all(
                    "options => options.map(option => option.value)"
                ) == ["incremental", "full"]
                customization.get_by_text("Customize profile", exact=True).click()
                prompt_details = page.locator("#profile-prompt-details")
                prompt = page.locator("#profile-default-prompt")
                instruction_status = page.locator("#profile-instruction-status")
                assert "no saved custom instruction" in instruction_status.inner_text()
                assert page.get_by_role("button", name="Use default instructions").is_hidden()
                assert not prompt_details.evaluate("element => element.open")
                assert prompt.is_hidden()
                prompt_details.get_by_text("Default profile prompt", exact=True).click()
                assert prompt.is_visible()
                assert prompt.inner_text() == PROFILE_SYSTEM
                assert prompt.locator("textarea, input").count() == 0
                prompt_details.get_by_text("Default profile prompt", exact=True).click()
                assert detail.locator(".profile-content strong").count() == 1
                assert detail.locator(".profile-content strong").inner_text() == "engineer"
                detail.get_by_text(
                    "The user is an engineer. Keep personal data local [1].", exact=True
                ).wait_for()
                assert detail.get_by_text("L3 User Profile", exact=True).count() == 0
                assert detail.locator(".profile-content h4").all_inner_texts() == ["Main content"]
                assert "Conversation chat-1" not in detail.locator(".profile-content").inner_text()
                top_level = detail.evaluate(
                    "root => [...root.children].map(el => el.textContent.trim())"
                )
                summary = detail.get_by_label("User Profile status", exact=True)
                assert summary.get_by_text("Up to date", exact=True).is_visible()
                updated = page.locator(".site-header #collection-updated time")
                assert updated.get_attribute("datetime") == "2026-09-29T12:30:00+00:00"
                assert "Profile updated" in updated.inner_text()
                assert "2026" in updated.get_attribute("title")
                assert top_level[0].startswith("Up to date")
                assert detail.get_by_text("Freshness", exact=True).count() == 0
                assert detail.get_by_text("Revision", exact=True).count() == 0
                assert detail.get_by_text("Pending inputs", exact=True).count() == 0
                assert top_level[-1].startswith("Reference details")
                assert not detail.locator("details").evaluate("element => element.open")
                assert detail.get_by_text("References", exact=True).count() == 0
                reference = detail.get_by_text("[1] Conversation on 2026-09-29", exact=True)
                assert not reference.is_visible()
                detail.locator("details summary").click()
                assert reference.is_visible()
                assert detail.get_by_text("Support · fact", exact=True).count() == 0
                assert detail.get_by_text("Conversation", exact=True).is_visible()
                assert detail.get_by_text("[2] Provided profile details", exact=True).is_visible()
                assert detail.get_by_text("basic", exact=True).is_visible()
                assert detail.get_by_role("button", name="Inspect Profile Data").count() == 0
                assert not any("/profile-data" in call[1] for call in calls)
                assert any(path.endswith("/profile") for _, path, _ in calls)

                page.locator("#profile-instruction").fill("Return JSON.")
                customization.get_by_text("Customize profile", exact=True).click()
                page.locator("#refresh-profile").click()
                page.locator("#status").get_by_text(
                    "creation/refresh pending", exact=False
                ).wait_for()
                assert json.loads(calls[-1][2]) == {"mode": "incremental"}
                page.locator('[data-view="profiles"]').click()
                detail.locator(".profile-content").wait_for()
                customization.get_by_text("Customize profile", exact=True).click()
                assert page.locator("#profile-instruction").input_value() == "Return JSON."
                packing = page.locator("#profile-evidence-packing")
                assert refresh_mode.input_value() == "incremental"
                assert packing.is_visible() and packing.input_value() == ""
                packing.select_option("standard")
                with page.expect_response("**/profile/refresh") as submitted:
                    page.locator("#refresh-profile").click()
                assert submitted.value.request.post_data_json == {
                    "mode": "incremental",
                    "evidence_packing": "standard",
                }
                playwright.expect(packing).to_have_value("")
                page.locator("#profile-policy-settings summary").click()
                fields = page.locator("#profile-policy-fields")
                fields.get_by_label("Refresh mode", exact=True).select_option("full")
                saved = fields.get_by_label("Evidence packing", exact=True)
                assert saved.input_value() == "standard" and packing.is_visible()
                saved.select_option("compact")
                save = page.locator("#save-profile-policy")
                with page.expect_response("**/profiles/user/policy"):
                    save.click()
                assert json.loads(calls[-1][2]) == {"mode": "full", "evidence_packing": "compact"}
                with page.expect_response("**/profiles/user/policy"):
                    page.locator("#load-profile-policy").click()
                playwright.expect(saved).to_have_value("compact")
                fields.get_by_role("button", name="Reset Evidence packing").click()
                with page.expect_response("**/profiles/user/policy"):
                    save.click()
                assert json.loads(calls[-1][2]) == {"evidence_packing": None}
                playwright.expect(saved).to_have_value("standard")
                page.locator("#profile-policy-settings summary").click()
                refresh_mode.select_option("full")
                assert packing.is_visible()
                assert packing.locator("option").evaluate_all(
                    "options => options.map(option => option.value)"
                ) == ["", "standard", "compact"]
                assert packing.input_value() == ""
                with page.expect_response("**/profile/refresh"):
                    page.locator("#refresh-profile").click()
                assert json.loads(calls[-1][2]) == {"mode": "full"}
                packing.select_option("compact")
                page.locator("#refresh-profile").click()
                page.locator("#status").get_by_text(
                    "creation/refresh pending", exact=False
                ).wait_for()
                assert json.loads(calls[-1][2]) == {"mode": "full", "evidence_packing": "compact"}
                playwright.expect(packing).to_have_value("")
                profile_overrides["packing"] = {
                    "requested": "compact",
                    "applied": "standard",
                    "grouped_facts": 0,
                    "memory_tokens": 370,
                    "input_tokens": 910,
                    "fallback_reason": "no_overlap",
                }
                page.locator('[data-view="profiles"]').click()
                detail.locator(".profile-content").wait_for()
                detail.get_by_text("Generation details", exact=True).click()
                assert "Compact → Standard" in detail.inner_text()
                assert "910" in detail.inner_text() and "370" in detail.inner_text()
                profile_overrides.clear()
                refresh_mode.select_option("full")
                page.get_by_role("button", name="Apply and refresh", exact=True).click()
                page.locator("#status").get_by_text(
                    "creation/refresh pending", exact=False
                ).wait_for()
                assert json.loads(calls[-1][2]) == {"instruction": "Return JSON.", "mode": "full"}
                assert packing.is_hidden()
                page.locator("#profile-policy-settings summary").click()
                assert saved.is_hidden()
                page.locator("#profile-policy-settings summary").click()
                refresh_mode.select_option("incremental")
                page.locator("#refresh-profile").click()
                page.locator("#status").get_by_text(
                    "creation/refresh pending", exact=False
                ).wait_for()
                assert json.loads(calls[-1][2]) == {"mode": "incremental"}
                customization.get_by_text("Customize profile", exact=True).click()

                profile_overrides.update(freshness="uncovered", uncovered_inputs=115)
                page.locator('[data-view="profiles"]').click()
                generation_details = detail.locator("details").filter(
                    has=page.get_by_text("Generation details", exact=True)
                )
                generation_details.wait_for()
                assert detail.locator(".profile-content").is_visible()
                assert "115" not in detail.inner_text()
                assert "document may miss details" not in detail.inner_text().lower()
                assert not generation_details.evaluate("element => element.open")
                generation_details.locator("summary").click()
                assert generation_details.get_by_text("115", exact=True).is_visible()
                assert generation_details.get_by_text(
                    "Insights outside this summary", exact=True
                ).is_visible()
                profile_overrides.clear()

                profile_missing = True
                page.locator('[data-view="profiles"]').click()
                detail.get_by_text("No generated User Profile yet", exact=False).wait_for()
                assert prompt.text_content() == PROFILE_SYSTEM
                assert "no saved custom instruction" in instruction_status.text_content()
                assert summary.get_by_text("Not created", exact=True).is_visible()
                assert page.locator("#collection-updated").is_hidden()
                assert detail.get_by_text("Last refreshed", exact=True).count() == 0
                assert detail.get_by_text("partial User Profile", exact=False).count() == 0
                page.locator("#refresh-profile").click()
                page.locator("#status").get_by_text(
                    "creation/refresh pending", exact=False
                ).wait_for()
                assert "Create profile" in page.locator("#refresh-profile").inner_text()
                assert json.loads(calls[-1][2]) == {"mode": "incremental"}

                profile_indexing = True
                page.locator("#refresh-profile").click()
                page.locator("#status").get_by_text(
                    "User Profile inputs are not ready", exact=False
                ).wait_for()
                profile_indexing = False

                profile_missing = False
                profile_failed = True
                page.locator('[data-view="profiles"]').click()
                generation_details = detail.locator("details").filter(
                    has=page.get_by_text("Generation details", exact=True)
                )
                generation_details.wait_for()
                assert not generation_details.evaluate("element => element.open")
                assert "Failed Insight inputs" not in detail.inner_text()
                assert "1 Insight input failed" not in detail.inner_text()
                assert detail.locator(".profile-content").is_visible()
                assert page.locator("#refresh-profile").is_enabled()
                assert "Refresh profile" in page.locator("#refresh-profile").inner_text()
                assert summary.get_by_text("Up to date", exact=True).is_visible()
                assert summary.get_by_text("Some inputs unavailable", exact=True).count() == 0
                generation_details.locator("summary").click()
                assert generation_details.get_by_text(
                    "Failed Insight inputs", exact=True
                ).is_visible()
                assert generation_details.get_by_text(
                    "1 Insight input failed", exact=False
                ).is_visible()
                assert (
                    generation_details.get_by_text(
                        "Insights outside this summary", exact=True
                    ).count()
                    == 0
                )
                assert detail.get_by_text("partial", exact=True).count() == 0

                profile_failed = False
                profile_blocked = True
                page.locator('[data-view="profiles"]').click()
                detail.get_by_text("Failed initial processing", exact=True).wait_for()
                assert summary.get_by_text("Out of date", exact=True).is_visible()
                assert detail.get_by_text("partial", exact=True).count() == 0

                profile_blocked = False
                profile_overrides.update(
                    profile_revision=4,
                    content=None,
                    updated_at=None,
                    freshness="missing",
                    pending_inputs=1,
                    failed_inputs=1,
                    references=[],
                    omitted=[],
                )
                page.locator('[data-view="profiles"]').click()
                detail.get_by_text(
                    "This stored revision has no User Profile document", exact=False
                ).wait_for()
                assert summary.get_by_text("Needs rebuild", exact=True).is_visible()
                assert (
                    page.locator("#collection-updated")
                    .get_by_text("Profile update time not recorded", exact=True)
                    .is_visible()
                )
                assert page.locator("#collection-updated time").count() == 0
                assert detail.get_by_text("Last refreshed", exact=True).count() == 0
                assert (
                    detail.get_by_text(
                        "This User Profile uses only ready information", exact=False
                    ).count()
                    == 0
                )
                assert "no User Profile document" in page.locator("#status").inner_text()
                assert not detail.get_by_text("1 Insight input failed", exact=False).is_visible()

                profile_overrides.update(
                    updated_at="2026-09-29T12:30:00+00:00",
                    freshness="current",
                    failed_inputs=0,
                    pending_inputs=0,
                    omitted=[{"reason": "budget"}],
                )
                page.locator('[data-view="profiles"]').click()
                detail.get_by_text(
                    "User Profile exceeds the server's display limit", exact=False
                ).wait_for()
                assert "server's display limit" in page.locator("#status").inner_text()
                assert detail.get_by_text("Refresh it to rebuild", exact=False).count() == 0
                assert summary.get_by_text("Up to date", exact=True).is_visible()
                assert page.locator("#collection-updated time").is_visible()

                profile_overrides.update(freshness="stale", omitted=[])
                page.locator('[data-view="profiles"]').click()
                detail.get_by_text("stored User Profile is unavailable", exact=False).wait_for()
                assert summary.get_by_text("Out of date", exact=True).is_visible()

                profile_overrides.update(
                    content='{"occupation":"Engineer","note":"<script>alert(1)</script>"}',
                    instruction="Return JSON.",
                    freshness="current",
                )
                page.locator('[data-view="profiles"]').click()
                detail.locator("pre.source-text").wait_for()
                customization.get_by_text("Customize profile", exact=True).click()
                assert "Saved custom instruction active" in instruction_status.inner_text()
                refresh_mode.select_option("full")
                assert packing.is_hidden()
                refresh_mode.select_option("incremental")
                assert "supplements the default prompt" in instruction_status.inner_text()
                assert prompt.text_content() == PROFILE_SYSTEM
                rendered = detail.locator("pre").inner_text()
                assert json.loads(rendered)["occupation"] == "Engineer"
                assert detail.locator("script").count() == 0
                assert page.locator("#status").inner_text() == "User Profile loaded."
                page.locator("#profile-policy-settings summary").click()
                interval = fields.get_by_label("Minimum refresh interval (seconds)", exact=True)
                interval.fill("43200")
                page.locator("#profile-policy-settings summary").click()
                page.get_by_role("button", name="Use default instructions", exact=True).click()
                page.locator("#status").get_by_text(
                    "creation/refresh pending", exact=False
                ).wait_for()
                assert json.loads(calls[-1][2]) == {
                    "reset_instruction": True,
                    "mode": "incremental",
                }
                assert page.locator("#profile-instruction").input_value() == ""
                page.locator("#profile-policy-settings summary").click()
                playwright.expect(interval).to_have_value("43200")
                assert saved.is_hidden()
                fields.get_by_role("button", name="Reset Minimum refresh interval").click()
                playwright.expect(saved).to_be_visible(timeout=1500)
                playwright.expect(interval).to_have_value("86400")
                playwright.expect(save).to_be_disabled()
                interval.fill("43200")
                with page.expect_response("**/profiles/user/policy"):
                    save.click()
                playwright.expect(saved).to_have_value("standard")
                page.locator("#profile-policy-settings summary").click()
                page.set_viewport_size({"width": 390, "height": 844})
                page.locator('[data-view="profiles"]').click()
                detail.locator("pre.source-text").wait_for()
                assert detail.bounding_box()["y"] < 844
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.set_viewport_size({"width": 320, "height": 844})
                profile_heading = page.locator(".detail-panel .panel-heading")
                refresh_bounds = page.locator("#refresh-profile").bounding_box()
                heading_bounds = profile_heading.bounding_box()
                assert refresh_bounds["x"] + refresh_bounds["width"] <= (
                    heading_bounds["x"] + heading_bounds["width"] + 1
                )
                page.set_viewport_size({"width": 390, "height": 844})
                page.get_by_role("button", name="Sign out", exact=True).click()
                assert page.locator("#account").is_hidden()
                assert page.locator("#scope-label").text_content() == ""
                assert prompt.text_content() == ""
                assert page.locator("#profile-instruction-status").text_content() == ""
                assert not customization.evaluate("element => element.open")
                page.locator("#language").select_option("zh-CN")
                page.reload()
                assert page.locator("html").get_attribute("lang") == "zh-CN"
                assert page.locator("#language").input_value() == "zh-CN"
                page.locator("#language").select_option("en")
                page.reload()
                assert page.locator("html").get_attribute("lang") == "en"
                assert page.locator("#language").input_value() == "en"
            finally:
                context.close()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize("target_kind", ["memory", "insight"])
@pytest.mark.parametrize("navigate_while_removing", [False, True])
def test_unit_removal_preserves_sources_and_invalidates_pending_reads(
    tmp_path, target_kind, navigate_while_removing
):
    (tmp_path / "ui").symlink_to(WEB, target_is_directory=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(tmp_path)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    calls = []
    memory_present = True
    insight_present = True
    paused_reads = []
    paused_deletes = []
    pause_reads = False
    memory = {
        "unit_id": "search-fact-42",
        "memory_id": "mem-42",
        "kind": "fact",
        "origin": "chat",
        "text": "Prefers concise replies.",
        "supports": [],
        "affected_insight_ids": ["insight-7"],
        "citations": [{"source_id": "chat-1", "source_version": 1, "passage_id": "p1"}],
    }
    insight = {
        "unit_id": "search-insight-7-revision-4",
        "insight_id": "insight-7",
        "insight_revision": 4,
        "kind": "insight",
        "subtype": "preferences",
        "origin": "memory",
        "text": "The user prefers brief replies.",
        "supports": [{"memory_id": "mem-42", "support_revision": 3}],
        "affected_insight_ids": [],
        "citations": [],
    }

    def fulfill(route, data):
        route.fulfill(
            status=202 if route.request.method == "DELETE" else 200,
            content_type="application/json",
            body=json.dumps(data),
        )

    def respond(route):
        nonlocal memory_present, insight_present
        path = route.request.url
        calls.append((route.request.method, path, route.request.post_data))
        if urlparse(path).path.endswith("/memories"):
            memory_type = parse_qs(urlparse(path).query).get("memory_type")
            data = {
                "items": ([memory] if memory_present and memory_type != ["insight"] else [])
                + ([insight] if insight_present and memory_type != ["basic"] else []),
                "next_after": None,
            }
            if pause_reads:
                paused_reads.append((route, data))
                return
        elif "/memories/" in path and route.request.method == "GET":
            data = insight if "/memories/insight-7?" in path else memory
        elif path.endswith("/recall"):
            paused_reads.append(
                (
                    route,
                    {
                        "items": [memory, insight],
                        "context": "Stale pre-removal context",
                        "context_tokens": 5,
                        "diagnostics": {},
                    },
                )
            )
            return
        elif path.endswith("/evidence/chat-1"):
            data = {
                "original": {
                    "messages": [{"role": "user", "content": "Please keep replies brief."}]
                }
            }
        elif path.endswith("/memories/mem-42") and route.request.method == "DELETE":
            memory_present = False
            insight_present = False
            data = {
                "target_kind": "memory",
                "memory_id": "mem-42",
                "status": "excluded",
                "operation_id": "remove-op",
                "policy_epoch": 8,
                "cleanup_status": "queued",
                "reused": False,
            }
        elif path.endswith("/insights/insight-7") and route.request.method == "DELETE":
            insight_present = False
            data = {
                "target_kind": "insight",
                "insight_id": "insight-7",
                "status": "excluded",
                "operation_id": "remove-insight-op",
                "policy_epoch": 9,
                "cleanup_status": "accepted",
                "reused": False,
            }
        elif path.endswith("/resources"):
            data = {"items": [], "next_after": None}
        elif path.endswith("/profile") or "/profile?" in path:
            data = {"profile_revision": None, "updated_at": None}
        else:
            raise AssertionError(f"Unexpected request: {path}")
        if navigate_while_removing and route.request.method == "DELETE":
            paused_deletes.append((route, data))
            return
        fulfill(route, data)

    try:
        with playwright.sync_playwright() as api, api.chromium.launch(headless=True) as browser:
            context = browser.new_context(locale="en-US")
            page = context.new_page()
            page.set_default_timeout(5000)
            page.add_init_script("""
                const originalFetch = window.fetch;
                window.completedReads = 0;
                window.fetch = async (...args) => {
                    const response = await originalFetch(...args);
                    const originalJson = response.json.bind(response);
                    response.json = async () => {
                        const result = await originalJson();
                        window.completedReads += 1;
                        return result;
                    };
                    return response;
                };
            """)
            page.route("**/v1/**", respond)
            stub_operator_discovery(page)
            try:
                page.goto(f"http://127.0.0.1:{server.server_port}/ui/")
                page.locator("#user").fill("alice")
                page.locator("#connect-form button").click()
                if target_kind == "insight":
                    page.locator('[data-collection="insights"]').click()
                page.locator("#item-list button").first.click()
                detail = page.locator("#detail")
                target_id = "mem-42" if target_kind == "memory" else "insight-7"
                action = "Remove Memory Unit" if target_kind == "memory" else "Remove Insight"
                operation_id = "remove-op" if target_kind == "memory" else "remove-insight-op"
                endpoint = "/memories/mem-42" if target_kind == "memory" else "/insights/insight-7"
                detail.get_by_role("heading", name=target_id, exact=True).wait_for()
                remove = detail.get_by_role("button", name=action, exact=True)
                assert (
                    remove.bounding_box()["y"] < detail.locator(".source-text").bounding_box()["y"]
                )
                assert detail.get_by_text("Canonical ID", exact=True).is_visible()
                if target_kind == "memory":
                    assert detail.get_by_text("insight-7", exact=True).is_visible()
                else:
                    assert detail.get_by_text("4", exact=True).is_visible()
                    assert detail.get_by_text("mem-42", exact=True).is_visible()
                    assert detail.get_by_text("3", exact=True).is_visible()

                page.once("dialog", lambda dialog: dialog.dismiss())
                remove.click()
                assert not any(method == "DELETE" for method, _, _ in calls)

                pause_reads = True
                with page.expect_request("**/memories?memory_type=*"):
                    page.locator("#refresh-list").click()
                if target_kind == "memory":
                    page.locator("#query").fill("brief replies")
                    with page.expect_request("**/recall"):
                        page.locator("#search-form button").click()
                else:
                    with page.expect_request("**/memories?memory_type=insight"):
                        page.locator("#refresh-list").click()
                page.wait_for_function("window.completedReads >= 2")
                assert len(paused_reads) == 2
                pause_reads = False
                page.once("dialog", lambda dialog: dialog.accept())
                with page.expect_request("**" + endpoint):
                    remove.click()
                if navigate_while_removing:
                    settings = []
                    page.route("**/retrieval-settings", lambda route: settings.append(route))
                    with page.expect_request("**/retrieval-settings"):
                        page.get_by_role("button", name="Retrieve", exact=True).click()
                    fulfill(*paused_deletes[0])
                detail.get_by_text(f'"operation_id": "{operation_id}"', exact=False).wait_for()
                if navigate_while_removing:
                    settings.pop().fulfill(json={"effective": {"default_recall_level": "normal"}})
                    playwright.expect(page.locator('#recall-level option[value=""]')).to_have_text(
                        "Normal · Use collection default"
                    )
                receipt = json.loads(detail.locator("pre").inner_text())
                assert receipt["target_kind"] == target_kind
                assert receipt[f"{target_kind}_id"] == target_id
                assert receipt["status"] == "excluded"
                assert receipt["policy_epoch"] == (8 if target_kind == "memory" else 9)
                assert receipt["reused"] is False
                for language, queued, accepted in [
                    ("ru", "в очереди", "принято"),
                    ("uk", "у черзі", "прийнято"),
                    ("cs", "ve frontě", "přijato"),
                ]:
                    page.locator("#language").select_option(language)
                    expected = queued if target_kind == "memory" else accepted
                    assert expected in page.locator("#status").inner_text()
                    assert json.loads(detail.locator("pre").inner_text()) == receipt
                page.locator("#language").select_option("en")
                deletes = [path for method, path, _ in calls if method == "DELETE"]
                assert len(deletes) == 1
                assert deletes[0].endswith(endpoint)
                assert not any(path.endswith("/retrieve") for _, path, _ in calls)

                completed = page.evaluate("window.completedReads")
                for route, data in paused_reads:
                    fulfill(route, data)
                page.wait_for_function(f"window.completedReads === {completed + 2}")
                page.evaluate("() => new Promise(requestAnimationFrame)")
                assert json.loads(detail.locator("pre").inner_text()) == receipt
                assert page.locator("#item-list button").count() == 0
                page.locator('[data-view="memories"]').click()
                page.locator('[data-collection="insights"]').click()
                page.get_by_text("No current insights are available.", exact=True).wait_for()
                if target_kind == "memory":
                    page.locator('[data-view="home"]').click()
                    page.get_by_text("No current memories are available.", exact=True).wait_for()
                if target_kind == "insight" and not navigate_while_removing:
                    page.locator('[data-view="memories"]').click()
                    page.locator("#item-list .list-item").first.click()
                    page.get_by_role("region", name="Source messages", exact=True).get_by_text(
                        "Please keep replies brief.", exact=True
                    ).wait_for()
            finally:
                context.close()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
