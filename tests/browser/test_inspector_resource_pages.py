"""Read Resource details and browse indexed passages by physical page number."""

from urllib.parse import parse_qs, urlsplit

import pytest
from test_inspector_languages import inspector_browser as inspector_browser
from test_inspector_retrieved_resources import PNG
from test_inspector_ui import playwright, stub_operator_discovery


def test_resource_details_show_content_before_management_and_metadata(inspector_browser):
    browser, url = inspector_browser
    resource = {
        "resource_id": "digest",
        "title": "Daily digest",
        "media_type": "text/plain",
        "active_version": 1,
        "byte_length": 5509,
        "sha256": "a" * 64,
        "operation_status": "succeeded",
        "abstract_status": "current",
        "abstract": "The digest covers this week's releases.",
        "passages": [
            {"text": "The first release shipped on Monday.", "locator": {"block": "text:0"}}
        ],
    }

    def respond(route):
        path = urlsplit(route.request.url).path
        if path.endswith("/resources/digest"):
            body = resource
        else:
            body = {"items": [resource] if path.endswith("/resources") else []}
        route.fulfill(json=body)

    with browser.new_context(locale="en-US", viewport={"width": 390, "height": 844}) as context:
        page = context.new_page()
        page.route("**/v1/**", respond)
        stub_operator_discovery(page)
        page.goto(url)
        page.locator("#user").fill("alice")
        page.get_by_role("button", name="Connect", exact=True).click()
        page.locator('[data-view="resources"]').click()
        page.locator('#item-list [data-unit-id="digest"]').click()

        detail = page.locator("#detail")
        passage = detail.get_by_text("The first release shipped on Monday.", exact=True)
        playwright.expect(passage).to_be_visible()
        labels = detail.get_by_role("textbox", name="Labels (comma-separated)")
        save = detail.get_by_role("button", name="Save labels")
        assert labels.bounding_box()["y"] == save.bounding_box()["y"], "Keep Save beside the input"

        page.set_viewport_size({"width": 1440, "height": 900})
        label = detail.get_by_text("Labels (comma-separated)", exact=True).bounding_box()
        field = labels.bounding_box()
        assert field["y"] <= label["y"] < field["y"] + field["height"]
        reading_order = [
            detail.get_by_role("heading", name="Daily digest"),
            detail.get_by_text("The digest covers this week's releases.", exact=True),
            passage,
            detail.get_by_text("Locator", exact=True),
            detail.get_by_role("button", name="Inspect original"),
            save,
            detail.get_by_text("text/plain", exact=True),
            detail.get_by_text("SHA-256", exact=True),
            detail.get_by_text("current", exact=True),
        ]
        offsets = [node.bounding_box()["y"] for node in reading_order]
        assert offsets == sorted(offsets), "Put reading content before metadata and controls"
        playwright.expect(detail.get_by_text("Original bytes", exact=True)).to_have_count(0)

        page.set_viewport_size({"width": 320, "height": 844})
        page.locator("#language").select_option("fr")
        assert detail.get_by_role("textbox").bounding_box()["width"] >= 100


