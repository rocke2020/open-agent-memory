import base64
import hashlib
import json
import sys
from argparse import Namespace
from io import BytesIO
from pathlib import Path
from runpy import run_path

import httpx
import pypdfium2  # type: ignore[import-untyped]
import pytest
from PIL import Image, ImageDraw
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, NumberObject


def load_converter():
    tool = Path(__file__).resolve().parents[2] / "tools" / "pdf_to_md.py"
    assert tool.is_file(), "OAM needs a reusable PDF-to-Markdown tool"
    return run_path(str(tool))


def test_visible_page_keeps_its_physical_identity():
    convert = load_converter()
    body = "**Page overview** A financial table.\n\n## Capital\n\n| 2024 | 42 |"
    response = {"choices": [{"finish_reason": "stop", "message": {"content": body}}]}
    text = convert["page_markdown"](convert["visible_reply"](response), "Report", "file", 2, 3)

    assert "(../file.pdf#page=2)" in text
    assert "(page-001.md)" in text and "(page-003.md)" in text
    assert text.endswith("| 2024 | 42 |\n")

    response["choices"][0]["finish_reason"] = "length"
    with pytest.raises(ValueError, match="length"):
        convert["visible_reply"](response)


def test_resume_accepts_a_saved_response_with_an_overview_heading(tmp_path):
    converter = load_converter()
    receipt = tmp_path / "page-001.attempt-01.json"
    receipt.write_text(
        json.dumps(
            {
                "ok": False,
                "finish_reason": "stop",
                "error": "missing page overview or transcription body",
                "body": "## Page overview\nA market summary.\n\nComplete source text.",
            }
        )
    )

    def unexpected_request(_):
        pytest.fail("a reusable response triggered a paid retry")

    with httpx.Client(transport=httpx.MockTransport(unexpected_request)) as client:
        route = converter["Route"](
            client, "https://example.invalid/chat/completions", "model", "high"
        )
        result = converter["call"](route, tmp_path, "page-001", "Transcribe page", [], attempts=1)

    assert result == "**Page overview** A market summary.\n\nComplete source text."


def test_abstract_input_covers_every_physical_page(tmp_path):
    convert = load_converter()
    for number, subject in [(1, "operations"), (2, "statements"), (3, "exhibits")]:
        separator = "\n\n" if number == 2 else " "
        body = (
            f"**Page overview**{separator}Discusses {subject}.\n\n"
            f"## {subject.title()}\n\nA complete page."
        )
        page = convert["page_markdown"](body, "Report", "file", number, 3)
        (tmp_path / f"page-{number:03}.md").write_text(page)

    text = convert["abstract_input"](tmp_path, 3)
    for number, subject in [(1, "operations"), (2, "statements"), (3, "exhibits")]:
        assert f"page-{number:03}.md\n**Page overview** Discusses {subject}." in text

    (tmp_path / "page-002.md").unlink()
    with pytest.raises(FileNotFoundError, match="page-002.md"):
        convert["abstract_input"](tmp_path, 3)


def test_abstract_retry_compacts_the_page_map_and_keeps_every_page(tmp_path):
    converter = load_converter()
    for number in range(1, 4):
        brief = f"Page {number} explains the contract. " + "Additional detail. " * 50
        body = f"**Page overview** {brief}\n\n## Terms\n\nPayment is due next month."
        (tmp_path / f"page-{number:03}.md").write_text(body)
    (tmp_path / "abstract.attempt-01.json").write_text(
        json.dumps({"ok": False, "error": "ReadTimeout"})
    )
    requests = []

    def reply(request):
        requests.append(json.loads(request.content)["messages"][1]["content"])
        body = (
            "# Report\n\n## Overview\n\nThe agreement.\n\n"
            "## Document map\n\n[First terms](page-001.md)."
        )
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": body}}]}
        )

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        route = converter["Route"](
            client, "https://example.invalid/chat/completions", "model", "high"
        )
        converter["abstract"](route, tmp_path, tmp_path, "Report", 3, 1, "source.pdf")

    assert len(requests) == 1
    context = requests[0]
    assert len(context) < len(converter["abstract_input"](tmp_path, 3)) / 2
    for number in range(1, 4):
        assert f"page-{number:03}.md | Page {number} explains the contract." in context
    assert "(source.pdf)" in (tmp_path / "abstract.md").read_text()


