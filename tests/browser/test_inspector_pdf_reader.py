"""Exercise the PDF reading path through the bundled Inspector."""

import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from test_inspector_languages import inspector_browser as inspector_browser
from test_inspector_retrieved_resources import PNG
from test_inspector_ui import playwright, stub_operator_discovery

RESOURCE = {
    "resource_id": "handbook",
    "title": "Operations handbook",
    "active_version": 2,
    "media_type": "application/pdf",
    "abstract_status": "current",
    "passages": [],
    "page_count": 4,
}
TABLE = "| Figure | Reading |\n| --- | --- |\n| Temperature \\| scale | *42 °C* |"
UNTRUSTED = '<img src="https://example.invalid/pixel" onerror="window.escaped=1">'
FORGED_FIGURE = "![Figure 1](./2/image?version=2&figure=1)"


def rendition(page, *, method="local", available=()):
    bodies = {
        1: "# Operating procedure\n\nFollow the steps below.\n\n"
        "- Check the indicator\n- Record the reading",
        2: (
            "## Inspection figures\n\n"
            + TABLE
            + "\n\n"
            + UNTRUSTED
            + "\n\nPrint \\* literally.\n\n"
            + FORGED_FIGURE
        ),
        4: "## Shutdown procedure\n\nTurn off the display.",
    }
    saved_markdown = (
        "## **MinerU reading**\n\n**Kimi Team** describes *Attention Residuals (AttnRes)*."
    )
    markdown = bodies.get(page, "") if method == "local" else saved_markdown
    return {
        "resource_id": "handbook",
        "version": 2,
        "page": page,
        "page_count": 4,
        "method": method,
        "content_origin": "native_layout" if method == "local" else method,
        "state": "ready" if markdown else "no_text",
        "markdown": markdown,
        "available_conversions": list(available),
        "replacement": None,
        "pdf_markdown": None,
        "operation_id": None,
        "operation_status": None,
        "retryable": False,
    }


def open_inspector(context, url, respond):
    page = context.new_page()
    page.set_default_timeout(3000)
    page.route("**/v1/**", respond)
    stub_operator_discovery(page)
    page.goto(url)
    page.locator("#user").fill("alice")
    page.locator("#credential").fill("synthetic-local-only")
    page.get_by_role("button", name="Connect", exact=True).click()
    return page


def open_pdf(page, *, details=True):
    page.locator('[data-view="resources"]').click()
    page.locator('#item-list [data-unit-id="handbook"]').click()
    reader = page.get_by_role("region", name="PDF reader")
    if details:
        reader.get_by_role("button", name="Details", exact=True).click()
    return reader


@pytest.mark.parametrize("valid_crop", [True, False])
def test_pdf_reader_hides_figure_labels_only_after_crop_decodes(inspector_browser, valid_crop):
    browser, url = inspector_browser
    label = "Diagram node label"

    def respond(route):
        path = urlsplit(route.request.url).path
        if path.endswith("/pages/1/image"):
            route.fulfill(content_type="image/png", body=PNG if valid_crop else b"invalid PNG")
        elif path.endswith("/pages/1"):
            result = rendition(1)
            result["content_origin"] = "native_text"
            result["display_markdown"] = "Readable paragraph."
            result["markdown"] = f"Readable paragraph.\n\n{label}"
            result["reading_markdown"] = (
                result["markdown"] + "\n\n![Figure 1](./1/image?version=2&figure=1)"
            )
            route.fulfill(json=result)
        elif path.endswith("/resources/handbook"):
            route.fulfill(json=RESOURCE)
        elif path.endswith("/resources"):
            route.fulfill(json={"items": [RESOURCE]})
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        reader = open_pdf(page)
        playwright.expect(reader.get_by_text("Readable paragraph.")).to_be_visible()
        if valid_crop:
            playwright.expect(reader.get_by_role("img", name="Image 1")).to_have_js_property(
                "naturalWidth", 1
            )
            playwright.expect(reader.get_by_text(label)).to_have_count(0)
        else:
            playwright.expect(reader.locator("figure").get_by_text("Unavailable")).to_be_visible()
            playwright.expect(reader.get_by_text(label)).to_be_visible()


def test_pdf_reader_shows_original_for_unreliable_math_and_keeps_passages_available(
    inspector_browser,
):
    browser, url = inspector_browser
    fragment = "Saved formula fragments"
    details = {**RESOURCE, "passages": [{"text": fragment, "locator": {"page": 1}}]}

    def respond(route):
        path = urlsplit(route.request.url).path
        if path.endswith("/pages/1/image"):
            route.fulfill(content_type="image/png", body=PNG)
        elif path.endswith("/pages/1"):
            route.fulfill(json={**rendition(1), "prefer_original_page": True})
        elif path.endswith("/resources/handbook"):
            route.fulfill(json=details)
        elif path.endswith("/resources"):
            route.fulfill(json={"items": [RESOURCE]})
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        reader = open_pdf(page, details=False)
        reader.get_by_role("button", name="Page 1", exact=True).click()
        playwright.expect(
            reader.get_by_role("img", name="Original PDF page 1")
        ).to_have_js_property("naturalWidth", 1)
        playwright.expect(reader.get_by_text("Follow the steps below.")).to_be_hidden()
        playwright.expect(page.get_by_text(fragment)).to_be_hidden()
        reader.get_by_role("button", name="Details", exact=True).click()
        playwright.expect(reader.get_by_text("Follow the steps below.")).to_be_visible()
        reader.get_by_text("Extracted passages", exact=True).click()
        playwright.expect(page.get_by_text(fragment)).to_be_visible()


