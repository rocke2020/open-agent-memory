"""Recover searchable layout from the PDF's own glyphs and ruling lines."""

from __future__ import annotations

import ctypes
import math
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from statistics import median
from unicodedata import bidirectional, category

from pypdfium2 import raw  # type: ignore[import-untyped]

from oam.resources.pdf_markdown_format import literal_markdown, markdown_table
from oam.resources.types import PdfEquation, PdfLayoutBlock, PdfRegion, PdfVectorFigure

_NOTE = re.compile(r"^(\d{1,2})\.\s+")
_ENUMERATED_PROSE_LEAD = re.compile(r"^(\([A-Za-z0-9]{1,4}\))\s+\S")
_VALUE = re.compile(r"[\s$€£+−–—().,%0-9-]*\d[\s$€£+−–—().,%0-9⁰¹²³⁴⁵⁶⁷⁸⁹-]*$")
_YEAR = re.compile(r"(?:19|20)\d{2}")
_GROUP_DATE = re.compile(r"[A-Za-z]{3,12}\.? \d{1,2},? (?:19|20)\d{2}")
_MISSING_CELL = frozenset(("-", "–", "—"))
_CURRENCY = frozenset(("$", "€", "£"))
_SUPERSCRIPTS = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
_MAX_PAGE_CHARACTERS = 16_000
_MAX_PAGE_RULES = 800
_PROSE_RUN_GAP_POINTS = 6
_PROSE_RUN_GLYPH_JUMP = 20
_LIST_ITEM = re.compile(r"^(?:[•◦▪]|([-*+] |\d+[.)] ))\s*(\S.*)$")
_FIGURE_CAPTION = re.compile(r"^(?:Figure|Fig\.)\s+\d+[a-z]?(?:[:：]|\.\s)\s*\S", re.I)
_LAYOUT_CAPTION = re.compile(r"^(?:Table|Algorithm)\s+\d+[a-z]?[:：]\s*\S", re.I)
_FIGURE_LABEL_PADDING = 24
_FIGURE_CAPTION_GAP = 64
_FIGURE_PATH_GAP = 32
_SHORT_SECTION_LABEL = re.compile(r"[A-Z]\d{1,2}")


@dataclass(frozen=True, slots=True)
class _Glyph:
    index: int
    char: str
    box: PdfRegion
    baseline: float
    font_size: float
    preceded_space: bool

    @property
    def x(self) -> float:
        return (self.box[0] + self.box[2]) / 2


@dataclass(frozen=True, slots=True)
class _ReadingTable:
    body: str
    glyph_indices: frozenset[int]

    @property
    def start(self) -> int:
        return min(self.glyph_indices)


def _bounds(glyphs: list[_Glyph]) -> PdfRegion:
    return (
        round(min(g.box[0] for g in glyphs), 2),
        round(min(g.box[1] for g in glyphs), 2),
        round(max(g.box[2] for g in glyphs), 2),
        round(max(g.box[3] for g in glyphs), 2),
    )


def _glyphs(textpage) -> list[_Glyph]:
    count = textpage.count_chars()
    if count > _MAX_PAGE_CHARACTERS:
        return []
    glyphs = []
    x, y = ctypes.c_double(), ctypes.c_double()
    preceded_space = False
    for index in range(count):
        value = raw.FPDFText_GetUnicode(textpage, index)
        char = chr(value) if 0 < value <= 0x10FFFF else ""
        if not char or not char.isprintable() or char.isspace():
            preceded_space = char in (" ", "\xa0")
            continue
        if not raw.FPDFText_GetCharOrigin(textpage, index, ctypes.byref(x), ctypes.byref(y)):
            continue
        box = textpage.get_charbox(index)
        if box[0] < box[2] and box[1] < box[3]:
            glyphs.append(
                _Glyph(
                    index,
                    char,
                    box,
                    y.value,
                    raw.FPDFText_GetFontSize(textpage, index),
                    preceded_space,
                )
            )
        preceded_space = False
    return glyphs


def _lines(
    glyphs: list[_Glyph], *, gap: float | None = None, split_prose_runs: bool = False
) -> list[list[_Glyph]]:
    rows: list[list[_Glyph]] = []
    for glyph in sorted(glyphs, key=lambda g: -g.baseline):
        if not rows or rows[-1][0].baseline - glyph.baseline > 1.4:
            rows.append([])
        rows[-1].append(glyph)
    lines = []
    for row in rows:
        line: list[_Glyph] = []
        for glyph in sorted(row, key=lambda g: g.box[0]):
            if line:
                previous = line[-1]
                spacing = glyph.box[0] - previous.box[2]
                # Two distant native text runs may line up across a narrow column gutter.
                separate_runs = (
                    split_prose_runs
                    and spacing >= _PROSE_RUN_GAP_POINTS
                    and abs(glyph.index - previous.index) > _PROSE_RUN_GLYPH_JUMP
                )
                if separate_runs or (gap is not None and spacing > gap):
                    lines.append(line)
                    line = []
            line.append(glyph)
        lines.append(line)
    return lines


def _text(line: list[_Glyph]) -> str:
    parts = [line[0].char]
    height = median(g.box[3] - g.box[1] for g in line)
    for previous, glyph in zip(line, line[1:], strict=False):
        gap = glyph.box[0] - previous.box[2]
        if gap > max(4, 0.6 * height) or (
            glyph.index != previous.index + 1 and (glyph.preceded_space or gap > 2)
        ):
            parts.append(" ")
        parts.append(glyph.char)
    return "".join(parts)


def _join(glyphs: list[_Glyph]) -> str:
    return " ".join(map(_text, _lines(glyphs))).replace(" %", "%")


def _in_box(glyphs: list[_Glyph], box: PdfRegion) -> list[_Glyph]:
    left, bottom, right, top = box
    return [g for g in glyphs if left <= g.x < right and bottom <= g.baseline < top]


def has_figure_caption(text: str) -> bool:
    return any(_FIGURE_CAPTION.match(line.lstrip()) for line in text.splitlines())