@pytest.mark.parametrize("failure", ["length", "content_filter", "timeout"])
def test_whole_page_retry_sends_the_identical_request(tmp_path, failure):
    convert = load_converter()
    body = "**Page overview** A result.\n\nResults are below."
    evidence = [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}}]
    requests = []

    def reply(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1 and failure == "timeout":
            raise httpx.ReadTimeout("The model timed out", request=request)
        choice = (
            {"finish_reason": failure, "message": {"content": ""}}
            if len(requests) == 1
            else {"finish_reason": "stop", "message": {"content": body}}
        )
        return httpx.Response(200, json={"model": "model", "choices": [choice]})

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        route = convert["Route"](
            client, "https://example.invalid/chat/completions", "model", "high"
        )
        with pypdfium2.PdfDocument.new() as pdf:
            assert (
                convert["transcribe_page"](
                    pdf, route, tmp_path, 1, "page-001", "Report", 2, None, (evidence, "", 1)
                )
                == body
            )

    assert len(requests) == 2
    assert requests[0]["reasoning_effort"] == "high"
    assert requests[0]["messages"][1]["content"] == evidence
    assert requests[0] == requests[1]
    assert "After one quick accuracy check" in requests[0]["messages"][0]["content"]


def test_whole_page_resume_skips_receipt_from_the_retired_prompt(tmp_path):
    convert = load_converter()
    old = tmp_path / "page-001.attempt-01.json"
    old.write_text(
        json.dumps(
            {
                "ok": True,
                "finish_reason": "stop",
                "instruction_sha256": hashlib.sha256(b"Retired prompt").hexdigest(),
                "image_bytes": 0,
                "body": "**Page overview** An old result.\n\nOld content.",
            }
        )
    )
    body = "**Page overview** A new result.\n\nNew content."

    def reply(request):
        prompt = json.loads(request.content)["messages"][0]["content"]
        assert "After one quick accuracy check" in prompt
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": body}}]}
        )

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        route = convert["Route"](
            client, "https://example.invalid/chat/completions", "model", "high"
        )
        with pypdfium2.PdfDocument.new() as pdf:
            assert (
                convert["transcribe_page"](
                    pdf, route, tmp_path, 1, "page-001", "Report", 1, None, ([], "", 0)
                )
                == body
            )


@pytest.mark.parametrize("old_image_bytes", [None, 0, 123])
def test_whole_page_retry_budget_survives_resume(tmp_path, old_image_bytes):
    converter = load_converter()
    max_attempts = converter["MAX_WHOLE_PAGE_RETRIES"] + 1
    requests = []
    prior_attempts = int(old_image_bytes is not None)
    if prior_attempts:
        (tmp_path / "page-001.attempt-01.json").write_text(
            json.dumps({"ok": False, "finish_reason": "length", "image_bytes": old_image_bytes})
        )

    def unavailable(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            503, headers={"Retry-After": "0"}, json={"error": {"code": "unavailable"}}
        )

    with (
        pypdfium2.PdfDocument.new() as pdf,
        httpx.Client(transport=httpx.MockTransport(unavailable)) as client,
    ):
        route = converter["Route"](
            client, "https://example.invalid/chat/completions", "model", "high"
        )
        for attempts in (max_attempts - 1, max_attempts, max_attempts):
            with pytest.raises(converter["InvalidResponse"]):
                converter["transcribe_page"](
                    pdf, route, tmp_path, 1, "page-001", "Report", attempts, None, ([], "", 0)
                )

    assert len(requests) + prior_attempts == max_attempts
    assert all(request == requests[0] for request in requests)


@pytest.mark.parametrize(
    ("height", "smaller", "expected_edge"),
    [(792, False, 2304), (792, True, 2200), (900, False, 2500), (900, True, None)],
)
def test_whole_page_render_keeps_default_or_meets_the_dpi_floor(
    tmp_path, height, smaller, expected_edge
):
    converter = load_converter()
    source = tmp_path / "source.pdf"
    Image.new("RGB", (612, height), "black").save(source)
    for attempt in (1, 2):
        (tmp_path / f"page-001.attempt-{attempt:02}.json").write_text(
            '{"ok": false, "finish_reason": "length"}'
        )
    sizes = []

    def reply(request):
        blocks = json.loads(request.content)["messages"][1]["content"]
        image_url = next(
            block["image_url"]["url"] for block in blocks if block["type"] == "image_url"
        )
        with Image.open(BytesIO(base64.b64decode(image_url.split(",", 1)[1]))) as image:
            sizes.append(max(image.size))
        body = "**Page overview** The document cover.\n\nThe cover is solid black."
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": body}}]}
        )

    with (
        pypdfium2.PdfDocument(source) as pdf,
        httpx.Client(transport=httpx.MockTransport(reply)) as client,
    ):
        route = converter["Route"](
            client, "https://example.invalid/chat/completions", "model", "high"
        )
        args = (pdf, route, tmp_path, tmp_path, "source", "Report", 1, 1, "source.pdf")
        if expected_edge is None:
            with pytest.raises(converter["InvalidResponse"], match="200 DPI"):
                converter["convert"](*args, smaller_whole_page=smaller)
        else:
            converter["convert"](*args, smaller_whole_page=smaller)

    assert sizes == ([] if expected_edge is None else [expected_edge])