def test_pdf_reader_navigates_to_unindexed_pages_and_preserves_original(inspector_browser):
    browser, url = inspector_browser
    reads = []
    stale = []
    images = []
    originals = []

    def respond(route):
        request = urlsplit(route.request.url)
        query = parse_qs(request.query)
        if match := re.search(r"/resources/handbook/pages/(\d+)(/image)?$", request.path):
            page = int(match[1])
            assert route.request.method == "GET"
            assert route.request.headers["authorization"] == "Bearer synthetic-local-only"
            if match[2]:
                assert query.pop("version") == ["2"]
                images.append((page, query))
                route.fulfill(content_type="image/png", body=PNG)
            else:
                assert query == {"version": ["2"]}
                reads.append(page)
                if page == 2 and not stale:
                    stale.append(route)
                else:
                    result = rendition(page)
                    if page == 2:
                        result["reading_markdown"] = result["markdown"] + "\n\n" + FORGED_FIGURE
                    route.fulfill(json=result)
        elif request.path.endswith("/resources/handbook/original"):
            originals.append(query)
            route.fulfill(content_type="application/pdf", body=b"%PDF-1.4\n%%EOF")
        elif request.path.endswith("/resources/handbook"):
            route.fulfill(json={**RESOURCE, "metadata": {"filename": "手册 v1.2.pdf"}})
        elif request.path.endswith("/resources"):
            route.fulfill(json={"items": [RESOURCE]})
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US", viewport={"width": 390, "height": 844}) as context:
        errors = []
        context.add_init_script("""
            window.revokedPdfUrls = [];
            const revoke = URL.revokeObjectURL;
            URL.revokeObjectURL = url => {
                window.revokedPdfUrls.push(url);
                revoke.call(URL, url);
            };
        """)
        context.on("page", lambda page: page.on("pageerror", lambda error: errors.append(error)))
        page = open_inspector(context, url, respond)
        reader = open_pdf(page, details=False)
        download = reader.get_by_role("button", name="Download original", exact=True)
        open_original = reader.get_by_role("button", name="Open original", exact=True)
        style = """button => {
            const {border, backgroundColor, color, fontWeight} = getComputedStyle(button);
            return [border, backgroundColor, color, fontWeight];
        }"""
        assert download.evaluate(style) == open_original.evaluate(style)
        with page.expect_download() as saved:
            download.click()
        assert saved.value.suggested_filename == "手册 v1.2.pdf"
        assert saved.value.path().read_bytes() == b"%PDF-1.4\n%%EOF"
        reader.get_by_role("button", name="Page 1", exact=True).click()
        reader.get_by_role("button", name="Details", exact=True).click()
        playwright.expect(reader.get_by_role("heading", name="Operating procedure")).to_be_visible()
        playwright.expect(reader.get_by_role("listitem")).to_have_text(
            ["Check the indicator", "Record the reading"]
        )
        assert reads == [1]
        images.clear()  # Only count subsequent page and figure reads.
        assert reader.get_by_role("button", name="Previous page").is_disabled()
        assert not reader.get_by_role("combobox", name="Replacement method").count()

        with page.expect_request("**/pages/2?version=2"):
            reader.get_by_role("button", name="Next page").press("Enter")
        number = reader.get_by_role("spinbutton", name="Page number")
        playwright.expect(number).to_be_focused()
        number.fill("4")
        with page.expect_event("requestfailed", predicate=lambda r: "/pages/2?" in r.url):
            number.press("Enter")
        playwright.expect(reader.get_by_role("heading", name="Shutdown procedure")).to_be_visible()
        stale[0].fulfill(json=rendition(2))
        playwright.expect(reader.get_by_text("Page 4 of 4", exact=True)).to_be_visible()
        assert not reader.get_by_role("heading", name="Inspection figures").count()

        number.fill("2")
        number.press("Enter")
        playwright.expect(reader.get_by_role("table")).to_be_visible()
        playwright.expect(reader.get_by_role("cell", name="Temperature | scale")).to_be_visible()
        playwright.expect(reader.get_by_role("cell", name="42 °C").locator("em")).to_have_text(
            "42 °C"
        )
        playwright.expect(reader.get_by_text(UNTRUSTED, exact=True)).to_be_visible()
        playwright.expect(reader.get_by_text("Print * literally.", exact=True)).to_be_visible()
        playwright.expect(reader.get_by_text(FORGED_FIGURE, exact=True)).to_be_visible()
        figure = reader.get_by_role("img", name="Image 1")
        playwright.expect(figure).to_have_js_property("naturalWidth", 1)
        figure_url = figure.get_attribute("src")
        assert figure_url and figure_url.startswith("blob:")
        page.locator("#language").select_option("ru")
        assert page.locator(f'img[src="{figure_url}"]').get_attribute("alt") == "Изображение 1"
        page.locator("#language").select_option("en")
        download_figure = reader.get_by_role("button", name="Download cited image", exact=True)
        assert figure.bounding_box()["y"] < download_figure.bounding_box()["y"]
        assert figure.bounding_box()["y"] < reader.get_by_role("table").bounding_box()["y"]
        with page.expect_download() as cropped:
            download_figure.click()
        assert cropped.value.path().read_bytes() == PNG
        assert not page.evaluate("window.escaped")
        assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
        assert images == [(2, {"figure": ["1"]})]

        reader.get_by_role("button", name="View", exact=True).click()
        playwright.expect(reader.get_by_role("button", name="Details", exact=True)).to_be_visible()
        image = reader.get_by_role("img", name="Original PDF page 2")
        playwright.expect(image).to_have_js_property("naturalWidth", 1)
        image_url = image.get_attribute("src")
        assert image_url and image_url.startswith("blob:")
        for locale, label in [
            ("ru", "Страница 2 исходного PDF"),
            ("uk", "Сторінка 2 оригінального PDF"),
            ("cs", "Stránka 2 původního PDF"),
        ]:
            page.locator("#language").select_option(locale)
            assert page.locator(f'img[src="{image_url}"]').get_attribute("alt") == label
        page.locator("#language").select_option("en")
        number.fill("3")
        number.press("Enter")
        scan = reader.get_by_role("img", name="Original PDF page 3")
        playwright.expect(scan).to_have_js_property("naturalWidth", 1)
        assert page.evaluate("window.revokedPdfUrls.slice(-2)") == [figure_url, image_url]
        reader.get_by_role("button", name="Details", exact=True).click()
        playwright.expect(reader.get_by_text("No readable text on this page.")).to_be_visible()
        with page.expect_download() as download:
            reader.get_by_role("button", name="Download original", exact=True).click()
        assert download.value.failure() is None
        assert originals == [{"version": ["2"]}, {"version": ["2"]}]
        assert images == [(2, {"figure": ["1"]}), (2, {}), (3, {})]
        assert errors == []


