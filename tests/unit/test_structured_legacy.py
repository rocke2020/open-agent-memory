"""Apache POI public test-data fixtures, Apache-2.0; compressed to keep tests self-contained."""

# Fixtures: https://github.com/apache/poi/blob/trunk/test-data/document/47304.doc
# and https://github.com/apache/poi/blob/trunk/test-data/spreadsheet/51519.xlsb
# Copyright Apache Software Foundation; licensed under Apache License 2.0.
from pathlib import Path

from oam.config import load_config
from oam.resources.structured_legacy import parse_legacy


def limits():
    return load_config(Path("configs/oam.yaml")).config.resource


def test_real_doc_fixture_extracts_original_block():
    units = parse_legacy(
        Path("tests/fixtures/legacy/47304.doc").read_bytes(), "fixture.doc", limits()
    )
    assert "test" in units[0].text
    assert units[0].location["block"] == 1


def test_real_xlsb_fixture_preserves_sheet_cells_and_japanese_text():
    units = parse_legacy(
        Path("tests/fixtures/legacy/51519.xlsb").read_bytes(), "fixture.xlsb", limits()
    )
    unit = next(unit for unit in units if "豊田" in unit.text)
    assert unit.location["sheet"] == "Sheet1"
    assert unit.location["range"] == "A2:D2"
    assert "Name" in unit.text


def test_real_legacy_ppt_uses_persisted_physical_order():
    units = parse_legacy(
        Path("tests/fixtures/legacy/incorrect_slide_order.ppt").read_bytes(), "deck.ppt", limits()
    )
    titles = [
        (unit.location["slide"], unit.text) for unit in units if unit.text.startswith("Slide ")
    ]
    assert titles == [(1, "Slide 1"), (2, "Slide 2"), (3, "Slide 3")]


def test_real_ppt_figures_resolve_to_physical_slides():
    units = parse_legacy(
        Path("tests/fixtures/legacy/pictures.ppt").read_bytes(), "deck.pps", limits()
    )
    figures = [unit for unit in units if unit.png]
    assert len(figures) == 2
    # Apache POI TestPictures.testReadPictures independently specifies JPEG slide 1 / PNG slide 2.
    assert [unit.location["slide"] for unit in figures] == [1, 2]
    assert figures[0].png != figures[1].png


def test_basic_ppt_block_coordinates_survive_title_and_body():
    units = parse_legacy(
        Path("tests/fixtures/legacy/basic_test_ppt_file.ppt").read_bytes(), "deck.pot", limits()
    )
    assert next(unit for unit in units if unit.text == "This is on page 1").location["slide"] == 1
    assert (
        next(unit for unit in units if unit.text == "This is the title on page 2").location["slide"]
        == 2
    )
