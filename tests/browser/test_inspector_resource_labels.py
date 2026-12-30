"""Resource label creation, editing and server-side filtering in real Chrome."""

import json
from urllib.parse import parse_qs, urlparse

from test_inspector_languages import inspector_browser as inspector_browser
from test_inspector_ui import playwright, stub_operator_discovery


def test_resource_labels_and_filters(inspector_browser):
    browser, url = inspector_browser
    context = browser.new_context(locale="en-US")
    page = context.new_page()
    page.set_default_timeout(3500)
    page_errors = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    calls = []
    pending_labels = []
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
            if "weekly" in selected["labels"]:
                pending_labels.append(route)
                return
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
        page.locator("#item-list").get_by_text("reading，笔记", exact=True).wait_for()
        assert later["labels"] == ["reading，笔记"]
        assert page.locator("#detail h3").inner_text() == "Later report"
        assert any(query.get("after") == ["cursor-1"] for _, _, query, _ in calls)
        # Keep the reader open while filtering. Editing a label can add its row back.
        report = page.locator('#item-list [data-unit-id="report"]')
        report.click()
        label_filter = page.get_by_label("Filter labels (comma-separated)")
        label_filter.fill("reviewed")
        page.get_by_text("No documents match these filters.").wait_for()
        page.get_by_label("Labels (comma-separated)", exact=True).fill(
            "work，研究, annual, reviewed"
        )
        page.get_by_role("button", name="Save labels").click()
        playwright.expect(report).to_be_visible()
        assert page.locator("#detail h3").inner_text() == "Annual   report"
        # Going back during a save must still update membership without reopening Details.
        label_filter.fill("weekly")
        page.get_by_text("No documents match these filters.").wait_for()
        page.get_by_label("Labels (comma-separated)", exact=True).fill("work，研究, annual, weekly")
        with page.expect_request("**/resources/report/labels"):
            page.get_by_role("button", name="Save labels").click()
        page.get_by_role("button", name="Back to Library").click()
        pending_labels.pop().fulfill(json={"labels": item["labels"]})
        playwright.expect(report).to_be_visible()
        assert page.locator(".detail-panel").is_hidden()
        # An update that keeps this row must preserve keyboard focus after Back.
        report.click()
        page.get_by_label("Labels (comma-separated)", exact=True).fill("weekly, annual, work，研究")
        with page.expect_request("**/resources/report/labels"):
            page.get_by_role("button", name="Save labels").click()
        page.get_by_role("button", name="Back to Library").click()
        playwright.expect(report).to_be_focused()
        pending_labels.pop().fulfill(json={"labels": item["labels"]})
        page.locator("#item-list").get_by_text("weekly", exact=True).wait_for()
        playwright.expect(report).to_be_focused()
        label_filter.fill("work，研究, annual")
        resource_filter = page.get_by_label("Content or filename", exact=True)
        resource_filter.fill("Revenue")
        page.get_by_role("button", name="Apply filters", exact=True).click()
        page.wait_for_timeout(150)
        assert any(
            query == {"label": ["work，研究", "annual"], "q": ["Revenue"]}
            for _, path, query, _ in calls
            if path.endswith("/resources")
        )
        resource_filter.fill(" Annual report + appendix.pdf ")
        with page.expect_request("**/resources?*") as filename_filter:
            page.get_by_role("button", name="Apply filters", exact=True).click()
        assert parse_qs(urlparse(filename_filter.value.url).query) == {
            "label": ["work，研究", "annual"],
            "q": ["Annual report + appendix.pdf"],
        }
        page.locator('#item-list [data-unit-id="report"]').click()
        page.get_by_label("Labels (comma-separated)", exact=True).wait_for()
        page.get_by_label("Labels (comma-separated)", exact=True).fill("reviewed, annual")
        with page.expect_response("**/resources/report/labels"):
            page.get_by_role("button", name="Save labels", exact=True).click()
        page.wait_for_timeout(150)
        assert item["labels"] == ["reviewed", "annual"]
        page.locator("#item-list").get_by_text("No documents match", exact=False).wait_for()
        assert page.locator("#item-list button").count() == 0
        page.locator("#language").select_option("zh-CN")
        assert page.get_by_label("筛选标签（逗号分隔）").input_value() == "work，研究, annual"
        assert page.get_by_label("内容或文件名").input_value() == (" Annual report + appendix.pdf ")
        page.locator("#language").select_option("en")
        page.get_by_role("button", name="Add Resource", exact=True).click()
        assert page.get_by_label("Resource ID", exact=True).count() == 0
        title = page.get_by_label("Title (optional)", exact=True)
        assert not page_errors
        assert title.evaluate("el => el === document.activeElement && !el.required")
        title.fill("  Work   notes  ")
        page.get_by_role("combobox", name="Input", exact=True).select_option("text")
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
        page.get_by_role("combobox", name="Input", exact=True).select_option("text")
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
        assert resource_filter.input_value() == ""
        assert not page_errors
    finally:
        context.close()