def test_pdf_reader_cancels_original_image_on_navigation(inspector_browser):
    browser, url = inspector_browser
    pending_images = []

    def respond(route):
        request = urlsplit(route.request.url)
        if match := re.search(r"/resources/handbook/pages/(\d+)(/image)?$", request.path):
            page = int(match[1])
            assert request.query == "version=2"
            if match[2]:
                if page == 3:
                    pending_images.append(route)
                else:
                    route.fulfill(
                        content_type="image/png", body=PNG if page == 1 else b"invalid PNG"
                    )
            else:
                body = rendition(page if page != 3 else 1)
                route.fulfill(json={**body, "page": page})
        elif request.path.endswith("/resources/handbook"):
            route.fulfill(json=RESOURCE)
        else:
            route.fulfill(json={"items": [RESOURCE] if request.path.endswith("/resources") else []})

    with browser.new_context(locale="en-US", viewport={"width": 390, "height": 844}) as context:
        page = open_inspector(context, url, respond)
        reader = open_pdf(page, details=False)
        reader.get_by_role("button", name="Page 1", exact=True).click()
        image = reader.get_by_role("img", name="Original PDF page 1")
        playwright.expect(image).to_have_js_property("naturalWidth", 1)
        reader.get_by_role("button", name="Next page").click()
        playwright.expect(
            reader.get_by_text("The original page preview is unavailable.", exact=False)
        ).to_be_visible()
        with page.expect_request("**/pages/2/image?version=2"):
            reader.get_by_role("button", name="Retry").click()
        with page.expect_request("**/pages/3/image?version=2"):
            reader.get_by_role("button", name="Next page").click()
        with page.expect_event("requestfailed", predicate=lambda r: "/pages/3/image?" in r.url):
            reader.get_by_role("button", name="Next page").click()
        reader.get_by_role("button", name="Details").click()
        playwright.expect(reader.get_by_role("heading", name="Shutdown procedure")).to_be_visible()


@pytest.mark.parametrize("close_during_request", [False, True])
def test_pdf_reader_opens_versioned_original_in_native_viewer(
    inspector_browser, close_during_request
):
    browser, url = inspector_browser
    pdf = Path("conformance/fixtures/medical/bilingual/en-native.pdf").read_bytes()
    pending = []

    def respond(route):
        request = urlsplit(route.request.url)
        if request.path == "/v1/capabilities":
            route.fulfill(json={"auth_mode": "shared_key"})
        elif request.path == "/v1/users":
            route.fulfill(json={"items": [{"user_id": "alice"}], "total": 1})
        elif request.path.endswith("/resources/handbook/original"):
            assert request.query == "version=2"
            assert route.request.headers["authorization"] == "Bearer synthetic-local-only"
            if close_during_request:
                pending.append(route)
            else:
                route.fulfill(content_type="application/pdf", body=pdf)
        elif request.path.endswith("/resources/handbook/pages/1"):
            route.fulfill(json=rendition(1))
        elif request.path.endswith("/resources/handbook"):
            route.fulfill(json=RESOURCE)
        else:
            route.fulfill(json={"items": [RESOURCE] if request.path.endswith("/resources") else []})

    with browser.new_context(locale="en-US") as context:
        # The headless shell does not ship the desktop PDF viewer.
        context.add_init_script("""
          window.open = () => {
            window.originalPdfPopup = {
              opener: window,
              closed: false,
              document: document.implementation.createHTMLDocument(),
              location: { replace(url) { window.nativePdfUrl = url; } },
              close() { this.closed = true; },
            };
            return window.originalPdfPopup;
          };
        """)
        page = context.new_page()
        page.set_default_timeout(3000)
        page.route("**/v1/**", respond)
        page.goto(url)
        page.get_by_label("Shared API key", exact=True).fill("synthetic-local-only")
        page.get_by_role("button", name="Unlock collections", exact=True).click()
        page.get_by_role("button", name="alice", exact=True).click()
        reader = open_pdf(page)
        with page.expect_request("**/original?version=2"):
            reader.get_by_role("button", name="Open original", exact=True).click()
        if close_during_request:
            page.evaluate("window.originalPdfPopup.close()")
            with page.expect_response("**/original?version=2") as response:
                pending.pop().fulfill(status=401, json={"detail": {"code": "AuthenticationFailed"}})
            response.value.finished()
            page.evaluate("() => new Promise(resolve => requestAnimationFrame(resolve))")
            playwright.expect(
                reader.get_by_role("heading", name="Operating procedure")
            ).to_be_visible()
            return
        page.wait_for_function("window.nativePdfUrl?.startsWith('blob:')")
        assert page.evaluate("window.originalPdfPopup.opener === null")
        payload = page.evaluate("""async () => {
          const response = await fetch(window.nativePdfUrl);
          const bytes = [...new Uint8Array(await response.arrayBuffer())];
          return [response.headers.get('content-type'), bytes];
        }""")
        assert payload[0] == "application/pdf" and bytes(payload[1]) == pdf
        playwright.expect(reader.get_by_role("heading", name="Operating procedure")).to_be_visible()


@pytest.mark.parametrize("active_version", [2, 3])
def test_pdf_citation_opens_only_its_exact_page_and_version(inspector_browser, active_version):
    browser, url = inspector_browser
    reads = []
    pending = []
    passage = "Cited runbook passage. " * 200

    def respond(route):
        request = urlsplit(route.request.url)
        if request.path == "/v1/recall":
            route.fulfill(
                json={
                    "items": [
                        {
                            "unit_id": "cited-passage",
                            "kind": "resource_passage",
                            "origin": "evidence",
                            "text": passage,
                            "citations": [
                                {"source_id": "handbook", "source_version": 2, "page": 4}
                            ],
                        }
                    ],
                    "context": "Cited runbook passage",
                    "context_tokens": 4,
                }
            )
        elif "/pages/" in request.path:
            reads.append((request.path, request.query))
            if request.path.endswith("/image"):
                if len(reads) == 1:
                    pending.append(route)
                else:
                    route.fulfill(content_type="image/png", body=PNG)
            else:
                route.fulfill(json=rendition(4))
        elif request.path.endswith("/resources/handbook"):
            route.fulfill(json={**RESOURCE, "active_version": active_version})
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        page.locator('[data-view="retrieve"]').click()
        page.locator("#query").fill("runbook")
        page.locator("#search-form button").click()
        page.locator("#item-list .list-item").first.click()
        detail = page.locator("#detail")
        if active_version == 2:
            reader = detail.get_by_role("region", name="PDF reader")
            playwright.expect(reader.get_by_text("Page 4 of 4", exact=True)).to_be_visible()
            playwright.expect(detail.locator(".pdf-citation .source-text")).to_have_text(passage)
            # Let Chrome lay out the passage before the original image arrives.
            page.evaluate("() => new Promise(resolve => requestAnimationFrame(resolve))")
            pending.pop().fulfill(content_type="image/png", body=PNG)
            image = reader.get_by_role("img", name="Original PDF page 4")
            playwright.expect(image).to_have_js_property("naturalWidth", 1)
            assert 0 <= image.bounding_box()["y"] < 200
            assert reads == [("/v1/users/alice/resources/handbook/pages/4/image", "version=2")]
            reader.get_by_role("button", name="Details", exact=True).click()
            playwright.expect(
                reader.get_by_role("heading", name="Shutdown procedure")
            ).to_be_visible()
            assert reads[-1] == ("/v1/users/alice/resources/handbook/pages/4", "version=2")
            reader.get_by_role("button", name="All pages").click()
            playwright.expect(reader.get_by_role("button", name="Page 4")).to_be_focused()
            reader.get_by_role("button", name="Back to results").click()
            playwright.expect(page.locator("#item-list .list-item")).to_be_focused()
        else:
            detail.get_by_text("This item is no longer available under current policy.").wait_for()
            assert reads == []


