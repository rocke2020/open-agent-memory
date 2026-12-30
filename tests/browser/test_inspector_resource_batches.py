"""Exercise Library uploads, ZIP import and original-file export through the Inspector."""

import socket
from io import BytesIO
from threading import Thread
from zipfile import ZipFile

import pytest
import uvicorn
from test_inspector_ui import playwright

from oam.api.app import create_app
from oam.db.sources import SourceNotFound
from oam.resources.collections import prepare_archive

ORIGINALS = {"first": b"First original\r\n", "second": b"Second original\x00\xff"}


class ResourceRuntime:
    members = ()
    unavailable = None
    import_status = "succeeded"
    default_mode = "light"
    metadata = {"filename": "../笔记.txt", "file_upload": True}

    def authenticate(self, actor):
        assert actor == "synthetic-key"

    def library_settings(self, actor, user_id):
        self.check_scope(actor, user_id)
        return {"effective": {"indexing_mode": self.default_mode}}

    def retain(self, actor, body, idempotency_key, **upload):
        self.check_scope(actor, body.user_id)
        self.document = body.model_dump(exclude_unset=True)
        return {"operation_id": "new", "revision": 1}

    def preflight_revision(self, actor, user_id, resource_id, if_match, idempotency_key):
        self.check_scope(actor, user_id)
        assert (resource_id, if_match) == ("first", 2)

    def revise_resource(
        self, actor, user_id, resource_id, body, idempotency_key, if_match, **upload
    ):
        self.check_scope(actor, user_id)
        self.document = body.model_dump(exclude_unset=True)
        return {"operation_id": "revised", "revision": 3}

    def list_memories(self, actor, user_id, **options):
        self.check_scope(actor, user_id)
        return {"items": []}

    def memory_stats(self, actor, user_id, *, count_only=False):
        self.check_scope(actor, user_id)
        return {"resource_count": 2}

    def get_profile(self, actor, user_id, *options):
        self.check_scope(actor, user_id)
        return {"profile_revision": None}

    def list_resources(self, actor, user_id, *, after, **options):
        self.check_scope(actor, user_id)
        key = "second" if after else "first"
        return {"items": [self.item(key)], "next_after": None if after else key}

    @staticmethod
    def item(key):
        return {
            "resource_id": key,
            "title": f"{key.capitalize()} resource",
            "media_type": "text/plain",
            "active_version": 2,
            "byte_length": len(ORIGINALS[key]),
        }

    def get_resource(self, actor, user_id, resource_id, **options):
        self.check_scope(actor, user_id)
        return {**self.item(resource_id), "metadata": self.metadata, "passages": []}

    def get_resource_original(self, actor, user_id, resource_id, *, version):
        self.check_scope(actor, user_id)
        assert version == 2
        if resource_id == self.unavailable:
            raise SourceNotFound(resource_id)
        return ORIGINALS[resource_id], "text/plain"

    def resource_collection(self, actor, user_id, **options):
        self.check_scope(actor, user_id)
        if options.get("preflight"):
            return {}
        if "operation_id" in options:
            assert options["operation_id"] == "op_zip"
            return {
                "operation_id": "op_zip",
                "status": self.import_status,
                "members": [
                    {
                        "key": child.key,
                        "outcome": "indexed" if child.key.endswith(".txt") else "skipped",
                        "error": None if child.key.endswith(".txt") else "unsupported_format",
                    }
                    for child in self.members
                ],
            }
        self.members = prepare_archive(options["content"])
        return {"operation_id": "op_zip", "reused": False}

    @staticmethod
    def check_scope(actor, user_id):
        assert (actor, user_id) == ("synthetic-key", "alice")