@pytest.mark.parametrize(
    ("media_type", "filename", "asset", "location"),
    [
        (
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "training.pptx",
            "slide:2:image:2",
            {"slide": 2, "image": 2},
        ),
        ("image/png", "diagram.png", "image:0001", {"image": 1}),
    ],
    ids=["presentation", "image-resource"],
)
def test_resource_details_preview_cited_image_before_download(
    inspector_browser, media_type, filename, asset, location
):
    browser, url = inspector_browser
    image_path = "/v1/users/alice/resources/sample/original"
    credential = "browser-test-key"
    caption = f"Image in {filename} ({asset})"
    text_passage = {"text": "Training agenda", "locator": {"slide": 1, "block": "slide:1:text:1"}}
    resource = {
        "resource_id": "sample",
        "title": "Training material",
        "media_type": media_type,
        "active_version": 3,
        "passages": [
            {
                "text": caption,
                "locator": {**location, "asset": asset, "content_kind": "image"},
            },
        ],
    }
    if "slide" in location:
        resource["page_count"] = 2
        resource["passages"].insert(0, text_passage)

    def respond(route):
        request = urlsplit(route.request.url)
        if request.path == image_path:
            if (
                parse_qs(request.query) == {"version": ["3"], "asset": [asset]}
                and route.request.headers.get("authorization") == f"Bearer {credential}"
            ):
                route.fulfill(content_type="image/png", body=PNG)
            else:
                route.fulfill(status=404)
        elif request.path.endswith("/resources/sample"):
            body = resource
            if request.query == "page=1":
                body = {**resource, "passages": [text_passage]}
            route.fulfill(json=body)
        else:
            route.fulfill(json={"items": [resource] if request.path.endswith("/resources") else []})

    with browser.new_context(locale="en-US", viewport={"width": 390, "height": 844}) as context:
        page = context.new_page()
        page.set_default_timeout(3000)
        page.route("**/v1/**", respond)
        stub_operator_discovery(page)
        page.goto(url)
        page.locator("#user").fill("alice")
        page.locator("#credential").fill(credential)
        page.get_by_role("button", name="Connect", exact=True).click()
        page.locator('[data-view="resources"]').click()
        page.locator('#item-list [data-unit-id="sample"]').click()

        detail = page.locator("#detail")
        download = detail.get_by_role("button", name="Download cited image", exact=True)
        download.scroll_into_view_if_needed()
        preview = detail.get_by_role("img", name=caption, exact=True)
        playwright.expect(preview).to_have_js_property("naturalWidth", 1, timeout=3000)
        assert preview.bounding_box()["y"] < download.bounding_box()["y"]
        with page.expect_download() as downloaded:
            download.click()
        assert downloaded.value.path().read_bytes() == PNG

        if "slide" in location:
            number = detail.get_by_role("spinbutton", name="Slide", exact=True)
            number.fill("1")
            number.press("Enter")
            playwright.expect(detail.get_by_text("Training agenda", exact=True)).to_be_visible()
            playwright.expect(preview).to_have_count(0)
            detail.get_by_role("button", name="All", exact=True).click()
            download.scroll_into_view_if_needed()
            playwright.expect(preview).to_have_js_property("naturalWidth", 1, timeout=3000)


@pytest.mark.parametrize("markdown", [False, True], ids=["image", "markdown"])
def test_canceled_image_preview_does_not_lock_shared_collection(inspector_browser, markdown):
    browser, url = inspector_browser
    resource = {
        "resource_id": "sample",
        "title": "Figure collection",
        "media_type": "image/png",
        "active_version": 3,
        "passages": [{"text": "An image", "locator": {"asset": "image:0001"}}],
    }
    if markdown:
        resource.update(
            media_type="text/plain",
            markdown_images=["figure.png"],
            passages=[{"text": "![An image](figure.png)", "locator": {"block": "text:0"}}],
        )

    def respond(route):
        path = urlsplit(route.request.url).path
        if path == "/v1/capabilities":
            route.fulfill(json={"auth_mode": "shared_key"})
        elif path == "/v1/users":
            route.fulfill(json={"items": [{"user_id": "alice"}], "total": 1})
        elif path.endswith("/resources/sample/original"):
            route.fulfill(status=401, json={"detail": {"code": "AuthenticationFailed"}})
        elif path.endswith("/resources/sample"):
            route.fulfill(json=resource)
        else:
            route.fulfill(json={"items": [resource] if path.endswith("/resources") else []})

    with browser.new_context(locale="en-US", viewport={"width": 1440, "height": 900}) as context:
        page = context.new_page()
        page.set_default_timeout(3000)
        page.add_init_script("""(() => {
          const fetch = window.fetch.bind(window);
          window.fetch = async (url, options) => {
            const response = await fetch(url, options);
            if (response.status === 401 && url.includes('/resources/sample/original?')) {
              response.json = () => new Promise((_, reject) => {
                window.previewReadingError = true;
                options.signal.addEventListener('abort', () => {
                  window.previewAborted = true;
                  reject(options.signal.reason);
                }, { once: true });
              });
            }
            return response;
          };
        })()""")
        page.route("**/v1/**", respond)
        page.goto(url)
        page.get_by_label("Shared API key", exact=True).fill("root-fixture")
        page.get_by_role("button", name="Unlock collections", exact=True).click()
        page.get_by_role("button", name="alice", exact=True).click()
        page.get_by_role("button", name="Library", exact=True).click()
        page.locator("#item-list .list-item").click()
        page.wait_for_function("window.previewReadingError === true")
        page.locator('[data-view="memories"]').click()
        page.wait_for_function("window.previewAborted === true")
        playwright.expect(page.locator("#workspace")).to_be_visible()


