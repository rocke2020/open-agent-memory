"""The local, non-referencing JSON Schema subset for custom Profiles."""

import hashlib
import json
import math
from decimal import Decimal
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

_KEYWORDS = {
    "type",
    "title",
    "description",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "minItems",
    "maxItems",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "enum",
    "const",
}


def _check_keywords(node: dict, depth: int = 1) -> None:
    if depth > 32:
        raise ValueError("response_schema exceeds 32 schema levels")
    if unsupported := node.keys() - _KEYWORDS:
        raise ValueError(f"Unsupported response_schema keyword: {min(unsupported)}")
    if not isinstance(node.get("additionalProperties", True), bool):
        raise ValueError("response_schema additionalProperties must be boolean")
    for child in node.get("properties", {}).values():
        if isinstance(child, dict):
            _check_keywords(child, depth + 1)
    if isinstance(node.get("items"), dict):
        _check_keywords(node["items"], depth + 1)


def normalize_json_number(value: str | float) -> int | float:
    # jsonb expands exponents to decimal digits. Use the same integer for
    # admission, persisted schemas and generated JSON comparisons.
    number = float(value)
    return int(Decimal(str(number))) if number.is_integer() else number


def _normalize_json_value(value: Any) -> Any:
    # PostgreSQL jsonb requires valid UTF-8 keys and strings without NULs.
    if isinstance(value, dict):
        return {_normalize_json_value(k): _normalize_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize_json_value(item) for item in value]
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("response_schema cannot contain a null character")
        value.encode("utf-8")
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("response_schema numbers must be finite")
        return normalize_json_number(value)
    return value


def normalize_response_schema(schema: dict[str, Any]) -> dict[str, Any]:
    if schema.get("type") != "object":
        raise ValueError("response_schema must specify type object")
    try:
        schema = _normalize_json_value(schema)
        Draft202012Validator.check_schema(schema)
        _check_keywords(schema)
    except (SchemaError, RecursionError) as exc:
        raise ValueError("Invalid response_schema") from exc
    return schema


def schema_fingerprint(schema: dict | None) -> str | None:
    if schema is None:
        return None
    return hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()


def output_error(schema: dict, body: Any) -> str | None:
    error = next(Draft202012Validator(schema).iter_errors(body), None)
    if error is None:
        return None
    # Report the failed rule and field, never the model's value or the full schema.
    path = error.json_path
    if error.validator == "required":
        required, obj = error.validator_value, error.instance
        assert isinstance(required, list) and isinstance(obj, dict)
        missing = next(key for key in required if key not in obj)
        path += f".{missing}"
    return f"Profile response_schema mismatch at {path} ({error.validator})"
