from __future__ import annotations

import base64
import json
import os
import sys
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from oam.config import load_config
from oam.contracts.resources import ResourceMediaType
from oam.models.runtime import ModelOutputError, RuntimeModels
from oam.resources import pdf_markdown as engines
from oam.resources.originals import OriginalDescriptor
from oam.resources.pdf_isolated import render_page
from oam.resources.types import ResourceLimitError, ResourceParseError

ROOT = Path(__file__).parents[2]
CONFIG = load_config(ROOT / "configs/oam.yaml").config
FIXTURES = ROOT / "conformance/fixtures/medical/bilingual"


def original(content):
    return OriginalDescriptor.from_bytes(ResourceMediaType.PDF, content)


def pdf(*pages, rotated=False):
    writer = PdfWriter()
    for commands in pages:
        page = writer.add_blank_page(600, 800)
        fonts = DictionaryObject()
        for key, font in (("/F1", "/Helvetica"), ("/F2", "/Helvetica-Bold")):
            fonts[NameObject(key)] = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject(font),
                }
            )
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): fonts})
        stream = DecodedStreamObject()
        stream.set_data("\n".join(commands).encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    if rotated:
        page = writer.pages[-1]
        page.rotate(90)
        page.cropbox.lower_left = (35, 40)
        page.cropbox.upper_right = (460, 760)
        # Rotation, crop, and font resources also occur on inherited page-tree nodes.
        tree = writer._pages.get_object()
        for name in ("/Rotate", "/CropBox", "/Resources"):
            key = NameObject(name)
            tree[key] = page[key]
            for child in writer.pages:
                child.pop(key, None)
    output = BytesIO()
    writer.write(output)
    return original(output.getvalue())


def line(x, y, value, *, bold=False, size=10):
    return f"BT /F{2 if bold else 1} {size} Tf {x} {y} Td ({value}) Tj ET"


def test_local_jump_reads_one_physical_page_and_ignores_ingestion_engine():
    source = pdf([line(40, 700, "Cover")], [], [line(40, 700, "Cargo CA183 *literal*")])
    limits = CONFIG.resource.model_copy(update={"pdf_parser": "mineru"})

    assert engines.read_local_page(source, 3, limits) == (
        3,
        r"Cargo CA183 \*literal\*",
        "native_text",
    )
    assert engines.read_local_page(source, 2, limits) == (3, "", "no_text")
    with pytest.raises(engines.PdfPageOutOfRange):
        engines.read_local_page(source, 4, limits)
    with pytest.raises(ResourceLimitError):
        engines.read_local_page(source, 1, limits.model_copy(update={"max_pdf_pages": 2}))


def test_local_table_retains_blank_cells_literal_pipe_and_source_order():
    rules = [f"40 {y} m 300 {y} l S" for y in (680, 655, 630, 605)]
    rules += [f"{x} 605 m {x} 680 l S" for x in (40, 145, 220, 300)]
    source = pdf(
        [
            line(40, 750, "Operations", bold=True, size=17),
            line(40, 720, "Before table."),
            *rules,
            line(45, 665, "Metric", bold=True),
            line(150, 665, "Scope", bold=True),
            line(225, 665, "2024", bold=True),
            line(45, 640, "Visits | referrals"),
            line(225, 640, "9%"),
            line(45, 615, "Responses"),
            line(150, 615, "Global"),
            line(225, 615, "29%"),
            line(40, 590, "After table."),
            line(40, 25, "12"),
        ]
    )

    _, markdown, origin = engines.read_local_page(source, 1, CONFIG.resource)

    assert origin == "native_layout"
    assert "## Operations" in markdown
    assert markdown.index("Before table.") < markdown.index("Metric")
    assert "| Metric | Scope | 2024 |" in markdown
    assert r"| Visits \| referrals |  | 9% |" in markdown
    assert "| Responses | Global | 29% |" in markdown
    assert markdown.index("29%") < markdown.index("After table.")
    assert markdown.endswith("12")


def test_local_table_with_empty_header_band_keeps_first_data_row():
    rules = [f"40 {y} m 300 {y} l S" for y in (700, 680, 655, 630, 605)]
    rules += [f"{x} 605 m {x} 700 l S" for x in (40, 145, 220, 300)]
    source = pdf(
        [
            *rules,
            line(45, 665, "Metric", bold=True),
            line(150, 665, "Scope", bold=True),
            line(225, 665, "Rate", bold=True),
            line(45, 640, "Visits"),
            line(150, 640, "Global"),
            line(225, 640, "9%"),
            line(45, 615, "Responses"),
            line(150, 615, "Europe"),
            line(225, 615, "29%"),
        ]
    )

    _, markdown, origin = engines.read_local_page(source, 1, CONFIG.resource)

    assert origin == "native_layout"
    assert "Visits" in markdown and "9%" in markdown
    assert "Responses" in markdown and "29%" in markdown


def test_local_rotated_text_retains_native_and_image_only_has_no_text():
    rotated = pdf([line(70, 720, "Rotated native")], rotated=True)
    scanned = original((FIXTURES / "en-scanned.pdf").read_bytes())

    assert engines.read_local_page(rotated, 1, CONFIG.resource) == (
        1,
        "Rotated native",
        "native_text",
    )
    assert engines.read_local_page(scanned, 1, CONFIG.resource) == (1, "", "no_text")


def test_local_native_fallback_keeps_unhandled_inline_subscript_next_to_its_symbol():
    source = pdf(
        [
            line(40, 750, "Technical report", bold=True, size=17),
            line(40, 708, "H"),
            line(47, 706.25, "2", size=7),
            line(51, 708, "O remains liquid."),
        ]
    )

    _, markdown, origin = engines.read_local_page(source, 1, CONFIG.resource)

    assert origin == "native_text"
    assert "H2O remains liquid." in markdown


def vision_models(handler):
    binding = CONFIG.models.binding_for("extraction")
    assert binding is not None and binding.model_env and binding.api_key_env
    environment = {
        binding.model_env: "fixture-vision",
        binding.api_key_env: "fixture-key",
        binding.endpoint_env: "https://vision.example.test/v1",
    }
    return RuntimeModels(CONFIG, environment, httpx.Client(transport=httpx.MockTransport(handler)))


def test_vlm_dispatch_sends_only_selected_page_and_returns_usage():
    source = pdf([line(40, 700, "First page")], [line(40, 700, "Second page")])
    calls = []

    def provider(request):
        calls.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": '{"markdown":"Second page"}'}}
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 11, "total_tokens": 61},
            },
        )

    def before_dispatch():
        assert not calls
        calls.append("dispatch")

    markdown, provenance = engines.convert_optional_page(
        "vlm", source, 2, CONFIG, vision_models(provider), before_vlm_dispatch=before_dispatch
    )

    assert markdown == "Second page"
    assert provenance["model"] == "fixture-vision"
    assert provenance["finish_reason"] == "stop"
    assert provenance["usage"]["total_tokens"] == 61
    event, payload = calls
    assert event == "dispatch"
    assert payload["response_format"] == {"type": "json_object"}
    assert "JSON" in payload["messages"][0]["content"]
    assert payload["max_tokens"] >= 1024
    png, _ = render_page(
        source, 2, CONFIG.resource, remaining_pixels=CONFIG.resource.max_total_pixels
    )
    image = next(item for item in payload["messages"][-1]["content"] if item["type"] == "image_url")
    assert image["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(png).decode()
    assert "First page" not in json.dumps(payload)


def test_vlm_converts_valid_page_when_native_markdown_exceeds_its_limit():
    source = pdf(
        [
            line(40, 700, "Page title"),
            *[line(40, 680 - 2 * index, "NativeOnly " * 85, size=0.7) for index in range(320)],
        ]
    )
    with pytest.raises(ResourceLimitError):
        engines.read_local_page(source, 1, CONFIG.resource)
    calls = []

    def provider(request):
        calls.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": '{"markdown":"Page title"}'}}
                ]
            },
        )

    markdown, _ = engines.convert_optional_page("vlm", source, 1, CONFIG, vision_models(provider))

    assert markdown == "Page title"
    [payload] = calls
    assert "NativeOnly" not in json.dumps(payload)
    assert "data:image/png;base64," in json.dumps(payload)


