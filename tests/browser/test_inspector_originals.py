"""Browse original interactions independently of learned memory."""

from urllib.parse import parse_qs, unquote, urlparse

import pytest
from test_inspector_collection import collection as collection
from test_inspector_languages import inspector_browser as inspector_browser

SOURCE = "src_" + "d9aaef27" * 4


def source(source_id=SOURCE, count=0):
    return {
        "source_id": source_id,
        "active_version": 2,
        "created_at": "2026-01-02T10:00:00Z",
        "passage_id": "p2",
        "message_index": 1,
        "role": "user",
        "preview": "车票 <b>north</b>",
        "memory_count": count,
    }


def original(version=2):
    return {
        "source_id": SOURCE,
        "active_version": version,
        "original": {
            "messages": [
                {
                    "role": "assistant",
                    "content": "Earlier context. " * 150,
                    "learning_eligible": False,
                },
                {
                    "role": "user",
                    "content": "车票 <b>north</b> by train",
                    "learning_eligible": True,
                    "event_time": "2026-01-02T09:59:01Z",
                },
            ]
        },
        "passages": [],
        "passages_truncated": True,
        "policy_epoch": 5,
    }


def test_reopening_originals_url_restores_recent_sources_and_search(collection):
    page = collection
    older = {**source("older"), "created_at": "2026-01-01T10:00:00Z", "preview": "Older"}
    page.route(
        "**/evidence/search",
        lambda r: r.fulfill(
            json={"items": [source(), older], "next_after": None, "policy_epoch": 5}
        ),
    )
    # The previous Inspector wrote this URL when it encountered the new tab.
    page.goto(urlparse(page.url)._replace(query="view=originals").geturl())
    page.locator("#user").fill("alice")
    page.locator("#connect-form button").click()
    page.locator("#item-list .item-title").first.wait_for()
    assert page.locator("#item-list .item-title").all_text_contents() == [
        "车票 <b>north</b>",
        "Older",
    ]
    assert page.get_by_label("Search text or source ID").is_visible()
    assert page.get_by_label("Filter loaded items").is_hidden()
    assert parse_qs(urlparse(page.url).query) == {"view": ["memories"], "type": ["original"]}


@pytest.mark.parametrize("width", [320, 1440])
def test_search_opens_zero_memory_source_at_matching_message_and_restores_focus(collection, width):
    page = collection
    page.set_viewport_size({"width": width, "height": 850})
    queries = []

    def search(route):
        assert route.request.method == "POST"
        queries.append(route.request.post_data_json.get("query", ""))
        rows = [source()] if queries[-1] == "车票" else []
        route.fulfill(json={"items": rows, "next_after": None, "policy_epoch": 5})

    page.route("**/evidence/search", search)
    page.route(f"**/evidence/{SOURCE}", lambda route: route.fulfill(json=original()))
    page.get_by_role("button", name="Original evidence", exact=True).click()
    page.get_by_text("No searchable sources yet.").wait_for()
    field = page.get_by_label("Search text or source ID")
    field.fill("车票")
    field.press("Enter")
    row = page.locator("#item-list button").filter(has_text="车票")
    row.wait_for()
    assert "Added" in row.inner_text()
    assert row.locator("time").get_attribute("datetime") == "2026-01-02T10:00:00Z"
    row.press("Enter")
    panel = page.locator(".detail-panel")
    panel.get_by_text("No current memories cite this source.").wait_for()
    hit = panel.get_by_text("车票 <b>north</b> by train", exact=True)
    assert panel.locator("time").get_attribute("datetime") == "2026-01-02T09:59:01Z"
    assert hit.bounding_box()["y"] < page.viewport_size["height"]
    assert panel.get_by_text("Context only", exact=True).is_visible()
    assert not panel.locator("b").count()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert queries == ["", "车票"]
    assert "车票" not in unquote(urlparse(page.url).query)
    page.keyboard.press("Escape")
    assert row.evaluate("node => node === document.activeElement")
    assert field.input_value() == "车票"
    page.get_by_role("button", name="Clear search").click()
    page.get_by_text("No searchable sources yet.").wait_for()
    assert field.input_value() == ""


