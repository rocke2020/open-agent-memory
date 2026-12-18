"""PDF layout evidence retains its physical page and source regions."""

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from oam.config import EmbeddingModelBinding, ModelCapability, ModelsConfig, load_config
from oam.contracts.resources import ResourceMediaType
from oam.indexing.identity import index_generation
from oam.models.embedding_inputs import EmbeddingAdmission
from oam.models.runtime import ImageEmbeddingInput
from oam.resources import page_embeddings
from oam.resources.originals import OriginalDescriptor
from oam.resources.pdf_isolated import inspect_pdf, render_page
from oam.resources.types import PdfLayoutBlock
from oam.tokens import TokenCounter

LIMITS = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config.resource


def document(commands):
    writer = PdfWriter()
    page = writer.add_blank_page(600, 800)
    fonts = DictionaryObject()
    for name, font in (("/F1", "/Helvetica"), ("/F2", "/Helvetica-Bold"), ("/F3", "/CMEX10")):
        fonts[NameObject(name)] = DictionaryObject(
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
    output = BytesIO()
    writer.write(output)
    return OriginalDescriptor.from_bytes(ResourceMediaType.PDF, output.getvalue())


def text(x, y, content, *, font=1, size=10):
    content = content.replace("(", r"\(").replace(")", r"\)")
    return f"BT /F{font} {size} Tf {x} {y} Td ({content}) Tj ET"


def fraction_document(relation="=", *, trailing_term=False, adjacent_heading="", ruled_table=False):
    return document(
        [
            text(72, 690, "Structured heading", size=16),
            text(72, 665, "The separate control paragraph stays searchable."),
            text(72, 645, "The gradient of the intermediate hidden state is:"),
            *([text(256, 635, adjacent_heading)] if adjacent_heading else []),
            "0.5 w 235 619 m 253 619 l S 297 619 m 315 619 l S",
            text(236, 625, "dL"),
            text(236, 607, "dh1"),
            text(270, 617, relation),
            text(298, 625, "dL"),
            text(298, 607, "dh2"),
            *([text(335, 617, "+ C")] if trailing_term else []),
            text(72, 590, "The identity term preserves a direct gradient path."),
            text(72, 555, "The later control paragraph stays searchable."),
            *(
                [
                    "72 450 m 350 450 l S",
                    "72 360 m 350 360 l S",
                    "72 270 m 350 270 l S",
                    "72 270 m 72 450 l S",
                    "350 270 m 350 450 l S",
                ]
                if ruled_table
                else []
            ),
        ]
    )


@pytest.mark.parametrize("relation", ["=", "and"])
def test_displayed_fractions_use_original_crop_with_nearby_prose(relation):
    original = fraction_document(relation)
    [page] = inspect_pdf(original, LIMITS)
    equation = getattr(page, "equation", None)
    if relation == "and":
        assert equation is None
        return

    assert equation is not None
    assert "gradient of the intermediate hidden state" in equation.evidence
    assert "identity term preserves" in equation.evidence
    assert "dh1" not in equation.evidence and "dh2" not in equation.body
    assert (
        "separate control paragraph" in equation.body and "later control paragraph" in equation.body
    )
    assert "identity term preserves" not in equation.body
    image, _ = render_page(original, 1, LIMITS, remaining_pixels=LIMITS.max_total_pixels, figure=1)
    with Image.open(BytesIO(image)) as crop:
        assert 160 <= crop.width <= 235 and 49 <= crop.height <= 110
        assert crop.convert("L").getextrema() == (0, 255)


def test_partial_equation_does_not_get_a_crop():
    [page] = inspect_pdf(fraction_document(trailing_term=True), LIMITS)
    assert page.equation is None
    assert "+ C" in page.text


@pytest.mark.parametrize("heading", ["Case One", "Q1"])
def test_equation_crop_does_not_consume_nearby_prose_heading(heading):
    [page] = inspect_pdf(fraction_document(adjacent_heading=heading), LIMITS)
    assert page.equation is None
    assert heading in page.text


def test_unrelated_grid_does_not_discard_detected_equation():
    [page] = inspect_pdf(fraction_document(ruled_table=True), LIMITS)
    assert page.needs_vision
    assert page.equation is not None


def test_ruled_table_keeps_values_with_headers_merged_parent_and_referenced_note():
    rules = [f"40 {y} m 290 {y} l S" for y in (710, 686, 617)]
    rules += [f"108 {y} m 290 {y} l S" for y in (662, 637)]
    rules += [f"{x} 617 m {x} 710 l S" for x in (40, 108, 216, 290)]
    original = document(
        [
            *rules,
            text(40, 725, "Staff metrics", font=2),
            text(45, 694, "Category"),
            text(111, 694, "Metric"),
            text(220, 694, "December 2024"),
            text(45, 646, "Workforce"),
            text(111, 675, "Voluntary attrition"),
            text(111, 665, "Global"),
            text(223, 672, "9%"),
            text(111, 646, "Women officers"),
            text(223, 646, "29%"),
            text(111, 625, "All employees"),
            text(223, 625, "10"),
            text(40, 605, "12. Officers include regional directors.", size=8),
            # A late source-stream glyph still belongs to the row where it is painted.
            text(184, 650, "12", size=6),
            text(234, 629, "6", size=6),
        ]
    )
    [page] = inspect_pdf(original, LIMITS.model_copy(update={"pdf_layout_text_grouping": True}))

    units = getattr(page, "layout_blocks", ())
    assert units, "The isolated PDF inspector must return source-backed layout blocks."
    [attrition] = [u for u in units if "Voluntary attrition" in u.text and "9%" in u.text]
    assert "Global" in attrition.text and "Workforce" in attrition.text
    assert "Staff metrics" in attrition.text and "December 2024" in attrition.text
    assert "regional directors" not in attrition.text
    [officers] = [u for u in units if "Women officers" in u.text and "29%" in u.text]
    assert "regional directors" in officers.text
    assert any(bottom < 606 < top for _, bottom, _, top in officers.regions)
    [scale] = [unit for unit in units if "All employees" in unit.text]
    assert "10⁶" in scale.text and "regional directors" not in scale.text
    assert page.locator == "pdf:page:0001"
    [legacy] = inspect_pdf(original, LIMITS)
    assert page.text == legacy.text


def test_column_continuation_stays_with_its_bold_paragraph_lead():
    original = document(
        [
            text(40, 245, "Leadership", font=2),
            text(40, 226, "Roles as of 1 March 2025."),
            text(40, 60, "Ada Quinn", font=2),
            text(97, 60, "Chair and Chief Executive"),
            text(320, 725, "Officer since 2023."),
            text(320, 702, "Max Bell", font=2),
            text(368, 702, "Technology Director."),
        ]
    )
    [page] = inspect_pdf(original, LIMITS.model_copy(update={"pdf_layout_text_grouping": True}))

    blocks = getattr(page, "layout_blocks", ())
    [officer] = [u for u in blocks if "Ada Quinn" in u.text]
    assert "Chief Executive Officer since 2023" in officer.text
    assert "Roles as of 1 March 2025" in officer.text
    assert "Max Bell" not in officer.text
    assert any(left < 100 for left, *_ in officer.regions)
    assert any(left > 300 for left, *_ in officer.regions)


def test_unstructured_text_pdf_keeps_the_existing_extraction_path():
    original = document([text(40, 700, "This page has one plain paragraph.")])
    [page] = inspect_pdf(original, LIMITS.model_copy(update={"pdf_layout_text_grouping": True}))

    assert page.text == "This page has one plain paragraph."
    assert not page.layout_blocks and not page.needs_vision


def test_plain_enumerators_before_bold_clause_titles_preserve_paragraph_boundaries():
    original = document(
        [
            text(40, 700, "The rate remains in effect for outstanding notes."),
            text(40, 688, "The original schedule lists the payment dates."),
            text(69, 666, "(b)"),
            text(85, 666, "Payment deferral", font=2),
            text(172, 666, "starts when notice is given."),
            text(40, 654, "No earlier payment is owed."),
            text(69, 632, "(iv)"),
            text(88, 632, "Notice period", font=2),
            text(158, 632, "lasts at least thirty days."),
            text(40, 620, "The recipient must confirm delivery."),
        ]
    )
    [page] = inspect_pdf(original, LIMITS.model_copy(update={"pdf_layout_text_grouping": True}))
    [opening, deferral, notice] = page.layout_blocks

    assert "original schedule" in opening.body
    assert deferral.qualifiers == "(b) Payment deferral"
    assert "No earlier payment is owed." in deferral.body
    assert "Notice period" not in deferral.body
    assert notice.qualifiers == "(iv) Notice period"
    assert "The recipient must confirm delivery." in notice.body
    assert deferral.regions[0][1] > notice.regions[0][3]
    [native] = inspect_pdf(original, LIMITS)
    assert page.text == native.text and page.locator == native.locator


def test_aligned_numeric_rows_separate_when_a_ruling_covers_several_rows():
    original = document(
        [
            *(f"40 {y} m 330 {y} l S" for y in (718, 690, 615, 581)),
            *(f"{x} 581 m {x} 718 l S" for x in (40, 189, 255, 330)),
            text(41, 736, "Client balances", font=2),
            text(197, 702, "2024"),
            text(266, 702, "2023"),
            text(45, 674, "Starting balance"),
            text(200, 674, "1,617,740"),
            text(266, 674, "1,401,474"),
            text(45, 650, "Net client flows"),
            text(200, 650, "79,227"),
            text(266, 650, "52,227"),
            text(45, 628, "Market changes"),
            text(200, 628, "185,244"),
            text(266, 628, "164,039"),
            text(45, 598, "Ending balance"),
            text(200, 598, "1,882,211"),
            text(266, 598, "1,617,740"),
        ]
    )
    [page] = inspect_pdf(original, LIMITS.model_copy(update={"pdf_layout_text_grouping": True}))
    [flows] = [
        block
        for block in page.layout_blocks
        if block.kind == "table_row" and "Net client flows" in block.body
    ]

    assert flows.body == "Net client flows | 79,227 | 52,227"
    assert "Client balances" in flows.qualifiers
    assert "2024" in flows.qualifiers and "2023" in flows.qualifiers


def test_stacked_tables_use_their_own_captions_and_year_columns():
    original = document(
        [
            *(f"40 {y} m 189 {y} l S" for y in (708, 673, 653, 602, 570, 547)),
            *(f"189 {y} m 255 {y} l 330 {y} l S" for y in (720, 614)),
            *(
                f"{a} {y} m {b} {y} l S"
                for y in (708, 673, 653, 602, 570, 547)
                for a, b in ((189, 255), (255, 330))
            ),
            text(40, 740, "Cash and trading assets"),
            text(197, 714, "2025"),
            text(265, 714, "2024"),
            text(45, 695, "Cash"),
            text(200, 695, "84"),
            text(268, 695, "80"),
            text(45, 662, "Total assets"),
            text(200, 662, "101"),
            text(268, 662, "93"),
            text(40, 636, "Lending balance and allowances"),
            text(215, 621, "Reporting year"),
            text(197, 608, "2025"),
            text(265, 608, "2024"),
            text(45, 589, "Gross loans"),
            text(200, 589, "75"),
            text(268, 589, "71"),
            text(45, 556, "Allowance for losses"),
            text(200, 556, "4"),
            text(268, 556, "6"),
        ]
    )
    [page] = inspect_pdf(original, LIMITS.model_copy(update={"pdf_layout_text_grouping": True}))
    rows = {block.body: block for block in page.layout_blocks if block.kind == "table_row"}
    assets = rows["Total assets | 101 | 93"]
    allowance = rows["Allowance for losses | 4 | 6"]
    assert "Cash and trading assets" in assets.qualifiers
    assert "Lending balance and allowances" in allowance.qualifiers
    assert "Cash and trading assets" not in allowance.qualifiers
    assert "2025" in allowance.qualifiers and "2024" in allowance.qualifiers
    assert all(region[3] < 653 for region in allowance.regions)


@pytest.mark.parametrize("year_row_stub", [False, True])
def test_stacked_segment_headers_bind_to_the_rows_below_them(year_row_stub):
    original = document(
        [
            *(
                f"{left} {y} m {right} {y} l S"
                for y in (735, 668, 652, 637, 625, 568, 552, 536, 524)
                for left, right in ((40, 220), (220, 285), (285, 355), (355, 430), (430, 523))
            ),
            *(
                f"{left} {y} m {right} {y} l S"
                for y in (698, 686, 609, 597)
                for left, right in ((220, 285), (285, 355), (360, 430), (430, 523))
            ),
            text(40, 724, "Business units", font=2),
            text(249, 701, "Personal Banking", font=2),
            text(398, 701, "Commercial", font=2),
            text(243, 689, "2025"),
            text(319, 689, "2024"),
            text(386, 689, "2025"),
            text(471, 689, "2024"),
            text(249, 612, "Trust Services", font=2),
            text(398, 612, "Capital Markets", font=2),
            text(243, 600, "2025"),
            text(319, 600, "2024"),
            text(386, 600, "2025"),
            text(471, 600, "2024"),
            *([text(42, 600, "Maturity years")] if year_row_stub else []),
            *(
                text(x, y, value)
                for y, *values in (
                    (679, "Revenue", "93", "91", "88", "84"),
                    (659, "Costs", "72", "70", "69", "63"),
                    (644, "Net income", "21", "20", "19", "18"),
                    (630, "Total assets", "410", "403", "355", "351"),
                    (584, "Revenue", "61", "57", "49", "39"),
                    (562, "Costs", "50", "49", "40", "31"),
                    (547, "Net income", "11", "8", "9", "8"),
                    (531, "Total assets", "155", "150", "143", "140"),
                )
                for x, value in zip((42, 243, 319, 386, 471), values, strict=True)
            ),
        ]
    )
    [page] = inspect_pdf(original, LIMITS.model_copy(update={"pdf_layout_text_grouping": True}))
    incomes = [
        b for b in page.layout_blocks if b.kind == "table_row" and b.body.startswith("Net income")
    ]
    assert len(incomes) == 2
    assert "Personal Banking" in incomes[0].qualifiers
    if year_row_stub:
        assert "Trust Services" not in incomes[1].qualifiers
        assert "Maturity years" in page.text
        return
    assert "Trust Services" in incomes[1].qualifiers
    assert "Capital Markets" in incomes[1].qualifiers
    assert "Personal Banking" not in incomes[1].qualifiers
    assert "Total assets" not in incomes[1].qualifiers
    assert all(top < 625 for _, _, _, top in incomes[1].regions)


@pytest.mark.parametrize("matching_labels", [True, False])
def test_sparse_ruled_table_keeps_grouped_dates_and_values(matching_labels):
    repeated = ("Listed", "Unlisted" if matching_labels else "Projected", "Total")
    original = document(
        [
            *(f"40 {y} m 540 {y} l S" for y in (738, 581, 569)),
            "205 700 m 367 700 l S",
            "374 700 m 540 700 l S",
            "205 689 m 540 689 l S",
            text(40, 722, "Assets by valuation basis", font=2),
            text(40, 692, "Amounts in millions"),
            text(250, 692, "December 31, 2024", font=2, size=8),
            text(418, 692, "December 31, 2023", font=2, size=8),
            *(
                text(x, 703, label, size=8)
                for x, label in zip(
                    (218, 270, 326, 387, 439, 496),
                    ("Listed", "Unlisted", "Total", *repeated),
                    strict=True,
                )
            ),
            text(206, 677, "$", size=8),
            text(263, 677, "$", size=8),
            *(
                text(x, y, value, size=8)
                for y, *values in (
                    (677, "Cash", "120", "-", "138", "111", "13", "124"),
                    (662, "Public stocks", "45", "16", "61", "29", "11", "40"),
                    (647, "Private stocks", "3", "28", "31", "3", "24", "27"),
                    (632, "Corporate debt", "8", "39", "47", "9", "38", "47"),
                    (617, "Other holdings", "15", "2", "17", "12", "2", "14"),
                    (602, "Restricted cash", "45", "3", "48", "43", "3", "46"),
                    (575, "Total", "236", "106", "342", "207", "91", "298"),
                )
                for x, value in zip((42, 222, 279, 333, 392, 449, 501), values, strict=True)
            ),
            text(40, 551, "Subsequent narrative belongs outside the table."),
        ]
    )
    [page] = inspect_pdf(original, LIMITS.model_copy(update={"pdf_layout_text_grouping": True}))
    matching = [
        row
        for row in page.layout_blocks
        if row.kind == "table_row" and "Corporate debt" in row.body
    ]
    if not matching_labels:
        assert not matching and "Corporate debt" in page.text
        return
    assert len(matching) == 1
    [debt] = matching
    assert "Assets by valuation basis" in debt.qualifiers
    assert "Amounts in millions" in debt.qualifiers
    assert "December 31, 2024" in debt.text and "December 31, 2023" in debt.text
    assert "Unlisted: 39" in debt.body and "Unlisted: 38" in debt.body
    assert debt.body.index("December 31, 2024") < debt.body.index("Unlisted: 39")
    assert debt.body.index("Unlisted: 39") < debt.body.index("December 31, 2023")
    assert debt.body.index("December 31, 2023") < debt.body.index("Unlisted: 38")
    assert "Subsequent narrative" not in debt.text
    assert any(
        left < 45 < right and bottom < 634 < top for left, bottom, right, top in debt.regions
    )
    [cash] = [
        row
        for row in page.layout_blocks
        if row.kind == "table_row" and row.body.startswith("Cash |")
    ]
    assert "Listed: $ 120" in cash.body
    assert "Unlisted: $ -" in cash.body


@pytest.mark.parametrize("row_count", [1, 3])
def test_years_crossing_value_column_boundaries_stay_in_the_header(row_count):
    columns = (40, 175, 224, 237, 286, 299, 360)
    body = [
        (646, "Operating revenue", "145", "131", "126"),
        (616, "Operating costs", "103", "97", "89"),
        (585, "Net income", "42", "34", "37"),
    ][:row_count]
    original = document(
        [
            *(
                f"{left} {y} m {right} {y} l S"
                for y in (710, 686, 659, 630, 601, 572)
                for left, right in zip(columns, columns[1:], strict=False)
            ),
            text(40, 737, "Results by reporting year"),
            text(45, 696, "Amounts in millions"),
            text(214, 696, "2025"),
            text(276, 696, "2024"),
            text(319, 696, "2023"),
            text(186, 673, "Recorded"),
            text(249, 673, "Paid"),
            text(315, 673, "Deferred"),
            *(
                text(x, y, value)
                for y, *values in body
                for x, value in zip((45, 186, 249, 315), values, strict=True)
            ),
        ]
    )
    [page] = inspect_pdf(original, LIMITS.model_copy(update={"pdf_layout_text_grouping": True}))
    rows = [block for block in page.layout_blocks if block.kind == "table_row"]

    assert [block.body for block in rows] == [" | ".join(values) for _, *values in body]
    assert all("2025 | 2024 | 2023" in block.qualifiers for block in rows)
    assert all("Recorded | Paid | Deferred" in block.qualifiers for block in rows)
    assert all("Amounts in millions" in block.qualifiers for block in rows)
    assert all(block.regions[0][1] < 698 < block.regions[0][3] for block in rows)


def test_unheaded_table_does_not_use_preceding_data_rows_as_headers():
    original = document(
        [
            *(f"40 {y} m 330 {y} l S" for y in (690, 660, 631, 600)),
            *(f"{x} 600 m {x} 690 l S" for x in (40, 189, 255, 330)),
            text(45, 716, "Return on assets"),
            text(197, 716, "9.06"),
            text(266, 716, "9.17"),
            text(45, 703, "Dividend payout ratio"),
            text(197, 703, "30.67"),
            text(266, 703, "29.65"),
            text(45, 675, "Book value"),
            text(197, 675, "35.79"),
            text(266, 675, "33.34"),
            text(45, 645, "Tangible book value"),
            text(197, 645, "26.58"),
            text(266, 645, "24.46"),
            text(45, 616, "Market capitalization"),
            text(197, 616, "334,497"),
            text(266, 616, "314,240"),
        ]
    )
    [page] = inspect_pdf(original, LIMITS.model_copy(update={"pdf_layout_text_grouping": True}))
    assert "Tangible book value" in page.text and "26.58" in page.text
    assert not any(
        block.kind == "table_row" and "Book value" in block.body for block in page.layout_blocks
    )


@pytest.mark.parametrize(
    ("ruled_year_header", "intervening_caption"), [(True, False), (False, False), (True, True)]
)
def test_partially_ruled_rows_keep_their_verified_year_columns(
    ruled_year_header, intervening_caption
):
    header_y = 709 if intervening_caption else 704
    original = document(
        [
            *(f"40 {y} m 330 {y} l S" for y in (670, 647, 624, 600)),
            *(f"{x} 600 m {x} 670 l S" for x in (40, 189, 255, 330)),
            *([f"189 {header_y - 2} m 395 {header_y - 2} l S"] if ruled_year_header else []),
            text(45, header_y + 6, "Segment results"),
            text(45, header_y, "Amounts in millions"),
            text(200, header_y, "2025"),
            text(266, header_y, "2024"),
            *([text(45, 697, "2023 and 2022 results")] if intervening_caption else []),
            text(45, 687, "Gross revenue"),
            text(200, 687, "912"),
            text(266, 687, "807"),
            text(45, 678, "Operating results:"),
            text(45, 657, "Operating profit"),
            text(200, 657, "162"),
            text(266, 657, "149"),
            text(45, 635, "Tax expense"),
            text(200, 635, "18"),
            text(266, 635, "15"),
            text(45, 612, "Net income"),
            text(200, 612, "144"),
            text(266, 612, "134"),
        ]
    )
    [page] = inspect_pdf(original, LIMITS.model_copy(update={"pdf_layout_text_grouping": True}))
    rows = [block for block in page.layout_blocks if block.kind == "table_row"]
    assert "Gross revenue" in page.text and "Net income" in page.text
    if not ruled_year_header or intervening_caption:
        assert not rows
        return

    [income] = [block for block in rows if block.body == "Net income | 144 | 134"]
    assert income.qualifiers == "Amounts in millions | 2025 | 2024"
    assert income.regions[0][0] < 200 < 266 < income.regions[0][2]
    assert income.regions[0][1] < 706 < income.regions[0][3]
    assert all(region[3] < 670 for region in income.regions[1:])


def test_table_header_crossing_data_columns_stays_intact_and_excludes_body_rows():
    original = document(
        [
            *(f"40 {y} m 540 {y} l S" for y in (690, 615, 590, 565)),
            *(f"280 {y} m 395 {y} l S" for y in (650, 615, 590)),
            *(f"395 {y} m 540 {y} l S" for y in (650, 615, 590)),
            text(40, 718, "Extra background ends here."),
            text(40, 707, "Selected figures", font=2),
            text(43, 677, "Table 1", font=2),
            text(340, 677, "Quarterly revenue by market", font=2),
            text(45, 654, "Amounts in millions"),
            text(310, 654, "2025", font=2),
            text(446, 654, "2024", font=2),
            text(50, 637, "Domestic"),
            text(320, 637, "52"),
            text(449, 637, "47"),
            text(50, 622, "International"),
            text(320, 622, "41"),
            text(449, 622, "38"),
            text(50, 605, "Combined"),
            text(320, 605, "93"),
            text(449, 605, "85"),
        ]
    )
    [page] = inspect_pdf(original, LIMITS.model_copy(update={"pdf_layout_text_grouping": True}))

    [row] = [b for b in page.layout_blocks if b.kind == "table_row" and "Combined" in b.body]
    assert row.body == "Combined | 93 | 85"
    assert "Quarterly revenue by market" in row.qualifiers
    assert "Amounts in millions" in row.qualifiers
    assert "2025" in row.qualifiers and "2024" in row.qualifiers
    assert "Domestic" not in row.qualifiers and "International" not in row.qualifiers
    assert "Extra background ends here" not in row.qualifiers


def test_narrow_column_gutter_keeps_separate_pdf_text_streams():
    original = document(
        [
            text(40, 720, "Capital allocation", font=2),
            text(40, 695, "Allocated capital covers market risk across key areas."),
            text(40, 679, "These capital requirements account for separate business units."),
            text(40, 659, "Limits", font=2),
            text(76, 659, "apply to each segment."),
            text(287, 720, "Employment disclosure", font=2),
            text(287, 695, "The headcount figure uses full-time equivalents."),
            text(344, 679, "This includes staff employed through subsidiaries."),
        ]
    )
    [page] = inspect_pdf(original, LIMITS.model_copy(update={"pdf_layout_text_grouping": True}))
    [left] = [block for block in page.layout_blocks if "Allocated capital covers" in block.text]
    [right] = [block for block in page.layout_blocks if "The headcount figure uses" in block.text]
    assert left is not right
    assert "Employment disclosure" not in left.text and "Capital allocation" not in right.text
    assert "Capital allocation" in left.qualifiers and "Employment disclosure" in right.qualifiers


def test_page_index_embeds_qualified_rows_and_publishes_their_source_regions(monkeypatch):
    original = document([text(40, 600, "Original text remains citable.")])
    embedding = EmbeddingModelBinding(
        protocol="openai_compatible",
        model="fixture",
        endpoint_env="TEST_EMBEDDING_ENDPOINT",
        capabilities=frozenset({ModelCapability.EMBEDDINGS, ModelCapability.IMAGE_EMBEDDINGS}),
    )
    env = {"TEST_EMBEDDING_ENDPOINT": "http://127.0.0.1:9"}
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config.model_copy(
        update={"models": ModelsConfig(embedding=embedding)}
    )
    indexed = config.model_copy(
        update={"resource": LIMITS.model_copy(update={"enable_img_embedding": True})}
    )
    layout = indexed.model_copy(
        update={"resource": indexed.resource.model_copy(update={"pdf_layout_text_grouping": True})}
    )
    assert index_generation(layout, env) != index_generation(indexed, env)
    assert index_generation(layout, env).endswith("_pdf_layout_v3_resource_pages_v1")

    requests, published = [], []

    def embed(inputs, **_kwargs):
        if isinstance(inputs[0], ImageEmbeddingInput):
            (image,) = inputs
            assert image.text == "title: annual | text: "
            return {"vectors": [[0.0, 1.0]]}
        requests.extend(inputs)
        return {"vectors": [[1.0, 0.0] for _ in inputs]}

    def publish(*args, **kwargs):
        published.append((args, kwargs))

    store = SimpleNamespace(
        config=layout,
        generation_id=index_generation(layout, env),
        checkpoint=lambda stage, inputs, produce: produce(),
        publish_resource_page_embeddings=publish,
    )
    models = SimpleNamespace(
        embed=embed,
        embedding_admission=EmbeddingAdmission(TokenCounter("fixture", len), 120, 240, 10, False),
    )
    block = PdfLayoutBlock(
        "table_row",
        "Staff metrics | December 2024",
        "Voluntary attrition | Global | 9%",
        ((40, 600, 290, 618),),
    )
    page = SimpleNamespace(page_number=1, text="Native PDF text", layout_blocks=(block,))
    png = BytesIO()
    Image.new("RGB", (1, 1)).save(png, "PNG")
    monkeypatch.setattr(page_embeddings, "render_page", lambda *args, **kwargs: (png.getvalue(), 1))

    page_embeddings.index_resource_page_embeddings(
        store,
        models,
        original,
        "evidence",
        filename="annual.pdf",
        pages=(page,),
        blocks=(),
        spans={},
        pixels_remaining=100,
        admission=models.embedding_admission,
    )

    assert requests == ["title: annual | text: " + block.text]
    [((owner, physical_page, vectors), extra)] = published
    assert (owner, physical_page) == ("evidence", 1)
    assert vectors == [("image", 0, [0.0, 1.0]), ("unit", 0, [1.0, 0.0])]
    assert extra["layout_blocks"] == {0: block}
