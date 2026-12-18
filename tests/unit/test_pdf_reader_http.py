"""Public PDF reader contracts exercised without a database or model provider."""

from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from oam.api.app import create_app
from oam.api.runtime import AuthorizationFailed, DatabaseRuntime
from oam.auth.credentials import AuthorizedUser
from oam.config import load_config
from oam.db.inspection import SourceInspector

CONFIG = Path("configs/oam.yaml")
PAGE = "/v1/users/reader/resources/report/pages/2"


class ReaderHarness(DatabaseRuntime):
    def __init__(self):
        self.config = load_config(CONFIG).config
        self.pool = SimpleNamespace(connection=self.connect)
        self.connections = 0
        self.can_write = True

    @contextmanager
    def connect(self):
        self.connections += 1
        try:
            yield object()
        finally:
            self.connections -= 1

    def _authorize(self, connection, actor, user_id, capability):
        if user_id != "reader" or (capability == "resource:write" and not self.can_write):
            raise AuthorizationFailed
        return AuthorizedUser("test-key", "tenant", "user:reader", user_id, frozenset({capability}))


def client(runtime):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(CONFIG, runtime=runtime)),
        base_url="http://test",
        headers={"Authorization": "Bearer synthetic"},
    )


async def test_pdf_routes_require_version_and_positive_page():
    async with client(ReaderHarness()) as http:
        for suffix in ("", "/image"):
            response = await http.get(PAGE + suffix)
            assert response.status_code == 422
            response = await http.get(PAGE.replace("/2", "/0") + suffix, params={"version": 1})
            assert response.status_code == 422
        response = await http.post(PAGE + "/conversions?version=1", json={"method": "unknown"})
        assert response.status_code == 422


def blank_original(monkeypatch):
    from oam.db.pdf_renditions import PdfRenditionRepository

    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=120, height=160)
    output = BytesIO()
    writer.write(output)

    def read(self, connection, authority, resource_id, *, expected_version):
        assert authority.allows("memory:read")
        if resource_id == "report" and expected_version == 7:
            return output.getvalue(), "application/pdf"
        return None

    monkeypatch.setattr(SourceInspector, "get_original", read)
    monkeypatch.setattr(PdfRenditionRepository, "require_active", lambda *args, **kwargs: None)
    return output.getvalue()


async def test_document_and_page_replacement_require_exact_version_and_write_access(monkeypatch):
    from oam.db.pdf_renditions import PdfRenditionRepository

    runtime = ReaderHarness()
    blank_original(monkeypatch)
    reservations = []

    def submit(
        self,
        connection,
        authority,
        resource_id,
        *,
        version,
        page,
        method,
        page_count,
        max_pending_per_user,
    ):
        assert authority.capabilities == {"memory:read", "resource:write"}
        reservations.append((resource_id, version, page, method, page_count))
        return {"state": "pending", "method": method, "scope": "page" if page else "document"}

    monkeypatch.setattr(PdfRenditionRepository, "submit_replacement", submit, raising=False)
    async with client(runtime) as http:
        for path, method in [
            (PAGE + "/conversions", "vlm"),
            (PAGE.rsplit("/pages/", 1)[0] + "/conversions", "local"),
        ]:
            response = await http.post(path + "?version=7", json={"method": method})
            assert response.status_code == 202
            assert response.json()["method"] == method
        assert (
            await http.post(
                PAGE.replace("/2", "/4") + "/conversions?version=7", json={"method": "vlm"}
            )
        ).json()["detail"]["code"] == "PdfPageOutOfRange"
        assert (
            await http.post(PAGE + "/conversions?version=5", json={"method": "vlm"})
        ).status_code == 404
        runtime.can_write = False
        assert (
            await http.post(PAGE + "/conversions?version=7", json={"method": "mineru"})
        ).status_code == 404
    assert reservations == [("report", 7, 2, "vlm", 3), ("report", 7, None, "local", 3)]


