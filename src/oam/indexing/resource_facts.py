"""Ground each assisted finding against an eligible speaker and offered original passages."""

from __future__ import annotations

from collections import Counter
from importlib.resources import files

from oam.indexing.extraction import (
    ExtractionDiagnostic,
    ExtractionError,
    Fact,
    FactExtraction,
    ResourceSupport,
    SubjectDecision,
    SubjectSupport,
    _generate_json,
    indexing_input_system,
    model_input_tokens,
)
from oam.models.runtime import Usage
from oam.quotes import unique_quote

SYSTEM = files("oam.indexing").joinpath("resource-extraction-prompt.txt").read_text("utf-8")


def validate_findings(
    output, user, reply, passages, prior, usage: Usage, *, incomplete=False
) -> FactExtraction:
    rows = output.get("facts")
    subjects = output.get("subjects")
    if (
        not isinstance(rows, list)
        or not isinstance(subjects, list)
        or not isinstance(output.get("actions", []), list)
    ):
        raise ExtractionError("invalid Resource verification", usage=usage, retryable=True)
    offered = {p["passage_id"]: p for p in passages}
    sources = {p["source_id"] for p in passages}
    counts = Counter(
        row["source_id"]
        for row in subjects
        if isinstance(row, dict) and isinstance(row.get("source_id"), str)
    )
    decisions = {}
    for raw in subjects:
        try:
            decision = SubjectDecision.model_validate(raw)
        except ValueError:
            continue
        key = decision.source_id
        if key not in sources or counts[key] != 1 or not decision.quote.strip():
            continue
        if decision.status == "prior":
            old = prior.get(key)
            if not old or old["quote"] != decision.quote or old["scope"] != decision.scope:
                continue
        elif incomplete:
            # The model cannot disambiguate "this report" against unseen documents.
            continue
        elif not unique_quote(user["content"], decision.quote):
            continue
        decisions[key] = decision

    diagnostics = []
    if incomplete:
        diagnostics.append(
            ExtractionDiagnostic(
                output_index=0, field="resource_support", code="resource_unavailable"
            )
        )
    facts = []
    seen = set()
    for index, row in enumerate(rows):
        try:
            if (
                not isinstance(row, dict)
                or set(row) != {"quote", "text", "entailed", "resource_support"}
                or row["entailed"] is not True
                or not unique_quote(reply, row["quote"])
                or not row["quote"].strip()
                or not isinstance(row["resource_support"], list)
                or not row["resource_support"]
            ):
                raise ValueError
            verified = {}
            for selection in row["resource_support"]:
                if not isinstance(selection, dict) or set(selection) != {"passage_id", "quote"}:
                    raise ValueError
                pid, quote = selection["passage_id"], selection["quote"]
                original = offered[pid]
                if (
                    pid in verified
                    or not unique_quote(original["text"], quote)
                    or not quote.strip()
                ):
                    raise ValueError
                verified[pid] = ResourceSupport.model_validate(
                    {
                        **{k: v for k, v in original.items() if k != "text"},
                        "quote": quote,
                    }
                )
            (source,) = {item.source_id for item in verified.values()}
            subject = decisions[source]
            if subject.status == "conflict":
                raise ValueError
            speaker = prior[source] if subject.status == "prior" else user
            fact = Fact(
                output_index=index,
                text=row["text"],
                quote=row["quote"],
                subject_support=SubjectSupport(
                    message_id=speaker["message_id"], quote=subject.quote
                ),
                resource_support=tuple(verified.values()),
            )
            identity = (fact.text, tuple(sorted(verified)))
            if identity in seen:
                continue
            seen.add(identity)
            facts.append(fact)
        except (KeyError, ValueError, TypeError):
            diagnostics.append(
                ExtractionDiagnostic(
                    output_index=index, field="resource_support", code="unverified_finding"
                )
            )
    # An action is independently attributable only to the speaker. Never fall
    # back to this representation for a failed document candidate.
    blocked = [
        r["quote"] for r in rows if isinstance(r, dict) and unique_quote(reply, r.get("quote"))
    ]
    for index, action in enumerate(output.get("actions", []), start=len(rows)):
        if (
            not isinstance(action, dict)
            or set(action) != {"quote", "request", "delivered"}
            or action["delivered"] is not True
            or not unique_quote(reply, action["quote"])
            or not unique_quote(user["content"], action["request"])
            or not action["quote"].strip()
            or not action["request"].strip()
            or any(q in action["quote"] or action["quote"] in q for q in blocked)
        ):
            diagnostics.append(
                ExtractionDiagnostic(output_index=index, field="action", code="unverified_action")
            )
            continue
        blocked.append(action["quote"])
        facts.append(
            Fact(
                output_index=index,
                text="Assistant: " + action["quote"],
                quote=action["quote"],
                subject_support=SubjectSupport(
                    message_id=user["message_id"], quote=action["request"]
                ),
            )
        )
    return FactExtraction(
        outcome="partial" if diagnostics else "facts" if facts else "no_facts",
        facts=tuple(facts),
        subjects=tuple(decisions.values()),
        diagnostics=tuple(diagnostics),
        usage=usage,
    )


def extract_resource_facts(store, models, user, reply, passages, prior):
    config = store.config
    limit = config.extraction.max_facts_per_group
    system = indexing_input_system(config, "extraction", SYSTEM, None)
    offered = []
    documents = {(ref.source_id, ref.source_version) for ref in reply.resource_refs}
    envelope = {
        "user": {"message_id": user.message_id, "content": user.content},
        "assistant": {"message_id": reply.message_id, "content": reply.content},
        "resource_passages": offered,
        "referenced_document_count": len(documents),
        "prior_subjects": prior,
        "max_facts": limit,
    }
    selected = []
    for record in passages:
        offered.append(
            {k: record[k] for k in ("source_id", "source_version", "passage_id", "text")}
        )
        if model_input_tokens(system, envelope) > config.extraction.max_input_tokens:
            offered.pop()
        else:
            selected.append(record)
    if not offered:
        return None
    incomplete = documents != {(p["source_id"], p["source_version"]) for p in selected}

    def produce():
        raw, usage = _generate_json(
            models,
            "extraction",
            SYSTEM,
            envelope,
            config,
            config.model.attempt_timeout_seconds,
            max_output_tokens=None,
        )
        if sum(len(raw[k]) for k in ("facts", "actions") if isinstance(raw.get(k), list)) > limit:
            raise ExtractionError("too many Resource findings", usage=usage, retryable=True)
        return validate_findings(
            raw, envelope["user"], reply.content, selected, prior, usage, incomplete=incomplete
        )

    output = store.checkpoint(
        "extract_resource:" + reply.message_id,
        (SYSTEM, envelope, selected),
        produce,
    )
    return FactExtraction.model_validate(output)
