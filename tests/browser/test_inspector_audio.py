import io
import wave
from urllib.parse import urlsplit

import pytest
from test_inspector_languages import inspector_browser as inspector_browser
from test_inspector_ui import stub_operator_discovery


@pytest.mark.parametrize("view", ["resources", "retrieve"])
def test_cited_audio_opens_the_requested_version_at_the_clip_start(inspector_browser, view):
    browser, url = inspector_browser
    source = io.BytesIO()
    with wave.open(source, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(b"\x00\x20" * 16000)
    item = {
        "resource_id": "meeting",
        "title": "Meeting",
        "active_version": 2,
        "media_type": "audio/ac3",
        "labels": [],
        "passages": [{"text": "Shelf seven.", "locator": {"start_ms": 120000, "end_ms": 121000}}],
    }
    requested = []

    def respond(route):
        target = urlsplit(route.request.url)
        if target.path.endswith("/original"):
            requested.append(target.query)
            route.fulfill(content_type="audio/wav", body=source.getvalue())
        elif target.path.endswith("/resources/meeting"):
            route.fulfill(json=item)
        elif target.path == "/v1/recall":
            clip = item["passages"][0]
            citation = {"source_id": "meeting", "source_version": 2, **clip["locator"]}
            result = {
                "unit_id": "meeting-clip",
                "kind": "resource_passage",
                "origin": "evidence",
                "text": clip["text"],
                "citations": [citation],
            }
            route.fulfill(json={"items": [result], "context": clip["text"], "context_tokens": 3})
        else:
            route.fulfill(json={"items": [item] if target.path.endswith("/resources") else []})

    with browser.new_context(locale="en-US") as context:
        page = context.new_page()
        page.set_default_timeout(3500)
        page.route("**/v1/**", respond)
        stub_operator_discovery(page)
        page.goto(url)
        page.locator("#user").fill("alice")
        page.locator("#connect-form button").click()
        page.locator(f'[data-view="{view}"]').click()
        if view == "retrieve":
            page.locator("#query").fill("Shelf seven")
            page.locator("#search-form button").click()
        page.locator("#item-list .list-item").first.click()
        page.get_by_role("button", name="Open audio clip").click()
        page.wait_for_function(
            "() => { const a = document.querySelector('#detail audio'); "
            "return a && a.readyState >= 1 && a.currentTime === 0 && a.duration === 1; }"
        )
        assert requested == ["version=2&audio_start_ms=120000"]
        assert page.get_by_text("120–121 s").is_visible()
        page.locator("#detail audio").evaluate("(audio) => audio.play()")
        page.wait_for_function("document.querySelector('#detail audio').currentTime > 0")
        url = page.locator("#detail audio").get_attribute("src")
        page.get_by_role("button", name="Open audio clip").click()
        assert page.evaluate("async (url) => await fetch(url).then(() => false, () => true)", url)
