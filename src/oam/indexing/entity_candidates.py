"""Eligible name support for the bounded extraction-reference selector.

Shared lexical helpers do not make this a recall mode. Name matches propose prior
evidence; grounded per-mention continuity decides whether an identity is reused.
"""

import unicodedata
from collections import deque
from itertools import zip_longest
from typing import Any

import jieba  # type: ignore[import-untyped]
from psycopg import Connection
from psycopg.rows import dict_row

from oam.config import OAMConfig
from oam.db.entity_eligibility import ELIGIBLE_ENTITY_NAME_SUPPORT
from oam.indexing.entity_names import entity_name_key, normalize_entity_text
from oam.retrieval.fts import HAN, query_terms
from oam.retrieval.repository import _tsquery

# Bound the work per word even in long passages without punctuation.
_MAX_HAN_NAME_WORDS = 5
_QUOTE_PAIRS = {"《": "》", "〈": "〉", "「": "」", "『": "』", "“": "”", "‘": "’"}


def history_cte(history: dict | None) -> str:
    """Restrict all unit reads, including nested alias proofs, before ranking.

    Inline this view so scoped point lookups and the ANN index remain available.
    Position is source order, independent of event time and publication order.
    """
    if not history:
        return ""
    return """search_units AS NOT MATERIALIZED (
        SELECT * FROM search_units
        WHERE (source_id, source_version) <> (%(history_source)s, %(history_version)s)
           OR ((locator->>'message_index')::int, (locator->>'passage_index')::int)
                < (%(history_message)s, %(history_passage)s)
    ), """


def source_query_text(inputs: dict) -> str:
    """Use owned source text, preserving grouped order and excluding context-only text."""
    if "passages" in inputs:
        return "\n".join(passage["center"]["text"] for passage in inputs["passages"])
    if "center" in inputs:
        return inputs["center"]["text"]
    return inputs["text"]


def merge_reference_ids(candidates: list[dict], dense_ids: list[str], limit: int) -> list[str]:
    """Reserve whole Han supports, then interleave other names and dense proposals."""
    if limit <= 0:
        return []
    preferred: dict[str, None] = {}
    others: dict[str, None] = {}
    for candidate in candidates:
        name = candidate["names"][0]
        pool = preferred if name.get("whole_han") else others
        pool[name["memory_id"]] = None
    # Reserve identifying witnesses across scripts before generic activity.
    selected = list(
        dict.fromkeys(
            n["memory_id"] for c in candidates for n in c["names"] if n.get("owners", 1) > 1
        )
    )
    selected = list(dict.fromkeys([*selected, *preferred]))[:limit]
    if len(selected) == limit:
        return selected
    names = (mid for mid in others if mid not in preferred)
    dense = (mid for mid in dense_ids if mid not in preferred)
    for pair in zip_longest(names, dense):
        for memory_id in pair:
            if memory_id is not None and memory_id not in selected:
                selected.append(memory_id)
                if len(selected) == limit:
                    return selected
    return selected


def _cuts_identifier(text: str, inside: int, outside: int) -> bool:
    if not text[inside].isascii() or not 0 <= outside < len(text):
        return False
    char = text[outside]
    if char in "-.":
        beyond = 2 * outside - inside
        return 0 <= beyond < len(text) and text[beyond].isalnum()
    return not HAN.fullmatch(char) and (
        char.isalnum() or char == "_" or unicodedata.category(char).startswith("M")
    )


def _han_name_keys(text: str) -> list[str]:
    """Probe whole Han words and adjacent complete alphanumeric tokens."""
    if not HAN.search(text):
        return []
    text = unicodedata.normalize("NFKC", text)
    keys: dict[str, None] = {}
    starts: deque[int] = deque(maxlen=_MAX_HAN_NAME_WORDS)
    previous_end = -1
    for word, start, end in jieba.tokenize(text, HMM=False):
        if (
            not all(HAN.fullmatch(char) or (char.isascii() and char.isalnum()) for char in word)
            or _cuts_identifier(text, start, start - 1)
            or _cuts_identifier(text, end - 1, end)
        ):
            starts.clear()
            continue
        if start != previous_end:
            starts.clear()
        starts.append(start)
        for left in reversed(starts):
            if HAN.search(text, left, end):
                keys[normalize_entity_text(text[left:end])] = None
        previous_end = end
    return list(keys)


def _delimited_han_keys(text: str, max_bytes: int) -> list[str]:
    """Keep both delimiters when they are part of a registered name."""
    keys: dict[str, None] = {}
    for line in text.splitlines():
        stack: list[tuple[int, str]] = []
        for i, char in enumerate(line):
            if char in _QUOTE_PAIRS:
                stack.append((i, _QUOTE_PAIRS[char]))
            elif char in _QUOTE_PAIRS.values():
                if not stack or stack[-1][1] != char:
                    stack.clear()
                    continue
                start, _ = stack.pop()
                if i - start >= max_bytes or not HAN.search(line, start, i):
                    continue
                try:
                    key = entity_name_key(line[start : i + 1], max_bytes=max_bytes)
                except ValueError:
                    continue
                keys[key] = None
    return list(keys)


