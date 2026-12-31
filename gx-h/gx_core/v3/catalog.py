"""Unified zero-ceremony Method Catalog for GX v3 (zero p0, zero bio imports).

One seamless path from discovery (`search`) to execution (`prepare_call`):
  - Any brain-written `.py` script in `work/` runs directly (with or without `GX_METHOD_SPEC`).
  - Any Python callable (`add_tool`) or MCP handler (`add_mcp`) registers in 1 line.
  - All 224 installed GX capabilities load on demand with full `{harness}`, `{workspace}`,
    `{env.prefix}`, `{env.bin.*}`, `{data.N}`, and `{weights.N}` resolution (0 leftover tokens).
"""
from __future__ import annotations

import ast, hashlib, json, math, os, re, shutil, sys, uuid
from dataclasses import dataclass, field
from pathlib import Path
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
WS_MAX_FILE_BYTES = 256 * 1024 * 1024
WS_MAX_TOTAL_BYTES = 512 * 1024 * 1024
WS_MAX_ENTRIES = 1024
_WS_LAUNCHER_SRC = """import hashlib, json, os, shutil, sys
from pathlib import Path

map_p = Path(sys.argv[1]).resolve()
sep = sys.argv.index("--", 2)
user_args = sys.argv[sep + 1:]
doc = json.loads(map_p.read_text(encoding="utf-8"))
in_root = map_p.parent.parent
work = Path.cwd().resolve()
out_dir = Path(os.environ["GX_OUT_DIR"]).resolve()
out_dir.mkdir(parents=True, exist_ok=True)
by_slot = {}
for child in in_root.iterdir():
    if child.is_dir() and "_" in child.name:
        pref = child.name.split("_", 1)[0]
        if pref.isdigit():
            files = [p for p in child.iterdir() if p.is_file()]
            if files:
                by_slot[int(pref)] = files[0]
for ent in doc.get("files") or ():
    rel = str(ent["path"]).replace("\\\\", "/").lstrip("/")
    if not rel or rel == "out" or rel.startswith("out/") or ".." in Path(rel).parts:
        raise SystemExit(f"unsafe workspace snapshot path: {rel!r}")
    src = by_slot.get(int(ent["edge_index"]))
    if src is None or not src.is_file():
        raise SystemExit(f"missing staged file for {rel!r} (slot {ent['edge_index']})")
    if hashlib.sha256(src.read_bytes()).hexdigest() != str(ent["sha256"]):
        raise SystemExit(f"sha256 mismatch for staged file {rel!r}")
    dst = (work / rel).resolve()
    if not dst.is_relative_to(work):
        raise SystemExit(f"path escapes job work dir: {rel!r}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
out_link = work / "out"
if out_link.exists() or out_link.is_symlink():
    raise SystemExit("conflicting 'out' path in isolated job work dir")
os.symlink(str(out_dir), str(out_link))
if os.path.realpath(out_link) != os.path.realpath(out_dir):
    raise SystemExit("work/out alias target mismatch")
entry_p = (work / str(doc["entry"])).resolve()
if not entry_p.is_file() or not entry_p.is_relative_to(work):
    raise SystemExit(f"missing restored entry script: {doc.get('entry')!r}")
env = dict(os.environ)
orig_wd = str(env.get("GX_WORK_DIR") or "")
env["GX_WORK_DIR"] = str(work)
pp = [str(work)] + [x for x in env.get("PYTHONPATH", "").split(os.pathsep) if x and x != orig_wd]
env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(pp))
os.execvpe(sys.executable, [sys.executable, "-B", str(entry_p), *user_args], env)
"""
_WS_LAUNCHER_SHA = hashlib.sha256(_WS_LAUNCHER_SRC.encode("utf-8")).hexdigest()


def _seal_or_reuse_internal(store: Store, artifacts: ArtifactStore, run_id: str, data: bytes, *, media_type: str, object_type: str, origin_ref: str) -> Any:
    """Idempotently seal internal launcher/script/workspace artifacts so identical op_id replays keep exact refs."""
    sha = hashlib.sha256(data).hexdigest()
    row = store.conn.execute("SELECT ref FROM artifacts WHERE run_id=? AND object_type=? AND origin_ref=? AND sha256=? LIMIT 1", (run_id, object_type, origin_ref, sha)).fetchone()
    if row is not None:
        try:
            return artifacts.verify(str(row["ref"]), run_id=run_id)
        except Exception:
            pass
    return artifacts.seal(run_id, data, media_type=media_type, object_type=object_type, origin_ref=origin_ref)


def validate_dataset_manifest(raw: bytes | Mapping[str, Any]) -> dict[str, Any]:
    """Validate a `gx.dataset_manifest/1` reference for large/directory datasets (TB Cryo-EM, Zarr, MD, FITS)."""
    doc = dict(raw) if isinstance(raw, Mapping) else strict_json_loads(raw, require_object=True)
    if doc.get("schema") != "gx.dataset_manifest/1":
        raise SchemaInvalid(f"expected schema 'gx.dataset_manifest/1', got {doc.get('schema')!r}")
    root_uri = str(doc.get("root_uri") or "").strip()
    if not root_uri:
        raise SchemaInvalid("gx.dataset_manifest/1 requires non-empty root_uri")
    ver = str(doc.get("version") or "").strip()
    croot = str(doc.get("content_root") or "").strip()
    vmode = str(doc.get("verification") or "exploratory").strip().lower()
    local_verified = True
    if root_uri.startswith("file://"):
        lpath = Path(root_uri[7:]).resolve()
        if not lpath.exists():
            raise SchemaInvalid(f"dataset manifest local root_uri does not exist: {root_uri!r}")
        if lpath.is_file() and re.fullmatch(r"sha256:[0-9a-f]{64}", croot):
            local_verified = hashlib.sha256(lpath.read_bytes()).hexdigest() == croot.split(":", 1)[1]
        else:
            local_verified = False
    return {
        "schema": "gx.dataset_manifest/1", "root_uri": root_uri, "version": ver, "content_root": croot,
        "files": doc.get("files"), "bytes": doc.get("bytes"), "verification": vmode,
        "trusted_reusable": bool(local_verified and vmode == "immutable_version" and ver.lower() not in ("", "latest", "head", "current") and re.fullmatch(r"sha256:[0-9a-f]{64}", croot)),
    }
_NON_REUSABLE_FAMILIES: frozenset[str] = frozenset({"public_literature_search", "public_literature_acquisition", "public_archive_search", "public_archive_acquisition", "community_source_search"})
_SITE_ENV_CACHE: dict[tuple[str, str, str], dict[str, dict[str, Any]]] = {}
_UNVERIFIED_LARGE_SKEYS: set[str] = set()


def is_unverified_large_skey(science_key: str) -> bool:
    return bool(science_key and science_key in _UNVERIFIED_LARGE_SKEYS)

