"""Retrieve opens the cited Resource revision using its document metadata."""

import base64
from urllib.parse import parse_qs, urlsplit

import pytest
from test_inspector_languages import inspector_browser as inspector_browser
from test_inspector_ui import playwright, stub_operator_discovery

from oam.api.app import CSP

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jMioAAAAASUVORK5CYII="
)


@pytest.mark.parametrize("kind", ["image", "paragraph", "superseded"])
def test_retrieved_resource_uses_cited_revision_and_title(inspector_browser, kind):
    browser, url = inspector_browser
    citation = {
        "source_id": "training-deck",
        "source_version": 2,
        "slide": 4,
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
        page.locator("#item-list .list-item").first.click()

        detail = page.locator("#detail")
        if kind == "superseded":
            detail.get_by_text("This item is no longer available under current policy.").wait_for()
            assert not detail.get_by_text(item["text"], exact=True).count()
        else:
            detail.get_by_role("heading", name="Training for site operators", exact=True).wait_for()
            assert detail.get_by_text("Slide", exact=True).is_visible()
            assert detail.get_by_text("4", exact=True).is_visible()
            detail.get_by_text("training-deck", exact=True).wait_for()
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
