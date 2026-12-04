"""Use the bundled Inspector against real HTTP and an isolated PostgreSQL database."""

import json
import socket
from importlib.metadata import version
from secrets import token_hex
from threading import Thread
from urllib.request import urlopen

import pytest
import uvicorn
from api_test_app import create_api_only_app
from test_core_http import ROOT, SyntheticIndexModels
from test_core_http import core_database as core_database
from test_memory_removal import INSIGHT, REMOVED_MEMORY, SURVIVING_MEMORY, USER, _content
from test_memory_removal import removal_database as removal_database

pytestmark = pytest.mark.integration
playwright = pytest.importorskip("playwright.sync_api")


def test_browser_reads_insights_connections_and_retrieval_from_public_api(
    removal_database, tmp_path, monkeypatch
):
    try:
        with urlopen("http://127.0.0.1:9222/json/version", timeout=5) as response:
            websocket_url = json.load(response)["webSocketDebuggerUrl"]
    except OSError:
        pytest.skip("Existing debug Chrome is unavailable")
    database = removal_database
    with _content(database.dsn, database.tenant) as connection:
        connection.execute(
            "INSERT INTO unit_links VALUES (%s,%s,%s,%s,'caused_by',1)",
            (database.tenant, USER, REMOVED_MEMORY, SURVIVING_MEMORY),
        )
    operator_key = token_hex(32)
    monkeypatch.setenv("OAM_OPERATOR_API_KEY", operator_key)
    app = create_api_only_app(ROOT / "configs/oam.yaml")
    models = SyntheticIndexModels()
    app.state.runtime.models = models
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            with urlopen(address + "/ui/", timeout=10) as response:
                assert "Memory Inspector" in response.read().decode()
            with playwright.sync_playwright() as api:
                browser = api.chromium.connect_over_cdp(websocket_url)
                context = browser.new_context(
                    locale="en-US", viewport={"width": 1440, "height": 1000}
                )
                page = context.new_page()
                page.set_default_timeout(10000)
                errors = []
                asset_statuses = {}
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on(
                    "response",
                    lambda response: asset_statuses.update({response.url: response.status}),
                )
                try:
                    page.goto(address + "/ui/")
                    page.locator("#tenant").fill(database.tenant)
                    page.locator("#user").fill(USER)
                    page.locator("#credential").fill(
                        database.headers["Authorization"].removeprefix("Bearer ")
                    )
                    page.locator("#connect-form button").click()
                    product_version = page.locator(".tabs").get_by_text(
                        f"v{version('open-agent-memory')}", exact=True
                    )
                    product_version.wait_for()
                    version_bounds = product_version.bounding_box()
                    assert version_bounds is not None
                    assert 950 < version_bounds["y"] + version_bounds["height"] <= 1000
                    page.get_by_role("button", name="Insights", exact=True).click()
                    page.locator("#item-list .list-item").first.wait_for()
                    assert page.locator("#item-list .list-item").count() == 3
                    page.locator("#item-list .list-item").filter(
                        has_text=f"Synthetic synthesis {INSIGHT} revision 2."
                    ).click()
                    page.get_by_role(
                        "button", name=f"Open supporting memory {REMOVED_MEMORY}", exact=True
                    ).click()
                    connections = page.get_by_role("region", name="Memory connections", exact=True)
                    graph = connections.get_by_role("region", name="Connection map", exact=True)
                    graph.get_by_role(
                        "button", name=f"Open connected memory {SURVIVING_MEMORY}", exact=True
                    ).wait_for()
                    assert graph.locator('path[data-kind="caused_by"][marker-end]').count() == 1
                    sources = page.get_by_role("region", name="Source messages", exact=True)
                    sources.get_by_text("Synthetic learned preferences.", exact=True).wait_for()
                    detail = page.locator("#detail")
                    assert sources.bounding_box()["y"] > detail.bounding_box()["y"]
                    connections.get_by_role("button", name="List", exact=True).click()
                    connections.get_by_text("Caused by", exact=True).wait_for()
                    assert connections.get_by_text(
                        f"Synthetic claim {SURVIVING_MEMORY}.", exact=True
                    ).is_visible()
                    page.screenshot(path=str(tmp_path / "inspector-desktop.png"), full_page=True)
                    connections.get_by_role(
                        "button", name=f"Open memory {SURVIVING_MEMORY}", exact=True
                    ).click()
                    connections.get_by_role("button", name="List", exact=True).click()
                    connections.get_by_text("Led to", exact=True).wait_for()
                    page.set_viewport_size({"width": 390, "height": 844})
                    page.emulate_media(color_scheme="dark")
                    page.locator("#language").select_option("zh-CN")
                    assert page.get_by_role("button", name="检索", exact=True).is_visible()
                    assert page.get_by_role("heading", name="来源消息", exact=True).is_visible()
                    assert (
                        page.locator("#source-panel").bounding_box()["y"]
                        > detail.bounding_box()["y"]
                    )
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    assert product_version.is_visible()
                    page.screenshot(path=str(tmp_path / "inspector-mobile.png"), full_page=True)
                    page.locator("#language").select_option("en")
                    page.get_by_role("button", name="Retrieve", exact=True).click()
                    query = f"Synthetic claim {SURVIVING_MEMORY}"
                    page.locator("#query").fill(query)
                    with page.expect_response("**/v1/recall") as recalled:
                        page.locator("#search-form button").click()
                    response = recalled.value
                    assert response.status == 200, response.text()
                    result = response.json()
                    (tmp_path / "recall-result.json").write_text(json.dumps(result, indent=2))
                    assert any(
                        item.get("memory_id") == SURVIVING_MEMORY for item in result["items"]
                    )
                    assert f"Synthetic claim {SURVIVING_MEMORY}." in result["context"]
                    detail.locator("pre").wait_for()
                    assert detail.locator("pre").inner_text() == result["context"]
                    assert sources.is_hidden()
                    assert (query,) in models.embedding_batches
                    page.locator("#item-list .list-item").filter(
                        has_text=f"Synthetic claim {SURVIVING_MEMORY}."
                    ).click()
                    sources.get_by_text("Synthetic learned preferences.", exact=True).wait_for()
                    assert detail.locator(".source-text").inner_text() == (
                        f"Synthetic claim {SURVIVING_MEMORY}."
                    )
                    (tmp_path / "retrieval.json").write_text(
                        json.dumps(result, indent=2), encoding="utf-8"
                    )
                    assert page.get_by_role("button", name="Profile Data", exact=True).count() == 0
                    assert errors == []
                    page.get_by_role("button", name="Sign out", exact=True).click()
                    assert page.locator("#credential").input_value() == ""
                    page.get_by_role("button", name="Operator sign-in", exact=True).click()
                    page.get_by_label("Operator credential", exact=True).fill(operator_key)
                    page.get_by_role("button", name="Sign in", exact=True).click()
                    settings = page.get_by_role("region", name="OAM Configs")
                    assert page.get_by_role("navigation", name="Inspector views").is_hidden()
                    settings.get_by_label("Default recall mode", exact=True).select_option("normal")
                    settings.get_by_label("Normal context budget (tokens)", exact=True).fill("4000")
                    settings.get_by_role("button", name="Save changes", exact=True).click()
                    page.get_by_text("Settings saved.", exact=True).wait_for()
                    page.get_by_role("button", name="Sign out", exact=True).click()

                    page.locator("#tenant").fill(database.tenant)
                    page.locator("#user").fill(USER)
                    page.locator("#credential").fill(
                        database.headers["Authorization"].removeprefix("Bearer ")
                    )
                    page.locator("#connect-form button").click()
                    page.get_by_role("button", name="OAM Configs", exact=True).click()
                    settings.get_by_text("4000", exact=True).wait_for()
                    assert settings.get_by_role("spinbutton").count() == 0
                    page.get_by_role("button", name="Retrieve", exact=True).click()
                    page.locator("#query").fill(query)
                    with page.expect_response("**/v1/recall") as recalled:
                        page.locator("#search-form button").click()
                    result = recalled.value.json()
                    assert result["diagnostics"]["recall_level"] == "normal"
                    assert result["diagnostics"]["context_budget"]["limit"] == 4000
                    assert result["context_tokens"] > 0
                    for asset in (
                        "",
                        "app.js",
                        "styles.css",
                        "locales.js",
                        "memory-constellation.js",
                    ):
                        assert asset_statuses[address + "/ui/" + asset] == 200
                    assert errors == []
                finally:
                    context.close()
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()