def captioned_vector_figure(page, page_box: PdfRegion) -> PdfRegion | None:
    """Find one crop above an unambiguous numbered caption on an upright vector page."""
    textpage = page.get_textpage()
    try:
        lines = _lines(_glyphs(textpage), gap=16, split_prose_runs=True)
    finally:
        textpage.close()
    captions = [_bounds(line) for line in lines if _FIGURE_CAPTION.match(_text(line))]
    if len(captions) != 1:
        return None
    caption_left, _, caption_right, caption_top = captions[0]
    page_left, _, page_right, page_top = page_box
    midpoint = (page_left + page_right) / 2
    lane_left = midpoint if caption_left >= midpoint else page_left
    lane_right = midpoint if caption_right <= midpoint else page_right

    paths = []
    for index, path in enumerate(page.get_objects(filter=(raw.FPDF_PAGEOBJ_PATH,), max_depth=1)):
        if index >= _MAX_PAGE_RULES:
            return None
        left, bottom, right, top = path.get_bounds()
        if (
            all(map(math.isfinite, (left, bottom, right, top)))
            and lane_left <= left < right <= lane_right
            and caption_top <= bottom < top <= page_top
            and right - left >= 4
            and top - bottom >= 4
        ):
            paths.append((left, bottom, right, top))
    if not paths:
        return None
    paths.sort(key=lambda box: box[1])
    if paths[0][1] - caption_top > _FIGURE_CAPTION_GAP:
        return None
    band = [paths[0]]
    band_top = paths[0][3]
    for path in paths[1:]:
        if path[1] > band_top + _FIGURE_PATH_GAP:
            break
        band.append(path)
        band_top = max(band_top, path[3])
    if len(band) < 3:
        return None

    left = max(lane_left, min(caption_left, min(box[0] for box in band) - _FIGURE_LABEL_PADDING))
    right = min(lane_right, max(caption_right, max(box[2] for box in band) + _FIGURE_LABEL_PADDING))
    top = min(page_top, band_top + _FIGURE_LABEL_PADDING)
    for line in lines:
        line_left, line_bottom, line_right, line_top = _bounds(line)
        if line_right - line_left < (right - left) * 0.6 or not left <= line_left < right:
            continue
        if caption_top < line_bottom and line_top < band[0][1]:
            return None
        if band_top < line_bottom < top:
            top = line_bottom
    return left, caption_top + 2, right, top


def vector_figure_text(page, region: PdfRegion) -> PdfVectorFigure | None:
    """Separate complete native text lines within the same region used by the preview."""
    textpage = page.get_textpage()
    try:
        native = textpage.get_text_bounded(errors="replace")
        if not native or any(bidirectional(char) in {"R", "AL"} for char in native):
            return None
        glyphs = _glyphs(textpage)
        if not glyphs:
            return None
        # Bounded extraction can omit characters with no visible bounds. Only use raw
        # coordinates when the character stream and the native reading string align.
        if len(native) != textpage.count_chars() or any(
            ord(char) != raw.FPDFText_GetUnicode(textpage, index)
            for index, char in enumerate(native)
        ):
            return None
    finally:
        textpage.close()

    left, bottom, right, top = region
    inside = {
        glyph.index
        for glyph in glyphs
        if left <= glyph.box[0] < glyph.box[2] <= right
        and bottom <= glyph.box[1] < glyph.box[3] <= top
    }
    body, labels = [], []
    offset = 0
    for line in native.splitlines(keepends=True):
        visible = {
            offset + index
            for index, char in enumerate(line)
            if char.isprintable() and not char.isspace()
        }
        if visible and visible <= inside:
            labels.append("".join(char for char in line if category(char) != "Cc").strip())
        else:
            body.append((line, visible))
        offset += len(line)
    if not labels:
        return None

    lines = _lines(glyphs, gap=16, split_prose_runs=True)
    caption_lines: list[list[_Glyph]] = []
    for line in lines:
        x, _, end, y = _bounds(line)
        if not caption_lines:
            if bottom - 3 <= y < bottom and _FIGURE_CAPTION.match(_text(line)):
                caption_lines.append(line)
            continue
        previous = caption_lines[-1]
        step = previous[0].baseline - line[0].baseline
        if (
            0 < step <= previous[0].font_size * 1.5
            and abs(x - caption_lines[0][0].box[0]) <= 2
            and end <= right
            and abs(line[0].font_size - previous[0].font_size) < 0.5
            and min(g.index for g in line) > max(g.index for g in previous)
        ):
            caption_lines.append(line)
    if not caption_lines:
        return None
    remaining = _clean_native_lines("".join(line for line, _ in body))
    if not remaining:
        return None
    caption = " ".join(_text(line) for line in caption_lines)
    caption_glyphs = {glyph.index for line in caption_lines for glyph in line}
    prose = None
    if not any(visible & caption_glyphs and not visible <= caption_glyphs for _, visible in body):
        prose = _clean_native_lines(
            "".join(line for line, visible in body if not visible or not visible <= caption_glyphs)
        )
    return PdfVectorFigure(remaining, caption, ", ".join(dict.fromkeys(labels)), region, prose)


