"""Browse the collection, switch its representation and drill into an overview item."""

from urllib.parse import parse_qs, urlparse

import pytest
from test_inspector_languages import inspector_browser as inspector_browser


@pytest.fixture
def collection(inspector_browser, request):
    causal_enabled = getattr(request, "param", False)
    browser, url = inspector_browser
    context = browser.new_context(locale="en-US", timezone_id="UTC")
    page = context.new_page()
    page.set_default_timeout(3500)
    fact = {
        "unit_id": "u1",
        "memory_id": "m1",
        "kind": "fact",
        "origin": "chat",
        "occurred_start": "2025-11-02T00:00:00Z",
        "mentioned_at": "2026-12-29T16:21:53Z",
        "source_created_at": "2026-12-29T16:22:00Z",
        "display_time": "2026-12-29T16:21:53Z",
        "created_at": "2026-12-30T02:03:29Z",
        "text": "Assistant: A red notebook",
        "locator": {"role": "assistant"},
        "citations": [{"source_id": "meeting", "passage_id": "p1"}],
        "entities": [
            {"entity_id": "notebook", "name": "Notebook"},
            {"entity_id": "records-room", "name": "Records room"},
            {"entity_id": "team", "name": "Stationery team"},
        ],
    }
    other = {
        **fact,
        "unit_id": "u2",
        "memory_id": "m2",
        "occurred_start": None,
        "mentioned_at": None,
        "source_created_at": "2026-12-28T16:00:00Z",
        "display_time": "2026-12-28T16:00:00Z",
        "text": "A blue folder",
        "locator": {"role": "user"},
        "citations": [],
        "entities": [],
    }
    experience = {**fact, "unit_id": "u4", "memory_id": "m4", "text": "Visited the archive"}
    by_category = {"fact": fact, "preference": other, "experience": experience}
    insight = {
        **fact,
        "unit_id": "u3",
        "memory_id": None,
        "insight_id": "i1",
        "kind": "insight",
        "occurred_start": None,
        "mentioned_at": None,
        "source_created_at": None,
        "display_time": fact["created_at"],
        "title": "Office supplies",
        "text": "Keeps paper records.",
    }

    def respond(route):
        request = urlparse(route.request.url)
        if request.path.endswith("/memories"):
            query = parse_qs(request.query)
            is_insight = query["memory_type"] == ["insight"]
            body = {
                "items": [insight] if is_insight else [fact, other],
                "total": 12 if is_insight else 80,
                "next_after": None,
            }
            if category := query.get("category"):
                body = {"items": [by_category[category[0]]], "total": 1, "next_after": None}
            if role := query.get("source_role"):
                matches = [item for item in body["items"] if [item["locator"].get("role")] == role]
                body = {"items": matches, "total": len(matches), "next_after": None}
        elif request.path.endswith("/memory-stats"):
            body = {
                "resource_count": 7,
                "memory_categories": {"fact": 50, "preference": 20, "experience": 10},
                "link_types": {"temporal": 4, "semantic": 3, "entity": 2, "causal": 1},
            }
        elif request.path.endswith("/memory-links"):
            assert route.request.post_data_json == {"unit_ids": ["u1", "u2"]}
            kinds = ["semantic", "entity", "temporal"] + (["causal"] if causal_enabled else [])
            body = {
                "edges": [{"source": "u1", "target": "u2", "kind": k} for k in kinds],
                "truncated": False,
            }
        elif "/memories/" in request.path:
            body = {"m1": fact, "m2": other, "i1": insight}[request.path.split("/")[-1]]
        elif "/evidence/" in request.path:
            body = {"original": {"messages": [{"role": "user", "content": "Meeting evidence"}]}}
        else:
            body = {"items": [], "next_after": None}
        route.fulfill(json=body)

    page.route("**/v1/**", respond)
    page.route(
        "**/v1/capabilities",
        lambda route: route.fulfill(
            json={
                "features": {},
                "limits": {"index": {"enable_causal_graph": causal_enabled}},
            }
        ),
    )
    try:
        page.goto(url)
        connect_collection(page)
        yield page
    finally:
        context.close()


def connect_collection(page):
    page.locator("#user").fill("alice")
    page.locator("#connect-form button").click()
    page.locator("#workspace").wait_for()


def test_collection_filters_across_layouts_and_opens_the_matching_record(collection):
    page = collection
    panel = page.locator(".detail-panel")
    field = page.get_by_label("Filter loaded items").bounding_box()
    action = page.get_by_role("button", name="Retrieve evidence", exact=True).bounding_box()
    assert field["width"] >= page.locator("#search-form").bounding_box()["width"] - 1
    assert field["height"] >= 52
    assert action["y"] >= field["y"] + field["height"]
    page.locator("#item-list .item-title").first.wait_for()
    assert page.locator("#item-list .item-title").first.inner_text() == "A red notebook"
    assert panel.is_hidden()
    page.get_by_label("Filter loaded items").fill("meeting")
    page.get_by_label("Filter loaded items").press("Enter")
    assert panel.is_hidden()
    assert page.locator("#item-list .item-title").all_text_contents() == ["A red notebook"]
    page.get_by_role("button", name="Timeline", exact=True).click()
    page.locator("#item-list time").first.wait_for()
    page.locator("#item-list .list-item").click()
    panel.get_by_text("A red notebook", exact=True).wait_for()
    panel.get_by_role("heading", name="Memory mostly from an assistant message").wait_for()
    page.get_by_text("Meeting evidence", exact=True).wait_for()
    page.get_by_role("button", name="Close details").click()
    assert panel.is_hidden()
    assert page.get_by_label("Filter loaded items").input_value() == "meeting"
    page.get_by_label("Filter loaded items").fill("absent")
    page.get_by_text("No matching items.", exact=True).wait_for()


