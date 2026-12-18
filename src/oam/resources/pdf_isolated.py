"""Killable child boundary for local PDF parsing, inspection and rendering."""

from __future__ import annotations

import argparse
import base64
import json
import math
import subprocess
import sys
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace

from oam.config import ResourceConfig
from oam.contracts.resources import ResourceMediaType
from oam.resources.limits import enforce_byte_limit
from oam.resources.originals import OriginalDescriptor
from oam.resources.pdf_markdown_format import PDF_MARKDOWN_MAX_BYTES
from oam.resources.types import (
    PdfEquation,
    PdfFigureOutOfRange,
    PdfLayoutBlock,
    PdfPageOutOfRange,
    PdfRegion,
    PdfVectorFigure,
    ResourceLimitError,
    ResourceParseError,
)

PDF_CHILD_OUTPUT_MULTIPLIER = 4
PDF_CHILD_ADDRESS_SPACE_BYTES = 1_073_741_824


@dataclass(frozen=True, slots=True)
class InspectedPdfPage:
    locator: str
    page_number: int
    text: str
    needs_vision: bool
    layout_blocks: tuple[PdfLayoutBlock, ...] = ()
    vector_figure: PdfVectorFigure | None = None
    equation: PdfEquation | None = None


def _run_child(
    mode: str,
    original: OriginalDescriptor,
    limits: ResourceConfig,
    *,
    page_number: int = 0,
    remaining_pixels: int = 0,
    for_search: bool = False,
    page_numbers: tuple[int, ...] = (),
    timeout_seconds: float | None = None,
    include_layout: bool = False,
    include_figure_text: bool = False,
    validate_source: bool = False,
    figure: int | None = None,
) -> bytes:
    if original.media_type is not ResourceMediaType.PDF:
        raise ResourceParseError("PDF child requires application/pdf original bytes")
    enforce_byte_limit(original, limits)
    command = [
        sys.executable,
        "-m",
        "oam.resources.pdf_isolated",
        mode,
        limits.model_dump_json(),
        str(page_number),
        str(remaining_pixels),
    ]
    if for_search:
        command.append("--search")
    if include_layout:
        command.append("--layout")
    if include_figure_text:
        command.append("--figure-text")
    if validate_source:
        command.append("--validate-source")
    if figure is not None:
        command.extend(("--figure", str(figure)))
    if page_numbers:
        command.extend(("--pages", ",".join(map(str, page_numbers))))
    timeout = float(limits.pdf_child_timeout_seconds)
    if timeout_seconds is not None:
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ResourceParseError("PDF child timed out")
        timeout = min(timeout, timeout_seconds)
    try:
        result = subprocess.run(
            command,
            input=original.content,
            capture_output=True,
            check=False,
            timeout=timeout,
            env={},
            cwd="/",
        )
    except subprocess.TimeoutExpired as exc:
        raise ResourceParseError("PDF child timed out") from exc
    if result.returncode == 2:
        raise ResourceLimitError("PDF child exceeded a Resource limit")
    if result.returncode == 4:
        raise PdfPageOutOfRange("PDF page number is out of range")
    if result.returncode == 5:
        raise PdfFigureOutOfRange("PDF figure is out of range")
    if result.returncode != 0:
        raise ResourceParseError("PDF child failed")
    if not result.stdout or len(result.stdout) > limits.max_bytes * PDF_CHILD_OUTPUT_MULTIPLIER:
        raise ResourceLimitError("PDF child result is empty or exceeds transfer limit")
    return result.stdout


def extract_page_markdown(
    original: OriginalDescriptor, page_number: int, limits: ResourceConfig
) -> tuple[int, str, str]:
    response = _run_child("markdown", original, limits, page_number=page_number)
    try:
        page_count, markdown, origin = json.loads(response)
        if (
            type(page_count) is not int
            or not 1 <= page_number <= page_count <= limits.max_pdf_pages
            or not isinstance(markdown, str)
            or (markdown and origin not in ("native_layout", "native_text"))
            or (not markdown and origin != "no_text")
            or len(markdown.encode()) > PDF_MARKDOWN_MAX_BYTES
        ):
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise ResourceParseError("PDF child returned invalid page Markdown") from exc
    return page_count, markdown, origin


def isolate_page_pdf(
    original: OriginalDescriptor, page_number: int, limits: ResourceConfig
) -> bytes:
    response = _run_child("select", original, limits, page_number=page_number)
    if not response.startswith(b"%PDF-") or len(response) > limits.max_bytes:
        raise ResourceParseError("PDF child returned an invalid single-page PDF")
    return response