def test_pdf_reader_reads_upload_method_as_it_finishes_without_starting_work(inspector_browser):
    browser, url = inspector_browser
    state = "pending"
    page_reads = []
    images = []
    writes = []

    def summary():
        return {
            "method": "mineru",
            "page_count": 4,
            "ready": 0 if state == "pending" else 1 if state == "processing" else 4,
            "pending": 4 if state == "pending" else 3 if state == "processing" else 0,
            "failed": 0,
        }

    def respond(route):
        request = urlsplit(route.request.url)
        if route.request.method != "GET":
            writes.append((route.request.method, request.path))
            route.fulfill(status=400, json={"detail": {"code": "UnexpectedWrite"}})
        elif request.path.endswith("/pages/1"):
            assert request.query == "version=2"
            page_reads.append(state)
            result = {**rendition(1, method="mineru"), "pdf_markdown": summary()}
            if state != "ready":
                result.update(
                    state="pending",
                    operation_status=state,
                    operation_id="op-upload",
                    retryable=False,
                    markdown=None,
                )
            route.fulfill(json=result)
        elif request.path.endswith("/pages/1/image"):
            images.append(request.query)
            route.fulfill(content_type="image/png", body=PNG)
        elif request.path.endswith("/resources/handbook"):
            route.fulfill(json={**RESOURCE, "pdf_markdown": summary()})
        elif request.path.endswith("/resources"):
            route.fulfill(json={"items": [RESOURCE]})
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        reader = open_pdf(page, details=False)
        reader.get_by_role("button", name="Page 1", exact=True).click()
        preview = reader.get_by_role("img", name="Original PDF page 1")
        playwright.expect(preview).to_have_js_property("naturalWidth", 1)
        reader.get_by_role("button", name="Details").click()
        images.clear()
        playwright.expect(reader.get_by_text("Reading method: MinerU")).to_be_visible()
        playwright.expect(reader.get_by_text("Waiting to process this page…")).to_be_visible()
        playwright.expect(reader.get_by_text("0 of 4 pages ready", exact=False)).to_be_visible()
        playwright.expect(preview).to_be_hidden()
        state = "processing"
        playwright.expect(reader.get_by_text("Processing this page…")).to_be_visible()
        playwright.expect(reader.get_by_text("1 of 4 pages ready", exact=False)).to_be_visible()
        state = "ready"
        playwright.expect(reader.get_by_text("4 of 4 pages ready", exact=True)).to_be_visible()
        playwright.expect(
            reader.get_by_role("heading", name="MinerU reading", exact=True)
        ).to_be_visible()
        playwright.expect(reader.locator("article strong").get_by_text("Kimi Team")).to_be_visible()
        assert page_reads == ["pending", "processing", "ready"]
        assert not images
        assert writes == []


def test_pending_pdf_page_rechecks_access_before_showing_a_completed_result(inspector_browser):
    browser, url = inspector_browser
    active_version = 2
    reads = []

    def respond(route):
        request = urlsplit(route.request.url)
        if request.path.endswith("/pages/1"):
            assert request.query == "version=2"
            reads.append(active_version)
            if active_version == 2:
                body = rendition(1, method="mineru", available=["local", "vlm", "mineru"])
                body.update(state="pending", markdown="", operation_status="processing")
                route.fulfill(json=body)
            else:
                route.fulfill(status=404, json={"detail": {"code": "SourceUnavailable"}})
        elif request.path.endswith("/pages/1/image"):
            route.fulfill(content_type="image/png", body=PNG)
        elif request.path.endswith("/resources/handbook"):
            route.fulfill(json=RESOURCE)
        elif request.path.endswith("/resources"):
            route.fulfill(json={"items": [RESOURCE]})
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        reader = open_pdf(page, details=False)
        reader.get_by_role("button", name="Page 1", exact=True).click()
        original = reader.get_by_role("img", name="Original PDF page 1")
        playwright.expect(original).to_have_js_property("naturalWidth", 1)
        url = original.get_attribute("src")
        reader.get_by_role("button", name="Details").click()
        playwright.expect(reader.get_by_text("Processing this page…")).to_be_visible()
        active_version = 3
        playwright.expect(
            page.get_by_text("This item is no longer available under current policy.")
        ).to_be_visible()
        assert reads == [2, 3]
        assert not reader.get_by_role("heading", name="MinerU reading").count()
        assert not reader.get_by_role("combobox", name="Replacement method").count()
        assert not original.count()
        assert not page.evaluate("url => fetch(url).then(r => r.ok).catch(() => false)", url)


def test_pdf_document_progress_updates_while_selected_page_is_ready(inspector_browser):
    browser, url = inspector_browser
    ready = 1
    writes = []

    def respond(route):
        request = urlsplit(route.request.url)
        if route.request.method != "GET":
            writes.append(route.request.method)
        if request.path.endswith("/pages/1"):
            body = rendition(1)
            body["pdf_markdown"] = {
                "method": "local",
                "page_count": 4,
                "ready": ready,
                "pending": 4 - ready,
                "failed": 0,
                "state": "pending" if ready < 4 else "ready",
            }
            route.fulfill(json=body)
        elif request.path.endswith("/resources/handbook"):
            route.fulfill(json=RESOURCE)
        elif request.path.endswith("/resources"):
            route.fulfill(json={"items": [RESOURCE]})
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        reader = open_pdf(page)
        heading = reader.get_by_role("heading", name="Operating procedure")
        playwright.expect(heading).to_be_visible()
        playwright.expect(reader.get_by_text("1 of 4 pages ready", exact=False)).to_be_visible()
        original_node = heading.element_handle()
        ready = 4
        playwright.expect(reader.get_by_text("4 of 4 pages ready", exact=True)).to_be_visible()
        assert original_node.evaluate("node => node.isConnected")
        assert not writes


