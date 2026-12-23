"""Selection of partial conversation matches from direct user-fact evidence."""

from collections.abc import Sequence

from oam.retrieval.repository import separate_shared_terms


def _position(citation: dict) -> tuple[str, int, int, str] | None:
    if citation.get("support_kind") in ("subject", "request"):
        return None
    locator = citation.get("span", citation)
    if not isinstance(locator, dict):
        return None
    source = citation.get("source_id", locator.get("source_id"))
    version = citation.get("source_version", locator.get("source_version"))
    index, role = locator.get("message_index"), locator.get("role")
    if (
        not isinstance(source, str)
        or not source
        or type(version) is not int
        or version < 1
        or type(index) is not int
        or index < 0
        or role not in {"user", "assistant"}
    ):
        return None
    return source, version, index, role


def matched_reply_original(
    groups: Sequence[list[dict]],
    originals: dict[str, dict],
    semantic: set[str],
    lexical: Sequence[str],
    limit: int,
) -> str | None:
    """Match one verified reply continuing an independently retrieved exchange."""
    if not lexical:
        return None
    hits = set(lexical)
    parent = None
    replies: dict[tuple[str, int, int], dict[str, list[str]]] = {}
    for group in groups:
        if len(group) != 2:
            continue
        fact, original = group
        if (
            fact["kind"] != "fact"
            or fact["origin"] != "memory"
            or original["kind"] != "passage"
            or original["origin"] != "memory"
            or fact["unit_id"] not in hits
            or original["unit_id"] not in hits
            or len(original["citations"]) != 1
        ):
            continue
        position = _position(original["citations"][0])
        if position is None:
            continue
        source, version, index, role = position
        if role == "assistant":
            by_passage = replies.setdefault((source, version, index), {})
            quote = fact["citations"][0]["span"]["quote"]
            by_passage.setdefault(original["unit_id"], []).append(quote)
        elif (
            fact["unit_id"] == lexical[0]
            and original["unit_id"] in lexical[:limit]
            and original["unit_id"] in semantic
        ):
            parent = (source, version, index)
    if parent is None:
        return None
    source, version, user_index = parent
    matches = replies.get((source, version, user_index + 1), {})
    if len(matches) != 1:
        return None
    # Adjacency alone also links topic changes. Require continuity within one
    # cited quote, without using overlap to break ties between reply fragments.
    reply, quotes = next(iter(matches.items()))
    for node in hits & semantic:
        prior = originals.get(node)
        if (
            prior
            and prior["kind"] == "passage"
            and prior["origin"] == "memory"
            and len(prior["citations"]) == 1
            and _position(prior["citations"][0]) == (source, version, user_index - 1, "assistant")
            and any(separate_shared_terms(prior["text"], quote) for quote in quotes)
        ):
            return reply
    return None


def local_evidence_ids(
    items: Sequence[dict],
    dense_facts: Sequence[dict],
    independent_ids: set[str],
    *,
    reply_fact_ids: set[str],
    reply_parent_keys: set[tuple[str, int, str]],
    lexical_seed_ids: frozenset[str] = frozenset(),
    lexical_hits: Sequence[str] = (),
) -> set[str]:
    """Filter already-eligible L0/L1 roots without changing required support."""
    witnesses, reply_witnesses, reply_original_witnesses = set(), set(), set()
    lexical_replies = set()
    for fact in dense_facts:
        if fact["kind"] != "fact" or fact.get("origin") != "memory":
            continue
        for citation in fact.get("citations", []):
            position = _position(citation)
            if position is None or position[3] != "user":
                continue
            key = position[:3]
            witnesses.add(key)
            if fact["unit_id"] in reply_fact_ids:
                reply_witnesses.add(key)
                parent = (position[0], position[1], citation.get("passage_id"))
                if parent in reply_parent_keys:
                    reply_original_witnesses.add(key)
            if fact["unit_id"] in lexical_seed_ids:
                # Only a leading fact can support a standalone lexical reply.
                passage = citation.get("passage_id")
                if isinstance(passage, str) and passage.strip() and passage in lexical_seed_ids:
                    reply_witnesses.add(key)
                    if lexical_hits and fact["unit_id"] == lexical_hits[0]:
                        lexical_replies.add(key)

    def witnessed(item: dict) -> bool:
        for citation in item.get("citations", []):
            position = _position(citation)
            if position is None:
                continue
            source, version, index, role = position
            user_index = index if role == "user" else index - 1
            key = source, version, user_index
            eligible = witnesses if role == "user" else reply_witnesses
            if role == "assistant" and item["kind"] == "passage":
                if key in lexical_replies and item["unit_id"] in lexical_hits:
                    return True
                eligible = reply_original_witnesses
            if key in eligible:
                return True
        return False

    return {
        item["unit_id"]
        for item in items
        if item["unit_id"] in independent_ids
        or item.get("origin") != "memory"
        or item["kind"] not in {"fact", "passage"}
        or witnessed(item)
    }