def test_only_a_white_page_with_no_native_text_is_blank():
    convert = load_converter()
    image = Image.new("RGB", (12, 12), (255, 255, 255))
    assert convert["blank_page"](image, "")
    assert not convert["blank_page"](image, "Exhibit 21")
    image.putpixel((4, 6), (0, 0, 0))
    assert not convert["blank_page"](image, "")


def test_page_recovery_requires_approval_and_publishes_only_a_complete_page(tmp_path):
    converter = load_converter()
    source = tmp_path / "source.pdf"
    image = Image.new("RGB", (300, 400), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((30, 48, 270, 120), fill="black")
    draw.rectangle((30, 260, 270, 355), fill="black")
    image.save(source)
    requests = []

    def reply(request):
        blocks = json.loads(request.content)["messages"][1]["content"]
        location = blocks[0]["text"].split(".")[0]
        requests.append(location)
        if location == "Physical page 1 of 1":
            return httpx.Response(
                200, json={"choices": [{"finish_reason": "length", "message": {"content": None}}]}
            )
        if location == "Page 1 region 2 of 2" and requests.count(location) == 1:
            return httpx.Response(503, json={"error": {"code": "unavailable"}})
        body = (
            "**Page overview** Section text.\n\n"
            + {
                "Page 1 region 1 of 2": "First section source text.",
                "Page 1 region 2 of 2": "Second section source text.",
            }[location]
        )
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": body}}]}
        )

    destination = tmp_path / "page-001.md"
    with (
        pypdfium2.PdfDocument(source) as pdf,
        httpx.Client(transport=httpx.MockTransport(reply)) as client,
    ):
        route = converter["Route"](
            client, "https://example.invalid/chat/completions", "model", "high"
        )
        args = (pdf, route, tmp_path, tmp_path, "source", "Report", 1, 1, "source.pdf")
        with pytest.raises(converter["InvalidResponse"]):
            converter["convert"](*args)
        assert not destination.exists()
        assert requests == ["Physical page 1 of 1"]

        with pytest.raises(converter["InvalidResponse"]):
            converter["convert"](*args, allow_region_recovery=True)
        assert not destination.exists()
        assert requests[-2:] == ["Page 1 region 1 of 2", "Page 1 region 2 of 2"]

        with pytest.raises(converter["InvalidResponse"]):
            converter["convert"](*args)
        assert not destination.exists()
        assert requests[-1] == "Physical page 1 of 1"

        converter["convert"](*args, allow_region_recovery=True)
        original = destination.read_bytes()
        converter["convert"](*args)
        assert destination.read_bytes() == original

    assert requests == [
        "Physical page 1 of 1",
        "Physical page 1 of 1",
        "Page 1 region 1 of 2",
        "Page 1 region 2 of 2",
        "Physical page 1 of 1",
        "Page 1 region 2 of 2",
    ]
    page = original.decode()
    assert page.count("**Page overview**") == 1
    assert page.index("First section source text.") < page.index("Second section source text.")


def test_detailed_crops_of_large_pages_meet_the_dpi_floor(tmp_path):
    converter = load_converter()
    source = tmp_path / "source.pdf"
    image = Image.new("RGB", (612, 900), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((35, 75, 577, 225), fill="black")
    draw.rectangle((35, 675, 577, 825), fill="black")
    image.save(source)

    with pypdfium2.PdfDocument(source) as pdf:
        regions = converter["region_inputs"](pdf, 1)

    assert len(regions) == 2
    for _, content, _, _ in regions:
        crop_url = content[-1]["image_url"]["url"]
        with Image.open(BytesIO(base64.b64decode(crop_url.split(",", 1)[1]))) as crop:
            assert crop.width >= 1700


def test_cli_rejects_region_approval_without_named_pages(tmp_path, monkeypatch, capsys):
    converter = load_converter()
    receipts = tmp_path / "receipts"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pdf_to_md.py",
            str(tmp_path / "report.pdf"),
            "--receipts",
            str(receipts),
            "--allow-region-recovery",
        ],
    )

    with pytest.raises(SystemExit) as error:
        converter["main"]()

    assert error.value.code == 2
    assert "--allow-region-recovery requires --page" in capsys.readouterr().err
    assert not receipts.exists()