@pytest.fixture
def resources_page(tmp_path, monkeypatch):
    monkeypatch.delenv("OAM_ROOT_API_KEY", raising=False)
    monkeypatch.delenv("OAM_OPERATOR_API_KEY", raising=False)
    for name in ("VLM_MODEL", "OAM_EMBEDDING_MODEL", "VLM_API_KEY", "OAM_EMBEDDING_KEY"):
        monkeypatch.setenv(name, "fixture")
    for name in ("VLM_BASE_URL", "OAM_EMBEDDING_URL"):
        monkeypatch.setenv(name, "http://127.0.0.1:1/v1")
    config = tmp_path / "inspector-test.yaml"
    config.write_text(
        "auth: {mode: api_key}\nworker: {embedded_enabled: false}\n", encoding="utf-8"
    )
    runtime = ResourceRuntime()
    app = create_app(config, runtime=runtime)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", ws="none"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/ui/"
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            with playwright.sync_playwright() as driver, driver.chromium.launch() as browser:
                page = browser.new_page(locale="en-US", viewport={"width": 320, "height": 844})
                page.set_default_timeout(3500)
                errors = []
                assets = {}
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on("response", lambda r: assets.update({r.url.partition("?")[0]: r.status}))
                page.goto(url + "?view=resources", timeout=10000)
                page.locator("#user").fill("alice")
                page.locator("#credential").fill("synthetic-key")
                page.get_by_role("button", name="Connect", exact=True).click()
                page.get_by_role("button", name="First resource", exact=False).wait_for()
                yield page, runtime
                assert not errors
                for asset in (
                    "styles.css",
                    "app.js",
                    "locales.js",
                    "entity-graph.js",
                    "memory-constellation.js",
                ):
                    assert assets[url + asset] == 200
                assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        finally:
            server.should_exit = True
            thread.join(timeout=5)


def toggle_zip(page):
    page.get_by_role("button", name="Upload options", exact=True).click()
    page.get_by_role("button", name="Batch upload", exact=True).click()


def choose_zip(page, files):
    archive = BytesIO()
    with ZipFile(archive, "w") as zipped:
        for name, content in files.items():
            zipped.writestr(name, content)
    toggle_zip(page)
    page.get_by_label("ZIP archive", exact=True).set_input_files(
        {"name": "project.zip", "mimeType": "application/zip", "buffer": archive.getvalue()}
    )


@pytest.mark.parametrize(
    ("kind", "choice"), [("text", "light"), ("url", "generative"), ("file", "light"), ("file", "")]
)
def test_library_indexing_mode_reaches_document_admission(resources_page, kind, choice):
    page, runtime = resources_page
    page.get_by_role("button", name="Add Resource", exact=True).click()
    mode = page.get_by_role("combobox", name="Indexing mode", exact=True)
    assert mode.is_visible()
    playwright.expect(mode.locator("option:checked")).to_have_text("Light · Use collection default")
    assert mode.input_value() == ""
    choices = mode.locator("option").evaluate_all("options => options.map(option => option.value)")
    assert choices == ["", "light", "generative"]
    if choice:
        mode.select_option(choice)
    method = page.get_by_role("combobox", name="Input", exact=True)
    assert method.locator("option").all_text_contents() == ["Upload file", "Text", "HTTPS URL"]
    assert method.input_value() == "file"
    assert page.get_by_label("Original file").is_visible()
    assert page.get_by_label("Original text").is_hidden()
    if kind != "file":
        method.select_option(kind)
    if kind == "file":
        page.get_by_label("Original file").set_input_files(
            {"name": "notes.txt", "mimeType": "text/plain", "buffer": b"Library notes"}
        )
    elif kind == "url":
        page.get_by_label("HTTPS URL", exact=True).fill("https://example.org/report.html")
    else:
        page.get_by_label("Original text").fill("Library notes")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.get_by_role("button", name="Create Resource", exact=True).click()
    page.get_by_role("heading", name="Durable operation").wait_for()
    if choice:
        assert runtime.document["indexing_mode"] == choice
    else:
        assert "indexing_mode" not in runtime.document


