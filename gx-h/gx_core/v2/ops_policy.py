"""External ops.yaml policy resolver and science_key separation for GX v2 (zero p0 imports)."""
from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from .. import config
from ..errors import ApprovalRequired, HoldActive, ResourceDenied, SchemaInvalid
from ..jobs import resource_guard
from ..plugins.catalog import Catalog, Package
from .budgets import clean_amount
from .store import canonical_sha256, strict_json_loads

OPS_SCHEMA = "gx.ops/1"
SCIENCE_KEY_SCHEMA = "gx.science/1"
ALLOWED_OPS_FIELDS = frozenset({"wall_seconds", "memory_mib", "queue_preference", "pool_preference", "retries", "probe_policy"})
LAYER_ORDER = ("defaults", "site", "project", "run", "job")


@dataclass(frozen=True)
class PackageMethod:
    package: Package
    capability_version: str
    manifest: Mapping[str, Any]
    entry_script_path: Path | None
    verifier: Mapping[str, Any] | None


@dataclass(frozen=True)
class ResolvedResources:
    capability_version: str
    package_id: str | None
    package_version: str | None
    package_sha: str
    cpu_threads: int
    wall_seconds: int
    memory_mib: int | None
    gpu: dict[str, Any] | None
    queue_preference: str | None
    pool_preference: str | None
    retries: int
    probe_policy: dict[str, Any]
    ops_sha: str
    override_chain: tuple[dict[str, Any], ...]
    budget_amounts: dict[str, float | int]
    guard_policy: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "capability_version": self.capability_version, "package_id": self.package_id,
            "package_version": self.package_version, "package_sha": self.package_sha,
            "cpu_threads": self.cpu_threads, "wall_seconds": self.wall_seconds, "memory_mib": self.memory_mib,
            "gpu": dict(self.gpu) if self.gpu is not None else None,
            "queue_preference": self.queue_preference, "pool_preference": self.pool_preference,
            "retries": self.retries, "probe_policy": dict(self.probe_policy), "ops_sha": self.ops_sha,
            "override_chain": [dict(x) for x in self.override_chain],
            "budget_amounts": dict(self.budget_amounts), "guard_policy": dict(self.guard_policy),
        }


def _strip_comment(line: str) -> str:
    in_q: str | None = None
    for i, ch in enumerate(line):
        if in_q:
            if ch == in_q and (i == 0 or line[i - 1] != "\\"):
                in_q = None
        elif ch in ("'", '"'):
            in_q = ch
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i]
    return line


def _split_flow(text: str) -> list[str]:
    parts, buf, depth, in_q = [], [], 0, None
    for i, ch in enumerate(text):
        if in_q:
            buf.append(ch)
            if ch == in_q and (i == 0 or text[i - 1] != "\\"):
                in_q = None
        elif ch in ("'", '"'):
            in_q = ch
            buf.append(ch)
        elif ch in "[{":
            depth += 1
            buf.append(ch)
        elif ch in "]}":
            depth -= 1
            if depth < 0:
                raise SchemaInvalid(f"unmatched bracket in YAML flow: {text!r}")
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if depth != 0 or in_q is not None:
        raise SchemaInvalid(f"unterminated YAML flow collection: {text!r}")
    if tail := "".join(buf).strip():
        parts.append(tail)
    return parts


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if not s or s in ("null", "~", "Null", "NULL"):
        return None
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return strict_json_loads(s) if s[0] == '"' else s[1:-1].replace("''", "'")
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        return [_parse_scalar(x) for x in _split_flow(inner)] if inner else []
    if s.startswith("{") and s.endswith("}"):
        inner, out = s[1:-1].strip(), {}
        for entry in (_split_flow(inner) if inner else ()):
            if ":" not in entry:
                raise SchemaInvalid(f"expected key:value in YAML flow mapping: {entry!r}")
            k_raw, v_raw = entry.split(":", 1)
            k = str(_parse_scalar(k_raw))
            if k in out:
                raise SchemaInvalid(f"duplicate key {k!r} in ops config")
            out[k] = _parse_scalar(v_raw)
        return out
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)", s):
        return int(s)
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)\.[0-9]+(?:[eE][+-]?[0-9]+)?", s):
        val = float(s)
        if not math.isfinite(val):
            raise SchemaInvalid(f"non-finite number: {s!r}")
        return val
    return s


