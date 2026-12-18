"""Leave nested assistant retellings of prior user details in the source passage."""

import re
from itertools import combinations

from oam.contracts.evidence import EvidenceMessage, MessageRole
from oam.indexing.entity_names import whole_source_mention
from oam.indexing.extraction import Fact, FactExtraction
from oam.text_boundaries import punctuation_ends

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def _recap_pair(short: Fact, long: Fact, history: dict[str, dict]) -> bool:
    if not long.quote.startswith(short.quote) or short.quote == long.quote:
        return False
    ends, _ = punctuation_ends(long.quote)
    if len(long.quote.splitlines()) != 1 or (ends and ends[0] < len(long.quote)):
        return False

    # Require the same grounded mentions at the same source locations. A shared
    # spelling, a shared model handle or a high embedding score is insufficient.
    anchors = short.entity_mentions or ()
    mentions = long.entity_mentions or ()
    if any(
        m.decision != "same"
        or m.reference_id not in history
        or not m.reference_name_id
        or not m.span
        for m in anchors
    ):
        return False
    if len({m.reference_id for m in anchors}) < 2:
        return False
    if set(anchors) != {m for m in mentions if m.decision != "new"}:
        return False
    # A second mention in the extension may introduce another actor or action.
    tail = long.quote[len(short.quote) :]
    if any(m.different_from for m in mentions) or any(
        whole_source_mention(tail, m.name) for m in anchors
    ):
        return False
    # A newly tagged topic already mentioned by the user about the same
    # participant can be an inference, even if the quote itself is verbatim.
    details = {m.name for m in mentions if m.decision == "new"}
    if not details or not all(
        whole_source_mention(tail, name) and whole_source_mention(long.text, name)
        for name in details
    ):
        return False
    # A name inside the object of a sentence cannot establish its subject.
    # Require the same leading participant in the quote and both claims.
    subjects = {
        m.reference_name_id
        for m in anchors
        if whole_source_mention(short.text, m.name)
        and whole_source_mention(long.text, m.name)
        and all(text.lstrip().startswith(m.name) for text in (short.quote, short.text, long.text))
        # A reformulated result about the same participant can describe new
        # work. Omit only when the quoted extension repeats the predicate.
        and (predicate := long.text.partition(m.name)[2].strip().rstrip(".!?。！？"))
        and predicate in tail
    }
    texts = [
        ref["text"]
        for ref in history.values()
        if any(n.get("name_id") in subjects for n in ref.get("entities", ()))
    ]
    if set(_NUMBER.findall(long.quote)) - set(_NUMBER.findall(" ".join(texts))):
        return False
    return all(any(whole_source_mention(text, name) for text in texts) for name in details)


def select_assistant_facts(
    result: FactExtraction, owners: dict[str | None, EvidenceMessage], references: list[dict]
) -> FactExtraction:
    if len(result.facts) < 2 or not references or result.outcome != "facts":
        return result
    history = {
        r["id"]: r for r in references if r.get("role") == "user" and not r.get("text_truncated")
    }
    if len(history) < 2:
        return result
    protected = {i for f in result.facts for i in (*f.updates, *f.caused_by)}
    protected.update(d.output_index for d in result.entity_omissions)
    candidates = [
        f
        for f in result.facts
        if (owner := owners.get(f.passage_id))
        and owner.role == MessageRole.ASSISTANT
        and not owner.temporal_annotations
        and f.category == "fact"
        and f.entity_mentions
        and f.output_index not in protected
        and not (
            f.annotations
            or f.updates
            or f.caused_by
            or f.related_existing_ids
            or f.entity_aliases
            or f.entity_references
        )
    ]
    removed: set[int] = set()
    for short, long in combinations(sorted(candidates, key=lambda f: len(f.quote)), 2):
        if short.passage_id != long.passage_id or not _recap_pair(short, long, history):
            continue
        # Never orphan a later local identity or a distinctness constraint.
        pair = {short.output_index, long.output_index}
        handles = {m.object for f in (short, long) for m in f.entity_mentions or ()}
        if any(
            any(a.object in handles for a in f.entity_aliases)
            or any(
                handles.intersection((m.object, *m.different_from)) for m in f.entity_mentions or ()
            )
            for f in result.facts
            if f.output_index not in pair
        ):
            continue
        removed.update(pair)
    if not removed:
        return result
    facts = tuple(f for f in result.facts if f.output_index not in removed)
    return result.model_copy(
        update={
            "facts": facts,
            "outcome": "facts" if facts else "no_facts",
            "entity_candidates": tuple(
                c for c in result.entity_candidates if int(c["output_index"]) not in removed
            ),
        }
    )