def test_region_checks_amounts_and_numbered_headings_against_source():
    check = load_converter()["region_parts"]
    clip = "The rate is 2.905%."
    source = "22. Terms\n" + clip
    summary = "**Page overview** The rate is 2.905%.\n\n"
    with pytest.raises(ValueError, match="source numbers"):
        check(summary + "The rate is 2.953%.", clip, source)
    with pytest.raises(ValueError, match="numbered heading"):
        check(summary + "## 20. Terms\n\n" + clip, clip, source)
    assert check(summary + "## 22. Terms\n\n" + clip, clip, source) == (
        "The rate is 2.905%.",
        "## 22. Terms\n\nThe rate is 2.905%.",
    )


def test_timed_out_region_resumes_with_its_source_text_in_one_request(tmp_path, monkeypatch):
    converter = load_converter()
    recover = converter["recover_in_regions"]
    stem = "page-001"
    native = "The printed rate is 2.905%."
    messages = [
        {"type": "text", "text": "Page 1 region 1 of 1."},
        {"type": "image_url", "image_url": {"url": "layout-thumbnail"}},
        {"type": "image_url", "image_url": {"url": "detailed-crop"}},
    ]
    monkeypatch.setitem(
        recover.__globals__, "region_inputs", lambda *_: [("1-cut", messages, native, (10, 20))]
    )
    failure = tmp_path / f"{stem}-region-1-cut.attempt-01.json"
    failure.write_text(json.dumps({"ok": False, "error": "ReadTimeout"}))
    observed = []

    def reply(request):
        observed.append(json.loads(request.content)["messages"][1]["content"])
        body = "**Page overview** The page covers a rate.\n\n" + native
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": body}}]}
        )

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        route = converter["Route"](
            client, "https://example.invalid/chat/completions", "model", "high"
        )
        assert recover(None, route, tmp_path, 1, stem, None, native).endswith(native)

    assert len(observed) == 1
    image_blocks = [part["image_url"]["url"] for part in observed[0] if part["type"] == "image_url"]
    assert image_blocks == ["detailed-crop"]
    assert any(native in part.get("text", "") for part in observed[0])


def test_continuation_keeps_the_entire_last_content_line_without_the_footer():
    convert = load_converter()
    take_context = convert["previous_page_context"]
    full_line = "| Total Consumer Banking | $25,959 | $24,124 | Note 2 applies. |"
    previous = (
        "# Report — physical page 4\n\n[Previous page](page-003.md)\n\n"
        "**Page overview**\n\nThe page shows an operating segment table.\n\n"
        f"## Results\n\n{full_line}\n\n---\n\nExample & Co./2024 annual report\n\nPage 3 of 9.\n"
    )
    assert take_context(previous, 4, ["example co 2024 annual report"]) == {
        "page": 4,
        "overview": "The page shows an operating segment table.",
        "last_line": full_line,
    }

    blank = "**Page overview** This physical page is blank.\n\n[Blank page in original PDF.]\n"
    assert take_context(blank, 5, [])["last_line"] == ""


def test_continuation_excludes_an_html_page_number():
    take_context = load_converter()["previous_page_context"]
    last_line = "Of the $1,495 million, $688 million represents mortgage-backed securities."
    previous = (
        "**Page overview** AFS debt securities and their unrealized losses.\n\n"
        f'{last_line}\n\n<div align="center">202</div>\n'
    )
    assert take_context(previous, 204, [])["last_line"] == last_line