async def test_read_only_auto_page_serves_single_current_body_during_replacement(monkeypatch):
    from oam.db.pdf_renditions import PdfRendition, PdfRenditionRepository

    runtime = ReaderHarness()
    blank_original(monkeypatch)
    runtime.can_write = False
    summary = {
        "method": "vlm",
        "page_count": 3,
        "ready": 1,
        "pending": 2,
        "failed": 0,
        "state": "processing",
    }
    replacement = {
        "scope": "document",
        "method": "mineru",
        "state": "processing",
        "retryable": False,
    }
    value = {
        "current": PdfRendition("vlm", "source-backed text", {"engine": "vlm"}, "o", "succeeded"),
        "summary": summary,
        "replacement": replacement,
    }
    monkeypatch.setattr(PdfRenditionRepository, "page_state", lambda *a, **kw: value, raising=False)
    async with client(runtime) as http:
        result = await http.get(PAGE + "?version=7")
        assert result.status_code == 200 and result.headers["cache-control"] == "private, no-store"
        page = result.json()
        assert (page["method"], page["markdown"], page["state"]) == (
            "vlm",
            "source-backed text",
            "ready",
        )
        assert page["replacement"] == replacement and page["pdf_markdown"] == summary
        assert page["available_conversions"] == []
        value.update(
            current=PdfRendition("vlm", None, {}, "queued-job", "accepted"), replacement=None
        )
        pending = (await http.get(PAGE + "?version=7")).json()
        assert (pending["state"], pending["operation_status"], pending["operation_id"]) == (
            "pending",
            "pending",
            "queued-job",
        )
        assert not pending["markdown"]
        assert (await http.get(PAGE.replace("/2", "/4") + "?version=7")).status_code == 422