@pytest.mark.parametrize("width", [390, 1920])
def test_inspector_views_keep_the_memories_left_alignment(collection, width):
    page = collection
    page.set_viewport_size({"width": width, "height": 900})
    navigation = page.get_by_role("navigation", name="Inspector views")
    content = page.locator(".workspace-body")
    page.locator("#item-list .item-title").first.wait_for()
    nav_left = navigation.bounding_box()["x"]
    content_left = content.bounding_box()["x"]
    assert 0 <= nav_left <= 8

    for tab in navigation.locator("button[data-view]").all():
        tab.click()
        assert tab.get_attribute("aria-pressed") == "true"
        assert navigation.bounding_box()["x"] == nav_left, tab.inner_text()
        assert content.bounding_box()["x"] == content_left, tab.inner_text()


def test_desktop_details_open_in_the_largest_right_pane_and_restore_the_list(collection):
    page = collection
    page.set_viewport_size({"width": 1440, "height": 900})
    records = [
        {"unit_id": f"extra-{i}", "memory_id": f"extra-{i}", "kind": "fact", "text": f"Note {i}"}
        for i in range(40)
    ]
    records.insert(
        32, {"unit_id": "u1", "memory_id": "m1", "kind": "fact", "text": "A red notebook"}
    )
    page.route(
        "**/memories?*",
        lambda route: route.fulfill(json={"items": records, "total": 41, "next_after": None}),
    )
    page.get_by_role("button", name="Refresh", exact=True).click()
    page.get_by_text("41 of 41 shown", exact=True).wait_for()
    row = page.get_by_role("button", name="A red notebook", exact=True)
    row.scroll_into_view_if_needed()
    items = page.locator("#item-list")
    controls = page.locator(".list-panel")
    navigation = page.get_by_role("navigation", name="Inspector views")
    header = page.locator(".site-header").bounding_box()
    assert abs(navigation.bounding_box()["y"] - header["y"] - header["height"]) <= 1
    initial_box = items.bounding_box()
    assert navigation.bounding_box()["x"] < controls.bounding_box()["x"] < initial_box["x"]
    assert abs(initial_box["y"] - controls.bounding_box()["y"]) <= 4
    scroll = items.evaluate("list => list.scrollTop")
    assert scroll > 0

    row.click()
    detail = page.get_by_role("region", name="Details", exact=True)
    detail.locator("#detail").get_by_text("meeting", exact=True).wait_for()
    reader = detail.bounding_box()
    results = items.bounding_box()
    assert reader["x"] >= results["x"] + results["width"]
    assert abs(reader["y"] - initial_box["y"]) <= 4
    assert reader["width"] > max(results["width"], controls.bounding_box()["width"])
    assert reader["height"] > 700
    assert page.locator('[data-collection="insights"]').evaluate("""tab => {
        const label = document.createRange();
        label.selectNodeContents(tab);
        return label.getClientRects().length === 1;
    }""")
    detail.get_by_role("button", name="Close details").click()
    assert controls.is_visible()
    assert detail.is_hidden()
    assert items.bounding_box() == initial_box
    assert items.evaluate("list => list.scrollTop") == scroll
    assert row.evaluate("button => button === document.activeElement")


@pytest.mark.parametrize("width", [390, 1024])
def test_narrow_detail_uses_workspace_width_and_returns_to_the_selected_memory(collection, width):
    page = collection
    page.set_viewport_size({"width": width, "height": 844})
    row = page.get_by_role("button", name="A red notebook", exact=True)
    row.click()
    detail = page.get_by_role("region", name="Details", exact=True)
    detail.get_by_text("Meeting evidence", exact=True).wait_for()
    assert page.locator("#memory-results").is_hidden()
    assert detail.bounding_box()["width"] == page.locator(".workspace-body").bounding_box()["width"]
    page.keyboard.press("Escape")
    assert detail.is_hidden()
    assert row.evaluate("button => button === document.activeElement")


@pytest.mark.parametrize("layout", ["Constellation", "Source map"])
def test_closing_a_memory_returns_keyboard_focus_to_its_graph_node(collection, layout):
    page = collection
    page.get_by_role("button", name=layout, exact=True).click()
    node = page.locator('#item-list svg [role="button"]').first
    node.press("Enter")
    page.locator("#detail .source-text").first.wait_for()
    page.keyboard.press("Escape")
    assert node.evaluate("node => node === document.activeElement")

    node.press("Enter")
    page.get_by_label("Filter loaded items").fill("red notebook")
    node.wait_for()
    page.get_by_role("button", name="Close details").click()
    assert node.evaluate("node => node === document.activeElement")


def test_inspect_source_opens_at_the_start_of_the_original(collection):
    page = collection
    page.route(
        "**/evidence/meeting",
        lambda route: route.fulfill(
            json={
                "original": {"messages": [{"role": "user", "content": "Meeting notes\n" * 150}]},
                "passages": [{"text": "A retained passage. " * 500, "locator": {}}],
            }
        ),
    )
    page.get_by_role("button", name="A red notebook", exact=True).click()
    panel = page.get_by_role("region", name="Details", exact=True)
    button = panel.get_by_role("button", name="Inspect source", exact=True)
    button.scroll_into_view_if_needed()
    assert panel.evaluate("p => p.scrollTop") > 0
    button.click()
    panel.get_by_text("Source Evidence", exact=True).wait_for()
    assert panel.evaluate("p => p.scrollTop") == 0


