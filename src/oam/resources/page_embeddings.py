"""Index page representations alongside the Resource's original citable passages."""

import hashlib
from collections import defaultdict
from dataclasses import replace
from pathlib import PurePath

from oam.contracts.resources import ResourceMediaType
from oam.models.embedding_inputs import EmbeddingAdmission
from oam.models.embedding_text import document_prefix
from oam.models.runtime import ImageEmbeddingInput
from oam.resources.pdf_isolated import render_page
from oam.resources.types import PdfLayoutBlock
from oam.retrieval.context import context_token_count
from oam.text_boundaries import punctuation_ends

PDF_IMAGE_TOKENS = 560
PDF_TEXT_UNIT_TOKENS = 128


def _pdf_text_units(text: str) -> list[str]:
    lines = []
    for line in text.replace("\r", "").split("\n"):
        line = line.strip()
        if not line:
            continue
        if context_token_count(line) <= PDF_TEXT_UNIT_TOKENS:
            lines.append(line)
            continue
        words: list[str] = []
        for word in line.split():
            if words and context_token_count(" ".join([*words, word])) > PDF_TEXT_UNIT_TOKENS:
                lines.append(" ".join(words))
                words = []
            words.append(word)
        lines.append(" ".join(words))

    units = []
    current: list[str] = []
    for line in lines:
        if current and context_token_count("\n".join([*current, line])) > PDF_TEXT_UNIT_TOKENS:
            units.append("\n".join(current))
            current = []
        current.append(line)
    if current:
        units.append("\n".join(current))
    return units


def _pdf_embedding_batches(texts: tuple[str, ...], admission: EmbeddingAdmission):
    start = 0
    tokens = 0
    for ordinal, text in enumerate(texts):
        size = admission.counter.count(text) if admission.max_request_tokens is not None else 0
        if ordinal > start and (
            (
                admission.max_request_items is not None
                and ordinal - start >= admission.max_request_items
            )
            or (
                admission.max_request_tokens is not None
                and tokens + size > admission.max_request_tokens
            )
        ):
            yield start, texts[start:ordinal]
            start, tokens = ordinal, 0
        tokens += size
    if start < len(texts):
        yield start, texts[start:]


def _layout_embedding_blocks(
    block: PdfLayoutBlock, prefix: str, admission: EmbeddingAdmission
) -> list[PdfLayoutBlock]:
    def prompt(body: str) -> str:
        return prefix + replace(block, body=body).text

    if block.kind == "table_row":
        return [block] if admission.fits(prompt(block.body)) else []
    sentences, _ = punctuation_ends(block.body)
    ends = sorted({*sentences, len(block.body)})
    parts = []
    start = previous = 0
    for end in ends:
        body = block.body[start:end].strip()
        prepared = prompt(body)
        if previous > start and (
            admission.counter.count(prepared) > PDF_TEXT_UNIT_TOKENS or not admission.fits(prepared)
        ):
            parts.append(replace(block, body=block.body[start:previous].strip()))
            start = previous
            prepared = prompt(block.body[start:end].strip())
        if not admission.fits(prepared):
            return []
        previous = end
    if start < previous:
        parts.append(replace(block, body=block.body[start:previous].strip()))
    return parts


def index_resource_page_embeddings(
    store,
    models,
    original,
    evidence_id,
    *,
    filename,
    pages,
    blocks,
    spans,
    pixels_remaining,
    admission: EmbeddingAdmission,
    passage_prefix: str | None = None,
):
    timeout = store.config.model.attempt_timeout_seconds

    def text_vectors(stage, prompt):
        return store.checkpoint(
            f"passage:page_embedding:{stage}",
            prompt,
            lambda: models.embed(prompt, timeout_seconds=timeout, preserve_input=True),
        )["vectors"]

    if original.media_type is ResourceMediaType.TEXT:
        prefix = document_prefix() if passage_prefix is None else passage_prefix
        prompt = prefix + original.content.decode("utf-8")
        if admission.fits(prompt):
            [vector] = text_vectors("text", (prompt,))
            store.publish_resource_page_embeddings(evidence_id, 0, (("text", 0, vector),))
        return

    title = PurePath(filename).stem.replace("_", " ")
    prefix = document_prefix(title) if passage_prefix is None else passage_prefix
    fallback_text: dict[int, list[str]] = defaultdict(list)
    figure_text: dict[int, list[str]] = defaultdict(list)
    for block in blocks:
        span = spans[block.locator]
        target = figure_text if span.get("figure") else fallback_text
        target[span["page"]].append(block.text)

    for page in pages:
        number = page.page_number
        png, pixels = render_page(
            original,
            number,
            store.config.resource,
            remaining_pixels=pixels_remaining,
            for_search=True,
        )
        pixels_remaining -= pixels
        [image] = store.checkpoint(
            f"passage:page_embedding:{number}:image",
            {
                "png_sha256": hashlib.sha256(png).hexdigest(),
                "title": title,
                "image_tokens": PDF_IMAGE_TOKENS,
            },
            lambda png=png: models.embed(
                (
                    ImageEmbeddingInput(
                        png, PDF_IMAGE_TOKENS, f"title: {title} | text: " if title else None
                    ),
                ),
                timeout_seconds=timeout,
            ),
        )["vectors"]
        metadata = {}
        units: list[str] = []
        figure = page.vector_figure if figure_text[number] else None
        needs_fallback = not page.layout_blocks
        for block in page.layout_blocks:
            if figure:
                left, bottom, right, top = figure.region
                if any(
                    x0 < right and left < x1 and y0 < top and bottom < y1
                    for x0, y0, x1, y1 in block.regions
                ):
                    needs_fallback = True
                    continue
            parts = _layout_embedding_blocks(block, prefix, admission)
            needs_fallback = needs_fallback or not parts
            for part in parts:
                metadata[len(units)] = part
                units.append(part.text)
        if needs_fallback:
            text = figure.body if figure else page.text or "\n".join(fallback_text[number])
            fallback = _pdf_text_units(text)
            units.extend(unit for unit in fallback if admission.fits(prefix + unit))
        if figure:
            for unit in _pdf_text_units(figure.text):
                if admission.fits(prefix + unit):
                    metadata[len(units)] = PdfLayoutBlock("figure", "", unit, (figure.region,))
                    units.append(unit)
        vectors = [("image", 0, image)]
        if units:
            prompt = tuple(prefix + unit for unit in units)
            for first, batch in _pdf_embedding_batches(prompt, admission):
                embedded = text_vectors(f"{number}:units:{first}", batch)
                vectors.extend(
                    ("unit", ordinal, vector)
                    for ordinal, vector in enumerate(embedded, start=first)
                )
        if metadata:
            store.publish_resource_page_embeddings(
                evidence_id, number, vectors, layout_blocks=metadata
            )
        else:
            store.publish_resource_page_embeddings(evidence_id, number, vectors)