def test_revision_keeps_the_indexing_mode_of_the_loaded_version(resources_page):
    page, runtime = resources_page
    runtime.default_mode = "generative"
    runtime.metadata = {"indexing_mode": "light"}
    page.get_by_role("button", name="First resource", exact=False).click()
    page.get_by_role("button", name="Revise", exact=True).click()
    mode = page.get_by_label("Indexing mode")
    playwright.expect(mode.locator("option").first).to_have_text(
        "Generative · Use collection default"
    )
    assert mode.input_value() == "light"
    page.get_by_label("Original text").fill("Revised notes")
    page.get_by_role("button", name="Create immutable revision").click()
    page.get_by_role("heading", name="Durable operation").wait_for()
    assert runtime.document["indexing_mode"] == "light"


def test_zip_import_uses_the_selected_indexing_mode_and_resets_it(resources_page):
    page, runtime = resources_page
    runtime.default_mode = "generative"
    choose_zip(page, {"notes.txt": b"Library notes"})
    mode = page.get_by_label("Indexing mode")
    assert mode.input_value() == ""
    mode.select_option("light")
    page.locator("#language").select_option("zh-CN")
    assert page.get_by_label("索引模式").input_value() == "light"
    with page.expect_request("**/resource-collections/*/imports?indexing_mode=light"):
        page.get_by_role("button", name="上传 ZIP", exact=True).click()
    page.get_by_text("notes.txt", exact=False).wait_for()
    mode = page.get_by_label("索引模式")
    assert mode.input_value() == ""
    playwright.expect(mode.locator("option:checked")).to_have_text(
        "使用生成模型 · 使用记忆集合默认值"
    )


def test_reopened_zip_ignores_older_default_mode(resources_page):
    page, _ = resources_page
    pending = []
    settings = "**/library-settings"
    page.route(settings, pending.append)
    with page.expect_request(settings):
        toggle_zip(page)
    toggle_zip(page)
    with page.expect_request(settings):
        toggle_zip(page)
    mode = page.get_by_label("Indexing mode")
    inherited = mode.locator("option").first
    pending.pop().fulfill(json={"effective": {"indexing_mode": "generative"}})
    playwright.expect(inherited).to_have_text("Generative · Use collection default")
    with page.expect_response(settings) as older:
        pending.pop().fulfill(json={"effective": {"indexing_mode": "light"}})
    older.value.finished()
    page.evaluate(
        "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
    )
    assert inherited.text_content() == "Generative · Use collection default"
    assert mode.input_value() == ""


def test_changing_zip_indexing_mode_after_failure_uses_a_fresh_key(resources_page):
    page, _ = resources_page
    choose_zip(page, {"notes.txt": b"Library notes"})
    mode = page.get_by_label("Indexing mode")
    submit = page.get_by_role("button", name="Upload ZIP", exact=True)
    mode.select_option("light")
    light = "**/resource-collections/*/imports?indexing_mode=light"
    page.route(light, lambda route: route.fulfill(status=503, json={}))
    with page.expect_request(light) as first:
        submit.click()
    playwright.expect(mode).to_be_enabled()
    assert mode.input_value() == "light"
    mode.select_option("generative")
    with page.expect_request("**/resource-collections/*/imports?indexing_mode=generative") as retry:
        submit.click()
    assert retry.value.headers["idempotency-key"] != first.value.headers["idempotency-key"]
    page.get_by_text("notes.txt", exact=False).wait_for()


