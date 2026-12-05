"""Browse the collection, switch its representation and drill into an overview item."""

from urllib.parse import parse_qs, urlparse

import pytest
from test_inspector_languages import inspector_browser as inspector_browser


@pytest.fixture
def collection(inspector_browser, request):
    causal_enabled = getattr(request, "param", False)
    browser, url = inspector_browser
    context = browser.new_context(locale="en-US")
    page = context.new_page()
    page.set_default_timeout(3500)
    fact = {
        "unit_id": "u1",
        "memory_id": "m1",
        "kind": "fact",
        "origin": "chat",
        "created_at": "2026-12-02T12:00:00Z",
        "text": "Assistant: A red notebook",
        "locator": {"role": "assistant"},
        "citations": [{"source_id": "meeting", "passage_id": "p1"}],
    }
    other = {
        **fact,
        "unit_id": "u2",
        "memory_id": "m2",
        "text": "A blue folder",
        "locator": {"role": "user"},
        "citations": [],
    }
    insight = {
        **fact,
        "unit_id": "u3",
        "memory_id": None,
        "insight_id": "i1",
        "kind": "insight",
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
            if query.get("category") == ["preference"]:
                body = {"items": [other], "total": 1, "next_after": None}
            if role := query.get("source_role"):
                matches = [item for item in body["items"] if [item["locator"].get("role")] == role]
                body = {"items": matches, "total": len(matches), "next_after": None}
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
        page.locator("#user").fill("alice")
        page.locator("#connect-form button").click()
        yield page
    finally:
        context.close()


def test_collection_filters_across_layouts_and_opens_the_matching_record(collection):
    page = collection
    panel = page.locator(".detail-panel")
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


def test_desktop_list_stays_in_place_while_reading_source_details(collection):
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
    assert items.get_by_role("columnheader").all_text_contents() == ["Memory", "Indexed"]
    scroll = items.evaluate("list => list.scrollTop")
    assert scroll > 0

    row.click()
    detail = page.get_by_role("region", name="Details", exact=True)
    detail.locator("#detail").get_by_text("meeting", exact=True).wait_for()
    assert detail.bounding_box()["x"] < initial_box["x"]
    assert items.bounding_box() == initial_box
    assert items.evaluate("list => list.scrollTop") == scroll
    detail.get_by_role("button", name="Close details").click()
    assert controls.is_visible()
    assert items.evaluate("list => list.scrollTop") == scroll
    assert row.evaluate("button => button === document.activeElement")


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


def test_home_totals_and_recent_insight_open_the_same_record(collection):
    page = collection
    page.locator('[data-view="home"]').click()
    home = page.locator("#inspector-home")
    home.locator(".home-total").get_by_text("80", exact=True).wait_for()
    home.locator(".home-total").get_by_text("12", exact=True).wait_for()
    recent_map = home.get_by_role("group", name="Memory source constellation")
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