def test_label_save_during_filter_load_discards_the_old_page(inspector_browser):
    browser, url = inspector_browser
    row = {"resource_id": "a", "title": "Report", "media_type": "text/plain", "active_version": 1}
    with browser.new_context(locale="en-US") as context:
        page = context.new_page()
        page.set_default_timeout(3500)
        page.route("**/v1/**", lambda r: r.fulfill(json={"items": []}))
        stub_operator_discovery(page)
        page.route("**/resources", lambda r: r.fulfill(json={"items": [row]}))
        page.route("**/resources/a?*", lambda r: r.fulfill(json=row))
        saved, pending = [], []
        page.route("**/resources/a/labels", saved.append)
        page.route(
            "**/resources?q=Report",
            lambda r: r.fulfill(json={"items": [{**row, "labels": ["new"]}]}),
        )
        page.route("**/resources?q=Report", pending.append, times=1)
        page.goto(url + "?view=resources")
        page.locator("#user").fill("alice")
        page.locator("#connect-form button").click()
        page.locator('#item-list [data-unit-id="a"]').click()
        page.get_by_label("Labels (comma-separated)", exact=True).fill("new")
        with page.expect_request("**/resources/a/labels"):
            page.get_by_role("button", name="Save labels").click()
        query = page.get_by_label("Content or filename", exact=True)
        query.fill("Report")
        with page.expect_request("**/resources?q=Report"):
            query.press("Enter")
        with page.expect_response("**/resources/a/labels") as response:
            saved.pop().fulfill(json={"labels": ["new"]})
        response.value.finished()
        pending.pop().fulfill(json={"items": [{**row, "labels": ["old"]}]})
        page.locator("#item-list").get_by_text("new", exact=True).wait_for()


def test_title_edit_rechecks_library_filter_membership(inspector_browser):
    browser, url = inspector_browser
    item = {
        "resource_id": "report",
        "title": "Annual report",
        "media_type": "text/plain",
        "active_version": 1,
    }
    filename = "notes.txt"
    delayed_saves = []

    def respond(route):
        parsed = urlparse(route.request.url)
        if parsed.path.endswith("/resources/report/title"):
            item["title"] = route.request.post_data_json["title"]
            if item["title"] == "Final title":
                delayed_saves.append(route)
                return
            body = {"title": item["title"]}
        elif parsed.path.endswith("/resources/report"):
            body = item
        elif parsed.path.endswith("/resources"):
            query = parse_qs(parsed.query).get("q", [""])[0].lower()
            body = {"items": [item] if query in item["title"].lower() or query in filename else []}
        else:
            body = {"items": []}
        route.fulfill(json=body)

    with browser.new_context(locale="en-US") as context:
        page = context.new_page()
        page.set_default_timeout(3500)
        page.route("**/v1/**", respond)
        stub_operator_discovery(page)
        page.goto(url)
        page.locator("#user").fill("alice")
        page.locator("#connect-form button").click()
        page.locator('[data-view="resources"]').click()
        query = page.get_by_label("Content or filename", exact=True)
        report = page.locator('#item-list [data-unit-id="report"]')
        title_editor = page.locator("#detail .resource-title-editor")

        report.click()
        labels = page.get_by_label("Labels (comma-separated)", exact=True)
        labels.fill("unsaved")
        query.fill("unmatched")
        page.get_by_text("No documents match these filters.").wait_for()
        title_editor.get_by_text("Edit title", exact=True).click()
        title_editor.get_by_label("Resource title").fill("Annual report 2026")
        with page.expect_response("**/resources?q=unmatched"):
            title_editor.get_by_role("button", name="Save title").click()
        playwright.expect(labels).to_have_value("unsaved")
        query.fill("annual")
        query.press("Enter")
        report.click()
        title_editor.get_by_text("Edit title", exact=True).click()
        title_editor.get_by_label("Resource title").fill("Quarterly report")
        title_editor.get_by_role("button", name="Save title").click()
        playwright.expect(report).to_have_count(0)

        query.fill(filename)
        query.press("Enter")
        report.click()
        title_editor.get_by_text("Edit title", exact=True).click()
        title_editor.get_by_label("Resource title").fill("Budget review")
        title_editor.get_by_role("button", name="Save title").click()
        playwright.expect(report).to_contain_text("Budget review")

        query.fill("budget")
        query.press("Enter")
        report.click()
        title_editor.get_by_text("Edit title", exact=True).click()
        title_editor.get_by_label("Resource title").fill("Final title")
        with page.expect_request("**/resources/report/title"):
            title_editor.get_by_role("button", name="Save title").click()
        page.get_by_role("button", name="Add Resource", exact=True).click()
        page.get_by_role("combobox", name="Input", exact=True).select_option("text")
        draft = page.get_by_label("Original text", exact=True)
        draft.fill("Unsaved notes")
        [delayed] = delayed_saves
        delayed.fulfill(json={"title": "Final title"})
        playwright.expect(report).to_have_count(0)
        playwright.expect(draft).to_have_value("Unsaved notes")