def _parse_yaml_block(lines: list[tuple[int, str]], idx: int, base: int) -> tuple[Any, int]:
    if idx >= len(lines) or lines[idx][0] < base:
        return {}, idx
    indent, first = lines[idx]
    if first.startswith("- ") or first == "-":
        items: list[Any] = []
        while idx < len(lines) and lines[idx][0] == indent and (lines[idx][1].startswith("- ") or lines[idx][1] == "-"):
            rest = lines[idx][1][1:].strip()
            idx += 1
            if not rest:
                child, idx = _parse_yaml_block(lines, idx, indent + 1)
                items.append(child)
            elif ":" in rest and not rest.startswith(("{", "[", '"', "'")):
                k_raw, v_raw = rest.split(":", 1)
                entry: dict[str, Any] = {}
                key = str(_parse_scalar(k_raw))
                entry[key], idx = (_parse_scalar(v_raw), idx) if v_raw.strip() else _parse_yaml_block(lines, idx, indent + 2)
                if idx < len(lines) and lines[idx][0] > indent:
                    more, idx = _parse_yaml_block(lines, idx, lines[idx][0])
                    if not isinstance(more, Mapping):
                        raise SchemaInvalid("expected mapping continuation in YAML list item")
                    for mk, mv in more.items():
                        if mk in entry:
                            raise SchemaInvalid(f"duplicate key {mk!r} in ops config")
                        entry[mk] = mv
                items.append(entry)
            else:
                items.append(_parse_scalar(rest))
        return items, idx
    mapping: dict[str, Any] = {}
    while idx < len(lines) and lines[idx][0] == indent and not (lines[idx][1].startswith("- ") or lines[idx][1] == "-"):
        text = lines[idx][1]
        if ":" not in text:
            raise SchemaInvalid(f"invalid YAML line: {text!r}")
        k_raw, v_raw = text.split(":", 1)
        key = str(_parse_scalar(k_raw))
        if key in mapping:
            raise SchemaInvalid(f"duplicate key {key!r} in ops config")
        idx += 1
        if v_raw.strip():
            mapping[key] = _parse_scalar(v_raw)
        elif idx < len(lines) and lines[idx][0] > indent:
            mapping[key], idx = _parse_yaml_block(lines, idx, lines[idx][0])
        else:
            mapping[key] = None
    return mapping, idx


def load_ops_config(source: Path | str | Mapping[str, Any]) -> dict[str, Any]:
    """Load `gx.ops/1` YAML or JSON ops policy document without third-party dependencies."""
    if isinstance(source, Mapping):
        doc = dict(source)
    else:
        raw = source.read_text(encoding="utf-8") if isinstance(source, Path) else str(source)
        stripped = raw.lstrip()
        if stripped.startswith("{"):
            doc = strict_json_loads(stripped, require_object=True)
        else:
            parsed = [(len(c) - len(c.lstrip(" ")), c.lstrip(" ")) for ln in raw.splitlines() if (c := _strip_comment(ln).rstrip()).strip()]
            if not parsed:
                return {"schema": OPS_SCHEMA}
            doc, nxt = _parse_yaml_block(parsed, 0, parsed[0][0])
            if nxt != len(parsed) or not isinstance(doc, dict):
                raise SchemaInvalid("malformed ops YAML document")
    if "match" in doc and "set" in doc:
        if "schema" in doc and doc["schema"] != OPS_SCHEMA:
            raise SchemaInvalid(f"unsupported ops schema {doc.get('schema')!r}")
        return {"schema": OPS_SCHEMA, "site": [{"match": doc["match"], "set": doc["set"]}]}
    if doc.get("schema", OPS_SCHEMA) != OPS_SCHEMA:
        raise SchemaInvalid(f"unsupported ops schema {doc.get('schema')!r}")
    return doc


