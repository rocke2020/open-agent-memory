"""Retrieve opens the cited Resource revision using its document metadata."""

import base64
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from test_inspector_languages import inspector_browser as inspector_browser
from test_inspector_ui import playwright, stub_operator_discovery

from oam.api.app import CSP

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jMioAAAAASUVORK5CYII="
)


def test_retrieve_restores_latest_success_after_navigation_and_reload(inspector_browser):
    browser, url = inspector_browser
    queries = []
    pending_failures = []
    pending_empty_results = []
    first_text = "The greenhouse door opens toward the courtyard."

    def respond(route):
        if not route.request.url.endswith("/recall"):
            route.fulfill(json={"items": []})
            return
        query = route.request.post_data_json["query"]
        queries.append(query)
        if query == "unavailable":
            pending_failures.append(route)
            return
        if query == "no matching evidence":
            pending_empty_results.append(route)
            return
        items = (
            [{"unit_id": "greenhouse", "kind": "passage", "text": first_text, "citations": []}]
            if query == "greenhouse"
            else []
        )
        route.fulfill(
            json={
                "items": items,
                "context": first_text if items else "",
                "context_tokens": 12 if items else 0,
                "diagnostics": {"recall_level": "fast", "partial": False},
            }
        )

    with browser.new_context(locale="en-US") as context:
        page = context.new_page()
        page.set_default_timeout(3000)
        page.route("**/v1/**", respond)
        stub_operator_discovery(page)

        def connect(credential):
            page.locator("#user").fill("alice")
            page.locator("#credential").fill(credential)
            page.locator("#connect-form button").click()
            page.get_by_text("Connected.", exact=True).wait_for()

        def retrieve(query):
            page.locator("#query").fill(query)
            page.locator("#search-form button").click()

        page.goto(url)
        connect("synthetic-local-only")
        page.locator('[data-view="retrieve"]').click()
        page.locator("#recall-level").select_option("fast")
        retrieve("greenhouse")
        result = page.locator("#item-list").get_by_text(first_text, exact=True)
        result.wait_for()
        summary = page.locator("#list-summary")

        page.locator('[data-view="memories"]').click()
        page.locator('[data-view="retrieve"]').click()
        playwright.expect(result).to_be_visible(timeout=3000)
        playwright.expect(summary).to_have_text(re.compile(r"^1 shown · \d+\.\d{2}s$"))
        first_summary = summary.inner_text()
        assert page.locator("#recall-level").input_value() == "fast"

        page.reload()
        assert not result.is_visible()
        connect("synthetic-other-credential")
        assert not result.is_visible()
        page.locator("#sign-out").click()
        connect("synthetic-local-only")
        playwright.expect(result).to_be_visible()
        assert summary.inner_text() == first_summary
        assert page.locator("#query").input_value() == "greenhouse"
        assert page.locator("#recall-level").input_value() == "fast"
        result.click()
        page.locator("#detail").get_by_text(first_text, exact=True).wait_for()

        with page.expect_request("**/v1/recall"):
            retrieve("unavailable")
        assert result.is_visible()
        assert summary.inner_text() == first_summary
        page.locator('[data-view="memories"]').click()
        page.locator('[data-view="retrieve"]').click()
        pending_failures[0].fulfill(status=503, json={"detail": {"code": "RecallUnavailable"}})
        page.get_by_text("Retrieval is currently unavailable (RecallUnavailable).").wait_for()
        assert result.is_visible()
        assert summary.inner_text() == first_summary

        page.locator("#recall-level").select_option("")
        with page.expect_request("**/v1/recall"):
            retrieve("no matching evidence")
        page.locator('[data-view="home"]').click()
        playwright.expect(page.locator("#status")).to_be_empty()
        with page.expect_response("**/v1/recall") as emptied:
            pending_empty_results[0].fulfill(json={"items": [], "context": "", "context_tokens": 0})
        emptied.value.finished()
        page.locator('[data-view="retrieve"]').click()
        playwright.expect(summary).to_have_text(re.compile(r"^0 shown · \d+\.\d{2}s$"))
        empty_summary = summary.inner_text()
        page.reload()
        connect("synthetic-local-only")
        assert summary.inner_text() == empty_summary
        assert not result.is_visible()
        assert page.locator("#query").input_value() == "no matching evidence"
        assert page.locator("#recall-level").input_value() == ""
        assert queries == ["greenhouse", "unavailable", "no matching evidence"]

        page.evaluate("""() => {
            const save = Storage.prototype.setItem;
            Storage.prototype.setItem = function (key, value) {
                if (key.startsWith("oam-inspector-retrieval:")) {
                    throw new DOMException("Storage quota exhausted", "QuotaExceededError");
                }
                return save.call(this, key, value);
            };
        }""")
        retrieve("greenhouse")
        playwright.expect(result).to_be_visible()
        page.reload()
        connect("synthetic-local-only")
        assert page.locator("#query").input_value() == ""
        playwright.expect(summary).to_be_empty()