def test_whole_pdf_submission_refreshes_the_page_open_when_the_post_finishes(inspector_browser):
    browser, url = inspector_browser
    submitted = []
    completed = False

    def respond(route):
        request = urlsplit(route.request.url)
        if request.path.endswith("/resources/handbook/conversions"):
            assert route.request.post_data_json == {"method": "mineru"}
            assert request.query == "version=2"
            submitted.append(route)
        elif match := re.search(r"/pages/(\d+)$", request.path):
            body = rendition(
                int(match[1]),
                method="mineru" if completed else "local",
                available=["local", "mineru"],
            )
            route.fulfill(json=body)
        elif request.path.endswith("/resources/handbook"):
            route.fulfill(json=RESOURCE)
        elif request.path.endswith("/resources"):
            route.fulfill(json={"items": [RESOURCE]})
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        reader = open_pdf(page)
        reader.get_by_role("combobox", name="Replacement method").select_option("mineru")
        whole = reader.get_by_role("button", name="Replace all 4 pages")
        with page.expect_request("**/resources/handbook/conversions?version=2"):
            whole.click()
        reader.get_by_role("button", name="Next page").click()
        playwright.expect(reader.get_by_role("heading", name="Inspection figures")).to_be_visible()
        playwright.expect(whole).to_be_disabled()
        completed = True
        submitted[0].fulfill(json={"state": "ready", "scope": "document", "method": "mineru"})
        playwright.expect(reader.get_by_role("heading", name="MinerU reading")).to_be_visible()
        playwright.expect(reader.get_by_text("Page 2 of 4", exact=True)).to_be_visible()
        playwright.expect(reader.get_by_role("spinbutton", name="Page number")).to_be_focused()
        assert len(submitted) == 1


@pytest.mark.parametrize("whole", [False, True])
def test_pdf_replacement_keeps_the_current_body_until_the_scoped_read_confirms_it(
    inspector_browser, whole
):
    browser, url = inspector_browser
    posts = []
    scope = "document" if whole else "page"
    ready = False

    def respond(route):
        request = urlsplit(route.request.url)
        if request.path.endswith("/conversions"):
            posts.append((request.path, request.query, route.request.post_data_json))
            assert route.request.method == "POST"
            receipt = {"state": "pending", "scope": scope, "method": "mineru"}
            if not whole:
                receipt["operation_id"] = "replace-1"
            route.fulfill(status=202, json=receipt)
        elif request.path.endswith("/pages/1"):
            assert request.query == "version=2"
            body = rendition(
                1, method="mineru" if ready else "local", available=["local", "mineru"]
            )
            if posts and not ready:
                body["replacement"] = {
                    "scope": scope,
                    "method": "mineru",
                    "state": "processing",
                    "retryable": False,
                }
                if not whole:
                    body["replacement"]["operation_id"] = "replace-1"
            route.fulfill(json=body)
        elif request.path.endswith("/resources/handbook"):
            route.fulfill(json=RESOURCE)
        elif request.path.endswith("/resources"):
            route.fulfill(json={"items": [RESOURCE]})
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        reader = open_pdf(page)
        local = reader.get_by_role("heading", name="Operating procedure")
        playwright.expect(local).to_be_visible()
        local_node = local.element_handle()
        assert posts == []

        reader.get_by_role("combobox", name="Replacement method").select_option("mineru")
        replacement = "Replace all 4 pages" if whole else "Replace this page"
        with page.expect_request("**/pages/1?version=2"):
            reader.get_by_role("button", name=replacement).click()
        playwright.expect(local).to_be_visible()
        playwright.expect(reader.get_by_text("Replacement is in progress.")).to_be_visible()
        assert local_node.evaluate("node => node.isConnected")
        reader.get_by_role("button", name="Back to Library").click()
        playwright.expect(reader).to_have_count(0)
        page.locator('#item-list [data-unit-id="handbook"]').click()
        with page.expect_request("**/pages/1?version=2"):
            reader.get_by_role("button", name="Details").click()
        playwright.expect(local).to_be_visible()

        ready = True
        playwright.expect(reader.get_by_role("heading", name="MinerU reading")).to_be_visible()
        playwright.expect(reader.get_by_text("Reading method: MinerU")).to_be_visible()
        playwright.expect(reader.locator("article strong").get_by_text("Kimi Team")).to_be_visible()
        playwright.expect(reader.locator("article em")).to_have_text(
            "Attention Residuals (AttnRes)"
        )
        assert not reader.get_by_role("button", name="Read Local").count()
        target = "/v1/users/alice/resources/handbook"
        if not whole:
            target += "/pages/1"
        assert posts == [(target + "/conversions", "version=2", {"method": "mineru"})]


@pytest.mark.parametrize("can_retry", [False, True])
def test_failed_replacement_keeps_existing_text_and_only_offers_authorized_retry(
    inspector_browser, can_retry
):
    browser, url = inspector_browser
    retries = []
    submitted = False

    def respond(route):
        nonlocal submitted
        request = urlsplit(route.request.url)
        if request.path.endswith("/pages/1/conversions"):
            submitted = True
            route.fulfill(
                json={"operation_id": "min-failed", "state": "failed", "retryable": can_retry}
            )
        elif request.path.endswith("/operations/min-failed/retry"):
            retries.append(route.request.headers.get("idempotency-key"))
            assert route.request.method == "POST"
            route.fulfill(status=201, json={"operation_id": "min-retry", "status": "pending"})
        elif request.path.endswith("/pages/1"):
            body = rendition(
                1, method="mineru" if retries else "local", available=["local", "mineru"]
            )
            if submitted and can_retry and not retries:
                body["replacement"] = {
                    "scope": "page",
                    "method": "mineru",
                    "state": "failed",
                    "retryable": can_retry,
                    "operation_id": "min-failed",
                }
            route.fulfill(json=body)
        elif request.path.endswith("/resources/handbook"):
            route.fulfill(json=RESOURCE)
        elif request.path.endswith("/resources"):
            route.fulfill(json={"items": [RESOURCE]})
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        reader = open_pdf(page)
        reader.get_by_role("combobox", name="Replacement method").select_option("mineru")
        reader.get_by_role("button", name="Replace this page").click()
        playwright.expect(reader.get_by_text("Replacement failed.", exact=True)).to_be_visible()
        playwright.expect(reader.get_by_role("heading", name="Operating procedure")).to_be_visible()
        assert reader.get_by_role("button", name="Operation status").is_visible()
        assert retries == []

        retry = reader.get_by_role("button", name="Retry replacement")
        if can_retry:
            retry.click()
            playwright.expect(reader.get_by_role("heading", name="MinerU reading")).to_be_visible()
            assert len(retries) == 1 and retries[0]
        else:
            assert retry.count() == 0