def test_markdown_reader_keeps_inline_assets_when_pdf_crops_are_supported(inspector_browser):
    browser, url = inspector_browser
    resource = {
        "resource_id": "sample",
        "title": "Illustrated note",
        "media_type": "text/plain",
        "active_version": 1,
        "markdown_images": ["fig/diagram.png"],
        "passages": [],
    }

    def respond(route):
        request = urlsplit(route.request.url)
        if request.path.endswith("/sample/original"):
            if parse_qs(request.query).get("asset") == ["markdown:fig/diagram.png"]:
                route.fulfill(content_type="image/png", body=PNG)
            else:
                route.fulfill(
                    content_type="text/plain",
                    body="Supporting prose.\n\n![Diagram](fig/diagram.png)",
                )
        elif request.path.endswith("/resources/sample"):
            route.fulfill(json=resource)
        else:
            route.fulfill(json={"items": [resource] if request.path.endswith("/resources") else []})

    with browser.new_context(locale="en-US") as context:
        page = context.new_page()
        page.route("**/v1/**", respond)
        page.goto(url)
        page.locator("#user").fill("alice")
        page.locator("#connect-form button").click()
        page.locator('[data-view="resources"]').click()
        page.locator("#item-list .list-item").click()
        detail = page.locator("#detail")
        playwright.expect(detail.get_by_text("Supporting prose.", exact=True)).to_be_visible()
        playwright.expect(detail.get_by_alt_text("Diagram", exact=True)).to_have_js_property(
            "naturalWidth", 1
        )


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
        elif request.path.endswith("/pages/1"):
            body = {
                "resource_id": "handbook",
                "version": 1,
                "page": 1,
                "page_count": 24,
                "method": "local",
                "state": "no_text",
            }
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
        if media_type == "application/pdf":
            details.get_by_role("button", name="Details", exact=True).click()
            details.get_by_text("Extracted passages", exact=True).click()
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


def test_markdown_reader_shows_retained_images_in_source_order_only(inspector_browser):
    browser, url = inspector_browser
    resource = {
        "resource_id": "story",
        "title": "Story",
        "media_type": "text/plain",
        "active_version": 2,
        "markdown_images": ["图.png", "pics/a b(1).png"],
        "passages": [{"text": "Extracted passage", "locator": {"block": "text:0"}}],
    }
    original = (
        "# Start\n\n![First](./图.png)\n\nMiddle\n\n![Second](pics/a%20b(1).png)\n\n"
        "![Again](图.png) End <img src=x> ![Remote](https://example.invalid/x.png)\n\n`![Code](图.png)`"
    )
    images = []

    def respond(route):
        request = urlsplit(route.request.url)
        if request.path.endswith("/resources/story/original"):
            params = parse_qs(request.query)
            if (
                params.get("version") != ["2"]
                or route.request.headers.get("authorization") != "Bearer test"
            ):
                return route.fulfill(status=404)
            if "asset" not in params:
                return route.fulfill(content_type="text/plain", body=original)
            images.append(params["asset"][0])
            return route.fulfill(content_type="image/png", body=PNG)
        if request.path.endswith("/resources/story"):
            return route.fulfill(json=resource)
        route.fulfill(json={"items": [resource] if request.path.endswith("/resources") else []})

    with browser.new_context(locale="en-US", viewport={"width": 390, "height": 844}) as context:
        page = context.new_page()
        page.route("**/v1/**", respond)
        stub_operator_discovery(page)
        page.goto(url)
        page.locator("#user").fill("alice")
        page.locator("#credential").fill("test")
        page.get_by_role("button", name="Connect", exact=True).click()
        page.locator('[data-view="resources"]').click()
        page.locator("#item-list .list-item").click()
        detail = page.locator("#detail")
        # Images load as the reader enters the viewport on narrow screens.
        detail.get_by_role("article").scroll_into_view_if_needed()
        first = detail.get_by_role("img", name="First")
        second = detail.get_by_role("img", name="Second")
        for image in [first, second]:
            playwright.expect(image).to_have_js_property("naturalWidth", 1, timeout=3000)
        assert (
            first.bounding_box()["y"]
            < detail.get_by_text("Middle", exact=True).bounding_box()["y"]
            < second.bounding_box()["y"]
        )
        again = detail.get_by_role("img", name="Again")
        playwright.expect(again).to_have_js_property("naturalWidth", 1)
        assert again.get_attribute("src") == first.get_attribute("src")
        assert detail.locator("img").count() == 3
        assert sorted(images) == ["markdown:pics/a b(1).png", "markdown:图.png"]
        detail.get_by_role("button", name="Inspect original").click()
        playwright.expect(detail.locator("pre.original-preview")).to_have_text(original)