async def test_existing_native_fallback_retained_partial_and_png_are_version_bound(monkeypatch):
    from oam.db.pdf_renditions import PdfRenditionRepository
    from oam.db.sources import SourceNotFound
    from oam.resources.pdf_markdown_format import PDF_MARKDOWN_MAX_BYTES

    runtime = ReaderHarness()
    blank_original(monkeypatch)
    allowed = True

    def check(self, connection, authority, resource_id, *, version):
        if not allowed or version != 7:
            raise SourceNotFound(resource_id)

    def state(self, connection, authority, resource_id, *, version, page):
        check(self, connection, authority, resource_id, version=version)
        return {"current": None, "summary": None, "replacement": None}

    monkeypatch.setattr(PdfRenditionRepository, "page_state", state, raising=False)
    monkeypatch.setattr(PdfRenditionRepository, "require_active", check)
    details = {"active_version": 7, "passages": [], "passages_truncated": False}
    monkeypatch.setattr(SourceInspector, "get_resource", lambda *a, **kw: details)
    async with client(runtime) as http:
        page = (await http.get(PAGE + "?version=7")).json()
        assert (page["page"], page["page_count"], page["state"], page["markdown"]) == (
            2,
            3,
            "no_text",
            "",
        )
        raw = await http.get(PAGE + "/image?version=7")
        assert raw.status_code == 200 and raw.content.startswith(b"\x89PNG")
        details["passages"] = [
            {"text": "Retained OCR", "locator": {"extraction_method": "mineru"}},
            {
                "text": "表" * (PDF_MARKDOWN_MAX_BYTES // 3 + 1),
                "locator": {"extraction_method": "mineru"},
            },
        ]
        page = (await http.get(PAGE + "?version=7")).json()
        assert page["content_origin"] == "retained_mineru" and page["passages_truncated"]
        assert (
            page["markdown"].startswith("Retained OCR")
            and len(page["markdown"].encode()) <= PDF_MARKDOWN_MAX_BYTES
        )
        allowed = False
        assert (await http.get(PAGE + "?version=7")).status_code == 404
        assert (await http.get(PAGE + "/image?version=7")).status_code == 404


@pytest.mark.parametrize("rotated", [False, True])
async def test_mixed_pdf_reading_markdown_links_original_figures_in_source_order(
    monkeypatch, rotated
):
    from oam.db.pdf_renditions import PdfRendition, PdfRenditionRepository
    from oam.db.sources import SourceNotFound

    writer = PdfWriter()
    writer.add_blank_page(width=120, height=160)
    writer.append("conformance/fixtures/medical/bilingual/en-native.pdf", pages=(0, 1))
    for offset, color in enumerate(("#d02030", "#2040d0")):
        image_pdf = BytesIO()
        Image.new("RGB", (90, 50), color).save(image_pdf, "PDF")
        figure = PdfWriter()
        figure.append(image_pdf)
        writer.pages[1].merge_translated_page(figure.pages[0], 60 + 120 * offset, 400)
    body = writer.pages[1].get_contents()
    assert body is not None
    cover = DecodedStreamObject()
    cover.set_data(body.get_data() + b"\nq 0 0 0 rg 60 400 30 50 re f Q\n")
    writer.pages[1][NameObject("/Contents")] = writer._add_object(cover)
    if rotated:
        writer.pages[1].rotate(90)
        writer.pages[1].cropbox.lower_left = (70, 390)
        writer.pages[1].cropbox.upper_right = (500, 750)
    output = BytesIO()
    writer.write(output)
    runtime = ReaderHarness()
    saved = PdfRendition("local", "# Published reading", {"engine": "local"}, "op", "succeeded")
    page_state = {"current": saved, "summary": {"page_count": 2}, "replacement": None}
    still_active = True

    def require_active(self, connection, authority, resource_id, *, version):
        if not still_active or version != 7:
            raise SourceNotFound(resource_id)

    def read(self, connection, authority, resource_id, *, expected_version):
        assert authority.allows("memory:read")
        if resource_id == "report" and expected_version == 7:
            return output.getvalue(), "application/pdf"
        return None

    monkeypatch.setattr(SourceInspector, "get_original", read)
    monkeypatch.setattr(PdfRenditionRepository, "page_state", lambda *a, **kw: page_state)
    monkeypatch.setattr(PdfRenditionRepository, "require_active", require_active)

    async with client(runtime) as http:
        response = await http.get(PAGE + "?version=7")
        assert response.status_code == 200
        source = response.json()
        assert source["markdown"] == "# Published reading"
        assert source["reading_markdown"] == (
            "# Published reading\n\n"
            "![Figure 1](./2/image?version=7&figure=1)\n\n"
            "![Figure 2](./2/image?version=7&figure=2)"
        )
        for figure, expected in enumerate(((208, 32, 48), (32, 64, 208)), start=1):
            image = await http.get(PAGE + f"/image?version=7&figure={figure}")
            assert image.status_code == 200 and image.headers["content-type"] == "image/png"
            with Image.open(BytesIO(image.content)) as decoded:
                width = 160 if rotated and figure == 1 else 180
                assert decoded.size == ((100, width) if rotated else (width, 100))
                rgb = decoded.convert("RGB")
                actual = rgb.getpixel((50, 90) if rotated else (90, 50))
                assert isinstance(actual, tuple)
                assert all(abs(a - b) <= 4 for a, b in zip(actual, expected, strict=True))
                if figure == 1:
                    assert rgb.getpixel((50, 20) if rotated else (20, 50)) == (0, 0, 0)
        assert (await http.get(PAGE + "/image?version=7&figure=3")).status_code == 422
        assert (await http.get(PAGE + "/image?version=7&figure=0")).status_code == 422
        assert (await http.get(PAGE + "/image?version=6&figure=1")).status_code == 404
        assert (
            await http.get(PAGE.replace("/reader/", "/other/") + "/image?version=7&figure=1")
        ).status_code == 404
        page_state.update(current=None, summary=None)
        legacy = (await http.get(PAGE + "?version=7")).json()
        assert legacy["state"] == "ready"
        assert legacy["reading_markdown"].startswith(legacy["markdown"] + "\n\n![Figure 1]")
        # The original lookup still succeeds, but a revision makes it inactive before return.
        still_active = False
        assert (await http.get(PAGE + "?version=7")).status_code == 404
        assert (await http.get(PAGE + "/image?version=7&figure=1")).status_code == 404


@pytest.mark.parametrize(
    ("origin", "rotated_stamp"),
    [("native_text", False), ("native_layout", False), ("native_layout", True)],
)
async def test_pdf_reader_crops_captioned_vector_figure_in_its_column(
    monkeypatch, origin, rotated_stamp
):
    from oam.db.pdf_renditions import PdfRendition, PdfRenditionRepository

    writer = PdfWriter()
    font = DictionaryObject(
        {
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    for caption in (b"Fig. 1 shows the topology in the text.", b"Figure 1: Service topology."):
        page = writer.add_blank_page(600, 500)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        stream = DecodedStreamObject()
        stream.set_data(
            b"q 1 0 0 rg 35 320 180 65 re f\n"
            b"0 0 1 rg 340 315 40 35 re f\n"
            b"0 1 0 rg 410 335 40 50 re f\n"
            b"0 0 1 rg 470 315 40 35 re f Q\n"
            + (
                b"BT /F1 18 Tf 65 455 Td (Section heading) Tj ET\n"
                if origin == "native_layout"
                else b""
            )
            + b"BT /F1 12 Tf 65 385 Td (Queue traffic is metered.) Tj ET\n"
            b"BT /F1 12 Tf 352 330 Td (Queue label) Tj ET\n"
            b"BT /F1 12 Tf 314 270 Td ("
            + caption
            + b") Tj ET\n"
            + (
                b"BT /F1 22 Tf 0 1 -1 0 30 40 Tm (REPORT 8263 REV A) Tj ET"
                if rotated_stamp
                else b""
            )
        )
        page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)

    saved = PdfRendition(
        "local",
        "Queue traffic is metered.\nQueue label\nFigure 1: Service topology.",
        {"content_origin": origin},
        "op",
        "succeeded",
    )
    page_state = {"current": saved, "summary": {"page_count": 2}, "replacement": None}
    monkeypatch.setattr(PdfRenditionRepository, "page_state", lambda *a, **kw: page_state)
    monkeypatch.setattr(PdfRenditionRepository, "require_active", lambda *a, **kw: None)
    monkeypatch.setattr(
        SourceInspector, "get_original", lambda *a, **kw: (output.getvalue(), "application/pdf")
    )

    async with client(ReaderHarness()) as http:
        response = await http.get(PAGE + "?version=7")
        assert response.status_code == 200
        page = response.json()
        assert page["reading_markdown"] == (
            saved.markdown + "\n\n![Figure 1](./2/image?version=7&figure=1)"
        )
        assert "Queue traffic is metered." in page["display_markdown"]
        assert "Figure 1: Service topology." in page["display_markdown"]
        assert "Queue label" not in page["display_markdown"]
        if rotated_stamp:
            assert "REPORT 8263 REV A" in page["display_markdown"].splitlines()
        if origin == "native_layout":
            assert "## Section heading" in page["display_markdown"]
        image = await http.get(PAGE + "/image?version=7&figure=1")
        assert image.status_code == 200
        with Image.open(BytesIO(image.content)) as result:
            rgb = result.convert("RGB")
            colors = set(rgb.get_flattened_data())
            assert (0, 0, 255) in colors and (0, 255, 0) in colors and (255, 0, 0) not in colors
            assert 300 < rgb.width < 600 and rgb.height < 350
        prose = await http.get(PAGE.replace("/2", "/1") + "?version=7")
        assert prose.status_code == 200 and "reading_markdown" not in prose.json()


async def test_equation_reader_identifies_crop_preserves_source_and_rejects_stale_versions(
    monkeypatch,
):
    from test_pdf_layout import fraction_document

    from oam.db.pdf_renditions import PdfRendition, PdfRenditionRepository

    original = fraction_document()
    saved = PdfRendition(
        "local",
        "Native formula fragments dh1",
        {"content_origin": "native_layout"},
        "op",
        "succeeded",
    )
    monkeypatch.setattr(
        PdfRenditionRepository,
        "page_state",
        lambda *a, **kw: {
            "current": saved,
            "summary": {"page_count": 1},
            "replacement": None,
        },
    )
    monkeypatch.setattr(PdfRenditionRepository, "require_active", lambda *a, **kw: None)
    monkeypatch.setattr(
        SourceInspector,
        "get_original",
        lambda *a, **kw: (
            (original.content, "application/pdf") if kw["expected_version"] == 7 else None
        ),
    )
    path = PAGE.replace("/pages/2", "/pages/1")
    async with client(ReaderHarness()) as http:
        response = await http.get(path, params={"version": 7})
        assert response.status_code == 200
        result = response.json()
        assert result["visual_kind"] == "equation"
        assert "## Structured heading" in result["display_markdown"]
        assert "identity term preserves" in result["display_markdown"]
        assert "dh1" not in result["display_markdown"]
        assert result["markdown"] == saved.markdown
        crop = await http.get(path + "/image", params={"version": 7, "figure": 1})
        assert crop.status_code == 200 and crop.headers["content-type"] == "image/png"
        assert (
            await http.get(path + "/image", params={"version": 6, "figure": 1})
        ).status_code == 404
        assert (
            await http.get(
                path.replace("/reader/", "/other/") + "/image", params={"version": 7, "figure": 1}
            )
        ).status_code == 404


@pytest.mark.parametrize(
    ("extra", "font", "prefers_original"),
    [
        ("P", 3, True),
        ("P", 1, False),
        ("Figure 3: Example listing", 1, True),
        ("Algorithm 2: Example steps", 1, True),
        ("Table 5: Example counts", 1, True),
    ],
)
async def test_local_reader_prefers_original_when_the_layout_cannot_be_recovered(
    monkeypatch, extra, font, prefers_original
):
    from test_pdf_layout import document, text

    from oam.db.pdf_renditions import PdfRenditionRepository

    original = document(
        [
            text(72, 680, "The accumulated outputs in this layer are given by:"),
            text(220, 652, "h ="),
            text(244, 656, extra, font=font) if len(extra) == 1 else text(72, 610, extra),
            text(254, 646, "i", size=7),
            text(260, 652, "v"),
        ]
    )
    monkeypatch.setattr(
        PdfRenditionRepository,
        "page_state",
        lambda *a, **kw: {"current": None, "summary": None, "replacement": None},
    )
    monkeypatch.setattr(PdfRenditionRepository, "require_active", lambda *a, **kw: None)
    monkeypatch.setattr(
        SourceInspector, "get_original", lambda *a, **kw: (original.content, "application/pdf")
    )
    async with client(ReaderHarness()) as http:
        response = await http.get(PAGE.replace("/pages/2", "/pages/1"), params={"version": 7})
        assert response.status_code == 200
        result = response.json()
        assert result["state"] == "ready"
        assert result.get("prefer_original_page", False) is prefers_original
        assert "accumulated outputs" in result["markdown"]


async def test_legacy_saved_page_can_navigate_without_a_persisted_count(monkeypatch):
    from oam.db.pdf_renditions import PdfRendition, PdfRenditionRepository

    runtime = ReaderHarness()
    blank_original(monkeypatch)
    saved = PdfRendition("vlm", "Previously converted", {"engine": "vlm"}, "legacy", "succeeded")
    observed = []

    def read(self, connection, authority, resource_id, *, version, page):
        observed.append((resource_id, version, page))
        return {"current": saved, "replacement": None, "summary": None, "legacy_local": False}

    monkeypatch.setattr(PdfRenditionRepository, "page_state", read)
    async with client(runtime) as http:
        page = (await http.get(PAGE + "?version=7")).json()
    assert (page["markdown"], page["page_count"]) == ("Previously converted", 3)
    assert observed == [("report", 7, 2)] * 2


def test_terminal_pdf_error_preserves_retry_policy():
    from oam.api.app import _operation_response
    from oam.operations.state import OperationStatus

    record = SimpleNamespace(
        operation_id="op-test",
        kind="convert_pdf_page",
        source_id="pdf",
        source_version=2,
        status=OperationStatus.FAILED_TERMINAL,
        stage_state={"error": "PdfConversionNeedsReconciliation", "retryable": False},
    )
    result = _operation_response(record)
    assert result.error is not None
    assert (result.error.code, result.error.stage, result.error.retryable) == (
        "PdfConversionNeedsReconciliation",
        "convert_pdf_page",
        False,
    )


async def test_details_return_persisted_page_progress_without_reading_full_pdf(monkeypatch):
    from oam.db.pdf_renditions import PdfRenditionRepository

    runtime = ReaderHarness()
    detail = {
        "resource_id": "report",
        "active_version": 7,
        "media_type": "application/pdf",
        "passages": [],
    }
    progress = {
        "method": "local",
        "page_count": 3,
        "ready": 1,
        "failed": 0,
        "pending": 2,
        "state": "pending",
    }

    def unexpected(*args, **kwargs):
        raise AssertionError("known physical page count must not read or parse the PDF again")

    monkeypatch.setattr(SourceInspector, "get_resource", lambda *args, **kwargs: detail.copy())
    monkeypatch.setattr(SourceInspector, "get_original", unexpected)
    monkeypatch.setattr(
        PdfRenditionRepository, "summary", lambda *args, **kwargs: progress, raising=False
    )
    async with client(runtime) as http:
        response = await http.get(PAGE.rsplit("/pages/", 1)[0] + "?include_page_count=true")
    assert response.status_code == 200
    assert response.json()["pdf_markdown"] == progress
    assert response.json()["page_count"] == 3
    progress.update(page_count=None, ready=0, pending=0, state="discovering")
    async with client(runtime) as http:
        discovering = await http.get(PAGE.rsplit("/pages/", 1)[0] + "?include_page_count=true")
    assert discovering.status_code == 200
    assert discovering.json()["pdf_markdown"]["state"] == "discovering"
    assert "page_count" not in discovering.json()


def test_public_automation_contract_only_submits_whole_document_replacements():
    paths = create_app(CONFIG, runtime=ReaderHarness()).openapi()["paths"]
    base = "/v1/users/{user_id}/resources/{resource_id}"
    assert "post" in paths[base + "/conversions"]
    assert base + "/pages/{page}/conversions" not in paths
    assert "get" in paths[base + "/pages/{page}"]
