"""Deterministic context rendering shared by recall and recorded replay."""

import json
import time
from collections import Counter
from datetime import UTC, datetime
from itertools import combinations
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from oam.config import TokenizerConfig
from oam.quotes import unique_quote
from oam.text_boundaries import punctuation_ends
from oam.tokens import (
    estimate_units,
    estimated_tokens,
    resolve_counter,
)

CONTEXT_TOKENIZER = "o200k_base"
_CONTEXT_COUNTER = resolve_counter(TokenizerConfig(type=CONTEXT_TOKENIZER))
ORIGINAL_KINDS = frozenset({"passage", "resource_passage"})
OPTIONAL_REPLACEMENT_CHECKS = 8


def context_token_count(text: str) -> int:
    """Count complete recall strings with the cached local context vocabulary."""
    return _CONTEXT_COUNTER.count(text)


def render_context(items: list[dict]) -> str:
    """Render compact references within conservative standalone packing costs."""
    return _ContextRenderer().render(items)[0]


class _ContextRenderer:
    """Reuse immutable item blocks only within one packing operation."""

    def __init__(self):
        self.blocks = {}

    def _block(self, key, render, *args):
        if key not in self.blocks:
            text = render(*args)
            self.blocks[key] = (text, estimate_units(text))
        return self.blocks[key]

    def render(self, items, *, original_times=None):
        references = {item["unit_id"]: str(index) for index, item in enumerate(items, 1)}
        sources = {}
        for item in items:
            for citation in item["citations"]:
                if isinstance(source := citation.get("source_id"), str):
                    sources.setdefault(source, f"S{len(sources) + 1}")
        blocks, compact_blocks, compact_specs = [], [], []
        time_counts = {}
        first_times = {}
        for group in _source_groups(items):
            passage = group[-1] if len(group) > 1 and group[-1]["kind"] == "passage" else None
            source_id = passage["unit_id"] if passage is not None else None
            ordered = [passage, *group[:-1]] if passage is not None else group
            for item in ordered:
                fact_source = source_id if item["kind"] == "fact" else None
                owner = passage if fact_source else None
                blocks.append(
                    self._block(("full", id(item), fact_source), render_item, item, fact_source)
                )
                citations = [
                    *item["citations"],
                    *(
                        witness["citation"]
                        for path in item.get("paths", ())
                        for witness in path.get("alias_witnesses", ())
                    ),
                ]
                labels = tuple(
                    sources.get(source)
                    if isinstance(source := citation.get("source_id"), str)
                    else None
                    for citation in citations
                )
                key = (
                    "compact",
                    id(item),
                    references[item["unit_id"]],
                    id(owner),
                    references.get(fact_source),
                    labels,
                )
                compact_blocks.append(
                    self._block(key, _render_compact_item, item, references, sources, owner)
                )
                time_text = None
                if item["time_evidence"] and not (
                    owner and item["time_evidence"] == owner["time_evidence"]
                ):
                    time_text = self._block(
                        ("time", id(item)),
                        lambda item=item: _render_time(item["time_evidence"], compact=True),
                    )[0]
                    # Formatting must never turn different evidence into a shared label.
                    evidence = (original_times or {}).get(item["unit_id"], item["time_evidence"])
                    if first_times.setdefault(time_text, evidence) != evidence:
                        first_times[time_text] = None
                    time_counts[time_text] = time_counts.get(time_text, 0) + 1
                compact_specs.append((key, item, owner, time_text))
        # Preserve the formatting choice for recorded replay. These additive units
        # choose presentation only; live admission counts the complete BPE string.
        separators = max(0, len(blocks) - 1) * 2
        legacy_units = sum(units for _, units in blocks) + separators
        compact_units = sum(units for _, units in compact_blocks) + separators
        chosen, units = (
            (compact_blocks, compact_units)
            if compact_units <= legacy_units
            else (blocks, legacy_units)
        )
        baseline = "\n\n".join(text for text, _ in chosen)
        time_references = {
            text: f"T{index}"
            for index, text in enumerate(
                (text for text, count in time_counts.items() if count > 1 and first_times[text]), 1
            )
        }
        if not time_references:
            return baseline, units
        legend = "\n".join(
            f"Time {reference}: {text.removeprefix('Time: ')}"
            for text, reference in time_references.items()
        )
        shared_blocks = []
        for key, item, owner, time_text in compact_specs:
            reference = time_references.get(time_text)
            shared_blocks.append(
                self._block(
                    (*key, reference),
                    _render_compact_item,
                    item,
                    references,
                    sources,
                    owner,
                    reference,
                )
                if reference
                else self.blocks[key]
            )
        shared = legend + "\n\n" + "\n\n".join(text for text, _ in shared_blocks)
        if context_token_count(shared) < context_token_count(baseline):
            return shared, estimate_units(legend) + 2 + sum(
                cost for _, cost in shared_blocks
            ) + separators
        return baseline, units


def _render_compact_item(item, references, sources, passage, time_reference=None):
    header = f"[{references[item['unit_id']]}] {item['kind']} {item['origin']}" + _text_marker(item)
    inherited_time = bool(
        passage and item["time_evidence"] and item["time_evidence"] == passage["time_evidence"]
    )
    if passage:
        header += f" source=[{references[passage['unit_id']]}]"
    if inherited_time:
        header += " time=source"
    rendered = header + "\n" + item["text"]
    if passage is None:
        rendered += "\n" + _item_citations(item, sources)
    if item["time_evidence"] and not inherited_time:
        rendered += "\n" + (
            f"Time: {time_reference}"
            if time_reference
            else _render_time(item["time_evidence"], compact=True)
        )
    return rendered + _render_aliases(item, sources)


