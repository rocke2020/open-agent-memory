"""Bounded Office XML extraction without document execution or external resolution."""

import csv
import posixpath
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import BytesIO, StringIO
from pathlib import PurePosixPath
from zipfile import ZipFile

from defusedxml import ElementTree as ET
from PIL import Image, UnidentifiedImageError
from striprtf.striprtf import rtf_to_text

from oam.config import ResourceConfig
from oam.resources.structured_legacy import LEGACY_TYPES, parse_legacy, ppt_slide_count

STRUCTURED_TYPES = {
    **LEGACY_TYPES,
    ".xls": "application/vnd.ms-excel",
    ".epub": "application/epub+zip",
    ".csv": "text/csv",
    ".rtf": "application/rtf",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".odp": "application/vnd.oasis.opendocument.presentation",
    ".odg": "application/vnd.oasis.opendocument.graphics",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".pptm": "application/vnd.ms-powerpoint.presentation.macroEnabled.12",
    ".ppsx": "application/vnd.openxmlformats-officedocument.presentationml.slideshow",
    ".ppsm": "application/vnd.ms-powerpoint.slideshow.macroEnabled.12",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".docm": "application/vnd.ms-word.document.macroEnabled.12",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
}
OPENXML_PRESENTATIONS = frozenset({".pptx", ".pptm", ".ppsx", ".ppsm"})
PRESENTATION_TYPES = frozenset(
    STRUCTURED_TYPES[suffix] for suffix in (".ppt", ".odp", *OPENXML_PRESENTATIONS)
)
_ODF_DRAW = "{urn:oasis:names:tc:opendocument:xmlns:drawing:1.0}"
_ODF_OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
_OPENXML_PRESENTATION = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_STRICT_PRESENTATION = "{http://purl.oclc.org/ooxml/presentationml/main}"


@contextmanager
def _bounded_archive(content: bytes, limits: ResourceConfig):
    with ZipFile(BytesIO(content)) as archive:
        if sum(info.file_size for info in archive.infolist()) > limits.max_bytes:
            raise ValueError("expanded structured file exceeds byte limit")
        yield archive


def _xml_part(archive: ZipFile, name: str):
    data = archive.read(name)
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise ValueError("XML declarations are not supported")
    return ET.fromstring(data, forbid_dtd=True)


def presentation_page_count(content: bytes, media_type: str, limits: ResourceConfig) -> int:
    if media_type == STRUCTURED_TYPES[".ppt"]:
        return ppt_slide_count(content, limits)
    with _bounded_archive(content, limits) as archive:
        if media_type == STRUCTURED_TYPES[".odp"]:
            document = _xml_part(archive, "content.xml")
            presentation = document.find(f"{_ODF_OFFICE}body/{_ODF_OFFICE}presentation")
            if presentation is None:
                raise ValueError("missing OpenDocument presentation body")
            return len(presentation.findall(_ODF_DRAW + "page"))
        presentation = _xml_part(archive, "ppt/presentation.xml")
        for namespace in (_OPENXML_PRESENTATION, _STRICT_PRESENTATION):
            if presentation.tag == namespace + "presentation":
                return len(presentation.findall(f"{namespace}sldIdLst/{namespace}sldId"))
        raise ValueError("missing PowerPoint presentation root")


@dataclass(frozen=True)
class StructuredUnit:
    text: str
    locator: str
    location: dict
    png: bytes | None = None
    heading: str | None = None
    partial: bool = False


def _display_number(value: str, number_format: str, date1904: bool) -> str:
    try:
        number = float(value)
    except ValueError:
        return value
    fmt = number_format.split(";")[0]
    dates = {
        "yyyy-mm-dd": "%Y-%m-%d",
        "mm-dd-yy": "%m-%d-%y",
        "m/d/yy": "%m/%d/%y",
        "d-mmm-yy": "%d-%b-%y",
    }
    if fmt.lower() in dates:
        epoch = datetime(1904, 1, 1) if date1904 else datetime(1899, 12, 30)
        return (epoch + timedelta(days=number)).strftime(dates[fmt.lower()])
    if re.fullmatch(r"[$€£¥]?[#0,]+(?:\.[0#]+)?%?", fmt):
        decimals = len(fmt.split(".")[1].rstrip("%")) if "." in fmt else 0
        percent = fmt.endswith("%")
        symbol = fmt[0] if fmt[0] in "$€£¥" else ""
        numeric = format(
            number * (100 if percent else 1), f"{',' if ',' in fmt else ''}.{decimals}f"
        )
        return symbol + numeric + ("%" if percent else "")
    return value


