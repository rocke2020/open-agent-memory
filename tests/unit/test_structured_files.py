"""Real format fixtures preserve original structural coordinates."""

import importlib
from io import BytesIO
from zipfile import ZipFile

from oam.config import ResourceConfig


def limits():
    return ResourceConfig(
        max_output_tokens=4096,
        max_bytes=100000,
        url_fetch_timeout_seconds=30,
        pdf_child_timeout_seconds=30,
        max_pdf_pages=20,
        max_images=20,
        max_input_pixels_per_image=1000000,
        max_pixels_per_image=1000000,
        max_total_pixels=10000000,
    )


def package(files):
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        for name, value in files.items():
            archive.writestr(name, value)
    return output.getvalue()


def parser():
    assert importlib.util.find_spec("oam.resources.structured_files"), (
        "structured parser is not implemented"
    )
    return importlib.import_module("oam.resources.structured_files").parse_structured


def test_docx_keeps_paragraph_positions_across_empty_blocks():
    content = package(
        {
            "word/document.xml": (
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordproces'
                'singml/2006/main"><w:body><w:p/><w:p><w:r><w:t>Harbor budget 42</'
                "w:t></w:r></w:p></w:body></w:document>"
            ),
        }
    )
    units = parser()(content, "report.docx", "", limits())
    assert any(u.text == "Harbor budget 42" and u.location["block"] == 2 for u in units)


def test_xlsx_preserves_cell_reference_and_formula():
    content = package(
        {
            "xl/workbook.xml": (
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/'
                '2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocum'
                'ent/2006/relationships"><sheets><sheet name="Costs" sheetId="1" r'
                ':id="rId1"/></sheets></workbook>'
            ),
            "xl/_rels/workbook.xml.rels": (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2'
                '006/relationships"><Relationship Id="rId1" Target="worksheets/she'
                'et1.xml"/></Relationships>'
            ),
            "xl/worksheets/sheet1.xml": (
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml'
                '/2006/main"><sheetData><row r="9"><c r="D9"><f>SUM(D1:D8)</f><v>4'
                "2</v></c></row></sheetData></worksheet>"
            ),
        }
    )
    units = parser()(content, "cost.xlsx", "", limits())
    assert any(
        u.location["sheet"] == "Costs"
        and "D9" in u.locator
        and "42" in u.text
        and "SUM(D1:D8)" in u.text
        for u in units
    )


def test_presentation_preserves_empty_physical_slide():
    content = package(
        {
            "ppt/presentation.xml": (
                '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presen'
                'tationml/2006/main" xmlns:r="http://schemas.openxmlformats.org/of'
                'ficeDocument/2006/relationships"><p:sldIdLst><p:sldId r:id="one"/'
                '><p:sldId r:id="two"/></p:sldIdLst></p:presentation>'
            ),
            "ppt/_rels/presentation.xml.rels": (
                '<Relationships><Relationship Id="one" Target="slides/slide1.xml"/'
                '><Relationship Id="two" Target="slides/slide2.xml"/></Relationshi'
                "ps>"
            ),
            "ppt/slides/slide1.xml": "<slide/>",
            "ppt/slides/slide2.xml": (
                '<slide xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                "<a:p><a:r><a:t>Harbor</a:t></a:r><a:br/><a:r><a:t>42</a:t></a:r></a:p></slide>"
            ),
        }
    )
    units = parser()(content, "deck.pptx", "", limits())
    assert any(u.text == "Harbor\n42" and u.location["slide"] == 2 for u in units)


def test_expanded_archive_and_xml_entities_rejected():
    import pytest

    content = package({"word/document.xml": '<!DOCTYPE x [<!ENTITY x "unsafe">]><x>&x;</x>'})
    with pytest.raises(ValueError, match="declarations"):
        parser()(content, "unsafe.docx", "", limits())
    content = package({"word/document.xml": "x" * 100001})
    with pytest.raises(ValueError, match="byte limit"):
        parser()(content, "large.docx", "", limits())


def test_csv_groups_rows_and_preserves_headers():
    units = parser()(b"Name,Weight (kg)\nBoat,42\n", "weights.csv", "", limits())
    assert any(
        "Boat" in u.text and "Weight (kg)" in u.text and u.location["row"] == 2 for u in units
    )


def test_odg_keeps_physical_page_number():
    content = package(
        {
            "content.xml": (
                '<root xmlns:d="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"'
                "><d:page/><d:page><p>Harbor 42</p></d:page></root>"
            ),
        }
    )
    units = parser()(content, "drawing.odg", "", limits())
    assert any("Harbor 42" in u.text and u.location["page"] == 2 for u in units)


def test_rtf_decodes_unicode():
    units = parser()(rb"{\rtf1\ansi Harbor \u20013?}", "a.rtf", "", limits())
    assert "Harbor 中" in units[0].text