def test_batch_upload_sends_zip_and_displays_member_outcomes(resources_page):
    page, runtime = resources_page

    page.get_by_role("button", name="Select originals", exact=True).click()
    page.get_by_role("button", name="Load more", exact=True).click()
    page.get_by_role("checkbox", name="Select Second resource", exact=True).wait_for()
    page.get_by_role("button", name="Select shown", exact=True).click()

    choose_zip(page, {"project/a.txt": b"Retained first file\n", "project/b.bin": b"\0unsupported"})
    uploads = []
    import_path = "**/resource-collections/*/imports"
    page.route(import_path, uploads.append)
    with page.expect_request(import_path):
        page.get_by_role("button", name="Upload ZIP", exact=True).click()
    with page.expect_download() as saved:
        page.get_by_role("button", name="Export ZIP (2)", exact=True).click()
    with ZipFile(saved.value.path()) as zipped:
        assert len(zipped.namelist()) == 2
    uploads.pop().continue_()
    page.get_by_text("project/a.txt", exact=False).wait_for()
    assert page.get_by_text("project/b.bin", exact=False).is_visible()
    assert page.get_by_text("unsupported_format", exact=False).is_visible()
    assert {child.key: child.content for child in runtime.members} == {
        "project/a.txt": b"Retained first file\n",
        "project/b.bin": b"\0unsupported",
    }
    page.get_by_role("button", name="First resource", exact=False).click()
    toggle_zip(page)
    toggle_zip(page)
    page.get_by_role("button", name="Refresh import status", exact=True).click()
    page.get_by_text("project/a.txt", exact=False).wait_for()
    assert page.get_by_role("button", name="Export ZIP (2)", exact=True).is_enabled()


def test_zip_import_still_shows_receipt_after_resource_deletion(resources_page):
    page, runtime = resources_page
    choose_zip(page, {"after.txt": b"After deletion"})
    page.get_by_role("button", name="First resource", exact=False).click()
    page.route(
        "**/resources/first",
        lambda route: route.fulfill(
            status=202, json={"cleanup_operation_id": "delete-op", "cleanup_status": "queued"}
        ),
    )
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response("**/resources"):
        page.locator("#detail").get_by_role("button", name="Delete Resource", exact=True).click()
    page.get_by_role("button", name="Upload ZIP", exact=True).click()
    page.get_by_text("after.txt", exact=False).wait_for()
    runtime.import_status = "partial_failed"
    page.get_by_role("button", name="Refresh import status", exact=True).click()
    page.get_by_text("Operation partial.", exact=True).wait_for()


@pytest.mark.parametrize("trigger", ["tab_return", "navigation"])
def test_library_recheck_preserves_edits_to_open_detail(resources_page, trigger):
    page, runtime = resources_page
    pending = []
    if trigger == "tab_return":
        page.locator("#item-list .list-item").click()
        page.get_by_text("Edit title", exact=True).wait_for()
    page.route("**/users/alice/resources", pending.append)
    page.clock.set_fixed_time("2030-01-01T00:00:00Z")
    with page.expect_request("**/users/alice/resources"):
        if trigger == "navigation":
            page.locator('[data-view="memories"]').click()
            page.locator('[data-view="resources"]').click()
        else:
            page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    if trigger == "navigation":
        page.locator("#item-list .list-item").click()
    title = page.get_by_label("Resource title", exact=True)
    page.get_by_text("Edit title", exact=True).click()
    title.fill("My draft title")
    labels = page.get_by_label("Labels (comma-separated)", exact=True)
    labels.fill("work in progress")
    pending.pop().fulfill(json={"items": [runtime.item("second")]})
    page.locator("#item-list").get_by_text("Second resource", exact=True).wait_for()
    assert labels.input_value() == "work in progress"
    assert title.input_value() == "My draft title"


def test_empty_library_rechecks_list_on_tab_return(resources_page):
    page, _ = resources_page
    page.route("**/users/alice/resources", lambda r: r.fulfill(json={"items": []}), times=1)
    page.locator("#refresh-list").click()
    page.locator("#item-list").get_by_text("No current resources are available.").wait_for()
    page.clock.set_fixed_time("2030-01-01T00:00:00Z")
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    page.locator("#item-list").get_by_text("First resource", exact=True).wait_for()
    assert page.locator(".detail-panel").is_hidden()