def parse_structured(
    content: bytes, filename: str, media_type: str, limits: ResourceConfig
) -> list[StructuredUnit]:
    suffix = PurePosixPath(filename.lower()).suffix
    if suffix not in STRUCTURED_TYPES:
        suffix = next(
            (
                key
                for key, value in STRUCTURED_TYPES.items()
                if value.lower() == media_type.split(";", 1)[0].lower()
            ),
            suffix,
        )
    if suffix not in STRUCTURED_TYPES:
        raise ValueError("unsupported structured file format")
    canonical_media = media_type.split(";", 1)[0].lower()
    mime_suffix = next(
        (key for key, value in STRUCTURED_TYPES.items() if value.lower() == canonical_media), None
    )
    families = {
        ".docm": ".docx",
        ".xlsm": ".xlsx",
        ".pptm": ".pptx",
        ".ppsx": ".pptx",
        ".ppsm": ".pptx",
    }
    if mime_suffix and families.get(mime_suffix, mime_suffix) != families.get(suffix, suffix):
        raise ValueError("structured media type conflicts with filename format")
    if len(content) > limits.max_bytes:
        raise ValueError("structured file exceeds byte limit")
    if suffix in LEGACY_TYPES:
        return parse_legacy(content, filename, limits)
    if suffix == ".xls":
        from python_calamine import CalamineWorkbook

        def column_name(index):
            result = ""
            while index:
                index, remainder = divmod(index - 1, 26)
                result = chr(65 + remainder) + result
            return result

        units = []
        with CalamineWorkbook.from_filelike(BytesIO(content)) as workbook:
            for sheet_name in workbook.sheet_names:
                sheet = workbook.get_sheet_by_name(sheet_name)
                if sheet.start is None:
                    continue
                first_row, first_column = sheet.start
                header = None
                for offset, row in enumerate(sheet.to_python()):
                    number = first_row + offset + 1
                    cells = [
                        (column_name(first_column + c + 1) + str(number), str(value))
                        for c, value in enumerate(row)
                        if value != ""
                    ]
                    if not cells:
                        continue
                    text = " | ".join(f"{cell}: {value}" for cell, value in cells)
                    if header is None:
                        header = text
                    else:
                        text = header + "\n" + text
                    span = cells[0][0] + ":" + cells[-1][0]
                    units.append(
                        StructuredUnit(
                            text,
                            f"sheet:{sheet_name}!{span}",
                            {"sheet": sheet_name, "row": number, "cells": span},
                        )
                    )
        return units
    if suffix == ".rtf":
        text = rtf_to_text(content.decode("latin1")).strip()
        return [StructuredUnit(text, "block:1", {"block": 1})] if text else []
    if suffix == ".csv":
        rows = list(csv.reader(StringIO(content.decode("utf-8-sig"))))
        csv_header = rows[0] if rows else []
        return [
            StructuredUnit(
                " | ".join(
                    f"{csv_header[i] if i < len(csv_header) else i + 1}: {v}"
                    for i, v in enumerate(row)
                ),
                f"row:{n}",
                {"row": n, "columns": f"1:{len(row)}"},
            )
            for n, row in enumerate(
                (rows[1:] if len(rows) > 1 else rows), (2 if len(rows) > 1 else 1)
            )
            if any(row)
        ]
    with _bounded_archive(content, limits) as archive:

        def xml(name):
            return _xml_part(archive, name)

        units = []
        total_pixels = 0

        def finish():
            if not any(u.text.strip() or u.png for u in units):
                raise ValueError("structured original has no searchable text or renderable figures")
            return units

        def omitted(location, reason):
            units.append(
                StructuredUnit(
                    "", "omitted:" + str(len(units)), dict(location, omission=reason), partial=True
                )
            )

        def images(root, path, location):
            nonlocal total_pixels
            directory, leaf = posixpath.split(path)
            relpath = directory + "/_rels/" + leaf + ".rels"
            relationships = (
                {r.get("Id"): r for r in xml(relpath)} if relpath in archive.namelist() else {}
            )
            count = 0
            for element in root.iter():
                local_tag = element.tag.rsplit("}", 1)[-1]
                if local_tag in {"object", "object-ole", "chart"} or (
                    suffix not in {".odg", ".odp"}
                    and element.tag.startswith(
                        "{urn:oasis:names:tc:opendocument:xmlns:drawing:1.0}"
                    )
                    and local_tag in {"rect", "ellipse", "path", "custom-shape", "line"}
                ):
                    omitted(location, "unrendered_drawing")
                if element.tag.rsplit("}", 1)[-1] not in {"blip", "image", "img"}:
                    continue
                ref = element.get(
                    "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"
                )
                href = element.get("{http://www.w3.org/1999/xlink}href")
                if element.tag.rsplit("}", 1)[-1] == "img":
                    href = element.get("src")
                if ref:
                    relationship = relationships.get(ref)
                    if relationship is None or relationship.get("TargetMode") == "External":
                        omitted(location, "external_or_missing_image")
                        continue
                    href = relationship.get("Target")
                if not href or ":" in href or href.startswith("//"):
                    omitted(location, "unsupported_image_reference")
                    continue
                target = posixpath.normpath(posixpath.join(directory, href))
                if target.startswith("../") or target.startswith("/"):
                    raise ValueError("invalid image target")
                count += 1
                if sum(u.png is not None for u in units) >= limits.max_images:
                    raise ValueError("structured image count exceeds limit")
                try:
                    image_source = Image.open(BytesIO(archive.read(target)))
                except (UnidentifiedImageError, OSError, KeyError):
                    omitted(dict(location, image=count), "unsupported_embedded_figure")
                    continue
                if image_source.format in {"WMF", "EMF"}:
                    image_source.close()
                    omitted(dict(location, image=count), "unsupported_embedded_figure")
                    continue
                with image_source as source:
                    pixels = source.width * source.height
                    if pixels > limits.max_input_pixels_per_image:
                        raise ValueError("structured image input pixels exceed limit")
                    source.seek(0)
                    rendered = source.convert("RGB")
                    if pixels > limits.max_pixels_per_image:
                        ratio = (limits.max_pixels_per_image / pixels) ** 0.5
                        rendered = rendered.resize(
                            (max(1, int(source.width * ratio)), max(1, int(source.height * ratio)))
                        )
                    total_pixels += rendered.width * rendered.height
                    if total_pixels > limits.max_total_pixels:
                        raise ValueError("structured image total pixels exceed limit")
                    output = BytesIO()
                    rendered.save(output, format="PNG")
                    if output.tell() > limits.max_bytes:
                        raise ValueError("structured image bytes exceed limit")
                loc = dict(location, image=count)
                locator = ":".join(f"{k}:{v}" for k, v in loc.items())
                units.append(StructuredUnit("", locator, loc, png=output.getvalue()))

        if suffix == ".epub":
            container = xml("META-INF/container.xml")
            opf = next(
                e.get("full-path")
                for e in container.iter()
                if e.tag.rsplit("}", 1)[-1] == "rootfile"
            )
            book = xml(opf)
            manifest = {
                e.get("id"): e.get("href")
                for e in book.iter()
                if e.tag.rsplit("}", 1)[-1] == "item"
            }
            spine = [e.get("idref") for e in book.iter() if e.tag.rsplit("}", 1)[-1] == "itemref"]
            for chapter, ref in enumerate(spine, 1):
                path = posixpath.normpath(posixpath.join(posixpath.dirname(opf), manifest[ref]))
                if path.startswith("../") or path.startswith("/"):
                    raise ValueError("invalid EPUB path")
                heading = None
                block = 0
                chapter_root = xml(path)
                images(chapter_root, path, {"chapter": chapter})
                for element in chapter_root.iter():
                    tag = element.tag.rsplit("}", 1)[-1]
                    if tag in {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "pre", "td"}:
                        block += 1
                        text = "".join(element.itertext()).strip()
                        if tag.startswith("h"):
                            heading = text
                        if text:
                            units.append(
                                StructuredUnit(
                                    text,
                                    f"chapter:{chapter}:block:{block}",
                                    {"chapter": chapter, "block": block, "path": path},
                                    heading=heading,
                                )
                            )
            return finish()
        if suffix in {".odt", ".ods", ".odp", ".odg"}:
            root = xml("content.xml")
            draw = _ODF_DRAW
            if suffix in {".odp", ".odg"}:
                key = "slide" if suffix == ".odp" else "page"
                for n, page in enumerate(root.iter(draw + "page"), 1):
                    images(page, "content.xml", {key: n})
                    for block, element in enumerate(page.iter(), 1):
                        tag = element.tag.rsplit("}", 1)[-1]
                        if tag in {"p", "h"}:
                            text = "".join(element.itertext()).strip()
                            if text:
                                units.append(
                                    StructuredUnit(
                                        text, f"{key}:{n}:block:{block}", {key: n, "block": block}
                                    )
                                )
                        elif element.tag.startswith(draw) and tag in {
                            "rect",
                            "ellipse",
                            "path",
                            "line",
                            "custom-shape",
                            "polygon",
                            "polyline",
                            "connector",
                        }:
                            omitted({key: n, "block": block}, "unrendered_drawing")
            elif suffix == ".odt":
                images(root, "content.xml", {"document": 1})
                ns = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
                heading = None
                for n, element in enumerate(root.iter(), 1):
                    if element.tag in {ns + "h", ns + "p"}:
                        text = "".join(element.itertext()).strip()
                        if element.tag == ns + "h":
                            heading = text
                        if text:
                            units.append(
                                StructuredUnit(text, f"block:{n}", {"block": n}, heading=heading)
                            )
            else:
                images(root, "content.xml", {"document": 1})
                table = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
                for sheet in root.iter(table + "table"):
                    name = sheet.get(table + "name", "Sheet")
                    n = 1
                    for row in sheet.iter(table + "table-row"):
                        repeats = int(row.get(table + "number-rows-repeated", "1"))
                        if repeats < 1:
                            raise ValueError("invalid ODS row repeat")
                        values = []
                        column = 1
                        for cell in row:
                            repeat = int(cell.get(table + "number-columns-repeated", "1"))
                            if repeat < 1:
                                raise ValueError("invalid ODS cell repeat")
                            value = "".join(cell.itertext()).strip()
                            formula = cell.get(table + "formula")
                            if formula:
                                value += f" [formula: {formula}]"
                            if value:
                                values.append(f"columns {column}:{column + repeat - 1}: {value}")
                            column += repeat
                        text = " | ".join(values)
                        if text:
                            units.append(
                                StructuredUnit(
                                    text,
                                    f"sheet:{name}:rows:{n}:{n + repeats - 1}",
                                    {"sheet": name, "row": n, "row_end": n + repeats - 1},
                                )
                            )
                        n += repeats
            return finish()
        if suffix in {".docx", ".docm"}:
            word = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            root = xml("word/document.xml")
            for parent in root.iter():
                for child in list(parent):
                    if child.tag in {word + "del", word + "moveFrom"}:
                        parent.remove(child)
            images(root, "word/document.xml", {"document": 1})
            heading = None
            separators = {word + "tab": "\t", word + "br": "\n", word + "cr": "\n"}
            for block, paragraph in enumerate(root.iter(word + "p"), 1):
                text = "".join(
                    (node.text or "") if node.tag == word + "t" else separators.get(node.tag, "")
                    for node in paragraph.iter()
                ).strip()
                style = paragraph.find("{*}pPr/{*}pStyle")
                if style is not None:
                    style_name = next(iter(style.attrib.values()), "")
                    if style_name.lower().startswith("heading"):
                        heading = text
                if text:
                    units.append(
                        StructuredUnit(text, f"block:{block}", {"block": block}, heading=heading)
                    )
            return finish()
        if suffix in OPENXML_PRESENTATIONS:
            rels = {
                r.attrib["Id"]: r.attrib["Target"] for r in xml("ppt/_rels/presentation.xml.rels")
            }
            slides = xml("ppt/presentation.xml").findall(f".//{_OPENXML_PRESENTATION}sldId")
            for number, slide in enumerate(slides, 1):
                target = rels[
                    slide.attrib[
                        "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
                    ]
                ]
                path = target.lstrip("/") if target.startswith("/") else "ppt/" + target
                if ".." in PurePosixPath(path).parts:
                    raise ValueError("invalid slide target")
                root = xml(path)
                images(root, path, {"slide": number})
                paragraphs = list(
                    root.iter("{http://schemas.openxmlformats.org/drawingml/2006/main}p")
                )
                elements = paragraphs or [e for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "t"]
                for block, element in enumerate(elements, 1):
                    paragraph_text = "".join(
                        ("\n" if e.tag.rsplit("}", 1)[-1] == "br" else (e.text or ""))
                        for e in element.iter()
                        if e.tag.rsplit("}", 1)[-1] in {"t", "br"}
                    ).strip()
                    if paragraph_text:
                        units.append(
                            StructuredUnit(
                                paragraph_text,
                                f"slide:{number}:block:{block}",
                                {"slide": number, "block": block},
                            )
                        )
            return finish()
        sheet_ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        rels = {r.attrib["Id"]: r.attrib["Target"] for r in xml("xl/_rels/workbook.xml.rels")}
        formats = {
            0: "General",
            1: "0",
            2: "0.00",
            3: "#,##0",
            4: "#,##0.00",
            9: "0%",
            10: "0.00%",
            14: "mm-dd-yy",
        }
        styles = [0]
        if "xl/styles.xml" in archive.namelist():
            style_root = xml("xl/styles.xml")
            formats.update(
                {
                    int(e.get("numFmtId")): e.get("formatCode")
                    for e in style_root.findall("s:numFmts/s:numFmt", sheet_ns)
                }
            )
            styles = [
                int(e.get("numFmtId", "0")) for e in style_root.findall("s:cellXfs/s:xf", sheet_ns)
            ]
        workbook_root = xml("xl/workbook.xml")
        properties = workbook_root.find("s:workbookPr", sheet_ns)
        date1904 = properties is not None and properties.get("date1904") in {"1", "true"}
        strings = []
        if "xl/sharedStrings.xml" in archive.namelist():
            strings = ["".join(x.itertext()) for x in xml("xl/sharedStrings.xml")]
        for sheet in xml("xl/workbook.xml").findall("s:sheets/s:sheet", sheet_ns):
            name = sheet.attrib["name"]
            target = rels[
                sheet.attrib[
                    "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
                ]
            ]
            path = target.lstrip("/") if target.startswith("/") else "xl/" + target
            if ".." in PurePosixPath(path).parts:
                raise ValueError("invalid worksheet target")
            for cell in xml(path).findall(".//s:c", sheet_ns):
                coordinate = cell.attrib.get("r")
                if not coordinate:
                    raise ValueError("missing cell coordinate")
                value = cell.findtext("s:v", "", sheet_ns)
                if cell.attrib.get("t") == "s":
                    value = strings[int(value)]
                elif cell.attrib.get("t") == "inlineStr":
                    value = "".join(cell.find("s:is", sheet_ns).itertext())
                formula = cell.findtext("s:f", "", sheet_ns)
                number_format = formats.get(styles[int(cell.get("s", "0"))], "General")
                display = (
                    _display_number(value, number_format, date1904)
                    if cell.get("t") in {None, "n"}
                    else value
                )
                text = display + (f" [formula: {formula}]" if formula else "")
                if text:
                    units.append(
                        StructuredUnit(
                            text,
                            f"sheet:{name}!{coordinate}",
                            {
                                "sheet": name,
                                "cells": coordinate,
                                "raw_value": value,
                                "display_value": display,
                                "number_format": number_format,
                                "formula": formula,
                                "formula_cached": bool(value) if formula else None,
                            },
                        )
                    )
        if any(
            name.startswith("xl/drawings/") and name.endswith(".xml") for name in archive.namelist()
        ):
            omitted({"document": 1}, "unrendered_spreadsheet_drawing")
        grouped = [u for u in units if u.partial]

        by_row: dict[tuple[str, str], list[StructuredUnit]] = {}
        for unit in units:
            if unit.partial:
                continue
            cell = unit.location["cells"]
            row_number = "".join(c for c in cell if c.isdigit())
            by_row.setdefault((unit.location["sheet"], row_number), []).append(unit)
        headers = {}
        for (sheet_title, row_number), row_cells in by_row.items():
            row_text = " | ".join(f"{u.location['cells']}: {u.text}" for u in row_cells)
            if sheet_title not in headers:
                headers[sheet_title] = row_text
            elif headers[sheet_title]:
                row_text = headers[sheet_title] + "\n" + row_text
            span = row_cells[0].location["cells"] + ":" + row_cells[-1].location["cells"]
            grouped.append(
                StructuredUnit(
                    row_text,
                    f"sheet:{sheet_title}!{span}",
                    {
                        "sheet": sheet_title,
                        "row": int(row_number),
                        "cells": span,
                        "cell_values": [u.location for u in row_cells],
                    },
                )
            )
        if not any(u.text.strip() or u.png for u in grouped):
            raise ValueError("structured original has no searchable text or renderable figures")
        return grouped