def test_message_role_filter_composes_with_category_and_restores_on_back(collection):
    page = collection
    roles = page.get_by_label("Message role", exact=True)
    roles.select_option("assistant")
    page.get_by_text("1 of 1 shown", exact=True).wait_for()
    assert page.locator("#item-list .item-title").all_text_contents() == ["A red notebook"]
    page.get_by_role("button", name="Preferences", exact=True).click()
    assert parse_qs(urlparse(page.url).query)["source_role"] == ["assistant"]
    page.get_by_text("0 of 0 shown", exact=True).wait_for()
    roles.select_option("user")
    assert parse_qs(urlparse(page.url).query)["category"] == ["preference"]
    page.get_by_role("button", name="A blue folder", exact=True).click()
    detail = page.locator("#detail")
    detail.get_by_role("heading", name="Memory mostly from a user message").wait_for()
    page.go_back()
    assert roles.input_value() == "assistant"
    page.get_by_text("0 of 0 shown", exact=True).wait_for()


@pytest.mark.parametrize("width", [390, 1440])
def test_memory_layout_choices_follow_message_role(collection, width):
    page = collection
    page.set_viewport_size({"width": width, "height": 900})
    role_filter = page.get_by_label("Message role", exact=True)
    role_filter.wait_for()
    role = role_filter.bounding_box()
    layout = page.locator("#memory-layouts").bounding_box()
    filters = page.get_by_label("Filter loaded items", exact=True).bounding_box()
    assert role["y"] + role["height"] <= layout["y"]
    assert layout["y"] + layout["height"] <= filters["y"]
    assert layout["x"] + layout["width"] <= width


def test_memory_table_separates_event_mention_and_index_dates(collection):
    page = collection
    page.set_viewport_size({"width": 1720, "height": 900})
    table = page.get_by_role("table")
    table.wait_for()
    headers = table.get_by_role("columnheader")
    assert headers.all_text_contents() == ["Memory", "Entities", "Occurred", "Mentioned"]
    assert headers.nth(1).bounding_box()["width"] <= table.bounding_box()["width"] * 0.18
    rows = table.locator("tbody tr")
    assert rows.first.locator("td").all_inner_texts()[2:] == ["Nov 2, 2025", "Dec 29, 2026"]
    mention = rows.first.locator("time").last
    assert mention.get_attribute("datetime") == "2026-12-29T16:21:53Z"
    assert "Indexed at" in mention.get_attribute("title")
    assert "12/30/2026" in mention.get_attribute("title")
    assert rows.last.locator("td").nth(2).inner_text() == "—"
    assert rows.last.get_by_text("Source created", exact=True).is_visible()
    assert rows.last.locator("time").inner_text() == "Dec 28, 2026"
    page.locator("#language").select_option("zh-CN")
    assert headers.all_text_contents()[2:] == ["发生时间", "提及时间"]
    assert "索引时间" in mention.get_attribute("title")
    page.locator('[data-collection="insights"]').click()
    page.get_by_text("Office supplies", exact=True).first.wait_for()
    assert headers.all_text_contents() == ["记忆", "时间"]
    assert table.locator("time").get_attribute("datetime") == "2026-12-30T02:03:29Z"


def test_backfilled_memory_keeps_its_original_day_and_exposes_index_time(collection):
    page = collection
    page.get_by_role("button", name="Timeline", exact=True).click()
    items = page.locator("#item-list")
    assert items.locator("h3").all_inner_texts() == ["December 29, 2026", "December 28, 2026"]
    assert items.locator(".collection-event time").first.get_attribute("datetime") == (
        "2026-12-29T16:21:53Z"
    )
    items.get_by_role("button", name="A red notebook").click()
    details = page.locator("#detail .detail-row")
    original = details.filter(has_text="Original time")
    assert original.locator("span").inner_text() == "12/29/2026, 4:21:53 PM"
    indexed = details.filter(has_text="Indexed at")
    assert indexed.locator("span").inner_text() == "12/30/2026, 2:03:29 AM"


def test_memory_table_shows_related_entities_inline(collection):
    page = collection
    page.set_viewport_size({"width": 390, "height": 900})
    table = page.get_by_role("table")
    table.wait_for()
    assert table.get_by_role("columnheader", name="Entities", exact=True).is_visible()
    notebook = table.get_by_role("row").filter(has_text="A red notebook")
    assert notebook.get_by_text("Notebook", exact=True).is_visible()
    assert notebook.get_by_text("Records room", exact=True).is_visible()
    assert notebook.get_by_text("+1", exact=True).is_visible()
    folder = table.get_by_role("row").filter(has_text="A blue folder")
    assert folder.get_by_text("Notebook", exact=True).count() == 0
    assert table.bounding_box()["width"] < 390
    assert table.evaluate("table => table.scrollWidth <= table.clientWidth")
    assert notebook.locator("time").all_inner_texts() == [
        "Nov 2, 2025",
        "Dec 29, 2026",
    ]
    page.set_viewport_size({"width": 320, "height": 844})
    page.locator("#language").select_option("zh-CN")
    for date in notebook.locator("time").all():
        assert date.evaluate("date => date.getClientRects().length === 1")