@pytest.fixture
def upload_form(inspector_browser, request):
    browser, url = inspector_browser
    writes = []

    def respond(route):
        if route.request.method == "POST":
            writes.append(route.request.post_data_buffer)
            route.fulfill(status=202, json={"operation_id": "op", "revision": 1})
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = context.new_page()
        page.route("**/v1/**", respond)
        stub_operator_discovery(page)
        if request.param == "unavailable":
            page.route("**/v1/capabilities", lambda route: route.fulfill(status=503))
        elif request.param is not None:
            limits = {"resource": {"library_modalities": request.param}}
            page.route("**/v1/capabilities", lambda route: route.fulfill(json={"limits": limits}))
        page.goto(url)
        page.locator("#user").fill("alice")
        page.get_by_role("button", name="Connect", exact=True).click()
        page.locator('[data-view="resources"]').click()
        page.locator("#new-resource").click()
        page.locator("#detail select").first.select_option("file")
        yield page, writes


@pytest.mark.parametrize("upload_form", [["text"]], indirect=True)
@pytest.mark.parametrize(
    ("image_name", "image_mime", "image_bytes", "filename", "mime", "content"),
    [
        ("diagram", "image/png", PNG, "notes.txt", "text/plain", b"My notes"),
        (
            "chart.SVG",
            "application/octet-stream",
            b"<svg/>",
            "report.pdf",
            "application/pdf",
            b"%PDF-1.4",
        ),
        ("unknown", "application/octet-stream", PNG, "notes.md", "text/markdown", b"# Title"),
    ],
    ids=["image-mime", "image-suffix", "image-signature"],
)
def test_text_only_library_blocks_local_images_before_upload(
    upload_form, image_name, image_mime, image_bytes, filename, mime, content
):
    page, writes = upload_form
    picker = page.get_by_label("Original file", exact=True)
    create = page.get_by_role("button", name="Create Resource")
    picker.set_input_files({"name": image_name, "mimeType": image_mime, "buffer": image_bytes})
    create.click()
    playwright.expect(page.locator("#status")).to_contain_text("Image uploads", timeout=1500)
    assert not writes
    picker.set_input_files({"name": filename, "mimeType": mime, "buffer": content})
    playwright.expect(page.get_by_label("Markdown images (optional)")).to_be_hidden()
    create.click()
    playwright.expect(page.get_by_text("Durable operation", exact=True)).to_be_visible()
    assert len(writes) == 1
    assert f'name="original"; filename="{filename}"'.encode() in writes[0]


@pytest.mark.parametrize("upload_form", ["unavailable"], indirect=True)
def test_library_blocks_images_when_capabilities_are_unavailable(upload_form):
    page, writes = upload_form
    page.get_by_label("Original file", exact=True).set_input_files(
        {"name": "diagram.png", "mimeType": "image/png", "buffer": PNG}
    )
    page.get_by_role("button", name="Create Resource").click()
    playwright.expect(page.locator("#status")).to_contain_text("Image uploads", timeout=1500)
    assert not writes


@pytest.mark.parametrize("upload_form", [None, ["text", "image"]], indirect=True)
def test_markdown_upload_includes_selected_images(upload_form):
    page, writes = upload_form
    page.get_by_label("Original file", exact=True).set_input_files(
        {"name": "story.md", "mimeType": "text/markdown", "buffer": b"![story](story.png)"}
    )
    picker = page.get_by_label("Markdown images (optional)")
    playwright.expect(picker).to_be_visible(timeout=2000)
    picker.set_input_files({"name": "story.png", "mimeType": "image/png", "buffer": PNG})
    page.get_by_role("button", name="Create Resource").click()
    playwright.expect(page.get_by_text("Durable operation", exact=True)).to_be_visible()
    assert len(writes) == 1
    assert b'name="original"; filename="story.md"' in writes[0]
    assert b'name="image"; filename="story.png"' in writes[0] and PNG in writes[0]


@pytest.mark.parametrize("upload_form", [["text"]], indirect=True)
def test_text_only_library_blocks_image_url_before_upload(upload_form):
    page, writes = upload_form
    page.locator("#detail select").first.select_option("url")
    page.get_by_label("HTTPS URL", exact=True).fill("https://example.org/image.png")
    page.get_by_label("Declared media type").fill("image/png")
    page.get_by_role("button", name="Create Resource").click()
    playwright.expect(page.locator("#status")).to_contain_text("Image uploads", timeout=1500)
    assert not writes