def test_retrieve_shows_first_ten_and_expands_without_another_search(inspector_browser):
    browser, url = inspector_browser
    items = [
        {"unit_id": f"passage-{i}", "kind": "passage", "text": f"Cited result {i}", "citations": []}
        for i in range(1, 13)
    ]
    queries = []

    def respond(route):
        if not route.request.url.endswith("/recall"):
            route.fulfill(json={"items": []})
            return
        queries.append(route.request.post_data_json["query"])
        results = items if len(queries) == 1 else items[:1]
        route.fulfill(json={"items": results, "context": "Server context", "context_tokens": 2})

    with browser.new_context(locale="en-US") as context:
        page = context.new_page()
        page.set_default_timeout(3000)
        page.route("**/v1/**", respond)
        stub_operator_discovery(page)
        page.goto(url)
        page.locator("#user").fill("alice")
        page.locator("#connect-form button").click()
        page.locator('[data-view="retrieve"]').click()
        page.locator("#query").fill("broad query")
        page.locator("#search-form button").click()

        rows = page.locator("#item-list .list-item")
        summary = page.locator("#list-summary")
        more = page.get_by_role("button", name="Load more", exact=True)
        playwright.expect(rows).to_have_count(10, timeout=3000)
        playwright.expect(rows.last).to_contain_text("Cited result 10")
        playwright.expect(summary).to_contain_text("10 of 12 shown")
        rows.first.click()
        more.press("Enter")
        playwright.expect(rows).to_have_count(12)
        playwright.expect(rows.nth(10)).to_be_focused()
        playwright.expect(rows.last).to_contain_text("Cited result 12")
        playwright.expect(page.locator("#detail").get_by_text("Cited result 1")).to_be_visible()
        playwright.expect(more).to_be_hidden()
        assert queries == ["broad query"]

        page.locator("#query").fill("narrow query")
        page.locator("#search-form button").click()
        playwright.expect(rows).to_have_count(1)
        playwright.expect(more).to_be_hidden()


@pytest.mark.parametrize("kind", ["image", "paragraph", "superseded"])
def test_retrieved_resource_uses_cited_revision_and_title(inspector_browser, kind):
    browser, url = inspector_browser
    citation = {
        "source_id": "training-deck",
        "source_version": 2,
        "slide": 4,
        "filename": "training.pptx",
    }
    if kind == "image":
        citation.update(asset="slide:4:image:2", image=2, content_kind="image")
    else:
        citation["block"] = "slide:4:text:1"
    item = {
        "unit_id": "retrieved-unit",
        "kind": "resource_passage",
        "origin": "evidence",
        "text": "Image in training.pptx (slide:4:image:2)"
        if kind == "image"
        else "The greenhouse door opens toward the courtyard.",
        "citations": [citation],
    }
    if kind == "paragraph":
        item["excerpt"] = {"start": 5, "end": 54, "original_length": 100}
        item["citations"].append({**citation, "block": "slide:4:text:2"})
    originals = []

    def respond(route):
        request = urlsplit(route.request.url)
        if request.path == "/v1/recall":
            route.fulfill(json={"items": [item], "context": item["text"], "context_tokens": 10})
        elif request.path == "/v1/users/alice/resources/training-deck":
            route.fulfill(
                json={
                    "resource_id": "training-deck",
                    "title": "Training for site operators",
                    "active_version": 3 if kind == "superseded" else 2,
                }
            )
        elif request.path == "/v1/users/alice/resources/training-deck/original":
            originals.append(parse_qs(request.query))
            route.fulfill(content_type="image/png", body=PNG)
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = context.new_page()
        page.set_default_timeout(3000)
        page.route("**/v1/**", respond)
        page.route(
            "**/ui/",
            lambda route: route.fulfill(
                response=route.fetch(),
                headers={"Content-Security-Policy": CSP, "Content-Type": "text/html"},
            ),
        )
        stub_operator_discovery(page)
        page.goto(url)
        page.locator("#user").fill("alice")
        page.locator("#connect-form button").click()
        page.locator('[data-view="retrieve"]').click()
        page.locator("#query").fill("greenhouse")
        page.locator("#search-form button").click()
        row = page.locator("#item-list .list-item").first
        row.click()
        playwright.expect(row).not_to_contain_text("resource_passage")
        playwright.expect(row).not_to_contain_text("retrieved-unit")
        if kind == "image":
            playwright.expect(row).to_contain_text("training.pptx")
            playwright.expect(row).not_to_contain_text("slide:4:image:2")

        detail = page.locator("#detail")
        if kind == "superseded":
            detail.get_by_text("This item is no longer available under current policy.").wait_for()
            assert not detail.get_by_text(item["text"], exact=True).count()
        else:
            detail.get_by_role("heading", name="Training for site operators", exact=True).wait_for()
            assert detail.get_by_text("Slide", exact=True).is_visible()
            assert detail.get_by_text("4", exact=True).is_visible()
            detail.get_by_text("training-deck", exact=True).wait_for()
            playwright.expect(
                detail.locator(".detail-row").filter(has_text="Passage ID")
            ).to_contain_text("retrieved-unit")
            assert not detail.get_by_text("Unavailable", exact=True).count()
            if kind == "image":
                assert detail.get_by_role("heading", name="Image", exact=True).is_visible()
                assert detail.get_by_text("slide:4:image:2", exact=True).is_visible()
                playwright.expect(detail.locator("img")).to_have_js_property(
                    "naturalWidth", 1, timeout=3000
                )
                assert originals == [{"version": ["2"], "asset": ["slide:4:image:2"]}]
            else:
                assert detail.get_by_role("heading", name="Paragraph", exact=True).is_visible()
                assert detail.get_by_text(item["text"], exact=True).is_visible()
                assert detail.get_by_text("Excerpt: characters 6–54 of 100").is_visible()
                assert detail.get_by_text("slide:4:text:1", exact=True).is_visible()
                assert detail.get_by_text("slide:4:text:2", exact=True).is_visible()
        if kind != "image":
            assert not originals


