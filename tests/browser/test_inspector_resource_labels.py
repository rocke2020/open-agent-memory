"""Resource label creation, editing and server-side filtering in real Chrome."""

import json
from urllib.parse import parse_qs, urlparse

from test_inspector_languages import inspector_browser as inspector_browser
from test_inspector_ui import stub_operator_discovery


def test_resource_labels_and_filters(inspector_browser):
    browser, url = inspector_browser
    context = browser.new_context(locale="en-US")
    page = context.new_page()
    page.set_default_timeout(3500)
    page_errors = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    calls = []
    item = {
        "resource_id": "report",
        "title": "Annual   report",
        "media_type": "text/html",
        "active_version": 1,
        "labels": ["work，研究", "annual"],
        "abstract_status": "ready",
        "passages": [],
    }

    later = {**item, "resource_id": "later", "title": "Later report", "labels": []}

    def respond(route):
        request = route.request
        parsed = urlparse(request.url)
        calls.append((request.method, parsed.path, parse_qs(parsed.query), request.post_data))
        if parsed.path.endswith("/labels"):
            selected = later if parsed.path.endswith("/later/labels") else item
            selected["labels"] = request.post_data_json["labels"]
            body = {"labels": selected["labels"]}
        elif parsed.path.endswith("/resources/later"):
            body = later
        elif parsed.path.endswith("/resources/report"):
            body = item
        elif parsed.path.endswith("/resources"):
            matches = all(
                label in item["labels"] for label in parse_qs(parsed.query).get("label", [])
            )
            rows = [later] if "after" in parse_qs(parsed.query) else [item]
            body = {
                "items": rows if matches else [],
                "next_after": "cursor-1" if not parsed.query else None,
            }
        else:
            body = {"items": [], "next_after": None}
        route.fulfill(json=body)

    page.route("**/v1/**", respond)
    stub_operator_discovery(page)
    try:
        page.goto(url)
        page.locator("#user").fill("alice")
        page.locator("#connect-form button").click()
        page.locator('[data-view="resources"]').click()
        page.locator("#load-more").click()
        page.locator('#item-list [data-unit-id="later"]').click()
        page.get_by_role("heading", name="Later report", exact=True).wait_for()
        page.get_by_label("Labels (comma-separated)", exact=True).fill("reading，笔记")
        page.get_by_role("button", name="Save labels").click()
        page.locator('#item-list [data-unit-id="later"]').get_by_text(
            "reading，笔记", exact=True
        ).wait_for()
        assert later["labels"] == ["reading，笔记"]
        assert page.locator("#detail h3").inner_text() == "Later report"
        assert any(query.get("after") == ["cursor-1"] for _, _, query, _ in calls)
        page.get_by_label("Filter labels (comma-separated)").fill("work，研究, annual")
        content_or_passage = page.get_by_label("Passage text or ID", exact=True)
        content_or_passage.fill("Revenue")
        page.get_by_role("button", name="Apply filters", exact=True).click()
        page.wait_for_timeout(150)
        assert any(
            query == {"label": ["work，研究", "annual"], "q": ["Revenue"]}
            for _, path, query, _ in calls
            if path.endswith("/resources")
        )
        content_or_passage.fill(" passage:source/001+2 ")
        with page.expect_request("**/resources?*") as passage_filter:
            page.get_by_role("button", name="Apply filters", exact=True).click()
        assert parse_qs(urlparse(passage_filter.value.url).query) == {
            "label": ["work，研究", "annual"],
            "q": ["passage:source/001+2"],
        }
        page.get_by_label("Labels (comma-separated)", exact=True).wait_for()
        page.get_by_label("Labels (comma-separated)", exact=True).fill("reviewed, annual")
        with page.expect_response("**/resources/report/labels"):
            page.get_by_role("button", name="Save labels", exact=True).click()
        page.wait_for_timeout(150)
        assert item["labels"] == ["reviewed", "annual"]
        page.locator("#detail").get_by_text("No current", exact=False).wait_for()
        assert page.locator("#item-list button").count() == 0
        page.locator("#language").select_option("zh-CN")
        assert page.get_by_label("筛选标签（逗号分隔）").input_value() == "work，研究, annual"
        assert page.get_by_label("段落文本或 ID").input_value() == " passage:source/001+2 "
        page.locator("#language").select_option("en")
        page.get_by_role("button", name="Add Resource", exact=True).click()
        assert page.get_by_label("Resource ID", exact=True).count() == 0
        title = page.get_by_label("Title (optional)", exact=True)
        assert not page_errors
        assert title.evaluate("el => el === document.activeElement && !el.required")
        title.fill("  Work   notes  ")
        page.get_by_label("Original text", exact=True).fill("<p>New source</p>")
        labels = page.get_by_label("Labels (optional, comma-separated)", exact=True)
        assert not labels.evaluate("el => el.required")
        assert "，" in labels.get_attribute("placeholder")
        labels.fill(" team， 中文, team，， annual ")
        with page.expect_response("**/resources"):
            page.get_by_role("button", name="Create Resource", exact=True).click()
        posted = [
            json.loads(body)
            for method, path, _, body in calls
            if method == "POST" and path.endswith("/resources")
        ]
        assert "document_id" not in posted[-1]
        assert posted[-1]["title"] == "Work   notes"
        assert posted[-1]["labels"] == ["team", "中文", "annual"]
        page.get_by_role("button", name="Add Resource", exact=True).click()
        page.get_by_label("Original text", exact=True).fill("Content only.")
        with page.expect_request(
            lambda r: r.method == "POST" and r.url.endswith("/resources")
        ) as submission:
            page.get_by_role("button", name="Create Resource", exact=True).click()
        assert submission.value.post_data_json == {
            "input_type": "document",
            "update_mode": "replace",
            "text": "Content only.",
        }
        page.locator("#sign-out").click()
        page.locator("#user").fill("bob")
        page.locator("#connect-form button").click()
        page.locator('[data-view="resources"]').click()
        assert page.get_by_label("Filter labels (comma-separated)").input_value() == ""
        assert content_or_passage.input_value() == ""
        assert not page_errors
    finally:
        context.close()
