"""Validate generated Profile text and attach eligible, readable references."""

from __future__ import annotations

import json
import re
from typing import Any

from oam.profiles.schema import normalize_json_number, output_error


class InvalidProfileDocument(ValueError):
    """Generated content violated a Profile document requirement."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise InvalidProfileDocument("Structured Profile contains a duplicate JSON key")
    return obj


def profile_data_support(field: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    support = field["supports"][0]
    identifier = f"profile_resource:{support['resource_id']}:{support['resource_version']}"
    return identifier, {
        "support_id": identifier,
        "kind": "profile_resource",
        "resource_id": support["resource_id"],
        "resource_version": support["resource_version"],
    }


def build_profile_document(
    generation: str | None,
    prompt_inputs: list[dict[str, Any]],
    exact_fields: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    instruction: str | None,
    max_content_bytes: int,
    append_exact_values: bool = True,
    response_schema: dict | None = None,
) -> dict[str, Any]:
    """Build one document while keeping support identities outside generated text."""
    try:
        if generation is None:
            parsed = {"content": "", "support_ids": []}
        elif response_schema is not None:
            parsed = json.loads(
                generation, object_pairs_hook=_unique_object, parse_float=normalize_json_number
            )
        else:
            parsed = json.loads(generation)
    except json.JSONDecodeError as exc:
        raise InvalidProfileDocument("Profile generation returned invalid JSON") from exc
    if not isinstance(parsed, dict) or set(parsed) != {"content", "support_ids"}:
        raise InvalidProfileDocument("Profile generation must contain content and support_ids")
    body, selected_ids = parsed["content"], parsed["support_ids"]
    if response_schema is not None:
        if error := output_error(response_schema, body):
            raise InvalidProfileDocument(error)
        try:
            body = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        except ValueError as exc:
            raise InvalidProfileDocument("Profile content is invalid JSON") from exc
    if not isinstance(body, str) or not isinstance(selected_ids, list):
        raise InvalidProfileDocument("Profile content or support_ids are invalid")
    selected_ids = list(selected_ids)
    body = body.strip()
    if generation is not None and append_exact_values and not body:
        raise InvalidProfileDocument("Profile generation has empty content")
    available = {item["id"]: item for item in prompt_inputs}
    resource_refs = dict(profile_data_support(field) for field in exact_fields)
    if any(
        not isinstance(identifier, str)
        or identifier not in available
        and identifier not in resource_refs
        for identifier in selected_ids
    ):
        raise InvalidProfileDocument("Profile generation cited unsupported input")
    if instruction is None:
        markers = {int(number) for number in re.findall(r"\[(\d+)\]", body)}
        if any(number < 1 or number > len(selected_ids) for number in markers):
            raise InvalidProfileDocument("Profile main content has an invalid reference marker")
        original_ids = selected_ids
        selected_ids = list(dict.fromkeys(original_ids))
        reference_numbers = {
            number: selected_ids.index(identifier) + 1
            for number, identifier in enumerate(original_ids, start=1)
        }
        body = re.sub(r"\[(\d+)\]", lambda match: f"[{reference_numbers[int(match[1])]}]", body)
    elif len(set(selected_ids)) != len(selected_ids):
        raise InvalidProfileDocument("Profile generation repeated a support")
    generated_support_count = len(selected_ids)
    if body and not selected_ids:
        raise InvalidProfileDocument("Profile generation has no eligible support")
    references = []
    for identifier in selected_ids:
        if identifier in resource_refs:
            references.append(resource_refs[identifier])
            continue
        item = available[identifier]
        passages = []
        seen_passages = set()
        for passage in item["source_passages"]:
            identity = (passage["source_id"], passage["source_version"], passage["passage_id"])
            if identity in seen_passages:
                continue
            seen_passages.add(identity)
            passages.append(
                {
                    "source_id": passage["source_id"],
                    "source_version": passage["source_version"],
                    "passage_id": passage["passage_id"],
                    "event_time": passage.get("event_time"),
                    **(
                        {"support_kind": passage["support_kind"]}
                        if "support_kind" in passage
                        else {}
                    ),
                }
            )
        if not passages:
            raise InvalidProfileDocument("Profile support has no eligible passage")
        references.append(
            {
                "support_id": identifier,
                "kind": item["kind"],
                **(
                    {
                        "revision": item["revision"],
                        "insight_id": item.get("insight_id", identifier),
                    }
                    if item["kind"] == "insight"
                    else {}
                ),
                **passages[0],
                "passages": passages,
            }
        )
    exact_lines = []
    for field in exact_fields if append_exact_values else ():
        identifier, reference = profile_data_support(field)
        if identifier not in selected_ids:
            selected_ids.append(identifier)
            references.append(reference)
        value = field["value"]
        if field["supports"][0].get("subtype") == "structured/v1":
            # Caller-defined keys and strings need lossless, single-line JSON spelling.
            label = json.dumps(field["key"], ensure_ascii=False)
            rendered = json.dumps(value, ensure_ascii=False)
        else:
            label = field["key"].replace("_", " ").capitalize()
            rendered = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        exact_lines.append(f"- {label}: {rendered} [{selected_ids.index(identifier) + 1}]")
    if instruction is None:
        if "## " in body:
            raise InvalidProfileDocument("Profile main content contains a heading")
        markers = {int(number) for number in re.findall(r"\[(\d+)\]", body)}
        if body and markers != set(range(1, generated_support_count + 1)):
            raise InvalidProfileDocument("Profile main content has an invalid reference marker")
        main = "\n\n".join(part for part in (body, "\n".join(exact_lines)) if part)
        cited = []
        for number, reference in enumerate(references, start=1):
            if reference["kind"] == "profile_resource":
                location = "Provided profile details"
            else:
                location = "; ".join(
                    f"Resource {passage['source_id']}@{passage['source_version']}"
                    if passage.get("support_kind") == "resource"
                    else f"Conversation on {passage['event_time'][:10]}"
                    if passage.get("event_time")
                    else f"Conversation {passage['source_id']}"
                    for passage in reference["passages"]
                )
            cited.append(f"{number}. {location}")
        content = f"## Main content\n\n{main or 'No supported details yet.'}\n\n## References\n\n"
        content += "\n".join(cited) if cited else "No references yet."
    else:
        if not body:
            raise InvalidProfileDocument("Profile generation has empty custom content")
        content = body
    if len(content.encode("utf-8")) > max_content_bytes:
        raise InvalidProfileDocument("Profile content exceeds the configured size limit")
    return {"content": content, "support_ids": selected_ids, "references": references}


def render_stored_profile_fields(
    sections: dict[str, list[dict[str, Any]]],
    prompt_inputs: list[dict[str, Any]],
    eligible_support_ids: set[str],
    *,
    max_content_bytes: int,
) -> dict[str, Any]:
    """Render an older stored revision without changing its values or refreshing it."""
    selected_ids: list[str] = []
    resource_references = []
    lines = []
    for section in ("main", "preferences", "experiences"):
        for field in sections.get(section, []):
            supports = field.get("supports", [])
            if not supports:
                raise ValueError("Stored Profile field has no support")
            field_ids = []
            for support in supports:
                if support.get("kind") == "profile_resource":
                    identifier, _ = profile_data_support({"supports": [support]})
                    resource_references.append({"supports": [support]})
                else:
                    identifier = support["id"]
                if identifier not in eligible_support_ids:
                    raise ValueError("Stored Profile support is no longer eligible")
                if identifier not in selected_ids:
                    selected_ids.append(identifier)
                field_ids.append(identifier)
            label = field["key"].replace("_", " ").capitalize()
            value = field["value"]
            rendered = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            qualifier = f" ({field['qualifier']})" if field.get("qualifier") else ""
            conflict = " (conflicting sources)" if field.get("state") == "conflict" else ""
            citations = " ".join(
                f"[{selected_ids.index(identifier) + 1}]" for identifier in dict.fromkeys(field_ids)
            )
            lines.append(f"- {label}: {rendered}{qualifier}{conflict} {citations}")
    document = build_profile_document(
        json.dumps({"content": "", "support_ids": selected_ids}),
        prompt_inputs,
        resource_references,
        instruction=None,
        max_content_bytes=max_content_bytes,
        append_exact_values=False,
    )
    references = document["content"].split("\n\n## References\n\n", 1)[1]
    main = "\n".join(lines)
    document["content"] = f"## Main content\n\n{main}\n\n## References\n\n{references}"
    if len(document["content"].encode("utf-8")) > max_content_bytes:
        raise ValueError("Stored Profile content exceeds the configured size limit")
    return document