def test_source_id_filters_memories_across_pages_and_can_be_cleared(collection):
    page = collection
    page.get_by_label("Message role", exact=True).select_option("assistant")
    page.get_by_role("button", name="Preferences", exact=True).click()
    source = page.get_by_label("Source or memory ID", exact=True)
    id_value = "meeting:2026/12+02"
    source.fill(f"  {id_value}  ")
    with page.expect_request("**/memories?*") as first:
        source.press("Enter")
    filters = {
        "memory_type": ["basic"],
        "category": ["preference"],
        "source_role": ["assistant"],
        "source_id": [id_value],
    }
    assert parse_qs(urlparse(first.value.url).query) == filters
    assert "source_id" not in parse_qs(urlparse(page.url).query)

    page.route(
        "**/memories?*",
        lambda route: route.fulfill(json={"items": [], "total": 0, "next_after": "source-next"}),
    )
    page.get_by_role("button", name="Refresh", exact=True).click()
    with page.expect_request("**/memories?*") as next_page:
        page.locator("#load-more").click()
    assert parse_qs(urlparse(next_page.value.url).query) == {**filters, "after": ["source-next"]}

    page.get_by_role("button", name="Insights", exact=True).click()
    assert source.is_hidden()
    page.get_by_role("button", name="From messages", exact=True).click()
    assert source.input_value() == id_value
    source.clear()
    with page.expect_request("**/memories?*") as cleared:
        source.press("Enter")
    assert parse_qs(urlparse(cleared.value.url).query) == {"memory_type": ["basic"]}

    source.fill(id_value)
    with page.expect_request("**/memories?*") as reapplied:
        page.get_by_role("button", name="Find", exact=True).click()
    assert parse_qs(urlparse(reapplied.value.url).query)["source_id"] == [id_value]
    page.locator("#sign-out").click()
    page.locator("#user").fill("bob")
    page.locator("#connect-form button").click()
    source.wait_for()
    assert source.input_value() == ""


def test_memory_id_finds_an_exact_record_outside_the_loaded_page(collection):
    page = collection
    memory_id = "memory_outside_first_page"
    memory = {
        "unit_id": "outside-first-page",
        "memory_id": memory_id,
        "kind": "fact",
        "text": "A green binder",
        "locator": {"role": "user"},
        "citations": [],
        "relationships": [],
    }
    page.route(
        f"**/memories/{memory_id}?memory_type=basic",
        lambda route: route.fulfill(json=memory),
    )
    page.route(
        "**/memories/memory_missing?memory_type=basic",
        lambda route: route.fulfill(status=404, json={"detail": {"code": "MemoryUnavailable"}}),
    )
    page.get_by_role("button", name="A red notebook", exact=True).wait_for()
    assert not page.get_by_role("button", name="A green binder", exact=True).is_visible()
    source_map = page.get_by_role("button", name="Source map", exact=True)
    source_map.click()
    page.locator('#item-list svg [role="button"]').first.wait_for()
    lookup = page.get_by_label("Source or memory ID", exact=True)
    lookup.fill("another-source")
    lookup.press("Enter")
    page.get_by_label("Filter loaded items").fill("no matching text")

    lookup.fill(f"  {memory_id}  ")
    lookup.press("Enter")
    page.get_by_text("1 of 1 shown", exact=True).wait_for()
    assert lookup.input_value() == memory_id
    assert page.get_by_label("Filter loaded items").input_value() == ""
    assert page.get_by_label("Filter loaded items").is_hidden()
    assert page.locator("#item-list .item-title").all_text_contents() == ["A green binder"]
    assert page.locator("#load-more").is_hidden()
    page.get_by_role("button", name="A green binder", exact=True).click()
    page.locator("#detail").get_by_role("heading", name=memory_id).wait_for()

    lookup.fill("memory_missing")
    lookup.press("Enter")
    page.get_by_text("No matching items.", exact=True).wait_for()
    assert page.locator(".detail-panel").is_hidden()

    lookup.fill("memory_/..")
    lookup.press("Enter")
    page.get_by_text("No matching items.", exact=True).wait_for()
    lookup.fill("another-source")
    with page.expect_request("**/memories?*source_id=another-source*"):
        lookup.press("Enter")
    page.locator('#item-list svg [role="button"]').first.wait_for()
    lookup.clear()
    lookup.press("Enter")
    page.locator('#item-list svg [role="button"]').first.wait_for()
    assert source_map.get_attribute("aria-pressed") == "true"
    assert page.get_by_label("Filter loaded items").is_visible()


def test_fresh_navigation_reuses_preloaded_home_and_first_pages(collection):
    page = collection
    page.locator("#item-list .item-title").first.wait_for()
    pending = []
    page.route("**/v1/users/alice/**", lambda route: pending.append(route))
    for _ in range(2):
        page.locator('[data-view="home"]').click()
        page.get_by_role("button", name="Resources 7", exact=True).wait_for()
        assert page.locator(".home-record").first.inner_text() == "A red notebook"
        page.locator('[data-view="memories"]').click()
        assert page.locator("#item-list .item-title").first.inner_text() == "A red notebook"
        page.locator('[data-collection="insights"]').click()
        page.locator("#item-list").get_by_text("Office supplies", exact=True).wait_for()
        page.locator('[data-view="resources"]').click()
        page.get_by_text("0 shown", exact=True).wait_for()
    assert not pending