def _clean_native_lines(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(char for char in normalized if char in "\n\t" or category(char) != "Cc").strip()


def displayed_equation(page) -> PdfEquation | None:
    """Recognize one isolated, centered display with aligned stacked fractions."""
    if page.get_rotation():
        return None
    horizontal, _ = _rulings(page)
    candidates = [
        (y, sorted(rules))
        for y, rules in _horizontal_rows(horizontal).items()
        if 2 <= len(rules) <= 8 and all(6 <= end - start <= 44 for start, end in rules)
    ]
    if not candidates:
        return None
    textpage = page.get_textpage()
    try:
        glyphs = _glyphs(textpage)
        if not glyphs:
            return None
        body_size = median(glyph.font_size for glyph in glyphs)
        bbox = page.get_bbox()
        equations = [
            result
            for y, rules in candidates
            if (result := _equation_display(glyphs, y, rules, body_size, bbox)) is not None
        ]
        return _equation_text(textpage, *equations[0]) if len(equations) == 1 else None
    finally:
        textpage.close()


def _equation_display(glyphs, y, rules, body_size, bbox):
    page_left, page_bottom, page_right, page_top = bbox
    left, right = rules[0][0], rules[-1][1]
    # A local crop must leave the adjacent prose and column margins outside the band.
    band = [glyph for glyph in glyphs if abs(glyph.baseline - y) <= 1.7 * body_size]
    near = [glyph for glyph in band if left - body_size <= glyph.x <= right + body_size]
    if not near or not any(glyph.char in "=≈≠≤≥" for glyph in near):
        return None
    if any(
        abs(row[0].baseline - y) > body_size
        and any(
            (len(word) >= 3 and word.isalpha()) or _SHORT_SECTION_LABEL.fullmatch(word)
            for word in _text(row).split()
        )
        for row in _lines(near)
    ):
        return None
    for start, end in rules:
        over_rule = [glyph.baseline for glyph in near if start - 1 <= glyph.x <= end + 1]
        if not any(2 <= baseline - y <= body_size for baseline in over_rule) or not any(
            -1.5 * body_size <= baseline - y <= -2 for baseline in over_rule
        ):
            return None
    x0, y0, x1, y1 = _bounds(near)
    width = page_right - page_left
    if x1 - x0 > width * 0.55 or abs((x0 + x1 - page_left - page_right) / 2) > width * 0.15:
        return None
    padded = (
        max(page_left, x0 - body_size),
        max(page_bottom, y0 - 2),
        min(page_right, x1 + body_size),
        min(page_top, y1 + 2),
    )
    included = {glyph.index for glyph in near}
    if any(
        glyph.index not in included
        and (
            y0 <= glyph.baseline <= y1
            or (
                glyph.box[0] < padded[2]
                and padded[0] < glyph.box[2]
                and glyph.box[1] < padded[3]
                and padded[1] < glyph.box[3]
            )
        )
        for glyph in glyphs
    ):
        return None
    first, last = min(included), max(included)
    if any(first <= glyph.index <= last and glyph.index not in included for glyph in glyphs):
        return None
    return first, last, padded


def _equation_text(textpage, first, last, region):
    # PDFium can omit generated CR/LF pairs from bounded text. Align its visible
    # stream before cutting whole lines, so a crop cannot eat unrelated prose.
    raw_chars = [chr(raw.FPDFText_GetUnicode(textpage, i)) for i in range(textpage.count_chars())]
    native = textpage.get_text_bounded(errors="replace")
    visible = [(i, char) for i, char in enumerate(native) if char not in "\r\n"]
    if "".join(char for _, char in visible) != "".join(
        char for char in raw_chars if char not in "\r\n"
    ):
        return None
    start = visible[sum(char not in "\r\n" for char in raw_chars[:first])][0]
    end = visible[sum(char not in "\r\n" for char in raw_chars[:last])][0] + 1
    head = native[:start].replace("\r\n", "\n").replace("\r", "\n").split("\n")
    tail = native[end:].replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if _clean_native_lines(head.pop() if head else "") or _clean_native_lines(
        tail.pop(0) if tail else ""
    ):
        return None
    while tail and not _clean_native_lines(tail[0]):
        tail.pop(0)
    if not head or not tail or not head[-1].strip():
        return None
    before = head.pop().strip()
    if (
        head
        and before[0].islower()
        and head[-1].strip()
        and not head[-1].rstrip().endswith((".", "?", "!", ":"))
    ):
        before = head.pop().strip() + " " + before
    after = tail.pop(0).strip()
    if tail and tail[0].strip() and not after.endswith((".", "?", "!")):
        after += " " + tail.pop(0).strip()
    if not any(char.isalpha() for char in before + after):
        return None
    evidence = _clean_native_lines(f"{before}\n\n[Equation in original PDF]\n\n{after}")
    body = _clean_native_lines("\n\n".join(("\n".join(head), "\n".join(tail))))
    display = _clean_native_lines("\n".join((*head, before, "", after, *tail)))
    return PdfEquation(body, evidence, display, region)


def _bold(textpage, index: int) -> bool:
    name = _font_name(textpage, index).lower()
    return b"bold" in name or b"demi" in name or b"heavy" in name


def _font_name(textpage, index: int) -> bytes:
    font = ctypes.create_string_buffer(256)
    raw.FPDFText_GetFontInfo(textpage, index, font, len(font), None)
    return font.value.rsplit(b"+", 1)[-1]


def has_unrendered_math(textpage, crop: PdfRegion | None) -> bool:
    """Find PDF math operators whose extracted text cannot represent their notation."""
    for glyph in _glyphs(textpage):
        if crop and crop[0] <= glyph.x <= crop[2] and crop[1] <= glyph.baseline <= crop[3]:
            continue
        if glyph.char in "∑∏∐∫∬∭":
            return True
        if (
            category(glyph.char) == "Sm"
            and 0 < glyph.index < textpage.count_chars() - 1
            and all(
                raw.FPDFText_GetUnicode(textpage, index) in (10, 13)
                for index in (glyph.index - 1, glyph.index + 1)
            )
        ):
            return True
        # Legacy Computer Modern math extension fonts can encode these operators
        # as Latin letters without a corresponding Unicode map.
        if glyph.char in "PXY" and re.fullmatch(rb"CMEX\d+", _font_name(textpage, glyph.index)):
            return True
    return False


def has_numbered_layout_caption(text: str) -> bool:
    return any(_LAYOUT_CAPTION.match(line.lstrip()) for line in text.splitlines())


def _rulings(page) -> tuple[list[PdfRegion], list[PdfRegion]]:
    horizontal, vertical = [], []
    for path in page.get_objects(filter=(raw.FPDF_PAGEOBJ_PATH,)):
        left, bottom, right, top = map(float, path.get_bounds())
        if top - bottom <= 2 and right - left >= 4:
            horizontal.append((left, bottom, right, top))
        elif right - left <= 2 and top - bottom >= 6:
            vertical.append((left, bottom, right, top))
        if len(horizontal) + len(vertical) > _MAX_PAGE_RULES:
            return [], []
    return horizontal, vertical


def _split_table_band(
    band: list[tuple[int, float, float]],
    glyphs: list[_Glyph],
    rule_rows: dict[int, set[tuple[float, float]]],
) -> list[tuple[list[tuple[int, float, float]], float | None]]:
    """Separate stacked tables that share the same right edge."""
    left = min(rule[1] for rule in band)
    right = max(rule[2] for rule in band)
    inset = max(20, (right - left) * 0.22)
    groups: list[tuple[list[tuple[int, float, float]], float | None]] = []
    start = 0
    heading_ceiling = None
    for i, (top, header_left, _) in enumerate(band[4:-3], start=4):
        previous, following = band[i - 1], band[i + 1]
        if not (
            i - start >= 4
            and previous[1] <= left + 2
            and header_left >= left + inset
            and 8 <= previous[0] - top <= 46
            and 5 <= top - following[0] <= 20
            and band[start][0] - previous[0] >= 32
            and top - band[-1][0] >= 32
        ):
            continue
        following_left = following[1]
        if following_left > left + 2:
            # The preceding ruling can consist of several separated group spans.
            header_left = min(
                (a for a, b in rule_rows[round(top)] if left + inset <= a and b <= right + 2),
                default=header_left,
            )
            following_left = min(
                (
                    a
                    for a, b in rule_rows[round(following[0])]
                    if left + inset <= a and b <= right + 2
                ),
                default=following_left,
            )
        dates = _lines(_in_box(glyphs, (header_left - 2, following[0], right + 2, top)), gap=10)
        if (
            len({_text(line) for line in dates}) < 2
            or len({round(line[0].baseline) for line in dates}) != 1
            or not all(_YEAR.fullmatch(_text(line)) for line in dates)
        ):
            continue
        gap = _in_box(glyphs, (left - 2, top, right + 2, previous[0]))
        if following[1] <= left + 2:
            if previous[0] - top < 20 or not any(
                g.x < header_left - 2 and g.char.isalpha() for g in gap
            ):
                continue
            next_ceiling = None
        else:
            stub = _in_box(glyphs, (left - 2, following[0], header_left - 2, top))
            captions = _lines([g for g in gap if g.x >= header_left - 2], gap=12)
            if (
                abs(following_left - header_left) > 2
                or any(g.char.isalnum() for g in stub)
                or sum(any(g.char.isalpha() for g in line) for line in captions) < 2
            ):
                continue
            next_ceiling = previous[0]
        groups.append((band[start:i], heading_ceiling))
        start, heading_ceiling = i, next_ceiling
    groups.append((band[start:], heading_ceiling))
    return groups


def _horizontal_rows(horizontal: list[PdfRegion]) -> dict[int, set[tuple[float, float]]]:
    rows = defaultdict(set)
    for left, bottom, right, top in horizontal:
        rows[round((bottom + top) / 2)].add((left, right))
    return rows


def _merged_spans(parts):
    ordered = iter(sorted(parts))
    start, end = next(ordered)
    for left, right in ordered:
        if left <= end + 2:
            end = max(end, right)
            continue
        yield start, end
        start, end = left, right
    yield start, end


def _tables(
    rows: dict[int, set[tuple[float, float]]],
    vertical: list[PdfRegion],
    width: float,
    glyphs: list[_Glyph],
) -> list[tuple[PdfRegion, float | None]]:
    """Find groups of connected horizontal rules with a common right edge."""
    by_edge = defaultdict(list)
    for y, parts in sorted(rows.items(), reverse=True):
        for start, end in _merged_spans(parts):
            if end - start >= max(40, width * 0.1):
                by_edge[round(end / 2)].append((y, start, end))
    tables = []
    for rules in by_edge.values():
        bands: list[list[tuple[int, float, float]]] = []
        for rule in rules:
            previous = bands[-1][-1] if bands else None
            bridged = previous is not None and any(
                bottom <= rule[0] and top >= previous[0] and abs((left + right) / 2 - rule[2]) <= 2
                for left, bottom, right, top in vertical
            )
            if (
                previous
                and 46 < previous[0] - rule[0] <= 76
                and abs(previous[1] - rule[1]) <= 2
                and abs(previous[2] - rule[2]) <= 2
            ):
                # An unruled gap can still carry the same table's aligned values.
                right_column = rule[2] - min(72, (rule[2] - rule[1]) * 0.17)
                values = [g for g in glyphs if right_column <= g.x <= rule[2]]
                bridged = bridged or bool(_numeric_row_anchors(values, rule[0], previous[0]))
            if previous is None or (previous[0] - rule[0] > 46 and not bridged):
                bands.append([])
            bands[-1].append(rule)
        for band in bands:
            for group, heading_ceiling in _split_table_band(band, glyphs, rows):
                if len(group) >= 4 and group[0][0] - group[-1][0] >= 32:
                    left = min(r[1] for r in group)
                    right = max(r[2] for r in group)
                    tables.append(((left, group[-1][0], right, group[0][0]), heading_ceiling))
    return sorted(tables, key=lambda item: (-item[0][3], item[0][0]))


def _columns(table, horizontal, vertical) -> list[float]:
    left, bottom, right, top = table
    endpoints = defaultdict(set)
    for a, b, c, d in horizontal:
        y = round((b + d) / 2)
        if bottom <= y <= top and left - 2 <= a < c <= right + 2:
            for x in (a, c):
                endpoints[round(x)].add(y)
    positions = {float(x) for x, ys in endpoints.items() if len(ys) >= 3}
    positions.update((a + c) / 2 for a, b, c, d in vertical if b <= bottom + 3 and d >= top - 3)
    pillars = [left]
    for x in sorted(positions):
        if x - pillars[-1] >= 12 and right - x >= 12:
            pillars.append(x)
    return [*pillars, right + 0.01]


def _cell_boundaries(left, right, table, rules):
    middle = (left + right) / 2
    _, bottom, _, top = table
    return sorted(
        {
            bottom,
            top,
            *(
                round((b + d) / 2)
                for a, b, c, d in rules
                if a - 1 <= middle <= c + 1 and bottom < (b + d) / 2 < top
            ),
        },
        reverse=True,
    )


def _footnotes(glyphs, table):
    left, bottom, right, _ = table
    notes: dict[str, list[list[_Glyph]]] = {}
    last = None
    for line in _lines(_in_box(glyphs, (left - 2, bottom - 68, right + 10, bottom))):
        if match := _NOTE.match(_text(line)):
            notes[match[1]] = [line]
            last = match[1]
        elif last is not None:
            previous = notes[last][-1]
            if (
                previous[0].baseline - line[0].baseline > 10
                or line[0].box[0] < previous[0].box[0] - 2
            ):
                break
            notes[last].append(line)
    return {
        number: (" ".join(map(_text, lines)), _bounds([g for line in lines for g in line]))
        for number, lines in notes.items()
    }


def _cell(glyphs: list[_Glyph], note_ids: set[str]) -> tuple[str, set[str]]:
    if not glyphs:
        return "", set()
    size = median(g.font_size for g in glyphs)
    normal = [g for g in glyphs if g.font_size >= 0.8 * size]
    raised = [g for g in glyphs if g.char in "0123456789," and g.font_size < 0.8 * size]
    attached: dict[_Glyph, float] = {}
    references: set[str] = set()
    markers = set()
    is_label = any(g.char.isalpha() for g in normal)
    for group in _lines(raised, gap=3):
        first = group[0]
        previous = [
            p
            for p in normal
            if 0 < first.baseline - p.baseline <= 6 and -1 <= first.box[0] - p.box[2] <= 7
        ]
        if not previous:
            continue
        keys = set(_text(group).replace(" ", "").split(","))
        # A raised number in a numeric cell may be an exponent.
        if is_label and keys <= note_ids:
            references.update(keys)
            markers.update(group)
        else:
            baseline = max(previous, key=lambda p: p.box[2]).baseline
            attached.update((g, baseline) for g in group)
    inline = [
        replace(g, baseline=attached[g], char=g.char.translate(_SUPERSCRIPTS))
        if g in attached
        else g
        for g in glyphs
        if g not in markers
    ]
    return _join(inline), references


def _numeric_row_anchors(values: list[_Glyph], lower: float, upper: float) -> tuple[float, ...]:
    """A horizontal rule can enclose multiple aligned data lines."""
    glyphs = [g for g in values if lower <= g.baseline < upper]
    if not glyphs:
        return ()
    size = median(g.font_size for g in glyphs)
    number_lines = _lines([g for g in glyphs if g.font_size >= 0.8 * size])
    anchors = tuple(line[0].baseline for line in number_lines if _VALUE.fullmatch(_text(line)))
    return anchors if len(anchors) > 1 else ()


def _rows(
    cells: list[tuple[list[float], list[_Glyph]]], note_ids: set[str]
) -> list[list[tuple[str, set[str], list[_Glyph]]]]:
    rows = []
    rules, values = cells[-1]
    for upper, lower in zip(rules, rules[1:], strict=False):
        anchors = _numeric_row_anchors(values, lower, upper)
        cuts = (
            upper,
            *((top + bottom) / 2 for top, bottom in zip(anchors, anchors[1:], strict=False)),
            lower,
        )
        segments = []
        middle = (upper + lower) / 2
        for edges, glyphs in cells:
            ceiling, floor = next(
                (high, low)
                for high, low in zip(edges, edges[1:], strict=False)
                if low <= middle < high
            )
            cell = [g for g in glyphs if floor <= g.baseline < ceiling]
            own_band = ceiling == upper and floor == lower
            aligned = (
                sum(
                    any(abs(line[0].baseline - anchor) <= 3 for anchor in anchors)
                    for line in _lines([g for g in cell if lower <= g.baseline < upper])
                )
                if anchors and not own_band
                else 0
            )
            segments.append((cell, own_band or aligned >= 2))
        for top, bottom in zip(cuts, cuts[1:], strict=False):
            row = []
            for cell, split in segments:
                part = (
                    [g for g in cell if bottom <= g.baseline < top] if anchors and split else cell
                )
                row.append((*_cell(part, note_ids), part))
            rows.append(row)
    return rows


def _ruled_year_header(glyphs, table, pairs, horizontal):
    """Find the single marked year row above a continuation fragment."""
    left, _, right, top = table
    above = _in_box(glyphs, (left - 2, top, right + 2, top + 46))
    value_start = pairs[1][0]
    candidates = []
    lines = _lines(above)
    for line, next_line in zip(lines, lines[1:], strict=False):
        cells = [[g for g in line if a <= g.x < b] for a, b in pairs]
        if not all(cells[1:]):
            continue
        years = [_text(cell) for cell in cells[1:]]
        if len(set(years)) < 2 or not all(_YEAR.fullmatch(year) for year in years):
            continue
        # A caption or unrelated line between the years and their first values breaks continuity.
        first_values = [_join([g for g in next_line if a <= g.x < b]) for a, b in pairs[1:]]
        if not all(_VALUE.fullmatch(value) for value in first_values):
            continue
        if all(
            any(
                value_start - 2 <= a <= g.x <= c and 0 <= g.baseline - (b + d) / 2 <= 4
                for a, b, c, d in horizontal
            )
            for cell in cells[1:]
            for g in cell
        ):
            candidates.append(cells)
    return candidates[0] if len(candidates) == 1 else []


def _table_blocks(glyphs, table, horizontal, vertical, *, heading_ceiling=None, reader=None):
    left, bottom, right, top = table
    columns = _columns(table, horizontal, vertical)
    if len(columns) < 3:
        return [], []
    pairs = list(zip(columns, columns[1:], strict=False))
    rules = [_cell_boundaries(a, b, table, horizontal) for a, b in pairs]
    table_glyphs = _in_box(glyphs, (left - 0.1, bottom, right + 0.1, top))
    cells = [
        (edges, [g for g in table_glyphs if a <= g.x < b])
        for (a, b), edges in zip(pairs, rules, strict=True)
    ]
    notes = _footnotes(glyphs, table)
    rows = _rows(cells, set(notes))
    numeric_rows = [i for i, row in enumerate(rows) if _VALUE.fullmatch(row[-1][0])]
    header_floor = None
    rejoined_years = False
    if numeric_rows and numeric_rows[0] < 2:
        first = numeric_rows[0]
        values = rows[first][1:]
        numbers = [text for text, _, _ in values if text]
        # Year values centered in the value columns are normally a header above the data.
        if len(numbers) > 1:
            value_glyphs = [g for _, _, cell in values for g in cell]
            whole_years = all(_YEAR.fullmatch(number) for number in numbers)
            if not whole_years and all(number.isdecimal() for number in numbers):
                # Narrow accounting columns can split a visually intact year label.
                years = _lines(value_glyphs, gap=12)
                baselines = [g.baseline for g in value_glyphs]
                rejoined_years = (
                    2 <= len(years) < len(numbers)
                    and max(baselines) - min(baselines) <= 1.4
                    and all(_YEAR.fullmatch(_text(line)) for line in years)
                )
            if whole_years or rejoined_years:
                header_floor = min(g.baseline for g in value_glyphs)
                numeric_rows = numeric_rows[1:]
    if len(numeric_rows) < (1 if rejoined_years else 2):
        return [], []
    # Labels sometimes sit above the first ruling, with the reporting date split over lines.
    header_top = top + 34 if heading_ceiling is None else min(top + 34, heading_ceiling)
    above = _in_box(glyphs, (left - 2, top, right + 2, header_top))
    by_line = _lines(above)
    headers = rows[: numeric_rows[0]]
    continuation_header = []
    if not headers:
        for line in by_line:
            values = [_join([g for g in line if a <= g.x < b]) for a, b in pairs[1:]]
            numbers = [value for value in values if _VALUE.fullmatch(value)]
            if len(numbers) >= 2 and not all(_YEAR.fullmatch(number) for number in numbers):
                continuation_header = _ruled_year_header(glyphs, table, pairs, horizontal)
                if not continuation_header:
                    return [], []
                break
    caption = by_line[0] if by_line and by_line[0][0].box[0] < left + 14 else []
    heading = [g for g in above if g not in caption]
    prefix_parts = [_text(caption)] if caption else []
    prefix_glyphs = caption + (heading if not headers else [])
    spanning_header = []
    right_header = [g for row in headers for g in row[-1][2]]
    if right_header:
        # A merged label cell can extend into the first data rows. The rightmost
        # header's lower ruling bounds the spanning text across all columns.
        bottom_baseline = min(g.baseline for g in right_header)
        floor = next(edge for edge in rules[-1] if edge <= bottom_baseline)
        header_glyphs = {g.index: g for row in headers for _, _, cell in row for g in cell}
        in_band = [g for g in header_glyphs.values() if g.baseline >= floor]
        if rejoined_years:
            spanning_header = [*above, *in_band]
        elif len(in_band) < len(header_glyphs) and any(
            right.index == left.index + 1 and left.x < edge <= right.x
            for line in _lines(in_band, gap=12)
            for left, right in zip(line, line[1:], strict=False)
            for edge in columns[1:-1]
        ):
            spanning_header = in_band
    if continuation_header:
        prefix_glyphs = [g for cell in continuation_header for g in cell]
        prefix_parts = [_text(cell) for cell in continuation_header if cell]
    elif spanning_header:
        prefix_glyphs = spanning_header
        prefix_parts = (
            [_text(line) for line in _lines(prefix_glyphs, gap=12)]
            if rejoined_years
            else [_join(prefix_glyphs)]
        )
    elif not headers:
        header_lines = [(_bounds(line), _text(line)) for line in _lines(heading, gap=12)]
        for a, b in pairs:
            part = " ".join(value for box, value in header_lines if a <= (box[0] + box[2]) / 2 < b)
            if part:
                prefix_parts.append(part)
    else:
        for i in range(len(pairs)):
            header = [row[i] for row in headers if row[i][0]]
            if i == 0 and header_floor is not None:
                glyphs_above_data = [
                    g for _, _, segment in header for g in segment if g.baseline >= header_floor - 2
                ]
                prefix_parts.append(_join(glyphs_above_data))
                prefix_glyphs.extend(glyphs_above_data)
            elif header:
                prefix_parts.append(" ".join(value for value, _, _ in header))
                prefix_glyphs.extend(g for _, _, segment in header for g in segment)
    if heading_ceiling is not None:
        remaining = [g for g in above if g not in prefix_glyphs]
        prefix_parts[:0] = map(_text, _lines(remaining, gap=12))
        prefix_glyphs.extend(remaining)
    blocks = []
    for row in rows[numeric_rows[0] :]:
        if not row[-1][0] or not any(value for value, _, _ in row[:-1]):
            continue
        values = [value for value, _, _ in row if value]
        references = sorted({n for _, markers, _ in row for n in markers if n in notes})
        body = " | ".join(values)
        if references:
            body += "\n" + " ".join(notes[n][0] for n in references)
        regions = tuple(_bounds(region) for _, _, region in row if region)
        if prefix_glyphs:
            regions = (_bounds(prefix_glyphs), *regions)
        regions += tuple(notes[n][1] for n in references)
        blocks.append(
            PdfLayoutBlock(
                "table_row",
                " | ".join(filter(None, prefix_parts)),
                body,
                regions,
            )
        )
    covered = [*table_glyphs, *prefix_glyphs]
    attached_notes = {n for row in rows for _, markers, _ in row for n in markers if n in notes}
    for n in attached_notes:
        _, box = notes[n]
        covered.extend(_in_box(glyphs, (box[0] - 1, box[1] - 1, box[2] + 1, box[3] + 1)))
    if reader is not None and blocks:
        textpage, reading_tables = reader
        reading_tables.append(
            _reading_table(
                rows,
                numeric_rows[0],
                prefix_parts,
                prefix_glyphs,
                _text(caption) if caption else "",
                textpage,
                bool(spanning_header or continuation_header),
            )
        )
    return blocks, covered


def _reading_table(rows, header_end, prefix_parts, prefix_glyphs, caption, textpage, spanning):
    first = rows[0]
    if (
        header_end == 0
        and len(rows) >= 3
        and all(value for value, _, _ in first)
        and all(_bold(textpage, glyph.index) for _, _, cell in first for glyph in cell)
        and any(not _bold(textpage, glyph.index) for _, _, cell in rows[1] for glyph in cell)
    ):
        # Column headers can contain numeric values, such as a reporting year.
        header_end = 1
    used = {glyph.index for glyph in prefix_glyphs}
    seen: set[int] = set()
    repeated = False
    table_rows = []
    for row_number, row in enumerate(rows):
        cells = []
        for value, markers, glyphs in row:
            indices = {glyph.index for glyph in glyphs}
            if indices & seen:
                repeated = True
                value = _join([glyph for glyph in glyphs if glyph.index not in seen])
            elif value and markers:
                value += " " + ",".join(sorted(markers)).translate(_SUPERSCRIPTS)
            seen.update(indices)
            if row_number >= header_end and indices and indices <= used:
                value = ""
            cells.append(value)
        table_rows.append(cells)
    headers = [row for row in table_rows[:header_end] if any(row)]
    data = [row for row in table_rows[header_end:] if any(row)]
    if len(headers) == 1 and data and all(headers[0]) and not spanning and not repeated:
        # The first row already supplies the headings. Keep the independent caption, if present.
        body = markdown_table(headers[0], data)
        if caption:
            body = f"{literal_markdown(caption)}\n\n{body}"
    else:
        heading = "\n\n".join(map(literal_markdown, filter(None, prefix_parts)))
        # Render merged cells once because a simple Markdown table cannot carry spans.
        if not prefix_parts:
            data = [*headers, *data]
        listed = "\n".join(
            "- " + " · ".join(literal_markdown(value) for value in row if value) for row in data
        )
        body = "\n\n".join(filter(None, (heading, listed)))
    return _ReadingTable(body, frozenset(used | seen))


def _grouped_dates(line, rule_rows):
    dates = [part for part in _lines(line, gap=8) if _GROUP_DATE.fullmatch(_text(part))]
    if len(dates) < 2 or len({_text(date) for date in dates}) != len(dates):
        return ()
    baseline = line[0].baseline
    for y in sorted(y for y in rule_rows if 1 <= y - baseline <= 14):
        spans = [
            max(
                (
                    (left, right)
                    for left, right in rule_rows[y]
                    if left <= date[0].x and date[-1].x <= right
                ),
                key=lambda span: span[1] - span[0],
                default=None,
            )
            for date in dates
        ]
        if all(spans) and all(a[1] <= b[0] for a, b in zip(spans, spans[1:], strict=False)):
            return tuple((date, span, y) for date, span in zip(dates, spans, strict=True))
    return ()


def _grouped_value_rows(glyphs, bounds, groups):
    rows = []
    first_value = groups[0][1][0]
    for line in _lines(_in_box(glyphs, bounds)):
        label = [g for g in line if g.x < first_value]
        if not any(g.char.isalpha() for g in label):
            continue
        evidence = [_text(label)]
        source = list(label)
        for date, (start, end), headers in groups:
            cells = _lines([g for g in line if start <= g.x < end], gap=8)
            values, currency = [], []
            for cell in cells:
                if _text(cell) in _CURRENCY:
                    currency.extend(cell)
                    if len(currency) > 1:
                        break
                else:
                    values.append([*currency, *cell])
                    currency.clear()
            if currency or len(values) != len(headers):
                break
            fields = []
            tolerance = (end - start) / (2 * len(headers))
            for header, value in zip(headers, values, strict=True):
                content = _text(value)
                amount = content[1:].lstrip() if content[:1] in _CURRENCY else content
                column_center = (header[0].x + header[-1].x) / 2
                if (
                    not (_VALUE.fullmatch(amount) or amount in _MISSING_CELL)
                    or abs(value[-1].x - column_center) > tolerance
                ):
                    break
                fields.append(f"{_text(header)}: {content}")
            if len(fields) != len(headers):
                break
            evidence.append(f"{_text(date)} | " + " | ".join(fields))
            source.extend(g for cell in cells for g in cell)
        else:
            rows.append((" | ".join(evidence), source))
    return rows


def _sparse_grouped_tables(glyphs, rule_rows, covered):
    """Recover aligned rows when ruled date groups have few rules through the body."""
    if not rule_rows:
        return []
    available = [g for g in glyphs if g.index not in covered]
    merged = {y: tuple(_merged_spans(parts)) for y, parts in rule_rows.items()}
    blocks = []
    for line in _lines(available):
        dated = _grouped_dates(line, rule_rows)
        if not dated:
            continue
        first, last = dated[0][1][0], dated[-1][1][1]
        crown = dated[0][2]
        year_y = line[0].baseline
        spanning = sorted(
            (y, left)
            for y, spans in merged.items()
            for left, right in spans
            if left < first - 20 and right >= last - 3
        )
        top = next(((y, left) for y, left in spanning if 0 < y - crown <= 45), None)
        below = [(y, left) for y, left in reversed(spanning) if 0 < year_y - y <= 160]
        boundary = next(
            (
                y
                for y, spans in merged.items()
                if 0 < year_y - y <= 8 and any(a <= first + 2 and b >= last - 3 for a, b in spans)
            ),
            None,
        )
        if top is None or not below or boundary is None:
            continue
        heading_top, left = top
        bottom = below[0][0]
        groups = []
        for date, span, y in dated:
            group_header = _in_box(available, (span[0], y, span[1], min(y + 12, heading_top)))
            groups.append((date, span, _lines(group_header, gap=8)))
        labels = [tuple(map(_text, headers)) for _, _, headers in groups]
        if (
            len(labels[0]) < 2
            or any(names != labels[0] for names in labels[1:])
            or not all(any(char.isalpha() for char in name) for name in labels[0])
        ):
            continue
        rows = _grouped_value_rows(available, (left, bottom, last, boundary), groups)
        if len(rows) < 2:
            continue
        if len(below) > 1 and 0 < bottom - below[1][0] <= 24:
            total = _grouped_value_rows(available, (left, below[1][0], last, bottom), groups)
            if len(total) == 1:
                rows.extend(total)
        heading = _in_box(available, (left - 1, boundary, first, heading_top))
        qualifier = _join(heading)
        header = [
            *heading,
            *(g for date, _, cells in groups for cell in (date, *cells) for g in cell),
        ]
        used = {g.index for _, source in rows for g in source}
        used.update(g.index for g in header)
        if not qualifier or covered.intersection(used):
            continue
        for body, source in rows:
            blocks.append(
                PdfLayoutBlock("table_row", qualifier, body, (_bounds(header), _bounds(source)))
            )
        covered.update(used)
    return blocks


def _paragraph_blocks(glyphs, textpage, width):
    lines = sorted(
        _lines(glyphs, gap=max(15, width * 0.024), split_prose_runs=True),
        key=lambda line: min(g.index for g in line),
    )
    blocks = []
    paragraph: list[list[_Glyph]] = []
    prefix: list[list[_Glyph]] = []
    current_name = ""
    has_structured_prose = False

    def flush():
        if paragraph:
            # Keep separate source regions when a paragraph continues in the other column.
            columns: list[list[_Glyph]] = []
            for line in paragraph:
                if not columns or abs(line[0].box[0] - columns[-1][0].box[0]) > width * 0.2:
                    columns.append([])
                columns[-1].extend(line)
            heading = " ".join(map(_text, prefix))
            qualifiers = " | ".join(p for p in (heading, current_name) if p)
            blocks.append(
                PdfLayoutBlock(
                    "paragraph",
                    qualifiers,
                    " ".join(map(_text, paragraph)),
                    (*(_bounds(line) for line in prefix), *map(_bounds, columns)),
                )
            )
            paragraph.clear()

    for line in lines:
        value = _text(line)
        if len(value) == 1 or value.isdecimal():
            continue
        heading_start = 0 if _bold(textpage, line[0].index) else None
        if heading_start is None and (marker := _ENUMERATED_PROSE_LEAD.match(value)):
            first_title_glyph = len(marker[1])
            if _bold(textpage, line[first_title_glyph].index) and not _bold(
                textpage, line[-1].index
            ):
                heading_start = first_title_glyph
        if heading_start == 0 and _bold(textpage, line[-1].index):
            flush()
            prefix = [line]
            current_name = ""
        elif heading_start is not None:
            has_structured_prose = True
            flush()
            lead = line[:heading_start]
            for glyph in line[heading_start:]:
                if not _bold(textpage, glyph.index):
                    break
                lead.append(glyph)
            current_name = _text(lead)
            paragraph.append(line)
        elif (
            prefix
            and not paragraph
            and not current_name
            and len(prefix) < 4
            and len(value) <= 120
            and 0 < prefix[-1][0].baseline - line[0].baseline <= 22
            and abs(prefix[-1][0].box[0] - line[0].box[0]) < 12
        ):
            prefix.append(line)
        else:
            if paragraph:
                previous = paragraph[-1][0]
                column_switch = line[0].box[0] - previous.box[0]
                vertical_step = previous.baseline - line[0].baseline
                if vertical_step > 24 or (
                    abs(column_switch) > width * 0.2
                    and not (
                        column_switch > 0
                        and vertical_step < -30
                        and not _text(paragraph[-1]).endswith((".", "?", "!"))
                    )
                ):
                    flush()
                    current_name = ""
                    prefix = []
            paragraph.append(line)
    flush()
    return blocks, has_structured_prose


def _without_navigation(page, glyphs: list[_Glyph]) -> list[_Glyph]:
    """Drop detached internal navigation links at the physical page margin."""
    left, bottom, right, top = page.get_bbox()
    margin = (top - bottom) * 0.06
    index = ctypes.c_int()
    link, bounds = raw.FPDF_LINK(), raw.FS_RECTF()
    removed: set[int] = set()
    while raw.FPDFLink_Enumerate(page, ctypes.byref(index), ctypes.byref(link)):
        if not raw.FPDFLink_GetDest(page.pdf, link):
            continue
        if not raw.FPDFLink_GetAnnotRect(link, ctypes.byref(bounds)):
            continue
        if not (bounds.bottom >= top - margin or bounds.top <= bottom + margin):
            continue
        if bounds.right - bounds.left > (right - left) * 0.30:
            continue
        linked = _in_box(glyphs, (bounds.left, bounds.bottom, bounds.right, bounds.top))
        removed.update(g.index for g in linked)
    return [g for g in glyphs if g.index not in removed] if removed else glyphs


def extract_pdf_layout(page) -> tuple[PdfLayoutBlock, ...]:
    """Use geometry when the page gives enough evidence to reconstruct structure."""
    if page.get_rotation() != 0:
        return ()
    textpage = page.get_textpage()
    try:
        glyphs = _without_navigation(page, _glyphs(textpage))
        if not glyphs:
            return ()
        width, _ = page.get_size()
        horizontal, vertical = _rulings(page)
        rows = _horizontal_rows(horizontal)
        table_blocks = []
        covered: set[int] = set()
        for table, heading_ceiling in _tables(rows, vertical, width, glyphs):
            blocks, used = _table_blocks(
                glyphs, table, horizontal, vertical, heading_ceiling=heading_ceiling
            )
            used_ids = {g.index for g in used}
            if blocks and not covered.intersection(used_ids):
                table_blocks.extend(blocks)
                covered.update(used_ids)
        table_blocks.extend(_sparse_grouped_tables(glyphs, rows, covered))
        prose, structured = _paragraph_blocks(
            [g for g in glyphs if g.index not in covered], textpage, width
        )
        return tuple([*table_blocks, *prose]) if table_blocks or structured else ()
    finally:
        textpage.close()


def _reading_prose(
    glyphs: list[_Glyph],
    textpage,
    width: float,
    tables: list[_ReadingTable],
    rotated_lines: dict[int, str],
) -> str:
    text_blocks = {table.start: table.body for table in tables} | rotated_lines
    lines = _lines(glyphs, gap=max(15, width * 0.024), split_prose_runs=True)
    if not lines:
        return "\n\n".join(text_blocks[index] for index in sorted(text_blocks))
    # Keep native text when splitting baselines would move a subscript or superscript.
    for upper, lower in zip(lines, lines[1:], strict=False):
        step = upper[0].baseline - lower[0].baseline
        if (
            1.4 < step <= 4
            and upper[0].box[0] < lower[-1].box[2]
            and lower[0].box[0] < upper[-1].box[2]
        ):
            return ""
    body_size = median(glyph.font_size for glyph in glyphs)
    by_index: dict[int, str | list[_Glyph]] = dict(text_blocks)
    for line in lines:
        by_index[min(g.index for g in line)] = line
    paragraphs: list[str] = []
    paragraph: list[str] = []
    previous = None
    structured = bool(tables)

    def flush():
        if paragraph:
            paragraphs.append(" ".join(paragraph))
            paragraph.clear()

    for entry in (by_index[index] for index in sorted(by_index)):
        if isinstance(entry, str):
            flush()
            paragraphs.append(entry)
            previous = None
            continue
        value = _text(entry)
        first = entry[0]
        gap = previous.baseline - first.baseline if previous else 0
        switched = previous is not None and abs(first.x - previous.x) > width * 0.2
        heading = (
            len(value) <= 120
            and any(character.isalpha() for character in value)
            and (
                median(glyph.font_size for glyph in entry) >= body_size * 1.18
                or all(_bold(textpage, glyph.index) for glyph in entry)
            )
        )
        item = _LIST_ITEM.fullmatch(value) if gap >= 0 else None
        continues_column = gap < -30 and paragraph and not paragraph[-1].endswith((".", "?", "!"))
        if heading or item or gap > 24 or (switched and not continues_column):
            flush()
        if heading:
            paragraphs.append(f"## {literal_markdown(value)}")
            structured = True
        elif item:
            paragraph.append((item[1] or "- ") + literal_markdown(item[2]))
            structured = True
        else:
            if previous and gap > 0 and _bold(textpage, first.index) and paragraph:
                flush()
            paragraph.append(literal_markdown(value))
        previous = first
    flush()
    return "\n\n".join(paragraphs) if structured else ""


def _split_rotated_reading_lines(
    textpage, glyphs: list[_Glyph]
) -> tuple[list[_Glyph], dict[int, str]] | None:
    rotated = {
        g.index
        for g in glyphs
        if abs(math.remainder(raw.FPDFText_GetCharAngle(textpage, g.index), math.tau)) > 0.01
    }
    if not rotated:
        return glyphs, {}

    # Preserve whole native lines when the character offsets align. A mixed
    # line needs the native fallback to keep its original text in order.
    native = textpage.get_text_bounded(errors="replace")
    if len(native) != textpage.count_chars() or any(native[g.index] != g.char for g in glyphs):
        return None
    rotated_lines = {}
    offset = 0
    for line in native.splitlines(keepends=True):
        visible = {
            offset + index
            for index, char in enumerate(line)
            if char.isprintable() and not char.isspace()
        }
        if not visible.isdisjoint(rotated):
            if not visible <= rotated:
                return None
            rotated_lines[min(visible)] = literal_markdown(_clean_native_lines(line))
        offset += len(line)
    return [g for g in glyphs if g.index not in rotated], rotated_lines


def extract_pdf_reading_markdown(page, textpage, *, without_region: PdfRegion | None = None) -> str:
    """Adapt the indexed table geometry to a reading view without losing literal cell text."""
    if page.get_rotation() != 0:
        return ""
    glyphs = _glyphs(textpage)
    if without_region:
        left, bottom, right, top = without_region
        excluded = {
            g.index
            for line in _lines(glyphs, gap=16, split_prose_runs=True)
            if all(
                left <= g.box[0] and g.box[2] <= right and bottom <= g.box[1] and g.box[3] <= top
                for g in line
            )
            for g in line
        }
        glyphs = [g for g in glyphs if g.index not in excluded]
    if not glyphs:
        return ""
    separated = _split_rotated_reading_lines(textpage, glyphs)
    if separated is None:
        return ""
    glyphs, rotated_lines = separated
    width, _ = page.get_size()
    horizontal, vertical = _rulings(page)
    rows = _horizontal_rows(horizontal)
    tables: list[_ReadingTable] = []
    covered: set[int] = set()
    for table, heading_ceiling in _tables(rows, vertical, width, glyphs):
        candidates: list[_ReadingTable] = []
        _table_blocks(
            glyphs,
            table,
            horizontal,
            vertical,
            heading_ceiling=heading_ceiling,
            reader=(textpage, candidates),
        )
        for candidate in candidates:
            if candidate.body and not covered.intersection(candidate.glyph_indices):
                tables.append(candidate)
                covered.update(candidate.glyph_indices)
    return _reading_prose(
        [g for g in glyphs if g.index not in covered], textpage, width, tables, rotated_lines
    )
