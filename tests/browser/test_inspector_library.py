"""Exercise Library browsing without opening a resource or fetching its original."""

from urllib.parse import parse_qs, urlsplit

import pytest
from test_inspector_languages import LANGUAGES
from test_inspector_languages import inspector_browser as inspector_browser
from test_inspector_ui import playwright, stub_operator_discovery


@pytest.fixture
def library(inspector_browser):
    browser, url = inspector_browser
    with browser.new_context(locale="en-US", viewport={"width": 1440, "height": 800}) as context:
        page = context.new_page()
        page.set_default_timeout(3500)
        errors, reads = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        rows = [
            {
                "title": f"Research-archive-2026-12-30-project-with-a-long-filename-{i}.pdf",
                "resource_id": f"sample-{i}",
                "media_type": "application/pdf" if i != 1 else "text/plain",
                "byte_length": 1536,
                "added_at": "2026-12-29T12:00:00Z",
                "active_version": 2,
                "passage_count": 235,
                "operation_id": f"index-{i}",
                "operation_status": "partial_failed" if i == 1 else "succeeded",
                "source_searchable": True,
                "labels": ["research", "source:upload", "~opaque:" + "z" * 80, "archived"],
            }
            for i in range(7)
        ]
        rows[1]["title"] = "Revision notes.txt"

        def respond(route):
            req = urlsplit(route.request.url)
            reads.append(req.path)
            if req.path.endswith("/resources"):
                filters = parse_qs(req.query)
                after = filters.pop("after", None)
                items = rows if not filters else [] if filters.get("q") == ["absent"] else rows[1:2]
                route.fulfill(
                    json={
                        "items": items[6:] if after else items[:6],
                        "next_after": "sample-5" if not after and len(items) > 6 else None,
                        "total": len(items),
                    }
                )
            elif req.path.endswith("/sample-1/original"):
                route.fulfill(body="original", content_type="text/plain")
            elif req.path.endswith("/sample-1"):
                route.fulfill(json={**rows[1], "metadata": {"filename": "original.txt"}})
            else:
                route.fulfill(json={"items": []})

        page.route("**/v1/**", respond)
        stub_operator_discovery(page)
        page.goto(url + "?view=resources")
        page.locator("#user").fill("alice")
        page.locator("#connect-form button").click()
        page.locator("#item-list .list-item").first.wait_for()
        yield page, reads
        assert not errors


def test_library_uses_the_workspace_and_opens_only_selected_documents(library):
    page, reads = library
    table = page.locator("#item-list")
    assert page.locator(".detail-panel").is_hidden()
    assert table.bounding_box()["width"] > 1150
    last = table.locator("tbody tr").last.bounding_box()
    assert last["y"] + last["height"] <= 800
    assert table.get_by_role("columnheader", name="Passages").is_visible()
    assert not any("/resources/" in path for path in reads)
    row = table.get_by_role("row").filter(has_text="Revision notes")
    for text in ("235", "1.5 KB", "Partial failure", "research", "+2"):
        assert row.get_by_text(text, exact=True).is_visible()
    assert "~opaque" not in row.inner_text()
    row.get_by_text("+2", exact=True).click()
    assert "~opaque" in row.inner_text()
    row.locator(".list-item").press("Enter")
    page.get_by_role("heading", name="Revision notes.txt").wait_for()
    page.get_by_role("button", name="Back to Library").click()
    playwright.expect(row.locator(".list-item")).to_be_focused()
    assert page.locator(".detail-panel").is_hidden()
    with page.expect_request("**/sample-1/original?version=2"), page.expect_download() as saved:
        row.get_by_role("button", name="Download original").click()
    assert saved.value.suggested_filename == "original.txt"
    assert saved.value.path().read_bytes() == b"original"
    assert page.locator(".detail-panel").is_hidden()


def test_library_summary_counts_loaded_documents_and_all_matches(library):
    page, _ = library
    summary = page.locator("#list-summary")
    assert summary.inner_text() == "6 of 7 shown"
    page.locator("#load-more").click()
    playwright.expect(summary).to_have_text("7 of 7 shown")
    page.get_by_role("combobox", name="All types").select_option("text")
    playwright.expect(summary).to_have_text("1 of 1 shown")


def test_library_refreshes_when_matches_disappear_between_pages(library):
    page, _ = library
    page.route(
        "**/resources*",
        lambda route: route.fulfill(json={"items": [], "next_after": None, "total": 0}),
    )
    page.locator("#load-more").click()
    playwright.expect(page.locator("#list-summary")).to_have_text("0 of 0 shown")
    assert page.locator("#item-list .list-item").count() == 0
    assert "6 current resources shown" not in page.locator("#status").inner_text()