def render_item(item: dict, source_id: str | None = None) -> str:
    reference = f"Source: [{source_id}]" if source_id is not None else _item_citations(item)
    marker = _text_marker(item)
    rendered = (
        f"[{item['unit_id']}] {item['kind']} {item['origin']}{marker}\n{item['text']}\n{reference}"
    )
    if item["time_evidence"]:
        rendered += "\n" + _render_time(item["time_evidence"])
    return rendered + _render_aliases(item)


def _text_marker(item: dict) -> str:
    marker = " native_truncated=true" if item.get("truncated") else ""
    if excerpt := item.get("excerpt"):
        marker += f" excerpt={excerpt['start']}:{excerpt['end']}/{excerpt['original_length']}"
    return marker


def _render_aliases(item: dict, sources: dict | None = None) -> str:
    rendered = ""
    witnesses = {}
    for path in item.get("paths", ()):
        for witness in path.get("alias_witnesses", ()):
            witnesses.setdefault(witness["support_id"], witness)
    for witness in witnesses.values():
        rendered += (
            f"\nAlias: {witness['quote']!r} ({_render_citations([witness['citation']], sources)})"
        )
    return rendered


def has_exact_support(item: dict) -> bool:
    return any(
        c.get("support_kind") in ("resource", "request", "statement")
        for c in item.get("citations", ())
    )


def _item_citations(item, sources=None):
    if has_exact_support(item):
        # Preserve every required quote even for a compact Insight. Keep actual
        # document identities so the reader can distinguish repeated references.
        return _render_citations(item["citations"])
    if item.get("citation_mode") == "references" and item["kind"] == "insight":
        count = len(item["citations"])
        positions = "1" if count == 1 else f"1–{count}"
        return f"Citations: {item['insight_id']}@{item['insight_revision']} [{positions}]"
    return _render_citations(item["citations"], sources)


