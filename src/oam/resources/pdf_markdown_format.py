"""Format literal page evidence for the PDF reader's Markdown subset."""

from __future__ import annotations

import re
from collections.abc import Sequence

PDF_MARKDOWN_MAX_BYTES = 256 * 1024

_INLINE_MARKUP = re.compile(r"[\\`*_\[\]<>|~]")
_LINE_MARKUP = re.compile(r"^([ \t]*(?:\d+)?)([#+.)=-])(?=\s|[#+=-])", re.MULTILINE)


def literal_markdown(text: str) -> str:
    text = _INLINE_MARKUP.sub(r"\\\g<0>", text)
    return _LINE_MARKUP.sub(r"\1\\\2", text)


def markdown_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    def format_row(cells: Sequence[str]) -> str:
        return "| " + " | ".join(literal_markdown(cell) for cell in cells) + " |"

    return "\n".join(
        (
            format_row(headers),
            "| " + " | ".join(["---"] * len(headers)) + " |",
            *map(format_row, rows),
        )
    )