@pytest.mark.parametrize("select_during_refresh", [False, True])
def test_changed_library_total_waits_for_export_selection_to_end(library, select_during_refresh):
    page, _ = library
    toggle = page.locator("#select-originals")
    pending = []
    page.route("**/resources", pending.append)
    page.route(
        "**/resources?after=*",
        lambda route: route.fulfill(json={"items": [], "next_after": None, "total": 1}),
    )
    more = page.locator("#load-more")
    if select_during_refresh:
        with page.expect_request("**/resources"):
            more.click()
    toggle.click()
    selected = page.locator('#item-list [data-resource-id="sample-1"]')
    selected.check()
    remaining = {"resource_id": "sample-1", "title": "Revision notes.txt", "active_version": 2}
    current = {"items": [remaining], "next_after": None, "total": 1}
    if select_during_refresh:
        with page.expect_response("**/resources"):
            pending.pop().fulfill(json=current)
    else:
        more.click()
    playwright.expect(page.locator("#list-summary")).to_have_text("6 shown")
    assert selected.is_checked()
    with page.expect_request("**/resources"):
        toggle.click()
    pending.pop().fulfill(json=current)
    playwright.expect(page.locator("#list-summary")).to_have_text("1 of 1 shown")
    assert page.locator("#item-list .list-item").count() == 1


def test_combined_filters_apply_without_submit_and_clear(library):
    page, _ = library
    page.get_by_role("combobox", name="All types").select_option("text")
    page.get_by_role("combobox", name="All statuses").select_option("partial_failed")
    page.get_by_label("Filter labels (comma-separated)").fill("research, source:upload")
    query = page.get_by_label("Content or filename", exact=True)
    with page.expect_request(lambda r: "q=absent" in r.url) as request:
        query.fill("absent")
    assert parse_qs(urlsplit(request.value.url).query) == {
        "label": ["research", "source:upload"],
        "file_type": ["text"],
        "status": ["partial_failed"],
        "q": ["absent"],
    }
    page.get_by_text("No documents match these filters.").wait_for()
    assert page.locator("#list-summary").inner_text() == "0 of 0 shown"
    page.get_by_role("button", name="Clear filters").click()
    playwright.expect(page.locator("#item-list .list-item")).to_have_count(6)
    assert page.locator("#list-summary").inner_text() == "6 of 7 shown"
    assert query.input_value() == ""


def test_sidebar_and_library_fit_long_translations(library):
    page, _ = library
    for view in ["resources", "memories"]:
        page.locator(f'[data-view="{view}"]').click()
        assert page.locator(".tabs").bounding_box()["width"] <= 144
    page.locator('[data-view="resources"]').click()
    for width in [1440, 320]:
        page.set_viewport_size({"width": width, "height": 844})
        for code, _, _ in LANGUAGES:
            page.locator("#language").select_option(code)
            assert page.evaluate("""() => document.documentElement.scrollWidth === innerWidth &&
                [...document.querySelectorAll('.tabs button, #item-list, #resource-filters')]
                  .every(el => el.scrollWidth <= el.clientWidth + 1)"""), (width, code)
        page.locator("#language").select_option("en")


def test_dropped_file_is_staged_without_submission(library):
    page, _ = library
    writes = []
    page.on("request", lambda r: writes.append(r.url) if r.method == "POST" else None)
    target = page.locator(".list-panel")
    for name, field in [("notes.md", "Original file"), ("research.zip", "ZIP archive")]:
        transfer = page.evaluate_handle(
            """name => {
            const transfer = new DataTransfer();
            transfer.items.add(new File(['document'], name));
            return transfer;
        }""",
            name,
        )
        target.dispatch_event("drop", {"dataTransfer": transfer})
        staged = page.get_by_label(field, exact=True)
        staged.wait_for()
        assert staged.evaluate("el => el.files[0].name") == name
        if name.endswith(".md"):
            assert page.get_by_label("Markdown images (optional)").is_visible()
            page.get_by_role("button", name="Back to Library").click()
    assert not writes


def test_row_download_survives_opening_a_reader(library):
    page, _ = library
    held = []
    page.route("**/sample-1/original?version=2", held.append)
    row = page.get_by_role("row").filter(has_text="Revision notes")
    with page.expect_request("**/sample-1/original?version=2"):
        row.get_by_role("button", name="Download original").click()
    row.locator(".list-item").click()
    page.get_by_role("heading", name="Revision notes.txt").wait_for()
    with page.expect_download() as saved:
        held.pop().fulfill(body="original", content_type="text/plain")
    assert saved.value.suggested_filename == "original.txt"
    assert page.get_by_role("heading", name="Revision notes.txt").is_visible()


