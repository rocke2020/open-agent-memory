from __future__ import annotations

import math
from contextlib import suppress
from dataclasses import replace
from io import BytesIO

from pypdf import PageObject, PdfReader, PdfWriter
from pypdf.errors import PdfReadError

from oam.config import ResourceConfig
from oam.contracts.resources import ResourceMediaType
from oam.resources.limits import downscaled_dimensions, enforce_byte_limit
from oam.resources.originals import OriginalDescriptor
from oam.resources.types import (
    PageRenderingMetadata,
    ParsedPdfPage,
    PdfEquation,
    PdfFigureOutOfRange,
    PdfPageOutOfRange,
    PdfParseResult,
    PdfRegion,
    PdfVectorFigure,
    ResourceLimitError,
    ResourceParseError,
)

_RENDER_DPI = 72
PDF_VISION_SCALE = 2
PDF_SEARCH_LONGEST_EDGE = 1_536
PDF_READER_MAX_FIGURES = 8
PDF_READER_FIGURE_LONGEST_EDGE = 1_536
MAJOR_IMAGE_PAGE_FRACTION = 0.25
TABLE_LINE_LENGTH_FRACTION = 0.08
CORRUPT_TEXT_FRACTION = 0.1


def _open_pdf(original: OriginalDescriptor, limits: ResourceConfig) -> tuple[PdfReader, int]:
    if original.media_type is not ResourceMediaType.PDF:
        raise ResourceParseError("PDF parser requires application/pdf original bytes")
    enforce_byte_limit(original, limits)
    try:
        reader = PdfReader(BytesIO(original.content), strict=False)
    except (PdfReadError, OSError, ValueError) as exc:
        raise ResourceParseError("PDF Resource is malformed or unreadable") from exc
    if reader.is_encrypted:
        raise ResourceParseError("PDF Resource is encrypted or password-required")
    page_count = len(reader.pages)
    if page_count > limits.max_pdf_pages:
        raise ResourceLimitError(f"PDF page limit is {limits.max_pdf_pages}; received {page_count}")
    if page_count == 0:
        raise ResourceParseError("PDF Resource contains no pages")
    return reader, page_count


def select_pdf_page(
    original: OriginalDescriptor, page_number: int, limits: ResourceConfig
) -> tuple[int, PageObject]:
    reader, page_count = _open_pdf(original, limits)
    if not 1 <= page_number <= page_count:
        raise PdfPageOutOfRange("PDF page number is out of range")
    return page_count, reader.pages[page_number - 1]


def selected_page_pdf(
    original: OriginalDescriptor, page_number: int, limits: ResourceConfig
) -> bytes:
    _, page = select_pdf_page(original, page_number, limits)
    writer = PdfWriter()
    # Annotations and article threads can refer to other pages and are outside the printed content.
    writer.add_page(page, excluded_keys=("/Annots", "/B"))
    output = BytesIO()
    writer.write(output)
    if output.tell() > limits.max_bytes:
        raise ResourceLimitError("Selected PDF derivative exceeds the Resource byte limit")
    return output.getvalue()


def parse_pdf(
    original: OriginalDescriptor,
    limits: ResourceConfig,
    *,
    include_render_metadata: bool = False,
    include_text: bool = True,
) -> PdfParseResult:
    reader, page_count = _open_pdf(original, limits)

    pages = []
    for page_number, page in enumerate(reader.pages, start=1):
        text = _normalize_text(page.extract_text() or "") if include_text else ""
        rendering = None
        if include_render_metadata:
            rendering = PageRenderingMetadata(
                width_pixels=round(float(page.mediabox.width) * _RENDER_DPI / 72),
                height_pixels=round(float(page.mediabox.height) * _RENDER_DPI / 72),
                dpi=_RENDER_DPI,
            )
        pages.append(
            ParsedPdfPage(
                locator=f"pdf:page:{page_number:04d}",
                page_number=page_number,
                text=text,
                rendering=rendering,
            )
        )
    return PdfParseResult(page_count=page_count, pages=tuple(pages))


def _normalize_text(value: str) -> str:
    # Some PDF font mappings yield U+0000, which PostgreSQL cannot store in text.
    return value.replace("\x00", "\ufffd").replace("\r\n", "\n").replace("\r", "\n").strip("\n")


def native_text_usable(text: str) -> bool:
    """Reject empty or visibly damaged text layers before selecting native extraction."""
    return bool(text.strip()) and (
        sum(
            character == "\ufffd" or (ord(character) < 32 and character not in "\n\r\t")
            for character in text
        )
        / len(text)
        < CORRUPT_TEXT_FRACTION
    )


