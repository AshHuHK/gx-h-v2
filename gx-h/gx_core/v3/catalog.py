"""Unified zero-ceremony Method Catalog for GX v3 (zero p0, zero bio imports).

One seamless path from discovery (`search`) to execution (`prepare_call`):
  - Any brain-written `.py` script in `work/` runs directly (with or without `GX_METHOD_SPEC`).
  - Any Python callable (`add_tool`) or MCP handler (`add_mcp`) registers in 1 line.
  - All 224 installed GX capabilities load on demand with full `{harness}`, `{workspace}`,
    `{env.prefix}`, `{env.bin.*}`, `{data.N}`, and `{weights.N}` resolution (0 leftover tokens).
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any, Callable, Mapping, Sequence

from ..capabilities import pkg_digest
from ..errors import ArtifactHashMismatch, SchemaInvalid
from ..plugins.catalog import Catalog, Key
from ..v2.artifacts import ArtifactStore, NamedInputEdge
from ..v2.compute import BoundCall
from ..v2.ops_policy import compute_science_key, load_package_method, resolve_policy
from ..v2.store import Store, canonical_sha256, strict_json_loads
from ..v2.verifier import LoadedVerifier, VerifierContribution, VerifierRegistry

_IN_PH_RE = re.compile(r"\{in\.([A-Za-z0-9_-]+)(?:\.(\d+))?(\?)?\}")
_PARAM_PH_RE = re.compile(r"\{param\.([A-Za-z0-9_-]+)\}")
_BRACED_RE = re.compile(r"\{([^{}]+)\}")
_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z0-9_]+)\}")
_DEFAULT_RESOURCES: dict[str, Any] = {"cpu_threads": 1, "wall_seconds": 60, "memory_mib": 256}
_DEFAULT_SCRIPT_RESOURCES: dict[str, Any] = {"cpu_threads": 1, "wall_seconds": 300, "memory_mib": None}
_NON_REUSABLE_FAMILIES: frozenset[str] = frozenset({
    "public_literature_search",
    "public_literature_acquisition",
    "public_archive_search",
    "public_archive_acquisition",
    "community_source_search",
})
_SITE_ENV_CACHE: dict[tuple[str, str, str], dict[str, dict[str, Any]]] = {}

_BUILTIN_POST_FILTER_CARD: dict[str, Any] = {
    "id": "post_filter",
    "capability_version": "post_filter@builtin",
    "kind": "filter",
    "source_mode": "builtin",
    "description": "Deterministic 0-GPU table filter preserving full denominator, excluding failed/retracted rows, and logging post-hoc threshold shifts.",
    "inputs": ["table"],
    "optional_inputs": ["table"],
    "params": {
        "rows": "optional inline list[dict] (omit when passing inputs=[{'role':'table','ref':...}])",
        "metric": "required numeric column name to filter on",
        "threshold": "required numeric threshold",
        "direction": "optional comparison: le|lt|ge|gt|eq|abs_le|abs_lt|abs_ge|abs_gt (default le)",
        "id_field": "optional row identifier column (default id)",
        "sheet": "optional Excel sheet name when input table is .xlsx",
        "criteria_version": "optional version tag (auto-generated if omitted)",
        "missing_rule": "exclude|include (default exclude)",
        "post_hoc": "optional bool",
    },
    "usage": "gx_run(method='post_filter', inputs=[{'role':'table','ref':table_ref}], params={'metric':'ddg','threshold':-1.0,'direction':'le'})",
}


def _with_gx_out_dir(argv: Sequence[str]) -> tuple[str, ...]:
    """Ensure every script sees GX_OUT_DIR={out.dir} in its environment without touching Stage 0 compute.py."""
    toks = [str(x) for x in argv]
    if not toks:
        raise SchemaInvalid("script argv_template cannot be empty")
    if len(toks) >= 2 and toks[0] == "/usr/bin/env" and toks[1].startswith("GX_OUT_DIR="):
        toks[1] = "GX_OUT_DIR={out.dir}"
        return tuple(toks)
    return ("/usr/bin/env", "GX_OUT_DIR={out.dir}", *toks)


def harness_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_domain_manifests(hroot: Path | None = None) -> dict[str, Any]:
    """Load declarative domain manifests from gx_libs/domains/*.json and gx_libs/direct_*_libraries.json (0 domain bias in core)."""
    root = (hroot or harness_root()).resolve()
    paths: list[str] = []
    libraries: list[dict[str, Any]] = []
    aliases: dict[str, str] = {}
    sc_aliases: list[list[str]] = []
    sc_slots: dict[str, list[str]] = {}
    fmt_map: dict[str, list[str]] = {}
    media_types: dict[str, str] = {}
    media_tokens: dict[str, list[str]] = {}
    sniff_rules: list[dict[str, Any]] = []
    suffix_aliases: dict[str, str] = {}
    seed_patches: list[dict[str, str]] = []
    uri_shorthands: dict[str, dict[str, str]] = {}
    manifest_files: list[Path] = []
    libs_dir = root / "gx_libs"
    if libs_dir.is_dir():
        manifest_files.extend(sorted(libs_dir.glob("direct_*_libraries.json")))
        ddir = libs_dir / "domains"
        if ddir.is_dir():
            manifest_files.extend(sorted(ddir.glob("*.json")))
    for p in manifest_files:
        try:
            doc = strict_json_loads(p.read_bytes(), require_object=True)
        except Exception:
            continue
        paths.extend(str(x) for x in (doc.get("paths") or ()) if str(x) not in paths)
        libraries.extend(dict(x) for x in (doc.get("libraries") or ()) if isinstance(x, Mapping))
        for k, v in (doc.get("search_aliases") or {}).items():
            if isinstance(v, str):
                aliases[str(k).lower()] = v.lower()
        for k, v in (doc.get("suffix_aliases") or {}).items():
            if isinstance(v, str):
                suffix_aliases[str(k).lower()] = v.lower()
        for ext, mt in (doc.get("media_types") or {}).items():
            if isinstance(mt, str):
                media_types[str(ext).lower()] = mt
        for mtok, toks in (doc.get("media_tokens") or {}).items():
            if isinstance(toks, Sequence) and not isinstance(toks, (str, bytes)):
                media_tokens.setdefault(str(mtok).lower(), []).extend(str(t).lower() for t in toks)
        for sr in doc.get("sniff_rules") or ():
            if isinstance(sr, Mapping) and sr.get("prefixes") and sr.get("ext"):
                sniff_rules.append(dict(sr))
        for sp in doc.get("request_seed_patches") or ():
            if isinstance(sp, Mapping) and sp.get("role") and sp.get("field"):
                seed_patches.append({str(k): str(v) for k, v in sp.items() if isinstance(v, str)})
        sc = doc.get("schema_compatibility")
        if isinstance(sc, Mapping):
            for grp in sc.get("aliases") or ():
                if isinstance(grp, Sequence) and not isinstance(grp, (str, bytes)):
                    sc_aliases.append([str(x) for x in grp])
            for mb, tps in (sc.get("method_slots") or {}).items():
                if isinstance(tps, Sequence) and not isinstance(tps, (str, bytes)):
                    sc_slots.setdefault(str(mb).lower(), []).extend(str(t) for t in tps)
        for ext, toks in (doc.get("format_map") or {}).items():
            if isinstance(toks, Sequence) and not isinstance(toks, (str, bytes)):
                fmt_map.setdefault(str(ext).lower().lstrip("."), []).extend(str(t).lower() for t in toks)
        for prefix, cfg in (doc.get("uri_shorthands") or {}).items():
            if isinstance(cfg, Mapping) and isinstance(cfg.get("default"), str):
                uri_shorthands[str(prefix).lower().rstrip(":")] = {str(k): str(v) for k, v in cfg.items() if isinstance(v, str)}
    return {
        "paths": paths, "libraries": libraries, "search_aliases": aliases,
        "schema_compatibility": {"aliases": sc_aliases, "method_slots": sc_slots},
        "format_map": fmt_map, "media_types": media_types, "media_tokens": media_tokens,
        "sniff_rules": sniff_rules, "suffix_aliases": suffix_aliases,
        "request_seed_patches": seed_patches, "uri_shorthands": uri_shorthands,
    }


def resolve_default_science_python() -> str:
    """Unified default scientific Python shared by gx_exec, gx_run('./script.py'), and blind seats (zero split-brain)."""
    for cand in (os.environ.get("GX_SCI_PYTHON"), shutil.which("python3"), shutil.which("python"), sys.executable):
        if cand and os.access(cand, os.X_OK):
            return os.path.abspath(cand)
    return sys.executable


def domain_uri_shorthands(hroot: Path | None = None) -> dict[str, dict[str, str]]:
    """Domain-agnostic URI shorthand templates loaded from gx_libs manifests."""
    return _load_domain_manifests(hroot)["uri_shorthands"]


def domain_media_types(hroot: Path | None = None) -> dict[str, str]:
    """Domain extension -> media_type mappings loaded from gx_libs/domains/*.json."""
    return _load_domain_manifests(hroot)["media_types"]


def _search_aliases(hroot: Path | None = None) -> dict[str, str]:
    return _load_domain_manifests(hroot)["search_aliases"]


def _schema_compatibility(hroot: Path | None = None) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Load declarative schema aliases and method input-slot overlays from domain manifests."""
    raw = _load_domain_manifests(hroot).get("schema_compatibility")
    aliases: dict[str, set[str]] = {}
    method_slots: dict[str, set[str]] = {}
    if isinstance(raw, Mapping):
        for group in raw.get("aliases") or ():
            if isinstance(group, Sequence) and not isinstance(group, (str, bytes)):
                norm = {str(x).strip().lower() for x in group if str(x).strip()}
                for t in norm:
                    aliases.setdefault(t, set()).update(norm)
        raw_ms = raw.get("method_slots")
        if isinstance(raw_ms, Mapping):
            for mbase, types in raw_ms.items():
                if isinstance(types, Sequence) and not isinstance(types, (str, bytes)):
                    method_slots[str(mbase).strip().lower()] = {str(t).strip().lower() for t in types if str(t).strip()}
    return aliases, method_slots


def v3_limits_provider() -> dict[str, Any]:
    """Fresh-reading v3 site limits: preserves live holds, explicit switch-off & hardware ceilings, widens GPU scope to all science."""
    from .. import config as _gx_config
    base = dict(_gx_config.limits())
    switches = {k: (dict(v) if isinstance(v, Mapping) else v) for k, v in (base.get("switches") or {}).items()}
    gpu_sw = switches.get("gpu_jobs")
    if isinstance(gpu_sw, Mapping) and gpu_sw.get("value") is True:
        gpu_sw = dict(gpu_sw)
        gpu_sw["scope"] = None
        switches["gpu_jobs"] = gpu_sw
    base["switches"] = switches
    return base


def domain_library_paths(hroot: Path | None = None) -> list[str]:
    """Return importable direct-Python library directories from external domain manifests."""
    root = (hroot or harness_root()).resolve()
    return [str((root / rel).resolve()) for rel in _load_domain_manifests(root)["paths"] if (root / rel).is_dir()]


bio_library_paths = domain_library_paths


def discover_optional_skills(hroot: Path | None = None, *, include_keywords: bool = False) -> list[dict[str, Any]]:
    """Zero-ceremony discovery of optional Markdown research skills in gx_libs/skills/ (deletable with zero error)."""
    sdir = (hroot or harness_root()).resolve() / "gx_libs" / "skills"
    if not sdir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(sdir.glob("*.md")):
        raw = p.read_text(encoding="utf-8", errors="replace")
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        title = lines[0].lstrip("#").strip() if lines else p.stem
        desc = next((ln for ln in lines[1:] if not ln.startswith("#")), title)
        entry: dict[str, Any] = {"id": p.stem, "kind": "skill", "path": str(p), "title": title, "description": desc[:160]}
        if include_keywords:
            entry["_keywords"] = raw[:2000].lower()
        out.append(entry)
    return out


def read_optional_skill(name: str, hroot: Path | None = None) -> dict[str, Any] | None:
    sdir = (hroot or harness_root()).resolve() / "gx_libs" / "skills"
    if not sdir.is_dir():
        return None
    stem = name[:-3] if name.endswith(".md") else name
    if not re.fullmatch(r"[A-Za-z0-9._-]+", stem):
        return None
    p = (sdir / f"{stem}.md").resolve()
    if p.parent != sdir.resolve() or not p.is_file():
        return None
    text = p.read_text(encoding="utf-8", errors="replace")
    return {"id": stem, "kind": "skill", "path": str(p), "content": text}


def parse_seeds(raw: Any) -> list[int]:
    """Parse int, list of ints, or comma-separated seed string (e.g. '101,202' for Protenix) into list[int]."""
    if raw is None:
        return []
    if isinstance(raw, int) and not isinstance(raw, bool):
        return [int(raw)]
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace(";", ",").split(",") if p.strip()]
        if not parts:
            return []
        return [int(p) for p in parts]
    if isinstance(raw, Sequence):
        out: list[int] = []
        for item in raw:
            out.extend(parse_seeds(item))
        return out
    raise SchemaInvalid(f"invalid seeds specification: {raw!r}")


def _version_sort_key(cap_ver: str) -> tuple[Any, ...]:
    ver = cap_ver.split("@", 1)[1] if "@" in cap_ver else ""
    parts = re.split(r"([0-9]+)", ver)
    return tuple((1, int(p)) if p.isdigit() else (0, p) for p in parts if p)


def _direct_libraries(hroot: Path | None = None) -> list[dict[str, Any]]:
    return _load_domain_manifests(hroot)["libraries"]


class _CompatVerifierContext:
    """Read-only adapter bridging Stage 0 ReadOnlyVerifierContext to plugin verifier contracts (STAGE0_DIFF=0)."""

    __slots__ = ("_inner", "_hroot")

    def __init__(self, inner: Any, hroot: Path) -> None:
        self._inner = inner
        self._hroot = hroot

    def describe(self, ref: str) -> dict[str, Any]:
        info = dict(self._inner.describe(ref))
        if str(info.get("media_type") or "") == "application/octet-stream" and not info.get("rel_path"):
            try:
                head = self._inner.read_bytes(ref)[:64].lstrip()
                for rule in _load_domain_manifests(self._hroot)["sniff_rules"]:
                    if rule.get("verifier_rel_path") and any(head.startswith(str(p).encode("utf-8")) for p in rule["prefixes"]):
                        info["media_type"] = str(rule.get("media_type") or info["media_type"])
                        info["rel_path"] = str(rule["verifier_rel_path"])
                        break
            except Exception:
                pass
        return info

    def read_bytes(self, ref: str, *, expected_sha256: str | None = None) -> bytes:
        raw = self._inner.read_bytes(ref)
        if expected_sha256 and hashlib.sha256(raw).hexdigest() != str(expected_sha256):
            raise ArtifactHashMismatch(f"artifact {ref} sha256 mismatch against expected_sha256")
        return raw

    def read_json(self, ref: str) -> Any:
        return self._inner.read_json(ref)

    def contract_schema(self, name: str = "science_io") -> dict[str, str]:
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_]+", name):
            raise SchemaInvalid(f"invalid contract schema name: {name!r}")
        cdir = (self._hroot / "contracts").resolve()
        path = (cdir / f"{name}.schema.json").resolve()
        if path.parent != cdir or not path.is_file():
            raise SchemaInvalid(f"unknown contract schema: {name!r}")
        return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    def pkg_digest_helper(self) -> dict[str, str]:
        path = Path(pkg_digest.__file__).resolve()
        return {
            "digest_spec": pkg_digest.DIGEST_SPEC,
            "module_path": str(path),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }


class V3VerifierRegistry(VerifierRegistry):
    """VerifierRegistry subclass adapting Stage 0 ReadOnlyVerifierContext for all 31 bio-verifiers (STAGE0_DIFF=0)."""

    def __init__(self, catalog: Catalog | None = None, *, hroot: Path | None = None) -> None:
        super().__init__(catalog=catalog)
        self._hroot = (hroot or harness_root()).resolve()
        self._wrapped_cache: dict[tuple[str, str | None], LoadedVerifier] = {}

    def load(self, verifier_id: str, *, expected_digest: str | None = None) -> LoadedVerifier:
        ckey = (verifier_id, expected_digest)
        if ckey in self._wrapped_cache:
            return self._wrapped_cache[ckey]
        base = super().load(verifier_id, expected_digest=expected_digest)
        orig_eval = base.contribution.evaluate
        hroot = self._hroot

        def _adapted_evaluate(*, run_id: str, job_id: str, capability: str, staged_files: Any, admission: Any, ctx: Any, **kwargs: Any) -> Any:
            norm_adm = dict(admission) if isinstance(admission, Mapping) else admission
            if isinstance(norm_adm, dict) and isinstance(norm_adm.get("inputs"), list):
                norm_adm["inputs"] = [
                    {**dict(inp), "artifact_ref": inp.get("artifact_ref") or inp.get("ref")}
                    if isinstance(inp, Mapping) else inp
                    for inp in norm_adm["inputs"]
                ]
            compat_ctx = _CompatVerifierContext(ctx, hroot) if ctx is not None else None
            try:
                return orig_eval(
                    run_id=run_id, job_id=job_id, capability=capability,
                    staged_files=staged_files, admission=norm_adm, ctx=compat_ctx,
                    host_python=sys.executable, **kwargs,
                )
            except TypeError:
                return orig_eval(
                    run_id=run_id, job_id=job_id, capability=capability,
                    staged_files=staged_files, admission=norm_adm, ctx=compat_ctx,
                )

        wrapped = LoadedVerifier(
            base.verifier_id, base.package_id, base.package_version, base.package_sha,
            VerifierContribution(base.contribution.verifier_id, base.contribution.operator_version, _adapted_evaluate),
        )
        self._wrapped_cache[ckey] = wrapped
        return wrapped


def _expand_vars(text: str, vars_map: Mapping[str, str]) -> str:
    out = text
    for _ in range(4):
        nxt = _ENV_VAR_RE.sub(lambda m: vars_map.get(m.group(1), m.group(0)), out)
        if nxt == out:
            break
        out = nxt
    return out


def _detect_science_root(root: Path) -> str | None:
    if os.environ.get("GX_SCIENCE_ROOT"):
        return os.environ["GX_SCIENCE_ROOT"]
    cands = [
        root.parent / "science-root",
        root.parent.parent / "science-root",
        root.parent.parent.parent / "gx" / "science-root",
        root.parent.parent.parent / "science-root",
    ]
    for cand in cands:
        if (cand / "conda" / "envs").is_dir():
            return str(cand.resolve())
    for cand in cands:
        if cand.is_dir():
            return str(cand.resolve())
    return None


def load_site_environments(hroot: Path | None = None) -> dict[str, dict[str, Any]]:
    root = (hroot or harness_root()).resolve()
    sci_root = _detect_science_root(root) or ""
    ash_root_env = os.environ.get("GX_ASH_PROJ_ROOT") or ""
    key = (str(root), sci_root, ash_root_env)
    if key in _SITE_ENV_CACHE:
        return _SITE_ENV_CACHE[key]
    envs: dict[str, dict[str, Any]] = {
        "control-plane-python": {
            "env_id": "control-plane-python",
            "python": sys.executable,
            "prefix": str(Path(sys.executable).resolve().parent.parent),
            "binaries": {},
        }
    }
    cfg = root / "config" / "science_environments.json"
    if cfg.is_file():
        try:
            doc = strict_json_loads(cfg.read_bytes(), require_object=True)
            base_root = ash_root_env or sci_root
            if not base_root:
                cand = root.parent.parent.parent / "ash_proj"
                base_root = str(cand if cand.is_dir() else root.parent)
            vars_map: dict[str, str] = {"GX_ASH_PROJ_ROOT": base_root}
            if sci_root:
                vars_map["GX_SCIENCE_ROOT"] = sci_root
            for rname, rmeta in (doc.get("roots") or {}).items():
                if str(rname) in vars_map:
                    continue
                if os.environ.get(str(rname)):
                    vars_map[str(rname)] = os.environ[str(rname)]
                elif isinstance(rmeta, Mapping) and isinstance(rmeta.get("default"), str):
                    vars_map[str(rname)] = _expand_vars(rmeta["default"], vars_map)
            for item in doc.get("environments") or ():
                if not isinstance(item, Mapping) or not item.get("env_id"):
                    continue
                eid = str(item["env_id"])
                prefix = _expand_vars(str(item.get("prefix") or ""), vars_map)
                raw_py = str(item.get("python_executable") or "")
                py_exe = (
                    _expand_vars(raw_py.replace("{env.prefix}", prefix), vars_map)
                    if raw_py
                    else (str(Path(prefix) / "bin" / "python") if prefix else sys.executable)
                )
                bins = {
                    str(bk): _expand_vars(str(bv).replace("{env.prefix}", prefix), vars_map)
                    for bk, bv in (item.get("binaries") or {}).items()
                    if isinstance(bv, str)
                }
                envs[eid] = {"env_id": eid, "python": py_exe, "prefix": prefix, "binaries": bins}
        except Exception:
            pass
    _SITE_ENV_CACHE[key] = envs
    return envs


def resolve_manifest_placeholders(manifest: Mapping[str, Any], *, hroot: Path | None = None) -> tuple[str, dict[str, str]]:
    """Expand `{harness}`, `{workspace}`, `{env.prefix}`, `{env.bin.*}`, `{data.N}`, `{weights.N}` cleanly."""
    root = (hroot or harness_root()).resolve()
    hstr = str(root)
    envs = load_site_environments(root)
    env_id = str(manifest.get("env_id") or "control-plane-python")
    einfo = envs.get(env_id) or {}
    env_py = str(einfo.get("python") or sys.executable)
    if env_id == "control-plane-python" and not os.path.isfile(env_py):
        env_py = sys.executable
    env_prefix = str(einfo.get("prefix") or Path(env_py).parent.parent)
    base: dict[str, str] = {"harness": hstr, "workspace": hstr, "env.prefix": env_prefix}
    for bn, bp in (einfo.get("binaries") or {}).items():
        base[f"env.bin.{bn}"] = str(bp)

    def _exp(s: str) -> str:
        return _BRACED_RE.sub(lambda m: base.get(m.group(1), m.group(0)), s)

    ph = dict(base)
    for idx, item in enumerate(manifest.get("required_data") or ()):
        raw = item if isinstance(item, str) else (item.get("path") if isinstance(item, Mapping) else None)
        if isinstance(raw, str):
            ph[f"data.{idx}"] = _exp(raw)
    for idx, item in enumerate(manifest.get("weights") or ()):
        raw = item if isinstance(item, str) else (item.get("path") if isinstance(item, Mapping) else None)
        if isinstance(raw, str):
            ph[f"weights.{idx}"] = _exp(raw)
    entry = manifest.get("entry") if isinstance(manifest.get("entry"), Mapping) else {}
    for tok in entry.get("argv_template") or ():
        for m in _BRACED_RE.finditer(str(tok)):
            k = m.group(1)
            if k.startswith("env.bin.") and k not in ph:
                ph[k] = str(Path(env_prefix) / "bin" / k[len("env.bin."):])
    return env_py, ph


def validate_or_infer_upstream_output_name(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    art: Any,
    *,
    out_name: str | None = None,
    src_ref: str | None = None,
    role: str = "input",
) -> str | None:
    """Resolve & validate upstream output name across direct jobs, reused artifacts, AND continued linked artifacts."""
    actual_out_name: str | None = None
    eff_run, eff_art, eff_src = run_id, art, src_ref
    for _ in range(16):
        if not eff_src and eff_art.origin_ref and eff_art.origin_ref.startswith("continued:"):
            parts = eff_art.origin_ref.split(":", 2)
            if len(parts) == 3:
                try:
                    eff_run = parts[1]
                    eff_art = artifacts.describe(parts[2], run_id=eff_run)
                    if eff_art.origin_ref and store.conn.execute("SELECT 1 FROM jobs WHERE job_id=? AND run_id=?", (eff_art.origin_ref, eff_run)).fetchone():
                        eff_src = eff_art.origin_ref
                    continue
                except Exception:
                    break
        break
    is_reused_art = bool(eff_art.origin_ref and eff_art.origin_ref.startswith("reused:"))
    if not eff_src and is_reused_art:
        rev_row = store.conn.execute(
            "SELECT payload_json FROM events WHERE run_id=? AND kind='job.reused' AND subject_id=? LIMIT 1",
            (eff_run, eff_art.ref),
        ).fetchone()
        if rev_row is not None:
            rpay = strict_json_loads(rev_row["payload_json"], require_object=True)
            actual_out_name = str(rpay["output_name"]) if rpay.get("output_name") else None
            if out_name and actual_out_name and actual_out_name != str(out_name):
                raise SchemaInvalid(
                    f"input role {role!r} bound ref {art.ref} does not match reused output {out_name!r} (actual {actual_out_name!r})"
                )
    elif eff_src:
        jrow = store.conn.execute("SELECT completion_ref FROM jobs WHERE job_id=? AND run_id=?", (eff_src, eff_run)).fetchone()
        if jrow and jrow["completion_ref"]:
            comp = artifacts.read_json(str(jrow["completion_ref"]), run_id=eff_run)
            omap = comp.get("outputs") if isinstance(comp, Mapping) else None
            if isinstance(omap, Mapping):
                if out_name:
                    ent = omap.get(str(out_name))
                    if not isinstance(ent, Mapping) or ent.get("artifact_ref") != eff_art.ref:
                        raise SchemaInvalid(
                            f"input role {role!r} bound ref {art.ref} does not match upstream {eff_src}:{out_name}"
                        )
                else:
                    actual_out_name = next((str(k) for k, ent in omap.items() if isinstance(ent, Mapping) and ent.get("artifact_ref") == eff_art.ref), None)
    return out_name or actual_out_name


@dataclass(frozen=True)
class MethodSpec:
    """Minimal, uniform execution descriptor for installed tools, single-file scripts, and registered methods."""

    method_id: str
    capability_version: str
    description: str
    argv_template: tuple[str, ...]
    entry_script: Path | None = None
    env_python: str | None = None
    placeholder_values: Mapping[str, str] = field(default_factory=dict)
    launch_env: Mapping[str, str] = field(default_factory=dict)
    input_roles: tuple[str, ...] = ()
    optional_roles: frozenset[str] = frozenset()
    input_defaults: Mapping[str, str] = field(default_factory=dict)  # role -> default_from source role
    expected_outputs: tuple[str, ...] = ()
    declared_outputs: tuple[str, ...] = ()
    output_types: Mapping[str, str] = field(default_factory=dict)
    parameter_defaults: Mapping[str, Any] = field(default_factory=dict)
    resources: Mapping[str, Any] = field(default_factory=lambda: dict(_DEFAULT_RESOURCES))
    gpu_resources: Mapping[str, Any] = field(default_factory=dict)
    verifier: Mapping[str, str] | None = None
    code_closure: str = "inline"
    source_mode: str = "script"  # "script" | "installed" | "registered"
    package_id: str | None = None
    package_version: str | None = None
    package_sha: str | None = None
    limitations: str = ""
    method_card: Mapping[str, Any] = field(default_factory=dict)
    input_slots: Mapping[str, Any] = field(default_factory=dict)
    env_id: str | None = None
    reusable: bool = False
    tier: str = ""
    local_deps: Mapping[str, str] = field(default_factory=dict)
    local_dep_bytes: Mapping[str, bytes] = field(default_factory=dict, repr=False)
    entry_bytes: bytes | None = field(default=None, repr=False)

    def to_summary(self) -> dict[str, Any]:
        req_params = sorted({
            pm for tok in self.argv_template for pm in _PARAM_PH_RE.findall(tok)
            if pm not in self.parameter_defaults
        })
        out: dict[str, Any] = {
            "id": self.method_id,
            "capability_version": self.capability_version,
            "description": self.description,
            "source_mode": self.source_mode,
            "inputs": list(self.input_roles),
            "optional_inputs": sorted(self.optional_roles),
            "input_defaults": dict(self.input_defaults),
            "outputs": list(self.declared_outputs or self.expected_outputs),
            "required_outputs": list(self.expected_outputs),
            "required_params": req_params,
            "parameter_defaults": dict(self.parameter_defaults),
            "gpu_required": self.resources.get("gpu") is not None,
            "gpu_optional": bool(self.gpu_resources),
            "has_verifier": self.verifier is not None,
            **({"tier": self.tier} if self.tier else {}),
        }
        if self.limitations:
            out["limitations_hint"] = (self.limitations[:87] + "...") if len(self.limitations) > 90 else self.limitations
        return out

    def to_detail(self) -> dict[str, Any]:
        """Full on-demand Method Card returned by gx_find(ref=<method_id>)."""
        return {
            **self.to_summary(),
            "limitations": self.limitations,
            "method_card": dict(self.method_card),
            "input_slots": dict(self.input_slots),
            "output_types": dict(self.output_types),
            "resources": dict(self.resources),
            **({"gpu_resources": dict(self.gpu_resources)} if self.gpu_resources else {}),
            "env_id": self.env_id,
            "env_python": self.env_python,
            "verifier": dict(self.verifier) if self.verifier else None,
            "argv_template": list(self.argv_template),
        }

    def to_bound_call(
        self,
        *,
        run_id: str,
        op_id: str,
        edges: Sequence[NamedInputEdge | Mapping[str, Any]],
        params: Mapping[str, Any] | None,
        ops: Mapping[str, Any] | None,
        artifacts: ArtifactStore,
        store: Store,
        budget_ref: str,
        effective_seeds: Sequence[int] | None = None,
        host_verifier: Mapping[str, str] | None = None,
    ) -> BoundCall:
        # 1. Normalize ordered NamedInputEdge[] preserving per-role seq (Bug #5 closure, zero bureaucracy!)
        role_counts: dict[str, int] = {}
        bound_edges: list[NamedInputEdge] = []
        skey_inputs: list[dict[str, Any]] = []
        for raw in edges:
            if isinstance(raw, NamedInputEdge):
                role, ref, out_name, src_ref = raw.role, raw.ref, raw.output, raw.source_ref
            else:
                role = str(raw["role"])
                ref = str(raw["ref"])
                out_name = raw.get("output")
                src_ref = raw.get("source_ref")
            art = artifacts.verify(ref, run_id=run_id)
            if src_ref is None and art.origin_ref:
                if store.conn.execute("SELECT 1 FROM jobs WHERE job_id=? AND run_id=?", (art.origin_ref, run_id)).fetchone():
                    src_ref = art.origin_ref
            # Resolve & validate upstream output name across direct jobs, reused artifacts, AND continued linked artifacts!
            out_name = validate_or_infer_upstream_output_name(
                store, artifacts, run_id, art, out_name=out_name, src_ref=src_ref, role=role,
            )
            if not out_name:
                mt = (art.media_type or "").lower()
                dman = _load_domain_manifests()
                if mt not in ("", "text/plain", "application/octet-stream"):
                    for ext_d, mt_d in dman["media_types"].items():
                        if mt_d and mt_d.lower() == mt:
                            out_name = f"{role}{ext_d}"
                            break
                if not out_name:
                    out_name = (
                        f"{role}.csv" if "csv" in mt
                        else f"{role}.tsv" if ("tab-separated" in mt or "tsv" in mt)
                        else f"{role}.json" if "json" in mt
                        else None
                    )
                if not out_name:
                    try:
                        head = artifacts.blob_path(art.ref, run_id=run_id).read_bytes()[:64].lstrip()
                        for rule in dman["sniff_rules"]:
                            if any(head.startswith(str(pr).encode("utf-8")) for pr in rule["prefixes"]):
                                out_name = f"{role}.{rule['ext']}"
                                break
                        if not out_name and head.startswith((b"{", b"[")):
                            out_name = f"{role}.json"
                    except Exception:
                        pass
            seq = role_counts.get(role, 0)
            role_counts[role] = seq + 1
            bound_edges.append(NamedInputEdge(role=role, ref=art.ref, output=out_name, seq=seq, origin="explicit", source_ref=src_ref))
            skey_inputs.append({"role": role, "seq": seq, "output": out_name, "sha256": art.sha256})

        # 1b. Apply manifest `default_from` input inheritance
        if self.input_defaults:
            edges_by_role: dict[str, list[tuple[NamedInputEdge, dict[str, Any]]]] = {}
            for be, si in zip(bound_edges, skey_inputs):
                edges_by_role.setdefault(be.role, []).append((be, si))
            for dst_role, src_role in self.input_defaults.items():
                if role_counts.get(dst_role, 0) == 0 and src_role in edges_by_role:
                    for be, si in edges_by_role[src_role]:
                        seq = role_counts.get(dst_role, 0)
                        role_counts[dst_role] = seq + 1
                        bound_edges.append(
                            NamedInputEdge(role=dst_role, ref=be.ref, output=be.output, seq=seq, origin="default_from", source_ref=be.source_ref)
                        )
                        skey_inputs.append({"role": dst_role, "seq": seq, "output": be.output, "sha256": si["sha256"]})

        # 2. Merge default parameters + caller params + bind effective_seeds into real execution seed params!
        eff_params = dict(self.parameter_defaults)
        if params:
            eff_params.update(params)
        if effective_seeds:
            seed_list = [int(s) for s in effective_seeds]
            argv_param_names = {pm for tok in self.argv_template for pm in _PARAM_PH_RE.findall(tok)}
            known_params = set(self.parameter_defaults) | argv_param_names
            if "seed" in known_params:
                eff_params["seed"] = seed_list[0]
            if "random_seed" in known_params:
                eff_params["random_seed"] = seed_list[0]
            if "seeds" in known_params:
                eff_params["seeds"] = ",".join(str(s) for s in seed_list) if isinstance(self.parameter_defaults.get("seeds"), str) else list(seed_list)
            if "num_seeds" in known_params:
                eff_params["num_seeds"] = len(seed_list)
            if "model_seeds" in known_params:
                eff_params["model_seeds"] = ",".join(str(s) for s in seed_list) if isinstance(self.parameter_defaults.get("model_seeds"), str) else list(seed_list)
            # Apply declarative domain request-JSON seed patches (e.g. JSON-embedded seed arrays in frozen plugins)
            seed_patches = _load_domain_manifests()["request_seed_patches"]
            for idx_e, be in enumerate(list(bound_edges)):
                for sp in seed_patches:
                    if be.role != sp["role"]:
                        continue
                    try:
                        req_doc = artifacts.read_json(be.ref, run_id=run_id)
                    except Exception:
                        req_doc = None
                    fld = sp["field"]
                    cpref = sp.get("capability_prefix", "")
                    if isinstance(req_doc, dict) and (fld in req_doc or (cpref and self.capability_version.startswith(cpref))):
                        if req_doc.get(fld) != seed_list:
                            patched = dict(req_doc)
                            patched[fld] = list(seed_list)
                            patched_bytes = json.dumps(patched, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8")
                            p_art = artifacts.seal(run_id, patched_bytes, media_type="application/json", object_type=sp.get("object_type", "gx.request/1"), origin_ref=f"seed_patch:{be.ref}")
                            with store.tx():
                                store.append(run_id, "source.derived", "engine", {"origin_run": run_id, "ref": p_art.ref, "parent_edges": [{"origin_run": run_id, "role": be.role, "ref": be.ref}]}, subject_id=p_art.ref)
                            bound_edges[idx_e] = NamedInputEdge(role=be.role, ref=p_art.ref, output=be.output or f"{be.role}.json", seq=be.seq, origin=be.origin, source_ref=be.source_ref)
                            skey_inputs[idx_e] = {"role": be.role, "seq": be.seq, "output": be.output or f"{be.role}.json", "sha256": p_art.sha256}

        # 3. Strip omitted optional `{in.ROLE?}` flags, normalize bound `{in.ROLE?}` -> `{in.ROLE}`,
        #    and expand site placeholders (`{data.N}`, `{weights.N}`, `{harness}`, `{env.prefix}`, `{env.bin.*}`).
        def _clean_in_tok(tok: str) -> tuple[bool, str]:
            for m in _IN_PH_RE.finditer(tok):
                r, seq_s, opt_q = m.group(1), m.group(2), m.group(3)
                cnt = role_counts.get(r, 0)
                if seq_s is not None:
                    if int(seq_s) >= cnt:
                        if opt_q == "?" and cnt == 0:
                            return True, tok
                        raise SchemaInvalid(f"{self.capability_version}: missing input {{{m.group(0)[1:-1]}}}")
                elif cnt == 0:
                    if opt_q == "?":
                        return True, tok
                    raise SchemaInvalid(f"{self.capability_version}: missing required input role {r!r}")
            norm = _IN_PH_RE.sub(
                lambda m: f"{{in.{m.group(1)}.{m.group(2)}}}" if m.group(2) is not None else f"{{in.{m.group(1)}}}",
                tok,
            )
            return False, norm

        eff_argv: list[str] = []
        raw_argv = list(self.argv_template)
        i = 0
        while i < len(raw_argv):
            tok = raw_argv[i]
            nxt = raw_argv[i + 1] if i + 1 < len(raw_argv) else None
            if nxt is not None and tok.startswith("--") and _IN_PH_RE.fullmatch(nxt):
                drop, norm_nxt = _clean_in_tok(nxt)
                if drop:
                    i += 2
                    continue
                eff_argv.extend([tok, norm_nxt])
                i += 2
                continue
            drop, norm_tok = _clean_in_tok(tok)
            if not drop:
                eff_argv.append(norm_tok)
            i += 1

        if self.placeholder_values:
            ph = self.placeholder_values
            eff_argv = [_BRACED_RE.sub(lambda m: ph.get(m.group(1), m.group(0)), t) for t in eff_argv]

        # Validate that an executable command actually remains after `/usr/bin/env KEY=VAL` prefix!
        cmd_idx = 0
        if eff_argv and eff_argv[0] == "/usr/bin/env":
            cmd_idx = 1
            while cmd_idx < len(eff_argv) and "=" in eff_argv[cmd_idx] and not eff_argv[cmd_idx].startswith("-"):
                cmd_idx += 1
        if cmd_idx >= len(eff_argv):
            raise SchemaInvalid(f"{self.capability_version}: empty command remaining in argv_template after expansion")

        # 4. Snapshot exact hashed script & local package/helper bytes into immutable ArtifactStore storage (zero TOCTOU drift!)
        eff_entry: str | None = str(self.entry_script) if self.entry_script is not None else None
        eff_launch_env = dict(self.launch_env)
        if self.source_mode == "script" and self.entry_script is not None and (self.entry_bytes is not None or self.entry_script.is_file()):
            sbytes = self.entry_bytes if self.entry_bytes is not None else self.entry_script.read_bytes()
            sart = artifacts.seal(run_id, sbytes, media_type="text/x-python", object_type="gx.script/1", origin_ref=f"script:{self.method_id}")
            if self.local_deps:
                bdir = artifacts.root / "script_bundles" / (self.package_sha or self.code_closure)
                bdir.mkdir(parents=True, exist_ok=True)
                def _write_snap(dst: Path, data: bytes) -> None:
                    want_sha = hashlib.sha256(data).hexdigest()
                    if not dst.is_file() or hashlib.sha256(dst.read_bytes()).hexdigest() != want_sha:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        tmp = dst.with_suffix(dst.suffix + f".tmp.{os.getpid()}")
                        tmp.write_bytes(data)
                        os.replace(tmp, dst)
                _write_snap(bdir / self.entry_script.name, sbytes)
                for rel_p, exp_sha in sorted(self.local_deps.items()):
                    if rel_p in self.local_dep_bytes:
                        d_raw = self.local_dep_bytes[rel_p]
                    else:
                        src_d = (self.entry_script.parent / rel_p).resolve()
                        if not src_d.is_file():
                            raise SchemaInvalid(f"local script dependency {rel_p!r} disappeared before snapshot")
                        d_raw = src_d.read_bytes()
                    if hashlib.sha256(d_raw).hexdigest() != exp_sha:
                        raise SchemaInvalid(f"local script dependency {rel_p!r} changed after hash calculation; re-submit")
                    _write_snap(bdir / rel_p, d_raw)
                eff_entry = str(bdir / self.entry_script.name)
                cur_pp = [x for x in eff_launch_env.get("PYTHONPATH", "").split(os.pathsep) if x and x != str(self.entry_script.parent)]
                eff_launch_env["PYTHONPATH"] = os.pathsep.join([str(bdir), *cur_pp])
            else:
                eff_entry = str(artifacts.blob_path(sart.ref, run_id=run_id))

        eff_base_resources = dict(self.resources)
        if self.gpu_resources and str(eff_params.get("device") or "").strip().lower() in ("cuda", "gpu"):
            eff_base_resources.update(self.gpu_resources)
        eff_ops = dict(ops) if ops else {}
        eff_env_py = self.env_python
        if "env_id" in eff_ops:
            req_eid = str(eff_ops.pop("env_id") or "").strip()
            if req_eid:
                s_envs = load_site_environments()
                if req_eid not in s_envs:
                    raise SchemaInvalid(f"unknown ops.env_id: {req_eid!r}")
                eff_env_py = str(s_envs[req_eid].get("python") or "") or eff_env_py
        # Opt-in GPU for ANY brain-authored script via ops={'gpu_mib': 16384} (forward-compatible with gpu_count)
        req_gpu_mib = eff_ops.pop("gpu_mib", None)
        req_gpu_count = eff_ops.pop("gpu_count", None)
        req_gpu_scope = eff_ops.pop("gpu_scope", None)
        if req_gpu_mib is not None:
            if isinstance(req_gpu_mib, bool) or not isinstance(req_gpu_mib, int) or req_gpu_mib <= 0:
                raise SchemaInvalid(f"ops.gpu_mib must be a positive integer, got {req_gpu_mib!r}")
            eff_base_resources["gpu"] = {
                "memory_mib": int(req_gpu_mib),
                "scope": str(req_gpu_scope or "script_gpu"),
                **({"count": int(req_gpu_count)} if req_gpu_count is not None else {}),
            }
        # Forward-compatible multi-GPU schema check (keeps STAGE0_DIFF=0 today; ready for multi-GPU Stage 0 upgrade!)
        if isinstance(eff_base_resources.get("gpu"), Mapping):
            g_spec = dict(eff_base_resources["gpu"])
            g_cnt = int(g_spec.pop("count", 1))
            if g_cnt < 1:
                raise SchemaInvalid(f"gpu.count must be >= 1, got {g_cnt}")
            if g_cnt > 1:
                raise SchemaInvalid(f"single-job multi-GPU (count={g_cnt}) requires Stage 0 multi-slot upgrade; launch {g_cnt} concurrent 1-GPU jobs with wait=False instead")
            eff_base_resources["gpu"] = g_spec
        ops_cfg = {"schema": "gx.ops/1", "job": [{"match": {"capabilities": [self.capability_version]}, "set": eff_ops}]} if eff_ops else None
        resolved = resolve_policy(
            self.capability_version,
            base_resources=eff_base_resources,
            ops_config=ops_cfg,
            limits=v3_limits_provider(),
            package_id=self.package_id,
            package_version=self.package_version,
            package_sha=self.package_sha,
        )
        skey = compute_science_key(
            self.capability_version,
            code_closure=self.code_closure,
            inputs=skey_inputs,
            params=eff_params,
            effective_seeds=list(effective_seeds) if effective_seeds is not None else None,
        )
        # Never allow brain-authored script to self-certify; installed verifiers & explicit host_verifier apply cleanly.
        eff_verifier = (
            dict(host_verifier)
            if host_verifier is not None
            else (dict(self.verifier) if self.source_mode == "installed" and self.verifier else None)
        )
        return BoundCall(
            run_id=run_id,
            op_id=op_id,
            capability_version=self.capability_version,
            argv_template=eff_argv,
            inputs=bound_edges,
            resolved=resolved,
            science_key=skey,
            budget_ref=budget_ref,
            params=eff_params,
            entry_script=eff_entry,
            expected_outputs=list(self.expected_outputs),
            output_types=dict(self.output_types),
            launch_env=eff_launch_env,
            verifier=eff_verifier,
            effective_seeds=list(effective_seeds) if effective_seeds is not None else None,
            env_python=eff_env_py,
        )


def _local_script_dep_hashes(script_path: Path, tree: ast.AST | None) -> tuple[dict[str, str], dict[str, bytes]]:
    """Hash & capture local sibling/package `.py` modules imported by a script (up to depth 3) for atomic snapshot & cache identity."""
    if tree is None:
        return {}, {}
    base = script_path.parent.resolve()
    deps: dict[str, str] = {}
    dep_bytes: dict[str, bytes] = {}
    queue: list[tuple[ast.AST, Path, int]] = [(tree, base, 0)]

    def _add_candidate(cand: Path, depth: int) -> None:
        try:
            rc = cand.resolve()
            rel = rc.relative_to(base).as_posix()
        except ValueError:
            return
        if rc == script_path or not rc.is_file() or rel in deps:
            return
        raw_d = rc.read_bytes()
        deps[rel] = hashlib.sha256(raw_d).hexdigest()
        dep_bytes[rel] = raw_d
        try:
            queue.append((ast.parse(raw_d.decode("utf-8"), filename=str(rc)), rc.parent, depth + 1))
        except Exception:
            pass

    def _resolve_dotted(root_dir: Path, dotted: str, extra_names: Sequence[str], depth: int) -> None:
        parts = [p for p in dotted.split(".") if p]
        for i in range(1, len(parts) + 1):
            sub = root_dir.joinpath(*parts[:i])
            _add_candidate(sub.with_suffix(".py"), depth)
            _add_candidate(sub / "__init__.py", depth)
        pkg_dir = root_dir.joinpath(*parts) if parts else root_dir
        for nm in extra_names:
            if nm and nm != "*":
                _add_candidate(pkg_dir / f"{nm}.py", depth)
                _add_candidate(pkg_dir / nm / "__init__.py", depth)

    while queue:
        cur_tree, cur_dir, depth = queue.pop(0)
        if depth >= 3:
            continue
        for node in ast.walk(cur_tree):
            if isinstance(node, ast.Import):
                for al in node.names:
                    _resolve_dotted(base, al.name, (), depth)
            elif isinstance(node, ast.ImportFrom):
                lvl = int(node.level or 0)
                if lvl > 0:
                    anc = cur_dir
                    for _ in range(lvl - 1):
                        anc = anc.parent
                    _resolve_dotted(anc, node.module or "", [al.name for al in node.names], depth)
                elif node.module:
                    _resolve_dotted(base, node.module, [al.name for al in node.names], depth)
    return deps, dep_bytes


def load_python_script_spec(
    script_path: Path | str,
    *,
    input_roles: Sequence[str] = (),
    param_names: Sequence[str] = (),
) -> MethodSpec:
    """Zero-ceremony loader for ANY `.py` script: uses `GX_METHOD_SPEC` if present, else runs plain Python directly."""
    p = Path(script_path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"script not found: {p}")
    raw = p.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    spec_doc: dict[str, Any] | None = None
    tree: ast.AST | None = None
    try:
        tree = ast.parse(raw.decode("utf-8"), filename=str(p))
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "GX_METHOD_SPEC" for t in node.targets):
                val = ast.literal_eval(node.value)
                if isinstance(val, Mapping):
                    spec_doc = dict(val)
                break
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "GX_METHOD_SPEC" and node.value is not None:
                val = ast.literal_eval(node.value)
                if isinstance(val, Mapping):
                    spec_doc = dict(val)
                break
    except (SyntaxError, ValueError, UnicodeDecodeError):
        spec_doc = None
    dep_hashes, dep_bytes = _local_script_dep_hashes(p, tree)
    closure_payload: dict[str, Any] = {"schema": "gx.v3.script/1", "sha256": sha, **({"deps": dep_hashes} if dep_hashes else {})}
    eff_closure = canonical_sha256(closure_payload)
    eff_pkg_sha = canonical_sha256({"sha256": sha, "deps": dep_hashes}) if dep_hashes else sha

    if spec_doc is not None:
        raw_id = str(spec_doc.get("id") or spec_doc.get("capability_id") or p.stem).strip()
        cap_id, cap_ver = raw_id.split("@", 1) if "@" in raw_id else (raw_id, str(spec_doc.get("version") or "1"))
        cap_ref = f"{cap_id}@{cap_ver}"
        roles: list[str] = []
        opt_roles: set[str] = set()
        for item in spec_doc.get("inputs") or ():
            if isinstance(item, str):
                roles.append(item)
            elif isinstance(item, Mapping):
                r = str(item.get("role") or item.get("name") or "").strip()
                if r:
                    roles.append(r)
                    if item.get("required") is False or str(item.get("cardinality") or "").startswith("0"):
                        opt_roles.add(r)
        outs: list[str] = []
        otypes: dict[str, str] = {}
        for item in spec_doc.get("outputs") or ():
            if isinstance(item, str):
                outs.append(item)
            elif isinstance(item, Mapping) and item.get("name"):
                on = str(item["name"])
                outs.append(on)
                if item.get("object_type"):
                    otypes[on] = str(item["object_type"])
        pdefaults = dict(spec_doc.get("parameter_defaults") or {})
        if "argv_template" in spec_doc and isinstance(spec_doc["argv_template"], list):
            argv = tuple(str(x) for x in spec_doc["argv_template"])
        elif "args" in spec_doc and isinstance(spec_doc["args"], list):
            argv = ("{env.python}", "-B", "{entry_script}", *(str(x) for x in spec_doc["args"]))
        else:
            a = ["{env.python}", "-B", "{entry_script}"]
            for r in roles:
                a.extend([f"--{r.replace('_', '-')}", f"{{in.{r}{'?' if r in opt_roles else ''}}}"])
            for pn in sorted(set(pdefaults) | set(param_names)):
                a.extend([f"--{pn.replace('_', '-')}", f"{{param.{pn}}}"])
            a.extend(["--out", "{out.dir}"])
            argv = tuple(a)
        res = {**_DEFAULT_SCRIPT_RESOURCES, **(spec_doc.get("resources") if isinstance(spec_doc.get("resources"), Mapping) else {})}
        gpu_res = dict(spec_doc["gpu_resources"]) if isinstance(spec_doc.get("gpu_resources"), Mapping) else {}
        env_id = str(spec_doc.get("env_id") or "") or None
        env_py: str | None = None
        if env_id:
            site_envs = load_site_environments()
            if env_id not in site_envs:
                raise SchemaInvalid(f"unknown env_id {env_id!r} declared in {p.name}")
            env_py = str(site_envs[env_id].get("python") or "") or None
        py_paths = [str(p.parent), *bio_library_paths()]
        decl_env = {"PYTHONPATH": os.pathsep.join(py_paths), "GX_WORK_DIR": str(p.parent), "GX_HARNESS_ROOT": str(harness_root())}
        return MethodSpec(
            method_id=cap_ref,
            capability_version=cap_ref,
            description=str(spec_doc.get("description") or f"Single-file script {p.name}"),
            argv_template=_with_gx_out_dir(argv),
            entry_script=p,
            env_python=env_py or resolve_default_science_python(),
            launch_env=decl_env,
            input_roles=tuple(roles),
            optional_roles=frozenset(opt_roles),
            expected_outputs=tuple(outs),
            output_types=otypes,
            parameter_defaults=pdefaults,
            resources=res,
            gpu_resources=gpu_res,
            code_closure=eff_closure,
            source_mode="script",
            package_id=cap_id,
            package_version=cap_ver,
            package_sha=eff_pkg_sha,
            method_card=dict(spec_doc.get("method_card") or {}) if isinstance(spec_doc.get("method_card"), Mapping) else {},
            input_slots=dict(spec_doc.get("input_slots") or {}) if isinstance(spec_doc.get("input_slots"), Mapping) else {},
            env_id=env_id,
            reusable=bool(spec_doc.get("reusable", False)),
            tier=str(spec_doc.get("tier") or "").strip().lower(),
            local_deps=dep_hashes,
            local_dep_bytes=dep_bytes,
            entry_bytes=raw,
        )

    # Plain Python script (no GX_METHOD_SPEC needed — Codex-native freedom!)
    src_text = raw.decode("utf-8", errors="ignore")
    stem = re.sub(r"[^a-zA-Z0-9_.-]+", "_", p.stem).strip("_") or "script"
    roles = list(dict.fromkeys(str(r) for r in input_roles))

    def _flag_for(name: str) -> str:
        dashed = f"--{name.replace('_', '-')}"
        raw_f = f"--{name}"
        if "_" in name and raw_f in src_text and dashed not in src_text:
            return raw_f
        return dashed

    a = ["{env.python}", "-B", "{entry_script}"]
    for r in roles:
        a.extend([_flag_for(r), f"{{in.{r}?}}"])
    for pn in dict.fromkeys(str(k) for k in param_names):
        a.extend([_flag_for(pn), f"{{param.{pn}}}"])
    # Only append `--out {out.dir}` when script expects `--out` (or has no argparse and handles sys.argv explicitly)
    if "--out" in src_text:
        a.extend(["--out", "{out.dir}"])
    py_paths = [str(p.parent), *bio_library_paths()]
    script_env = {"PYTHONPATH": os.pathsep.join(py_paths), "GX_WORK_DIR": str(p.parent)}
    return MethodSpec(
        method_id=p.name,
        capability_version=f"{stem}@local",
        description=f"Local Python script {p.name}",
        argv_template=_with_gx_out_dir(a),
        entry_script=p,
        env_python=resolve_default_science_python(),
        launch_env=script_env,
        input_roles=tuple(roles),
        optional_roles=frozenset(roles),
        expected_outputs=(),
        resources=dict(_DEFAULT_SCRIPT_RESOURCES),
        code_closure=eff_closure,
        source_mode="script",
        package_id=stem,
        package_version="local",
        package_sha=eff_pkg_sha,
        local_deps=dep_hashes,
        local_dep_bytes=dep_bytes,
        entry_bytes=raw,
    )


def load_installed_method_spec(catalog: Catalog, key: Key, capability_version: str) -> MethodSpec:
    """Load any installed GX plugin capability with full site placeholder expansion (0/224 leftover tokens)."""
    pm = load_package_method(catalog, key, capability_version)
    man = pm.manifest
    entry = man.get("entry") if isinstance(man.get("entry"), Mapping) else {}
    argv = tuple(str(x) for x in (entry.get("argv_template") or ()))
    launch_env = {str(k): str(v) for k, v in (entry.get("launch_env") or {}).items()}
    roles: list[str] = []
    req_roles: set[str] = set()
    opt_roles: set[str] = set()
    for tok in argv:
        for m in _IN_PH_RE.finditer(tok):
            r, opt_q = m.group(1), m.group(3)
            if r not in roles:
                roles.append(r)
            (opt_roles if opt_q == "?" else req_roles).add(r)
    # Only require outputs that are BOTH `required != False` AND regular files (not `dir:*`)!
    all_outs: list[str] = []
    req_outs: list[str] = []
    for o in man.get("outputs") or ():
        if not isinstance(o, Mapping) or not o.get("name"):
            continue
        oname = str(o["name"])
        all_outs.append(oname)
        okind = str(o.get("kind") or "").lower()
        if o.get("required", True) is not False and not okind.startswith("dir:"):
            req_outs.append(oname)
    mc = (man.get("applicable_domain") or {}).get("gx.method_contract/1") or {}
    in_slots = mc.get("input_slots") if isinstance(mc, Mapping) else {}
    in_defaults: dict[str, str] = {}
    if isinstance(in_slots, Mapping):
        for slot_name, slot_cfg in in_slots.items():
            if isinstance(slot_cfg, Mapping) and isinstance(slot_cfg.get("default_from"), str) and slot_cfg["default_from"].strip():
                in_defaults[str(slot_name)] = slot_cfg["default_from"].strip()
    out_meta = mc.get("output_slots") if isinstance(mc, Mapping) else {}
    otypes = {
        str(k): str(v["object_type"])
        for k, v in (out_meta or {}).items()
        if isinstance(v, Mapping) and v.get("object_type")
    }
    env_py, ph_vals = resolve_manifest_placeholders(man)
    mcard = man.get("method_card") if isinstance(man.get("method_card"), Mapping) else {}
    fam = str(mcard.get("family") or "").strip().lower()
    is_reusable = (not bool(mc.get("disable_cross_node_reuse"))) and (fam not in _NON_REUSABLE_FAMILIES)
    return MethodSpec(
        method_id=capability_version,
        capability_version=capability_version,
        description=str(mcard.get("objective") or pm.package.manifest.description or ""),
        argv_template=argv,
        entry_script=pm.entry_script_path,
        env_python=env_py,
        placeholder_values=ph_vals,
        launch_env=launch_env,
        input_roles=tuple(roles),
        optional_roles=frozenset((opt_roles - req_roles) | set(in_defaults.keys())),
        input_defaults=in_defaults,
        expected_outputs=tuple(req_outs),
        declared_outputs=tuple(all_outs),
        output_types=otypes,
        parameter_defaults=dict(man.get("parameter_defaults") or {}),
        resources=dict(man.get("resources") or _DEFAULT_RESOURCES),
        verifier=dict(pm.verifier) if pm.verifier else None,
        code_closure=canonical_sha256({"schema": "gx.v3.installed/1", "pkg": pm.package.pin.digest, "cap": capability_version}),
        source_mode="installed",
        package_id=pm.package.pin.id,
        package_version=pm.package.pin.version,
        package_sha=pm.package.pin.digest,
        limitations=str(man.get("limitations") or "").strip(),
        method_card=dict(mcard),
        input_slots=dict(in_slots) if isinstance(in_slots, Mapping) else {},
        env_id=str(man.get("env_id") or "") or None,
        reusable=is_reusable,
    )


class UnifiedCatalog:
    """Single source of truth for discovery (`search`) and execution (`resolve`): every found method is runnable."""

    def __init__(self, *, load_installed: bool = True, work_dir: Path | None = None) -> None:
        self._work_dir = Path(work_dir).resolve() if work_dir else None
        self._methods: dict[str, MethodSpec] = {}
        self._callables: dict[str, tuple[Callable[..., Any], dict[str, Any]]] = {}
        self._installed_loaded = False
        self._load_installed = load_installed

    def _ensure_installed(self) -> None:
        if self._installed_loaded or not self._load_installed:
            return
        self._installed_loaded = True
        try:
            cat = Catalog.current()
        except Exception:
            return
        for key in sorted(cat.keys()):
            try:
                pkg = cat.verified(key)
            except Exception:
                continue
            if not any(e.contract == "capability" for e in pkg.manifest.extensions):
                continue
            for rel, data in sorted(pkg.files.items()):
                if not rel.endswith(".json") or rel == "gx_plugin.json":
                    continue
                try:
                    doc = strict_json_loads(data, require_object=True)
                except Exception:
                    continue
                man = doc.get("manifest")
                if not isinstance(man, Mapping) or "capability_id" not in man or "version" not in man:
                    continue
                cap_ver = f"{man['capability_id']}@{man['version']}"
                if cap_ver not in self._methods:
                    try:
                        self._methods[cap_ver] = load_installed_method_spec(cat, key, cap_ver)
                    except Exception:
                        continue
        # Also discover optional zero-ceremony library methods in gx_libs/methods/ (including domain subdirs like bio/, chem/, omics/)
        mdir = harness_root() / "gx_libs" / "methods"
        if mdir.is_dir():
            for pyf in sorted(mdir.rglob("*.py")):
                if any(part.startswith("_") for part in pyf.relative_to(mdir).parts):
                    continue
                try:
                    sp = load_python_script_spec(pyf)
                    if sp.method_id not in self._methods:
                        self._methods[sp.method_id] = sp
                except Exception:
                    continue

    def add_tool(self, name: str, fn: Callable[..., Any], *, description: str = "", kind: str = "tool") -> dict[str, Any]:
        meta = {"id": name, "kind": kind, "description": description or (fn.__doc__ or "").strip().splitlines()[0] if (description or fn.__doc__) else ""}
        self._callables[name] = (fn, meta)
        return meta

    def add_mcp(self, name: str, *, server: str, tool_name: str, handler: Callable[..., Any], description: str = "") -> dict[str, Any]:
        meta = {"id": name, "kind": "mcp", "server": server, "tool_name": tool_name, "description": description}
        self._callables[name] = (handler, meta)
        return meta

    def register_method(self, spec: MethodSpec) -> dict[str, Any]:
        self._methods[spec.method_id] = spec
        return spec.to_summary()

    def get_callable(self, name: str) -> Callable[..., Any] | None:
        item = self._callables.get(name)
        return item[0] if item else None

    def resolve_method(
        self,
        name: str,
        *,
        work_dir: Path | None = None,
        input_roles: Sequence[str] = (),
        param_names: Sequence[str] = (),
    ) -> MethodSpec | None:
        # 1. Explicit registered method
        if name in self._methods:
            return self._methods[name]
        # 2. Direct script path (absolute or relative to work_dir) -> instant Codex-native script execution!
        wdir = work_dir or self._work_dir
        cand = Path(name)
        if not cand.is_absolute() and wdir is not None:
            cand = (wdir / name)
        if cand.suffix == ".py" and cand.is_file():
            return load_python_script_spec(cand, input_roles=input_roles, param_names=param_names)
        if wdir is not None and not name.endswith(".py"):
            cand_py = wdir / f"{name}.py"
            if cand_py.is_file():
                return load_python_script_spec(cand_py, input_roles=input_roles, param_names=param_names)
        # 3. Installed GX capability (exact or latest version by capability_id prefix)
        self._ensure_installed()
        if name in self._methods:
            return self._methods[name]
        # Match bare capability_id without @version (pick highest semantic version: @10 > @9!)
        matches = [m for mid, m in self._methods.items() if mid.split("@", 1)[0] == name]
        if matches:
            matches.sort(key=lambda m: _version_sort_key(m.capability_version))
            return matches[-1]
        return None

    def describe_method(self, name: str, *, work_dir: Path | None = None) -> dict[str, Any] | None:
        if name in ("post_filter", "post_filter@builtin"):
            return dict(_BUILTIN_POST_FILTER_CARD)
        if name in self._callables:
            return dict(self._callables[name][1])
        spec = self.resolve_method(name, work_dir=work_dir)
        if spec is not None:
            return spec.to_detail()
        return None

    def _dedup_methods(self) -> list[tuple[MethodSpec, list[str]]]:
        groups: dict[str, list[MethodSpec]] = {}
        for spec in self._methods.values():
            groups.setdefault(spec.method_id.split("@", 1)[0], []).append(spec)
        return [
            (specs[-1], [s.capability_version for s in specs])
            for base in sorted(groups)
            for specs in (sorted(groups[base], key=lambda m: _version_sort_key(m.capability_version)),)
        ]

    def compatible_methods_for(
        self,
        *,
        object_type: str | None = None,
        media_type: str | None = None,
        filename: str | None = None,
        json_schema: str | None = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Suggest compatible downstream methods by object_type, JSON schema, media_type, or file extension."""
        if not self._load_installed:
            return []
        self._ensure_installed()
        aliases, overlay_slots = _schema_compatibility()
        ot = (object_type or "").strip().lower()
        js = (json_schema or "").strip().lower()
        mt = (media_type or "").strip().lower()
        ext = Path(filename).suffix.lower().lstrip(".") if filename else ""
        dman = _load_domain_manifests()
        fmt_map: dict[str, set[str]] = {"csv": {"csv", "table"}, "tsv": {"tsv", "table"}, "xlsx": {"xlsx", "table"}}
        for dext, dtoks in (dman["format_map"] or {}).items():
            fmt_map.setdefault(dext, set()).update(dtoks)
        toks = set(fmt_map.get(ext, ()))
        for mtok, mvals in (dman["media_tokens"] or {}).items():
            if mtok in mt:
                toks.update(mvals)
        primary_types: set[str] = set()
        for t in (ot, js):
            if t and t not in ("gx.fetched/1", "gx.work_output/1", "gx.local_input/1", "gx.continuation_data/1"):
                primary_types.add(t)
                primary_types |= aliases.get(t, set())
        toks |= primary_types
        if not toks:
            return []
        scored: list[tuple[int, str, dict[str, Any]]] = []
        for spec, _ in self._dedup_methods():
            mbase = spec.method_id.split("@", 1)[0].lower()
            stypes = {str(s.get("object_type") or "").lower() for s in (spec.input_slots or {}).values() if isinstance(s, Mapping) and s.get("object_type")}
            stypes |= overlay_slots.get(mbase, set())
            expanded_stypes = set(stypes)
            for st in list(stypes):
                expanded_stypes |= aliases.get(st, set())
            ad_blob = json.dumps((spec.method_card or {}).get("applicable_domain") or {}, ensure_ascii=False).lower()
            sc = (60 if primary_types and (primary_types & expanded_stypes) else 0) + sum(
                30 if t in expanded_stypes else (10 if len(t) >= 3 and t in ad_blob else 0) for t in toks
            )
            if sc > 0:
                if spec.tier == "general":
                    sc += 25
                scored.append((-sc, spec.method_id, {"id": spec.method_id, "family": (spec.method_card or {}).get("family"), "inputs": list(spec.input_roles), "description": spec.description[:120]}))
        if toks & {"table", "csv"}:
            scored.append((-40, "post_filter", {"id": "post_filter", "family": "filter", "inputs": ["table"], "description": _BUILTIN_POST_FILTER_CARD["description"][:120]}))
        scored.sort(key=lambda x: (x[0], x[1]))
        return [x[2] for x in scored[:max(1, min(30, int(limit)))]]

    def _discover_workspace_scripts(self, extra_work_dirs: Sequence[Path] = ()) -> list[dict[str, Any]]:
        """Discover executable/scientific scripts across work/, work/out/, and ancestor runs (e.g. .py, .cpp, .sh, .R)."""
        exts = {".py", ".cpp", ".cc", ".c", ".sh", ".r", ".jl"}
        out: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        dirs: list[tuple[Path, str]] = []
        if self._work_dir and self._work_dir.is_dir():
            dirs.append((self._work_dir, ""))
        for idx, ad in enumerate(extra_work_dirs, start=1):
            p_ad = Path(ad)
            if p_ad.is_dir() and (not self._work_dir or p_ad.resolve() != self._work_dir.resolve()):
                dirs.append((p_ad, f"prev{idx}:"))
        for base, prefix in dirs:
            scan_roots = [base] + ([base / "out"] if (base / "out").is_dir() else [])
            for sr in scan_roots:
                for f in sorted(sr.iterdir()):
                    if not f.is_file() or f.name.startswith(".") or f.suffix.lower() not in exts:
                        continue
                    rstr = str(f.resolve())
                    if rstr in seen_paths:
                        continue
                    seen_paths.add(rstr)
                    rel = f.relative_to(base).as_posix()
                    out.append({"id": f"{prefix}{rel}", "kind": "script", "path": rstr, "description": f"Workspace script {prefix}{rel}"})
        return out

    def search(self, *, query: str | None = None, kind: str | None = None, limit: int = 30, extra_work_dirs: Sequence[Path] = ()) -> list[dict[str, Any]]:
        self._ensure_installed()
        kn = {"skills": "skill", "methods": "method", "scripts": "script", "tools": "tool", "libraries": "library"}.get((kind or "").strip().lower(), (kind or "").strip().lower() or None)
        q = (query or "").strip().lower()
        front_items: list[dict[str, Any]] = []
        if kn in (None, "method", "tool", "filter"):
            front_items.append({"id": _BUILTIN_POST_FILTER_CARD["id"], "kind": _BUILTIN_POST_FILTER_CARD["kind"], "source_mode": "builtin", "description": _BUILTIN_POST_FILTER_CARD["description"], "inputs": list(_BUILTIN_POST_FILTER_CARD["inputs"])})
        if kn in (None, "tool", "mcp", "method"):
            front_items.extend(dict(meta) for _, (_, meta) in sorted(self._callables.items()))
        if kn in (None, "library", "object", "bridge"):
            front_items.extend(dict(lib) for lib in _direct_libraries() if kn in (None, "library", lib["kind"]))
        script_items = self._discover_workspace_scripts(extra_work_dirs) if kn in (None, "method", "script") else []
        method_items: list[dict[str, Any]] = []
        if kn in (None, "method"):
            if "@" in q:
                method_items = [{"kind": "method", **self._methods[m].to_summary(), "_meta": self._methods[m]} for m in sorted(self._methods)]
            else:
                deduped = self._dedup_methods()
                deduped.sort(key=lambda pair: (0 if pair[0].tier == "general" else 1, pair[0].method_id))
                method_items = [{"kind": "method", **sp.to_summary(), **({"versions": vs} if len(vs) > 1 else {}), "_meta": sp} for sp, vs in deduped]
        skill_items = discover_optional_skills(include_keywords=bool(q)) if (kn == "skill" or (kn is None and q)) else []
        clean = lambda it: {k: v for k, v in it.items() if not k.startswith("_")}

        if q:
            all_items = [*front_items, *method_items, *script_items, *skill_items]
            if "@" in q:
                exact = [clean(it) for it in all_items if str(it.get("id") or "").lower() == q]
                if exact:
                    return exact[:limit]
            dman = _load_domain_manifests()
            raw_toks = [t for t in re.split(r"[\s/_.,;:+()-]+", q) if t]
            exp_toks = [
                *raw_toks,
                *(val for t in raw_toks for suf, val in dman["suffix_aliases"].items() if len(t) > len(suf) + 1 and t.endswith(suf)),
                *(t for ak, av in dman["search_aliases"].items() if ak in q for t in av.split() if t),
            ]
            tok_groups = [[tok, *((tok[:-5],) if len(tok) > 7 and tok.endswith("ation") else (tok[:-3],) if len(tok) > 5 and tok.endswith("ing") else (tok[:-3] + "y",) if len(tok) > 5 and tok.endswith("ies") else (tok[:-2],) if len(tok) > 4 and tok.endswith(("ed", "es")) else (tok[:-1],) if len(tok) > 3 and tok.endswith("s") else ())] for tok in dict.fromkeys(exp_toks)]
            want_skill = q in ("skill", "skills") or bool({"skill", "skills"} & set(raw_toks))
            scored: list[tuple[int, str, dict[str, Any]]] = []
            for it in all_items:
                iid = str(it.get("id") or "").lower()
                sp = it.get("_meta")
                parts = [str(it.get("description") or ""), str(it.get("title") or ""), str(it.get("_keywords") or "")]
                if isinstance(sp, MethodSpec):
                    mc = sp.method_card or {}
                    ad_raw = mc.get("applicable_domain")
                    ad_txt = " ".join(str(x) for v in (ad_raw.values() if isinstance(ad_raw, Mapping) else ()) for x in (v if isinstance(v, (list, tuple)) else [v]))
                    parts.extend([str(mc.get("family") or ""), str(mc.get("mechanism") or ""), str(mc.get("estimator") or ""), ad_txt, " ".join(sp.input_roles), " ".join(str(s.get("object_type") or "") for s in (sp.input_slots or {}).values() if isinstance(s, Mapping)), " ".join(str(v) for v in (sp.output_types or {}).values())])
                blob = f"{iid} {' '.join(parts)}".lower()
                sc = (50 if want_skill and it.get("kind") == "skill" else 0) + (100 if iid == q else (40 if q in iid else 0))
                for cs in tok_groups:
                    sc += 12 if any(c in iid for c in cs) else (8 if any(c in blob for c in cs) else 0)
                if sc > 0:
                    if isinstance(sp, MethodSpec):
                        if sp.tier == "general":
                            sc += 25
                        if sp.resources.get("gpu") or sp.gpu_resources:
                            sc += 6
                    scored.append((-sc, iid, clean(it)))
            scored.sort(key=lambda x: (x[0], x[1]))
            return [x[2] for x in scored][:limit]

        if kn in ("skill", "script"):
            return [clean(x) for x in (skill_items if kn == "skill" else script_items)[:limit]]
        out = [clean(x) for x in front_items[:limit]]
        rem = max(0, limit - len(out))
        if not rem:
            return out
        if method_items and script_items:
            m_q = min(len(method_items), max(rem - len(script_items), (rem + 1) // 2))
            s_q = min(len(script_items), rem - m_q)
            m_q = min(len(method_items), rem - s_q)
            return [*out, *(clean(x) for x in method_items[:m_q]), *(clean(x) for x in script_items[:s_q])][:limit]
        return [*out, *(clean(x) for x in method_items[:rem]), *(clean(x) for x in script_items[: max(0, rem - len(method_items))])][:limit]