def load_package_method(catalog: Catalog, package_key: tuple[str, str], capability_version: str) -> PackageMethod:
    """Verify an installed package by digest and extract one capability manifest read-only."""
    pkg = catalog.verified(package_key)
    for rel, data in sorted(pkg.files.items()):
        if not rel.endswith(".json") or rel == "gx_plugin.json":
            continue
        try:
            doc = strict_json_loads(data, require_object=True)
        except SchemaInvalid:
            continue
        manifest = doc.get("manifest") if isinstance(doc.get("manifest"), Mapping) else None
        if not manifest or f"{manifest.get('capability_id')}@{manifest.get('version')}" != capability_version:
            continue
        entry_rel = doc.get("entry_script")
        entry_path = (pkg.directory / entry_rel) if isinstance(entry_rel, str) and entry_rel else None
        app_dom = manifest.get("applicable_domain") if isinstance(manifest.get("applicable_domain"), Mapping) else {}
        mc = app_dom.get("gx.method_contract/1") if isinstance(app_dom.get("gx.method_contract/1"), Mapping) else {}
        verifier = mc.get("verifier") if isinstance(mc.get("verifier"), Mapping) else None
        return PackageMethod(pkg, capability_version, manifest, entry_path, verifier)
    raise KeyError(f"capability {capability_version!r} not found in package {package_key[0]}@{package_key[1]}")


def _effective_cpu_cap(cpu_limits: Mapping[str, Any]) -> tuple[int, str]:
    raw_cap = cpu_limits.get("max_pool_workers")
    if raw_cap is not None:
        if isinstance(raw_cap, bool) or not isinstance(raw_cap, int) or raw_cap < 1:
            raise SchemaInvalid(f"cpu.max_pool_workers must be positive int, got {raw_cap!r}")
        return int(raw_cap), "cpu.max_pool_workers"
    return max(1, int(math.floor((os.cpu_count() or 1) * float(cpu_limits.get("max_quota_fraction", 0.85))))), "cpu.effective_pool_limit"


_ALLOWED_MATCH_KEYS = frozenset({"capabilities", "capability", "provider_pin", "resource_class"})


def _rule_matches(match: Mapping[str, Any], *, capability_version: str, provider_pin: str | None, resource_class: str | None) -> bool:
    if unknown := (set(match) - _ALLOWED_MATCH_KEYS):
        raise SchemaInvalid(f"unknown ops match field(s): {sorted(unknown)}")
    cap_id = capability_version.split("@", 1)[0]
    if "capabilities" in match:
        raw_caps = match["capabilities"]
        if isinstance(raw_caps, str):
            caps = [raw_caps]
        elif isinstance(raw_caps, list) and all(isinstance(c, str) and c.strip() for c in raw_caps):
            caps = list(raw_caps)
        else:
            raise SchemaInvalid(f"ops match.capabilities must be string or list of strings, got {raw_caps!r}")
        if capability_version not in caps and cap_id not in caps and "*" not in caps:
            return False
    if "capability" in match and str(match["capability"]) not in (capability_version, cap_id, "*"):
        return False
    if match.get("provider_pin") is not None and provider_pin != str(match["provider_pin"]):
        return False
    if match.get("resource_class") is not None and resource_class != str(match["resource_class"]):
        return False
    return True


def _validate_ops_patch(patch: Mapping[str, Any], *, where: str) -> dict[str, Any]:
    if unknown := (set(patch) - ALLOWED_OPS_FIELDS):
        raise SchemaInvalid(f"ops policy {where} cannot override non-ops fields: {sorted(unknown)}")
    out: dict[str, Any] = {}
    for key, val in patch.items():
        if key == "wall_seconds":
            if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                raise SchemaInvalid(f"{where}.wall_seconds must be positive int, got {val!r}")
            out[key] = val
        elif key == "memory_mib":
            if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val <= 0):
                raise SchemaInvalid(f"{where}.{key} must be positive int or null, got {val!r}")
            out[key] = val
        elif key == "retries":
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise SchemaInvalid(f"{where}.retries must be non-negative int, got {val!r}")
            out[key] = val
        elif key in ("queue_preference", "pool_preference"):
            if val is not None and (not isinstance(val, str) or not val.strip()):
                raise SchemaInvalid(f"{where}.{key} must be non-empty string or null")
            out[key] = val
        elif key == "probe_policy":
            if not isinstance(val, Mapping):
                raise SchemaInvalid(f"{where}.probe_policy must be a mapping")
            out[key] = dict(val)
    return out