@pytest.mark.parametrize("width", [390, 1600])
def test_pdf_library_browses_physical_pages_and_restores_focus(inspector_browser, width):
    browser, url = inspector_browser
    paper = {**RESOURCE, "page_count": 21, "abstract": "Document abstract"}
    images = []
    writes = []

    def respond(route):
        request = urlsplit(route.request.url)
        if route.request.method != "GET":
            writes.append(request.path)
        if request.path.endswith("/resources"):
            route.fulfill(json={"items": [paper]})
        elif request.path.endswith("/resources/handbook"):
            route.fulfill(json=paper)
        elif match := re.search(r"/pages/(\d+)/image$", request.path):
            assert request.query == "version=2"
            assert route.request.headers["authorization"] == "Bearer synthetic-local-only"
            images.append(int(match[1]))
            route.fulfill(content_type="image/png", body=PNG)
        elif match := re.search(r"/pages/(\d+)$", request.path):
            route.fulfill(json={**rendition(int(match[1])), "page_count": 21})
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US", viewport={"width": width, "height": 900}) as context:
        page = open_inspector(context, url, respond)
        page.locator('[data-view="resources"]').click()
        query = page.locator("#resource-filter-query")
        query.fill("handbook")
        query.press("Enter")
        source = page.locator("#item-list .list-item")
        source.focus()
        scroll = page.evaluate("scrollY")
        source.press("Enter")
        reader = page.get_by_role("region", name="PDF reader")
        playwright.expect(reader.get_by_text("Pages (21)")).to_be_visible()
        playwright.expect(source).to_be_hidden()
        playwright.expect(reader.get_by_text("Document abstract")).to_be_hidden()
        tile = reader.get_by_role("button", name="Page 6", exact=True)
        playwright.expect(
            reader.get_by_role("button", name=re.compile(r"^Page \d+$"))
        ).to_have_count(21)
        playwright.expect(reader.locator("img").first).to_have_js_property("naturalWidth", 1)
        assert 1 in images and 21 not in images
        tile.press("Enter")
        image = reader.get_by_role("img", name="Original PDF page 6")
        playwright.expect(image).to_have_js_property("naturalWidth", 1)
        bounds = image.bounding_box()
        assert 0 <= bounds["y"] < 245
        assert bounds["width"] > width * 0.75
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        reader.get_by_role("button", name="Next page").press("Enter")
        playwright.expect(reader.get_by_role("img", name="Original PDF page 7")).to_be_visible()
        reader.get_by_role("button", name="All pages").press("Enter")
        current = reader.get_by_role("button", name="Page 7", exact=True)
        playwright.expect(current).to_be_focused()
        playwright.expect(current).to_have_attribute("aria-current", "page")
        playwright.expect(current).to_be_in_viewport()
        reader.get_by_role("button", name="Back to Library").press("Enter")
        playwright.expect(source).to_be_focused()
        playwright.expect(query).to_have_value("handbook")
        assert page.evaluate("scrollY") == scroll
        assert not writes


def test_pdf_grid_retries_in_place_and_cancels_reads_before_switching(inspector_browser):
    browser, url = inspector_browser
    papers = [
        {**RESOURCE, "resource_id": f"guide-{n}", "title": f"Guide {n}", "page_count": n}
        for n in [*range(2, 14), 100, 1]
    ]
    held = []
    reads = []

    def respond(route):
        request = urlsplit(route.request.url)
        assert route.request.method == "GET"
        if request.path.endswith("/resources"):
            route.fulfill(json={"items": papers if request.query else []})
        elif match := re.search(r"/guide-(\d+)(?:/pages/(\d+)/image)?$", request.path):
            count = int(match[1])
            if not match[2]:
                route.fulfill(json=next(p for p in papers if p["page_count"] == count))
                return
            number = int(match[2])
            reads.append((count, number))
            if count == 100 and number == 1 and reads.count((100, 1)) == 1:
                route.fulfill(status=503)
            elif count == 100 and number == 2:
                held.append(route)
            else:
                route.fulfill(content_type="image/png", body=PNG)
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US", viewport={"width": 390, "height": 720}) as context:
        page = open_inspector(context, url, respond)
        page.locator('[data-view="resources"]').click()
        query = page.locator("#resource-filter-query")
        query.fill("guide")
        query.press("Enter")
        source = page.locator('[data-unit-id="guide-100"]')
        source.scroll_into_view_if_needed()
        source.focus()
        positions = "[scrollY, document.querySelector('#item-list').scrollTop]"
        before = page.evaluate(positions)
        assert before[1] > 0
        source.press("Enter")
        tile = page.get_by_role("button", name="Page 1", exact=True)
        retry = page.get_by_role("button", name="Retry")
        playwright.expect(retry).to_be_visible()
        bounds = tile.bounding_box()
        retry.press("Enter")
        playwright.expect(tile.locator("img")).to_have_js_property("naturalWidth", 1)
        assert tile.bounding_box() == bounds
        assert reads.count((100, 1)) == 2 and max(n for _, n in reads) < 15
        last = page.get_by_role("button", name="Page 100")
        last.scroll_into_view_if_needed()
        playwright.expect(last.locator("img")).to_have_js_property("naturalWidth", 1)
        assert held
        with page.expect_event("requestfailed", predicate=lambda r: "/pages/2/image?" in r.url):
            page.get_by_role("button", name="Back to Library").press("Enter")
        playwright.expect(source).to_be_focused()
        assert page.evaluate(positions) == before
        playwright.expect(query).to_have_value("guide")
        page.locator('[data-unit-id="guide-1"]').press("Enter")
        single = page.get_by_role("img", name="Original PDF page 1")
        playwright.expect(single).to_have_js_property("naturalWidth", 1)
        held.pop().fulfill(content_type="image/png", body=b"invalid late image")
        playwright.expect(page.get_by_text("Page 1 of 1")).to_be_visible()
        playwright.expect(page.get_by_role("button", name="All pages")).to_be_hidden()
        assert reads[-1] == (1, 1)
        assert page.locator("#detail img").count() == 1
        assert page.get_by_role("button", name="Next page").is_disabled()


def test_pdf_grid_uses_discovered_page_count_and_preserves_explicit_details(inspector_browser):
    browser, url = inspector_browser
    pending = []

    def respond(route):
        path = urlsplit(route.request.url).path
        if path.endswith("/resources"):
            route.fulfill(json={"items": [RESOURCE]})
        elif path.endswith("/resources/handbook"):
            route.fulfill(json={**RESOURCE, "page_count": None})
        elif path.endswith("/pages/1"):
            pending.append(route)
        elif path.endswith("/image"):
            route.fulfill(content_type="image/png", body=PNG)
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        reader = open_pdf(page, details=False)
        playwright.expect(reader.get_by_role("img", name="Original PDF page 1")).to_be_visible()
        pending.pop().fulfill(json=rendition(1))
        playwright.expect(reader.get_by_text("Pages (4)")).to_be_visible()
        reader.get_by_role("button", name="Details", exact=True).click()
        reader.get_by_role("button", name="View", exact=True).click()
        playwright.expect(reader.get_by_text("Pages (4)")).to_be_visible()
        playwright.expect(reader.get_by_role("button", name="Details", exact=True)).to_be_visible()
        reader.get_by_role("button", name="Back to Library").click()
        page.locator("#item-list .list-item").click()
        with page.expect_request("**/pages/1?version=2"):
            reader.get_by_role("button", name="Details", exact=True).click()
        pending.pop().fulfill(json=rendition(1))
        playwright.expect(reader.get_by_role("heading", name="Operating procedure")).to_be_visible()