def test_slide_two_figures_have_distinct_locators():
    from PIL import Image

    png = BytesIO()
    Image.new("RGB", (2, 2), "red").save(png, format="PNG")
    content = package(
        {
            "ppt/presentation.xml": (
                '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presen'
                'tationml/2006/main" xmlns:r="http://schemas.openxmlformats.org/of'
                'ficeDocument/2006/relationships"><p:sldIdLst><p:sldId r:id="one"/'
                "></p:sldIdLst></p:presentation>"
            ),
            "ppt/_rels/presentation.xml.rels": (
                '<Relationships><Relationship Id="one" Target="slides/slide1.xml"/></Relationships>'
            ),
            "ppt/slides/slide1.xml": (
                '<slide xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/'
                'main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2'
                '006/relationships"><a:blip r:embed="a"/><a:blip r:embed="b"/></sl'
                "ide>"
            ),
            "ppt/slides/_rels/slide1.xml.rels": (
                '<Relationships><Relationship Id="a" Target="../media/a.png"/><Rel'
                'ationship Id="b" Target="../media/b.png"/></Relationships>'
            ),
            "ppt/media/a.png": png.getvalue(),
            "ppt/media/b.png": png.getvalue(),
        }
    )
    images = [u for u in parser()(content, "deck.pptx", "", limits()) if u.png]
    assert len(images) == 2
    assert len({u.locator for u in images}) == 2


def test_epub_spine_order_and_heading():
    content = package(
        {
            "META-INF/container.xml": (
                '<container><rootfiles><rootfile full-path="OPS/book.opf"/></rootfiles></container>'
            ),
            "OPS/book.opf": (
                '<package><manifest><item id="two" href="two.xhtml"/><item id="one'
                '" href="one.xhtml"/></manifest><spine><itemref idref="one"/><item'
                'ref idref="two"/></spine></package>'
            ),
            "OPS/one.xhtml": "<html><body><h1>Harbor</h1><p>Budget 42</p></body></html>",
            "OPS/two.xhtml": "<html><body><p>Later</p></body></html>",
        }
    )
    units = parser()(content, "book.epub", "", limits())
    assert units[1].text == "Budget 42" and units[1].heading == "Harbor"
    assert units[1].location["chapter"] == 1


def test_ods_repeated_empty_rows_preserve_row_coordinate():
    content = package(
        {
            "content.xml": (
                '<root xmlns:t="urn:oasis:names:tc:opendocument:xmlns:table:1.0"><'
                't:table t:name="Costs"><t:table-row t:number-rows-repeated="8"/><'
                "t:table-row><t:table-cell><p>42 kg</p></t:table-cell></t:table-ro"
                "w></t:table></root>"
            ),
        }
    )
    units = parser()(content, "a.ods", "", limits())
    assert units[0].location["row"] == 9


def test_legacy_xls_retains_nonzero_origin():
    from pathlib import Path

    original = Path(__file__).parents[1] / "fixtures/legacy/costs.xls"
    units = parser()(original.read_bytes(), "costs.xls", "application/vnd.ms-excel", limits())
    assert units[0].location["row"] == 9 and "D9" in units[0].locator


def test_utf16_entity_declaration_rejected():
    import pytest
    from defusedxml.common import DefusedXmlException

    content = package(
        {"word/document.xml": '<!DOCTYPE x [<!ENTITY x "unsafe">]><x>&x;</x>'.encode("utf-16")}
    )
    with pytest.raises((ValueError, DefusedXmlException)):
        parser()(content, "unsafe.docx", "", limits())


def test_docx_heading_is_carried_to_following_paragraph():
    content = package(
        {
            "word/document.xml": (
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordproces'
                'singml/2006/main"><w:body><w:p><w:pPr><w:pStyle w:val="Heading1"/'
                "></w:pPr><w:r><w:t>Harbor</w:t></w:r></w:p><w:p><w:r><w:t>42</w:t"
                "></w:r></w:p></w:body></w:document>"
            )
        }
    )
    units = parser()(content, "a.docx", "", limits())
    assert units[-1].heading == "Harbor"


def test_slide_keeps_title_and_body_in_one_text_passage():
    from oam.config import load_config
    from oam.contracts.resources import ResourceMediaType
    from oam.resources.file_passages import file_passages
    from oam.resources.originals import OriginalDescriptor

    files = {
        "ppt/presentation.xml": (
            '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presen'
            'tationml/2006/main" xmlns:r="http://schemas.openxmlformats.org/of'
            'ficeDocument/2006/relationships"><p:sldIdLst><p:sldId r:id="one"/'
            "></p:sldIdLst></p:presentation>"
        ),
        "ppt/_rels/presentation.xml.rels": (
            '<Relationships><Relationship Id="one" Target="slides/s.xml"/></Relationships>'
        ),
        "ppt/slides/s.xml": (
            '<slide xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/'
            'main"><a:p><a:r><a:t>Part one</a:t></a:r></a:p>'
            "<a:p><a:r><a:t>Where is </a:t></a:r><a:r><a:t>the harbor?</a:t></a:r></a:p>"
            "<a:p/>"
            "<a:p><a:r><a:t>It is north of the city.</a:t></a:r></a:p></slide>"
        ),
    }
    filename = "a.pptx"
    original = OriginalDescriptor.from_bytes(ResourceMediaType.PPTX, package(files))
    config = load_config("configs/defaults.yaml").config
    options = {"counter": None, "fits": None, "include_images": True}
    blocks, spans, _, _ = file_passages(original, filename, config, {}, **options)
    text = "Part one\nWhere is the harbor?\nIt is north of the city."
    assert [(block.locator, block.text) for block in blocks] == [("slide:1:span:0", text)]
    assert spans["slide:1:span:0"] == {
        "slide": 1,
        "filename": filename,
        "start": 0,
        "end": len(text),
    }

    legacy = "slide:1:block:2:span:0"
    for saved, annotated in (({legacy: "Where is the harbor?"}, ()), ({}, (legacy,))):
        blocks, _, _, _ = file_passages(
            original, filename, config, saved, annotated_locators=annotated, **options
        )
        assert {block.locator: block.text for block in blocks}[legacy] == "Where is the harbor?"