def _vector_figure_from_json(payload: dict | None) -> PdfVectorFigure | None:
    if payload is None:
        return None
    figure = PdfVectorFigure(
        payload["body"],
        payload["caption"],
        payload["labels"],
        _validated_region(payload["region"]),
        payload.get("prose"),
        payload.get("display"),
    )
    if not all(isinstance(t, str) and t for t in (figure.body, figure.caption, figure.labels)) or (
        figure.prose is not None and not isinstance(figure.prose, str)
    ):
        raise ValueError("invalid vector figure")
    return figure


def _validated_region(region) -> PdfRegion:
    left, bottom, right, top = region
    if not all(map(math.isfinite, region)) or left >= right or bottom >= top:
        raise ValueError("invalid PDF crop")
    return left, bottom, right, top


def _equation_from_json(payload: dict | None) -> PdfEquation | None:
    if payload is None:
        return None
    body, evidence, display = payload["body"], payload["evidence"], payload["display"]
    if (
        not all(isinstance(text, str) for text in (body, evidence, display))
        or not evidence
        or not display
    ):
        raise ValueError("invalid PDF equation text")
    return PdfEquation(body, evidence, display, _validated_region(payload["region"]))


def inspect_page_figures(
    original: OriginalDescriptor, page_number: int, limits: ResourceConfig, *, include_text: bool
) -> tuple[int, PdfVectorFigure | None, PdfEquation | None, bool]:
    from oam.resources.pdf import PDF_READER_MAX_FIGURES

    response = _run_child(
        "figures", original, limits, page_number=page_number, include_figure_text=include_text
    )
    try:
        count, payload, equation_payload, prefer_original = json.loads(response)
        figure = _vector_figure_from_json(payload)
        equation = _equation_from_json(equation_payload)
        if (
            type(count) is not int
            or not 0 <= count <= PDF_READER_MAX_FIGURES
            or (figure is not None and (not include_text or count != 1))
            or (figure is not None and len(figure.body.encode()) > PDF_MARKDOWN_MAX_BYTES)
            or (
                figure is not None
                and figure.display is not None
                and (
                    not isinstance(figure.display, str)
                    or len(figure.display.encode()) > PDF_MARKDOWN_MAX_BYTES
                )
            )
            or (equation is not None and (count != 1 or figure is not None))
            or type(prefer_original) is not bool
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise ResourceParseError("PDF child returned invalid figure information") from exc
    return count, figure, equation, prefer_original


def inspect_pdf(
    original: OriginalDescriptor, limits: ResourceConfig, *, include_layout: bool | None = None
) -> tuple[InspectedPdfPage, ...]:
    if include_layout is None:
        include_layout = limits.pdf_layout_text_grouping
    try:
        data = _run_child(
            "inspect",
            original,
            limits,
            include_layout=include_layout and limits.pdf_parser == "builtin",
        )
        response = json.loads(data)
        parsed = []
        for item in response["pages"]:
            layout = tuple(
                PdfLayoutBlock(
                    block["kind"],
                    block["qualifiers"],
                    block["body"],
                    tuple(tuple(region) for region in block["regions"]),
                )
                for block in item.pop("layout_blocks", ())
            )
            if any(
                not block.body
                or not block.regions
                or any(
                    len(r) != 4 or not all(map(math.isfinite, r)) or r[0] >= r[2] or r[1] >= r[3]
                    for r in block.regions
                )
                for block in layout
            ):
                raise ValueError("invalid layout block")
            figure = _vector_figure_from_json(item.pop("vector_figure", None))
            equation = _equation_from_json(item.pop("equation", None))
            parsed.append(
                InspectedPdfPage(
                    **item, layout_blocks=layout, vector_figure=figure, equation=equation
                )
            )
        pages = tuple(parsed)
    except ResourceParseError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise ResourceParseError("PDF child returned invalid inspection data") from exc
    if (
        not pages
        or len(pages) > limits.max_pdf_pages
        or [page.page_number for page in pages] != list(range(1, len(pages) + 1))
    ):
        raise ResourceParseError("PDF child returned invalid page order")
    if limits.pdf_parser == "mineru":
        from oam.resources.pdf_mineru import extract_mineru_pages

        page_texts = extract_mineru_pages(
            original.content,
            page_count=len(pages),
            timeout_seconds=limits.pdf_child_timeout_seconds,
            max_output_bytes=limits.max_bytes * PDF_CHILD_OUTPUT_MULTIPLIER,
        )
        pages = tuple(
            replace(page, text=text) for page, text in zip(pages, page_texts, strict=True)
        )
    return pages


def render_page(
    original: OriginalDescriptor,
    page_number: int,
    limits: ResourceConfig,
    *,
    remaining_pixels: int,
    for_search: bool = False,
    validate_source: bool = False,
    figure: int | None = None,
) -> tuple[bytes, int]:
    response = _run_child(
        "render",
        original,
        limits,
        page_number=page_number,
        remaining_pixels=remaining_pixels,
        for_search=for_search,
        validate_source=validate_source,
        figure=figure,
    )
    if len(response) < 16:
        raise ResourceParseError("PDF child returned invalid rendered page")
    pixels = int.from_bytes(response[:8], "big")
    image = response[8:]
    if (
        not image.startswith(b"\x89PNG\r\n\x1a\n")
        or pixels <= 0
        or pixels > limits.max_pixels_per_image
        or pixels > remaining_pixels
    ):
        raise ResourceParseError("PDF child returned invalid rendered page")
    return image, pixels


def render_rerank_pages(
    original: OriginalDescriptor,
    page_numbers: tuple[int, ...],
    limits: ResourceConfig,
    *,
    timeout_seconds: float,
) -> dict[int, bytes]:
    """Render selected 1-based physical pages in one deadline-bounded child."""
    if not page_numbers:
        return {}
    if len(set(page_numbers)) != len(page_numbers) or any(number < 1 for number in page_numbers):
        raise ResourceParseError("PDF page selection is invalid")
    if len(page_numbers) > limits.max_pdf_pages:
        raise ResourceLimitError("PDF page selection exceeds page limit")
    response = _run_child(
        "rerank",
        original,
        limits,
        page_numbers=page_numbers,
        timeout_seconds=timeout_seconds,
    )
    try:
        data = json.loads(response)
        result = {
            int(number): base64.b64decode(value, validate=True) for number, value in data.items()
        }
        if tuple(result) != page_numbers or any(
            not image.startswith(b"\xff\xd8\xff") for image in result.values()
        ):
            raise ValueError("invalid page selection or JPEG")
        return result
    except (AttributeError, TypeError, ValueError) as exc:
        raise ResourceParseError("PDF child returned invalid rerank pages") from exc


def _apply_linux_limits() -> None:
    if not sys.platform.startswith("linux"):
        return
    import resource

    for kind, desired in (
        (resource.RLIMIT_AS, PDF_CHILD_ADDRESS_SPACE_BYTES),
        (resource.RLIMIT_CPU, 30),
        (resource.RLIMIT_CORE, 0),
    ):
        _, hard = resource.getrlimit(kind)
        if hard != resource.RLIM_INFINITY:
            desired = min(desired, hard)
        resource.setrlimit(kind, (desired, desired))


def _page_markdown_child(
    original: OriginalDescriptor, page_number: int, limits: ResourceConfig
) -> tuple[int, str, str]:
    from unicodedata import bidirectional, category

    import pypdfium2 as pdfium  # type: ignore[import-untyped]

    from oam.resources.pdf import _normalize_text, native_text_usable, select_pdf_page
    from oam.resources.pdf_layout import extract_pdf_reading_markdown
    from oam.resources.pdf_markdown_format import literal_markdown

    count, page = select_pdf_page(original, page_number, limits)
    native = ""
    markdown = ""
    try:
        with pdfium.PdfDocument(original.content) as document:
            pdf_page = document[page_number - 1]
            try:
                textpage = pdf_page.get_textpage()
                try:
                    native = _normalize_text(textpage.get_text_bounded(errors="replace")).strip()
                    if native_text_usable(native) and not any(
                        bidirectional(character) in {"R", "AL"} for character in native
                    ):
                        markdown = extract_pdf_reading_markdown(pdf_page, textpage)
                finally:
                    textpage.close()
            finally:
                pdf_page.close()
    except (OSError, RuntimeError, ValueError):
        pass
    if not native_text_usable(native):
        native = _normalize_text(page.extract_text() or "").strip()
    if not native_text_usable(native):
        return count, "", "no_text"
    native = "".join(
        character for character in native if character in "\n\t" or category(character) != "Cc"
    ).strip()
    if not (native or markdown):
        return count, "", "no_text"
    origin = "native_layout" if markdown else "native_text"
    markdown = markdown or literal_markdown(native)
    if len(markdown.encode()) > PDF_MARKDOWN_MAX_BYTES:
        raise ResourceLimitError("PDF page Markdown exceeds the rendition byte limit")
    return count, markdown, origin


def _main() -> int:
    _apply_linux_limits()
    from oam.resources.pdf import (
        inspect_pdf_page_figures,
        native_text_usable,
        page_figures,
        page_has_visual_structure,
        parse_pdf,
        render_pdf_page,
        render_pdf_rerank_pages,
        select_pdf_page,
        selected_page_pdf,
    )

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "mode", choices=("inspect", "render", "rerank", "markdown", "select", "figures")
    )
    parser.add_argument("limits")
    parser.add_argument("page_number", type=int)
    parser.add_argument("remaining_pixels", type=int)
    parser.add_argument("--search", action="store_true")
    parser.add_argument("--pages", default="")
    parser.add_argument("--layout", action="store_true")
    parser.add_argument("--figure-text", action="store_true")
    parser.add_argument("--validate-source", action="store_true")
    parser.add_argument("--figure", type=int)
    arguments = parser.parse_args()
    limits = ResourceConfig.model_validate_json(arguments.limits)
    content = sys.stdin.buffer.read(limits.max_bytes + 1)
    if len(content) > limits.max_bytes:
        return 2
    original = OriginalDescriptor.from_bytes(ResourceMediaType.PDF, content)
    try:
        if arguments.mode == "inspect":
            import pypdfium2 as pdfium  # type: ignore[import-untyped]

            from oam.resources.pdf_layout import (
                displayed_equation,
                has_figure_caption,
                vector_figure_text,
            )

            builtin = limits.pdf_parser == "builtin"
            parsed = parse_pdf(original, limits, include_text=builtin)
            pages = []
            if arguments.layout:
                from oam.resources.pdf_layout import extract_pdf_layout

            usable_pages = [native_text_usable(page.text) for page in parsed.pages]
            source = pdfium.PdfDocument(content) if any(usable_pages) else nullcontext()
            with source as document:
                for page, usable in zip(parsed.pages, usable_pages, strict=True):
                    item = {
                        "locator": page.locator,
                        "page_number": page.page_number,
                        "text": page.text if usable else "",
                        "needs_vision": builtin,
                    }
                    if usable and document is not None:
                        pdf_page = document[page.page_number - 1]
                        try:
                            item["needs_vision"] = page_has_visual_structure(pdf_page)
                            try:
                                figure = equation = None
                                if has_figure_caption(page.text) or displayed_equation(pdf_page):
                                    _, region, equation = page_figures(pdf_page)
                                    if region is not None:
                                        figure = vector_figure_text(pdf_page, region)
                            except (OSError, RuntimeError, ValueError):
                                figure = equation = None
                            if figure:
                                item["vector_figure"] = asdict(figure)
                            if equation:
                                item["equation"] = asdict(equation)
                            if arguments.layout:
                                try:
                                    blocks = extract_pdf_layout(pdf_page)
                                except (OSError, RuntimeError, ValueError):
                                    blocks = ()
                                if blocks:
                                    item["layout_blocks"] = [asdict(block) for block in blocks]
                        finally:
                            pdf_page.close()
                    pages.append(item)
            output = json.dumps({"pages": pages}, ensure_ascii=False).encode()
            if len(output) > limits.max_bytes * PDF_CHILD_OUTPUT_MULTIPLIER:
                for item in pages:
                    item.pop("vector_figure", None)
                    item.pop("equation", None)
                output = json.dumps({"pages": pages}, ensure_ascii=False).encode()
        elif arguments.mode == "markdown":
            rendition = _page_markdown_child(original, arguments.page_number, limits)
            output = json.dumps(rendition, ensure_ascii=False).encode()
        elif arguments.mode == "select":
            output = selected_page_pdf(original, arguments.page_number, limits)
        elif arguments.mode == "figures":
            count, vector_figure, equation, prefer_original = inspect_pdf_page_figures(
                original, arguments.page_number, limits, include_text=arguments.figure_text
            )
            output = json.dumps(
                (
                    count,
                    asdict(vector_figure) if vector_figure else None,
                    asdict(equation) if equation else None,
                    prefer_original,
                ),
                ensure_ascii=False,
            ).encode()
        elif arguments.mode == "rerank":
            selected = tuple(int(number) for number in arguments.pages.split(",") if number)
            images = render_pdf_rerank_pages(original, selected, limits)
            output = json.dumps(
                {
                    number: base64.b64encode(image).decode("ascii")
                    for number, image in images.items()
                }
            ).encode()
        else:
            if arguments.validate_source:
                select_pdf_page(original, arguments.page_number, limits)
            image, pixels = render_pdf_page(
                original,
                arguments.page_number,
                limits,
                remaining_pixels=arguments.remaining_pixels,
                for_search=arguments.search,
                figure=arguments.figure,
            )
            output = pixels.to_bytes(8, "big") + image
        if len(output) > limits.max_bytes * PDF_CHILD_OUTPUT_MULTIPLIER:
            return 2
        sys.stdout.buffer.write(output)
        return 0
    except ResourceLimitError:
        return 2
    except PdfPageOutOfRange:
        return 4
    except PdfFigureOutOfRange:
        return 5
    except Exception:
        return 3


if __name__ == "__main__":
    raise SystemExit(_main())