def test_stale_navigation_joins_refresh_and_never_blanks_the_list(collection):
    page = collection
    page.clock.set_fixed_time("2030-01-01T00:00:00Z")
    basic = "**/memories?memory_type=basic"
    with page.expect_response(basic):
        page.locator("#refresh-list").click()
    page.get_by_text("2 current memories shown.", exact=True).wait_for()
    pending = []
    page.route(basic, lambda route: pending.append(route))
    memories = page.locator('[data-view="memories"]')
    first = page.locator("#item-list .item-title").first
    page.clock.set_fixed_time("2030-01-01T00:00:59Z")
    page.locator('[data-collection="insights"]').click()
    memories.click()
    assert first.inner_text() == "A red notebook"
    assert not pending
    page.clock.set_fixed_time("2030-01-01T00:01:00Z")
    with page.expect_request(basic):
        memories.click()
    assert first.inner_text() == "A red notebook"
    page.locator('[data-view="home"]').click()
    assert page.locator(".home-record").first.inner_text() == "A red notebook"
    memories.click()
    assert first.inner_text() == "A red notebook"
    assert len(pending) == 1
    pending.pop().fulfill(json={"items": [{"unit_id": "u4", "kind": "fact", "text": "New"}]})
    page.locator("#item-list").get_by_text("New", exact=True).wait_for()
    with page.expect_request(basic):
        page.locator("#refresh-list").click()
    assert first.inner_text() == "New"
    pending.pop().fulfill(status=503, json={})
    page.locator('#status[data-state="error"]').wait_for()
    assert first.inner_text() == "New"


def test_return_to_visible_home_updates_counts_in_place_and_handles_denial(collection):
    page = collection
    page.locator('[data-view="home"]').click()
    resources = page.get_by_role("button", name="Resources 7", exact=True)
    resources.wait_for()
    stats = "**/memory-stats"
    pending = []
    page.route(stats, lambda route: pending.append(route))
    page.clock.set_fixed_time("2030-01-01T00:00:00Z")
    with page.expect_request(stats):
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    assert resources.is_visible()
    pending.pop().fulfill(json={"resource_count": 9})
    updated = page.get_by_role("button", name="Resources 9", exact=True)
    updated.wait_for()
    with page.expect_request(stats):
        page.locator("#refresh-home").click()
    assert updated.is_visible()
    pending.pop().fulfill(status=401, json={"detail": {"code": "AuthenticationFailed"}})
    page.locator("#connection").wait_for()
    assert page.locator("#home-content").text_content() == ""
    assert page.locator("#item-list").text_content() == ""


@pytest.mark.parametrize("view", ["retrieve", "request-logs", "reflect"])
def test_collection_denial_outside_cached_views_also_clears_preloads(collection, view):
    page = collection
    page.locator('[data-view="home"]').click()
    page.get_by_role("button", name="Resources 7", exact=True).wait_for()
    page.route(
        "**/request-logs?*",
        lambda r: r.fulfill(status=404, json={"detail": {"code": "UserUnavailable"}}),
    )
    page.route(
        "**/v1/recall",
        lambda r: r.fulfill(status=401, json={"detail": {"code": "AuthenticationFailed"}}),
    )
    page.route(
        "**/profile/generate",
        lambda r: r.fulfill(status=404, json={"detail": {"code": "UserUnavailable"}}),
    )
    page.locator(f'[data-view="{view}"]').click()
    if view == "retrieve":
        page.locator("#query").fill("test")
        page.locator("#query").press("Enter")
    elif view == "reflect":
        page.locator("#reflect-instruction").fill("test")
        page.locator("#reflect-form button[type=submit]").click()
    page.locator("#connection").wait_for()
    assert page.locator("#home-content").text_content() == ""


def test_return_to_tab_preserves_inflight_memory_search(collection):
    page = collection
    page.clock.set_fixed_time("2030-01-01T00:00:00Z")
    pending = []
    page.route("**/v1/recall", pending.append)
    page.locator("#query").fill("notebook")
    with page.expect_request("**/v1/recall"):
        page.locator("#search-form button").click()
    with page.expect_response("**/memories?memory_type=basic"):
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    pending.pop().fulfill(json={"items": [], "context": "Notebook found", "context_tokens": 2})
    page.locator("#detail").get_by_text("Notebook found", exact=True).wait_for()


def test_home_updates_preview_and_counts_when_insights_fail(collection):
    page = collection
    page.locator('[data-view="home"]').click()
    page.get_by_role("button", name="Resources 7", exact=True).wait_for()
    page.route("**/memories?memory_type=insight", lambda r: r.fulfill(status=503, json={}))
    page.route("**/memory-stats", lambda r: r.fulfill(json={"resource_count": 9}))
    page.route(
        "**/memories?memory_type=basic",
        lambda r: r.fulfill(json={"items": [{"kind": "fact", "text": "Updated memory"}]}),
    )
    page.locator("#refresh-home").click()
    page.locator('#status[data-state="error"]').wait_for()
    page.get_by_role("button", name="Resources 9", exact=True).wait_for()
    assert page.locator(".home-record").first.inner_text() == "Updated memory"
    assert page.get_by_role("button", name="Insights 12", exact=True).is_visible()


