"""Reflect view browser checks for transient, cited Profile generation."""

import json
from functools import partial
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

import pytest
from test_inspector_ui import WEB, QuietHandler, playwright, stub_operator_discovery


@pytest.fixture
def reflect_page(tmp_path):
    try:
        with urlopen("http://127.0.0.1:9222/json/version", timeout=5) as response:
            websocket_url = json.load(response)["webSocketDebuggerUrl"]
    except OSError:
        pytest.skip("Existing debug Chrome is unavailable")
    (tmp_path / "ui").symlink_to(WEB, target_is_directory=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(tmp_path)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    requests = []

    def respond(route):
        path = urlparse(route.request.url).path
        if route.request.method == "POST":
            requests.append((path, json.loads(route.request.post_data or "{}")))
            data = {
                "content": "The user prefers concise project updates. [1] [2]",
                "references": [
                    {
                        "kind": "fact",
                        "support_id": "fact-7",
                        "source_id": "chat-7",
                        "source_version": 1,
                        "passage_id": "p1",
                        "event_time": None,
                        "passages": [
                            {
                                "source_id": "chat-7",
                                "source_version": 1,
                                "passage_id": "p1",
                                "event_time": None,
                            }
                        ],
                    },
                    {
                        "kind": "profile_data",
                        "support_id": "profile_resource:preferences:1",
                        "profile_data_id": "preferences",
                        "profile_data_version": 1,
                    },
                ],
                "selection_coverage": {"selected": 1, "unexamined": 2, "budget_omitted": 3},
                "usage": {"total_tokens": 20},
                "embedding_usage": {"total_tokens": 5},
                "generation_calls": 1,
            }
        elif path.endswith("/memories") or path.endswith("/resources"):
            data = {"items": [], "next_after": None, "updated_at": None}
        elif path.endswith("/profile"):
            data = {"content": None, "references": []}
        else:
            data = {}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(data))

    try:
        with playwright.sync_playwright() as api:
            browser = api.chromium.connect_over_cdp(websocket_url)
            context = browser.new_context(locale="zh-CN")
            try:
                page = context.new_page()
                page.set_default_timeout(3000)
                page.route("**/v1/**", respond)
                stub_operator_discovery(page)
                page.goto(f"http://127.0.0.1:{server.server_port}/ui/")
                page.locator("#user").fill("alice")
                page.locator("#connect-form button").click()
                page.locator('[data-view="reflect"]').click()
                yield page, requests
            finally:
                context.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_reflect_generates_a_cited_transient_profile(reflect_page):
    page, requests = reflect_page
    page.get_by_label("你想反思什么？").fill("Summarize my current project priorities.")
    page.locator("#reflect-form button[type=submit]").click()
    page.get_by_text("The user prefers concise project updates. [1] [2]", exact=True).wait_for()
    assert requests == [
        (
            "/v1/users/alice/profile/generate",
            {"instruction": "Summarize my current project priorities."},
        )
    ]
    references = page.locator("#detail li")
    assert references.all_text_contents() == ["对话 chat-7", "画像资料 preferences"]
    assert page.locator("#detail .detail-row").all_text_contents()[-4:] == [
        "选用记忆数1",
        "未检查的记忆数2",
        "因预算省略的记忆数3",
        "生成 token20",
    ]
    assert page.locator("#refresh-list").is_hidden()
    for locale in ("es", "fr", "de", "pt", "ja", "ko", "zh-TW"):
        page.locator("#language").select_option(locale)
        assert page.locator('[data-view="reflect"]').inner_text() != "Reflect", locale
        assert page.locator("label[for=reflect-instruction]").inner_text() != (
            "What would you like to reflect on?"
        ), locale
        assert page.locator("#status").inner_text() != (
            "Reflection complete. The generated result was not saved."
        ), locale
        assert (
            page.locator("#detail pre").inner_text()
            == "The user prefers concise project updates. [1] [2]"
        )


