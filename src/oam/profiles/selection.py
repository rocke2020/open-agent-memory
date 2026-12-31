"""Pack selected Profile evidence within a complete-request estimate."""

import json
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from oam.db.eligibility import ELIGIBLE_UNITS
from oam.profiles.document import profile_data_support
from oam.profiles.inputs import MAX_PROMPT_UNITS, PROFILE_UNIT_FILTER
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
    inputs: list[dict[str, Any]]
    user: str
    uncovered: int
    memory_tokens: int
    input_tokens: int
    citation_replaced: bool = False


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
) -> PackedProfileRequest:
    selected: list[dict[str, Any]] = []
    model_fields = [
        {**field, "id": profile_data_support(field)[0]} if field.get("supports") else field
        for field in exact_fields
    ]

    def serialize(items: list[dict[str, Any]]) -> str:
        payload: dict[str, Any] = {
            "inputs": items,
            "exact_fields": model_fields,
            "instruction": instruction,
        }
        if response_schema is not None:
            payload["response_schema"] = response_schema
        return json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )

    def fits(items: list[dict[str, Any]], user: str) -> bool:
        memory = json.dumps(items, ensure_ascii=False, sort_keys=True, default=str)
        return (
            counter.count(memory) <= max_memory_tokens
            and counter.count(system + user) <= max_input_tokens
        )

    def try_append(prefix, item):
        proposed = serialize([*prefix, item])
        if fits([*prefix, item], proposed):
            return item, proposed
        passages = item.get("source_passages", [])
        if any("text" in p for p in passages) and not any(
            p.get("support_kind") == "resource" for p in passages
        ):
            item = {
                **item,
                "source_passages": [
                    {key: value for key, value in passage.items() if key != "text"}
                    for passage in item["source_passages"]
                ],
                "source_passage_text_omitted": True,
            }
            proposed = serialize([*prefix, item])
            if fits([*prefix, item], proposed):
                return item, proposed
        return None

    user = serialize(selected)
    if not fits(selected, user):
        raise ValueError("Profile required input exceeds request budget")
    # Hydration can omit a linked Insight. Preserve the original semantic cutoff.
    baseline = candidates[:MAX_PROMPT_UNITS]
    if distances and len(distances) > MAX_PROMPT_UNITS:
        baseline_ids = set(list(distances)[:MAX_PROMPT_UNITS])
        baseline = [item for item in candidates if item["id"] in baseline_ids]
    for item in baseline:
        if result := try_append(selected, item):
            selected.append(result[0])
            user = result[1]
    citation_replaced = False
    if selected and distances and citation_counts:
        challenger = _challenger(candidates, selected[-1]["id"], distances, citation_counts)
        if challenger and (result := try_append(selected[:-1], challenger)):
            selected[-1], user = result
            citation_replaced = True
    if not selected and not model_fields:
        raise ValueError("Profile request has no fitting supported evidence")
    memory = json.dumps(selected, ensure_ascii=False, sort_keys=True, default=str)
    return PackedProfileRequest(
        selected,
        user,
        len(baseline) - len(selected),
        counter.count(memory),
        counter.count(system + user),
        citation_replaced=citation_replaced,
    )
