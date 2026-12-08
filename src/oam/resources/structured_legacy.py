"""Local native legacy readers; no office execution or external fetching."""

from __future__ import annotations

from io import BytesIO
from pathlib import PurePosixPath

from oam.config import ResourceConfig
from oam.resources.types import ResourceLimitError, ResourceParseError

LEGACY_TYPES = {
    ".doc": "application/msword",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pps": "application/vnd.ms-powerpoint",
    ".pot": "application/vnd.ms-powerpoint",
    ".xlsb": "application/vnd.ms-excel.sheet.binary.macroEnabled.12",
}


def parse_legacy(content: bytes, filename: str, limits: ResourceConfig):
    from oam.resources.structured_files import StructuredUnit

    if len(content) > limits.max_bytes:
        raise ResourceLimitError("legacy document byte limit exceeded")
    suffix = PurePosixPath(filename.lower()).suffix
    if suffix not in LEGACY_TYPES:
        raise ResourceParseError("unsupported legacy format; export to DOCX/PPTX/XLSX")
    units = []
    if suffix == ".xlsb":
        from python_calamine import CalamineWorkbook

        def column(index):
            value = ""
            while index:
                index, remainder = divmod(index - 1, 26)
                value = chr(65 + remainder) + value
            return value

        with CalamineWorkbook.from_filelike(BytesIO(content)) as workbook:
            for name in workbook.sheet_names:
                sheet = workbook.get_sheet_by_name(name)
                if sheet.start is None:
                    continue
                first_row, first_col = sheet.start
                header = None
                for offset, row in enumerate(sheet.to_python()):
                    if not any(value not in (None, "") for value in row):
                        continue
                    if header is None:
                        header = " | ".join(str(value) for value in row)
                    number = first_row + offset + 1
                    cells = (
                        f"{column(first_col + 1)}{number}:{column(first_col + len(row))}{number}"
                    )
                    text = " | ".join(str(value) for value in row)
                    units.append(
                        StructuredUnit(
                            f"{header}\n{text}",
                            f"sheet:{name}:{cells}",
                            {"sheet": name, "range": cells},
                        )
                    )
        return units
    try:
        import anydoc
    except ImportError as exc:
        raise ResourceParseError(
            "legacy DOC requires optional firecrawl-anydoc==0.2.4; export to DOCX"
        ) from exc
    if suffix in {".ppt", ".pps", ".pot"}:
        for slide, projected, picture_parts in _ppt_slide_documents(content, limits):
            document = anydoc.to_document(projected, format="ppt")
            for index, block in enumerate(document.blocks, 1):
                # AnyDoc already resolves lists/tables/styles; serialize one
                # isolated slide rather than infer a page from its headings.
                text = "".join(inline.text or "" for inline in block.content or [])
                if text:
                    units.append(
                        StructuredUnit(
                            text,
                            f"slide:{slide}:block:{index}",
                            {"slide": slide, "block": index},
                            heading=text if block.kind == "heading" else None,
                        )
                    )
            from oam.resources.image_assets import iter_image_assets

            for asset in document.assets:
                ordinal = asset.origin_part.split("/")[-1].split(".")[0]
                if not ordinal.isdigit() or int(ordinal) not in picture_parts:
                    continue
                image_index = picture_parts[int(ordinal)]
                for rendition in iter_image_assets(asset.data, asset.media_type, limits):
                    units.append(
                        StructuredUnit(
                            "",
                            f"slide:{slide}:image:{image_index}",
                            {"slide": slide, "image": image_index},
                            png=rendition.png,
                        )
                    )
        return units
    try:
        document = anydoc.to_document(content, format="doc")
    except (anydoc.ConvertError, OSError) as exc:
        raise ResourceParseError("legacy DOC is malformed, encrypted or unsupported") from exc
    heading = None

    def inline_text(inlines):
        return "".join(
            (inline.text or "")
            if inline.kind == "text"
            else inline_text(inline.content or [])
            if inline.kind == "link"
            else "\n"
            if inline.kind == "line_break"
            else ""
            for inline in inlines
        )

    def blocks_text(blocks):
        pieces = []
        for block in blocks:
            pieces.append(inline_text(block.content or []) or block.text or "")
            if block.blocks:
                pieces.append(blocks_text(block.blocks))
            if block.list:
                pieces.extend(blocks_text(item.blocks) for item in block.list.items)
            if block.table:
                for row in block.table.grid:
                    pieces.append(
                        " | ".join(blocks_text(slot.cell.blocks) for slot in row if slot.cell)
                    )
        return "\n".join(piece for piece in pieces if piece)

    for index, block in enumerate(document.blocks, 1):
        text = blocks_text([block])
        if block.kind == "heading" and text:
            heading = text
        if text:
            units.append(StructuredUnit(text, f"block:{index}", {"block": index}, heading=heading))
    # Embedded figures retain document/block provenance only when the parser exposes it.
    # It exposes DOC assets at document level, so do not invent block placements.
    from oam.resources.image_assets import iter_image_assets

    for index, asset in enumerate(document.assets, 1):
        if not asset.media_type.startswith("image/"):
            continue
        for rendition in iter_image_assets(asset.data, asset.media_type, limits):
            units.append(
                StructuredUnit(
                    "",
                    f"image:{index:04d}",
                    {"image": index, "origin_part": asset.origin_part},
                    png=rendition.png,
                )
            )
    return units