def test_unpublished_reply_without_continuation_cannot_supply_a_resumed_page(tmp_path):
    convert = load_converter()
    old_body = "**Page overview** Old page.\n\nOld content."
    old_receipt = tmp_path / "page-002.attempt-01.json"
    old_receipt.write_text(json.dumps({"ok": True, "body": old_body}))
    context = {"page": 1, "overview": "Contract terms.", "last_line": "Full ending line."}
    visible = "**Page overview** Current page.\n\nCurrent content."
    requests = []

    def reply(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": visible}}]}
        )

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        route = convert["Route"](
            client, "https://example.invalid/chat/completions", "model", "high"
        )
        body = convert["call"](
            route,
            tmp_path,
            "page-002",
            "Transcribe the current page",
            [{"type": "text", "text": "Current PDF page"}],
            continuity=context,
            attempts=1,
        )

    assert body == visible and len(requests) == 1
    blocks = requests[0]["messages"][1]["content"]
    previous = blocks[0]["text"]
    assert "physical page 1" in previous
    assert previous.endswith("Full ending line.")
    assert blocks[-1]["text"] == "Current PDF page"
    receipt = json.loads((tmp_path / "page-002.attempt-02.json").read_text())
    assert receipt["previous_page_context"] == context


@pytest.mark.parametrize(
    "malformed", [[], {"choices": [{"message": None, "finish_reason": "stop"}]}]
)
def test_malformed_provider_envelope_records_failure_and_retries(tmp_path, monkeypatch, malformed):
    converter = load_converter()
    monkeypatch.setattr(converter["call"].__globals__["time"], "sleep", lambda _: None)
    body = "**Page overview** The report.\n\nThe balance is 42."
    replies = iter(
        [malformed, {"choices": [{"message": {"content": body}, "finish_reason": "stop"}]}]
    )
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=next(replies)))
    ) as client:
        route = converter["Route"](
            client, "https://example.invalid/chat/completions", "model", None
        )
        assert (
            converter["call"](route, tmp_path, "page-001", "Convert", [], retry_whole_page=True)
            == body
        )
    first = json.loads((tmp_path / "page-001.attempt-01.json").read_text())
    assert not first["ok"] and not first.get("pending")
    assert json.loads((tmp_path / "page-001.attempt-02.json").read_text())["ok"]


def test_shared_output_rejects_a_different_pdf_even_with_fresh_receipts(tmp_path):
    converter = load_converter()
    source_a, source_b = tmp_path / "a.pdf", tmp_path / "b.pdf"
    Image.new("RGB", (300, 400), "white").save(source_a)
    Image.new("RGB", (300, 400), "black").save(source_b)
    output = tmp_path / "markdown"
    receipts = tmp_path / "receipts-a"
    receipts.mkdir()
    args = Namespace(
        pdf=source_a,
        output_dir=output,
        receipts=receipts,
        title=None,
        page=[1],
        abstract_only=False,
        attempts=1,
        allow_region_recovery=False,
        smaller_whole_page=False,
    )
    assert converter["process_pdf"](None, args)
    published = (output / "page-001.md").read_bytes()
    args.pdf = source_b
    args.receipts = tmp_path / "receipts-b"
    args.receipts.mkdir()
    with pytest.raises(converter["InvalidResponse"], match="output directory"):
        converter["process_pdf"](None, args)
    assert (output / "page-001.md").read_bytes() == published


def test_abstract_requires_overview_and_document_map():
    converter = load_converter()
    with pytest.raises(converter["InvalidResponse"]):
        converter["validate"]("# Report\n\n[p. 001](page-001.md)", "", "Report", 1)


def test_cli_render_honors_pdf_user_unit(tmp_path):
    converter = load_converter()
    source = tmp_path / "source.pdf"
    raw = tmp_path / "raw.pdf"
    Image.new("RGB", (612, 792), "black").save(raw)
    writer = PdfWriter()
    writer.add_page(PdfReader(raw).pages[0])[NameObject("/UserUnit")] = NumberObject(2)
    writer.write(source)
    receipts = tmp_path / "receipts"
    receipts.mkdir()
    args = Namespace(
        pdf=source,
        output_dir=tmp_path / "markdown",
        receipts=receipts,
        title=None,
        page=[1],
        abstract_only=False,
        attempts=1,
        allow_region_recovery=False,
        smaller_whole_page=False,
    )
    sizes = []

    def reply(request):
        content = json.loads(request.content)["messages"][1]["content"]
        image_url = next(
            block["image_url"]["url"] for block in content if block["type"] == "image_url"
        )
        with Image.open(BytesIO(base64.b64decode(image_url.split(",", 1)[1]))) as rendered:
            sizes.append(max(rendered.size))
        body = "**Page overview** The cover.\n\nThe cover is black."
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": body}}]}
        )

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        route = converter["Route"](
            client, "https://example.invalid/chat/completions", "model", None
        )
        assert converter["process_pdf"](route, args)
    assert sizes == [4400]