def resolve_policy(
    capability_version: str,
    *,
    base_resources: Mapping[str, Any],
    ops_config: Mapping[str, Any] | Path | str | None = None,
    job_overrides: Mapping[str, Any] | None = None,
    limits: Mapping[str, Any] | None = None,
    package_id: str | None = None,
    package_version: str | None = None,
    package_sha: str = "",
    resource_class: str | None = None,
    expected_gpu: Mapping[str, Any] | None = None,
    source_version: str = "inline",
    enforce_time_limits: bool = True,
) -> ResolvedResources:
    """Resolve effective operational resources (`defaults < site < project < run < job`) once per attempt."""
    lim = dict(config.limits() if limits is None else limits)
    holds = [h for h in lim.get("holds", []) if h.get("scope") in (None, "*", capability_version)]
    if holds:
        raise HoldActive(f"hold {holds[0].get('id', '?')} is active", details={"holds": holds})
    cpu_threads, wall_seconds = base_resources.get("cpu_threads"), base_resources.get("wall_seconds")
    if isinstance(cpu_threads, bool) or not isinstance(cpu_threads, int) or cpu_threads <= 0:
        raise SchemaInvalid(f"invalid base cpu_threads: {cpu_threads!r}")
    if isinstance(wall_seconds, bool) or not isinstance(wall_seconds, int) or wall_seconds <= 0:
        raise SchemaInvalid(f"invalid base wall_seconds: {wall_seconds!r}")
    memory_mib = base_resources.get("memory_mib")
    if memory_mib is not None and (isinstance(memory_mib, bool) or not isinstance(memory_mib, int) or memory_mib <= 0):
        raise SchemaInvalid(f"invalid base memory_mib: {memory_mib!r}")
    raw_gpu = base_resources.get("gpu")
    gpu = dict(raw_gpu) if isinstance(raw_gpu, Mapping) else None
    if raw_gpu is not None and gpu is None:
        raise SchemaInvalid("base resources.gpu must be mapping or null")

    eff: dict[str, Any] = {
        "wall_seconds": wall_seconds, "memory_mib": memory_mib,
        "queue_preference": None, "pool_preference": None, "retries": 0, "probe_policy": {},
    }
    chain: list[dict[str, Any]] = [
        {"layer": "base_manifest", "source": package_sha or "manifest", "set": {"wall_seconds": wall_seconds, "memory_mib": memory_mib}}
    ]
    provider_pin = f"{package_id}@{package_version}" if package_id and package_version else None
    parsed_ops = load_ops_config(ops_config) if ops_config is not None else {}
    for layer in LAYER_ORDER:
        rules = parsed_ops.get(layer)
        if not rules:
            continue
        if isinstance(rules, Mapping):
            rules = [{"match": {}, "set": rules}]
        for idx, rule in enumerate(rules):
            if not isinstance(rule, Mapping) or not isinstance(rule.get("set"), Mapping):
                raise SchemaInvalid(f"ops.{layer}[{idx}] must contain a 'set' mapping")
            match = rule["match"] if "match" in rule else {}
            if not isinstance(match, Mapping):
                raise SchemaInvalid(f"ops.{layer}[{idx}].match must be a mapping")
            if _rule_matches(match, capability_version=capability_version, provider_pin=provider_pin, resource_class=resource_class):
                patch = _validate_ops_patch(rule["set"], where=f"ops.{layer}[{idx}]")
                eff.update(patch)
                chain.append({"layer": layer, "source": source_version, "index": idx, "set": patch})
    if job_overrides:
        patch = _validate_ops_patch(job_overrides, where="job_overrides")
        eff.update(patch)
        chain.append({"layer": "job_override", "source": "request", "set": patch})

    max_threads, cpu_rule = _effective_cpu_cap(lim["cpu"])
    if cpu_threads > max_threads:
        raise ResourceDenied(f"needs {cpu_threads} threads; {cpu_rule} is {max_threads}", details={"rule": cpu_rule})
    gpu_limits = lim.get("gpu") or {}
    if gpu is not None:
        sw = (lim.get("switches") or {}).get("gpu_jobs")
        if not isinstance(sw, Mapping) or sw.get("value") is not True:
            raise ApprovalRequired("switch 'gpu_jobs' is off", details={"switch": "gpu_jobs"})
        if not config.scope_permitted(sw.get("scope"), gpu.get("scope")):
            raise ApprovalRequired(f"switch 'gpu_jobs' denies scope {gpu.get('scope')!r}", details={"switch": "gpu_jobs"})
        if int(gpu["memory_mib"]) > int(gpu_limits["max_self_memory_mib"]):
            raise ResourceDenied("exceeds gpu.max_self_memory_mib", details={"rule": "gpu.max_self_memory_mib"})
        if enforce_time_limits:
            max_wall = int(gpu_limits["max_wall_minutes"]) * 60
            if int(eff["wall_seconds"]) > max_wall:
                raise ResourceDenied(
                    f"wall_seconds {eff['wall_seconds']}s exceeds gpu.max_wall_minutes ceiling {max_wall}s",
                    details={"rule": "gpu.max_wall_minutes", "needed_seconds": eff["wall_seconds"], "limit_seconds": max_wall},
                )

    eff_wall, eff_mem = int(eff["wall_seconds"]), eff["memory_mib"]
    eff_res = {"cpu_threads": cpu_threads, "wall_seconds": eff_wall, "memory_mib": eff_mem, "gpu": gpu}
    budget_amounts: dict[str, float | int] = {"job_submissions": 1, "cpu_seconds": clean_amount(cpu_threads * eff_wall)}
    if gpu is not None:
        g_cnt = max(1, int(gpu.get("count") or 1))
        budget_amounts["gpu_jobs"] = g_cnt
        budget_amounts["gpu_minutes"] = clean_amount((eff_wall / 60.0) * g_cnt)
    guard_policy = resource_guard.policy_for(
        capability_version, eff_res, expected_gpu=expected_gpu,
        gpu_min_free_mib=int(gpu_limits.get("min_free_mib", 4096)),
        enforce_time_limits=bool(enforce_time_limits),
    )
    resolved_core = {
        "capability_version": capability_version, "cpu_threads": cpu_threads, "wall_seconds": eff_wall,
        "memory_mib": eff_mem, "gpu": gpu, "queue_preference": eff["queue_preference"],
        "pool_preference": eff["pool_preference"], "retries": int(eff["retries"]),
        "probe_policy": eff["probe_policy"], "budget_amounts": budget_amounts,
        **({"enforce_time_limits": False} if not enforce_time_limits else {}),
    }
    ops_sha = canonical_sha256([OPS_SCHEMA, resolved_core, chain])
    return ResolvedResources(
        capability_version, package_id, package_version, package_sha, cpu_threads, eff_wall, eff_mem, gpu,
        eff["queue_preference"], eff["pool_preference"], int(eff["retries"]), dict(eff["probe_policy"]),
        ops_sha, tuple(chain), budget_amounts, guard_policy,
    )