_BUILTIN_POST_FILTER_CARD: dict[str, Any] = {
    "id": "post_filter", "capability_version": "post_filter@builtin", "kind": "filter", "source_mode": "builtin",
    "description": "Deterministic 0-GPU table filter preserving full denominator, excluding failed/retracted rows, and logging post-hoc threshold shifts.",
    "inputs": ["table"], "optional_inputs": ["table"],
    "params": {
        "rows": "optional inline list[dict] (omit when passing inputs=[{'role':'table','ref':...}])",
        "metric": "required numeric column name to filter on", "threshold": "required numeric threshold",
        "direction": "optional comparison: le|lt|ge|gt|eq|abs_le|abs_lt|abs_ge|abs_gt (default le)",
        "id_field": "optional row identifier column (default id)", "sheet": "optional Excel sheet name when input table is .xlsx",
        "criteria_version": "optional version tag (auto-generated if omitted)", "missing_rule": "exclude|include (default exclude)", "post_hoc": "optional bool",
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
    out: dict[str, Any] = {
        "paths": [], "libraries": [], "search_aliases": {}, "suffix_aliases": {},
        "media_types": {}, "media_tokens": {}, "sniff_rules": [], "request_seed_patches": [],
        "schema_compatibility": {"aliases": [], "method_slots": {}}, "format_map": {}, "uri_shorthands": {},
    }
    libs_dir = root / "gx_libs"
    if not libs_dir.is_dir():
        return out
    files = sorted(libs_dir.glob("direct_*_libraries.json")) + (sorted((libs_dir / "domains").glob("*.json")) if (libs_dir / "domains").is_dir() else [])
    for p in files:
        try:
            doc = strict_json_loads(p.read_bytes(), require_object=True)
        except Exception:
            continue
        out["paths"].extend(str(x) for x in (doc.get("paths") or ()) if str(x) not in out["paths"])
        out["libraries"].extend(dict(x) for x in (doc.get("libraries") or ()) if isinstance(x, Mapping))
        for k_map in ("search_aliases", "suffix_aliases", "media_types"):
            for k, v in (doc.get(k_map) or {}).items():
                if isinstance(v, str):
                    out[k_map][str(k).lower()] = v.lower() if k_map != "media_types" else v
        for k_lst, strip_dot in (("media_tokens", False), ("format_map", True)):
            for k, vals in (doc.get(k_lst) or {}).items():
                if isinstance(vals, Sequence) and not isinstance(vals, (str, bytes)):
                    kk = str(k).lower().lstrip(".") if strip_dot else str(k).lower()
                    out[k_lst].setdefault(kk, []).extend(str(t).lower() for t in vals)
        out["sniff_rules"].extend(dict(sr) for sr in (doc.get("sniff_rules") or ()) if isinstance(sr, Mapping) and sr.get("prefixes") and sr.get("ext"))
        out["request_seed_patches"].extend({str(k): str(v) for k, v in sp.items() if isinstance(v, str)} for sp in (doc.get("request_seed_patches") or ()) if isinstance(sp, Mapping) and sp.get("role") and sp.get("field"))
        if isinstance(sc := doc.get("schema_compatibility"), Mapping):
            out["schema_compatibility"]["aliases"].extend([str(x) for x in g] for g in (sc.get("aliases") or ()) if isinstance(g, Sequence) and not isinstance(g, (str, bytes)))
            for mb, tps in (sc.get("method_slots") or {}).items():
                if isinstance(tps, Sequence) and not isinstance(tps, (str, bytes)):
                    out["schema_compatibility"]["method_slots"].setdefault(str(mb).lower(), []).extend(str(t) for t in tps)
        for pref, cfg in (doc.get("uri_shorthands") or {}).items():
            if isinstance(cfg, Mapping) and isinstance(cfg.get("default"), str):
                out["uri_shorthands"][str(pref).lower().rstrip(":")] = {str(k): str(v) for k, v in cfg.items() if isinstance(v, str)}
    return out


def resolve_default_science_python() -> str:
    """Unified default scientific Python shared by gx_exec, gx_run('./script.py'), and blind seats (zero split-brain)."""
    for cand in (os.environ.get("GX_SCI_PYTHON"), shutil.which("python3"), shutil.which("python"), sys.executable):
        if cand and os.access(cand, os.X_OK):
            return os.path.abspath(cand)
    return sys.executable


def domain_uri_shorthands(hroot: Path | None = None) -> dict[str, dict[str, str]]:
    return _load_domain_manifests(hroot)["uri_shorthands"]


def domain_media_types(hroot: Path | None = None) -> dict[str, str]:
    return _load_domain_manifests(hroot)["media_types"]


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


_PLAIN_PLUGIN_LAYERS: dict[str, tuple[str, tuple[str, ...]]] = {
    "macro_module": ("macro_modules", (".md", ".json")),
    "sub_module": ("sub_modules", (".md", ".py", ".json")),
    "workflow": ("workflows", (".md", ".json")),
    "database": ("databases", (".json", ".md")),
}


def _plain_plugin_roots(hroot: Path | None = None) -> list[Path]:
    roots = [(hroot or harness_root()).resolve() / "gx_libs"]
    from .memory import station_memory_dir
    mdir = station_memory_dir(None)
    if mdir is not None and mdir.is_dir():
        roots.append(mdir)
    return roots


def discover_plain_plugins(
    layer: str | None = None, hroot: Path | None = None, *, include_keywords: bool = False,
) -> list[dict[str, Any]]:
    """Zero-ceremony discovery of 5-layer plain-file plugins (macro_modules, sub_modules, workflows, databases)."""
    layers = [layer] if layer in _PLAIN_PLUGIN_LAYERS else list(_PLAIN_PLUGIN_LAYERS)
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for lname in layers:
        dname, exts = _PLAIN_PLUGIN_LAYERS[lname]
        for root in _plain_plugin_roots(hroot):
            ldir = root / dname
            if not ldir.is_dir():
                continue
            for p in sorted(ldir.iterdir()):
                if not p.is_file() or p.name.startswith(".") or p.suffix.lower() not in exts:
                    continue
                raw = p.read_text(encoding="utf-8", errors="replace")
                pid = p.stem
                title = p.stem
                desc = p.stem
                if p.suffix.lower() == ".json":
                    try:
                        doc = strict_json_loads(raw, require_object=True)
                        pid = str(doc.get("id") or p.stem)
                        title = str(doc.get("title") or doc.get("name") or pid)
                        desc = str(doc.get("description") or title)
                    except Exception:
                        pass
                else:
                    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
                    title = lines[0].lstrip("#").strip() if lines else p.stem
                    desc = next((ln for ln in lines[1:] if not ln.startswith("#")), title)
                key = (lname, pid)
                if key in seen:
                    continue
                seen.add(key)
                ent: dict[str, Any] = {
                    "id": pid, "kind": lname, "layer": lname,
                    "path": str(p.resolve()), "title": title[:120], "description": desc[:160],
                }
                if include_keywords:
                    ent["_keywords"] = raw[:2000].lower()
                out.append(ent)
    return out


def read_plain_plugin(name: str, *, layer: str | None = None, hroot: Path | None = None) -> dict[str, Any] | None:
    target = str(name or "").strip()
    if not target:
        return None
    for it in discover_plain_plugins(layer=layer, hroot=hroot, include_keywords=False):
        p = Path(it["path"])
        if it["id"] == target or p.stem == target or p.name == target:
            text = p.read_text(encoding="utf-8", errors="replace")
            res: dict[str, Any] = {
                "id": it["id"], "kind": it["kind"], "layer": it["layer"],
                "path": it["path"], "title": it["title"], "content": text,
            }
            if p.suffix.lower() == ".json":
                try:
                    res["data"] = strict_json_loads(text, require_object=True)
                except Exception:
                    pass
            return res
    return None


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
                norm_adm["inputs"] = [{**dict(inp), "artifact_ref": inp.get("artifact_ref") or inp.get("ref")} if isinstance(inp, Mapping) else inp for inp in norm_adm["inputs"]]
            compat_ctx = _CompatVerifierContext(ctx, hroot) if ctx is not None else None
            try:
                return orig_eval(run_id=run_id, job_id=job_id, capability=capability, staged_files=staged_files, admission=norm_adm, ctx=compat_ctx, host_python=sys.executable, **kwargs)
            except TypeError:
                return orig_eval(run_id=run_id, job_id=job_id, capability=capability, staged_files=staged_files, admission=norm_adm, ctx=compat_ctx)

        wrapped = LoadedVerifier(base.verifier_id, base.package_id, base.package_version, base.package_sha, VerifierContribution(base.contribution.verifier_id, base.contribution.operator_version, _adapted_evaluate))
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
    envs: dict[str, dict[str, Any]] = {"control-plane-python": {"env_id": "control-plane-python", "python": sys.executable, "prefix": str(Path(sys.executable).resolve().parent.parent), "binaries": {}}}
    cfg = root / "config" / "science_environments.json"
    if cfg.is_file():
        try:
            doc = strict_json_loads(cfg.read_bytes(), require_object=True)
            base_root = ash_root_env or sci_root or str(root.parent.parent.parent / "ash_proj" if (root.parent.parent.parent / "ash_proj").is_dir() else root.parent)
            vars_map: dict[str, str] = {"GX_ASH_PROJ_ROOT": base_root, **({"GX_SCIENCE_ROOT": sci_root} if sci_root else {})}
            for rname, rmeta in (doc.get("roots") or {}).items():
                if str(rname) not in vars_map:
                    if os.environ.get(str(rname)):
                        vars_map[str(rname)] = os.environ[str(rname)]
                    elif isinstance(rmeta, Mapping) and isinstance(rmeta.get("default"), str):
                        vars_map[str(rname)] = _expand_vars(rmeta["default"], vars_map)
            for item in doc.get("environments") or ():
                if not isinstance(item, Mapping) or not item.get("env_id"):
                    continue
                eid, prefix = str(item["env_id"]), _expand_vars(str(item.get("prefix") or ""), vars_map)
                raw_py = str(item.get("python_executable") or "")
                py_exe = _expand_vars(raw_py.replace("{env.prefix}", prefix), vars_map) if raw_py else (str(Path(prefix) / "bin" / "python") if prefix else sys.executable)
                bins = {str(bk): _expand_vars(str(bv).replace("{env.prefix}", prefix), vars_map) for bk, bv in (item.get("binaries") or {}).items() if isinstance(bv, str)}
                rt_pref = [_expand_vars(str(t).replace("{env.prefix}", prefix), vars_map) for t in (item.get("argv_prefix") or ()) if isinstance(t, str) and str(t).strip()]
                env_allow = [str(k) for k in (item.get("env_allowlist") or ()) if isinstance(k, str) and k.strip()]
                envs[eid] = {"env_id": eid, "python": py_exe, "prefix": prefix, "binaries": bins, **({"argv_prefix": rt_pref} if rt_pref else {}), **({"env_allowlist": env_allow} if env_allow else {})}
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


def validate_or_infer_upstream_output_name(store: Store, artifacts: ArtifactStore, run_id: str, art: Any, *, out_name: str | None = None, src_ref: str | None = None, role: str = "input") -> str | None:
    """Resolve & validate upstream output name across direct jobs, reused artifacts, AND continued linked artifacts."""
    actual_out_name: str | None = None
    eff_run, eff_art, eff_src = run_id, art, src_ref
    for _ in range(16):
        if not eff_src and eff_art.origin_ref and eff_art.origin_ref.startswith("continued:") and len(parts := eff_art.origin_ref.split(":", 2)) == 3:
            try:
                eff_run, eff_art = parts[1], artifacts.describe(parts[2], run_id=parts[1])
                if eff_art.origin_ref and store.conn.execute("SELECT 1 FROM jobs WHERE job_id=? AND run_id=?", (eff_art.origin_ref, eff_run)).fetchone():
                    eff_src = eff_art.origin_ref
                continue
            except Exception:
                break
        break
    if not eff_src and eff_art.origin_ref and eff_art.origin_ref.startswith("reused:"):
        if rev_row := store.conn.execute("SELECT payload_json FROM events WHERE run_id=? AND kind='job.reused' AND subject_id=? LIMIT 1", (eff_run, eff_art.ref)).fetchone():
            rpay = strict_json_loads(rev_row["payload_json"], require_object=True)
            actual_out_name = str(rpay["output_name"]) if rpay.get("output_name") else None
            if out_name and actual_out_name and actual_out_name != str(out_name):
                raise SchemaInvalid(f"input role {role!r} bound ref {art.ref} does not match reused output {out_name!r} (actual {actual_out_name!r})")
    elif eff_src:
        if (jrow := store.conn.execute("SELECT completion_ref FROM jobs WHERE job_id=? AND run_id=?", (eff_src, eff_run)).fetchone()) and jrow["completion_ref"]:
            omap = (artifacts.read_json(str(jrow["completion_ref"]), run_id=eff_run) or {}).get("outputs")
            if isinstance(omap, Mapping):
                if out_name:
                    ent = omap.get(str(out_name))
                    if not isinstance(ent, Mapping) or ent.get("artifact_ref") != eff_art.ref:
                        raise SchemaInvalid(f"input role {role!r} bound ref {art.ref} does not match upstream {eff_src}:{out_name}")
                else:
                    actual_out_name = next((str(k) for k, ent in omap.items() if isinstance(ent, Mapping) and ent.get("artifact_ref") == eff_art.ref), None)
    elif not out_name:
        if (ev_a := store.conn.execute("SELECT payload_json FROM events WHERE run_id=? AND kind IN ('source.acquired','source.materialized') AND subject_id=? ORDER BY event_id DESC LIMIT 1", (eff_run, eff_art.ref)).fetchone()) and ev_a["payload_json"]:
            ap = strict_json_loads(ev_a["payload_json"], require_object=True)
            if cand_nm := (ap.get("rel_path") or ap.get("orig_name")):
                actual_out_name = Path(str(cand_nm)).name
        elif eff_art.origin_ref and eff_art.origin_ref.startswith("path:") and len(parts_p := eff_art.origin_ref.split(":", 2)) == 3 and parts_p[2]:
            actual_out_name = Path(parts_p[2]).name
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
        req_params = sorted({pm for tok in self.argv_template for pm in _PARAM_PH_RE.findall(tok) if pm not in self.parameter_defaults})
        return {
            "id": self.method_id, "capability_version": self.capability_version, "description": self.description,
            "source_mode": self.source_mode, "inputs": list(self.input_roles), "optional_inputs": sorted(self.optional_roles),
            "input_defaults": dict(self.input_defaults), "outputs": list(self.declared_outputs or self.expected_outputs),
            "required_outputs": list(self.expected_outputs), "required_params": req_params,
            "parameter_defaults": dict(self.parameter_defaults), "gpu_required": self.resources.get("gpu") is not None,
            "gpu_optional": bool(self.gpu_resources), "has_verifier": self.verifier is not None,
            **({"tier": self.tier} if self.tier else {}),
            **({"limitations_hint": (self.limitations[:87] + "...") if len(self.limitations) > 90 else self.limitations} if self.limitations else {}),
        }

    def to_detail(self) -> dict[str, Any]:
        return {
            **self.to_summary(), "limitations": self.limitations, "method_card": dict(self.method_card),
            "input_slots": dict(self.input_slots), "output_types": dict(self.output_types), "resources": dict(self.resources),
            **({"gpu_resources": dict(self.gpu_resources)} if self.gpu_resources else {}),
            **({"source_path": str(self.entry_script)} if self.entry_script is not None else {}),
            "env_id": self.env_id, "env_python": self.env_python,
            "verifier": dict(self.verifier) if self.verifier else None, "argv_template": list(self.argv_template),
        }

    def to_compact_summary(self) -> dict[str, Any]:
        dev = "gpu" if self.resources.get("gpu") else ("gpu_opt" if self.gpu_resources else "cpu")
        return {
            "id": self.method_id, "kind": "method", **({"tier": self.tier} if self.tier else {}), "device": dev,
            **({"batch": True} if isinstance((self.method_card or {}).get("batch"), Mapping) else {}),
            "inputs": list(self.input_roles[:5]),
            "description": (self.description[:110] + "...") if len(self.description) > 113 else self.description,
            **({"limitations_hint": (self.limitations[:87] + "...") if len(self.limitations) > 90 else self.limitations} if self.limitations else {}),
        }

    def to_bound_call(
        self, *, run_id: str, op_id: str, edges: Sequence[NamedInputEdge | Mapping[str, Any]],
        params: Mapping[str, Any] | None, ops: Mapping[str, Any] | None, artifacts: ArtifactStore, store: Store,
        budget_ref: str, effective_seeds: Sequence[int] | None = None, host_verifier: Mapping[str, str] | None = None,
        work_dir: Path | None = None, ws_siblings: Sequence[tuple[str, str, str]] = (),
        enforce_time_limits: bool | None = None,
    ) -> BoundCall:
        # 1. Normalize ordered NamedInputEdge[] preserving per-role seq (Bug #5 closure, zero bureaucracy!)
        role_counts: dict[str, int] = {}
        bound_edges: list[NamedInputEdge] = []
        edge_rel_paths: list[str | None] = []
        skey_inputs: list[dict[str, Any]] = []
        for raw in edges:
            if isinstance(raw, NamedInputEdge):
                role, ref, out_name, src_ref, raw_rel = raw.role, raw.ref, raw.output, raw.source_ref, None
            else:
                role = str(raw["role"])
                ref = str(raw["ref"])
                out_name = raw.get("output")
                src_ref = raw.get("source_ref")
                raw_rel = str(raw["rel_path"]).strip() if raw.get("rel_path") else None
            art = artifacts.verify(ref, run_id=run_id)
            if src_ref is None and art.origin_ref:
                if store.conn.execute("SELECT 1 FROM jobs WHERE job_id=? AND run_id=?", (art.origin_ref, run_id)).fetchone():
                    src_ref = art.origin_ref
            # Resolve & validate upstream output name across direct jobs, reused artifacts, AND continued linked artifacts!
            out_name = validate_or_infer_upstream_output_name(
                store, artifacts, run_id, art, out_name=out_name, src_ref=src_ref, role=role,
            )
            if not out_name:
                mt, dman = (art.media_type or "").lower(), _load_domain_manifests()
                if mt not in ("", "text/plain", "application/octet-stream"):
                    out_name = next((f"{role}{ext_d}" for ext_d, mt_d in dman["media_types"].items() if mt_d and mt_d.lower() == mt), None)
                out_name = out_name or (f"{role}.csv" if "csv" in mt else f"{role}.tsv" if ("tab-separated" in mt or "tsv" in mt) else f"{role}.json" if "json" in mt else None)
                if not out_name:
                    try:
                        head = artifacts.blob_path(art.ref, run_id=run_id).read_bytes()[:64].lstrip()
                        out_name = next((f"{role}.{r['ext']}" for r in dman["sniff_rules"] if any(head.startswith(str(pr).encode("utf-8")) for pr in r["prefixes"])), f"{role}.json" if head.startswith((b"{", b"[")) else None)
                    except Exception:
                        pass
            seq = role_counts.get(role, 0)
            role_counts[role] = seq + 1
            bound_edges.append(NamedInputEdge(role=role, ref=art.ref, output=out_name, seq=seq, origin="explicit", source_ref=src_ref))
            edge_rel_paths.append(raw_rel)
            skey_inputs.append({"role": role, "seq": seq, "output": out_name, "sha256": art.sha256})

        # 1b. Apply manifest `default_from` input inheritance
        if self.input_defaults:
            edges_by_role: dict[str, list[tuple[NamedInputEdge, dict[str, Any], str | None]]] = {}
            for be, si, rp in zip(bound_edges, skey_inputs, edge_rel_paths):
                edges_by_role.setdefault(be.role, []).append((be, si, rp))
            for dst_role, src_role in self.input_defaults.items():
                if role_counts.get(dst_role, 0) == 0 and src_role in edges_by_role:
                    for be, si, rp in edges_by_role[src_role]:
                        seq = role_counts.get(dst_role, 0)
                        role_counts[dst_role] = seq + 1
                        bound_edges.append(
                            NamedInputEdge(role=dst_role, ref=be.ref, output=be.output, seq=seq, origin="default_from", source_ref=be.source_ref)
                        )
                        edge_rel_paths.append(rp)
                        skey_inputs.append({"role": dst_role, "seq": seq, "output": be.output, "sha256": si["sha256"]})

        # 2. Merge default parameters + caller params + bind effective_seeds into real execution seed params!
        eff_params = dict(self.parameter_defaults)
        if params:
            eff_params.update(params)
        if effective_seeds:
            seed_list = [int(s) for s in effective_seeds]
            known_params = set(self.parameter_defaults) | {pm for tok in self.argv_template for pm in _PARAM_PH_RE.findall(tok)}
            for k_one in ("seed", "random_seed"):
                if k_one in known_params:
                    eff_params[k_one] = seed_list[0]
            for k_many in ("seeds", "model_seeds"):
                if k_many in known_params:
                    eff_params[k_many] = ",".join(str(s) for s in seed_list) if isinstance(self.parameter_defaults.get(k_many), str) else list(seed_list)
            if "num_seeds" in known_params:
                eff_params["num_seeds"] = len(seed_list)
            for idx_e, be in enumerate(list(bound_edges)):
                for sp in _load_domain_manifests()["request_seed_patches"]:
                    if be.role != sp["role"]:
                        continue
                    try:
                        req_doc = artifacts.read_json(be.ref, run_id=run_id)
                    except Exception:
                        req_doc = None
                    fld, cpref = sp["field"], sp.get("capability_prefix", "")
                    if isinstance(req_doc, dict) and (fld in req_doc or (cpref and self.capability_version.startswith(cpref))) and req_doc.get(fld) != seed_list:
                        patched_bytes = json.dumps({**req_doc, fld: list(seed_list)}, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8")
                        p_art = artifacts.seal(run_id, patched_bytes, media_type="application/json", object_type=sp.get("object_type", "gx.request/1"), origin_ref=f"seed_patch:{be.ref}")
                        with store.tx():
                            store.append(run_id, "source.derived", "engine", {"origin_run": run_id, "ref": p_art.ref, "parent_edges": [{"origin_run": run_id, "role": be.role, "ref": be.ref}]}, subject_id=p_art.ref)
                        out_nm = be.output or f"{be.role}.json"
                        bound_edges[idx_e] = NamedInputEdge(role=be.role, ref=p_art.ref, output=out_nm, seq=be.seq, origin=be.origin, source_ref=be.source_ref)
                        skey_inputs[idx_e] = {"role": be.role, "seq": be.seq, "output": out_nm, "sha256": p_art.sha256}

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

        # 4. Snapshot exact hashed script & workspace view into immutable ArtifactStore storage (zero TOCTOU drift!)
        eff_entry: str | None = str(self.entry_script) if self.entry_script is not None else None
        eff_launch_env = dict(self.launch_env)
        eff_closure = self.code_closure

        def _read_dep_bytes(rel_p: str, exp_sha: str) -> bytes:
            d_raw = self.local_dep_bytes.get(rel_p)
            if d_raw is None:
                assert self.entry_script is not None
                src_d = (self.entry_script.parent / rel_p).resolve()
                if not src_d.is_file():
                    raise SchemaInvalid(f"local script dependency {rel_p!r} disappeared before snapshot")
                d_raw = src_d.read_bytes()
            if hashlib.sha256(d_raw).hexdigest() != exp_sha:
                raise SchemaInvalid(f"local script dependency {rel_p!r} changed after hash calculation; re-submit")
            return d_raw

        is_ws_script = (
            self.source_mode == "script"
            and self.entry_script is not None
            and work_dir is not None
            and self.entry_script.resolve().is_relative_to(Path(work_dir).resolve())
            and (self.entry_bytes is not None or self.entry_script.is_file())
        )
        if is_ws_script and self.entry_script is not None:
            sbytes = self.entry_bytes if self.entry_bytes is not None else self.entry_script.read_bytes()
            sart = _seal_or_reuse_internal(store, artifacts, run_id, sbytes, media_type="text/x-python", object_type="gx.script/1", origin_ref=f"script:{self.method_id}")
            ws_files: list[dict[str, Any]] = []
            used_paths: set[str] = {self.entry_script.name, "out"}
            explicit_bnames = [Path(e.output or f"{e.role}.bin").name for e in bound_edges]
            bname_counts = {bn: explicit_bnames.count(bn) for bn in set(explicit_bnames)}
            for idx_e, edge in enumerate(bound_edges):
                art_e = artifacts.describe(edge.ref, run_id=run_id)
                if art_e.object_type == "gx.dataset_manifest/1":
                    validate_dataset_manifest(artifacts.read_bytes(edge.ref, run_id=run_id))
                bn = explicit_bnames[idx_e]
                if bname_counts.get(bn) == 1 and bn not in used_paths and "/" not in bn and bn not in (".", ".."):
                    used_paths.add(bn)
                    ws_files.append({"path": bn, "edge_index": idx_e, "sha256": art_e.sha256})
                rel_e = edge_rel_paths[idx_e] if idx_e < len(edge_rel_paths) else None
                if not rel_e and art_e.origin_ref and art_e.origin_ref.startswith("path:"):
                    parts_o = art_e.origin_ref.split(":", 2)
                    if len(parts_o) == 3 and "/" in parts_o[2] and not parts_o[2].startswith("/"):
                        rel_e = parts_o[2]
                if rel_e:
                    norm_rel = rel_e.replace("\\", "/").lstrip("/")
                    if (
                        "/" in norm_rel
                        and norm_rel not in used_paths
                        and norm_rel != "out"
                        and not norm_rel.startswith("out/")
                        and ".." not in Path(norm_rel).parts
                    ):
                        used_paths.add(norm_rel)
                        ws_files.append({"path": norm_rel, "edge_index": idx_e, "sha256": art_e.sha256})
            bound_edges.append(NamedInputEdge("_gx_ws_entry", sart.ref, self.entry_script.name, seq=0, origin="workspace"))
            ws_files.append({"path": self.entry_script.name, "edge_index": len(bound_edges) - 1, "sha256": sart.sha256})
            for dep_seq, (rel_p, exp_sha) in enumerate(sorted(self.local_deps.items())):
                if rel_p in used_paths:
                    continue
                dart = _seal_or_reuse_internal(store, artifacts, run_id, _read_dep_bytes(rel_p, exp_sha), media_type="text/x-python", object_type="gx.script_dep/1", origin_ref=f"dep:{rel_p}")
                bound_edges.append(NamedInputEdge("_gx_ws_dep", dart.ref, Path(rel_p).name, seq=dep_seq, origin="workspace"))
                used_paths.add(rel_p)
                ws_files.append({"path": rel_p, "edge_index": len(bound_edges) - 1, "sha256": exp_sha})
            sib_seq = 0
            for rel_p, sib_ref, sib_sha in ws_siblings:
                if rel_p in used_paths:
                    continue
                bound_edges.append(NamedInputEdge("_gx_ws_in", sib_ref, Path(rel_p).name, seq=sib_seq, origin="workspace"))
                used_paths.add(rel_p)
                ws_files.append({"path": rel_p, "edge_index": len(bound_edges) - 1, "sha256": sib_sha})
                skey_inputs.append({"role": "_gx_ws_in", "seq": sib_seq, "sha256": sib_sha, "path": rel_p})
                sib_seq += 1
            ws_files.sort(key=lambda x: str(x["path"]))
            ws_doc = {"schema": "gx.workspace/1", "entry": self.entry_script.name, "files": ws_files}
            map_art = _seal_or_reuse_internal(store, artifacts, run_id, json.dumps(ws_doc, sort_keys=True, separators=(",", ":")).encode("utf-8"), media_type="application/json", object_type="gx.workspace/1", origin_ref=f"ws:{self.method_id}")
            bound_edges.append(NamedInputEdge("_gx_ws_map", map_art.ref, "workspace_map.json", seq=0, origin="workspace"))
            launcher_art = _seal_or_reuse_internal(store, artifacts, run_id, _WS_LAUNCHER_SRC.encode("utf-8"), media_type="text/x-python", object_type="gx.script_launcher/1", origin_ref="gx:ws_launcher")
            eff_entry = str(artifacts.blob_path(launcher_art.ref, run_id=run_id))
            if "{entry_script}" in eff_argv:
                e_pos = eff_argv.index("{entry_script}")
                eff_argv = [*eff_argv[: e_pos + 1], "{in._gx_ws_map}", "--", *eff_argv[e_pos + 1 :]]
            eff_closure = canonical_sha256({"closure": self.code_closure, "launcher": _WS_LAUNCHER_SHA, "ws_map": map_art.sha256})
        elif self.source_mode == "script" and self.entry_script is not None and (self.entry_bytes is not None or self.entry_script.is_file()):
            sbytes = self.entry_bytes if self.entry_bytes is not None else self.entry_script.read_bytes()
            sart = artifacts.seal(run_id, sbytes, media_type="text/x-python", object_type="gx.script/1", origin_ref=f"script:{self.method_id}")
            if self.local_deps:
                bdir = artifacts.root / "script_bundles" / (self.package_sha or self.code_closure)
                bdir.mkdir(parents=True, exist_ok=True)
                def _write_snap(dst: Path, data: bytes) -> None:
                    if not dst.is_file() or hashlib.sha256(dst.read_bytes()).hexdigest() != hashlib.sha256(data).hexdigest():
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        tmp = dst.with_suffix(dst.suffix + f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
                        tmp.write_bytes(data)
                        os.replace(tmp, dst)
                _write_snap(bdir / self.entry_script.name, sbytes)
                for rel_p, exp_sha in sorted(self.local_deps.items()):
                    _write_snap(bdir / rel_p, _read_dep_bytes(rel_p, exp_sha))
                eff_entry = str(bdir / self.entry_script.name)
                cur_pp = [x for x in eff_launch_env.get("PYTHONPATH", "").split(os.pathsep) if x and x != str(self.entry_script.parent)]
                eff_launch_env["PYTHONPATH"] = os.pathsep.join([str(bdir), *cur_pp])
            else:
                eff_entry = str(artifacts.blob_path(sart.ref, run_id=run_id))

        eff_base_resources = dict(self.resources)
        if self.gpu_resources and str(eff_params.get("device") or "").strip().lower() in ("cuda", "gpu"):
            eff_base_resources.update(self.gpu_resources)
        eff_ops = dict(ops) if ops else {}
        eff_env_py, eff_env_id = self.env_python, self.env_id
        if req_eid := str(eff_ops.pop("env_id", "") or "").strip():
            s_envs = load_site_environments()
            if req_eid not in s_envs:
                raise SchemaInvalid(f"unknown ops.env_id: {req_eid!r}")
            eff_env_id, eff_env_py = req_eid, str(s_envs[req_eid].get("python") or "") or eff_env_py
        if eff_env_id:
            ecfg = load_site_environments().get(eff_env_id) or {}
            if isinstance(rt_pref := ecfg.get("argv_prefix"), list) and rt_pref:
                eff_argv = [*eff_argv[:cmd_idx], *rt_pref, *eff_argv[cmd_idx:]]
            for ak in ecfg.get("env_allowlist") or ():
                if ak in os.environ and ak not in eff_launch_env:
                    eff_launch_env[ak] = os.environ[ak]
        req_gpu_mib, req_gpu_count, req_gpu_scope = eff_ops.pop("gpu_mib", None), eff_ops.pop("gpu_count", None), eff_ops.pop("gpu_scope", None)
        if req_gpu_mib is not None:
            if isinstance(req_gpu_mib, bool) or not isinstance(req_gpu_mib, int) or req_gpu_mib <= 0:
                raise SchemaInvalid(f"ops.gpu_mib must be a positive integer, got {req_gpu_mib!r}")
            eff_base_resources["gpu"] = {"memory_mib": int(req_gpu_mib), "scope": str(req_gpu_scope or "script_gpu")}
        elif req_gpu_count is not None and eff_base_resources.get("gpu") is None:
            eff_base_resources["gpu"] = {"memory_mib": 8192, "scope": str(req_gpu_scope or "script_gpu")}
        g_spec = dict(eff_base_resources["gpu"]) if isinstance(eff_base_resources.get("gpu"), Mapping) else None
        default_g_cnt = g_spec.pop("count", 1) if g_spec is not None else None
        raw_g_cnt = req_gpu_count if req_gpu_count is not None else default_g_cnt
        if raw_g_cnt is not None:
            if isinstance(raw_g_cnt, bool) or not isinstance(raw_g_cnt, int) or raw_g_cnt < 1:
                raise SchemaInvalid(f"gpu.count must be an integer >= 1, got {raw_g_cnt!r}")
            if g_spec is not None and raw_g_cnt > 1:
                g_spec["count"] = int(raw_g_cnt)
        if g_spec is not None:
            eff_base_resources["gpu"] = g_spec
        raw_timeout = eff_ops.pop("timeout_seconds", None)
        explicit_deadline = (eff_ops.get("wall_seconds") is not None) or (raw_timeout is not None)
        if raw_timeout is not None:
            if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)) or not (0 < float(raw_timeout) < float("inf")):
                raise SchemaInvalid(f"ops.timeout_seconds must be a positive finite number, got {raw_timeout!r}")
            to_int = max(1, int(math.ceil(float(raw_timeout))))
            if "wall_seconds" in eff_ops and int(eff_ops["wall_seconds"]) != to_int:
                raise SchemaInvalid(f"conflicting ops.wall_seconds={eff_ops['wall_seconds']} and ops.timeout_seconds={raw_timeout}")
            eff_ops["wall_seconds"] = to_int
            explicit_deadline = True
        eff_enforce_time = bool(enforce_time_limits) if enforce_time_limits is not None else explicit_deadline
        ops_cfg = {"schema": "gx.ops/1", "job": [{"match": {"capabilities": [self.capability_version]}, "set": eff_ops}]} if eff_ops else None
        resolved = resolve_policy(
            self.capability_version, base_resources=eff_base_resources, ops_config=ops_cfg,
            limits=v3_limits_provider(), package_id=self.package_id, package_version=self.package_version,
            package_sha=self.package_sha, enforce_time_limits=eff_enforce_time,
        )
        env_lock_val = eff_env_py
        lock_extra: dict[str, Any] = {}
        if eff_env_id and (allow_k := (load_site_environments().get(eff_env_id) or {}).get("env_allowlist")):
            lock_extra["env"] = {ak: eff_launch_env.get(ak) for ak in sorted(allow_k)}
        unverified_large_dw = False
        if self.placeholder_values:
            dw = {k: v for k, v in sorted(self.placeholder_values.items()) if k.startswith(("data.", "weights."))}
            if dw:
                def _fp(p_str: str) -> Any:
                    nonlocal unverified_large_dw
                    p = Path(p_str)
                    if not p.exists(): return None
                    _fsig = lambda fp, dh: (st := fp.stat(), ("f", st.st_size, st.st_mtime_ns, st.st_ctime_ns, hashlib.sha256(fp.read_bytes()).hexdigest()[:16] if (dh and st.st_size <= 1_048_576) else st.st_ino))[1]
                    if p.is_file(): return _fsig(p, True)
                    h, cnt, hbytes, stack, seen_d = hashlib.sha256(), 0, 0, [p], set()
                    while stack:
                        cur = stack.pop()
                        rcur = str(cur.resolve())
                        if rcur in seen_d:
                            continue
                        seen_d.add(rcur)
                        cst = cur.stat()
                        h.update(f"D:{cur.relative_to(p).as_posix()}:{cst.st_mtime_ns}:{cst.st_ctime_ns}\n".encode("utf-8"))
                        try:
                            ents = sorted(os.scandir(cur), key=lambda e: e.name)
                        except OSError:
                            continue
                        subs: list[Path] = []
                        for e in ents:
                            if e.is_dir(follow_symlinks=True):
                                subs.append(Path(e.path))
                            elif e.is_file(follow_symlinks=True):
                                cnt += 1
                                fp = Path(e.path)
                                st = fp.stat()
                                if cnt > 2048 or (st.st_size <= 1_048_576 and hbytes + st.st_size > 32 * 1_048_576):
                                    unverified_large_dw = True
                                    return ("d_unverified_large", cnt, h.hexdigest())
                                if st.st_size <= 1_048_576:
                                    hbytes += st.st_size
                                h.update(f"{fp.relative_to(p).as_posix()}:{_fsig(fp, True)}\n".encode("utf-8"))
                        stack.extend(reversed(subs))
                    return ("d", cnt, h.hexdigest())
                lock_extra["dw"] = {k: (v, _fp(v)) for k, v in dw.items()}
        if lock_extra:
            env_lock_val = canonical_sha256({"py": eff_env_py, **lock_extra})
        skey = compute_science_key(
            self.capability_version, code_closure=eff_closure, inputs=skey_inputs, params=eff_params,
            effective_seeds=list(effective_seeds) if effective_seeds is not None else None,
            env_lock=env_lock_val, numeric_mode=str(eff_params.get("device") or ("gpu" if resolved.gpu else "cpu")),
        )
        if unverified_large_dw:
            _UNVERIFIED_LARGE_SKEYS.add(skey)
        eff_verifier = dict(host_verifier) if host_verifier is not None else (dict(self.verifier) if self.source_mode == "installed" and self.verifier else None)
        return BoundCall(
            run_id=run_id, op_id=op_id, capability_version=self.capability_version, argv_template=eff_argv,
            inputs=bound_edges, resolved=resolved, science_key=skey, budget_ref=budget_ref, params=eff_params,
            entry_script=eff_entry, expected_outputs=list(self.expected_outputs), output_types=dict(self.output_types),
            launch_env=eff_launch_env, verifier=eff_verifier, effective_seeds=list(effective_seeds) if effective_seeds is not None else None, env_python=eff_env_py,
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
        roles, opt_roles, outs, otypes = [], set(), [], {}
        for item in spec_doc.get("inputs") or ():
            if isinstance(item, str):
                roles.append(item)
            elif isinstance(item, Mapping) and (r := str(item.get("role") or item.get("name") or "").strip()):
                roles.append(r)
                if item.get("required") is False or str(item.get("cardinality") or "").startswith("0"):
                    opt_roles.add(r)
        for item in spec_doc.get("outputs") or ():
            if isinstance(item, str):
                outs.append(item)
            elif isinstance(item, Mapping) and item.get("name"):
                outs.append(str(item["name"]))
                if item.get("object_type"):
                    otypes[str(item["name"])] = str(item["object_type"])
        pdefaults = dict(spec_doc.get("parameter_defaults") or {})
        if isinstance(spec_doc.get("argv_template"), list):
            argv = tuple(str(x) for x in spec_doc["argv_template"])
        elif isinstance(spec_doc.get("args"), list):
            argv = ("{env.python}", "-B", "{entry_script}", *(str(x) for x in spec_doc["args"]))
        else:
            argv = ("{env.python}", "-B", "{entry_script}", *(tok for r in roles for tok in (f"--{r.replace('_', '-')}", f"{{in.{r}{'?' if r in opt_roles else ''}}}")), *(tok for pn in sorted(set(pdefaults) | set(param_names)) for tok in (f"--{pn.replace('_', '-')}", f"{{param.{pn}}}")), "--out", "{out.dir}")
        res = {**_DEFAULT_SCRIPT_RESOURCES, **(spec_doc.get("resources") if isinstance(spec_doc.get("resources"), Mapping) else {})}
        gpu_res = dict(spec_doc["gpu_resources"]) if isinstance(spec_doc.get("gpu_resources"), Mapping) else {}
        env_id, env_py = (str(spec_doc.get("env_id") or "") or None), None
        if env_id:
            site_envs = load_site_environments()
            if env_id not in site_envs:
                raise SchemaInvalid(f"unknown env_id {env_id!r} declared in {p.name}")
            env_py = str(site_envs[env_id].get("python") or "") or None
        return MethodSpec(
            method_id=cap_ref, capability_version=cap_ref, description=str(spec_doc.get("description") or f"Single-file script {p.name}"),
            argv_template=_with_gx_out_dir(argv), entry_script=p, env_python=env_py or resolve_default_science_python(),
            launch_env={"PYTHONPATH": os.pathsep.join([str(p.parent), *bio_library_paths()]), "GX_WORK_DIR": str(p.parent), "GX_HARNESS_ROOT": str(harness_root())},
            input_roles=tuple(roles), optional_roles=frozenset(opt_roles), expected_outputs=tuple(outs), output_types=otypes,
            parameter_defaults=pdefaults, resources=res, gpu_resources=gpu_res, code_closure=eff_closure, source_mode="script",
            package_id=cap_id, package_version=cap_ver, package_sha=eff_pkg_sha,
            method_card=dict(spec_doc.get("method_card") or {}) if isinstance(spec_doc.get("method_card"), Mapping) else {},
            input_slots=dict(spec_doc.get("input_slots") or {}) if isinstance(spec_doc.get("input_slots"), Mapping) else {},
            env_id=env_id, reusable=bool(spec_doc.get("reusable", False)), tier=str(spec_doc.get("tier") or "").strip().lower(),
            local_deps=dep_hashes, local_dep_bytes=dep_bytes, entry_bytes=raw,
        )

    src_text = raw.decode("utf-8", errors="ignore")
    stem = re.sub(r"[^a-zA-Z0-9_.-]+", "_", p.stem).strip("_") or "script"
    roles = list(dict.fromkeys(str(r) for r in input_roles))
    _flag = lambda n: (f"--{n}" if "_" in n and f"--{n}" in src_text and f"--{n.replace('_', '-')}" not in src_text else f"--{n.replace('_', '-')}")
    a = ["{env.python}", "-B", "{entry_script}", *(t for r in roles for t in (_flag(r), f"{{in.{r}?}}")), *(t for pn in dict.fromkeys(str(k) for k in param_names) for t in (_flag(pn), f"{{param.{pn}}}")), *(["--out", "{out.dir}"] if "--out" in src_text else [])]
    return MethodSpec(
        method_id=p.name, capability_version=f"{stem}@local", description=f"Local Python script {p.name}",
        argv_template=_with_gx_out_dir(a), entry_script=p, env_python=resolve_default_science_python(),
        launch_env={"PYTHONPATH": os.pathsep.join([str(p.parent), *bio_library_paths()]), "GX_WORK_DIR": str(p.parent)},
        input_roles=tuple(roles), optional_roles=frozenset(roles), expected_outputs=(),
        resources=dict(_DEFAULT_SCRIPT_RESOURCES), code_closure=eff_closure, source_mode="script",
        package_id=stem, package_version="local", package_sha=eff_pkg_sha,
        local_deps=dep_hashes, local_dep_bytes=dep_bytes, entry_bytes=raw,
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
    in_defaults = {str(k): v["default_from"].strip() for k, v in (in_slots or {}).items() if isinstance(v, Mapping) and isinstance(v.get("default_from"), str) and v["default_from"].strip()} if isinstance(in_slots, Mapping) else {}
    out_meta = mc.get("output_slots") if isinstance(mc, Mapping) else {}
    otypes = {str(k): str(v["object_type"]) for k, v in (out_meta or {}).items() if isinstance(v, Mapping) and v.get("object_type")}
    env_py, ph_vals = resolve_manifest_placeholders(man)
    mcard = man.get("method_card") if isinstance(man.get("method_card"), Mapping) else {}
    is_reusable = (not bool(mc.get("disable_cross_node_reuse"))) and (str(mcard.get("family") or "").strip().lower() not in _NON_REUSABLE_FAMILIES)
    return MethodSpec(
        method_id=capability_version, capability_version=capability_version,
        description=str(mcard.get("objective") or pm.package.manifest.description or ""),
        argv_template=argv, entry_script=pm.entry_script_path, env_python=env_py, placeholder_values=ph_vals, launch_env=launch_env,
        input_roles=tuple(roles), optional_roles=frozenset((opt_roles - req_roles) | set(in_defaults)), input_defaults=in_defaults,
        expected_outputs=tuple(req_outs), declared_outputs=tuple(all_outs), output_types=otypes,
        parameter_defaults=dict(man.get("parameter_defaults") or {}), resources=dict(man.get("resources") or _DEFAULT_RESOURCES),
        verifier=dict(pm.verifier) if pm.verifier else None,
        code_closure=canonical_sha256({"schema": "gx.v3.installed/1", "pkg": pm.package.pin.digest, "cap": capability_version}),
        source_mode="installed", package_id=pm.package.pin.id, package_version=pm.package.pin.version, package_sha=pm.package.pin.digest,
        limitations=str(man.get("limitations") or "").strip(), method_card=dict(mcard),
        input_slots=dict(in_slots) if isinstance(in_slots, Mapping) else {}, env_id=str(man.get("env_id") or "") or None, reusable=is_reusable,
    )


class UnifiedCatalog:
    """Single source of truth for discovery (`search`) and execution (`resolve`): every found method is runnable."""

    def __init__(self, *, load_installed: bool = True, work_dir: Path | None = None) -> None:
        self._work_dir = Path(work_dir).resolve() if work_dir else None
        self._methods: dict[str, MethodSpec] = {}
        self._promoted_ids: set[str] = set()
        self._callables: dict[str, tuple[Callable[..., Any], dict[str, Any]]] = {}
        self._installed_loaded = False
        self._load_installed = load_installed

    def _sync_promoted(self) -> None:
        from .memory import discover_promoted_methods
        live_ids: set[str] = set()
        self._promoted_origins = getattr(self, "_promoted_origins", {})
        for item in discover_promoted_methods(None):
            try:
                sp = load_python_script_spec(Path(item["path"]))
                self._methods[sp.method_id] = sp
                live_ids.add(sp.method_id)
                if item.get("source_origin"):
                    self._promoted_origins[sp.method_id] = dict(item["source_origin"])
            except Exception:
                continue
        for stale_id in list(self._promoted_ids - live_ids):
            self._methods.pop(stale_id, None)
            self._promoted_origins.pop(stale_id, None)
        self._promoted_ids = live_ids

    def _ensure_library_methods(self) -> None:
        """Load zero-ceremony gx_libs/methods/ and promoted methods without scanning 224 legacy plugins."""
        self._sync_promoted()
        if getattr(self, "_libs_loaded", False) or not self._load_installed:
            return
        self._libs_loaded = True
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

    def _ensure_installed(self) -> None:
        self._ensure_library_methods()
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

    def _lookup_loaded_method(self, name: str) -> MethodSpec | None:
        if name in self._methods:
            return self._methods[name]
        matches = [m for mid, m in self._methods.items() if mid.split("@", 1)[0] == name]
        if matches:
            matches.sort(key=lambda m: (0 if m.source_mode == "installed" else 1, _version_sort_key(m.capability_version)))
            return matches[-1]
        return None

    def resolve_method(
        self,
        name: str,
        *,
        work_dir: Path | None = None,
        input_roles: Sequence[str] = (),
        param_names: Sequence[str] = (),
    ) -> MethodSpec | None:
        # 1. Explicit registered method (re-verify promoted methods live so retractions evict immediately!)
        if name in self._promoted_ids:
            self._sync_promoted()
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
        # 3. Zero-ceremony library methods first (avoids scanning 224 legacy plugins on common calls!)
        self._ensure_library_methods()
        if (found := self._lookup_loaded_method(name)) is not None:
            return found
        # 4. Installed legacy GX capability packages on demand
        self._ensure_installed()
        return self._lookup_loaded_method(name)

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
        self, *, object_type: str | None = None, media_type: str | None = None, filename: str | None = None,
        json_schema: str | None = None, limit: int = 8, only_general: bool = False,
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
            if only_general and spec.tier != "general":
                continue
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
        if not only_general and (toks & {"table", "csv"}):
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

    def search(
        self, *, query: str | None = None, kind: str | None = None, limit: int = 30,
        extra_work_dirs: Sequence[Path] = (), compact: bool = False, include_legacy: bool | None = None,
    ) -> list[dict[str, Any]]:
        kn = {
            "skills": "skill", "methods": "method", "scripts": "script", "tools": "tool", "libraries": "library",
            "macro_modules": "macro_module", "sub_modules": "sub_module", "workflows": "workflow", "databases": "database",
            "plugin": "plugins",
        }.get((kind or "").strip().lower(), (kind or "").strip().lower() or None)
        q_raw = (query or "").strip()
        q_low = q_raw.lower()
        want_legacy = (kn == "legacy") or ("legacy=true" in q_low) or (include_legacy is True)
        if include_legacy is False and not want_legacy:
            self._ensure_library_methods()
        else:
            self._ensure_installed()
        if "legacy=true" in q_low:
            q_low = re.sub(r"\blegacy\s*=\s*true\b", "", q_low).strip()
        if kn == "legacy":
            kn = "method"
        # Quarantine 224 historical installed specialized plugins on default compact browse (keep explicit kind="method" & exact ID compat!)
        quarantine_legacy = (not want_legacy) and (include_legacy is False or (compact and not q_low and kn is None))
        q = q_low
        front_items: list[dict[str, Any]] = []
        if kn in (None, "method", "tool", "filter") and (q or not compact):
            front_items.append({"id": _BUILTIN_POST_FILTER_CARD["id"], "kind": _BUILTIN_POST_FILTER_CARD["kind"], "source_mode": "builtin", "description": _BUILTIN_POST_FILTER_CARD["description"], "inputs": list(_BUILTIN_POST_FILTER_CARD["inputs"])})
        if kn in (None, "tool", "mcp", "method"):
            front_items.extend(dict(meta) for _, (_, meta) in sorted(self._callables.items()))
        if kn in (None, "library", "object", "bridge") and (q or not compact):
            front_items.extend(dict(lib) for lib in _direct_libraries() if kn in (None, "library", lib["kind"]))
        script_items = self._discover_workspace_scripts(extra_work_dirs) if kn in (None, "method", "script") else []
        method_items: list[dict[str, Any]] = []
        legacy_items: list[dict[str, Any]] = []
        if kn in (None, "method", "plugins"):
            fmt = (lambda sp: sp.to_compact_summary()) if compact else (lambda sp: {"kind": "method", **sp.to_summary()})
            if "@" in q:
                method_items = [{**fmt(self._methods[m]), "_meta": self._methods[m]} for m in sorted(self._methods)]
            else:
                deduped = self._dedup_methods()
                deduped.sort(key=lambda pair: (0 if pair[0].tier == "general" else (1 if pair[0].source_mode == "script" else 2), pair[0].method_id))
                for sp, vs in deduped:
                    is_leg = (sp.source_mode == "installed" and sp.tier != "general")
                    item = {**fmt(sp), **({"versions": vs} if len(vs) > 1 else {}), "_meta": sp}
                    if is_leg and (quarantine_legacy or kn == "plugins"):
                        legacy_items.append(item)
                    elif is_leg and want_legacy:
                        item["legacy"] = True
                        method_items.append(item)
                    elif not want_legacy or kn == "method":
                        method_items.append(item)
        skill_items = discover_optional_skills(include_keywords=bool(q)) if (kn == "skill" or (kn is None and q)) else []
        if kn in _PLAIN_PLUGIN_LAYERS:
            plain_items = discover_plain_plugins(layer=kn, include_keywords=bool(q))
        elif kn == "plugins" or (kn is None and q):
            plain_items = discover_plain_plugins(layer=None, include_keywords=bool(q))
        else:
            plain_items = []
        clean = lambda it: {k: v for k, v in it.items() if not k.startswith("_")}

        if q:
            all_items = [*front_items, *method_items, *script_items, *plain_items, *skill_items]
            if "@" in q:
                exact = [clean(it) for it in [*all_items, *legacy_items] if str(it.get("id") or "").lower() == q]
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

            def _score_pool(pool: Sequence[dict[str, Any]]) -> list[tuple[int, int, str, dict[str, Any]]]:
                scored_p: list[tuple[int, int, str, dict[str, Any]]] = []
                for it in pool:
                    iid = str(it.get("id") or "").lower()
                    sp = it.get("_meta")
                    parts = [str(it.get("description") or ""), str(it.get("title") or ""), str(it.get("_keywords") or "")]
                    if isinstance(sp, MethodSpec):
                        mc = sp.method_card or {}
                        ad_raw = mc.get("applicable_domain")
                        ad_txt = " ".join(str(x) for v in (ad_raw.values() if isinstance(ad_raw, Mapping) else ()) for x in (v if isinstance(v, (list, tuple)) else [v]))
                        gpu_toks = "gpu cuda" if (sp.resources.get("gpu") or sp.gpu_resources) else ""
                        parts.extend([str(mc.get("family") or ""), str(mc.get("mechanism") or ""), str(mc.get("estimator") or ""), ad_txt, gpu_toks, " ".join(sp.input_roles), " ".join(str(s.get("object_type") or "") for s in (sp.input_slots or {}).values() if isinstance(s, Mapping)), " ".join(str(v) for v in (sp.output_types or {}).values())])
                    blob = f"{iid} {' '.join(parts)}".lower()
                    sc = (50 if want_skill and it.get("kind") == "skill" else 0) + (100 if iid == q else (40 if q in iid else 0))
                    for cs in tok_groups:
                        sc += 12 if any(c in iid for c in cs) else (8 if any(c in blob for c in cs) else 0)
                    if sc > 0:
                        if isinstance(sp, MethodSpec) and sp.source_mode == "installed" and sp.tier != "general" and not want_legacy and iid != q:
                            sc = max(1, sc - 13)
                        scored_p.append((0, -sc, iid, clean(it)))
                scored_p.sort(key=lambda x: (x[0], x[1], x[2]))
                return scored_p

            scored = _score_pool(all_items)
            if not scored and legacy_items:
                scored = _score_pool(legacy_items)
            return [x[3] for x in scored][:limit]

        if kn in ("skill", "script"):
            return [clean(x) for x in (skill_items if kn == "skill" else script_items)[:limit]]
        if kn in _PLAIN_PLUGIN_LAYERS:
            return [clean(x) for x in plain_items[:limit]]
        if kn == "plugins":
            return [clean(x) for x in [*plain_items, *method_items][:limit]]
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

    def legacy_count(self) -> int:
        self._ensure_installed()
        return sum(1 for sp, _ in self._dedup_methods() if sp.source_mode == "installed" and sp.tier != "general")


def build_ambient_station_snapshot(
    catalog: UnifiedCatalog, *, gpu_allocator: Any = None, task: str = "", calibrations_count: int = 0, promoted_count: int = 0,
) -> str:
    """Purely observational <=384 B (5-line) station capability snapshot for Lead boot (0 imperatives, never in blind seats)."""
    py_exe = resolve_default_science_python()
    gpu_line = f"Station CPU-only | {py_exe}"
    if gpu_allocator is not None:
        try:
            probe_fn = getattr(gpu_allocator, "_device_probe", None)
            dp_obj = getattr(gpu_allocator, "device_probe", None)
            raw_probe = probe_fn(1.5) if callable(probe_fn) else (dp_obj.probe() if hasattr(dp_obj, "probe") else ())
            devs: Sequence[Any] = ()
            if isinstance(raw_probe, Mapping):
                if raw_probe.get("ok") is False:
                    err_s = str(raw_probe.get("error") or "probe_failed")[:36]
                    gpu_line = f"Station GPU probe error: {err_s} | {py_exe}"
                else:
                    devs = list(raw_probe.get("devices") or ())
            elif isinstance(raw_probe, (list, tuple)):
                devs = list(raw_probe)
            if devs:
                free_mibs: list[float] = []
                dev_names: list[str] = []
                for dv in devs:
                    if isinstance(dv, Mapping):
                        fr = dv.get("memory_free_mib")
                        if fr is None:
                            fr = dv.get("free_mib", 0)
                        dn = str(dv.get("name", "GPU") or "GPU")
                    else:
                        fr = getattr(dv, "memory_free_mib", getattr(dv, "free_mib", 0))
                        dn = str(getattr(dv, "name", "GPU") or "GPU")
                    free_mibs.append(float(fr or 0))
                    dev_names.append(dn.replace("NVIDIA ", "").strip()[:24] or "GPU")
                total_free_gib = int(round(sum(free_mibs) / 1024.0))
                min_free_gib = int(round(min(free_mibs) / 1024.0))
                uniq_names = list(dict.fromkeys(dev_names))
                dname = uniq_names[0] if len(uniq_names) == 1 else "mixed GPU"
                if len(devs) > 1:
                    gpu_line = f"Station {len(devs)}x {dname} free {total_free_gib} GiB (min {min_free_gib}) | {py_exe}"
                else:
                    gpu_line = f"Station 1x {dname} free {total_free_gib} GiB | {py_exe}"
        except Exception as exc:
            gpu_line = f"Station GPU probe error: {type(exc).__name__} | {py_exe}"

    catalog._ensure_library_methods()
    promoted_ids = set(getattr(catalog, "_promoted_ids", set()))
    cand_specs = [sp for sp, _ in catalog._dedup_methods() if sp.tier == "general" or sp.method_id in promoted_ids]
    cand_by_id = {sp.method_id: sp for sp in cand_specs}
    chosen: list[MethodSpec] = []
    if task:
        # Filter strictly to executable methods BEFORE ranking/limiting so Markdown/DB docs never crowd out Layer-A engines.
        hits = catalog.search(query=task[:4000], kind="method", limit=6, compact=True, include_legacy=False)
        hit_ids = [str(h["id"]) for h in hits if h.get("kind") == "method"]
        chosen = [cand_by_id[hid] for hid in hit_ids if hid in cand_by_id][:3]
    if not chosen:
        chosen = sorted(cand_specs, key=lambda sp: (0 if sp.method_id in promoted_ids else 1, sp.method_id))[:3]

    sk_cnt = len(discover_optional_skills())
    if calibrations_count == 0 and promoted_count == 0:
        from .memory import count_station_memory
        calibrations_count, promoted_count = count_station_memory(None)

    def _fit_utf8(s: str, limit_b: int) -> str:
        raw = s.encode("utf-8")
        return raw[:limit_b].decode("utf-8", errors="ignore") if len(raw) > limit_b else s

    def _fmt_method(sp: MethodSpec) -> str:
        g_spec = sp.resources.get("gpu") or sp.gpu_resources.get("gpu")
        g_txt = f"{int(round(int(g_spec.get('memory_mib', 0)) / 1024.0))} GiB" if isinstance(g_spec, Mapping) and g_spec.get("memory_mib") else "CPU"
        if not sp.resources.get("gpu") and sp.gpu_resources:
            g_txt = f"CUDA {g_txt} opt"
        b_txt = " | batch" if isinstance((sp.method_card or {}).get("batch"), Mapping) else ""
        return f"{sp.method_id} ({g_txt}{b_txt}) - {_fit_utf8(sp.description, 44)}"

    env_line = ""
    try:
        site_envs = load_site_environments()
        present_dirs: dict[str, int] = {}
        present_n = 0
        for eid, einfo in site_envs.items():
            if eid == "control-plane-python":
                continue
            ep = str(einfo.get("python") or "")
            if ep and os.path.isfile(ep):
                present_n += 1
                ep_path = Path(os.path.normpath(ep))
                pref = str(einfo.get("prefix") or "").strip()
                if pref:
                    parent_root = str(Path(os.path.normpath(pref)).parent)
                elif len(ep_path.parents) >= 3:
                    parent_root = str(ep_path.parents[2])
                else:
                    parent_root = str(ep_path.parent)
                present_dirs[parent_root] = present_dirs.get(parent_root, 0) + 1
        if present_n > 0 and present_dirs:
            top_root, top_n = max(present_dirs.items(), key=lambda kv: (kv[1], kv[0]))
            cnt_lbl = f"{top_n}/{present_n}" if len(present_dirs) > 1 else str(top_n)
            env_line = _fit_utf8(f"Envs ({cnt_lbl}): {top_root}", 110)
    except Exception:
        env_line = ""

    header = _fit_utf8(gpu_line, 120)
    mid_lines: list[str] = []
    shown_ids: set[str] = set()
    max_methods = 2 if env_line else 3
    for sp in chosen[:max_methods]:
        cand_shown = shown_ids | {sp.method_id}
        unshown_prom = sorted(promoted_ids - cand_shown)[:2]
        prom_txt = f"promoted {promoted_count} ({','.join(unshown_prom)})" if unshown_prom else f"promoted {promoted_count}"
        footer_cand = f"gx_find(ref=...) | skills {sk_cnt} | {prom_txt} | cal {calibrations_count}"
        line = _fmt_method(sp)
        tail_lines = ([env_line] if env_line else []) + [footer_cand]
        trial = "\n".join([header, *mid_lines, line, *tail_lines])
        if len(trial.encode("utf-8")) <= 384:
            mid_lines.append(line)
            shown_ids.add(sp.method_id)
        else:
            rem_b = 384 - len("\n".join([header, *mid_lines, *tail_lines]).encode("utf-8")) - 1
            if rem_b >= len(sp.method_id.encode("utf-8")) + 6:
                mid_lines.append(_fit_utf8(line, rem_b))
                shown_ids.add(sp.method_id)
            break

    unshown_prom = sorted(promoted_ids - shown_ids)[:2]
    prom_txt = f"promoted {promoted_count} ({','.join(unshown_prom)})" if unshown_prom else f"promoted {promoted_count}"
    footer = f"gx_find(ref=...) | skills {sk_cnt} | {prom_txt} | cal {calibrations_count}"
    lines_out = [header, *mid_lines]
    if env_line and len("\n".join([*lines_out, env_line, footer]).encode("utf-8")) <= 384:
        lines_out.append(env_line)
    lines_out.append(footer)
    txt = "\n".join(lines_out[:5])
    return _fit_utf8(txt, 384)