def test_excel_display_formats_preserve_percent_currency_and_date():
    from oam.resources.structured_files import _display_number

    assert _display_number("0.5", "0%", False) == "50%"
    assert _display_number("1234.5", "$#,##0.00", False) == "$1,234.50"
    assert _display_number("46000", "yyyy-mm-dd", False) == "2025-12-09"


def test_odg_embedded_image_has_page_locator():
    from PIL import Image

    output = BytesIO()
    Image.new("RGB", (2, 2)).save(output, format="PNG")
    content = package(
        {
            "content.xml": (
                '<root xmlns:d="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"'
                ' xmlns:x="http://www.w3.org/1999/xlink"><d:page><d:image x:href="'
                'Pictures/a.png"/></d:page></root>'
            ),
            "Pictures/a.png": output.getvalue(),
        }
    )
    images = [u for u in parser()(content, "a.odg", "", limits()) if u.png]
    assert len(images) == 1 and images[0].location["page"] == 1


def test_xlsx_style_reaches_search_text_and_retains_raw_value():
    files = {
        "xl/workbook.xml": (
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/'
            '2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocum'
            'ent/2006/relationships"><sheets><sheet name="Rates" sheetId="1" r'
            ':id="one"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            '<Relationships><Relationship Id="one" Target="worksheets/s.xml"/></Relationships>'
        ),
        "xl/styles.xml": (
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetm'
            'l/2006/main"><cellXfs><xf numFmtId="0"/><xf numFmtId="9"/></cellX'
            "fs></styleSheet>"
        ),
        "xl/worksheets/s.xml": (
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml'
            '/2006/main"><sheetData><row r="9"><c r="D9" s="1"><v>0.5</v></c><'
            "/row></sheetData></worksheet>"
        ),
    }
    units = parser()(package(files), "a.xlsx", "", limits())
    assert "50%" in units[0].text
    assert units[0].location["cell_values"][0]["raw_value"] == "0.5"


def test_single_row_csv_and_unknown_suffix_mime():
    units = parser()(b"Only,42\n", "opaque.bin", "text/csv", limits())
    assert units and "42" in units[0].text and units[0].location["row"] == 1


def test_odg_separate_text_blocks_and_unrendered_shape_partial():
    content = package(
        {
            "content.xml": (
                '<root xmlns:d="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"'
                "><d:page><d:rect/><p>one</p><p>two</p></d:page></root>"
            ),
        }
    )
    units = parser()(content, "a.odg", "", limits())
    texts = [u for u in units if u.text]
    assert [u.text for u in texts] == ["one", "two"]
    assert len({u.locator for u in texts}) == 2
    assert any(u.partial for u in units)


def test_pure_unrendered_drawing_fails_distinctly():
    import pytest

    content = package(
        {
            "content.xml": (
                '<root xmlns:d="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"'
                "><d:page><d:rect/></d:page></root>"
            ),
        }
    )
    with pytest.raises(ValueError, match="no searchable"):
        parser()(content, "a.odg", "", limits())


def test_unsupported_embedded_figure_preserves_text_with_partial_marker():
    content = package(
        {
            "content.xml": (
                '<root xmlns:d="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"'
                ' xmlns:x="http://www.w3.org/1999/xlink"><d:page><p>usable</p><d:i'
                'mage x:href="Pictures/a.wmf"/></d:page></root>'
            ),
            "Pictures/a.wmf": b"unsupported",
        }
    )
    units = parser()(content, "a.odg", "", limits())
    assert any(u.text == "usable" for u in units)
    assert any(u.partial and u.location["omission"] == "unsupported_embedded_figure" for u in units)


def test_word_only_indexes_visible_text_and_preserves_breaks():
    contents = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Price</w:t><w:tab/></w:r>"
        "<w:del><w:r><w:delText>100</w:delText></w:r></w:del>"
        "<w:ins><w:r><w:t>200</w:t><w:br/><w:instrText>FIELD CODE</w:instrText>"
        "<w:t>USD</w:t></w:r></w:ins></w:p></w:body></w:document>"
    )
    blocks = parser()(package({"word/document.xml": contents}), "invoice.docx", "", limits())
    assert [(b.text, b.location) for b in blocks] == [("Price\t200\nUSD", {"block": 1})]
