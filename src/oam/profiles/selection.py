"""Pack selected Profile evidence within a complete-request estimate."""

import json
from dataclasses import dataclass, replace
from itertools import pairwise
from typing import Any

from oam.db.eligibility import ELIGIBLE_UNITS
from oam.profiles.document import profile_data_support
from oam.profiles.inputs import MAX_PROMPT_UNITS, PROFILE_UNIT_FILTER, REFILL_LOOKAHEAD
from oam.profiles.prompt import compact_system
from oam.tokens import TokenCounter

PROFILE_PURPOSE = (
    "Current information about the user: identity, background, relationships, "
    "enduring preferences and useful personal context."
)


MAX_CITATION_DISTANCE_GAP = 0.01
MIN_CITED_TRACES = 2
CITATION_COUNT_CAP = 3


def rank_profile_candidates(
    connection, vector: tuple[float, ...], limit: int, *, candidate_ids: list[str] | None = None
) -> dict[str, float]:
    """Return cosine distances in semantic order, retaining the deterministic ID tie break."""
    candidate_filter = " AND unit_id = ANY(%s)" if candidate_ids is not None else ""
    params: tuple[Any, ...] = (json.dumps(vector),)
    if candidate_ids is not None:
        params += (candidate_ids,)
    return dict(
        connection.execute(
            f"WITH eligible AS NOT MATERIALIZED ({ELIGIBLE_UNITS}) "
            "SELECT unit_id, embedding <=> %s::vector AS distance FROM eligible u "
            f"WHERE {PROFILE_UNIT_FILTER} "
            f"{candidate_filter} ORDER BY distance, unit_id LIMIT %s",
            (*params, limit),
        ).fetchall()
    )


def _challenger(
    candidates: list[dict[str, Any]],
    last_id: str,
    distances: dict[str, float],
    counts: dict[str, int],
) -> dict[str, Any] | None:
    for current, next_id in pairwise(distances):
        if current != last_id:
            continue
        uses = min(counts.get(next_id, 0), CITATION_COUNT_CAP)
        gap = distances[next_id] - distances[last_id]
        if (
            0 <= gap <= MAX_CITATION_DISTANCE_GAP
            and uses >= MIN_CITED_TRACES
            and uses > counts.get(last_id, 0)
        ):
            return next((item for item in candidates if item["id"] == next_id), None)
        break
    return None


@dataclass(frozen=True)
class PackedProfileRequest:
    # Full citable records, including facts nested only in the serialized user message.
    inputs: list[dict[str, Any]]
    user: str
    uncovered: int
    memory_tokens: int
    input_tokens: int
    citation_replaced: bool = False
    grouped_facts: int = 0
    refilled: int = 0
    packing_fallback: str | None = None