def ppt_slide_count(content: bytes, limits: ResourceConfig) -> int:
    return _ppt_slide_documents(content, limits, count_only=True)


def _ppt_slide_documents(content: bytes, limits: ResourceConfig, *, count_only: bool = False):
    """Project one persist-resolved physical slide at a time into AnyDoc.

    Legacy AnyDoc flattens slide boundaries. Hide other slide-list records in
    same-size private OLE copies before parsing; do not guess from headings.
    Persist ordering follows MS-PPT UserEditAtom/PersistDirectoryAtom and the
    current DocumentContainer SlideListWithText, as in AnyDoc v0.2.4.
    """
    import struct

    import olefile  # type: ignore[import-untyped]

    def u32(data, offset):
        if offset < 0 or offset + 4 > len(data):
            raise ResourceParseError("invalid PPT integer offset")
        return struct.unpack_from("<I", data, offset)[0]

    def record(data, offset):
        if offset < 0 or offset + 8 > len(data):
            raise ResourceParseError("invalid PPT record offset")
        version, kind, length = struct.unpack_from("<HHI", data, offset)
        end = offset + 8 + length
        if end > len(data):
            raise ResourceParseError("truncated PPT record")
        return version, kind, offset + 8, end

    def children(data, start, end):
        count = 0
        while start < end:
            version, kind, body, stop = record(data, start)
            if stop > end:
                raise ResourceParseError("PPT child exceeds container")
            yield start, version, kind, body, stop
            start = stop
            count += 1
            if count > 100_000:
                raise ResourceLimitError("PPT record count limit exceeded")

    def walk(data, depth=0):
        if depth > 64:
            raise ResourceLimitError("PPT container depth limit exceeded")
        for _, version, kind, body, stop in children(data, 0, len(data)):
            yield version, kind, data[body:stop]
            if version & 15 == 15:
                yield from walk(data[body:stop], depth + 1)

    with olefile.OleFileIO(BytesIO(content)) as original:
        stream = original.openstream("PowerPoint Document").read()
        current = original.openstream("Current User").read()
        pictures = (
            original.openstream("Pictures").read()
            if not count_only and original.exists("Pictures")
            else b""
        )
    if u32(current, 12) == 0xF3D1C4DF:
        raise ResourceParseError("encrypted PPT is unsupported")
    edit = u32(current, 16)
    persist: dict[int, int] = {}
    document_id = None
    visited: set[int] = set()
    while edit:
        if edit in visited or len(visited) >= 100:
            raise ResourceParseError("PPT edit chain is cyclic or too long")
        visited.add(edit)
        _, kind, body, _ = record(stream, edit)
        if kind != 0x0FF5:
            raise ResourceParseError("PPT current edit is invalid")
        if document_id is None:
            document_id = u32(stream, body + 16)
        _, kind, directory, stop = record(stream, u32(stream, body + 12))
        if kind != 0x1772:
            raise ResourceParseError("PPT persist directory unavailable")
        while directory < stop:
            head = u32(stream, directory)
            directory += 4
            first, count = head & 0xFFFFF, head >> 20
            if directory + 4 * count > stop:
                raise ResourceParseError("PPT persist directory truncated")
            for offset in range(count):
                persist.setdefault(first + offset, u32(stream, directory))
                directory += 4
        edit = u32(stream, body + 8)
    if document_id not in persist:
        raise ResourceParseError("PPT current document unavailable")
    _, kind, body, stop = record(stream, persist[document_id])
    if kind != 0x03E8:
        raise ResourceParseError("PPT document container invalid")
    slide_list = None
    notes_lists = []
    for offset, version, kind, start, end in children(stream, body, stop):
        if kind == 0x0FF0 and version >> 4 == 0:
            slide_list = (start, end)
        if kind == 0x0FF0 and version >> 4 == 2:
            notes_lists.append(offset)
    if slide_list is None:
        raise ResourceParseError("PPT physical slide ordering unavailable")
    records = list(children(stream, *slide_list))
    segments = []
    active: list[tuple] | None = None
    for record_info in records:
        if record_info[2] == 0x03F3:
            if active is not None:
                segments.append(active)
            active = []
        if active is not None:
            active.append(record_info)
    if active is not None:
        segments.append(active)
    if len(segments) > limits.max_pdf_pages:
        raise ResourceLimitError("PPT slide count limit exceeded")
    if count_only:
        return len(segments)

    picture_offsets = {
        offset: index
        for index, (offset, _, _, _, _) in enumerate(children(pictures, 0, len(pictures)), 1)
    }
    stores = [
        picture_offsets.get(u32(body, 28)) for _, kind, body in walk(stream) if kind == 0xF007
    ]

    def project(number):
        masked = bytearray(stream)
        for index, segment in enumerate(segments):
            if index == number:
                continue
            for offset, _, _, _, _ in segment:
                struct.pack_into("<HH", masked, offset, 0, 0)
        for offset in notes_lists:
            struct.pack_into("<HH", masked, offset, 0, 0)
        copied = BytesIO(content)
        with olefile.OleFileIO(copied, write_mode=True) as projection:
            projection.write_stream("PowerPoint Document", bytes(masked))
        selected = segments[number]
        persist_ref = u32(stream, selected[0][3])
        if persist_ref not in persist:
            raise ResourceParseError("PPT slide persist reference unavailable")
        _, kind, body, stop = record(stream, persist[persist_ref])
        if kind != 0x03EE:
            raise ResourceParseError("PPT slide container unavailable")
        refs = []
        for version, kind, props in walk(stream[body:stop]):
            if kind not in {0xF00B, 0xF121, 0xF122}:
                continue
            for index in range(version >> 4):
                if index * 6 + 6 > len(props):
                    raise ResourceParseError("PPT shape properties truncated")
                key, value = struct.unpack_from("<HI", props, index * 6)
                if key & 0x3FFF == 0x0104 and 1 <= value <= len(stores):
                    refs.append(stores[value - 1])
        # Asset names use physical Pictures-stream record ordinals in AnyDoc.
        parts = {ordinal: refs.index(ordinal) + 1 for ordinal in refs if ordinal is not None}
        return number + 1, copied.getvalue(), parts

    return (project(number) for number in range(len(segments)))