def eligible_entity_name_candidates(
    connection: Connection,
    config: OAMConfig,
    *,
    generation_id: str,
    text: str,
    excluded_source_id: str,
    history: dict | None = None,
) -> list[dict[str, Any]]:
    """Names rank candidates; only later source-backed references resolve identity."""
    parameters: dict[str, Any] = {
        "generation": generation_id,
        **(history or {}),
        "normalization": config.index.entity_search_rank_normalization,
        "entities": config.index.entity_resolution_candidates,
        "names": config.index.entity_search_names_per_entity,
    }
    terms = query_terms(text).candidates
    keys = _delimited_han_keys(text, config.index.entity_name_max_bytes)
    if not terms and not keys:
        return []
    if terms:
        keys.extend(_han_name_keys(text))
    query = _tsquery(terms, "||", parameters, "entity_term")
    match = f"n.lexical @@ {query}"
    parameters["source_text"] = normalize_entity_text(text)
    literal = "strpos(%(source_text)s,n.name_key)>0"
    whole_han = "false"
    if keys:
        parameters.update(han_keys=keys)
        whole_han = "n.name_key=ANY(%(han_keys)s::text[])"
        match = f"({match} OR {whole_han})"

    with connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            "WITH "
            + history_cte(history)
            + "name_support AS NOT MATERIALIZED ("
            + ELIGIBLE_ENTITY_NAME_SUPPORT
            + "), matched_names AS MATERIALIZED ("
            # For names with multiple eligible owners, favor introductions over
            # recent activity that can repeat a mistaken identity assignment.
            "SELECT n.entity_id,n.name_id,n.name_text,count(*) OVER spelling AS owners,"
            "CASE WHEN count(*) OVER spelling>1 THEN s.witness_id ELSE s.memory_id END memory_id,"
            "CASE WHEN count(*) OVER spelling>1 THEN s.witness_quote ELSE s.quote END AS quote,"
            f"{whole_han} AS whole_han,"
            f"{literal} AS direct,ts_rank_cd(n.lexical,{query},%(normalization)s) AS rank "
            "FROM entity_names n CROSS JOIN LATERAL ("
            "SELECT s.memory_id,s.quote,first_value(s.memory_id) OVER identifying AS witness_id,"
            "first_value(s.locator->>'quote') OVER identifying AS witness_quote "
            "FROM name_support s JOIN search_units w ON "
            "(w.tenant_id,w.user_id,w.memory_id,w.generation_id)="
            "(s.tenant_id,s.user_id,s.memory_id,s.generation_id) AND w.kind='fact' WHERE "
            "(s.tenant_id,s.user_id,s.entity_id,s.name_id)="
            "(n.tenant_id,n.user_id,n.entity_id,n.name_id) "
            "WINDOW identifying AS (ORDER BY (s.locator->>'role'='user') DESC NULLS LAST,"
            # A source-stated distinction is a better witness than an earlier
            # vague mention. This is a ranking hint, never an identity decision.
            r"(s.locator->>'quote' ~* '([^不]是[^。！？；]+[，,]不是|"
            r"\m(is|was|means)\M[^.!?;]+[,—]\s*not\M)') DESC NULLS LAST,"
            # Prefer a direct first-person identification over routine activity.
            "(strpos(lower(s.locator->>'quote'),lower(n.name_text)||' is my ')>0 OR "
            "strpos(s.locator->>'quote',n.name_text||'是我')>0) DESC NULLS LAST,"
            "w.mentioned_at ASC NULLS LAST,s.support_id) "
            "ORDER BY (s.locator->>'role'='user') DESC NULLS LAST,"
            "w.mentioned_at DESC NULLS LAST,s.support_id LIMIT 1) s "
            "WHERE n.tenant_id=current_setting('oam.tenant_id',true) "
            "AND n.user_id=current_setting('oam.user_id',true) "
            f"AND {match} WINDOW spelling AS (PARTITION BY n.name_key)), "
            "entities AS MATERIALIZED ("
            "SELECT entity_id,bool_or(whole_han) AS whole_han,bool_or(direct) AS direct,"
            "max(rank) AS rank "
            "FROM matched_names GROUP BY entity_id "
            "ORDER BY whole_han DESC,direct DESC,rank DESC,entity_id LIMIT %(entities)s), "
            "ranked_names AS ("
            "SELECT matched_names.*,row_number() OVER (PARTITION BY entity_id "
            "ORDER BY matched_names.whole_han DESC,matched_names.direct DESC,"
            "matched_names.rank DESC,name_id) AS name_rank "
            "FROM matched_names "
            "JOIN entities USING(entity_id)) "
            "SELECT e.entity_id,e.rank,jsonb_agg(jsonb_build_object("
            "'whole_han',n.whole_han,'owners',CASE WHEN n.direct THEN n.owners ELSE 1 END,"
            "'name_id',n.name_id,'name',n.name_text,'memory_id',n.memory_id,'quote',n.quote) "
            "ORDER BY n.name_rank) AS names FROM entities e "
            "JOIN ranked_names n USING(entity_id) WHERE n.name_rank<=%(names)s "
            "GROUP BY e.entity_id,e.whole_han,e.direct,e.rank "
            "ORDER BY e.whole_han DESC,e.direct DESC,e.rank DESC,e.entity_id",
            parameters,
        )
        return cursor.fetchall()
