"""Identify the language of retained source text without exposing it to synthesis."""

import pycld2  # type: ignore[import-untyped]

LANGUAGE_SAMPLE_CHARS = 4096
_PART = (LANGUAGE_SAMPLE_CHARS - 2) // 3

# Read a bounded sample across long messages; short messages are read in full.
SOURCE_LANGUAGE_SAMPLE_SQL = (
    f"CASE WHEN char_length(e.content_text)<={LANGUAGE_SAMPLE_CHARS} THEN e.content_text "
    f"ELSE left(e.content_text,{_PART})||' '||"
    f"substr(e.content_text,(char_length(e.content_text)-{_PART})/2+1,{_PART})||' '||"
    f"right(e.content_text,{_PART}) END"
)


def detect_source_language(text: str | None) -> str | None:
    if not text or (text.isascii() and len(text.split()) < 2):
        return None
    try:
        reliable, _, candidates = pycld2.detect(
            text[:LANGUAGE_SAMPLE_CHARS], isPlainText=True, bestEffort=True
        )
    except pycld2.error:
        return None
    _, code, percent, _ = candidates[0]
    return code if reliable and code != "un" and percent > 50 else None