def test_stale_library_reconciles_rows_without_opening_detail(resources_page):
    page, runtime = resources_page
    page.locator('[data-view="memories"]').click()
    page.clock.set_fixed_time("2030-01-01T00:00:00Z")
    pending = []
    page.route("**/users/alice/resources", pending.append)
    page.locator('[data-view="resources"]').click()
    page.locator("#item-list").get_by_text("First resource", exact=True).wait_for()
    pending.pop().fulfill(json={"items": [runtime.item("second")]})
    page.locator("#item-list").get_by_text("Second resource", exact=True).wait_for()
    assert page.locator(".detail-panel").is_hidden()


@pytest.mark.parametrize("obsolete_status", [200, 503])
def test_filtered_library_survives_upload_and_status_invalidations(resources_page, obsolete_status):
    page, runtime = resources_page
    choose_zip(page, {"test.txt": b"Test"})
    filtered = "**/resources?q=second"
    upload = "**/resource-collections/*/imports*"
    status = "**/resource-collection-imports/*"
    lists, uploads, statuses = [], [], []
    page.route(filtered, lambda r: r.fulfill(json={"items": [runtime.item("second")]}))
    page.route(filtered, lists.append, times=2)
    page.route(upload, uploads.append)
    page.route(status, statuses.append)
    with page.expect_request(upload):
        page.get_by_role("button", name="Upload ZIP", exact=True).click()
    page.get_by_label("Content or filename", exact=True).fill("second")
    with page.expect_request(filtered):
        page.get_by_role("button", name="Apply filters").click()
    with page.expect_request(status):
        uploads.pop().fulfill(json={"operation_id": "op_zip", "reused": False})
    with page.expect_request(filtered):
        lists.pop().fulfill(status=obsolete_status, json={"items": []})
    statuses.pop().fulfill(json={"status": "succeeded", "members": []})
    playwright.expect(page.get_by_role("button", name="Refresh import status")).to_be_enabled()
    lists.pop().fulfill(json={"items": []})
    page.locator("#item-list").get_by_text("Second resource", exact=True).wait_for()


def test_refresh_does_not_select_a_revised_original_for_export(resources_page):
    page, runtime = resources_page
    page.get_by_role("button", name="Select originals", exact=True).click()
    selected = page.get_by_role("checkbox", name="Select First resource", exact=True)
    selected.check()
    revised = {**runtime.item("first"), "active_version": 3}
    page.route("**/resources", lambda route: route.fulfill(json={"items": [revised]}))
    page.locator("#refresh-list").click()
    playwright.expect(selected).not_to_be_checked()
    playwright.expect(page.locator("#export-originals")).to_be_disabled()


def test_import_status_localizes_running_and_partial_failure(resources_page):
    page, runtime = resources_page
    runtime.import_status = "running"
    choose_zip(page, {"test.txt": b"Test"})
    page.locator("#language").select_option("zh-CN")
    page.get_by_role("button", name="上传 ZIP", exact=True).click()
    page.get_by_text("操作状态：处理中。", exact=True).wait_for()

    runtime.import_status = "partial_failed"
    page.get_by_role("button", name="刷新导入状态", exact=True).click()
    page.get_by_text("操作状态：部分完成。", exact=True).wait_for()


def test_import_refresh_preserves_export_selection_made_while_list_is_loading(resources_page):
    page, _ = resources_page
    choose_zip(page, {"test.txt": b"Test"})
    page.get_by_role("button", name="Upload ZIP", exact=True).click()
    refresh = page.get_by_role("button", name="Refresh import status", exact=True)
    playwright.expect(refresh).to_be_enabled()
    page.get_by_role("button", name="Load more", exact=True).click()
    page.get_by_role("button", name="Second resource", exact=False).wait_for()

    lists = []
    list_path = "**/v1/users/alice/resources"
    page.route(list_path, lists.append)
    with page.expect_request(list_path):
        refresh.click()
    page.get_by_role("button", name="Select originals", exact=True).click()
    second = page.get_by_role("checkbox", name="Select Second resource", exact=True)
    second.check()
    lists.pop().continue_()
    playwright.expect(refresh).to_be_enabled()
    playwright.expect(second).to_be_checked(timeout=1500)
    assert page.get_by_role("button", name="Export ZIP (1)", exact=True).is_enabled()


