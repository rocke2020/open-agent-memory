"""Use the bundled Inspector against real HTTP and an isolated PostgreSQL database."""

import json
import socket
from importlib.metadata import version
from secrets import token_hex
from threading import Thread
from urllib.request import urlopen

import httpx
import pytest
import uvicorn
from api_test_app import create_api_only_app
from psycopg.conninfo import make_conninfo
from test_core_http import ROOT, SyntheticIndexModels
from test_core_http import core_database as core_database
from test_memory_removal import INSIGHT, REMOVED_MEMORY, SURVIVING_MEMORY, USER, _content
from test_memory_removal import removal_database as removal_database

from oam.config import load_config
from oam.workers.index_source import process_one

pytestmark = pytest.mark.integration
playwright = pytest.importorskip("playwright.sync_api")


def test_browser_renames_and_clears_resource_title(core_database):
    dsn, _, root_headers = core_database
    config_path = ROOT / "configs/oam.yaml"
    app = create_api_only_app(config_path)
    models = SyntheticIndexModels()
    app.state.runtime.models = models
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    original_title = "中医基础员工培训：\n从整体观念、辨证论治到临床各科与AI拓展"
    new_title = "中医基础与AI 拓展"
    original = "Example training material for checking title edits. " * 85
    resources = "/v1/users/scope/resources"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            with urlopen(address + "/ui/", timeout=10):
                pass
            with httpx.Client(base_url=address, headers=root_headers, trust_env=False) as client:
                created = client.post("/v1/users", json={"user_id": "scope"})
                assert created.status_code == 201, created.text
                secret = created.json()["secret"]
                other = client.post("/v1/users", json={"user_id": "other"})
                assert other.status_code == 201, other.text
                client.headers["Authorization"] = f"Bearer {secret}"
                admitted = client.post(
                    resources,
                    json={
                        "input_type": "document",
                        "title": original_title,
                        "text": original,
                        "indexing_mode": "generative",
                    },
                    headers={"Idempotency-Key": "title-edit-browser"},
                )
                assert admitted.status_code == 202, admitted.text
                receipt = admitted.json()
                path = f"{resources}/{receipt['source_id']}"
                assert client.put(path + "/title", json={"title": "x" * 257}).status_code == 422
                assert (
                    client.put(
                        path + "/title", json={"title": "unauthorized"}, headers=root_headers
                    ).status_code
                    == 404
                )
                denied = client.put(
                    path + "/title",
                    json={"title": "foreign"},
                    headers={"Authorization": f"Bearer {other.json()['secret']}"},
                )
                assert denied.status_code == 404

                with (
                    playwright.sync_playwright() as api,
                    api.chromium.launch(headless=True) as browser,
                ):
                    page = browser.new_page(locale="en-US", viewport={"width": 390, "height": 844})
                    page.set_default_timeout(5000)
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(address + "/ui/")
                    assert page.locator("#tenant").count() == 0
                    page.locator("#user").fill("scope")
                    page.locator("#credential").fill(secret)
                    page.locator("#connect-form button").click()
                    page.get_by_role("button", name="Library", exact=True).click()
                    row = page.locator("#item-list .list-item")
                    detail = page.locator("#detail")
                    row.click()
                    detail.get_by_role("heading", name=original_title, exact=True).wait_for()
                    reads = []
                    buffered_lists = []
                    page.on(
                        "request",
                        lambda request: (
                            reads.append(request.url)
                            if request.url.split("?", 1)[0] == address + path
                            else None
                        ),
                    )
                    for value, shown in [
                        (f"  {new_title}  ", new_title),
                        ("", receipt["source_id"]),
                    ]:
                        detail.get_by_text("Edit title", exact=True).click()
                        assert detail.get_by_text("Resource title", exact=True).count() == 0
                        title_field = detail.get_by_role(
                            "textbox", name="Resource title", exact=True
                        )
                        previous_title = title_field.input_value()
                        title_field.fill(value)
                        save = detail.get_by_role("button", name="Save title", exact=True)
                        if value:
                            held = []
                            page.route("**/title", held.append)
                            with page.expect_request("**/title"):
                                save.click()
                            page.route(
                                address + resources,
                                lambda request: buffered_lists.append((request, request.fetch())),
                            )
                            page.locator("#refresh-list").click()
                            before_reopen = len(reads)
                            row.click()
                            page.evaluate("() => fetch('/health/live').then(r => r.ok)")
                            assert len(reads) == before_reopen
                            with page.expect_response("**/title") as saved:
                                held.pop().continue_()
                            page.unroute("**/title")
                        else:
                            with page.expect_response("**/title") as saved:
                                save.click()
                        assert saved.value.status == 200, saved.value.text()
                        assert saved.value.json() == {"title": value.strip()}
                        row.get_by_text(shown, exact=True).wait_for()
                        detail.get_by_role("heading", name=shown, exact=True).wait_for()
                        if value:
                            list_route, old_list = buffered_lists.pop()
                            assert old_list.json()["items"][0]["title"] == original_title
                            list_route.fulfill(response=old_list)
                            page.unroute(address + resources)
                            playwright.expect(page.locator("#status")).to_have_text(
                                "1 current resources shown."
                            )
                            assert row.locator(".resource-title").text_content() == new_title
                            assert previous_title == original_title
                        with page.expect_response(
                            lambda response: response.url.split("?", 1)[0] == address + path
                        ) as reopened:
                            row.click()
                        assert reopened.value.json()["title"] == value.strip()
                        detail.get_by_role("heading", name=shown, exact=True).wait_for()
                    assert process_one(
                        load_config(config_path).config,
                        make_conninfo(dsn, options="-c role=oam_queue"),
                        make_conninfo(dsn, options="-c role=oam_content"),
                        models=models,
                        worker_id="title-edit-browser",
                    )
                    after = client.get(path).json()
                    assert (after["title"], after["active_version"], after["operation_id"]) == (
                        "",
                        1,
                        receipt["operation_id"],
                    )
                    assert after["abstract_status"] == "current"
                    assert models.generation_calls == ["abstract"]
                    assert client.get(resources).json()["items"][0]["title"] == ""
                    assert client.get(path + "/original").text == original
                    assert after["passages"]
                    renamed = client.put(path + "/title", json={"title": new_title})
                    assert renamed.status_code == 200, renamed.text
                    assert client.get(path).json() == {**after, "title": new_title}

                    row.click()
                    detail.get_by_role("heading", name=new_title, exact=True).wait_for()
                    detail.get_by_text("Edit title", exact=True).click()
                    detail.get_by_role("textbox", name="Resource title", exact=True).fill("")
                    pending_clear = []
                    page.route("**/title", pending_clear.append)
                    with page.expect_request("**/title"):
                        detail.get_by_role("button", name="Save title", exact=True).click()
                    page.get_by_role("button", name="Retrieve", exact=True).click()
                    page.locator("#query").fill("Example training material")
                    with page.expect_response("**/v1/recall") as recalled:
                        page.locator("#search-form button").click()
                    assert recalled.value.status == 200, recalled.value.text()
                    assert any(
                        citation["source_id"] == receipt["source_id"]
                        for item in recalled.value.json()["items"]
                        for citation in item.get("citations", [])
                    )
                    before_citation = len(reads)
                    row.first.click()
                    page.evaluate("() => fetch('/health/live').then(r => r.ok)")
                    assert len(reads) == before_citation
                    with page.expect_response("**/title") as cleared:
                        pending_clear.pop().continue_()
                    assert cleared.value.json() == {"title": ""}
                    detail.get_by_role("heading", name=receipt["source_id"], exact=True).wait_for()
                    assert errors == []
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def test_browser_reads_insights_connections_and_retrieval_from_public_api(
    removal_database, tmp_path, monkeypatch
):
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
            with playwright.sync_playwright() as api, api.chromium.launch(headless=True) as browser:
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
                    lambda response: asset_statuses.update(
                        {response.url.split("?", 1)[0]: response.status}
                    ),
                )
                try:
                    page.goto(address + "/ui/")
                    assert page.locator("#tenant").count() == 0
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
                    with page.expect_response(f"**/debug/traces/{result['trace_id']}") as opened:
                        page.get_by_role("button", name="Trace", exact=True).click()
                    recording = opened.value.json()
                    assert recording["status"] == "recorded"
                    methods = detail.locator(".trace-methods > details")
                    methods.first.wait_for()
                    assert methods.count() == len(recording["decisions"]["arms"])
                    assert any(SURVIVING_MEMORY in row for row in methods.all_text_contents())
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    page.set_viewport_size({"width": 1440, "height": 1000})
                    page.screenshot(path=str(tmp_path / "trace.png"), full_page=True)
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
                    settings = page.get_by_role("region", name="Configs", exact=True)
                    assert page.get_by_role("navigation", name="Inspector views").is_hidden()
                    settings.get_by_label("Default recall mode", exact=True).select_option("normal")
                    settings.get_by_label("Normal context budget (tokens)", exact=True).fill("4000")
                    settings.get_by_role("button", name="Save changes", exact=True).click()
                    page.get_by_text("Settings saved.", exact=True).wait_for()
                    page.get_by_role("button", name="Sign out", exact=True).click()

                    page.locator("#user").fill(USER)
                    page.locator("#credential").fill(
                        database.headers["Authorization"].removeprefix("Bearer ")
                    )
                    page.locator("#connect-form button").click()
                    page.get_by_role("button", name="Configs", exact=True).click()
                    library = settings.locator("#library-settings")
                    library.locator("summary").click()
                    mode = library.get_by_role("combobox", name="Indexing mode", exact=True)
                    abstracts = library.get_by_role(
                        "checkbox", name="Generate abstracts", exact=True
                    )
                    playwright.expect(mode).to_have_value("light")
                    playwright.expect(abstracts).to_be_disabled()
                    mode.select_option(label="Generative")
                    playwright.expect(abstracts).to_be_enabled()
                    with page.expect_response("**/library-settings") as library_saved:
                        library.get_by_role("button", name="Save changes", exact=True).click()
                    assert library_saved.value.status == 200
                    assert library_saved.value.json()["effective"]["indexing_mode"] == "generative"
                    library.locator("summary").click()
                    settings.get_by_text("Normal retrieval settings", exact=True).click()
                    normal = settings.get_by_label("Normal context budget (tokens)", exact=True)
                    assert normal.input_value() == "4000"
                    assert not settings.locator('[name*="personal_evidence"]').count()
                    fast_settings = settings.get_by_text("Fast retrieval settings", exact=True)
                    fast_settings.click()
                    settings.locator('[name="fast.fused_candidates"]').fill("64")
                    settings.locator('[name="fast.max_results"]').fill("60")
                    save = settings.get_by_role("button", name="Save changes", exact=True)
                    save.click()
                    page.get_by_text("Settings saved.", exact=True).wait_for()
                    fast_settings.click()
                    settings.locator(".config-setting").filter(
                        has=page.locator('[name="fast.max_results"]')
                    ).get_by_role(
                        "button", name="Reset Max results to server default", exact=True
                    ).click()
                    with page.expect_response("**/retrieval-settings") as reset:
                        save.click()
                    assert reset.value.json()["effective"]["fast.max_results"] == 64
                    page.get_by_role("button", name="Retrieve", exact=True).click()
                    mode = page.locator("#recall-level")
                    assert mode.input_value() == "fast"
                    mode.select_option("")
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
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def test_browser_uploads_and_displays_relative_markdown_images(core_database, tmp_path):
    from PIL import Image

    _, _, root_headers = core_database
    original = tmp_path / "报告 v1.2.md"
    original.write_bytes(
        b"![literal](figures/100%.png)\n![encoded](./figures/100%25.png)\n"
        b"~~~\r![example](figures/100%.png)\r~~~\r![chart](figures/chart.jpg)\r"
        b"![external](https://unused.example.test/chart.png)"
    )
    images = [tmp_path / "100%.png", tmp_path / "chart.jpg"]
    for width, image in enumerate(images, start=2):
        Image.new("RGB", (width, 3)).save(image)

    app = create_api_only_app(ROOT / "configs/oam.yaml")
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            with httpx.Client(base_url=address, headers=root_headers, trust_env=False) as client:
                created = client.post("/v1/users", json={"user_id": "reader"})
                assert created.status_code == 201, created.text
                secret = created.json()["secret"]
            with playwright.sync_playwright() as api, api.chromium.launch(headless=True) as browser:
                page = browser.new_page(locale="en-US")
                page.set_default_timeout(6000)
                errors, downloads = [], []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on("request", lambda req: downloads.append(req.url))
                page.goto(address + "/ui/")
                page.locator("#user").fill("reader")
                page.locator("#credential").fill(secret)
                page.locator("#connect-form button").click()
                page.get_by_role("button", name="Library", exact=True).click()
                page.locator("#new-resource").click()
                page.locator(".resource-inputs select").select_option("file")
                picker = page.get_by_label("Markdown images (optional)", exact=True)
                assert picker.is_hidden()
                page.get_by_label("Original file", exact=True).set_input_files(original)
                assert picker.is_visible()
                picker.set_input_files(images)
                with page.expect_response(
                    lambda r: r.request.method == "POST" and r.url.endswith("/resources")
                ) as response:
                    page.get_by_role("button", name="Create Resource").click()
                assert response.value.status == 202, response.value.text()
                source = response.value.json()["source_id"]
                page.locator(f'#item-list [data-unit-id="{source}"]').click()
                reader = page.locator("#detail article")
                reader.get_by_text("external", exact=False).wait_for()
                playwright.expect(reader.locator("img")).to_have_count(3)
                for name, width in [("literal", 2), ("encoded", 2), ("chart", 3)]:
                    image = reader.get_by_role("img", name=name, exact=True)
                    playwright.expect(image).to_have_js_property("naturalWidth", width)
                assert len([url for url in downloads if "asset=" in url]) == 2
                assert not any("unused.example.test" in url for url in downloads)
                page.get_by_text("Edit title", exact=True).click()
                page.get_by_label("Resource title", exact=True).fill("Quarterly report")
                page.get_by_role("button", name="Save title", exact=True).click()
                page.locator("#detail").get_by_role("heading", name="Quarterly report").wait_for()
                for file, label in [
                    (original, "Download original"),
                    (images[0], "Download original · figures/100%.png"),
                    (images[1], "Download original · figures/chart.jpg"),
                ]:
                    with page.expect_download() as saved:
                        page.locator("#detail").get_by_role(
                            "button", name=label, exact=True
                        ).click()
                    assert saved.value.suggested_filename == file.name
                    assert saved.value.path().read_bytes() == file.read_bytes()
                assert errors == []
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()
