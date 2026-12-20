"""Single compiled, domain-agnostic MethodContract and ordered named-input resolution.

Compiled once from verified manifest bytes (plus optional version-pinned legacy
slot compatibility declarations supplied by an external adapter). Never calls
plugin runtime hooks during compilation or catalog projection, and never allows
hooks.describe() to overwrite contract-reserved keys.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import math
import re
from typing import Any

from ..errors import SchemaInvalid
from . import manifest as manifest_mod

# Keys owned strictly by the compiled MethodContract; hooks.describe() may add
# governance or prose annotations, never overwrite any of these keys.
CONTRACT_RESERVED_KEYS: frozenset[str] = frozenset({
    "inputs",
    "input_object_types",
    "grouped_item_object_type",
    "outputs",
    "output_summary",
    "method",
    "limitations",
    "applicable_domain",
    "parameter_defaults",
    "parameter_specs",
    "input_slot_specs",
    "grouped_inputs",
})

PARAM_SPEC_TYPES: frozenset[str] = frozenset({"str", "int", "float"})
_PARAM_SPEC_FIELDS: frozenset[str] = frozenset({"type", "choices", "min", "max", "description"})
_SUMMARY_PROJECTION_FIELDS: frozenset[str] = frozenset({
    "match_schema_prefix", "copy_keys", "pluck_lists", "first_item_fields", "static_fields",
})

# Domain-agnostic object_type syntax: `<namespace>.<name>/<major>` (e.g. `meter.time_series/1`).
# Core defines syntax and major-version compatibility algebra ONLY; domain packs own vocabularies.
OBJECT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*/[1-9][0-9]*$")


def parse_object_type(value: Any, *, where: str = "object_type") -> tuple[str, str, int]:
    """Validate and parse a `<namespace>.<name>/<major>` semantic object type."""
    if not isinstance(value, str) or not OBJECT_TYPE_RE.fullmatch(value):
        raise SchemaInvalid(
            f"{where}: invalid object_type {value!r}; expected '<namespace>.<name>/<major>' (e.g. 'meter.time_series/1')",
            details={"reason": "invalid_object_type", "field": where, "value": value},
        )
    ns_name, major_s = value.rsplit("/", 1)
    namespace, name = ns_name.split(".", 1)
    return namespace, name, int(major_s)


def validate_object_type(value: Any, *, where: str = "object_type") -> str:
    """Return canonical validated object_type string or raise SchemaInvalid."""
    parse_object_type(value, where=where)
    return str(value)


def object_types_compatible(producer: str | None, consumer: str | None) -> bool | None:
    """Major-version compatibility algebra: same namespace, name, and major -> True; undeclared -> None."""
    if producer is None or consumer is None:
        return None
    return parse_object_type(producer) == parse_object_type(consumer)

HOST_RESERVED_DEPENDENCY_KEYS = frozenset({"package_content_digest_spec"})
HOST_CONTENT_DIGEST_PREFIX = "package_content_sha256:"
HOST_PYTHON_PKG_PREFIX = "python_pkg:"


def is_host_reserved_dependency_key(key: str) -> bool:
    """Return True if `key` belongs exclusively to the GX host dependency namespace."""
    if not isinstance(key, str):
        return False
    norm = key.strip()
    return (
        norm in HOST_RESERVED_DEPENDENCY_KEYS
        or norm.startswith(HOST_CONTENT_DIGEST_PREFIX)
        or norm.startswith(HOST_PYTHON_PKG_PREFIX)
    )


@dataclass(frozen=True, slots=True)
class SlotDefaultRule:
    """Version-pinned rule for an optional fixed slot whose argv token lacks '?'."""

    default_from: str | None = None
    authorized_lookup: bool = False


@dataclass(frozen=True, slots=True)
class InputSlot:
    role: str
    order: int
    required: bool
    argv_optional: bool
    default_from: str | None = None
    authorized_lookup: bool = False
    object_type: str | None = None


@dataclass(frozen=True, slots=True)
class GroupedInputSpec:
    min_count: int = 1
    max_count: int = 8
    max_total_bytes: int = 1_048_576
    max_fixed_bytes: int = 16_384
    ordered_array: bool = False
    item_object_type: str | None = None


@dataclass(frozen=True, slots=True)
class ParameterSpec:
    name: str
    required: bool
    has_default: bool
    default: Any = None
    whole_token: bool = False
    allow_negative: bool = False


@dataclass(frozen=True, slots=True)
class OutputSlot:
    name: str
    kind: str
    optional: bool = False
    object_type: str | None = None


@dataclass(frozen=True, slots=True)
class NamedInputEdge:
    """One ordered named input binding edge.

    ``origin`` distinguishes explicit caller supplies (``"explicit"``) from
    contract-derived defaults (``"default_from:<role>"``) and authorized lookups
    (``"authorized_lookup"``), eliminating value-counting heuristics.
    """

    role: str
    ref: str
    output: str | None = None
    seq: int = 0
    origin: str = "explicit"
    source_ref: str | None = None

    def as_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {"role": self.role, "ref": self.ref, "seq": self.seq}
        if self.output is not None:
            doc["output"] = self.output
        if self.origin != "explicit":
            doc["origin"] = self.origin
        if self.source_ref is not None and self.source_ref != self.ref:
            doc["source_ref"] = self.source_ref
        return doc


@dataclass(frozen=True, slots=True)
class MethodContract:
    capability_version: str
    portable_sha256: str | None
    provider: str | None
    provider_sha256: str | None
    fixed_slots: tuple[InputSlot, ...]
    grouped_inputs: GroupedInputSpec | None
    parameters: tuple[ParameterSpec, ...]
    outputs: tuple[OutputSlot, ...]
    has_custom_bind: bool = False
    has_declared_science_contract: bool = False

    @property
    def ordered_fixed_roles(self) -> tuple[str, ...]:
        return tuple(slot.role for slot in self.fixed_slots)

    @property
    def required_roles(self) -> tuple[str, ...]:
        return tuple(slot.role for slot in self.fixed_slots if slot.required)

    @property
    def optional_roles(self) -> frozenset[str]:
        return frozenset(slot.role for slot in self.fixed_slots if not slot.required)

    def slot(self, role: str) -> InputSlot | None:
        for item in self.fixed_slots:
            if item.role == role:
                return item
        return None

    def catalog_slot_specs(self) -> list[dict[str, Any]]:
        specs: list[dict[str, Any]] = []
        for slot in self.fixed_slots:
            item: dict[str, Any] = {
                "role": slot.role,
                "order": slot.order,
                "required": slot.required,
                "optional": not slot.required,
            }
            if slot.default_from is not None:
                item["default_from"] = slot.default_from
            if slot.authorized_lookup:
                item["authorized_lookup"] = True
            if slot.object_type is not None:
                item["object_type"] = slot.object_type
            specs.append(item)
        return specs

    def grouped_inputs_summary(self) -> dict[str, Any] | None:
        if self.grouped_inputs is None:
            return None
        out: dict[str, Any] = {
            "min_count": self.grouped_inputs.min_count,
            "max_count": self.grouped_inputs.max_count,
            "ordered_array": self.grouped_inputs.ordered_array,
        }
        if self.grouped_inputs.item_object_type is not None:
            out["item_object_type"] = self.grouped_inputs.item_object_type
        return out

    def output_object_types(self) -> dict[str, str]:
        return {slot.name: slot.object_type for slot in self.outputs if slot.object_type is not None}


METHOD_CONTRACT_KEY = "gx.method_contract/1"


def manifest_contract_decl(method_manifest: Mapping[str, Any]) -> Mapping[str, Any]:
    """Read signed manifest-level MethodContract options under applicable_domain['gx.method_contract/1']."""
    domain = method_manifest.get("applicable_domain")
    if isinstance(domain, Mapping):
        block = domain.get(METHOD_CONTRACT_KEY)
        if isinstance(block, Mapping):
            return block
    return {}


def manifest_inputs_json_format(method_manifest: Mapping[str, Any]) -> str:
    """Return 'ordered_array' if declared under signed applicable_domain['gx.method_contract/1'], else legacy 'object'."""
    decl = manifest_contract_decl(method_manifest)
    return "ordered_array" if decl.get("inputs_json_format") == "ordered_array" else "object"


def _manifest_slot_rules(method_manifest: Mapping[str, Any]) -> dict[str, SlotDefaultRule]:
    """Read native manifest-level slot defaults signed under applicable_domain['gx.method_contract/1']."""
    decl = manifest_contract_decl(method_manifest)
    raw = decl.get("input_slots")
    if not isinstance(raw, Mapping):
        return {}
    rules: dict[str, SlotDefaultRule] = {}
    for role, cfg in raw.items():
        if not isinstance(role, str) or not isinstance(cfg, Mapping):
            continue
        default_from = cfg.get("default_from")
        auth_lookup = cfg.get("authorized_lookup") is True
        if (isinstance(default_from, str) and default_from) or auth_lookup:
            rules[role] = SlotDefaultRule(
                default_from=default_from if isinstance(default_from, str) and default_from else None,
                authorized_lookup=auth_lookup,
            )
    return rules


def manifest_input_object_types(method_manifest: Mapping[str, Any]) -> dict[str, str]:
    """Read optional input slot semantic object_type declarations under gx.method_contract/1.input_slots."""
    decl = manifest_contract_decl(method_manifest)
    raw = decl.get("input_slots")
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, str] = {}
    for role, cfg in raw.items():
        if isinstance(role, str) and isinstance(cfg, Mapping):
            ot = cfg.get("object_type")
            if isinstance(ot, str) and OBJECT_TYPE_RE.fullmatch(ot):
                out[role] = ot
    return out


def manifest_output_object_types(method_manifest: Mapping[str, Any]) -> dict[str, str]:
    """Read optional output slot semantic object_type declarations under gx.method_contract/1.output_slots."""
    decl = manifest_contract_decl(method_manifest)
    raw = decl.get("output_slots")
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, str] = {}
    for name, cfg in raw.items():
        if isinstance(name, str) and isinstance(cfg, Mapping):
            ot = cfg.get("object_type")
            if isinstance(ot, str) and OBJECT_TYPE_RE.fullmatch(ot):
                out[name] = ot
    return out


def manifest_grouped_item_object_type(method_manifest: Mapping[str, Any]) -> str | None:
    """Read optional homogeneous grouped-input item object_type under gx.method_contract/1."""
    decl = manifest_contract_decl(method_manifest)
    ot = decl.get("grouped_item_object_type")
    if isinstance(ot, str) and OBJECT_TYPE_RE.fullmatch(ot):
        return ot
    return None


def project_input_object_types(method_or_row: Mapping[str, Any]) -> tuple[dict[str, str], str | None]:
    """Derive minimal public input object_type projection from compiled slots or manifest.

    Returns `(input_object_types, grouped_item_object_type)` containing ONLY declared semantic
    types in declared input role order. Omits undeclared roles/cards and never leaks private
    contract internals (`verifier`, `runtime_dependencies`, etc.).
    """
    if not isinstance(method_or_row, Mapping):
        return {}, None
    ordered_roles = [r for r in (method_or_row.get("inputs") or ()) if isinstance(r, str)]
    in_types: dict[str, str] = {}
    grouped_ot: str | None = None

    slot_specs = method_or_row.get("input_slot_specs")
    if isinstance(slot_specs, Sequence) and not isinstance(slot_specs, (str, bytes)):
        for slot in slot_specs:
            if not isinstance(slot, Mapping):
                continue
            role = slot.get("role")
            ot = slot.get("object_type")
            if isinstance(role, str) and isinstance(ot, str) and OBJECT_TYPE_RE.fullmatch(ot):
                in_types[role] = ot
    grouped = method_or_row.get("grouped_inputs")
    if isinstance(grouped, Mapping):
        got = grouped.get("item_object_type")
        if isinstance(got, str) and OBJECT_TYPE_RE.fullmatch(got):
            grouped_ot = got

    if not in_types:
        raw_in = manifest_input_object_types(method_or_row)
        if raw_in:
            for role in ordered_roles:
                if role in raw_in:
                    in_types[role] = raw_in[role]
            for role, ot in raw_in.items():
                if role not in in_types:
                    in_types[role] = ot
    if grouped_ot is None:
        grouped_ot = manifest_grouped_item_object_type(method_or_row)

    if not in_types:
        pre = method_or_row.get("input_object_types")
        if isinstance(pre, Mapping):
            for role, ot in pre.items():
                if isinstance(role, str) and isinstance(ot, str) and OBJECT_TYPE_RE.fullmatch(ot):
                    in_types[role] = ot
    if grouped_ot is None:
        pre_g = method_or_row.get("grouped_item_object_type")
        if isinstance(pre_g, str) and OBJECT_TYPE_RE.fullmatch(pre_g):
            grouped_ot = pre_g

    return in_types, grouped_ot


def project_output_summary(
    outputs: Sequence[Any],
    *,
    output_object_types: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Single canonical summary projection for outputs preserving declared order.

    Omits `object_type` strictly when undeclared (never backfills null on legacy bundles).
    """
    types_map = output_object_types or {}
    projected: list[dict[str, Any]] = []
    for item in outputs or ():
        if isinstance(item, Mapping):
            entry = {k: item[k] for k in ("name", "kind", "nature") if isinstance(item.get(k), str)}
            name = entry.get("name")
            ot = types_map.get(name) if isinstance(name, str) else None
            if ot is None and isinstance(item.get("object_type"), str) and OBJECT_TYPE_RE.fullmatch(item["object_type"]):
                ot = item["object_type"]
            if ot is not None:
                entry["object_type"] = ot
            projected.append(entry)
        elif isinstance(item, str):
            entry = {"name": item}
            if item in types_map:
                entry["object_type"] = types_map[item]
            projected.append(entry)
    return projected