def _serialize(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _compact_inputs(items: list[dict], truncated_memory_ids: set[str]) -> list[dict]:
    # Compare serialized records so, for example, JSON true cannot match locator 1.
    covering: dict[str, list[tuple[str, set[str]]]] = {}
    for item in items:
        if item["kind"] == "insight" and item.get("insight_id") and item.get("revision"):
            records = {_serialize(p) for p in item.get("source_passages", [])}
            for mid in item.get("support_memory_ids", []):
                covering.setdefault(mid, []).append((item["id"], records))

    def owner(fact: dict) -> str | None:
        mids = fact.get("support_memory_ids", [])
        passages = fact.get("source_passages", [])
        if (
            len(mids) != 1
            or not mids[0]
            or mids[0] in truncated_memory_ids
            or not (fact.get("text") or "").strip()
            or fact.get("text_truncated") is not False
            or fact.get("source_passages_truncated") is not False
            or not passages
            or not all(
                (p.get("text") or "").strip()
                and p.get("passage_id")
                and p.get("source_id")
                and p.get("source_version")
                and "locator" in p
                and "event_time" in p
                for p in passages
            )
        ):
            return None
        required = {_serialize(p) for p in passages}
        return next(
            (uid for uid, records in covering.get(mids[0], []) if required <= records), None
        )

    nested: dict[str, list[dict]] = {}
    result = []
    for item in items:
        parent = owner(item) if item["kind"] == "fact" else None
        if parent is None:
            result.append(item)
        else:
            nested.setdefault(parent, []).append({"id": item["id"], "text": item["text"]})
    return [
        {**item, "supporting_facts": nested[item["id"]]} if item["id"] in nested else item
        for item in result
    ]


def _matches_citations(request: PackedProfileRequest) -> bool:
    """Check one-to-one citation authority against the actual serialized message."""
    emitted = [
        (unit["id"], unit["text"])
        for item in json.loads(request.user)["inputs"]
        for unit in (item, *item.get("supporting_facts", []))
    ]
    expected = {item["id"]: item["text"] for item in request.inputs}
    return len(emitted) == len(expected) == len(request.inputs) and dict(emitted) == expected


def pack_profile_request(
    candidates: list[dict[str, Any]],
    *,
    exact_fields: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    instruction: str | None,
    system: str,
    max_input_tokens: int,
    max_memory_tokens: int,
    counter: TokenCounter,
    response_schema: dict | None = None,
    distances: dict[str, float] | None = None,
    citation_counts: dict[str, int] | None = None,
    packing: str = "standard",
    refill_candidates: list[dict] | None = None,
    truncated_memory_ids: set[str] | None = None,
) -> PackedProfileRequest:
    model_fields = [
        {**field, "id": profile_data_support(field)[0]} if field.get("supports") else field
        for field in exact_fields
    ]

    def measure(items: list[dict], prompt: str) -> PackedProfileRequest | None:
        memory = _serialize(items)
        memory_tokens = counter.count(memory)
        if memory_tokens > max_memory_tokens:
            return None
        payload: dict[str, Any] = {
            "inputs": items,
            "exact_fields": model_fields,
            "instruction": instruction,
        }
        if response_schema is not None:
            payload["response_schema"] = response_schema
        user = _serialize(payload)
        input_tokens = counter.count(prompt + user)
        if input_tokens > max_input_tokens:
            return None
        return PackedProfileRequest(items, user, 0, memory_tokens, input_tokens)

    def append(prefix: list[dict], item: dict, prompt: str) -> PackedProfileRequest | None:
        proposed = measure([*prefix, item], prompt)
        passages = item.get("source_passages", [])
        if (
            proposed is None
            and any("text" in passage for passage in passages)
            and not any(p.get("support_kind") == "resource" for p in passages)
        ):
            shorter = {
                **item,
                "source_passages": [
                    {key: value for key, value in passage.items() if key != "text"}
                    for passage in passages
                ],
                "source_passage_text_omitted": True,
            }
            proposed = measure([*prefix, shorter], prompt)
        return proposed

    # Hydration can omit a linked Insight. Preserve the original semantic cutoff.
    baseline_candidates = candidates[:MAX_PROMPT_UNITS]
    if distances and len(distances) > MAX_PROMPT_UNITS:
        baseline_ids = set(list(distances)[:MAX_PROMPT_UNITS])
        baseline_candidates = [item for item in candidates if item["id"] in baseline_ids]
    baseline = measure([], system)
    if baseline is None:
        raise ValueError("Profile required input exceeds request budget")
    for item in baseline_candidates:
        baseline = append(baseline.inputs, item, system) or baseline
    citation_replaced = False
    if baseline.inputs and distances and citation_counts:
        pool = [*candidates, *(refill_candidates or [])]
        challenger = _challenger(pool, baseline.inputs[-1]["id"], distances, citation_counts)
        if challenger and (replacement := append(baseline.inputs[:-1], challenger, system)):
            baseline = replace(replacement, citation_replaced=True)
            citation_replaced = True
    if not baseline.inputs and not model_fields:
        raise ValueError("Profile request has no fitting supported evidence")
    baseline = replace(
        baseline,
        uncovered=len(baseline_candidates) - len(baseline.inputs),
        citation_replaced=citation_replaced,
    )
    if packing == "standard" or instruction is not None or response_schema is not None:
        return baseline

    compact_items = _compact_inputs(baseline.inputs, truncated_memory_ids or set())
    grouped = len(baseline.inputs) - len(compact_items)
    if not grouped:
        return replace(baseline, packing_fallback="no_overlap")
    prompt = compact_system(system)
    measured = measure(compact_items, prompt)
    if measured is None or measured.input_tokens >= baseline.input_tokens:
        return replace(baseline, packing_fallback="budget_or_no_savings")
    compact = replace(
        measured,
        inputs=baseline.inputs,
        uncovered=baseline.uncovered,
        citation_replaced=baseline.citation_replaced,
        grouped_facts=grouped,
    )
    if not _matches_citations(compact):
        return replace(baseline, packing_fallback="citation_mismatch")
    if packing != "compact_refill":
        return compact

    # Reconsider earlier misses before looking deeper. Never regroup or shrink the prefix.
    selected = {item["id"] for item in compact.inputs}
    represented = {mid for item in compact.inputs for mid in item["support_memory_ids"]}
    additions = []
    pool = [*candidates, *(refill_candidates or [])][:REFILL_LOOKAHEAD]
    for item in pool:
        if len(compact_items) >= MAX_PROMPT_UNITS:
            break
        if item["id"] in selected or not set(item["support_memory_ids"]) - represented:
            continue
        proposed = append(compact_items, item, prompt)
        if proposed is not None:
            measured = proposed
            compact_items = proposed.inputs
            additions.append(compact_items[-1])
            selected.add(item["id"])
            represented.update(item["support_memory_ids"])
    final = replace(
        measured,
        inputs=[*compact.inputs, *additions],
        uncovered=len(pool) - len(selected),
        grouped_facts=grouped,
        refilled=len(additions),
        citation_replaced=baseline.citation_replaced,
    )
    if not _matches_citations(final):
        return replace(compact, packing_fallback="refill_citation_mismatch")
    return final