def test_original_link_uses_source_filter_and_back_restores_loaded_page(collection):
    page = collection

    def search(route):
        body = route.request.post_data_json
        if body.get("query") != "train":
            data = {"items": [], "next_after": None}
        elif body.get("after") == "src_1":
            data = {"items": [source(count=1)], "next_after": None}
        else:
            data = {"items": [{**source("src_1"), "preview": "Other train"}], "next_after": "src_1"}
        route.fulfill(json={**data, "policy_epoch": 5})

    page.route("**/evidence/search", search)
    page.get_by_role("button", name="Original evidence", exact=True).click()
    field = page.get_by_label("Search text or source ID")
    field.fill("train")
    field.press("Enter")
    page.get_by_text("Other train", exact=True).wait_for()
    field.fill("unsent edit")
    page.get_by_role("button", name="Load more").click()
    linked = page.get_by_role("button", name="Linked memories (1)", exact=True)
    with page.expect_request("**/memories?*source_id=*") as req:
        linked.click()
    assert parse_qs(urlparse(req.value.url).query) == {
        "source_id": [SOURCE],
        "memory_type": ["basic"],
    }
    assert page.get_by_label("Filter loaded items").input_value() == ""
    page.get_by_role("button", name="Back to original evidence").click()
    linked.wait_for()
    assert field.input_value() == "train"
    assert page.get_by_text("Other train", exact=True).is_visible()
    assert linked.evaluate("node => node === document.activeElement")


def test_stale_original_revision_clears_the_row_and_refreshes(collection):
    page = collection
    page.route(
        "**/evidence/search", lambda r: r.fulfill(json={"items": [source()], "policy_epoch": 5})
    )
    page.route(f"**/evidence/{SOURCE}", lambda r: r.fulfill(json=original(version=3)))
    page.get_by_role("button", name="Original evidence", exact=True).click()
    page.get_by_text("车票 <b>north</b>", exact=True).click()
    panel = page.locator(".detail-panel")
    panel.get_by_text("Source changed. Refresh and try again.").wait_for()
    assert "by train" not in panel.text_content()
    assert not page.locator("#item-list").inner_text()
    panel.get_by_role("button", name="Refresh").click()
    page.get_by_text("车票 <b>north</b>", exact=True).wait_for()
    assert panel.is_hidden()


def test_original_failure_retry_and_late_query_cannot_replace_new_results(collection):
    page = collection
    pending = []

    def search(route):
        if route.request.post_data_json["query"] == "old":
            pending.append(route)
            return
        route.fulfill(json={"items": [source()], "policy_epoch": 5, "next_after": None})

    page.route("**/evidence/search", search)
    page.route(
        "**/evidence/search",
        lambda r: r.fulfill(status=503, json={"detail": {"code": "CapacityUnavailable"}}),
        times=1,
    )
    page.get_by_role("button", name="Original evidence", exact=True).click()
    page.get_by_role("button", name="Retry", exact=True).click()
    page.get_by_text("车票 <b>north</b>", exact=True).wait_for()
    field = page.get_by_label("Search text or source ID")
    field.fill("old")
    with page.expect_request("**/evidence/search"):
        field.press("Enter")
    field.fill("车票")
    field.press("Enter")
    page.get_by_text("车票 <b>north</b>", exact=True).wait_for()
    with page.expect_response("**/evidence/search") as response:
        pending[0].fulfill(json={"items": [], "policy_epoch": 5, "next_after": None})
    response.value.finished()
    page.evaluate("() => new Promise(requestAnimationFrame)")
    assert page.get_by_text("车票 <b>north</b>", exact=True).is_visible()


def test_zero_fact_lookup_and_retrieved_passage_open_the_original(collection):
    page = collection
    page.route(
        f"**/memories?*source_id={SOURCE}",
        lambda r: r.fulfill(json={"items": [], "total": 0, "next_after": None}),
    )
    page.route(f"**/evidence/{SOURCE}", lambda r: r.fulfill(json=original()))
    page.locator("#memory-id").fill(SOURCE)
    page.locator("#memory-id").press("Enter")
    page.get_by_role("button", name="View original evidence").click()
    message = page.get_by_text("车票 <b>north</b> by train", exact=True)
    message.wait_for()
    page.keyboard.press("Escape")
    passage = {
        "kind": "passage",
        "unit_id": "p2",
        "text": "On the train",
        "citations": [{"source_id": SOURCE, "source_version": 2, "message_index": 1}],
    }
    page.route(
        "**/v1/recall",
        lambda r: r.fulfill(
            json={"items": [passage], "context": "On the train", "context_tokens": 3}
        ),
    )
    page.locator('[data-view="retrieve"]').click()
    page.locator("#query").fill("train")
    page.locator("#query").press("Enter")
    page.locator("#item-list .list-item").click()
    page.get_by_role("button", name="Inspect source", exact=True).click()
    message.wait_for()
    assert message.bounding_box()["y"] < page.viewport_size["height"]