def test_sign_out_clears_the_reflection_draft(reflect_page):
    page, _ = reflect_page
    instruction = page.get_by_label("你想反思什么？")
    instruction.fill("Alice's private question")
    page.locator("#sign-out").click()
    page.locator("#user").fill("bob")
    page.locator("#connect-form button").click()
    page.locator('[data-view="reflect"]').click()
    assert instruction.input_value() == ""


def test_leaving_reflect_clears_status_for_an_in_flight_request(reflect_page):
    page, _ = reflect_page
    held = []
    page.route("**/profile/generate", lambda route: held.append(route))
    page.get_by_label("你想反思什么？").fill("What should I focus on?")
    with page.expect_request("**/profile/generate"):
        page.locator("#reflect-form button[type=submit]").click()
    page.get_by_text("正在生成带引用的回复…", exact=True).wait_for()
    page.locator('[data-view="retrieve"]').click()
    assert page.locator("#status").inner_text() == ""
    with page.expect_response("**/profile/generate"):
        held.pop().fulfill(status=502, json={"detail": {"code": "ProfileGenerationUnavailable"}})
    assert page.locator("#status").inner_text() == ""


def test_personal_view_history(reflect_page):
    page, _ = reflect_page
    assert "view=reflect" in page.url
    page.evaluate("history.replaceState({marker: 7}, '', '?view=reflect&keep=yes#anchor')")
    page.locator('[data-view="memories"]').click()
    page.locator('[data-collection="insights"]').click()
    assert "view=memories" in page.url and "type=insight" in page.url
    assert "keep=yes" in page.url and page.url.endswith("#anchor")
    assert page.evaluate("history.state.marker") == 7
    page.go_back()
    assert page.locator('[data-collection="memories"]').get_attribute("aria-pressed") == "true"
    page.go_forward()
    assert page.locator('[data-collection="insights"]').get_attribute("aria-pressed") == "true"


@pytest.mark.parametrize(
    "query, expected, canonical",
    [
        ("view=home", "home", "view=home"),
        ("view=reflect", "reflect", "view=reflect"),
        ("view=insights", "memories", "view=memories&type=insight"),
        ("view=invalid", "memories", "view=memories"),
        ("", "memories", "view=memories"),
    ],
)
def test_personal_direct_links_and_reload(reflect_page, query, expected, canonical):
    page, requests = reflect_page
    base = page.url.split("?")[0].split("#")[0]
    page.goto(f"{base}?{query}&keep=yes#anchor")
    assert page.locator("#workspace").is_hidden()
    assert requests == []
    page.locator("#user").fill("alice")
    page.locator("#connect-form button").click()
    page.wait_for_function("!document.getElementById('workspace').hidden")
    actual = parse_qs(urlparse(page.url).query)
    assert all(actual.get(key) == value for key, value in parse_qs(canonical).items())
    assert "keep=yes" in page.url and page.url.endswith("#anchor")
    assert page.locator(f'[data-view="{expected}"]').get_attribute("aria-pressed") == "true"
    page.reload()
    assert page.locator("#workspace").is_hidden()
    page.locator("#user").fill("alice")
    page.locator("#connect-form button").click()
    page.wait_for_function("!document.getElementById('workspace').hidden")
    actual = parse_qs(urlparse(page.url).query)
    assert all(actual.get(key) == value for key, value in parse_qs(canonical).items())


def test_home_labels_follow_language_without_object_text(reflect_page):
    page, _ = reflect_page
    page.locator("#language").select_option("en")
    page.locator('[data-view="home"]').click()
    home = page.locator("#inspector-home")
    home.get_by_text("Last indexed", exact=True).first.wait_for()
    assert home.locator(".home-total").count() == 2
    assert home.get_by_text("Memory composition", exact=True).count() == 0
    assert "[object Object]" not in home.inner_text()
    first = home.locator(".home-total").first
    assert "Individual memories" in first.inner_text()
    page.locator("#language").select_option("zh-CN")
    home.get_by_text("最近索引时间", exact=True).first.wait_for()
    assert "Individual memories" not in first.inner_text()