def test_collection_denial_on_detail_clears_preloaded_pages(collection):
    page = collection
    page.locator('[data-view="home"]').click()
    page.get_by_role("button", name="Resources 7", exact=True).wait_for()
    page.route(
        "**/memories/m1?memory_type=basic",
        lambda route: route.fulfill(status=404, json={"detail": {"code": "UserUnavailable"}}),
    )
    page.locator(".home-record").first.click()
    page.locator("#connection").wait_for()
    assert page.locator("#home-content").text_content() == ""
    assert page.locator("#item-list").text_content() == ""


def test_home_totals_and_recent_insight_open_the_same_record(collection):
    page = collection
    page.set_viewport_size({"width": 1440, "height": 900})
    page.locator('[data-view="home"]').click()
    home = page.locator("#inspector-home")
    home.locator(".home-total").get_by_text("80", exact=True).wait_for()
    home.locator(".home-total").get_by_text("12", exact=True).wait_for()
    recent_map = home.get_by_role("group", name="Memory source constellation")
    assert home.get_by_role("heading", level=3).all_text_contents() == [
        "Memory composition",
        "Link types",
        "Source map",
        "Recent 5 memories from messages",
    ]
    cards = home.locator(".home-overview > section.card")
    left, right = [card.bounding_box() for card in cards.all()]
    assert left["y"] == right["y"] and left["height"] == right["height"]
    assert abs(left["width"] - right["width"]) <= 1
    page.set_viewport_size({"width": 390, "height": 844})
    left, right = [card.bounding_box() for card in cards.all()]
    assert right["y"] >= left["y"] + left["height"]
    assert right["x"] >= 0 and right["x"] + right["width"] <= 390
    assert home.locator(".home-record").all_text_contents() == ["A red notebook", "A blue folder"]
    recent_map.get_by_role("button", name="Keeps paper records.", exact=True).press("Enter")
    page.locator("#detail").get_by_text("Keeps paper records.", exact=True).wait_for()
    assert parse_qs(urlparse(page.url).query) == {"view": ["memories"], "type": ["insight"]}


def test_category_is_shareable_and_uses_server_filtered_collection(collection):
    page = collection
    choices = page.get_by_role("group", name="Category", exact=True)
    choices.get_by_role("button", name="Preferences", exact=True).click()
    page.get_by_text("1 of 1 shown", exact=True).wait_for()
    assert page.locator("#item-list .item-title").all_text_contents() == ["A blue folder"]
    assert parse_qs(urlparse(page.url).query)["category"] == ["preference"]
    page.locator('[data-collection="insights"]').click()
    assert choices.is_hidden()
    page.go_back()
    page.get_by_text("1 of 1 shown", exact=True).wait_for()
    assert choices.get_by_role("button", name="Preferences").get_attribute("aria-pressed") == "true"


def test_home_memory_categories_open_the_filtered_collection(collection):
    page = collection
    page.route(
        "**/memory-links", lambda route: route.fulfill(json={"edges": [], "truncated": False})
    )
    page.locator('[data-view="home"]').click()
    page.get_by_role("button", name="Memory links 10", exact=True).click()
    page.get_by_role("group", name="Memory relationship graph", exact=True).wait_for()
    source = page.get_by_label("Source or memory ID", exact=True)
    source.fill("old-source")
    with page.expect_request("**/memories?*source_id=old-source*", timeout=3500):
        source.press("Enter")
    page.locator('[data-view="home"]').click()
    composition = page.get_by_role("region", name="Memory composition", exact=True)
    composition.wait_for()
    choices = page.get_by_role("group", name="Category", exact=True)

    for label, category, title in [
        ("Facts", "fact", "A red notebook"),
        ("Preferences", "preference", "A blue folder"),
        ("Experiences", "experience", "Visited the archive"),
    ]:
        with page.expect_request("**/memories?*", timeout=3500) as request:
            composition.get_by_role("button", name=label).click()
        params = parse_qs(urlparse(request.value.url).query)
        assert params["category"] == [category]
        assert "source_id" not in params
        assert parse_qs(urlparse(page.url).query) == {"view": ["memories"], "category": [category]}
        selected = choices.get_by_role("button", name=label, exact=True)
        assert selected.get_attribute("aria-pressed") == "true"
        page.get_by_text("1 of 1 shown", exact=True).wait_for()
        table = page.get_by_role("button", name="Table", exact=True)
        assert table.get_attribute("aria-pressed") == "true"
        assert page.locator("#item-list .item-title").all_text_contents() == [title]
        page.go_back()
        composition.wait_for()


def test_home_memory_links_total_opens_constellation(collection):
    page = collection
    page.locator('[data-view="home"]').click()
    page.get_by_role("button", name="Memory links 10", exact=True).click()
    graph = page.get_by_role("group", name="Memory relationship graph", exact=True)
    graph.wait_for()
    assert (
        page.get_by_role("button", name="Constellation", exact=True).get_attribute("aria-pressed")
        == "true"
    )
    assert graph.locator(".memory-link-edge:not([hidden])").count() == 3
    page.go_back()
    page.get_by_role("heading", name="Memory composition", exact=True).wait_for()
    edges = []
    page.route("**/memory-links", edges.append)
    page.locator('[data-view="memories"]').click()
    graph.wait_for()
    assert not edges
    page.unroute("**/memory-links")
    with page.expect_response("**/memory-links"):
        page.locator("#refresh-list").click()
    graph.wait_for()