def test_import_refresh_preserves_pending_pagination(resources_page):
    page, _ = resources_page
    choose_zip(page, {"test.txt": b"Test"})
    page.get_by_role("button", name="Upload ZIP", exact=True).click()
    refresh = page.get_by_role("button", name="Refresh import status", exact=True)
    playwright.expect(refresh).to_be_enabled()

    pages = []
    page_two = "**/v1/users/alice/resources?after=first"
    page.route(page_two, pages.append)
    with page.expect_request(page_two):
        page.get_by_role("button", name="Load more", exact=True).click()
    refresh.click()
    playwright.expect(refresh).to_be_enabled()
    pages.pop().continue_()
    page.get_by_role("button", name="Second resource", exact=False).wait_for(timeout=1500)


def test_library_download_is_a_quiet_action_beside_edit_title(resources_page):
    page, _ = resources_page
    page.get_by_role("button", name="First resource", exact=False).click()
    edit = page.get_by_text("Edit title", exact=True)
    download = page.locator("#detail").get_by_role("button", name="Download original", exact=True)
    edit_box, button_box = edit.bounding_box(), download.bounding_box()
    assert button_box["x"] >= edit_box["x"] + edit_box["width"]
    assert (
        edit_box["y"]
        <= button_box["y"] + button_box["height"] / 2
        <= edit_box["y"] + edit_box["height"]
    )
    playwright.expect(download).to_have_css("border-top-width", "0px")
    edit.focus()
    page.keyboard.press("Tab")
    playwright.expect(download).to_be_focused()


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({"filename": "folder/笔记.txt", "file_upload": True}, "笔记.txt"),
        ({"filename": "README", "file_upload": True}, "README"),
        ({"filename": "document"}, "document.txt"),
    ],
)
def test_library_download_preserves_uploaded_names_and_pasted_text(
    resources_page, metadata, expected
):
    page, runtime = resources_page
    runtime.metadata = metadata
    page.get_by_role("button", name="First resource", exact=False).click()
    with page.expect_download() as saved:
        page.locator("#detail").get_by_role("button", name="Download original", exact=True).click()
    assert saved.value.suggested_filename == expected
    assert saved.value.path().read_bytes() == ORIGINALS["first"]


def test_batch_export_downloads_selected_versioned_originals_across_pages(resources_page):
    page, runtime = resources_page
    downloads = []
    page.on("download", downloads.append)
    page.get_by_role("button", name="Select originals", exact=True).click()
    page.get_by_role("checkbox", name="Select First resource", exact=True).check()
    page.get_by_role("button", name="Load more", exact=True).click()
    page.get_by_role("checkbox", name="Select Second resource", exact=True).check()
    assert page.get_by_role("checkbox", name="Select First resource", exact=True).is_checked()

    runtime.unavailable = "second"
    download = page.get_by_role("button", name="Export ZIP (2)", exact=True)
    with page.expect_response("**/resources/second/original?version=2") as denied:
        download.click()
    assert denied.value.status == 404
    page.locator("#status[data-state=error]").get_by_text("Second resource", exact=False).wait_for()
    assert not downloads

    runtime.unavailable = None
    with page.expect_download() as saved:
        download.click()
    assert saved.value.suggested_filename == "resource-originals.zip"
    with ZipFile(saved.value.path()) as zipped:
        assert zipped.namelist() == ["笔记.txt", "笔记 (1).txt"]
        assert zipped.read("笔记.txt") == ORIGINALS["first"]
        assert zipped.read("笔记 (1).txt") == ORIGINALS["second"]
