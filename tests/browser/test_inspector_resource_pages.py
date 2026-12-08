"""Browse an indexed PDF or presentation by its physical page number."""

from urllib.parse import urlsplit

import pytest
from test_inspector_languages import inspector_browser as inspector_browser
from test_inspector_ui import playwright, stub_operator_discovery


@pytest.mark.parametrize(
    ("media_type", "locator_key", "label"),
    [
        ("application/pdf", "page", "Page"),
        ("application/vnd.ms-powerpoint", "slide", "Slide"),
    ],
)
def test_resource_details_filter_by_physical_number(
    inspector_browser, media_type, locator_key, label
):
    browser, url = inspector_browser
    resource = {
        "resource_id": "handbook",
        "title": "Operations handbook",
        "active_version": 1,
        "media_type": media_type,
        "abstract_status": "current",
    }
    first = {"passage_id": "z", "locator": {locator_key: 2}, "text": "Safety checklist"}
    second = {"passage_id": "a", "locator": {locator_key: 10}, "text": "Maintenance"}
    later = [
        {"passage_id": "y", "locator": {locator_key: 21}, "text": "Emergency procedure"},
        {"passage_id": "b", "locator": {locator_key: 21}, "text": "Contact information"},
    ]

    def respond(route):
        request = urlsplit(route.request.url)
        if request.path.endswith("/resources"):
            # The original can be revised after the browser loads the collection.
            body = {"items": [{**resource, "active_version": 0, "media_type": "text/plain"}]}
        elif request.path.endswith("/resources/handbook"):
            preview = request.query in {"", "include_page_count=true"}
            body = {
                **resource,
                "passages": [first, second]
                if preview
                else later
                if request.query == "page=21"
                else [],
                "passages_truncated": preview,
            }
            if request.query == "include_page_count=true":
                body["page_count"] = 24
        else:
            body = {"items": []}
        route.fulfill(json=body)

    with browser.new_context(locale="en-US", viewport={"width": 390, "height": 844}) as context:
        page = context.new_page()
        page.set_default_timeout(3000)
        page.route("**/v1/**", respond)
        stub_operator_discovery(page)
        page.goto(url)
        page.locator("#user").fill("alice")
        page.get_by_role("button", name="Connect", exact=True).click()
        page.locator('[data-view="resources"]').click()
        page.locator('#item-list [data-unit-id="handbook"]').click()

        details = page.locator("#detail")
        playwright.expect(details.get_by_text("Maintenance", exact=True)).to_be_visible()
        total = details.get_by_text(f"Total {label.lower()}s", exact=True).locator("..").last
        playwright.expect(total).to_contain_text("24")
        headings = details.get_by_role("heading", name=f"{label} ", exact=False)
        playwright.expect(headings).to_have_text([f"{label} 2", f"{label} 10"])
        number = details.get_by_role("spinbutton", name=label, exact=True)
        number.fill("2.1e1")
        number.press("Enter")
        playwright.expect(headings).to_have_text([f"{label} 21"])
        playwright.expect(details.locator(".citation .source-text")).to_have_text(
            ["Emergency procedure", "Contact information"]
        )
        playwright.expect(total).to_contain_text("24")

        number.fill("22")
        details.get_by_role("button", name="Apply filters", exact=True).click()
        playwright.expect(details.get_by_text("No matching items.")).to_be_visible()
        playwright.expect(details.locator(".citation")).to_have_count(0)

        details.get_by_role("button", name="All", exact=True).click()
        playwright.expect(headings).to_have_text([f"{label} 2", f"{label} 10"])
        playwright.expect(number).to_have_value("")