@pytest.mark.parametrize("collection", [True, False], indirect=True)
def test_home_link_types_open_constellation_with_the_selected_type(collection, request):
    page = collection
    causal_enabled = request.node.callspec.params["collection"]
    page.locator('[data-view="home"]').click()
    legend = page.get_by_role("region", name="Link types", exact=True)
    graph = page.get_by_role("group", name="Memory relationship graph", exact=True)
    edges = graph.locator(".memory-link-edge:not([hidden])")

    for label, kind in [
        ("Temporal", "temporal"),
        ("Semantic", "semantic"),
        ("Entity", "entity"),
        ("Causal", "causal"),
    ]:
        legend.get_by_role("button", name=label).click()
        graph.wait_for()
        assert edges.evaluate_all("lines => lines.map(line => line.dataset.kind)") == (
            [kind] if label != "Causal" or causal_enabled else []
        )
        selected = page.get_by_role("group", name="Link types", exact=True).get_by_role(
            "button", name=label, exact=True
        )
        assert selected.get_attribute("aria-pressed") == "true"
        page.go_back()
        legend.wait_for()

    page.get_by_role("button", name="Memory links 10", exact=True).click()
    graph.wait_for()
    assert edges.count() == (4 if causal_enabled else 3)


@pytest.mark.parametrize("collection", [True, False], indirect=True)
def test_constellation_link_types_preserve_nodes_and_follow_effective_config(collection, request):
    page = collection
    page.get_by_role("button", name="Constellation", exact=True).click()
    group = page.get_by_role("group", name="Link types", exact=True)
    graph = page.locator(".memory-link-svg")
    graph.wait_for()
    assert graph.locator(".memory-link-node").count() == 2
    causal = group.get_by_role("button", name="Causal", exact=True)
    enabled = request.node.callspec.params["collection"]
    assert causal.is_enabled() == enabled
    assert graph.locator('[data-kind="causal"]').count() == int(enabled)
    for label in (
        ["Temporal", "Semantic", "Entity", "Causal"]
        if enabled
        else ["Temporal", "Semantic", "Entity"]
    ):
        group.get_by_role("button", name=label, exact=True).click()
        assert graph.locator(f'[data-kind="{label.lower()}"]:not([hidden])').count() == 0
        assert graph.locator(".memory-link-node").count() == 2
    group.get_by_role("button", name="Semantic", exact=True).click()
    graph.locator('[data-kind="semantic"]:not([hidden])').wait_for(state="attached")


def test_filtering_a_truncated_constellation_requests_the_visible_pairs(collection):
    page = collection
    page.locator("#item-list .list-item").first.wait_for()
    records = [
        {"unit_id": unit, "memory_id": unit, "kind": "fact", "text": title}
        for unit, title in [("a", "Other topic"), ("b", "Shared meeting"), ("c", "Shared notes")]
    ]
    page.route(
        "**/memories?*",
        lambda route: route.fulfill(json={"items": records, "total": 3, "next_after": None}),
    )

    def links(route):
        ids = route.request.post_data_json["unit_ids"]
        incomplete = "a" in ids
        edge = {"source": "a" if incomplete else "b", "target": "c", "kind": "entity"}
        route.fulfill(json={"edges": [edge], "truncated": incomplete})

    page.route("**/memory-links", links)
    page.get_by_role("button", name="Refresh", exact=True).first.click()
    page.get_by_role("button", name="Shared meeting", exact=True).wait_for()
    page.get_by_role("button", name="Constellation", exact=True).click()
    page.get_by_text("Showing the first 1 links.", exact=True).wait_for()
    page.get_by_label("Filter loaded items").fill("Shared")
    page.locator(".memory-link-svg .memory-link-edge").wait_for(state="attached")
    assert page.locator(".memory-link-node").count() == 2
    assert page.get_by_text("Showing the first 1 links.", exact=True).count() == 0


def test_home_summary_uses_full_scope_counts_and_csp_safe_segments(collection):
    page = collection
    page.evaluate("""() => {
        const meta = document.createElement('meta');
        meta.httpEquiv = 'Content-Security-Policy';
        meta.content = "style-src 'self'";
        document.head.append(meta);
    }""")
    page.locator('[data-view="home"]').click()
    summary = page.locator(".home-summary")
    summary.get_by_role("heading", name="Memory composition", exact=True).wait_for()
    assert summary.locator(".home-total strong").all_text_contents() == ["80", "12", "7", "10"]
    composition = summary.get_by_role("region", name="Memory composition", exact=True)
    assert composition.locator(".home-distribution-row").all_text_contents() == [
        "Facts5062.5%",
        "Preferences2025%",
        "Experiences1012.5%",
    ]
    segments = composition.locator("svg rect")
    assert segments.count() == 3
    assert segments.first.get_attribute("width") == "62.5%"
    assert segments.first.evaluate("node => getComputedStyle(node).fill") != "rgb(0, 0, 0)"
    links = summary.get_by_role("region", name="Link types", exact=True)
    assert links.locator(".home-distribution-row").all_text_contents() == [
        "Temporal440%",
        "Semantic330%",
        "Entity220%",
        "Causal110%",
    ]
    summary.get_by_role("button", name="Resources 7", exact=True).click()
    assert parse_qs(urlparse(page.url).query)["view"] == ["resources"]
    assert page.locator("#list-title").inner_text() == "Library"