def _render_citations(citations: list[dict], sources: dict | None = None) -> str:
    chat = []
    for citation in citations:
        locator = citation.get("span", citation)
        if citation.get("support_kind") == "resource":
            location = {
                key: locator[key]
                for key in ("page", "block", "start", "end", "region")
                if key in locator
            }
            chat.append(
                f"{citation['source_id']}@{citation['source_version']} resource "
                f"chunk:{citation['passage_id']} parse:{locator['parse_revision']} "
                f"{json.dumps(location, ensure_ascii=False, sort_keys=True)} "
                f"quote:{locator['quote']!r}"
            )
            continue
        if (
            not isinstance(locator, dict)
            or not isinstance(citation.get("source_id"), str)
            or type(citation.get("source_version")) is not int
            or not isinstance(locator.get("message_id"), str)
            or not isinstance(locator.get("role"), str)
            or ("span" in citation and not isinstance(locator.get("quote"), str))
        ):
            break
        source_id = (sources or {}).get(citation["source_id"], citation["source_id"])
        reference = (
            f"{source_id}@{citation['source_version']} "
            f"{locator['role']} message:{locator['message_id']}"
        )
        if "span" not in citation and isinstance(citation.get("passage_id"), str):
            reference += f" chunk:{citation['passage_id']}"
            if "passage_index" in locator:
                reference += f" index:{locator['passage_index']}"
        if "span" in citation:
            reference += f" quote:{locator['quote']!r}"
        chat.append(reference)
    if len(chat) == len(citations):
        return "Source: " + "; ".join(chat)
    return "Citations: " + json.dumps(
        citations, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _generated_bounds(entry: dict) -> tuple[datetime, datetime, ZoneInfo] | None:
    """Separate the quoted time from the search bounds inferred by extraction."""
    detail = entry.get("detail")
    if (
        set(entry) != {"role", "range", "detail"}
        or not isinstance(detail, dict)
        or set(detail) != {"start", "end", "role", "origin", "quote", "reference_timezone"}
        or detail["origin"] != "generative_extraction"
        or detail["role"] != entry["role"]
        or entry["role"] not in ("event", "date_reference")
        or not all(isinstance(v, str) and v for v in detail.values())
    ):
        return None

    # Omit the duplicate UTC rendering only when both instants and bounds agree.
    def stored_time(value: datetime) -> str:
        stamp = value.astimezone(UTC).isoformat(" ").removesuffix("+00:00")
        return (stamp.rstrip("0") if value.microsecond else stamp) + "+00"

    try:
        start = datetime.fromisoformat(detail["start"])
        end = datetime.fromisoformat(detail["end"])
        if start.tzinfo is None or end.tzinfo is None or start > end:
            return None
        close = "]" if start == end else ")"
        if entry["range"] != f'["{stored_time(start)}","{stored_time(end)}"{close}':
            return None
        zone = ZoneInfo(detail["reference_timezone"])
        return start, end, zone
    except (ValueError, OverflowError, ZoneInfoNotFoundError):
        return None


def _generated_time(entry: dict) -> str | None:
    bounds = _generated_bounds(entry)
    if bounds is None:
        return None
    start, end, zone = bounds
    if start != end:
        return None
    try:
        local = start.astimezone(zone)
    except (ValueError, OverflowError):
        return None
    if start.utcoffset() == end.utcoffset() == local.utcoffset():
        return None
    point = local.isoformat()
    detail = entry["detail"]
    return (
        f"{entry['role']} source_quote={detail['quote']!r} "
        f"normalized_search_interval=[{point},{point}] "
        f"reference_timezone={_time_value(detail['reference_timezone'])} "
        f"origin={detail['origin']}"
    )


def _dated_event(entry: dict, when: datetime, quote: str) -> dict:
    bounds = _generated_bounds(entry)
    if bounds is None or entry["role"] != "event":
        return entry
    detail = entry["detail"]
    if not unique_quote(quote, detail["quote"]):
        return entry
    start, end, zone = bounds
    try:
        first = start.astimezone(zone)
        last = end.astimezone(zone)
        report = when.astimezone(zone).date()
    except (ValueError, OverflowError):
        return entry
    # Some zones turn the clock back at midnight. Only the first midnight
    # bounds a complete calendar day.
    if (
        first.fold
        or last.fold
        or first.time() != last.time()
        or first.time() != datetime.min.time()
    ):
        return entry
    a, b = first.date(), last.date()
    if a <= report < b:
        return entry
    if (b - a).days == 1:
        label = {"inferred_date": a.isoformat()}
    elif a.day == b.day == 1 and 12 * (b.year - a.year) + b.month - a.month == 1:
        label = {"inferred_month": a.isoformat()[:7]}
    else:
        return entry
    return dict(
        role="event",
        source_quote=detail["quote"],
        **label,
        reported_on=report.isoformat(),
        reference_timezone=detail["reference_timezone"],
        origin=detail["origin"],
    )


def report_calendar(items: list[dict], context: str, tokens: int) -> tuple[str, int]:
    """Disambiguate dates on leading evidence only after selection and budgeting."""
    if not items or items[0]["kind"] not in ("fact", "passage"):
        return context, tokens
    group = _source_groups(items)[0]
    source = group[-1]
    if len(group) < 2 or not _whole_user_passage(source):
        return context, tokens
    when = mentioned_time(source)
    if when is None:
        return context, tokens
    changed = {}
    for fact in group[:-1]:
        if fact["time_evidence"] == source["time_evidence"] or not supported_user_original(
            fact, {source["unit_id"]: source}
        ):
            continue
        quote = fact["citations"][0]["span"]["quote"]
        entries = [_dated_event(t, when, quote) for t in fact["time_evidence"]]
        if entries != fact["time_evidence"] and entries != source["time_evidence"]:
            changed[fact["unit_id"]] = dict(fact, time_evidence=entries)
    if changed:
        rendered, _ = _ContextRenderer().render(
            [changed.get(item["unit_id"], item) for item in items],
            original_times={f["unit_id"]: f["time_evidence"] for f in group[:-1]},
        )
        size = context_token_count(rendered)
        if size <= tokens:
            return rendered, size
    return context, tokens


def _render_time(entries: list[dict], *, compact: bool = False) -> str:
    if any(
        not isinstance(entry, dict) or not isinstance(entry.get("role"), str) for entry in entries
    ):
        return "Time: " + json.dumps(
            entries, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
    parts = []
    for entry in entries:
        if compact and set(entry) == {"role", "at"}:
            parts.append(f"{entry['role']}={_time_value(entry['at'], utc=True)}")
        elif "detail" in entry and (generated := _generated_time(entry)):
            parts.append(generated)
        else:
            parts.append(
                " ".join(
                    [
                        entry["role"],
                        *(
                            f"{key}={_time_value(value, utc=compact and key == 'at')}"
                            for key, value in entry.items()
                            if key != "role"
                        ),
                    ]
                )
            )
    return "Time: " + "; ".join(parts)


def _time_value(value: object, *, utc: bool = False) -> str:
    if utc and isinstance(value, str) and value.endswith("+00:00"):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            pass
        else:
            if parsed.tzinfo is not None and parsed.utcoffset().total_seconds() == 0:
                value = value[:-6] + "Z"
    if isinstance(value, str) and not any(ch.isspace() or ch == ";" for ch in value):
        return value
    return repr(value)


def _source_groups(items: list[dict]) -> list[list[dict]]:
    """Associate selected facts and originals without changing their text or metadata."""
    passages = {item["unit_id"]: item for item in items if item["kind"] == "passage"}
    fact_sources = {
        item["unit_id"]: source
        for item in items
        if (source := _supported_passage_id(item, passages)) is not None
    }
    groups: dict[str, list[dict]] = {}
    for item in items:
        key = fact_sources.get(item["unit_id"], item["unit_id"])
        groups.setdefault(key, []).append(item)
    return [sorted(group, key=lambda item: item["kind"] == "passage") for group in groups.values()]


def _supported_passage_id(item: dict, passages: dict[str, dict]) -> str | None:
    if item["kind"] != "fact" or not item["citations"]:
        return None
    passage_ids = {citation.get("passage_id") for citation in item["citations"]}
    if len(passage_ids) != 1:
        return None
    passage = passages.get(next(iter(passage_ids)))
    if passage is None or passage.get("excerpt") or len(passage["citations"]) != 1:
        return None
    locator = passage["citations"][0]
    identity = (
        "source_id",
        "source_version",
        "message_id",
        "message_index",
        "role",
        "passage_index",
    )
    if any(locator.get(key) is None for key in identity):
        return None
    for citation in item["citations"]:
        span = citation.get("span", {})
        if any(citation.get(key) != locator[key] for key in ("source_id", "source_version")):
            return None
        if any(span.get(key) != locator[key] for key in identity):
            return None
        if not unique_quote(passage["text"], span.get("quote")):
            return None
    return passage["unit_id"]


def _whole_user_passage(item: dict) -> bool:
    return (
        item["kind"] == "passage"
        and not item.get("excerpt")
        and not item.get("truncated")
        and len(item["citations"]) == 1
        and item["citations"][0].get("role") == "user"
    )


def mentioned_time(item: dict) -> datetime | None:
    """Use the source timestamp, independent of generated event dates."""
    value = None
    for entry in item["time_evidence"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("role"), str):
            return None
        if entry["role"] == "mentioned":
            if value is not None or not isinstance(entry.get("at"), str):
                return None
            try:
                value = datetime.fromisoformat(entry["at"])
            except ValueError:
                return None
    return value if value and value.tzinfo else None


def corroboration_anchor(items: list[dict], passage_id: str, limit: int) -> datetime | None:
    """Require the intact leading user source and room for one learned item."""
    if any(i["origin"] != "memory" or i["kind"] not in ("fact", "passage") for i in items):
        return None
    passages = sum(i["kind"] == "passage" for i in items)
    if len(items) - passages >= limit:
        return None
    for item in items:
        if item["unit_id"] == passage_id and _whole_user_passage(item):
            return mentioned_time(item)
    return None


def supported_user_original(fact: dict, passages: dict[str, dict]) -> dict | None:
    """Require a complete, uniquely supported user claim at a known mention time."""
    if (
        fact["origin"] != "memory"
        or fact.get("truncated")
        or len(fact["citations"]) != 1
        or not (source := _supported_passage_id(fact, passages))
        or (when := mentioned_time(fact)) is None
    ):
        return None
    original = passages[source]
    if (
        original["origin"] == "memory"
        and _whole_user_passage(original)
        and mentioned_time(original) == when
    ):
        return original
    return None


def _after_source_group(items, groups, index):
    if index + 1 == len(groups):
        return len(items)
    following = {row["unit_id"] for row in groups[index + 1]}
    return next(i for i, row in enumerate(items) if row["unit_id"] in following)


def corroborated_pair(
    items: list[dict],
    passage_id: str,
    seed_id: str | None,
    fact: dict | None,
    original: dict,
    *,
    budget: int,
    limit: int,
    supplemental: set[str],
    deadline: float,
):
    """Keep ranked results intact. Exchange at most two unranked user originals."""
    if seed_id is None:
        groups = _source_groups(items)
        anchor = next(i for i, group in enumerate(groups) if group[-1]["unit_id"] == passage_id)
        if fact is None:
            # A gated claim can supply its source, never a new graph path or witness.
            position = _after_source_group(items, groups, anchor)
        else:
            # A prior reference precedes the reminder. Keep the dated quote even
            # when there is no spare fact slot for the speaker-attributed claim.
            if not supported_user_original(fact, {original["unit_id"]: original}):
                return None
            position = _after_source_group(items, groups, anchor - 1) if anchor else 0
            passages = sum(row["kind"] == "passage" for row in items)
            if passages >= limit or time.monotonic() >= deadline:
                return None
            if len(items) - passages < limit:
                pair = [*items[:position], fact, original, *items[position:]]
                rendered = render_context(pair)
                tokens = context_token_count(rendered)
                if tokens <= budget:
                    return pair, rendered, tokens, ()
        ordered = [*items[:position], original, *items[position:]]
    else:
        if not fact or not supported_user_original(fact, {original["unit_id"]: original}):
            return None
        ordered = adjacent_graph_evidence([*items, fact, original], passage_id, seed_id)
    passages = sum(row["kind"] == "passage" for row in ordered)
    latest = [
        row["unit_id"]
        for row in reversed(items)
        if row["unit_id"] in supplemental and _whole_user_passage(row)
    ][:OPTIONAL_REPLACEMENT_CHECKS]
    renderer = _ContextRenderer()
    for count in range(max(0, passages - limit), 3):
        for removed in combinations(latest, count):
            if time.monotonic() >= deadline:
                return None
            result = [row for row in ordered if row["unit_id"] not in removed]
            rendered = renderer.render(result)[0]
            tokens = context_token_count(rendered)
            if tokens <= budget:
                return result, rendered, tokens, removed
    return None


def adjacent_graph_evidence(items: list[dict], passage_id: str, seed_id: str) -> list[dict]:
    """Keep one corroborated user pair near its source without changing admission."""
    if any(i["origin"] != "memory" or i["kind"] not in ("fact", "passage") for i in items):
        return items
    groups = _source_groups(items)
    anchor = None
    for index, group in enumerate(groups):
        source = group[-1]
        if not _whole_user_passage(source):
            continue
        if source["unit_id"] == passage_id:
            anchor = index
            continue
        # Never move a sibling claim on the strength of another fact's paths.
        if len(group) != 2 or group[0].get("truncated"):
            continue
        fact = group[0]
        relations = {
            path["relation"]
            for path in fact["paths"]
            if path["arm"] == "graph" and path["nodes"] == [seed_id, fact["unit_id"]]
        }
        if not {"entity", "semantic"} <= relations:
            continue
        if anchor is None or index == anchor + 1:
            return items
        pair = {fact["unit_id"], source["unit_id"]}
        start = _after_source_group(items, groups, anchor)
        return [
            *items[:start],
            *(row for row in items[start:] if row["unit_id"] in pair),
            *(row for row in items[start:] if row["unit_id"] not in pair),
        ]
    return items


def source_diverse_seed_order(items: list[dict]) -> list[dict]:
    """Protect the highest-ranked user fact or original from each source."""
    groups: dict[tuple, list[dict]] = {}
    for item in items:
        sources = {
            (citation.get("source_id"), citation.get("source_version"))
            for citation in item.get("citations", ())
            if isinstance(citation.get("source_id"), str)
            and type(citation.get("source_version")) is int
        }
        key = ("source", *next(iter(sources))) if len(sources) == 1 else ("unit", item["unit_id"])
        groups.setdefault(key, []).append(item)
    if len(groups) <= 1:
        return list(items)

    representatives = []
    protected = set()
    for group in groups.values():
        facts = [item for item in group if item["kind"] == "fact"]
        user_facts = [
            item
            for item in facts
            if any(
                isinstance(citation.get("span"), dict) and citation["span"].get("role") == "user"
                for citation in item["citations"]
            )
        ]
        representative = (user_facts or facts or group)[0]
        representatives.append(representative)
        protected.add(representative["unit_id"])
    return [*representatives, *(item for item in items if item["unit_id"] not in protected)]


def pack_ranked(items: list[dict], budget: int, limit: int, initial: list[dict] | None = None):
    """Pack rendered blocks for historical trace diagnostics using their original estimate."""
    chosen = list(initial or [])
    seen = {item["unit_id"] for item in chosen}
    units = sum(estimate_units(render_item(item)) + 2 for item in chosen)
    for item in items:
        if len(chosen) >= limit:
            break
        if item["unit_id"] in seen:
            continue
        cost = estimate_units(render_item(item)) + 2
        if estimated_tokens(units + cost) > budget:
            continue
        chosen.append(item)
        seen.add(item["unit_id"])
        units += cost
    return chosen


def source_window_ids(
    seed_items: list[dict], passage_locators: list[dict], *, policy: str = "l1_window"
) -> list[str]:
    """Select stable direct chunks, with adjacent user turns only for ordinary facts."""
    if policy not in {"l1_window", "l2_direct"}:
        raise ValueError("unknown source selection policy")
    direct_only = policy == "l2_direct"

    def position(row):
        return (
            row["locator"].get("message_index", float("inf")),
            row["locator"].get("passage_index", 0),
            row["unit_id"],
        )

    by_source = {}
    by_id = {}
    for row in passage_locators:
        locator = row["locator"]
        if not isinstance(locator, dict) or (
            not direct_only and type(locator.get("message_index")) is not int
        ):
            continue
        key = (row["source_id"], row["source_version"])
        by_source.setdefault(key, []).append(row)
        by_id[row["passage_id"]] = row
    for group in by_source.values():
        group.sort(key=position)

    groups = {}
    seen = set()
    for item in seed_items:
        if item["kind"] != "fact" or has_exact_support(item):
            continue
        for citation in item["citations"]:
            key = (citation.get("source_id"), citation.get("source_version"))
            index = citation.get("span", {}).get("message_index")
            if (not direct_only and type(index) is not int) or key not in by_source:
                continue
            passages = by_source[key]
            direct = by_id.get(citation.get("passage_id"))
            selected = [direct] if direct is not None and direct in passages else []
            if not direct_only:
                user_rows = [
                    row
                    for row in passages
                    if row["locator"].get("role") == "user"
                    and (direct is None or row.get("generation_id") == direct.get("generation_id"))
                ]
                before = [row for row in user_rows if row["locator"]["message_index"] < index]
                after = [row for row in user_rows if row["locator"]["message_index"] > index]
                selected.extend(before[-1:] + after[:1])
            for row in selected:
                if row["unit_id"] not in seen:
                    groups.setdefault(key, []).append(row)
                    seen.add(row["unit_id"])
    for group in groups.values():
        group.sort(key=position)
    return [
        group[index]["unit_id"]
        for index in range(max(map(len, groups.values()), default=0))
        for group in groups.values()
        if index < len(group)
    ]


def excerpt_span(
    text: str, *, max_chars: int, previous: bool, starts_message: bool
) -> tuple[int, int] | None:
    """Prefer bounded sentence spans, then clauses, without inventing passage-edge boundaries."""
    sentences, clauses = punctuation_ends(text)

    for endings in (sentences, clauses):
        edges = [0, *endings] if starts_message else endings
        if len(edges) < 2:
            continue
        pairs = (
            ((start, edges[-1]) for start in edges[:-1])
            if previous
            else ((edges[0], end) for end in reversed(edges[1:]))
        )
        for start, end in pairs:
            while start < end and text[start].isspace():
                start += 1
            while end > start and text[end - 1].isspace():
                end -= 1
            if 0 < end - start <= max_chars:
                return start, end
    return None


def source_window_excerpts(
    fact: dict, passage_locators: list[dict], originals: dict[str, dict], *, max_chars: int
) -> list[dict]:
    """Keep boundary-facing optional user text, with passage-relative character offsets."""
    if has_exact_support(fact):
        return []
    required = {
        (citation.get("source_id"), citation.get("source_version"), citation.get("passage_id"))
        for citation in fact["citations"]
    }
    selected = {}
    by_id = {row["unit_id"]: row for row in passage_locators}
    for citation in fact["citations"]:
        anchor = citation.get("span", {}).get("message_index")
        for identity in source_window_ids([{**fact, "citations": [citation]}], passage_locators):
            row = by_id[identity]
            if (
                (row["source_id"], row["source_version"], row["passage_id"]) in required
                or identity in selected
                or identity not in originals
            ):
                continue
            item = originals[identity]
            text = item["text"]
            span = excerpt_span(
                text,
                max_chars=max_chars,
                previous=row["locator"]["message_index"] < anchor,
                starts_message=row["locator"].get("passage_index") == 0,
            )
            if span is None:
                continue
            start, end = span
            if span != (0, len(text)):
                item = {
                    **item,
                    "text": text[start:end],
                    "excerpt": {"start": start, "end": end, "original_length": len(text)},
                }
            selected[identity] = item
    return list(selected.values())


def bundle_items(bundles: list[list[dict]], *, fact_source_bodies: str = "required") -> list[dict]:
    """Return the unique items required by actually admitted roots, in admission order."""
    selected = {}
    for bundle in bundles:
        for item in bundle:
            if item["unit_id"] not in selected or not item.get("excerpt"):
                selected[item["unit_id"]] = item
    if fact_source_bodies == "assistant_deduplicated":
        retained = {
            item["unit_id"]
            for item in bundle_items(bundles, fact_source_bodies="ranked_deduplicated")
        }
        required = list(selected.values())
        projected = [
            item
            for item in required
            if item["unit_id"] in retained
            or item["kind"] != "fact"
            or item["origin"] != "memory"
            or item.get("truncated")
            or not item["citations"]
            or not all(
                citation.get("span", {}).get("role") == "assistant"
                for citation in item["citations"]
            )
        ]
        if context_token_count(render_context(projected)) > context_token_count(
            render_context(required)
        ):
            return required
        return projected
    if fact_source_bodies != "ranked_deduplicated":
        return list(selected.values())
    protected = {
        item["unit_id"] for bundle in bundles if bundle[0]["kind"] == "insight" for item in bundle
    }
    originals = {
        node: item
        for node, item in selected.items()
        if item["kind"] == "passage" and not item.get("truncated")
    }
    distinct = {}
    for node, item in selected.items():
        owner = _supported_passage_id(item, originals) if node not in protected else None
        if (
            owner is not None
            and item["time_evidence"] == originals[owner]["time_evidence"]
            and not item.get("paths")
        ):
            # The renderer already places the source at this FACT's group slot.
            # Retain that relevance position when replacing the derived text.
            node, item = owner, originals[owner]
        distinct.setdefault(node, item)
    return list(distinct.values())


def _fact_support_key(item: dict, group: list[dict]) -> str | None:
    """Identify only facts with identical complete, source-qualified support."""
    if item["kind"] != "fact" or item.get("paths") or item.get("truncated"):
        return None
    citations = item.get("citations", [])
    if has_exact_support(item):
        # A second assistant's restatement adds no new support for an unchanged
        # claim. Preserve distinct subject evidence, dates and original passages.
        originals = [c for c in citations if c.get("support_kind") != "source"]
        return json.dumps([item["text"], item.get("time_evidence"), originals], sort_keys=True)
    passage_ids = {citation.get("passage_id") for citation in citations}
    passages = {
        row["unit_id"]: row
        for row in group
        if row["kind"] == "passage" and not row.get("excerpt") and not row.get("truncated")
    }
    if not citations or None in passage_ids or passage_ids != set(passages):
        return None

    def normalized(value):
        if isinstance(value, dict):
            return {
                key: normalized(part)
                for key, part in value.items()
                if key not in {"passage_id", "evidence_id"}
            }
        if isinstance(value, list):
            return [normalized(part) for part in value]
        return value

    support = sorted(
        json.dumps(
            {
                "citation": normalized(citation),
                "text": passages[citation["passage_id"]]["text"],
                "time_evidence": passages[citation["passage_id"]].get("time_evidence", []),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        for citation in citations
    )
    return json.dumps(
        [item["text"], item["origin"], item.get("time_evidence", []), support],
        sort_keys=True,
        ensure_ascii=False,
    )


def represent_group(group: list[dict], *, fact_source_bodies: str = "required") -> list[dict]:
    """Keep citation-grounded facts without forcing their full owner bodies."""
    if fact_source_bodies != "required" and group[0]["kind"] == "fact":
        return [row for row in group if row["kind"] not in ORIGINAL_KINDS]
    return group


def _resource_window(item, neighbors, consumed):
    citation = item["citations"][0]
    source = citation["source_id"], citation["source_version"]
    block = str(citation.get("block", ""))
    ordinal = block.removeprefix("text:")
    if not block.startswith("text:") or not ordinal.isdecimal():
        return None
    by_block = {
        row["citations"][0].get("block"): row
        for row in neighbors
        if row["unit_id"] not in consumed
        and len(row["citations"]) == 1
        and (row["citations"][0]["source_id"], row["citations"][0]["source_version"]) == source
        and row["time_evidence"] == item["time_evidence"]
    }
    if by_block.get(block, {}).get("unit_id") != item["unit_id"]:
        return None
    first = last = int(ordinal)
    while f"text:{first - 1}" in by_block:
        first -= 1
    while f"text:{last + 1}" in by_block:
        last += 1
    if first == last:
        return None
    members = [by_block[f"text:{index}"] for index in range(first, last + 1)]
    return _joined_resource(item, members, "\n\n".join(row["text"] for row in members))


def _joined_resource(item, members, text):
    ids = [row["unit_id"] for row in members]
    return {
        **item,
        "text": text,
        "citations": [row["citations"][0] for row in members],
        "paths": [
            *item.get("paths", ()),
            {"arm": "resource_window", "relation": "adjacent_passage", "nodes": ids},
        ],
    }


def _resource_body(members, space_before):
    parts = []
    previous = None
    for row in members:
        citation = row["citations"][0]
        # File offsets are absolute. PDF offsets restart for each figure or prose section.
        if previous is not None:
            if row["unit_id"] in space_before:
                parts.append(" ")
            elif not citation["block"].startswith("text:") and (
                "start" not in citation or previous.get("end") != citation["start"]
            ):
                parts.append("\n\n")
        parts.append(row["text"])
        previous = citation
    return "".join(parts)


def _resource_expansions(items, windows, rows):
    """Assign each extra passage to one ranked hit, keeping source order within each hit."""
    ranked = {hit["unit_id"] for hit in items}
    claimed = set(ranked)
    for hit in items:
        seed = hit["unit_id"]
        ids = windows.get(seed, ())
        if seed not in ids or claimed.issuperset(ids):
            continue
        compatible = [
            node
            for node in ids
            if node in rows and rows[node]["time_evidence"] == hit["time_evidence"]
        ]
        if hit["citations"][0].get("page"):
            # A page may have several ranked hits. Keep their positions, attaching
            # each intervening run to the preceding hit, or the first for a prefix.
            if compatible != ids:
                continue
            owner = next(node for node in ids if node in ranked)
            groups = {}
            for node in ids:
                if node in ranked:
                    owner = node
                groups.setdefault(owner, []).append(rows[node])
            yield groups
        else:
            members = [rows[node] for node in compatible if node == seed or node not in claimed]
            if len(members) > 1:
                claimed.update(compatible)
                yield {seed: members}


def expand_resource_context(items, context, tokens, windows, rows, budget, deadline, space_before):
    """Use spare tokens without displacing ranked evidence or exceeding the rendered budget."""
    expansions = list(_resource_expansions(items, windows, rows))
    if not expansions or time.monotonic() >= deadline:
        return items, context, tokens, set()

    positions = {item["unit_id"]: index for index, item in enumerate(items)}
    original = items
    renderer = _ContextRenderer()
    # The renderer keys immutable blocks by object identity, including rejected trials.
    attempts = []
    added = set()

    def admit(groups):
        nonlocal items, context, tokens
        proposed = items.copy()
        for seed, members in groups.items():
            if len(members) > 1:
                index = positions[seed]
                body = _resource_body(members, space_before)
                joined = _joined_resource(original[index], members, body)
                attempts.append(joined)
                proposed[index] = joined
        rendered = renderer.render(proposed)[0]
        size = context_token_count(rendered)
        if size > budget:
            return False
        items, context, tokens = proposed, rendered, size
        added.update(
            row["unit_id"]
            for members in groups.values()
            for row in members
            if row["unit_id"] not in positions
        )
        return True

    # A collection of short sections can fit in one render. Only compete for
    # space in rank order when the complete proposal exceeds the budget.
    if len(expansions) > 1 and admit(
        {seed: members for group in expansions for seed, members in group.items()}
    ):
        return items, context, tokens, added
    for group in expansions:
        if time.monotonic() >= deadline:
            break
        if admit(group):
            continue
        seed, members = next(iter(group.items()))
        # For text, try each neighbor independently. A PDF page stays atomic.
        if len(members) != 3 or members[1]["citations"][0].get("page"):
            continue
        if not admit({seed: members[:2]}):
            admit({seed: members[1:]})
    return items, context, tokens, added


def assemble_context(
    candidates: list[dict],
    source_passages: list[dict],
    *,
    context_max_tokens: int,
    include_chunks: bool,
    max_results: int,
    evidence_groups: list[list[dict]] | None = None,
    optional_context: dict[str, list[dict]] | None = None,
    resource_windows: dict[str, list[dict]] | None = None,
    fact_source_bodies: str = "required",
    compact_insights: bool = False,
    ranked_original_ids: frozenset[str] = frozenset(),
    shared_original_ids: frozenset[str] = frozenset(),
    related_user_fact: tuple[str, str] | None = None,
    required_changes: dict[str, set[str]] | None = None,
    deadline: float = float("inf"),
) -> tuple[list[dict], list[str], list[list[dict]], bool]:
    """Admit complete representations in root relevance order under one rendered cap."""
    groups = {group[0]["unit_id"]: group for group in evidence_groups or []}
    admitted: list[list[dict]] = []
    selected: list[dict] = []
    omissions: list[str] = []
    considered: set[str] = set()
    candidate_ids = {item["unit_id"] for item in candidates}
    optional_ids: set[str] = set()
    fact_support_keys: set[str] = set()
    consumed_resources: set[str] = set()
    # Keep attempted groups alive while the renderer caches item blocks by identity.
    attempted_resource_windows: list[dict] = []
    renderer = _ContextRenderer()
    # The renderer caches by object identity, so keep even omitted compact roots alive.
    compact_roots = {
        key: group[0]
        if has_exact_support(group[0])
        else {**group[0], "citation_mode": "references"}
        for key, group in groups.items()
        if compact_insights and group[0]["kind"] == "insight" and group[0]["citations"]
    }

    def selection(bundles):
        tentative = bundle_items(bundles)
        originals = sum(row["kind"] in ORIGINAL_KINDS for row in tentative)
        pools_fit = originals <= max_results and len(tentative) - originals <= max_results
        # Reserve pool slots before deduplication, so removal of a source-owning
        # root cannot revive more FACTs than the configured pool permits.
        if fact_source_bodies == "ranked_deduplicated":
            tentative = bundle_items(bundles, fact_source_bodies=fact_source_bodies)
        if required_changes:
            # A correction ranked first can still exceed the budget. Do not
            # admit its earlier assertion alone, even as an optional original.
            visible = {row["unit_id"] for row in tentative}
            if any(not required_changes[k] <= visible for k in required_changes.keys() & visible):
                return tentative, pools_fit, False
        tokens_fit = (
            pools_fit and context_token_count(renderer.render(tentative)[0]) <= context_max_tokens
        )
        return tentative, pools_fit, tokens_fit

    for item in [*candidates, *(source_passages if fact_source_bodies == "required" else [])]:
        identity = item["unit_id"]
        if (
            identity in considered
            or identity in consumed_resources
            or (identity in optional_ids and identity not in candidate_ids)
        ):
            continue
        considered.add(identity)
        if item["kind"] in ORIGINAL_KINDS:
            if not include_chunks:
                continue
            if resource_windows and item["kind"] == "resource_passage" and item["citations"]:
                window = _resource_window(
                    item, resource_windows.get(identity, []), consumed_resources
                )
                if window is not None:
                    attempted_resource_windows.append(window)
                    tentative, pools_fit, tokens_fit = selection([*admitted, [window]])
                    if pools_fit and tokens_fit:
                        admitted.append([window])
                        selected = tentative
                        consumed_resources.update(window["paths"][-1]["nodes"])
                        continue
            group = [item]
        else:
            group = groups.get(identity)
            if group is None:
                omissions.append(identity)
                continue
        support_key = _fact_support_key(item, group)
        if support_key is not None and support_key in fact_support_keys:
            continue
        if identity in compact_roots:
            # Reserve the cited summary at its rank before expanding support.
            representation = [compact_roots[identity]]
        else:
            representation = [
                row
                for row in represent_group(group, fact_source_bodies=fact_source_bodies)
                if include_chunks or row["kind"] not in ORIGINAL_KINDS
            ]
        tentative, pools_fit, tokens_fit = selection([*admitted, representation])
        if not pools_fit or not tokens_fit:
            omissions.append(identity)
            continue
        admitted.append(representation)
        if resource_windows and item["kind"] == "resource_passage":
            consumed_resources.add(identity)
        if support_key is not None:
            fact_support_keys.add(support_key)
        selected = tentative
        if item["kind"] == "fact" and include_chunks and fact_source_bodies == "required":
            selected_by_id = {row["unit_id"]: row for row in selected}
            for neighbor in (optional_context or {}).get(identity, []):
                current = selected_by_id.get(neighbor["unit_id"])
                if current is not None and ("excerpt" not in current or "excerpt" in neighbor):
                    continue
                tentative, pools_fit, tokens_fit = selection([*admitted, [neighbor]])
                if pools_fit and tokens_fit:
                    admitted.append([neighbor])
                    selected = tentative
                    selected_by_id[neighbor["unit_id"]] = neighbor
                    optional_ids.add(neighbor["unit_id"])
    for index, admitted_group in enumerate(admitted):
        identity = admitted_group[0]["unit_id"]
        if identity not in compact_roots:
            continue
        detail = [
            row for row in groups[identity] if include_chunks or row["kind"] not in ORIGINAL_KINDS
        ]
        expanded = admitted.copy()
        expanded[index] = detail
        tentative, _, fits = selection(expanded)
        if fits:
            admitted[index] = detail
            selected = tentative
            continue
        # Attach each supporting fact with its requested originals, in evidence relevance order.
        passages = {
            row["citations"][0].get("passage_id", row["unit_id"]): row
            for row in detail
            if row["kind"] == "passage" and row["citations"]
        }
        for fact in detail[1:]:
            if time.monotonic() >= deadline:
                break
            if fact["kind"] != "fact":
                continue
            required = (
                dict.fromkeys(c["passage_id"] for c in fact["citations"])
                if include_chunks and not has_exact_support(fact)
                else {}
            )
            if any(key not in passages for key in required):
                continue
            expanded[index] = [*admitted[index], fact, *(passages[key] for key in required)]
            tentative, _, fits = selection(expanded)
            if fits:
                admitted[index] = expanded[index]
                selected = tentative
    if (
        not optional_ids
        or fact_source_bodies != "required"
        or (not ranked_original_ids and not shared_original_ids and related_user_fact is None)
    ):
        return selected, omissions, admitted, False

    ranks = {item["unit_id"]: rank for rank, item in enumerate(candidates)}

    def exchange(target, max_slots, cutoff) -> bool:
        nonlocal selected, omissions, admitted
        # An optional singleton must disappear completely without touching a ranked root.
        target_ids = {row["unit_id"] for row in target}
        occurrences = Counter(row["unit_id"] for group in admitted for row in group)
        replaceable = optional_ids - ranks.keys() - target_ids
        slots = [
            index
            for index, group in enumerate(admitted)
            if len(group) == 1
            and (unit_id := group[0]["unit_id"]) in replaceable
            and occurrences[unit_id] == 1
        ]
        target_rank = ranks[target[0]["unit_id"]]
        next_root = next(
            (
                i
                for i, group in enumerate(admitted)
                if ranks.get(group[0]["unit_id"], -1) > target_rank
            ),
            len(admitted),
        )
        latest = tuple(reversed(slots[-OPTIONAL_REPLACEMENT_CHECKS:]))
        for count in range(1, max_slots + 1):
            for removed in combinations(latest, count):
                if time.monotonic() >= cutoff:
                    return False
                proposed = [group for i, group in enumerate(admitted) if i not in removed]
                proposed.insert(next_root - sum(i < next_root for i in removed), target)
                items, _, tokens_fit = selection(proposed)
                if tokens_fit:
                    omissions = [unit_id for unit_id in omissions if unit_id not in target_ids]
                    omissions.extend(admitted[i][0]["unit_id"] for i in removed)
                    selected, admitted = items, proposed
                    return True
        return False

    selected_ids = {item["unit_id"] for item in selected}
    # Prefer a common source before the ordinary ranked fallback. Both share one slot.
    missing = set(omissions) - selected_ids
    for eligible in (shared_original_ids, ranked_original_ids - shared_original_ids):
        targets = eligible & missing
        if not targets:
            continue
        target = next(
            (
                item
                for item in candidates
                if item["unit_id"] in targets
                and item["kind"] == "passage"
                and item["origin"] == "memory"
                and any(citation.get("role") == "user" for citation in item["citations"])
            ),
            None,
        )
        if target is not None and exchange([target], 1, deadline):
            break
    if related_user_fact is not None:
        seed_id, target_id = related_user_fact
        seed = next(
            (group[0] for group in admitted if group[0]["unit_id"] == seed_id),
            None,
        )
        related = groups.get(target_id)
        if (
            seed is not None
            and seed["kind"] == "fact"
            and target_id in omissions
            and not any(item["unit_id"] == target_id for item in selected)
            and related
            and related[0]["kind"] == "fact"
            and len(related) > 1
            and all(row["kind"] == "passage" for row in related[1:])
        ):
            target_fact = related[0]
            citations = target_fact["citations"]
            seed_sources = {
                (c["source_id"], c["source_version"], c["passage_id"]) for c in seed["citations"]
            }
            if (
                citations
                and all(
                    citation["span"].get("role") == "user"
                    and (citation["source_id"], citation["source_version"], citation["passage_id"])
                    not in seed_sources
                    for citation in citations
                )
                and _fact_support_key(target_fact, related) not in fact_support_keys
            ):
                exchange(related, 2, deadline)
    return selected, omissions, admitted, False


def extend_resource_evidence(items, candidates, budget, max_results):
    """Append ranked source passages while preserving every admitted evidence item."""
    extended = list(items)
    seen_ids = {item["unit_id"] for item in items}
    originals = sum(item["kind"] in ORIGINAL_KINDS for item in items)
    citations = [
        citation
        for item in items
        if item["kind"] == "resource_passage"
        for citation in item["citations"]
    ]
    renderer = _ContextRenderer()
    context = renderer.render(extended)[0]
    tokens = context_token_count(context)
    for candidate in candidates:
        if originals >= max_results:
            break
        if (
            candidate["kind"] != "resource_passage"
            or candidate["origin"] != "evidence"
            or candidate["unit_id"] in seen_ids
            or any(citation in citations for citation in candidate["citations"])
        ):
            continue
        proposed = renderer.render([*extended, candidate])[0]
        proposed_tokens = context_token_count(proposed)
        if proposed_tokens <= budget:
            extended.append(candidate)
            citations.extend(candidate["citations"])
            seen_ids.add(candidate["unit_id"])
            context, tokens = proposed, proposed_tokens
            originals += 1
    return extended, context, tokens