@pytest.mark.parametrize("invalid", ["bytes", "page_limit", "range", "type", "pixels"])
def test_vlm_rejects_invalid_original_or_render_before_native_aid(invalid, monkeypatch):
    source = pdf([line(40, 700, "Page title")], [])
    page = 1
    updates = {}
    expected = ResourceLimitError
    if invalid == "bytes":
        updates["max_bytes"] = len(source.content) - 1
    elif invalid == "page_limit":
        updates["max_pdf_pages"] = 1
    elif invalid == "range":
        page = 3
        expected = engines.PdfPageOutOfRange
    elif invalid == "type":
        source = OriginalDescriptor.from_bytes(ResourceMediaType.HTML, b"<p>Unrelated</p>")
        expected = ResourceParseError
    else:
        updates["max_total_pixels"] = 1
    config = CONFIG.model_copy(update={"resource": CONFIG.resource.model_copy(update=updates)})

    def unexpected(*_args):
        pytest.fail("Invalid PDF input must fail before native aid or model dispatch")

    monkeypatch.setattr(engines, "read_local_page", unexpected)
    with pytest.raises(expected):
        engines.convert_optional_page("vlm", source, page, config, vision_models(unexpected))


@pytest.mark.parametrize(
    "body", ["## Page overview\nA flight schedule.", "```markdown\nA flight\n```"]
)
def test_vlm_invalid_markdown_preserves_reported_usage(body):
    source = pdf([line(40, 700, "Cargo CA183")])

    def provider(_request):
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"markdown": body})},
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 12, "total_tokens": 62},
            },
        )

    with pytest.raises(ModelOutputError) as error:
        engines.convert_optional_page("vlm", source, 1, CONFIG, vision_models(provider))

    assert error.value.usage and error.value.usage.total_tokens == 62