def test_home_link_types_hide_only_zero_count_causal_links(collection):
    page = collection
    page.locator("#sign-out").click()
    page.route(
        "**/memory-stats",
        lambda route: route.fulfill(
            json={
                "resource_count": 7,
                "memory_categories": {"fact": 50, "preference": 20, "experience": 10},
                "link_types": {"temporal": 3, "semantic": 1, "entity": 0, "causal": 0},
            }
        ),
    )
    connect_collection(page)
    page.locator('[data-view="home"]').click()
    links = page.get_by_role("region", name="Link types", exact=True)
    links.get_by_text("4 memory links", exact=True).wait_for()
    assert links.locator(".home-distribution-row").all_text_contents() == [
        "Temporal375%",
        "Semantic125%",
        "Entity00%",
    ]
    assert links.locator(".home-color-causal").count() == 0


def test_library_navigation_distinguishes_the_collection_from_its_items(collection):
    page = collection
    page.locator("#language").select_option("zh-CN")
    page.locator('[data-view="home"]').click()
    page.get_by_role("button", name="资料 7", exact=True).wait_for()
    page.get_by_role("button", name="资料库", exact=True).click()
    assert page.locator("#list-title").inner_text() == "资料库"
    assert page.get_by_role("button", name="添加资料", exact=True).is_visible()
    page.locator("#language").select_option("en")
    assert page.locator("#list-title").inner_text() == "Library"
    assert page.get_by_role("button", name="Add Resource", exact=True).is_visible()
    page.set_viewport_size({"width": 320, "height": 844})
    tab = page.get_by_role("button", name="Library", exact=True)
    assert tab.evaluate("""button => {
        const word = document.createRange();
        word.selectNodeContents(button);
        return word.getClientRects().length === 1;
    }""")


@pytest.mark.parametrize("stats_state", ["zero", "failed", "malformed"])
def test_home_stats_zero_or_unavailable_preserves_recent_memories(collection, stats_state):
    page = collection
    payload = {
        "resource_count": 0,
        "memory_categories": {"fact": 0, "preference": 0, "experience": 0},
        "link_types": {"temporal": 0, "semantic": 0, "entity": 0, "causal": 0},
    }
    page.locator("#sign-out").click()
    page.route(
        "**/memory-stats",
        lambda route: route.fulfill(
            status=503 if stats_state == "failed" else 200,
            json={} if stats_state == "malformed" else payload,
        ),
    )
    connect_collection(page)
    page.locator('[data-view="home"]').click()
    home = page.locator("#inspector-home")
    home.get_by_role("heading", name="Memory composition", exact=True).wait_for()
    assert home.locator(".home-record").all_text_contents() == ["A red notebook", "A blue folder"]
    if stats_state == "zero":
        assert home.get_by_text("No memory links yet.", exact=True).is_visible()
        assert home.get_by_text("No memories from messages yet.", exact=True).is_visible()
        assert home.locator(".home-total strong").all_text_contents() == ["0", "12", "0", "0"]
    else:
        assert home.locator(".home-total strong").all_text_contents() == ["80", "12", "—", "—"]
        assert home.get_by_text("Unavailable", exact=True).count() == 2
    assert "NaN" not in home.inner_text()
    assert "Infinity" not in home.inner_text()


def test_home_previews_are_usable_before_statistics_return(collection):
    page = collection
    pending = []
    insights = []
    page.locator("#sign-out").click()
    page.route("**/memory-stats", lambda route: pending.append(route))
    page.route("**/memories?memory_type=insight", insights.append)
    connect_collection(page)
    page.locator('[data-view="home"]').click()
    home = page.locator("#inspector-home")
    home.locator("button.home-record").get_by_text("A red notebook", exact=True).wait_for()
    assert len(insights) == 1
    insights.pop().fallback()
    home.get_by_role("button", name="Keeps paper records.", exact=True).wait_for()
    assert len(pending) == 1
    pending[0].fulfill(
        json={
            "resource_count": 7,
            "memory_categories": {"fact": 50, "preference": 20, "experience": 10},
            "link_types": {"temporal": 4, "semantic": 3, "entity": 2, "causal": 1},
        }
    )
    home.get_by_role("button", name="Resources 7", exact=True).wait_for()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_home_summary_stacks_without_overflow_and_keeps_chart_contrast(collection, scheme):
    page = collection
    page.set_viewport_size({"width": 390, "height": 844})
    page.emulate_media(color_scheme=scheme)
    page.locator('[data-view="home"]').click()
    summary = page.locator(".home-summary")
    summary.get_by_role("heading", name="Memory composition", exact=True).wait_for()
    sections = summary.locator(".home-distribution").all()
    first, second = [section.bounding_box() for section in sections]
    assert second["y"] >= first["y"] + first["height"]
    assert summary.bounding_box()["width"] <= 390
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert summary.locator("svg rect").first.evaluate(
        """node => getComputedStyle(node).fill !==
            getComputedStyle(document.querySelector('.home-summary')).backgroundColor"""
    )
    for language, heading in [
        ("zh-CN", "记忆构成"),
        ("zh-TW", "記憶組成"),
        ("es", "Composición de recuerdos"),
        ("pt", "Composição das memórias"),
        ("ru", "Состав памяти"),
        ("ja", "メモリの構成"),
        ("ko", "기억 구성"),
        ("de", "Zusammensetzung der Erinnerungen"),
        ("fr", "Composition des souvenirs"),
        ("uk", "Склад пам’яті"),
        ("cs", "Složení paměti"),
        ("en", "Memory composition"),
    ]:
        page.locator("#language").select_option(language)
        assert summary.get_by_role("heading", name=heading, exact=True).is_visible()
        assert summary.get_by_role("region", name=heading, exact=True).is_visible()
        assert "[object Object]" not in summary.inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
