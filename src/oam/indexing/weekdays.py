"""Check generated whole-day weekday references against the reporting message."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from oam.contracts.evidence import EvidenceMessage
from oam.indexing.extraction import Fact, FactExtraction

_WEEKDAY = re.compile(r"([上下])个?(?:周|星期|礼拜)([一二三四五六日天])")
_DATE = re.compile(r"\d{1,4}[-/.年月]\d{1,2}|\d+[日号]")


def resolve_weekdays(
    result: FactExtraction, owners: dict[str | None, EvidenceMessage], timezone: str | None
) -> FactExtraction:
    if not timezone or not any(f.annotations for f in result.facts):
        return result
    facts = tuple(
        _resolve_day(f, owners[f.passage_id], timezone) if f.passage_id in owners else f
        for f in result.facts
    )
    return result.model_copy(update={"facts": facts})


def _resolve_day(fact: Fact, message: EvidenceMessage, timezone: str) -> Fact:
    """Repair a current-week substitution only when the quote and date agree on weekday."""
    if not fact.annotations or message.temporal_annotations:
        return fact
    source = message.content
    matches = list(_WEEKDAY.finditer(source))
    if len(matches) != 1 or _DATE.search(source):
        return fact
    match = matches[0]
    prefix = source[: match.start()]
    if prefix.count('"') % 2 or any(
        prefix.count(a) != prefix.count(b) for a, b in ("“”", "「」", "『』", "‘’")
    ):
        return fact
    if prefix.endswith(("上", "下", "大")) or source[match.end() :].startswith(
        ("直", "起", "到", "至", "-", "—", "~", "、")
    ):
        return fact
    days = [item for item in fact.annotations if item.quote == match.group()]
    if len(days) != 1:
        return fact
    day = days[0]
    zone = ZoneInfo(timezone)
    try:
        start, end = day.start.astimezone(zone), day.end.astimezone(zone)
        report = message.event_time.astimezone(zone)
        # Use calendar days in the reference zone, including across offset changes.
        shift = timedelta(weeks=-1 if match[1] == "上" else 1)
        first, last = start + shift, end + shift
    except OverflowError:
        return fact
    weekday = "一二三四五六日".index(match[2].replace("天", "日"))
    if (
        start.time() != datetime.min.time()
        or start.fold
        or end.fold
        or end - start != timedelta(days=1)
        or start.weekday() != weekday
        or start.isocalendar()[:2] != report.isocalendar()[:2]
        or any(a is not day and a.start < day.end and day.start <= a.end for a in fact.annotations)
        or any(t.utcoffset() != t.replace(fold=1).utcoffset() for t in (first, last))
    ):
        return fact
    text = fact.text
    if match.group() in text:
        if _DATE.search(text):
            return fact
    else:
        # Never change a second date, such as the day on which the event was reported.
        old, new = start.date(), first.date()
        candidates = [
            (old.isoformat(), new.isoformat()),
            (f"{old.year}年{old.month}月{old.day}日", f"{new.year}年{new.month}月{new.day}日"),
        ]
        found = [(a, b) for a, b in candidates if a in text]
        if len(found) != 1:
            return fact
        before, after = found[0]
        if text.count(before) != 1 or not re.search(rf"(?<!\d){re.escape(before)}(?!\d)", text):
            return fact
        text = text.replace(before, after)
    fixed = day.model_copy(update={"start": first, "end": last})
    annotations = tuple(fixed if item is day else item for item in fact.annotations)
    return fact.model_copy(update={"text": text, "annotations": annotations})