def test_row_opens_details_and_keeps_operation_status_there(library):
    page, reads = library
    row = page.get_by_role("row").filter(has_text="Revision notes")
    assert row.get_by_role("button", name="Download original").is_visible()
    assert row.get_by_role("button", name="Delete Resource").is_visible()
    assert row.get_by_role("button", name="More actions").count() == 0
    assert row.get_by_role("button", name="Operation status").count() == 0
    page.once("dialog", lambda dialog: dialog.dismiss())
    row.get_by_role("button", name="Delete Resource").click()
    assert not any("/resources/" in path for path in reads)
    assert page.locator(".detail-panel").is_hidden()
    row.get_by_text("1.5 KB", exact=True).click()
    page.get_by_role("heading", name="Revision notes.txt").wait_for()
    page.route("**/operations/index-1", lambda r: r.fulfill(json={"status": "partial"}))
    page.locator("#detail").get_by_role("button", name="Operation status").click()
    page.locator("#detail").get_by_role("heading", name="Operation index-1").wait_for()


@pytest.mark.parametrize("action", ["filter", "delete"])
def test_unrelated_list_actions_preserve_metadata_drafts(library, action):
    page, _ = library
    page.locator('[data-unit-id="sample-1"]').click()
    page.get_by_text("Edit title", exact=True).click()
    title = page.get_by_label("Resource title", exact=True)
    labels = page.get_by_label("Labels (comma-separated)", exact=True)
    title.fill("Unsaved title")
    labels.fill("unsaved, labels")
    if action == "filter":
        page.locator("#resource-filter-query").fill("absent")
        page.get_by_text("No documents match these filters.").wait_for()
    else:
        page.route(
            "**/resources/sample-0",
            lambda r: r.fulfill(
                status=202, json={"cleanup_operation_id": "cleanup", "cleanup_status": "queued"}
            ),
        )
        remaining = {"resource_id": "sample-1", "title": "Revision notes.txt", "active_version": 2}
        page.route("**/resources", lambda r: r.fulfill(json={"items": [remaining]}))
        page.once("dialog", lambda dialog: dialog.accept())
        with page.expect_request("**/resources/sample-0") as requested:
            page.locator("tbody tr").first.get_by_role("button", name="Delete Resource").click()
        assert requested.value.method == "DELETE"
        playwright.expect(page.locator("tbody tr")).to_have_count(1)
        assert page.locator('[data-unit-id="sample-1"]').get_attribute("aria-current") == "true"
    assert title.count() and title.input_value() == "Unsaved title"
    assert labels.input_value() == "unsaved, labels"


def test_filter_does_not_close_a_newer_reader(library):
    page, _ = library
    page.clock.install()
    page.clock.pause_at("2035-01-01T00:00:00Z")
    page.locator("#resource-filter-query").fill("Revision")
    page.locator('[data-unit-id="sample-1"]').click()
    heading = page.get_by_role("heading", name="Revision notes.txt")
    heading.wait_for()
    page.clock.fast_forward(500)
    playwright.expect(page.locator("#item-list .list-item")).to_have_count(1)
    assert heading.is_visible()
    page.get_by_role("button", name="Back to Library").click()
    playwright.expect(page.locator('[data-unit-id="sample-1"]')).to_be_focused()


def test_automatic_filters_preserve_add_draft(library):
    page, _ = library
    page.get_by_role("button", name="Add Resource", exact=True).click()
    page.get_by_role("combobox", name="Input", exact=True).select_option("text")
    draft = page.get_by_label("Original text", exact=True)
    draft.fill("Unsaved field notes")
    page.get_by_label("Content or filename", exact=True).fill("absent")
    page.get_by_text("No documents match these filters.").wait_for()
    assert draft.count() == 1
    assert draft.input_value() == "Unsaved field notes"


def test_library_searchability_uses_the_selected_language(library):
    page, _ = library
    page.locator('[data-unit-id="sample-1"]').click()
    detail = page.locator("#detail .detail-row").filter(has_text="Searchable")
    detail.wait_for()
    for code, _, _ in LANGUAGES:
        page.locator("#language").select_option(code)
        if code != "en":
            assert not page.locator("#detail").get_by_text("Indexing", exact=True).count(), code


def test_delayed_row_delete_keeps_new_reader_and_removes_excluded_row(library):
    page, _ = library
    pending = []
    page.route("**/resources/sample-0", pending.append)
    remaining = {"resource_id": "sample-1", "title": "Revision notes.txt", "active_version": 2}
    page.route("**/resources", lambda r: r.fulfill(json={"items": [remaining]}))
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_request("**/resources/sample-0"):
        page.locator("tbody tr").first.get_by_role("button", name="Delete Resource").click()
    page.locator('[data-unit-id="sample-1"]').click()
    heading = page.get_by_role("heading", name="Revision notes.txt")
    heading.wait_for()
    pending.pop().fulfill(
        status=202, json={"cleanup_operation_id": "cleanup", "cleanup_status": "queued"}
    )
    playwright.expect(page.locator("#status")).to_contain_text("Cleanup operation cleanup")
    playwright.expect(page.locator('[data-unit-id="sample-0"]')).to_have_count(0)
    assert heading.is_visible()
    assert page.locator('[data-unit-id="sample-1"]').get_attribute("aria-current") == "true"