def render_pdf_page(
    original: OriginalDescriptor,
    page_number: int,
    limits: ResourceConfig,
    *,
    remaining_pixels: int,
    for_search: bool = False,
    figure: int | None = None,
) -> tuple[bytes, int]:
    """Render one bounded physical page for vision or search embedding."""
    import pypdfium2 as pdfium

    if original.media_type is not ResourceMediaType.PDF:
        raise ResourceParseError("PDF renderer requires application/pdf original bytes")
    try:
        with pdfium.PdfDocument(original.content) as document:
            if not 1 <= page_number <= len(document):
                raise PdfPageOutOfRange("PDF page number is out of range")
            page = document[page_number - 1]
            try:
                width, height = page.get_size()
                crop = (0.0, 0.0, 0.0, 0.0)
                pixel_limit = limits.max_pixels_per_image
                if figure is not None:
                    crops, _, _ = page_figures(page)
                    if not 1 <= figure <= len(crops):
                        raise PdfFigureOutOfRange("PDF figure is out of range")
                    crop = crops[figure - 1]
                    width -= crop[0] + crop[2]
                    height -= crop[1] + crop[3]
                    pixel_limit = min(pixel_limit, remaining_pixels)
                scale = (
                    PDF_SEARCH_LONGEST_EDGE / max(width, height, 1)
                    if for_search
                    else float(PDF_VISION_SCALE)
                )
                if figure is not None:
                    scale = min(scale, PDF_READER_FIGURE_LONGEST_EDGE / max(width, height))
                render_width, render_height = math.ceil(width * scale), math.ceil(height * scale)
                if render_width * render_height > pixel_limit:
                    target_width, target_height = downscaled_dimensions(
                        render_width, render_height, pixel_limit
                    )
                    scale = math.nextafter(min(target_width / width, target_height / height), 0.0)
                pixels = math.ceil(width * scale) * math.ceil(height * scale)
                if pixels > limits.max_pixels_per_image or pixels > remaining_pixels:
                    raise ResourceLimitError("PDF rendered page exceeds Resource pixel limit")
                bitmap = page.render(scale=scale, crop=crop)
                try:
                    pixels = bitmap.width * bitmap.height
                    if pixels > limits.max_pixels_per_image or pixels > remaining_pixels:
                        raise ResourceLimitError("PDF rendered page exceeds Resource pixel limit")
                    image = bitmap.to_pil()
                    if for_search:
                        image = image.convert("RGB")
                        image.thumbnail((PDF_SEARCH_LONGEST_EDGE, PDF_SEARCH_LONGEST_EDGE))
                    output = BytesIO()
                    image.save(output, format="PNG")
                    return output.getvalue(), image.width * image.height
                finally:
                    bitmap.close()
            finally:
                page.close()
    except (ResourceParseError, ResourceLimitError):
        raise
    except (RuntimeError, ValueError, OSError) as exc:
        raise ResourceParseError("PDF page rendering failed") from exc


def page_figures(page) -> tuple[tuple[PdfRegion, ...], PdfRegion | None, PdfEquation | None]:
    import pypdfium2 as pdfium

    page_left, page_bottom, page_right, page_top = page.get_bbox()
    quarter_turns = page.get_rotation() // 90
    crops = []
    # Only top-level images have bounds in the physical page coordinate system.
    for image in page.get_objects(filter=(pdfium.raw.FPDF_PAGEOBJ_IMAGE,), max_depth=1):
        left, bottom, right, top = image.get_bounds()
        if not all(map(math.isfinite, (left, bottom, right, top))):
            continue
        if min(right, page_right) - max(left, page_left) < 2:
            continue
        if min(top, page_top) - max(bottom, page_bottom) < 2:
            continue
        margins = (
            max(0.0, left - page_left),
            max(0.0, bottom - page_bottom),
            max(0.0, page_right - right),
            max(0.0, page_top - top),
        )
        crops.append(margins[quarter_turns:] + margins[:quarter_turns])
        if len(crops) == PDF_READER_MAX_FIGURES:
            break
    region = None
    equation = None
    if not crops and not quarter_turns:
        from oam.resources.pdf_layout import captioned_vector_figure, displayed_equation

        region = captioned_vector_figure(page, (page_left, page_bottom, page_right, page_top))
        if region is None:
            equation = displayed_equation(page)
        bounds = region if equation is None else equation.region
        if bounds is not None:
            left, bottom, right, top = bounds
            crops.append(
                (left - page_left, bottom - page_bottom, page_right - right, page_top - top)
            )
    return tuple(crops), region, equation


