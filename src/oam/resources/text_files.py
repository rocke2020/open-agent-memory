"""Extract upload passages with offsets into the unmodified, decoded original."""

import re
from bisect import bisect_right
from collections.abc import Iterator
from pathlib import PurePosixPath

from oam.indexing.chunker import resume_chunks
from oam.resources.formats import MARKDOWN_SUFFIXES
from oam.resources.types import ParsedBlock

_ATX = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)\s*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _sections(text: str, markdown: bool) -> Iterator[tuple[int, int, str | None]]:
    start = offset = 0
    heading = None
    fence = ""
    if markdown:
        for line in text.splitlines(keepends=True):
            logical = line.removeprefix("\ufeff") if offset == 0 else line
            marker = _FENCE.match(logical.rstrip("\r\n"))
            if marker:
                value, tail = marker.groups()
                if not fence:
                    fence = value
                elif value.startswith(fence) and not tail.strip():
                    fence = ""
            elif not fence and (match := _ATX.match(logical)):
                if offset > start:
                    yield start, offset, heading
                start = offset
                heading = re.sub(r"\s+#+$", "", match[1]).strip()
            offset += len(line)
    yield start, len(text), heading


def text_file_blocks(text, filename, saved, config, *, counter, embedding_fits):
    ends = [item.end() for item in re.finditer(r"\r\n|\n|\r", text)]
    blocks, spans = [], {}
    for start, end, heading in _sections(
        text, PurePosixPath(filename.lower()).suffix in MARKDOWN_SUFFIXES
    ):
        prefix = f"file:{start}:"
        published = sorted(
            (int(key[len(prefix) :]), value)
            for key, value in saved.items()
            if key.startswith(prefix)
        )
        chunks = resume_chunks(
            text[start:end],
            [v for _, v in published],
            config,
            counter=counter,
            embedding_fits=embedding_fits,
        )
        for part in chunks:
            if not part.text.strip():
                continue
            first, last = start + part.start, start + part.end
            key = f"{prefix}{first}"
            blocks.append(ParsedBlock(key, part.text, filename, heading))
            spans[key] = {
                "filename": filename,
                "start": first,
                "end": last,
                "line_start": 1 + bisect_right(ends, first),
                "line_end": 1 + bisect_right(ends, last - 1),
            }
    return blocks, spans