def test_pdf_citation_keeps_evidence_and_trace_opener_in_view(inspector_browser):
    browser, url = inspector_browser
    hits = [f"report-{i}" for i in range(30)]
    item = {
        "unit_id": hits[-1],
        "kind": "resource_passage",
        "text": "Read this diagram to understand the process.",
        "citations": [{"source_id": "handbook", "source_version": 2, "page": 3}],
    }
    pending = []
    hold = False

    def respond(route):
        path = urlsplit(route.request.url).path
        if path == "/v1/recall":
            route.fulfill(json={"items": [item], "trace_id": "run", "context_tokens": 10})
        elif path.endswith("/debug/traces/run"):
            route.fulfill(json={"status": "recorded", "decisions": {"arms": {"lexical": hits}}})
        elif path.endswith("/resources/handbook"):
            route.fulfill(json=RESOURCE)
        elif path.endswith("/image"):
            if hold:
                pending.append(route)
            else:
                route.fulfill(content_type="image/png", body=PNG)
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        page.locator('[data-view="retrieve"]').click()
        page.locator("#query").fill("process")
        page.locator("#search-form button").click()
        page.get_by_role("button", name="Trace", exact=True).click()
        results = page.locator(".trace-methods .trace-candidates")
        source = results.get_by_role("button").last
        source.focus()
        before = results.evaluate("list => list.scrollTop")
        assert before > 0
        source.press("Enter")
        reader = page.get_by_role("region", name="PDF reader")
        image = reader.get_by_role("img", name="Original PDF page 3")
        playwright.expect(image).to_be_visible()
        reader.get_by_role("button", name="Next page").click()
        playwright.expect(reader.get_by_role("img", name="Original PDF page 4")).to_be_visible()
        hold = True
        with page.expect_request("**/pages/3/image?version=2"):
            reader.get_by_role("button", name="Cited evidence").click()
        evidence = reader.get_by_text(item["text"], exact=True)
        playwright.expect(evidence).to_be_in_viewport()
        pending.pop().fulfill(content_type="image/png", body=PNG)
        playwright.expect(image).to_have_js_property("naturalWidth", 1)
        playwright.expect(evidence).to_be_in_viewport()
        reader.get_by_role("button", name="Back to results").click()
        playwright.expect(source).to_be_focused()
        assert results.evaluate("list => list.scrollTop") == before
        playwright.expect(source).to_be_in_viewport()


def test_pdf_leaving_details_aborts_passage_crops_and_filters(inspector_browser):
    browser, url = inspector_browser
    pending = []
    hold_crop = True
    caption = {"text": "Wiring", "locator": {"page": 2, "figure": 1}}

    def respond(route):
        request = urlsplit(route.request.url)
        if request.path.endswith("/resources"):
            route.fulfill(json={"items": [RESOURCE]})
        elif request.query == "page=2" or (hold_crop and "figure=1" in request.query):
            pending.append(route)
        elif request.path.endswith("/resources/handbook"):
            route.fulfill(json={**RESOURCE, "passages": [caption]})
        elif request.path.endswith("/image"):
            route.fulfill(content_type="image/png", body=PNG)
        elif request.path.endswith("/pages/1"):
            route.fulfill(json=rendition(1))
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        reader = open_pdf(page)
        with page.expect_request("**/image?version=2&figure=1"):
            reader.get_by_text("Extracted passages", exact=True).click()
        with page.expect_event("requestfailed", predicate=lambda r: "figure=1" in r.url):
            reader.get_by_role("button", name="All pages").click()
        pending.pop().fulfill(content_type="image/png", body=PNG)
        hold_crop = False
        with page.expect_request("**/image?version=2&figure=1"):
            reader.get_by_role("button", name="Details", exact=True).click()
        playwright.expect(reader.locator(".citation img")).to_be_visible()
        number = reader.get_by_role("spinbutton", name="Page", exact=True)
        number.fill("2")
        with page.expect_request("**/handbook?page=2"):
            number.press("Enter")
        with page.expect_event("requestfailed", predicate=lambda r: "?page=2" in r.url):
            reader.get_by_role("button", name="All pages").click()
        pending.pop().fulfill(status=401)
        playwright.expect(reader.get_by_text("Pages (4)")).to_be_visible()


def test_pdf_grid_removes_stale_previews_when_version_becomes_unavailable(inspector_browser):
    browser, url = inspector_browser
    held = []

    def respond(route):
        path = urlsplit(route.request.url).path
        if path.endswith("/resources"):
            route.fulfill(json={"items": [RESOURCE]})
        elif path.endswith("/resources/handbook"):
            route.fulfill(json=RESOURCE)
        elif path.endswith("/pages/2/image"):
            held.append(route)
        elif path.endswith("/image"):
            route.fulfill(content_type="image/png", body=PNG)
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        reader = open_pdf(page, details=False)
        reader.get_by_role("button", name="Page 1", exact=True).locator("img").wait_for()
        held.pop().fulfill(status=404, json={"detail": {"code": "SourceUnavailable"}})
        page.get_by_text("This item is no longer available under current policy.").wait_for()
        playwright.expect(reader).to_have_count(0)