def test_revoked_read_discards_already_open_source_and_list(collection):
    page = collection

    def search(route):
        if route.request.post_data_json.get("after"):
            return route.fulfill(status=404, json={"detail": {"code": "UserUnavailable"}})
        route.fulfill(json={"items": [source()], "next_after": SOURCE, "policy_epoch": 5})

    page.route("**/evidence/search", search)
    page.route(f"**/evidence/{SOURCE}", lambda r: r.fulfill(json=original()))
    page.get_by_role("button", name="Original evidence", exact=True).click()
    page.get_by_text("车票 <b>north</b>", exact=True).click()
    page.get_by_text("车票 <b>north</b> by train", exact=True).wait_for()
    page.get_by_role("button", name="Load more").click()
    page.locator("#status").get_by_text("UserUnavailable", exact=False).wait_for()
    assert "车票" not in page.locator("#item-list").text_content()
    assert "车票" not in page.locator("#detail").text_content()


@pytest.mark.parametrize("action", ["direct", "switch", "linked"])
def test_original_reader_preserves_position_across_list_reflow(collection, action):
    page = collection
    page.set_viewport_size({"width": 1440, "height": 840})
    rows = [{**source(str(i), count=1), "preview": f"Story {i} " + "word " * 39} for i in range(50)]
    page.route("**/evidence/search", lambda r: r.fulfill(json={"items": rows, "policy_epoch": 5}))
    for index in (0, 28):
        page.route(
            f"**/evidence/{index}",
            lambda r: r.fulfill(json={**original(), "source_id": r.request.url.split("/")[-1]}),
        )
    page.get_by_role("button", name="Original evidence", exact=True).click()
    if action != "direct":
        page.locator("#item-list .list-item").first.click()
        page.locator(".matched-message").wait_for()
    target = page.locator(
        "#item-list .original-link" if action == "linked" else "#item-list .list-item"
    ).nth(28)
    target.scroll_into_view_if_needed()
    before = target.bounding_box()["y"]
    assert page.locator("#item-list").evaluate("list => list.scrollTop") > 0
    target.press("Enter")
    if action == "linked":
        page.get_by_role("button", name="Back to original evidence").click()
    else:
        page.locator(".matched-message").wait_for()
        page.get_by_role("button", name="Back", exact=True).click()
    target.wait_for()
    assert target.evaluate("node => node === document.activeElement")
    assert abs(before - target.bounding_box()["y"]) < 2


@pytest.mark.parametrize("action", ["reader", "typing"])
def test_late_page_during_return_respects_the_new_focus(collection, action):
    page = collection
    pending = []
    returning = False

    def search(route):
        if route.request.post_data_json.get("after"):
            if returning:
                pending.append(route)
                return
            rows, cursor = [source("second", 1)], None
        else:
            rows, cursor = [source()], SOURCE
        route.fulfill(json={"items": rows, "next_after": cursor, "policy_epoch": 5})

    page.route("**/evidence/search", search)
    page.route(f"**/evidence/{SOURCE}", lambda r: r.fulfill(json=original()))
    page.get_by_role("button", name="Original evidence", exact=True).click()
    page.get_by_role("button", name="Load more").click()
    page.get_by_role("button", name="Linked memories (1)", exact=True).click()
    returning = True
    with page.expect_request(
        lambda r: r.url.endswith("/evidence/search") and r.post_data_json.get("after") == SOURCE
    ):
        page.get_by_role("button", name="Back to original evidence").click()
    if action == "reader":
        page.locator("#item-list .list-item").first.click()
        page.locator(".matched-message").wait_for()
        focused = page.locator("#close-memory")
    else:
        focused = page.locator("#original-query")
        focused.fill("train")
    pending[0].fulfill(json={"items": [source("second", 1)], "next_after": None, "policy_epoch": 5})
    page.get_by_role("button", name="Linked memories (1)", exact=True).wait_for()
    assert focused.evaluate("node => node === document.activeElement")
