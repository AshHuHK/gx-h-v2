"""Versioned canonical JSON validation and UTF-8 serialization for newly declared GX objects.

Design invariants:
- Applies ONLY to newly published GX structured JSON objects that opt into this contract.
  External/raw imports and historical artifacts retain their original bytes and digests untouched.
- Rejects duplicate JSON object keys recursively at all nesting depths on parse and rejects
  non-finite numbers (`NaN`, `Infinity`, `-Infinity`, and overflow literals like `1e400`) recursively.
- Encodes using `domain.ids.canonical_json(doc).encode('utf-8')` with NO trailing newline:
  object key order and insignificant whitespace normalize identically, while array ordering,
  numeric types (`1` vs `1.0`), duplicate array items, and meaningful fields remain untouched.
- Never globally sorts arrays, never rounds floats, never silently drops fields or fills defaults.
- `exclude_display_keys` strips ONLY explicitly named **top-level** display-only metadata keys
  (nested keys are never stripped); passing a bare string/bytes is rejected to prevent accidental
  character-by-character iteration.
"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Iterable, Mapping

from ..domain import ids
from ..errors import SchemaInvalid

CANONICAL_JSON_VERSION = "gx.canonical_json/1"
MAX_SEMANTIC_KEY_LEN = 256


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise SchemaInvalid(
                f"Duplicate JSON key {key!r} is not allowed in canonical GX objects",
                details={"reason": "duplicate_json_key", "field": key},
            )
        out[key] = value
    return out


def _reject_non_finite_constant(token: str) -> Any:
    raise SchemaInvalid(
        f"Non-finite JSON constant {token!r} is not allowed in canonical GX objects",
        details={"reason": "non_finite_json_number"},
    )


def validate_canonical_json_value(value: Any, *, path: str = "$") -> None:
    """Validate that `value` contains only finite JSON-native values with string object keys."""
    if value is None or isinstance(value, (bool, str)):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SchemaInvalid(
                f"Non-finite number at {path} is not allowed in canonical GX objects",
                details={"reason": "non_finite_json_number", "field": path},
            )
        return
    if isinstance(value, list):
        for idx, item in enumerate(value):
            validate_canonical_json_value(item, path=f"{path}[{idx}]")
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise SchemaInvalid(
                    f"JSON object key at {path} must be a string, got {type(k).__name__}",
                    details={"reason": "invalid_parameter", "field": path},
                )
            validate_canonical_json_value(v, path=f"{path}.{k}")
        return
    raise SchemaInvalid(
        f"Unsupported JSON value type {type(value).__name__} at {path}",
        details={"reason": "invalid_parameter", "field": path},
    )


def parse_strict_json(raw: str | bytes, *, require_object: bool = True) -> Any:
    """Parse UTF-8 JSON strictly, rejecting duplicate object keys and non-finite constants."""
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
    if not isinstance(text, str):
        raise SchemaInvalid(
            "Canonical JSON input must be UTF-8 text or bytes",
            details={"reason": "invalid_parameter"},
        )
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite_constant,
        )
    except SchemaInvalid:
        raise
    except (ValueError, UnicodeDecodeError) as exc:
        raise SchemaInvalid(
            f"Malformed JSON document: {exc}",
            details={"reason": "invalid_parameter"},
        ) from exc
    if require_object and not isinstance(parsed, dict):
        raise SchemaInvalid(
            "Canonical GX structured object must be a JSON object",
            details={"reason": "invalid_parameter"},
        )
    validate_canonical_json_value(parsed)
    return parsed


def canonical_json_bytes(
    value: Any,
    *,
    exclude_display_keys: Iterable[str] = (),
    require_object: bool = True,
) -> bytes:
    """Return exact canonical UTF-8 bytes (no trailing newline) for a validated GX JSON object."""
    if isinstance(value, (str, bytes, bytearray)):
        doc = parse_strict_json(value, require_object=require_object)
    else:
        if require_object and not isinstance(value, Mapping):
            raise SchemaInvalid(
                "Canonical GX structured object must be a JSON object",
                details={"reason": "invalid_parameter"},
            )
        doc = dict(value) if isinstance(value, Mapping) else value
        validate_canonical_json_value(doc)

    if isinstance(exclude_display_keys, (str, bytes, bytearray)):
        raise SchemaInvalid(
            "exclude_display_keys must be a sequence/set of key names, not a bare string or bytes",
            details={"reason": "invalid_parameter", "field": "exclude_display_keys"},
        )
    excluded: set[str] = set()
    for item in exclude_display_keys or ():
        if not isinstance(item, str) or not item.strip():
            raise SchemaInvalid(
                "Each entry in exclude_display_keys must be a nonempty string",
                details={"reason": "invalid_parameter", "field": "exclude_display_keys"},
            )
        excluded.add(item)
    if excluded and isinstance(doc, dict):
        doc = {k: v for k, v in doc.items() if k not in excluded}

    return ids.canonical_json(doc).encode("utf-8")


def canonical_json_sha256(
    value: Any,
    *,
    exclude_display_keys: Iterable[str] = (),
    require_object: bool = True,
) -> tuple[bytes, str]:
    """Return `(canonical_utf8_bytes, sha256_hex)` for a validated GX JSON object."""
    payload = canonical_json_bytes(
        value,
        exclude_display_keys=exclude_display_keys,
        require_object=require_object,
    )
    return payload, hashlib.sha256(payload).hexdigest()


__all__ = [
    "CANONICAL_JSON_VERSION",
    "MAX_SEMANTIC_KEY_LEN",
    "canonical_json_bytes",
    "canonical_json_sha256",
    "parse_strict_json",
    "validate_canonical_json_value",
]
