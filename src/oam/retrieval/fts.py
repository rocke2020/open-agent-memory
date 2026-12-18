"""Shared English, Chinese, Japanese and Korean lexical representation."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

_HAN_RANGE = "\u3400-\u9fff"
_KANA = "ぁ-ゖァ-ヺー々ゝゞヽヾ"
_HANGUL = "가-힣ᄀ-ᇿ"
HAN = re.compile(f"[{_HAN_RANGE}]")
CJK = re.compile(f"[{_HAN_RANGE}{_KANA}{_HANGUL}]")
_KANA_CHAR = re.compile(f"[{_KANA}]")
KANA_OR_HANGUL = re.compile(f"[{_KANA}{_HANGUL}]")
_PART = re.compile(
    f"[{_HAN_RANGE}{_KANA}]+|[{_HANGUL}]+|"
    r"[A-Za-z\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f\u1e00-\u1eff0-9]+"
)
_PROTECTED_ENGLISH = frozenset({"no", "not", "before", "after", "because", "from", "to", "until"})
_CHINESE_STOP = frozenset({"的", "了", "吗", "呢", "啊", "吧", "我", "你", "您"})
_CHINESE_MODIFIERS = frozenset(
    {"不", "没", "无", "未", "非", "前", "后", "之前", "之后", "以前", "以后"}
)
_MAX_QUERY_TERMS = 64


@dataclass(frozen=True)
class IndexStreams:
    english: str
    simple: str


@dataclass(frozen=True)
class QueryTerms:
    candidates: tuple[tuple[str, str], ...]
    primary: tuple[tuple[str, str], ...]
    modifiers: tuple[tuple[str, str], ...]


def _parts(text: str):
    for part in _PART.findall(unicodedata.normalize("NFKC", text).casefold()):
        if not CJK.match(part):
            yield part, (), ()
            continue
        pairs = [part[i : i + 2] for i in range(max(1, len(part) - 1))]
        # A kanji can stand alone in a Japanese query and touch kana in the source.
        extra = HAN.findall(part) if _KANA_CHAR.search(part) else ()
        yield part, pairs, extra


def separate_matches(text: str, words: set[str]) -> bool:
    """Count distinct starts of matching runs, keeping overlapping CJK pairs together."""
    starts: set[str] = set()
    for part, pairs, _ in _parts(text):
        matched = False
        for word in pairs or (part,):
            if not matched and word in words:
                starts.add(word)
                if len(starts) > 1:
                    return True
            matched = word in words
    return False


def index_streams(text: str) -> IndexStreams:
    """Route each original source field once; retain query stop words in evidence."""
    english: list[str] = []
    simple: list[str] = []
    for part, pairs, extra in _parts(text):
        if pairs:
            simple.extend(pairs)
            simple.extend(extra)
        elif any(character.isdigit() for character in part):
            simple.append(part)
        else:
            english.append(part)
            if part in _PROTECTED_ENGLISH:
                simple.append(part)
    return IndexStreams(" ".join(english), " ".join(simple))


def query_terms(
    text: str, *, prioritized_names: Sequence[str] = (), max_terms: int | None = _MAX_QUERY_TERMS
) -> QueryTerms:
    """Keep search expansions in OR candidates and primary terms in full-match ranking."""
    expansions: list[tuple[str, str]] = []
    primary: list[tuple[str, str]] = []
    modifiers: list[tuple[str, str]] = []
    for part, pairs, extra in _parts(text):
        if pairs:
            if part in _CHINESE_STOP:
                continue
            if part in _CHINESE_MODIFIERS:
                modifiers.append(("simple", part))
                continue
            primary.extend(("simple", word) for word in pairs)
            expansions.extend(("simple", word) for word in extra)
        elif any(character.isdigit() for character in part):
            primary.append(("simple", part))
        elif part in _PROTECTED_ENGLISH:
            modifiers.append(("simple", part))
        else:
            primary.append(("english", part))
    preferred = {
        term for name in prioritized_names for term in query_terms(name, max_terms=None).candidates
    }

    def bounded(terms: list[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
        distinct = dict.fromkeys(terms)
        ordered = sorted(distinct, key=lambda term: term not in preferred)
        return tuple(ordered)[:max_terms]

    # Keep every retained primary term searchable before spending slots on optional kanji.
    required = bounded(primary)
    candidates = required
    if expansions:
        candidates = tuple(dict.fromkeys((*required, *expansions)))[:max_terms]
    return QueryTerms(candidates, required, bounded(modifiers))