def inspect_pdf_page_figures(
    original: OriginalDescriptor, page_number: int, limits: ResourceConfig, *, include_text: bool
) -> tuple[int, PdfVectorFigure | None, PdfEquation | None, bool]:
    import pypdfium2 as pdfium

    from oam.resources.pdf_layout import (
        extract_pdf_reading_markdown,
        has_figure_caption,
        has_numbered_layout_caption,
        has_unrendered_math,
        vector_figure_text,
    )
    from oam.resources.pdf_markdown_format import literal_markdown

    select_pdf_page(original, page_number, limits)
    with pdfium.PdfDocument(original.content) as document:
        page = document[page_number - 1]
        try:
            crops, region, equation = page_figures(page)
            figure = None
            if region is not None and include_text:
                with suppress(OSError, RuntimeError, ValueError):
                    figure = vector_figure_text(page, region)
            prefer_original = False
            if include_text:
                textpage = page.get_textpage()
                try:
                    native = textpage.get_text_bounded(errors="replace")
                    prefer_original = (
                        (not crops and has_figure_caption(native))
                        or (region is not None and figure is None)
                        or has_numbered_layout_caption(native)
                        or has_unrendered_math(textpage, equation.region if equation else region)
                    )
                    if figure or equation:
                        display = extract_pdf_reading_markdown(
                            page,
                            textpage,
                            without_region=figure.region if figure else equation.region,
                        )
                    if figure:
                        figure = replace(figure, display=display or literal_markdown(figure.body))
                    if equation:
                        equation = replace(
                            equation, display=display or literal_markdown(equation.display)
                        )
                finally:
                    textpage.close()
            return len(crops), figure, equation, prefer_original
        finally:
            page.close()


def page_has_visual_structure(page) -> bool:
    """Select text pages with a large image or a vector-drawn table grid."""
    import pypdfium2 as pdfium

    width, height = page.get_size()
    page_area = width * height
    for item in page.get_objects(filter=(pdfium.raw.FPDF_PAGEOBJ_IMAGE,)):
        left, bottom, right, top = item.get_bounds()
        image_area = abs((right - left) * (top - bottom))
        if page_area and image_area / page_area >= MAJOR_IMAGE_PAGE_FRACTION:
            return True
    horizontal_lines = 0
    vertical_lines = 0
    for item in page.get_objects(filter=(pdfium.raw.FPDF_PAGEOBJ_PATH,)):
        left, bottom, right, top = item.get_bounds()
        line_width = abs(right - left)
        line_height = abs(top - bottom)
        if line_width >= width * TABLE_LINE_LENGTH_FRACTION and line_height <= 3:
            horizontal_lines += 1
        if line_height >= height * TABLE_LINE_LENGTH_FRACTION and line_width <= 3:
            vertical_lines += 1
    return horizontal_lines >= 3 and vertical_lines >= 2


def render_pdf_rerank_pages(
    original: OriginalDescriptor,
    page_numbers: tuple[int, ...],
    limits: ResourceConfig,
) -> dict[int, bytes]:
    """Render selected pages from one open document using the reranker JPEG recipe."""
    import pypdfium2 as pdfium

    if original.media_type is not ResourceMediaType.PDF:
        raise ResourceParseError("PDF renderer requires application/pdf original bytes")
    enforce_byte_limit(original, limits)
    try:
        with pdfium.PdfDocument(original.content) as document:
            if len(document) > limits.max_pdf_pages:
                raise ResourceLimitError("PDF Resource exceeds page limit")
            if len(set(page_numbers)) != len(page_numbers) or any(
                not 1 <= number <= len(document) for number in page_numbers
            ):
                raise ResourceParseError("PDF page selection is invalid")
            result = {}
            total_pixels = 0
            for number in page_numbers:
                page = document[number - 1]
                try:
                    width, height = page.get_size()
                    scale = 640 / max(width, height)
                    render_width, render_height = (
                        math.ceil(width * scale),
                        math.ceil(height * scale),
                    )
                    if render_width * render_height > limits.max_input_pixels_per_image:
                        raise ResourceLimitError(
                            "PDF rendered page exceeds Resource input pixel limit"
                        )
                    if render_width * render_height > limits.max_pixels_per_image:
                        target_width, target_height = downscaled_dimensions(
                            render_width, render_height, limits.max_pixels_per_image
                        )
                        scale = math.nextafter(
                            min(target_width / width, target_height / height), 0.0
                        )
                    pixels = math.ceil(width * scale) * math.ceil(height * scale)
                    if total_pixels + pixels > limits.max_total_pixels:
                        raise ResourceLimitError(
                            "PDF rendered pages exceed Resource total pixel limit"
                        )
                    bitmap = page.render(scale=scale)
                    try:
                        image = bitmap.to_pil().convert("RGB")
                    finally:
                        bitmap.close()
                    image.thumbnail((640, 640))
                    pixels = image.width * image.height
                    total_pixels += pixels
                    if (
                        pixels > limits.max_pixels_per_image
                        or total_pixels > limits.max_total_pixels
                    ):
                        raise ResourceLimitError("PDF rendered pages exceed Resource pixel limit")
                    output = BytesIO()
                    image.save(output, format="JPEG", quality=70, optimize=True)
                    result[number] = output.getvalue()
                finally:
                    page.close()
            return result
    except (ResourceParseError, ResourceLimitError):
        raise
    except (RuntimeError, ValueError, OSError) as exc:
        raise ResourceParseError("PDF page rendering failed") from exc