def project_manifest_outputs(method_manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Copy manifest outputs preserving order and attaching declared output_slots object_type only when present."""
    types_map = manifest_output_object_types(method_manifest)
    raw_outputs = method_manifest.get("outputs") or ()
    if not types_map:
        return [dict(item) if isinstance(item, Mapping) else item for item in raw_outputs]
    out: list[dict[str, Any]] = []
    for item in raw_outputs:
        if isinstance(item, Mapping):
            copy_item = dict(item)
            name = copy_item.get("name")
            if isinstance(name, str) and name in types_map:
                copy_item["object_type"] = types_map[name]
            out.append(copy_item)
        else:
            out.append(item)
    return out


def manifest_runtime_dependencies_decl(method_manifest: Mapping[str, Any]) -> dict[str, Any] | None:
    """Read optional signed runtime_dependencies declaration under applicable_domain['gx.method_contract/1']."""
    decl = manifest_contract_decl(method_manifest)
    raw = decl.get("runtime_dependencies")
    if not isinstance(raw, Mapping):
        return None
    reqs = raw.get("requirements")
    cdigs = raw.get("content_digest_packages")
    src_key = raw.get("source_digest_key")
    out: dict[str, Any] = {
        "requirements": {str(k): str(v) for k, v in reqs.items()} if isinstance(reqs, Mapping) else {},
        "content_digest_packages": [str(x) for x in cdigs if isinstance(x, str) and x] if isinstance(cdigs, list) else [],
    }
    if isinstance(src_key, str) and src_key.strip():
        out["source_digest_key"] = src_key.strip()
    return out if (out["requirements"] or out["content_digest_packages"] or out.get("source_digest_key")) else None


def manifest_disable_cross_node_reuse(method_manifest: Mapping[str, Any] | None) -> bool:
    """Return True when signed `gx.method_contract/1.disable_cross_node_reuse` forbids cross-node reuse."""
    if not isinstance(method_manifest, Mapping):
        return False
    return manifest_contract_decl(method_manifest).get("disable_cross_node_reuse") is True


def manifest_verifier_decl(method_manifest: Mapping[str, Any]) -> dict[str, str | None] | None:
    """Read optional signed verifier declaration under applicable_domain['gx.method_contract/1']['verifier']."""
    decl = manifest_contract_decl(method_manifest)
    raw = decl.get("verifier")
    if raw is None:
        return None
    if isinstance(raw, str) and raw.strip():
        return {"id": raw.strip(), "digest": None}
    if isinstance(raw, Mapping):
        vid = raw.get("id")
        vdig = raw.get("digest")
        if isinstance(vid, str) and vid.strip():
            return {
                "id": vid.strip(),
                "digest": vdig.strip() if isinstance(vdig, str) and vdig.strip() else None,
            }
    return None


def manifest_parameter_specs(method_manifest: Mapping[str, Any]) -> dict[str, dict[str, Any]] | None:
    raw = manifest_contract_decl(method_manifest).get("parameter_specs") if isinstance(method_manifest, Mapping) else None
    return dict(raw) if isinstance(raw, Mapping) else None


def manifest_summary_projection(method_manifest: Mapping[str, Any]) -> dict[str, Any] | None:
    raw = manifest_contract_decl(method_manifest).get("summary_projection") if isinstance(method_manifest, Mapping) else None
    return dict(raw) if isinstance(raw, Mapping) else None


def _is_typed_param_value(ptype: str, value: Any) -> bool:
    return (
        (ptype == "str" and type(value) is str)
        or (ptype == "int" and type(value) is int)
        or (ptype == "float" and type(value) in (int, float) and math.isfinite(value))
    )


def _choice_matches(ptype: str, value: Any, choice: Any) -> bool:
    if not (_is_typed_param_value(ptype, value) and _is_typed_param_value(ptype, choice)):
        return False
    return float(value) == float(choice) if ptype == "float" else (type(value) is type(choice) and value == choice)


def validate_declared_parameters(
    method_manifest: Mapping[str, Any],
    supplied: Mapping[str, Any],
    *,
    allow_pending_keys: Sequence[str] | frozenset[str] = (),
) -> None:
    """Validate effective parameter values against declared parameter_specs (no-op when undeclared)."""
    specs = manifest_parameter_specs(method_manifest)
    if specs is None:
        return
    cap = (
        manifest_mod.capability_version(method_manifest)
        if "capability_id" in method_manifest and "version" in method_manifest
        else str(method_manifest.get("capability_version") or "capability")
    )
    declared = set(manifest_mod.parameter_names(method_manifest)) if (isinstance(method_manifest.get("entry"), Mapping) and isinstance(method_manifest["entry"].get("argv_template"), list)) else set(specs)
    undeclared = sorted(set(supplied) - declared)
    if undeclared:
        raise SchemaInvalid(
            f"parameter(s) {undeclared} are not declared by {cap}; its template declares {sorted(declared)}",
            details={"reason": "invalid_parameter", "undeclared": undeclared, "declared": sorted(declared), "capability": cap},
        )
    pending = frozenset(allow_pending_keys)
    # Non-Mapping spec entries are already rejected at load/manifest time by method_contract_problems (loader.py:94, manifest.py:325).
    missing = [p for p in sorted(specs) if p not in pending and isinstance(specs[p], Mapping) and p not in supplied]
    if missing:
        msg = f"missing required parameter {missing[0]!r} for {cap}" if len(missing) == 1 else f"missing required parameters {missing} for {cap}"
        raise SchemaInvalid(msg, details={"reason": "invalid_parameter", "parameter": missing[0],
                                          "missing_required_parameters": missing, "capability": cap})
    for pname in sorted(specs):
        if pname in pending or not isinstance(specs[pname], Mapping):
            continue
        pspec = specs[pname]
        val, ptype = supplied[pname], pspec.get("type")
        if ptype not in PARAM_SPEC_TYPES or not _is_typed_param_value(ptype, val):
            raise SchemaInvalid(
                f"parameter {pname!r} for {cap} must be {ptype!r}, got {type(val).__name__}",
                details={"reason": "invalid_parameter", "parameter": pname, "capability": cap, "expected_type": ptype},
            )
        if "choices" in pspec and not any(_choice_matches(ptype, val, c) for c in pspec["choices"]):
            raise SchemaInvalid(
                f"parameter {pname!r} for {cap} must be one of {list(pspec['choices'])}, got {val!r}",
                details={"reason": "invalid_parameter", "parameter": pname, "capability": cap, "choices": list(pspec["choices"])},
            )
        if "min" in pspec and val < pspec["min"]:
            raise SchemaInvalid(
                f"parameter {pname!r} for {cap} must be >= {pspec['min']}, got {val!r}",
                details={"reason": "invalid_parameter", "parameter": pname, "capability": cap, "min": pspec["min"]},
            )
        if "max" in pspec and val > pspec["max"]:
            raise SchemaInvalid(
                f"parameter {pname!r} for {cap} must be <= {pspec['max']}, got {val!r}",
                details={"reason": "invalid_parameter", "parameter": pname, "capability": cap, "max": pspec["max"]},
            )


def project_parameter_specs(manifest_or_row: Mapping[str, Any]) -> dict[str, dict[str, Any]] | None:
    """Project stable public parameter signatures (idempotent across _public_card re-reads)."""
    if not isinstance(manifest_or_row, Mapping):
        return None
    specs = manifest_parameter_specs(manifest_or_row) if "entry" in manifest_or_row else None
    from_manifest = specs is not None
    source = specs if from_manifest else manifest_or_row.get("parameter_specs")
    if not isinstance(source, Mapping):
        return None
    defaults = manifest_or_row.get("parameter_defaults") if isinstance(manifest_or_row.get("parameter_defaults"), Mapping) else {}
    if from_manifest and (set(manifest_mod.parameter_names(manifest_or_row)) != set(source) or (not source and defaults)):
        return None
    if not source:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for pname in sorted(source):
        ps = source[pname]
        if not isinstance(ps, Mapping) or ps.get("type") not in PARAM_SPEC_TYPES or (from_manifest and (set(ps) - _PARAM_SPEC_FIELDS)):
            return None
        has_def = (pname in defaults) if from_manifest else ("default" in ps)
        item: dict[str, Any] = {"type": ps["type"], "required": (not has_def) if from_manifest else bool(ps.get("required", not has_def))}
        if has_def:
            item["default"] = defaults[pname] if from_manifest else ps["default"]
        for k in ("choices", "min", "max", "description"):
            if k in ps:
                item[k] = list(ps[k]) if k == "choices" else ps[k]
        out[pname] = item
    return out


def extract_parameter_template(spec_or_row: Mapping[str, Any] | None) -> dict[str, Any]:
    """Single shared reader over projected parameter_specs for catalog detail & recipe slices."""
    spec = spec_or_row if isinstance(spec_or_row, Mapping) else {}
    pspecs = spec.get("parameter_specs") if isinstance(spec.get("parameter_specs"), Mapping) else None
    raw_defs = spec.get("parameter_defaults") if isinstance(spec.get("parameter_defaults"), Mapping) else {}
    if pspecs is None:
        return {"state": "undeclared", "defaults": dict(raw_defs), "required_parameters": []}
    defaults = {k: v["default"] for k, v in sorted(pspecs.items()) if isinstance(v, Mapping) and "default" in v} or dict(raw_defs)
    req = [k for k, v in sorted(pspecs.items()) if isinstance(v, Mapping) and v.get("required") is True]
    return {"state": "explicit_empty" if not pspecs else ("has_required" if req else "all_defaulted"),
            "defaults": defaults, "required_parameters": req}


def apply_summary_projection(method_manifest: Mapping[str, Any], content: Any) -> Any:
    """Apply shallow 5-operation declarative JSON summary_projection (pass-through when unmatched)."""
    proj = manifest_summary_projection(method_manifest)
    if not proj or not isinstance(content, Mapping):
        return content
    prefix = proj.get("match_schema_prefix")
    if isinstance(prefix, str) and not str(content.get("schema") or "").startswith(prefix):
        return content
    out: dict[str, Any] = {k: content.get(k) for k in (proj.get("copy_keys") or ())}
    for dst, spec in (proj.get("pluck_lists") or {}).items():
        items = content.get(spec["source"])
        out[dst] = [it.get(spec["field"]) for it in (items or ()) if isinstance(it, Mapping)] if isinstance(items, list) else []
    for dst, spec in (proj.get("first_item_fields") or {}).items():
        items = content.get(spec["source"])
        out[dst] = items[0].get(spec["field"]) if isinstance(items, list) and items and isinstance(items[0], Mapping) else None
    out.update(proj.get("static_fields") or {})
    return out


def apply_bounded_display_summary(method_manifest: Mapping[str, Any], content: Any, *, display_cap: int = 8_192) -> Any:
    """3-condition guard: matched AND < original AND <= display_cap (never dumps huge raw payload or fills unknown counts with 0)."""
    orig_bytes = len(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    proj = manifest_summary_projection(method_manifest)
    prefix = proj.get("match_schema_prefix") if proj else None
    if proj and isinstance(content, Mapping) and (not isinstance(prefix, str) or str(content.get("schema") or "").startswith(prefix)):
        projected = apply_summary_projection(method_manifest, content)
        proj_bytes = len(json.dumps(projected, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if proj_bytes < orig_bytes and proj_bytes <= display_cap:
            return projected
        reason = "projection_exceeds_display_cap" if proj_bytes > display_cap else "projection_not_smaller_than_original"
    else:
        reason = "summary_projection_unmatched" if proj else "no_summary_projection"
    if orig_bytes <= display_cap:
        return content
    return {"summary_projected": False, "reason": reason, "original_bytes": orig_bytes,
            "top_level_keys": sorted(str(k) for k in content)[:24] if isinstance(content, Mapping) else [],
            "read_hint": "Use gx_read_artifact(ref=..., view='index') or json_pointer for full content."}


def method_contract_problems(
    document: Mapping[str, Any],
    *,
    has_custom_bind: bool | None = None,
) -> list[str]:
    """Validate optional applicable_domain['gx.method_contract/1'] at bundle admission / plugin verification."""
    if not isinstance(document, Mapping):
        return []
    found: list[str] = []
    locations: list[tuple[str, Any]] = []
    top_domain = document.get("applicable_domain")
    if isinstance(top_domain, Mapping) and METHOD_CONTRACT_KEY in top_domain:
        locations.append((f"applicable_domain.{METHOD_CONTRACT_KEY}", top_domain[METHOD_CONTRACT_KEY]))
    card = document.get("method_card")
    if isinstance(card, Mapping):
        card_domain = card.get("applicable_domain")
        if isinstance(card_domain, Mapping) and METHOD_CONTRACT_KEY in card_domain:
            found.append(
                f"method_card.applicable_domain.{METHOD_CONTRACT_KEY}: declare method contract at manifest applicable_domain, not method_card"
            )
    if not locations:
        return found
    entry = document.get("entry")
    argv = entry.get("argv_template") if isinstance(entry, Mapping) else None
    if not isinstance(argv, list) or not all(isinstance(token, str) for token in argv):
        return [*found, f"applicable_domain.{METHOD_CONTRACT_KEY}: resolving input roles requires manifest.entry.argv_template (array of strings)"]
    roles = set(manifest_mod.ordered_input_roles(document))
    declared_output_names = {
        item["name"]
        for item in (document.get("outputs") or ())
        if isinstance(item, Mapping) and isinstance(item.get("name"), str)
    }
    allowed_keys = {
        "input_slots",
        "output_slots",
        "grouped_item_object_type",
        "inputs_json_format",
        "verifier",
        "runtime_dependencies",
        "disable_cross_node_reuse",
        "parameter_specs",
        "summary_projection",
    }
    for path, block in locations:
        if not isinstance(block, Mapping):
            found.append(f"{path}: expected an object")
            continue
        for unknown in sorted(set(block) - allowed_keys):
            found.append(f"{path}.{unknown}: unknown field")
        if "disable_cross_node_reuse" in block and type(block["disable_cross_node_reuse"]) is not bool:
            found.append(f"{path}.disable_cross_node_reuse: expected a boolean")
        if "inputs_json_format" in block:
            fmt = block["inputs_json_format"]
            if fmt not in ("object", "ordered_array"):
                found.append(f"{path}.inputs_json_format: expected 'object' or 'ordered_array', got {fmt!r}")
        if "grouped_item_object_type" in block:
            got = block["grouped_item_object_type"]
            if "{inputs.json}" not in argv:
                found.append(f"{path}.grouped_item_object_type: requires '{{inputs.json}}' in argv_template")
            if not isinstance(got, str) or not OBJECT_TYPE_RE.fullmatch(got):
                found.append(
                    f"{path}.grouped_item_object_type: invalid object_type {got!r}; expected '<namespace>.<name>/<major>'"
                )
        if "input_slots" in block:
            slots = block["input_slots"]
            if not isinstance(slots, Mapping):
                found.append(f"{path}.input_slots: expected an object")
            else:
                for role, cfg in slots.items():
                    if not isinstance(role, str) or role not in roles:
                        found.append(f"{path}.input_slots.{role}: unknown input role")
                        continue
                    if not isinstance(cfg, Mapping):
                        found.append(f"{path}.input_slots.{role}: expected an object")
                        continue
                    for extra in sorted(set(cfg) - {"default_from", "authorized_lookup", "object_type"}):
                        found.append(f"{path}.input_slots.{role}.{extra}: unknown field")
                    if "default_from" in cfg:
                        src = cfg["default_from"]
                        if not isinstance(src, str) or src not in roles or src == role:
                            found.append(f"{path}.input_slots.{role}.default_from: must reference another declared input role")
                    if "authorized_lookup" in cfg:
                        auth = cfg["authorized_lookup"]
                        if type(auth) is not bool:
                            found.append(f"{path}.input_slots.{role}.authorized_lookup: expected a boolean")
                        elif auth and has_custom_bind is False:
                            found.append(f"{path}.input_slots.{role}.authorized_lookup: requires a plugin bind hook")
                    if "object_type" in cfg:
                        ot = cfg["object_type"]
                        if not isinstance(ot, str) or not OBJECT_TYPE_RE.fullmatch(ot):
                            found.append(
                                f"{path}.input_slots.{role}.object_type: invalid object_type {ot!r}; expected '<namespace>.<name>/<major>'"
                            )
        if "output_slots" in block:
            out_slots = block["output_slots"]
            if not isinstance(out_slots, Mapping):
                found.append(f"{path}.output_slots: expected an object")
            else:
                for oname, ocfg in out_slots.items():
                    if not isinstance(oname, str) or oname not in declared_output_names:
                        found.append(f"{path}.output_slots.{oname}: unknown output name")
                        continue
                    if not isinstance(ocfg, Mapping):
                        found.append(f"{path}.output_slots.{oname}: expected an object")
                        continue
                    for extra in sorted(set(ocfg) - {"object_type"}):
                        found.append(f"{path}.output_slots.{oname}.{extra}: unknown field")
                    if "object_type" in ocfg:
                        ot = ocfg["object_type"]
                        if not isinstance(ot, str) or not OBJECT_TYPE_RE.fullmatch(ot):
                            found.append(
                                f"{path}.output_slots.{oname}.object_type: invalid object_type {ot!r}; expected '<namespace>.<name>/<major>'"
                            )
        if "verifier" in block:
            raw_v = block["verifier"]
            if isinstance(raw_v, str):
                if not raw_v.strip():
                    found.append(f"{path}.verifier: verifier id must be non-empty")
            elif isinstance(raw_v, Mapping):
                for extra in sorted(set(raw_v) - {"id", "digest"}):
                    found.append(f"{path}.verifier.{extra}: unknown field")
                vid = raw_v.get("id")
                if not isinstance(vid, str) or not vid.strip():
                    found.append(f"{path}.verifier.id: verifier id must be a non-empty string")
                if "digest" in raw_v:
                    vdig = raw_v["digest"]
                    if not isinstance(vdig, str) or not manifest_mod.SHA256.fullmatch(vdig):
                        found.append(f"{path}.verifier.digest: must be a 64-hex sha256 digest")
            else:
                found.append(f"{path}.verifier: expected a string or object with 'id'")
        if "runtime_dependencies" in block:
            raw_d = block["runtime_dependencies"]
            if not isinstance(raw_d, Mapping):
                found.append(f"{path}.runtime_dependencies: expected an object")
            else:
                for extra in sorted(set(raw_d) - {"requirements", "content_digest_packages", "source_digest_key"}):
                    found.append(f"{path}.runtime_dependencies.{extra}: unknown field")
                if "requirements" in raw_d:
                    reqs = raw_d["requirements"]
                    if not isinstance(reqs, Mapping) or not all(
                        isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
                        for k, v in reqs.items()
                    ):
                        found.append(f"{path}.runtime_dependencies.requirements: expected mapping of non-empty strings")
                if "content_digest_packages" in raw_d:
                    cdigs = raw_d["content_digest_packages"]
                    if not isinstance(cdigs, list) or not all(isinstance(x, str) and x.strip() for x in cdigs):
                        found.append(f"{path}.runtime_dependencies.content_digest_packages: expected list of non-empty strings")
                if "source_digest_key" in raw_d:
                    skey = raw_d["source_digest_key"]
                    if not isinstance(skey, str) or not skey.strip():
                        found.append(f"{path}.runtime_dependencies.source_digest_key: expected non-empty string")
                    elif is_host_reserved_dependency_key(skey):
                        found.append(
                            f"{path}.runtime_dependencies.source_digest_key: {skey!r} is reserved for host dependency digests"
                        )
        if "parameter_specs" in block:
            pspecs = block["parameter_specs"]
            declared_params = set(manifest_mod.parameter_names(document))
            defaults_map = document.get("parameter_defaults") if isinstance(document.get("parameter_defaults"), Mapping) else {}
            if not isinstance(pspecs, Mapping):
                found.append(f"{path}.parameter_specs: expected an object")
            else:
                if missing_params := sorted(declared_params - set(pspecs)):
                    found.append(f"{path}.parameter_specs: missing declared parameter(s) {missing_params}")
                if not pspecs and defaults_map:
                    found.append(f"{path}.parameter_specs: empty parameter_specs requires empty parameter_defaults")
                for pname, pcfg in pspecs.items():
                    pre_n = len(found)
                    if not isinstance(pname, str) or pname not in declared_params:
                        found.append(f"{path}.parameter_specs.{pname}: unknown parameter (not in argv_template)")
                        continue
                    if not isinstance(pcfg, Mapping):
                        found.append(f"{path}.parameter_specs.{pname}: expected an object")
                        continue
                    found.extend(f"{path}.parameter_specs.{pname}.{k}: unknown field" for k in sorted(set(pcfg) - _PARAM_SPEC_FIELDS))
                    ptype = pcfg.get("type")
                    if ptype not in PARAM_SPEC_TYPES:
                        found.append(f"{path}.parameter_specs.{pname}.type: must be one of {sorted(PARAM_SPEC_TYPES)}, got {ptype!r}")
                        continue
                    for b in ("min", "max"):
                        if b in pcfg and (ptype not in ("int", "float") or not _is_typed_param_value(ptype, pcfg[b])):
                            found.append(f"{path}.parameter_specs.{pname}.{b}: invalid {ptype} bound {pcfg[b]!r}")
                    if "min" in pcfg and "max" in pcfg and len(found) == pre_n and pcfg["min"] > pcfg["max"]:
                        found.append(f"{path}.parameter_specs.{pname}: min ({pcfg['min']}) > max ({pcfg['max']})")
                    if "choices" in pcfg:
                        ch = pcfg["choices"]
                        if not isinstance(ch, list) or not ch or not all(_is_typed_param_value(ptype, x) for x in ch) or len({(type(x).__name__, x) for x in ch}) != len(ch):
                            found.append(f"{path}.parameter_specs.{pname}.choices: expected non-empty list of unique {ptype}")
                        elif len(found) == pre_n and (("min" in pcfg and any(x < pcfg["min"] for x in ch)) or ("max" in pcfg and any(x > pcfg["max"] for x in ch))):
                            found.append(f"{path}.parameter_specs.{pname}.choices: choice outside [min, max]")
                    if "description" in pcfg and (type(pcfg["description"]) is not str or not pcfg["description"].strip()):
                        found.append(f"{path}.parameter_specs.{pname}.description: expected non-empty string")
                    if pname in defaults_map and len(found) == pre_n:
                        try:
                            validate_declared_parameters({"capability_version": "manifest", "applicable_domain": {METHOD_CONTRACT_KEY: {"parameter_specs": {pname: pcfg}}}}, {pname: defaults_map[pname]})
                        except SchemaInvalid as exc:
                            found.append(f"{path}.parameter_specs.{pname}: parameter_defaults invalid ({exc.message})")
        if "summary_projection" in block:
            sp = block["summary_projection"]
            if not isinstance(sp, Mapping) or not sp:
                found.append(f"{path}.summary_projection: expected a non-empty object")
            else:
                found.extend(f"{path}.summary_projection.{k}: unknown field" for k in sorted(set(sp) - _SUMMARY_PROJECTION_FIELDS))
                if "match_schema_prefix" in sp and (type(sp["match_schema_prefix"]) is not str or not sp["match_schema_prefix"].strip()):
                    found.append(f"{path}.summary_projection.match_schema_prefix: expected non-empty string")
                owners: dict[str, str] = {}
                def _claim(dk: str, src_op: str) -> None:
                    if dk in owners:
                        found.append(f"{path}.summary_projection: duplicate target key {dk!r} written by both {owners[dk]} and {src_op}")
                    else:
                        owners[dk] = src_op
                if "copy_keys" in sp:
                    if not isinstance(sp["copy_keys"], list) or not all(type(k) is str and k for k in sp["copy_keys"]) or len(sp["copy_keys"]) != len(set(sp["copy_keys"])):
                        found.append(f"{path}.summary_projection.copy_keys: expected list of distinct non-empty strings")
                    else:
                        for dk in sp["copy_keys"]:
                            _claim(dk, "copy_keys")
                for op in ("pluck_lists", "first_item_fields"):
                    if op in sp:
                        if not isinstance(sp[op], Mapping):
                            found.append(f"{path}.summary_projection.{op}: expected an object")
                        else:
                            for dk, cfg in sp[op].items():
                                if type(dk) is not str or not dk or not isinstance(cfg, Mapping) or set(cfg) != {"source", "field"} or not all(type(cfg[k]) is str and cfg[k] for k in ("source", "field")):
                                    found.append(f"{path}.summary_projection.{op}.{dk}: expected {{'source': str, 'field': str}}")
                                else:
                                    _claim(dk, op)
                if "static_fields" in sp:
                    if (
                        not isinstance(sp["static_fields"], Mapping)
                        or any(type(k) is not str or not k or (v is not None and not isinstance(v, (str, int, float, bool))) or (type(v) is float and not math.isfinite(v)) for k, v in sp["static_fields"].items())
                    ):
                        found.append(f"{path}.summary_projection.static_fields: expected mapping of scalar literals")
                    else:
                        for dk in sp["static_fields"]:
                            _claim(dk, "static_fields")
    return found


def compile_contract(
    method_manifest: Mapping[str, Any],
    *,
    capability_version: str | None = None,
    portable_sha256: str | None = None,
    provider: str | None = None,
    provider_sha256: str | None = None,
    has_custom_bind: bool = False,
    has_declared_science_contract: bool = False,
    slot_rules: Mapping[str, SlotDefaultRule] | None = None,
    declared_required_roles: Sequence[str] = (),
) -> MethodContract:
    """Compile one immutable MethodContract strictly from verified manifest + explicitly supplied rules.

    Pure and stateless: never mutates globals and never weakens roles declared required by
    ``declared_required_roles`` (e.g. a plugin's ``required_governed_roles``).
    """
    if capability_version:
        cap = capability_version
    elif "capability_id" in method_manifest and "version" in method_manifest:
        cap = manifest_mod.capability_version(method_manifest)
    else:
        cap = ""
    ordered_roles = manifest_mod.ordered_input_roles(method_manifest)
    argv_opt = manifest_mod.optional_input_roles(method_manifest)
    argv_template = list((method_manifest.get("entry") or {}).get("argv_template") or ())
    role_set = set(ordered_roles)
    required_declared = {r for r in declared_required_roles if isinstance(r, str) and r in role_set}

    # Native manifest rules take precedence over caller-supplied sealed-legacy compatibility rules;
    # neither may weaken a role explicitly declared required by the plugin.
    resolved_rules: dict[str, SlotDefaultRule] = {}
    if slot_rules:
        resolved_rules.update(slot_rules)
    resolved_rules.update(_manifest_slot_rules(method_manifest))

    input_object_types = manifest_input_object_types(method_manifest)
    output_object_types = manifest_output_object_types(method_manifest)

    fixed_slots: list[InputSlot] = []
    for idx, role in enumerate(ordered_roles):
        is_argv_opt = role in argv_opt
        rule = None if role in required_declared else resolved_rules.get(role)
        default_from = (
            rule.default_from
            if (rule and rule.default_from and rule.default_from in role_set and rule.default_from != role)
            else None
        )
        auth_lookup = bool(rule and rule.authorized_lookup)
        required = (role in required_declared) or not (is_argv_opt or default_from is not None or auth_lookup)
        fixed_slots.append(
            InputSlot(
                role=role,
                order=idx,
                required=required,
                argv_optional=is_argv_opt,
                default_from=default_from,
                authorized_lookup=auth_lookup,
                object_type=input_object_types.get(role),
            )
        )

    grouped: GroupedInputSpec | None = None
    if "{inputs.json}" in argv_template:
        ordered_array = manifest_inputs_json_format(method_manifest) == "ordered_array"
        grouped = GroupedInputSpec(
            ordered_array=ordered_array,
            item_object_type=manifest_grouped_item_object_type(method_manifest),
        )

    defaults = method_manifest.get("parameter_defaults") or {}
    params: list[ParameterSpec] = []
    for pname in manifest_mod.parameter_names(method_manifest):
        has_def = pname in defaults
        params.append(
            ParameterSpec(
                name=pname,
                required=not has_def,
                has_default=has_def,
                default=defaults.get(pname),
                whole_token=("{param." + pname + "}") in argv_template,
                allow_negative=manifest_mod.allows_negative_number(method_manifest, pname),
            )
        )

    outputs: list[OutputSlot] = []
    for out in method_manifest.get("outputs") or ():
        if isinstance(out, Mapping) and isinstance(out.get("name"), str):
            req_flag = out.get("required")
            is_opt = (not bool(req_flag)) if req_flag is not None else bool(out.get("optional", False))
            outputs.append(
                OutputSlot(
                    name=out["name"],
                    kind=str(out.get("kind") or "artifact"),
                    optional=is_opt,
                    object_type=output_object_types.get(out["name"]),
                )
            )

    return MethodContract(
        capability_version=cap,
        portable_sha256=portable_sha256,
        provider=provider,
        provider_sha256=provider_sha256,
        fixed_slots=tuple(fixed_slots),
        grouped_inputs=grouped,
        parameters=tuple(params),
        outputs=tuple(outputs),
        has_custom_bind=has_custom_bind,
        has_declared_science_contract=has_declared_science_contract,
    )


def _next_grouped_role(used: set[str]) -> str:
    idx = 0
    while True:
        if idx < 26:
            name = f"input_{chr(ord('A') + idx)}"
        else:
            name = f"input_{idx + 1}"
        idx += 1
        if name not in used:
            used.add(name)
            return name


def resolve_named_inputs(
    contract: MethodContract,
    raw_inputs: Any,
    *,
    field: str = "inputs",
    allow_positional: bool = True,
    external_ports: Any = None,
    port_field_prefix: str | None = None,
    source_indices: Mapping[str, int] | None = None,
) -> tuple[NamedInputEdge, ...]:
    """Validate and resolve named or legacy positional inputs against a compiled MethodContract.

    Single source of truth for ordered role-bound edges:
    - Explicit roles always take precedence.
    - Inline ``output`` selectors and numeric ``external_ports`` (``input_ports``) are merged
      and conflict-checked BEFORE ``default_from`` inheritance and edge freezing, so every
      derived view (``inputs``, ``input_ports``, ``input_role_order``, ``input_edges``) agrees.
    - Missing slots with declared ``default_from`` inherit BOTH the source ``ref`` AND its
      resolved ``output`` selector with ``origin=f"default_from:{source}"``.
    - Missing required slots without ``default_from`` or ``authorized_lookup`` raise SchemaInvalid.
    - Returns edges ordered by fixed contract order first, then grouped inputs in exact call order.
    """
    cap = contract.capability_version
    fixed_order = contract.ordered_fixed_roles
    fixed_set = set(fixed_order)

    parsed: list[tuple[str, str, str | None, int]] = []
    if isinstance(raw_inputs, Mapping):
        for seq, (role, val) in enumerate(raw_inputs.items()):
            if not isinstance(role, str) or not role.strip():
                raise SchemaInvalid(
                    f"Invalid input role {role!r} for {cap}",
                    details={"field": field, "reason": "invalid_input_role", "capability": cap},
                )
            if isinstance(val, Mapping):
                ref = val.get("ref")
                out_port = val.get("output")
            else:
                ref = val
                out_port = None
            if not isinstance(ref, str) or not ref:
                raise SchemaInvalid(
                    f"Input role {role!r} for {cap} requires a non-empty artifact reference",
                    details={"field": field, "reason": "invalid_input_ref", "role": role, "capability": cap},
                )
            parsed.append((role, ref, out_port if isinstance(out_port, str) else None, seq))
    elif isinstance(raw_inputs, Sequence) and not isinstance(raw_inputs, (str, bytes)):
        if all(isinstance(item, Mapping) for item in raw_inputs):
            for seq, item in enumerate(raw_inputs):
                role = item.get("role")
                ref = item.get("ref")
                out_port = item.get("output")
                if not isinstance(role, str) or not role.strip():
                    raise SchemaInvalid(
                        f"Named input at index {seq} for {cap} must declare a non-empty role",
                        details={"field": field, "reason": "invalid_input_role", "index": seq, "capability": cap},
                    )
                if not isinstance(ref, str) or not ref:
                    raise SchemaInvalid(
                        f"Input role {role!r} for {cap} requires a non-empty artifact reference",
                        details={"field": field, "reason": "invalid_input_ref", "role": role, "capability": cap},
                    )
                parsed.append((role, ref, out_port if isinstance(out_port, str) else None, seq))
        elif all(isinstance(item, str) for item in raw_inputs):
            if not allow_positional:
                raise SchemaInvalid(
                    f"Named inputs required for {cap}",
                    details={"field": field, "reason": "named_inputs_required", "capability": cap},
                )
            used_roles = set(fixed_set)
            for seq, ref in enumerate(raw_inputs):
                if seq < len(fixed_order):
                    role = fixed_order[seq]
                elif contract.grouped_inputs is not None:
                    role = _next_grouped_role(used_roles)
                else:
                    raise SchemaInvalid(
                        f"{cap} accepts at most {len(fixed_order)} input(s); got {len(raw_inputs)}",
                        details={
                            "field": field,
                            "reason": "unexpected_inputs",
                            "capability": cap,
                            "declared_input_roles": list(fixed_order),
                            "input_count": len(raw_inputs),
                        },
                    )
                parsed.append((role, ref, None, seq))
        else:
            raise SchemaInvalid(
                f"Inputs for {cap} must be a list of named {{role, ref}} objects or artifact references",
                details={"field": field, "reason": "invalid_inputs_shape", "capability": cap},
            )
    else:
        raise SchemaInvalid(
            f"Inputs for {cap} must be a list or mapping",
            details={"field": field, "reason": "invalid_inputs_shape", "capability": cap},
        )

    if not fixed_order and contract.grouped_inputs is None:
        if not parsed:
            return ()
        raise SchemaInvalid(
            f"{cap} takes no input artifacts; supply inputs=[]",
            details={
                "field": field,
                "reason": "unexpected_inputs",
                "capability": cap,
                "declared_input_roles": [],
                "supplied_roles": [r for r, _, _, _ in parsed],
            },
        )

    fixed_edges: dict[str, NamedInputEdge] = {}
    grouped_edges: list[NamedInputEdge] = []
    seen_roles: set[str] = set()
    unknown_roles: list[str] = []

    for role, ref, out_port, seq in parsed:
        if role in seen_roles:
            raise SchemaInvalid(
                f"Duplicate input role {role!r} for {cap}",
                details={
                    "field": field,
                    "reason": "duplicate_input_role",
                    "role": role,
                    "capability": cap,
                    "declared_input_roles": list(fixed_order),
                },
            )
        seen_roles.add(role)
        if role in fixed_set:
            fixed_edges[role] = NamedInputEdge(role=role, ref=ref, output=out_port, seq=seq, origin="explicit")
        elif contract.grouped_inputs is not None and manifest_mod.GROUPED_ROLE.fullmatch(role):
            grouped_edges.append(NamedInputEdge(role=role, ref=ref, output=out_port, seq=seq, origin="explicit"))
        else:
            unknown_roles.append(role)

    if unknown_roles:
        raise SchemaInvalid(
            f"Unknown input role(s) {unknown_roles} for {cap}; expected roles {list(fixed_order)}",
            details={
                "field": field,
                "reason": "unknown_input_role",
                "capability": cap,
                "declared_input_roles": list(fixed_order),
                "unknown_roles": unknown_roles,
            },
        )

    # Determine which default_from slots will be populated so compact positions are known
    # before merging numeric external_ports (input_ports) and propagating source selectors.
    last_explicit_fixed = max(
        (slot.order for slot in contract.fixed_slots if slot.role in fixed_edges),
        default=-1,
    )
    default_slots: list[InputSlot] = []
    for slot in contract.fixed_slots:
        if slot.role in fixed_edges:
            continue
        if slot.default_from and slot.default_from in fixed_edges:
            if (not contract.has_custom_bind) or (slot.order < last_explicit_fixed):
                default_slots.append(slot)
    default_role_set = {slot.role for slot in default_slots}

    # Build provisional compact order (fixed slots in contract order, then grouped in call order)
    # to merge numeric external_ports onto explicit slots and catch conflicts BEFORE freezing!
    provisional_roles = [
        slot.role
        for slot in contract.fixed_slots
        if slot.role in fixed_edges or slot.role in default_role_set
    ]
    provisional_roles.extend(edge.role for edge in grouped_edges)
    role_to_pos = {role: pos for pos, role in enumerate(provisional_roles)}

    if isinstance(external_ports, list):
        pos_to_role = {pos: role for pos, role in enumerate(provisional_roles)}
        by_grouped_role = {edge.role: idx for idx, edge in enumerate(grouped_edges)}
        src_idx_map = dict(source_indices or {})
        base_prefix = port_field_prefix or ""
        for port_pos, port in enumerate(external_ports):
            if not (isinstance(port, Mapping) and type(port.get("index")) is int):
                continue
            target_idx = port["index"]
            target_role = pos_to_role.get(target_idx)
            port_out = port.get("output")
            if target_role is None or not isinstance(port_out, str) or not port_out:
                continue
            if target_role in fixed_edges:
                cur = fixed_edges[target_role]
                if cur.output is not None and cur.output != port_out:
                    other_idx = src_idx_map.get(target_role, cur.seq)
                    raise SchemaInvalid(
                        "Conflicting output selectors for one input",
                        details={
                            "reason": "conflicting_input_output",
                            "input_index": target_idx,
                            "field": f"{base_prefix}input_ports[{port_pos}].output",
                            "other_field": f"{field}[{other_idx}].output",
                            "requested_output": port_out,
                            "inline_output": cur.output,
                        },
                    )
                if cur.output is None:
                    fixed_edges[target_role] = NamedInputEdge(
                        role=cur.role,
                        ref=cur.ref,
                        output=port_out,
                        seq=cur.seq,
                        origin=cur.origin,
                        source_ref=cur.source_ref,
                    )
            elif target_role in by_grouped_role:
                g_i = by_grouped_role[target_role]
                cur = grouped_edges[g_i]
                if cur.output is not None and cur.output != port_out:
                    other_idx = src_idx_map.get(target_role, cur.seq)
                    raise SchemaInvalid(
                        "Conflicting output selectors for one input",
                        details={
                            "reason": "conflicting_input_output",
                            "input_index": target_idx,
                            "field": f"{base_prefix}input_ports[{port_pos}].output",
                            "other_field": f"{field}[{other_idx}].output",
                            "requested_output": port_out,
                            "inline_output": cur.output,
                        },
                    )
                if cur.output is None:
                    grouped_edges[g_i] = NamedInputEdge(
                        role=cur.role,
                        ref=cur.ref,
                        output=port_out,
                        seq=cur.seq,
                        origin=cur.origin,
                        source_ref=cur.source_ref,
                    )

    # Now apply default_from inheritance so defaulted slots inherit BOTH source ref AND merged output!
    for slot in default_slots:
        src = fixed_edges[slot.default_from]
        fixed_edges[slot.role] = NamedInputEdge(
            role=slot.role,
            ref=src.ref,
            output=src.output,
            seq=src.seq,
            origin=f"default_from:{slot.default_from}",
        )
        # If an external_port explicitly targeted the defaulted slot itself, check for conflict
        if isinstance(external_ports, list):
            slot_pos = role_to_pos.get(slot.role)
            for port_pos, port in enumerate(external_ports):
                if isinstance(port, Mapping) and port.get("index") == slot_pos and isinstance(port.get("output"), str):
                    p_out = port["output"]
                    if fixed_edges[slot.role].output is not None and fixed_edges[slot.role].output != p_out:
                        raise SchemaInvalid(
                            "Conflicting output selectors for one input",
                            details={
                                "reason": "conflicting_input_output",
                                "input_index": slot_pos,
                                "field": f"{port_field_prefix or ''}input_ports[{port_pos}].output",
                                "other_field": f"{field}[{src.seq}].output",
                                "requested_output": p_out,
                                "inline_output": fixed_edges[slot.role].output,
                            },
                        )
                    if fixed_edges[slot.role].output is None:
                        cur = fixed_edges[slot.role]
                        fixed_edges[slot.role] = NamedInputEdge(
                            role=cur.role, ref=cur.ref, output=p_out, seq=cur.seq, origin=cur.origin,
                        )

    missing_required = [
        slot.role
        for slot in contract.fixed_slots
        if slot.required and slot.role not in fixed_edges
    ]
    if missing_required:
        raise SchemaInvalid(
            f"Missing required input role(s) {missing_required} for {cap}; expected roles {list(fixed_order)}",
            details={
                "field": field,
                "reason": "missing_input_role",
                "role": missing_required[0],
                "capability": cap,
                "declared_input_roles": list(fixed_order),
                "missing_roles": missing_required,
            },
        )

    if contract.grouped_inputs is not None:
        lo, hi = contract.grouped_inputs.min_count, contract.grouped_inputs.max_count
        if not (lo <= len(grouped_edges) <= hi):
            raise SchemaInvalid(
                f"{cap} requires {lo}–{hi} grouped named inputs for {{inputs.json}}; got {len(grouped_edges)}",
                details={
                    "field": field,
                    "reason": "grouped_inputs_out_of_range",
                    "capability": cap,
                    "min_count": lo,
                    "max_count": hi,
                    "supplied_grouped_count": len(grouped_edges),
                },
            )

    ordered: list[NamedInputEdge] = [
        fixed_edges[slot.role] for slot in contract.fixed_slots if slot.role in fixed_edges
    ]
    ordered.extend(grouped_edges)
    return tuple(ordered)


def validate_staged_entries(
    contract: MethodContract,
    entries: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Shared staged-manifest role/uniqueness/capacity check for applicability & JobService.

    Returns roles in canonical order (fixed slots in contract order, grouped slots in entry order)
    without forcing alphabetical reordering.
    """
    cap = contract.capability_version
    listed_roles = [str(e.get("role") or "") for e in entries]
    if len(set(listed_roles)) != len(listed_roles):
        raise SchemaInvalid(
            f"{cap} input manifest contains duplicate input roles: {listed_roles}",
            details={"supplied": listed_roles, "failure_class": "input_or_format"},
        )
    by_role = {str(e["role"]): e for e in entries}
    fixed_set = set(contract.ordered_fixed_roles)
    argv_opt = {s.role for s in contract.fixed_slots if s.argv_optional}
    required_physical = [s.role for s in contract.fixed_slots if not s.argv_optional]

    missing_physical = [r for r in required_physical if r not in by_role]
    if missing_physical:
        raise SchemaInvalid(
            f"{cap} input manifest is missing required role(s) {missing_physical}",
            details={"needed": required_physical, "supplied": listed_roles, "failure_class": "input_or_format"},
        )

    extra = [e for e in entries if e["role"] not in fixed_set]
    if contract.grouped_inputs is None:
        if extra:
            raise SchemaInvalid(
                f"{cap} takes input role(s) {list(contract.ordered_fixed_roles)}; unexpected {[e['role'] for e in extra]}",
                details={
                    "needed": list(contract.ordered_fixed_roles),
                    "supplied": listed_roles,
                    "failure_class": "input_or_format",
                },
            )
    else:
        g = contract.grouped_inputs
        if (
            not (g.min_count <= len(extra) <= g.max_count)
            or any(not manifest_mod.GROUPED_ROLE.fullmatch(str(e["role"])) for e in extra)
            or sum(int(e.get("bytes") or 0) for e in extra) > g.max_total_bytes
            or any(int(e.get("bytes") or 0) > g.max_fixed_bytes for e in entries if e["role"] in fixed_set)
        ):
            raise SchemaInvalid(
                "Grouped inputs require 1–8 named artifacts (1 MiB total) and bounded specification files",
                details={"supplied": listed_roles, "failure_class": "input_or_format"},
            )

    fixed_present = [r for r in contract.ordered_fixed_roles if r in by_role]
    grouped_present = [str(e["role"]) for e in extra]
    return fixed_present + grouped_present


def spec_input_edges(
    spec: Mapping[str, Any],
    *,
    contract: MethodContract | None = None,
) -> tuple[NamedInputEdge, ...]:
    """Single canonical reader for a graph node spec's ordered named input edges.

    Reads native ``spec["input_edges"]`` when present; transparently upcasts legacy
    positional ``spec["inputs"]`` + ``input_ports`` + ``input_role_order`` in one place.
    """
    raw_edges = spec.get("input_edges")
    if isinstance(raw_edges, Sequence) and not isinstance(raw_edges, (str, bytes)) and all(
        isinstance(e, Mapping) and isinstance(e.get("role"), str) and isinstance(e.get("ref"), str)
        for e in raw_edges
    ):
        return tuple(
            NamedInputEdge(
                role=str(e["role"]),
                ref=str(e["ref"]),
                output=e.get("output") if isinstance(e.get("output"), str) else None,
                seq=int(e.get("seq", idx)),
                origin=str(e.get("origin") or "explicit"),
                source_ref=e.get("source_ref") if isinstance(e.get("source_ref"), str) else None,
            )
            for idx, e in enumerate(raw_edges)
        )
    raw_inputs = list(spec.get("inputs") or ())
    ports = {
        int(p["index"]): str(p["output"])
        for p in (spec.get("input_ports") or ())
        if isinstance(p, Mapping) and type(p.get("index")) is int and isinstance(p.get("output"), str)
    }
    role_order = list(spec.get("input_role_order") or ())
    if len(role_order) != len(raw_inputs) and contract is not None:
        fixed = list(contract.ordered_fixed_roles)
        used = set(fixed)
        role_order = []
        for idx in range(len(raw_inputs)):
            if idx < len(fixed):
                role_order.append(fixed[idx])
            elif contract.grouped_inputs is not None:
                role_order.append(_next_grouped_role(used))
            else:
                role_order.append(f"arg_{idx}")
    elif len(role_order) != len(raw_inputs):
        role_order = [f"arg_{idx}" for idx in range(len(raw_inputs))]
    return tuple(
        NamedInputEdge(
            role=role_order[idx],
            ref=str(ref),
            output=ports.get(idx),
            seq=idx,
            origin="explicit",
        )
        for idx, ref in enumerate(raw_inputs)
    )


def wrap_legacy_hooks(contract: MethodContract, hooks: Any) -> Callable[..., tuple[dict[str, NamedInputEdge], dict[str, Any]]]:
    """Wrap legacy positional (validate, bind) hooks once at the plugin boundary.

    Core callers pass resolved NamedInputEdge[] and parameters; this adapter converts
    to positional refs solely at the legacy boundary and enforces strict provenance:
    - Explicit caller edges keep their role, ref, output selector, seq, and origin, and
      may NEVER be silently replaced or dropped by a legacy hook.
    - Only slots whose contract declares ``authorized_lookup=True`` may be populated by
      the legacy hook when omitted by the caller (and when ``ctx`` tracks lookup/published
      materials, the bound ref must belong to that authorized record).
    """
    cap = contract.capability_version
    fixed_set = set(contract.ordered_fixed_roles)

    def invoke_named(
        ctx: Any,
        edges: Sequence[NamedInputEdge],
        parameters: Mapping[str, Any],
        *,
        producers: Mapping[str, str] | None = None,
        run_validate: bool = True,
    ) -> tuple[dict[str, NamedInputEdge], dict[str, Any]]:
        by_role = {edge.role: edge for edge in edges}
        # If a later fixed slot is already resolved, expand any omitted `default_from` slot
        # strictly preceding it (reusing named-input inheritance semantics: ref, output, source seq,
        # and `default_from:<source>` origin — never fabricating a new explicit seq) so legacy
        # positional hooks receive the exact contract slot prefix. Trailing defaults stay omitted.
        present_orders = [s.order for s in contract.fixed_slots if s.role in by_role]
        max_present = max(present_orders, default=-1)
        changed = True
        while changed:
            changed = False
            for s in contract.fixed_slots:
                if s.order < max_present and s.role not in by_role and s.default_from and s.default_from in by_role:
                    src = by_role[s.default_from]
                    by_role[s.role] = NamedInputEdge(
                        role=s.role,
                        ref=src.ref,
                        output=src.output,
                        seq=src.seq,
                        origin=f"default_from:{s.default_from}",
                    )
                    changed = True
        # Legacy positional validate/bind expect refs in contract fixed order (explicit + resolved defaults),
        # followed by any grouped edges in call order.
        ordered_edges = [by_role[s.role] for s in contract.fixed_slots if s.role in by_role]
        ordered_edges.extend(e for e in edges if e.role not in fixed_set)
        refs = [e.ref for e in ordered_edges]
        orig_idx_by_role = {edge.role: idx for idx, edge in enumerate(edges)}
        cb_to_graph_idx: dict[int, int | None] = {}
        for cb_idx, edge in enumerate(ordered_edges):
            g_idx = orig_idx_by_role.get(edge.role)
            if g_idx is None:
                cur_role, seen_r = edge.role, {edge.role}
                while g_idx is None:
                    cur_edge = by_role.get(cur_role)
                    if cur_edge is None or not cur_edge.origin.startswith("default_from:"):
                        break
                    cur_role = cur_edge.origin.split(":", 1)[1]
                    if cur_role in seen_r:
                        break
                    seen_r.add(cur_role)
                    g_idx = orig_idx_by_role.get(cur_role)
            cb_to_graph_idx[cb_idx] = g_idx

        orig_ctx_inputs = getattr(ctx, "inputs", None)
        has_ctx_inputs = isinstance(orig_ctx_inputs, Sequence) and not isinstance(orig_ctx_inputs, (str, bytes))
        view_changed = [e.role for e in ordered_edges] != [e.role for e in edges]
        if has_ctx_inputs and not view_changed and len(orig_ctx_inputs) == len(refs) and [str(x) for x in orig_ctx_inputs] == refs:
            call_refs = list(orig_ctx_inputs)
            swapped_ctx_inputs = False
        elif has_ctx_inputs and view_changed:
            ref_cls = (
                type(orig_ctx_inputs[0])
                if orig_ctx_inputs and hasattr(orig_ctx_inputs[0], "input_index")
                else None
            )
            call_inputs = (
                tuple(ref_cls(e.ref, cb_idx) for cb_idx, e in enumerate(ordered_edges))
                if ref_cls is not None
                else tuple(refs)
            )
            call_refs = list(call_inputs)
            ctx.inputs = call_inputs
            swapped_ctx_inputs = True
        else:
            call_refs = list(refs)
            swapped_ctx_inputs = False
        params = dict(parameters)
        try:
            if run_validate and hooks and getattr(hooks, "validate", None):
                hooks.validate(ctx, cap, list(call_refs), dict(params), producers=dict(producers or {}))
            if hooks and getattr(hooks, "bind", None):
                bound_map, bound_params = hooks.bind(ctx, cap, list(call_refs), dict(params))
                if not isinstance(bound_map, Mapping):
                    raise SchemaInvalid(
                        f"Legacy bind hook for {cap} must return a role->ref mapping",
                        details={"reason": "invalid_bind_result", "capability": cap},
                    )
            else:
                return dict(by_role), params
        finally:
            if swapped_ctx_inputs:
                ctx.inputs = orig_ctx_inputs

        # Check if ctx exposes authorized lookup / synthesis provenance records.
        has_ctx_tracking = any(
            hasattr(ctx, attr) for attr in ("matched_refs", "published_refs", "_refs")
        )
        authorized_refs: set[str] = set()
        if has_ctx_tracking:
            for attr in ("matched_refs", "published_refs", "_refs"):
                vals = getattr(ctx, attr, None)
                if isinstance(vals, (set, frozenset, list, tuple)):
                    authorized_refs.update(str(v) for v in vals)

        expected_pos = {edge.role: idx for idx, edge in enumerate(ordered_edges)}
        selected_slots = getattr(ctx, "selected_slots", None)
        if not isinstance(selected_slots, Mapping):
            selected_slots = {}
        condition_inputs = getattr(ctx, "condition_inputs", None)
        if not isinstance(condition_inputs, Mapping):
            condition_inputs = {}

        sibling_lookups_by_role = getattr(ctx, "sibling_lookups_by_role", None)
        if not isinstance(sibling_lookups_by_role, Mapping):
            sibling_lookups_by_role = {}
        sibling_lookups = getattr(ctx, "sibling_lookups", None)
        if not isinstance(sibling_lookups, Mapping):
            sibling_lookups = {}
        def _authorized_edge(role_name: str, r_str: str) -> NamedInputEdge:
            sib = sibling_lookups_by_role.get(role_name)
            if not (isinstance(sib, Mapping) and sib.get("target_ref") == r_str):
                sib = sibling_lookups.get(r_str) if not sibling_lookups_by_role else None
            if isinstance(sib, Mapping):
                return NamedInputEdge(
                    role=role_name,
                    ref=r_str,
                    output=sib.get("output_name"),
                    seq=-1,
                    origin="sibling_job_output",
                    source_ref=sib.get("anchor_ref"),
                )
            return NamedInputEdge(role=role_name, ref=r_str, output=None, seq=-1, origin="authorized_lookup")

        result: dict[str, NamedInputEdge] = {}
        for role, ref in bound_map.items():
            ref_str = str(ref)
            prev = by_role.get(role)
            slot = contract.slot(role)
            selected_val = selected_slots.get(role, ref)
            actual_idx = getattr(selected_val, "input_index", None)
            if actual_idx is None:
                actual_idx = getattr(ref, "input_index", None)
            if prev is not None:
                inherited_src_pos = (
                    expected_pos.get(prev.origin.split(":", 1)[1])
                    if prev.origin.startswith("default_from:")
                    else None
                )
                if (
                    actual_idx is not None
                    and role in expected_pos
                    and actual_idx != expected_pos[role]
                    and (inherited_src_pos is None or actual_idx != inherited_src_pos)
                ):
                    raise SchemaInvalid(
                        f"Legacy bind hook swapped input position for role {role!r} "
                        f"(expected index {expected_pos[role]}, bound index {actual_idx}) for {cap}",
                        details={
                            "reason": "explicit_input_position_swapped",
                            "capability": cap,
                            "role": role,
                            "expected_index": expected_pos[role],
                            "actual_index": actual_idx,
                        },
                    )
                if prev.ref == ref_str:
                    result[role] = prev
                    continue
                cond_pin = condition_inputs.get(ref_str)
                if isinstance(cond_pin, Mapping) and cond_pin.get("source_ref") == prev.ref:
                    result[role] = NamedInputEdge(
                        role=role,
                        ref=ref_str,
                        output=prev.output,
                        seq=prev.seq,
                        origin=prev.origin,
                        source_ref=prev.ref,
                    )
                    continue
                # Never allow a legacy hook to silently overwrite an explicit caller edge,
                # or rewrite a non-authorized_lookup slot without authorization.
                if prev.origin == "explicit" or slot is None or not slot.authorized_lookup:
                    raise SchemaInvalid(
                        f"Legacy bind hook replaced bound role {role!r} ({prev.ref!r} -> {ref_str!r}) for {cap}",
                        details={
                            "reason": "explicit_input_overwritten",
                            "capability": cap,
                            "role": role,
                            "requested_ref": prev.ref,
                            "bound_ref": ref_str,
                            "origin": prev.origin,
                        },
                    )
                if has_ctx_tracking and ref_str not in authorized_refs:
                    raise SchemaInvalid(
                        f"Legacy bind hook bound role {role!r} to untracked ref {ref_str!r} for {cap}",
                        details={
                            "reason": "unauthorized_slot_binding",
                            "capability": cap,
                            "role": role,
                            "bound_ref": ref_str,
                        },
                    )
                result[role] = _authorized_edge(role, ref_str)
            else:
                if (
                    slot is not None
                    and slot.default_from
                    and slot.default_from in by_role
                    and ref_str == by_role[slot.default_from].ref
                ):
                    src_edge = by_role[slot.default_from]
                    result[role] = NamedInputEdge(
                        role=role,
                        ref=ref_str,
                        output=src_edge.output,
                        seq=src_edge.seq,
                        origin=f"default_from:{slot.default_from}",
                    )
                    continue
                if slot is None or not slot.authorized_lookup:
                    raise SchemaInvalid(
                        f"Legacy bind hook injected unauthorized role {role!r} for {cap}",
                        details={
                            "reason": "unauthorized_slot_binding",
                            "capability": cap,
                            "role": role,
                            "bound_ref": ref_str,
                        },
                    )
                if has_ctx_tracking and ref_str not in authorized_refs:
                    raise SchemaInvalid(
                        f"Legacy bind hook bound authorized_lookup role {role!r} to untracked ref {ref_str!r} for {cap}",
                        details={
                            "reason": "unauthorized_slot_binding",
                            "capability": cap,
                            "role": role,
                            "bound_ref": ref_str,
                        },
                    )
                result[role] = _authorized_edge(role, ref_str)

        if swapped_ctx_inputs and isinstance(selected_slots, dict):
            # Remap callback-view input indices back to the original graph input indices so
            # downstream `_selection_edges` never mistakes an expanded callback slot index for a graph index.
            for role, val in list(bound_map.items()):
                sel_val = selected_slots.get(role, val)
                cb_idx = getattr(sel_val, "input_index", None)
                if cb_idx is None:
                    cb_idx = getattr(val, "input_index", None)
                if cb_idx is None:
                    continue
                g_idx = cb_to_graph_idx.get(cb_idx)
                if (
                    g_idx is not None
                    and has_ctx_inputs
                    and 0 <= g_idx < len(orig_ctx_inputs)
                    and str(orig_ctx_inputs[g_idx]) == str(sel_val)
                ):
                    selected_slots[role] = orig_ctx_inputs[g_idx]
                else:
                    selected_slots[role] = str(sel_val)

        dropped = [role for role, edge in by_role.items() if edge.origin == "explicit" and role not in result]
        if dropped:
            raise SchemaInvalid(
                f"Legacy bind hook dropped explicit input role(s) {dropped} for {cap}",
                details={
                    "reason": "explicit_input_dropped",
                    "capability": cap,
                    "dropped_roles": dropped,
                },
            )
        # Re-establish canonical order (fixed slots in contract order, then grouped roles in
        # original caller edge order) even if a custom legacy bind() reversed dict insertion order.
        ordered_result: dict[str, NamedInputEdge] = {}
        for slot in contract.fixed_slots:
            if slot.role in result:
                ordered_result[slot.role] = result[slot.role]
        for edge in ordered_edges:
            if edge.role in result and edge.role not in ordered_result:
                ordered_result[edge.role] = result[edge.role]
        for role, edge in result.items():
            if role not in ordered_result:
                ordered_result[role] = edge
        return ordered_result, dict(bound_params)

    return invoke_named
