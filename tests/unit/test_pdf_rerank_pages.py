"""Real bounded JPEG rendering for selected physical PDF pages."""

import time
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfWriter

from oam.config import load_config
from oam.contracts.resources import ResourceMediaType
from oam.resources import pdf_isolated
from oam.resources.originals import OriginalDescriptor
from oam.resources.types import ResourceLimitError, ResourceParseError

LIMITS = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config.resource


def original_pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=600, height=300)
    writer.add_blank_page(width=300, height=600)
    out = BytesIO()
    writer.write(out)
    return OriginalDescriptor.from_bytes(ResourceMediaType.PDF, out.getvalue())


def test_selected_physical_pages_have_compact_jpeg_recipe():
    original = original_pdf()
    result = pdf_isolated.render_rerank_pages(original, (2, 1), LIMITS, timeout_seconds=10)
    assert list(result) == [2, 1]
    for number, size in [(1, (640, 320)), (2, (320, 640))]:
        with Image.open(BytesIO(result[number])) as image:
            assert image.format == "JPEG"
            assert image.mode == "RGB"
            assert image.size == size
            # JPEG quality 70 luminance quantization, independent of encoder output bytes.
            assert image.quantization[0][:8] == [10, 7, 6, 10, 14, 24, 31, 37]


def test_rerank_pages_enforce_page_and_aggregate_pixel_limits():
    original = original_pdf()
    with pytest.raises(ResourceLimitError):
        pdf_isolated.render_rerank_pages(
            original, (1,), LIMITS.model_copy(update={"max_pdf_pages": 1}), timeout_seconds=10
        )
    with pytest.raises(ResourceLimitError):
        pdf_isolated.render_rerank_pages(
            original,
            (1, 2),
            LIMITS.model_copy(update={"max_total_pixels": 300_000}),
            timeout_seconds=10,
        )
    result = pdf_isolated.render_rerank_pages(
        original, (1,), LIMITS.model_copy(update={"max_pixels_per_image": 100}), timeout_seconds=10
    )
    with Image.open(BytesIO(result[1])) as image:
        assert image.width * image.height <= 100


def test_real_child_is_cancelled_by_caller_deadline():
    start = time.monotonic()
    with pytest.raises(ResourceParseError, match="timed out"):
        pdf_isolated.render_rerank_pages(original_pdf(), (1,), LIMITS, timeout_seconds=0.001)
    assert time.monotonic() - start < 2


@pytest.mark.parametrize("pages", [(0,), (3,), (1, 1)])
def test_invalid_physical_page_selection_is_rejected(pages):
    with pytest.raises(ResourceParseError):
        pdf_isolated.render_rerank_pages(original_pdf(), pages, LIMITS, timeout_seconds=10)


@pytest.mark.parametrize("overrides", [{"max_bytes": 10}, {"max_input_pixels_per_image": 100}])
def test_rerank_pages_reject_oversized_input(overrides):
    with pytest.raises(ResourceLimitError):
        pdf_isolated.render_rerank_pages(
            original_pdf(), (1,), LIMITS.model_copy(update=overrides), timeout_seconds=10
        )


def test_expired_deadline_is_rejected_and_empty_selection_needs_no_render():
    original = original_pdf()
    with pytest.raises(ResourceParseError, match="timed out"):
        pdf_isolated.render_rerank_pages(original, (1,), LIMITS, timeout_seconds=0)
    assert pdf_isolated.render_rerank_pages(original, (), LIMITS, timeout_seconds=0) == {}