def fake_mineru(tmp_path, monkeypatch, pages, *, exit_code=0):
    derivative = tmp_path / "selected.pdf"
    executable = tmp_path / "mineru-kit"
    artifact = {
        "schema": "docvortex.middle",
        "schema_version": "2.0",
        "is_full_document": True,
        "pages": pages,
    }
    executable.write_text(
        f"#!{sys.executable}\n"
        "import shutil, sys\n"
        "from pathlib import Path\n"
        f"shutil.copyfile(sys.argv[2], {str(derivative)!r})\n"
        f"Path(sys.argv[sys.argv.index('--output')+1]).write_text({json.dumps(artifact)!r})\n"
        f"sys.exit({exit_code})\n"
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    return derivative


def test_mineru_renders_one_rotated_cropped_derivative_and_serializes_safe_cells(
    tmp_path, monkeypatch
):
    source = pdf([line(40, 700, "Excluded page")], [line(70, 700, "Selected page")], rotated=True)
    derivative = fake_mineru(
        tmp_path,
        monkeypatch,
        [
            {
                "page_idx": 0,
                "blocks": [
                    {"type": "title", "content": "Observed measurements"},
                    {
                        "type": "table",
                        "content": [
                            {"type": "table_caption", "content": "Table 1. Source results"},
                            {
                                "type": "table_body",
                                "content": (
                                    "<table><tr><th>Metric</th><th>2024</th></tr>"
                                    "<tr><td>Visits | referrals</td><td></td></tr></table>"
                                ),
                            },
                        ],
                    },
                    {"type": "image_body", "content": "https://example.test/disallowed.png"},
                ],
            }
        ],
    )

    markdown, provenance = engines.convert_optional_page("mineru", source, 2, CONFIG, None)

    [page] = PdfReader(derivative).pages
    assert page.extract_text().strip() == "Selected page"
    whole_image, _ = render_page(source, 2, CONFIG.resource, remaining_pixels=8_000_000)
    selected_image, _ = render_page(
        original(derivative.read_bytes()), 1, CONFIG.resource, remaining_pixels=8_000_000
    )
    assert whole_image == selected_image
    assert provenance["engine"] == "mineru"
    assert markdown.startswith("## Observed measurements")
    assert "Table 1. Source results" in markdown
    assert "| Metric | 2024 |" in markdown
    assert r"| Visits \| referrals |  |" in markdown
    assert "disallowed.png" not in markdown


@pytest.mark.parametrize("index,exit_code", [(2, 0), (0, 10)])
def test_mineru_rejects_mismatched_page_mapping_and_failed_process(
    tmp_path, monkeypatch, index, exit_code
):
    fake_mineru(tmp_path, monkeypatch, [{"page_idx": index}], exit_code=exit_code)
    source = pdf([line(40, 700, "Contents")])

    with pytest.raises(ResourceParseError):
        engines.convert_optional_page("mineru", source, 1, CONFIG, None)


def test_missing_optional_engine_prerequisite_has_a_distinct_error(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    source = pdf([line(40, 700, "Page")])

    for method in ("mineru", "vlm"):
        with pytest.raises(engines.PdfConversionUnavailable):
            engines.convert_optional_page(method, source, 1, CONFIG, None)
