"""Project decoded file units into individually citable text and image passages."""

from itertools import groupby

from oam.indexing.chunker import resume_chunks
from oam.resources.assets_isolated import parse_assets
from oam.resources.structured_files import StructuredUnit
from oam.resources.types import ParsedBlock, ResourceParseError


def _group_slide_text(units, existing_locators):
    # Published spans and exact annotations still address the original slide blocks.
    block_slides = {
        locator.split(":block:", 1)[0]
        for locator in existing_locators
        if locator.startswith("slide:") and ":block:" in locator
    }
    for slide, group in groupby(units, key=lambda unit: unit.location.get("slide")):
        locator = f"slide:{slide}"
        if slide is None or locator in block_slides:
            yield from group
            continue
        paragraphs = []
        heading = None
        for unit in group:
            if unit.text and not unit.png and not unit.partial:
                paragraphs.append(unit.text)
                heading = heading or unit.heading
            else:
                yield unit
        if paragraphs:
            yield StructuredUnit("\n".join(paragraphs), locator, {"slide": slide}, heading=heading)


def file_passages(
    original, filename, config, saved, *, counter, fits, include_images, annotated_locators=()
):
    units = parse_assets(original.content, filename, original.media_type.value, config.resource)
    blocks, spans, images = [], {}, {}
    partial = False
    for unit in _group_slide_text(units, set(saved).union(annotated_locators)):
        partial = partial or unit.partial
        if not unit.png and not unit.text.strip():
            continue
        details = dict(unit.location)
        if "block" in details:
            details["block_ordinal"] = details.pop("block")
        details["filename"] = filename
        if unit.png:
            if not include_images:
                partial = True
                continue
            label = f"Image in {filename} ({unit.locator})"
            key = unit.locator
            blocks.append(ParsedBlock(key, label, filename, unit.heading))
            spans[key] = {**details, "asset": key, "content_kind": "image"}
            images[key] = unit.png
            continue
        prefix = f"{unit.locator}:span:"
        published = sorted(
            (int(k[len(prefix) :]), v) for k, v in saved.items() if k.startswith(prefix)
        )
        chunks = resume_chunks(
            unit.text,
            [v for _, v in published],
            config.chunk.ingestion,
            counter=counter,
            embedding_fits=fits,
        )
        for chunk in chunks:
            if not chunk.text.strip():
                continue
            key = f"{prefix}{chunk.start}"
            blocks.append(ParsedBlock(key, chunk.text, filename, unit.heading))
            spans[key] = {**details, "start": chunk.start, "end": chunk.end}
    if len(spans) != len(blocks):
        raise ResourceParseError("file parser produced duplicate citation locations")
    return blocks, spans, images, partial
