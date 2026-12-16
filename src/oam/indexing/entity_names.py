"""Lookup keys for source-supported entity names; never changes evidence text."""

import re
import unicodedata

import jieba  # type: ignore[import-untyped]


def normalize_entity_text(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def entity_name_key(name: str, *, max_bytes: int) -> str:
    key = normalize_entity_text(name)
    if not key or max(len(name.encode()), len(key.encode())) > max_bytes:
        raise ValueError("entity name is blank or exceeds its UTF-8 byte limit")
    return key


def whole_source_mention(
    content: str,
    name: str,
    quote_start: int = 0,
    quote_end: int | None = None,
    observed_names: tuple[str, ...] = (),
) -> bool:
    """Check literal mentions in original context; this does not prove identity."""
    chinese_boundaries = None
    for match in re.finditer(re.escape(name), content[quote_start:quote_end]):
        start, end = quote_start + match.start(), quote_start + match.end()
        if any(
            longer != name
            and name in longer
            and any(
                occurrence.start() <= start and end <= occurrence.end()
                for occurrence in re.finditer(re.escape(longer), content)
            )
            for longer in observed_names
        ):
            continue
        valid = True
        for edge, adjacent in ((start, start - 1), (end, end)):
            if not 0 <= adjacent < len(content):
                continue
            inside = content[start] if edge == start else content[end - 1]
            outside = content[adjacent]
            inside_han = "CJK" in unicodedata.name(inside, "")
            outside_han = "CJK" in unicodedata.name(outside, "")
            # A katakana name can directly adjoin a hiragana particle.
            # Keep prolonged sounds and combining marks inside the name.
            if unicodedata.name(inside, "").startswith("KATAKANA LETTER ") and unicodedata.name(
                outside, ""
            ).startswith("HIRAGANA LETTER "):
                continue
            if inside_han and outside_han:
                if chinese_boundaries is None:
                    chinese_boundaries = {
                        boundary
                        for _, token_start, token_end in jieba.tokenize(content, HMM=False)
                        for boundary in (token_start, token_end)
                    }
                if edge not in chinese_boundaries:
                    valid = False
                    break
            elif (
                not inside_han
                and not outside_han
                and (outside.isalnum() or outside == "_" or unicodedata.category(outside)[0] == "M")
            ):
                valid = False
                break
            if outside in "-." and not inside_han:
                beyond = adjacent - 1 if edge == start else adjacent + 1
                if 0 <= beyond < len(content) and content[beyond].isalnum():
                    valid = False
                    break
        if valid:
            return True
    return False