@pytest.mark.parametrize("crop_available", [True, False])
def test_retrieve_opens_cited_equation_with_full_page_fallback(inspector_browser, crop_available):
    browser, url = inspector_browser
    explanation = "The identity term preserves a direct gradient path."
    images = []

    def respond(route):
        request = urlsplit(route.request.url)
        if request.path == "/v1/recall":
            item = {
                "unit_id": "equation-hit",
                "kind": "resource_passage",
                "text": explanation,
                "citations": [
                    {
                        "source_id": "report",
                        "source_version": 2,
                        "page": 3,
                        "figure": 1,
                        "visual_kind": "equation",
                    }
                ],
            }
            route.fulfill(json={"items": [item], "context": explanation, "context_tokens": 10})
        elif request.path.endswith("/resources/report"):
            route.fulfill(
                json={
                    "resource_id": "report",
                    "title": "Technical report",
                    "page_count": 12,
                    "active_version": 2,
                    "media_type": "application/pdf",
                }
            )
        elif request.path.endswith("/pages/3/image"):
            query = parse_qs(request.query)
            images.append(query)
            if "figure" in query and not crop_available:
                route.fulfill(status=404, json={})
            else:
                route.fulfill(content_type="image/png", body=PNG)
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = context.new_page()
        page.set_default_timeout(3000)
        page.route("**/v1/**", respond)
        stub_operator_discovery(page)
        page.goto(url)
        page.locator("#user").fill("alice")
        page.locator("#connect-form button").click()
        page.locator('[data-view="retrieve"]').click()
        page.locator("#query").fill("gradient formula")
        page.locator("#search-form button").click()
        page.locator("#item-list .list-item").first.click()
        detail = page.locator("#detail")
        playwright.expect(detail.get_by_text(explanation, exact=True)).to_be_visible()
        playwright.expect(
            detail.get_by_text("Equation · Page 3 · From the original PDF")
        ).to_be_visible()
        full_page = detail.get_by_role("img", name="Original PDF page 3")
        playwright.expect(full_page).to_have_js_property("naturalWidth", 1)
        detail.get_by_role("button", name="Cited evidence").click()
        if crop_available:
            crop = detail.locator(".pdf-citation img")
            playwright.expect(crop).to_have_js_property("naturalWidth", 1)
            source = detail.locator(".pdf-citation").get_by_text("Source", exact=True)
            assert crop.bounding_box()["y"] < source.bounding_box()["y"]
        else:
            playwright.expect(
                detail.locator(".pdf-citation").get_by_text("Unavailable", exact=True)
            ).to_be_visible()
        assert images == [{"version": ["2"]}, {"version": ["2"], "figure": ["1"]}]
        detail.get_by_role("button", name="Open original page").click()
        playwright.expect(full_page).to_be_in_viewport()