def test_pdf_cancels_metadata_request_on_view_switch(inspector_browser):
    browser, url = inspector_browser
    pending = []

    def respond(route):
        path = urlsplit(route.request.url).path
        if path.endswith("/resources/handbook"):
            pending.append(route)
        else:
            route.fulfill(json={"items": [RESOURCE] if path.endswith("/resources") else []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        with page.expect_request("**/resources/handbook?include_page_count=true"):
            open_pdf(page, details=False)
        with page.expect_event("requestfailed", predicate=lambda r: "/resources/handbook" in r.url):
            page.locator('[data-view="retrieve"]').click()
        pending.pop().fulfill(json=RESOURCE)
        playwright.expect(page.locator("#query")).to_be_visible()
        playwright.expect(page.get_by_role("region", name="PDF reader")).to_have_count(0)


@pytest.mark.parametrize("target", [2, 7])
def test_pdf_manual_jump_while_page_count_is_unknown(inspector_browser, target):
    browser, url = inspector_browser
    initial = []

    def respond(route):
        path = urlsplit(route.request.url).path
        if path.endswith("/resources"):
            route.fulfill(json={"items": [RESOURCE]})
        elif path.endswith("/resources/handbook"):
            route.fulfill(json={**RESOURCE, "page_count": None})
        elif path.endswith("/pages/1"):
            initial.append(route)
        elif "/pages/7" in path:
            route.fulfill(status=422, json={"detail": {"code": "PdfPageOutOfRange"}})
        elif path.endswith("/image"):
            route.fulfill(content_type="image/png", body=PNG)
        else:
            route.fulfill(json=rendition(2) if path.endswith("/pages/2") else {"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        reader = open_pdf(page, details=False)
        reader.get_by_role("img", name="Original PDF page 1").wait_for()
        number = reader.get_by_role("spinbutton", name="Page number")
        number.fill(str(target))
        number.press("Enter")
        if target == 7:
            reader.locator(".pdf-page-preview").get_by_text("Unavailable", exact=True).wait_for()
            number.fill("2")
            number.press("Enter")
        reader.get_by_text("Page 2 of 4", exact=True).wait_for()
        initial.pop().fulfill(json=rendition(1))
        playwright.expect(reader.get_by_role("img", name="Original PDF page 2")).to_be_visible()
        reader.get_by_role("button", name="All pages").click()
        playwright.expect(reader.get_by_role("button", name="Page 2", exact=True)).to_be_focused()


@pytest.mark.parametrize(
    "loss", ["filter", "passage", "inline", "open", "download", "conversion", "write_denied"]
)
def test_pdf_citation_details_clear_when_source_changes(inspector_browser, loss):
    browser, url = inspector_browser
    item = {
        "kind": "resource_passage",
        "unit_id": "cited",
        "text": "Runbook citation",
        "citations": [{"source_id": "handbook", "source_version": 2, "page": 1}],
    }
    passage = {"text": "Saved caption", "locator": {"page": 1, "figure": 1}}
    conversion = loss in ("conversion", "write_denied")
    if conversion:
        item["citations"][0]["figure"] = 1

    def respond(route):
        request = urlsplit(route.request.url)
        if request.path == "/v1/recall":
            route.fulfill(json={"items": [item], "context": item["text"], "context_tokens": 3})
        elif request.path.endswith("/conversions"):
            assert route.request.method == "POST" and request.query == "version=2"
            if loss == "write_denied":
                route.fulfill(status=403, json={"detail": {"code": "AdministrationDenied"}})
            else:
                route.fulfill(status=404, json={"detail": {"code": "SourceUnavailable"}})
        elif request.path.endswith("/original"):
            assert request.query == "version=2"
            route.fulfill(status=404, json={"detail": {"code": "SourceUnavailable"}})
        elif request.query == "page=1":
            route.fulfill(json={**RESOURCE, "active_version": 3})
        elif request.path.endswith("/resources/handbook"):
            route.fulfill(json={**RESOURCE, "passages": [] if loss == "filter" else [passage]})
        elif request.path.endswith("/pages/1"):
            body = rendition(1, available=["local", "mineru"] if conversion else [])
            if loss == "inline":
                body["reading_markdown"] = (
                    body["markdown"] + "\n\n![Figure 1](./1/image?version=2&figure=1)"
                )
            route.fulfill(json=body)
        elif not conversion and "figure=1" in request.query:
            route.fulfill(status=404, json={"detail": {"code": "SourceUnavailable"}})
        elif request.path.endswith("/image"):
            route.fulfill(content_type="image/png", body=PNG)
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        page.locator('[data-view="retrieve"]').click()
        page.locator("#query").fill("runbook")
        page.locator("#search-form button").click()
        page.locator("#item-list .list-item").click()
        reader = page.get_by_role("region", name="PDF reader")
        reader.get_by_role("img", name="Original PDF page 1").wait_for()
        if loss == "open":
            reader.get_by_role("button", name="Open original", exact=True).click()
        else:
            reader.get_by_role("button", name="Details").click()
        if conversion:
            reader.get_by_role("combobox", name="Replacement method").select_option("mineru")
            reader.get_by_role("button", name="Replace all 4 pages").click()
            if loss == "write_denied":
                reader.get_by_text("Request failed (AdministrationDenied).").wait_for()
                reader.get_by_role("heading", name="Operating procedure").wait_for()
                return
        if loss == "download":
            reader.get_by_role("button", name="Download original", exact=True).click()
        if loss in ("filter", "passage"):
            reader.get_by_role("heading", name="Operating procedure").wait_for()
            reader.get_by_text("Extracted passages", exact=True).click()
            if loss == "filter":
                number = reader.get_by_role("spinbutton", name="Page", exact=True)
                number.fill("1")
                number.press("Enter")
        page.get_by_text("This item is no longer available under current policy.").wait_for()
        playwright.expect(reader).to_have_count(0)


def test_pdf_return_survives_background_import_refresh(inspector_browser):
    browser, url = inspector_browser
    other = {**RESOURCE, "resource_id": "first", "title": "First"}
    first_page = {"items": [other], "next_after": "first"}
    refresh = []

    def respond(route):
        request = urlsplit(route.request.url)
        if request.path.endswith("/resources"):
            route.fulfill(json={"items": [RESOURCE]} if request.query else first_page)
        elif request.path.endswith("/resources/handbook"):
            route.fulfill(json=RESOURCE)
        elif request.path.endswith("/image"):
            route.fulfill(content_type="image/png", body=PNG)
        elif request.path.endswith("/imports"):
            route.fulfill(json={"operation_id": "zip"})
        elif request.path.endswith("/resource-collection-imports/zip"):
            refresh.append(route)
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = open_inspector(context, url, respond)
        page.locator('[data-view="resources"]').click()
        page.locator("#load-more").click()
        source = page.locator('[data-unit-id="handbook"]')
        source.wait_for()
        page.get_by_role("button", name="Upload options", exact=True).click()
        page.get_by_role("button", name="Batch upload", exact=True).click()
        page.get_by_label("ZIP archive").set_input_files(
            {"name": "test.zip", "mimeType": "application/zip", "buffer": b"fixture"}
        )
        with page.expect_request("**/resource-collection-imports/zip"):
            page.get_by_role("button", name="Upload ZIP").click()
        source.press("Enter")
        page.get_by_text("Pages (4)").wait_for()
        refresh.pop().fulfill(json={"status": "succeeded", "members": []})
        refresh_status = page.locator("#resource-batch-upload").get_by_text("Refresh import status")
        playwright.expect(refresh_status).to_be_enabled()
        page.get_by_role("button", name="Back to Library").click()
        playwright.expect(source).to_be_focused()