def compute_science_key(
    capability_version: str, *, code_closure: Any, inputs: Sequence[Mapping[str, Any]],
    params: Mapping[str, Any] | None = None, effective_seeds: Any = None,
    weights: Sequence[Mapping[str, Any]] = (), required_data: Sequence[Mapping[str, Any]] = (),
    env_lock: Any = None, numeric_mode: str | None = None,
) -> str:
    """Compute scientific identity independent of operational policy (`wall_seconds`/`ops_sha`)."""
    ordered_inputs = [
        {
            "role": item.get("role"), "seq": int(item.get("seq", idx)), "output": item.get("output"),
            "origin": item.get("origin", "explicit"), "sha256": item.get("sha256"), "object_type": item.get("object_type"),
        }
        for idx, item in enumerate(inputs)
    ]
    w_digests = [{"path": w.get("path"), "sha256": w.get("sha256"), "bytes": w.get("bytes")} for w in weights]
    d_digests = [dict(d) if isinstance(d, Mapping) else d for d in required_data]
    return canonical_sha256([
        SCIENCE_KEY_SCHEMA, capability_version, code_closure, w_digests, d_digests,
        ordered_inputs, dict(params or {}), effective_seeds, env_lock, numeric_mode,
    ])


__all__ = [
    "ALLOWED_OPS_FIELDS", "OPS_SCHEMA", "PackageMethod", "ResolvedResources",
    "SCIENCE_KEY_SCHEMA", "compute_science_key", "load_ops_config", "load_package_method", "resolve_policy",
]
