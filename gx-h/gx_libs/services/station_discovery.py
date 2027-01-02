"""Peripheral station discovery, site environment resolution & ambient boot snapshot service (0 core bloat)."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any, Callable, Mapping, Sequence

from gx_core.v2.store import strict_json_loads

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z0-9_]+)\}")
_SITE_ENV_CACHE: dict[tuple[str, str, str, str, str], dict[str, dict[str, Any]]] = {}
_DB_META_CACHE: dict[tuple[str, int, int], tuple[dict[str, Any], str]] = {}


def harness_root() -> Path:
    return Path(__file__).resolve().parents[2]


def station_memory_dir(station_home: Path | str | None = None) -> Path | None:
    raw = str(station_home) if station_home is not None else (os.environ.get("GX_STATION_HOME") or "")
    if not raw.strip():
        return None
    return Path(raw).expanduser().resolve() / "station_memory"


def resolve_reuse_policy(
    *,
    ops_reuse: Any = None,
    is_heldout: bool = False,
    allow_station: bool = True,
) -> dict[str, Any]:
    """Single orthogonal policy resolver for job cache, item cache, and station memory (heldout overrides all 3)."""
    if is_heldout or os.environ.get("GX_HELDOUT_RUN") == "1":
        return {"job_cache": False, "item_cache": False, "station_memory": False, "reason": "heldout_run"}
    auto_v = os.environ.get("GX_AUTO_REUSE")
    if ops_reuse is None:
        jc_env = os.environ.get("GX_JOB_CACHE")
        job_cache = (jc_env == "1") if jc_env is not None else (auto_v == "1")
    elif isinstance(ops_reuse, bool):
        job_cache = ops_reuse
    elif isinstance(ops_reuse, str) and ops_reuse.strip().lower() == "auto":
        job_cache = True
    else:
        raise ValueError(f"ops.reuse must be a boolean or 'auto', got {ops_reuse!r}")
    ic_env = os.environ.get("GX_ITEM_CACHE")
    if ic_env is not None:
        item_cache = ic_env == "1"
    elif ops_reuse is False:
        item_cache = False
    else:
        item_cache = auto_v == "1"
    sm_env = os.environ.get("GX_STATION_MEMORY")
    if not allow_station:
        station_mem = False
    elif sm_env is not None:
        station_mem = sm_env != "0"
    else:
        station_mem = auto_v != "0"
    reason = "enabled" if (job_cache or item_cache) else ("ops_reuse_false" if ops_reuse is False else "default_off")
    return {"job_cache": job_cache, "item_cache": item_cache, "station_memory": station_mem, "reason": reason}


def station_memory_enabled(*, allow_station: bool = True, station_home: Path | str | None = None) -> bool:
    """Dynamic live gate: station plugins/skills/DBs honor heldout, orthogonal GX_STATION_MEMORY, or symlink check."""
    if not resolve_reuse_policy(allow_station=allow_station)["station_memory"]:
        return False
    sdir = station_memory_dir(station_home)
    if sdir is None or sdir.is_symlink():
        return False
    return True


def iter_pack_roots(
    hroot: Path | None = None,
    *,
    allow_station: bool = True,
    station_home: Path | str | None = None,
) -> list[tuple[Path, str, bool]]:
    """Return ordered `(root_dir, origin, trusted)` across built-in `gx_libs/`, `GX_PACK_PATHS`, and `station_memory/`.

    Precedence & trust:
      1. Built-in (`gx_libs/`): origin='builtin', trusted=True, always active.
      2. External operator packs (`GX_PACK_PATHS`, os.pathsep-separated): origin='pack:<name>', trusted=True, active in heldout.
      3. Dynamic station memory (`$GX_STATION_HOME/station_memory/`): origin='station_memory', trusted=False, live heldout-gated.
    """
    base_root = (hroot or harness_root()).resolve()
    builtin_dir = (base_root / "gx_libs").resolve()
    roots: list[tuple[Path, str, bool]] = []
    seen: set[Path] = set()
    if builtin_dir.is_dir():
        roots.append((builtin_dir, "builtin", True))
        seen.add(builtin_dir)
    raw_packs = os.environ.get("GX_PACK_PATHS") or ""
    pack_idx = 0
    for entry in raw_packs.split(os.pathsep):
        raw_p = entry.strip()
        if not raw_p:
            continue
        try:
            p = Path(raw_p).expanduser().resolve()
        except OSError:
            continue
        if p.is_dir() and p not in seen:
            seen.add(p)
            pname = re.sub(r"[^A-Za-z0-9._-]+", "_", p.name).strip("_") or "ext"
            roots.append((p, f"pack:{pack_idx}:{pname}", True))
            pack_idx += 1
    if station_memory_enabled(allow_station=allow_station, station_home=station_home):
        sdir = station_memory_dir(station_home)
        if sdir is not None and not sdir.is_symlink() and sdir.is_dir():
            sres = sdir.resolve()
            if sres not in seen:
                seen.add(sres)
                roots.append((sres, "station_memory", False))
    return roots


def is_trusted_method_path(path: Path | None, hroot: Path | None = None) -> bool:
    """Return True iff `path` resides inside `<root>/methods/` of a trusted layer (built-in or `GX_PACK_PATHS`)."""
    if path is None:
        return False
    try:
        target = path.resolve()
    except OSError:
        return False
    for rdir, _origin, trusted in iter_pack_roots(hroot, allow_station=False):
        if not trusted:
            continue
        mdir = (rdir / "methods").resolve()
        if target.is_relative_to(mdir):
            return True
    return False


def _safe_contained_file(path: Path, root: Path) -> Path | None:
    """Return resolved path iff `path` is a regular non-symlink file strictly inside non-symlink `root`."""
    try:
        if root.is_symlink() or not root.is_dir():
            return None
        root_res = root.resolve()
        cur = path
        while True:
            if cur.is_symlink():
                return None
            if cur == root or cur.resolve() == root_res:
                break
            parent = cur.parent
            if parent == cur:
                return None
            cur = parent
        resolved = path.resolve()
        if not resolved.is_file() or not resolved.is_relative_to(root_res):
            return None
        return resolved
    except OSError:
        return None


def load_domain_manifests(hroot: Path | None = None, *, allow_station: bool = True) -> dict[str, Any]:
    """Load declarative domain manifests across built-in `gx_libs/`, `GX_PACK_PATHS`, and `station_memory/`.

    Built-in > external pack > station_memory precedence applies on collisions.
    Host-imported hooks (`previewers`, `request_seed_patches`, global `paths`) are honored ONLY from trusted layers (1–2).
    """
    base_root = (hroot or harness_root()).resolve()
    out: dict[str, Any] = {
        "paths": [],
        "libraries": [],
        "search_aliases": {},
        "scoped_search_aliases": [],
        "suffix_aliases": {},
        "media_types": {},
        "media_tokens": {},
        "sniff_rules": [],
        "request_seed_patches": [],
        "previewers": {},
        "schema_compatibility": {"aliases": [], "method_slots": {}},
        "format_map": {},
        "uri_shorthands": {},
    }
    for rdir, origin, trusted in iter_pack_roots(base_root, allow_station=allow_station):
        if trusted:
            auto_lib = (rdir / "lib").resolve()
            if auto_lib.is_dir() and str(auto_lib) not in out["paths"]:
                out["paths"].append(str(auto_lib))
        dom_dir = rdir / "domains"
        files: list[Path] = []
        if origin == "builtin":
            files.extend(sorted(rdir.glob("direct_*_libraries.json")))
        if dom_dir.is_dir() and (trusted or not dom_dir.is_symlink()):
            for cand in sorted(dom_dir.glob("*.json")):
                if trusted:
                    if cand.is_file():
                        files.append(cand)
                else:
                    safe = _safe_contained_file(cand, dom_dir)
                    if safe is not None:
                        files.append(safe)
        path_base = base_root if origin == "builtin" else rdir
        for p in files:
            try:
                doc = strict_json_loads(p.read_bytes(), require_object=True)
            except Exception:
                continue
            if trusted:
                for x in doc.get("paths") or ():
                    raw_rel = str(x).strip()
                    if not raw_rel:
                        continue
                    cand_dir = (path_base / raw_rel).resolve()
                    if not cand_dir.is_dir() and origin == "builtin":
                        cand_dir = (rdir / raw_rel).resolve()
                    if cand_dir.is_dir() and str(cand_dir) not in out["paths"]:
                        out["paths"].append(str(cand_dir))
                out["libraries"].extend(dict(x) for x in (doc.get("libraries") or ()) if isinstance(x, Mapping))
                out["request_seed_patches"].extend(
                    {str(k): str(v) for k, v in sp.items() if isinstance(v, str)}
                    for sp in (doc.get("request_seed_patches") or ())
                    if isinstance(sp, Mapping) and sp.get("role") and sp.get("field")
                )
                for ext, target in (doc.get("previewers") or {}).items():
                    if isinstance(target, str) and ":" in target:
                        ek = str(ext).strip().lower()
                        ek = ek if ek.startswith(".") else f".{ek}"
                        out["previewers"].setdefault(ek, target.strip())
            doc_aliases: dict[str, str] = {}
            for k_map in ("search_aliases", "suffix_aliases", "media_types"):
                for k, v in (doc.get(k_map) or {}).items():
                    if isinstance(v, str):
                        nk = str(k).lower()
                        nv = v.lower() if k_map != "media_types" else v
                        out[k_map].setdefault(nk, nv)
                        if k_map == "search_aliases":
                            doc_aliases[nk] = nv
            if doc_aliases:
                raw_dom = str(doc.get("domain") or "").strip().lower() or p.stem.lower()
                raw_prefs = [str(x).strip().lower() for x in (doc.get("method_prefixes") or ()) if str(x).strip()]
                sc_slots = (doc.get("schema_compatibility") or {}).get("method_slots")
                if isinstance(sc_slots, Mapping):
                    raw_prefs.extend(str(k).strip().lower() for k in sc_slots if str(k).strip())
                raw_stoks = [str(x).strip().lower() for x in (doc.get("scope_tokens") or ()) if str(x).strip()]
                out["scoped_search_aliases"].append({
                    "origin": origin,
                    "domain": raw_dom,
                    "aliases": doc_aliases,
                    "prefixes": sorted(set(raw_prefs)),
                    "scope_tokens": sorted(set(raw_stoks)),
                })
            for k_lst, strip_dot in (("media_tokens", False), ("format_map", True)):
                for k, vals in (doc.get(k_lst) or {}).items():
                    if isinstance(vals, Sequence) and not isinstance(vals, (str, bytes)):
                        kk = str(k).lower().lstrip(".") if strip_dot else str(k).lower()
                        dst = out[k_lst].setdefault(kk, [])
                        for t in vals:
                            st = str(t).lower()
                            if st not in dst:
                                dst.append(st)
            out["sniff_rules"].extend(
                dict(sr)
                for sr in (doc.get("sniff_rules") or ())
                if isinstance(sr, Mapping) and sr.get("prefixes") and sr.get("ext")
            )
            sc = doc.get("schema_compatibility")
            if isinstance(sc, Mapping):
                out["schema_compatibility"]["aliases"].extend(
                    [str(x) for x in g]
                    for g in (sc.get("aliases") or ())
                    if isinstance(g, Sequence) and not isinstance(g, (str, bytes))
                )
                for mb, tps in (sc.get("method_slots") or {}).items():
                    if isinstance(tps, Sequence) and not isinstance(tps, (str, bytes)):
                        out["schema_compatibility"]["method_slots"].setdefault(str(mb).lower(), []).extend(
                            str(t) for t in tps
                        )
            for pref, cfg in (doc.get("uri_shorthands") or {}).items():
                if isinstance(cfg, Mapping) and isinstance(cfg.get("default"), str):
                    pk = str(pref).lower().rstrip(":")
                    out["uri_shorthands"].setdefault(
                        pk,
                        {str(k): str(v) for k, v in cfg.items() if isinstance(v, str)},
                    )
    return out


def resolve_default_science_python() -> str:
    for cand in (os.environ.get("GX_SCI_PYTHON"), shutil.which("python3"), shutil.which("python"), sys.executable):
        if cand and os.access(cand, os.X_OK):
            return os.path.abspath(cand)
    return sys.executable


def domain_uri_shorthands(hroot: Path | None = None) -> dict[str, dict[str, str]]:
    return load_domain_manifests(hroot)["uri_shorthands"]


def domain_media_types(hroot: Path | None = None) -> dict[str, str]:
    return load_domain_manifests(hroot)["media_types"]


def domain_previewers(hroot: Path | None = None) -> dict[str, str]:
    """Return trusted domain previewer targets (`{ext: 'mod:fn'}`) from Layers 1–2 only."""
    return dict(load_domain_manifests(hroot, allow_station=False)["previewers"])


def schema_compatibility(hroot: Path | None = None) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    raw = load_domain_manifests(hroot).get("schema_compatibility")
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
                    method_slots[str(mbase).strip().lower()] = {
                        str(t).strip().lower() for t in types if str(t).strip()
                    }
    return aliases, method_slots


def domain_library_paths(hroot: Path | None = None) -> list[str]:
    return list(load_domain_manifests(hroot, allow_station=False)["paths"])


def direct_libraries(hroot: Path | None = None) -> list[dict[str, Any]]:
    return load_domain_manifests(hroot, allow_station=False)["libraries"]


def discover_pack_method_files(
    hroot: Path | None = None,
    *,
    allow_station: bool = True,
    station_home: Path | str | None = None,
    include_builtin: bool = False,
) -> list[tuple[Path, str, bool]]:
    """Discover `.py` method files across symmetric pack roots (`(path, origin, trusted)`)."""
    out: list[tuple[Path, str, bool]] = []
    for rdir, origin, trusted in iter_pack_roots(hroot, allow_station=allow_station, station_home=station_home):
        if origin == "builtin" and not include_builtin:
            continue
        mdir = rdir / "methods"
        if not mdir.is_dir() or (not trusted and mdir.is_symlink()):
            continue
        for pyf in sorted(mdir.rglob("*.py")):
            try:
                rel_parts = pyf.relative_to(mdir).parts
            except ValueError:
                continue
            if any(part.startswith("_") or part.startswith(".") for part in rel_parts):
                continue
            if trusted:
                if pyf.is_file():
                    out.append((pyf.resolve(), origin, True))
            else:
                safe = _safe_contained_file(pyf, mdir)
                if safe is not None:
                    out.append((safe, origin, False))
    return out


def discover_station_method_files(*, allow_station: bool = True, station_home: Path | str | None = None) -> list[Path]:
    """Return regular non-symlink `.py` plugin files from `$GX_STATION_HOME/station_memory/methods/`."""
    return [
        p
        for p, origin, _trusted in discover_pack_method_files(
            allow_station=allow_station,
            station_home=station_home,
            include_builtin=False,
        )
        if origin == "station_memory"
    ]


def _scan_database_dir(
    ddir: Path, *, include_keywords: bool, require_safe: bool, seen_ids: set[str], origin: str
) -> list[dict[str, Any]]:
    if not ddir.is_dir() or (require_safe and ddir.is_symlink()):
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(ddir.iterdir()):
        if p.name.startswith(".") or p.suffix.lower() not in (".json", ".md"):
            continue
        safe = _safe_contained_file(p, ddir) if require_safe else (p.resolve() if p.is_file() else None)
        if safe is None:
            continue
        try:
            st = safe.stat()
        except OSError:
            continue
        ckey = (str(safe), int(st.st_mtime_ns), int(st.st_size))
        if ckey not in _DB_META_CACHE:
            raw = safe.read_text(encoding="utf-8", errors="replace")
            pid, title, desc = safe.stem, safe.stem, safe.stem
            if safe.suffix.lower() == ".json":
                try:
                    doc = strict_json_loads(raw, require_object=True)
                    pid = str(doc.get("id") or safe.stem)
                    title = str(doc.get("title") or doc.get("name") or pid)
                    desc = str(doc.get("description") or title)
                except Exception:
                    pass
            _DB_META_CACHE[ckey] = (
                {
                    "id": pid,
                    "kind": "database",
                    "path": ckey[0],
                    "title": title[:120],
                    "description": desc[:160],
                },
                raw[:2000].lower(),
            )
        base_ent, kw = _DB_META_CACHE[ckey]
        if base_ent["id"] in seen_ids:
            continue
        seen_ids.add(base_ent["id"])
        ent = {
            **base_ent,
            **({"origin": origin} if origin != "builtin" else {}),
            **({"_keywords": kw} if include_keywords else {}),
        }
        out.append(ent)
    return out


def discover_databases(
    hroot: Path | None = None, *, include_keywords: bool = False, allow_station: bool = True
) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    out: list[dict[str, Any]] = []
    for rdir, origin, trusted in iter_pack_roots(hroot, allow_station=allow_station):
        out.extend(
            _scan_database_dir(
                rdir / "databases",
                include_keywords=include_keywords,
                require_safe=(not trusted),
                seen_ids=seen_ids,
                origin=origin,
            )
        )
    return out


def read_database(name: str, hroot: Path | None = None, *, allow_station: bool = True) -> dict[str, Any] | None:
    target = str(name or "").strip()
    if not target:
        return None
    for it in discover_databases(hroot=hroot, allow_station=allow_station):
        p = Path(it["path"])
        if target in (it["id"], p.stem, p.name):
            text = p.read_text(encoding="utf-8", errors="replace")
            res: dict[str, Any] = {
                "id": it["id"],
                "kind": "database",
                "path": it["path"],
                "title": it["title"],
                "content": text,
            }
            if p.suffix.lower() == ".json":
                try:
                    res["data"] = strict_json_loads(text, require_object=True)
                except Exception:
                    pass
            return res
    return None


def _scan_skills_dir(
    sdir: Path, *, include_keywords: bool, require_safe: bool, seen_ids: set[str], origin: str
) -> list[dict[str, Any]]:
    if not sdir.is_dir() or (require_safe and sdir.is_symlink()):
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(sdir.glob("*.md")):
        safe = _safe_contained_file(p, sdir) if require_safe else (p.resolve() if p.is_file() else None)
        if safe is None or safe.stem in seen_ids:
            continue
        seen_ids.add(safe.stem)
        raw = safe.read_text(encoding="utf-8", errors="replace")
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        title = lines[0].lstrip("#").strip() if lines else safe.stem
        desc = next((ln for ln in lines[1:] if not ln.startswith("#")), title)
        out.append(
            {
                "id": safe.stem,
                "kind": "skill",
                "path": str(safe),
                "title": title,
                "description": desc[:160],
                **({"origin": origin} if origin != "builtin" else {}),
                **({"_keywords": raw[:2000].lower()} if include_keywords else {}),
            }
        )
    return out


def discover_optional_skills(
    hroot: Path | None = None, *, include_keywords: bool = False, allow_station: bool = True
) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    out: list[dict[str, Any]] = []
    for rdir, origin, trusted in iter_pack_roots(hroot, allow_station=allow_station):
        out.extend(
            _scan_skills_dir(
                rdir / "skills",
                include_keywords=include_keywords,
                require_safe=(not trusted),
                seen_ids=seen_ids,
                origin=origin,
            )
        )
    return out


def read_optional_skill(name: str, hroot: Path | None = None, *, allow_station: bool = True) -> dict[str, Any] | None:
    stem = name[:-3] if name.endswith(".md") else name
    if not re.fullmatch(r"[A-Za-z0-9._-]+", stem):
        return None
    for rdir, _origin, trusted in iter_pack_roots(hroot, allow_station=allow_station):
        sdir = rdir / "skills"
        if not sdir.is_dir():
            continue
        if trusted:
            p = (sdir / f"{stem}.md").resolve()
            if p.parent == sdir.resolve() and p.is_file():
                return {"id": stem, "kind": "skill", "path": str(p), "content": p.read_text(encoding="utf-8", errors="replace")}
        else:
            safe = _safe_contained_file(sdir / f"{stem}.md", sdir)
            if safe is not None:
                return {"id": stem, "kind": "skill", "path": str(safe), "content": safe.read_text(encoding="utf-8", errors="replace")}
    return None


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


def _merge_env_cfg_file(
    envs: dict[str, dict[str, Any]],
    cfg: Path,
    *,
    base_vars: Mapping[str, str],
    pack_root: Path | None = None,
    override: bool = True,
) -> None:
    if not cfg.is_file():
        return
    try:
        doc = strict_json_loads(cfg.read_bytes(), require_object=True)
    except Exception:
        return
    vars_map: dict[str, str] = dict(base_vars)
    if pack_root is not None:
        vars_map["GX_PACK_ROOT"] = str(pack_root.resolve())
    for rname, rmeta in (doc.get("roots") or {}).items():
        if str(rname) not in vars_map:
            if os.environ.get(str(rname)):
                vars_map[str(rname)] = os.environ[str(rname)]
            elif isinstance(rmeta, Mapping) and isinstance(rmeta.get("default"), str):
                vars_map[str(rname)] = _expand_vars(rmeta["default"], vars_map)
    items_raw: list[Mapping[str, Any]] = []
    if isinstance(doc.get("environments"), list):
        items_raw = [x for x in doc["environments"] if isinstance(x, Mapping) and x.get("env_id")]
    else:
        for k, v in doc.items():
            if k not in ("roots", "schema", "version", "description") and isinstance(v, Mapping):
                items_raw.append({"env_id": str(v.get("env_id") or k), **dict(v)})
    for item in items_raw:
        eid = str(item["env_id"])
        if not override and eid in envs:
            continue
        prefix = _expand_vars(str(item.get("prefix") or ""), vars_map)
        raw_py = str(item.get("python_executable") or item.get("python") or "")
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
        rt_pref = [
            _expand_vars(str(t).replace("{env.prefix}", prefix), vars_map)
            for t in (item.get("argv_prefix") or ())
            if isinstance(t, str) and str(t).strip()
        ]
        env_allow = [str(k) for k in (item.get("env_allowlist") or ()) if isinstance(k, str) and k.strip()]
        static_env = {
            str(ek): _expand_vars(str(ev).replace("{env.prefix}", prefix), vars_map)
            for ek, ev in (item.get("env") or {}).items()
            if isinstance(ek, str) and ek.strip() and isinstance(ev, str)
        }
        envs[eid] = {
            "env_id": eid,
            "python": py_exe,
            "prefix": prefix,
            "binaries": bins,
            **({"argv_prefix": rt_pref} if rt_pref else {}),
            **({"env_allowlist": env_allow} if env_allow else {}),
            **({"env": static_env} if static_env else {}),
        }


def load_site_environments(hroot: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load site environments: built-in > earlier GX_PACK_PATHS > later GX_PACK_PATHS, overridden by GX_SITE_ENVIRONMENTS."""
    root = (hroot or harness_root()).resolve()
    sci_root = _detect_science_root(root) or ""
    ash_root_env = os.environ.get("GX_ASH_PROJ_ROOT") or ""
    pack_env = os.environ.get("GX_PACK_PATHS") or ""
    site_env_overlay = os.environ.get("GX_SITE_ENVIRONMENTS") or ""
    cfg_files: list[tuple[Path, Path | None, bool]] = [(root / "config" / "science_environments.json", None, True)]
    for rdir, origin, trusted in iter_pack_roots(root, allow_station=False):
        if trusted and origin != "builtin":
            cfg_files.append((rdir / "environments.json", rdir, False))
    for raw_cfg in site_env_overlay.split(os.pathsep):
        c_str = raw_cfg.strip()
        if not c_str:
            continue
        try:
            cp = Path(c_str).expanduser().resolve()
        except OSError:
            continue
        cfg_files.append((cp, cp.parent, True))
    stamps: list[tuple[str, int, int]] = []
    for cf, _pr, _ov in cfg_files:
        try:
            st = cf.stat()
            stamps.append((str(cf), int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            continue
    key = (str(root), sci_root, ash_root_env, pack_env, site_env_overlay, tuple(stamps))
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
    ash_cand = root.parent.parent.parent / "ash_proj"
    base_root = ash_root_env or sci_root or str(ash_cand if ash_cand.is_dir() else root.parent)
    base_vars: dict[str, str] = {
        "GX_ASH_PROJ_ROOT": base_root,
        **({"GX_SCIENCE_ROOT": sci_root} if sci_root else {}),
    }
    for cf, pr, ov in cfg_files:
        _merge_env_cfg_file(envs, cf, base_vars=base_vars, pack_root=pr, override=ov)
    _SITE_ENV_CACHE[key] = envs
    return envs


def count_live_valid_studies(*, current_run_id: str | None = None, limit: int = 16) -> int:
    """Count up to `limit` live-R15-validated cross-project Study Cards (honors heldout & memory gates)."""
    if (
        os.environ.get("GX_HELDOUT_RUN") == "1"
        or os.environ.get("GX_STUDY_MEMORY") == "0"
        or os.environ.get("GX_AUTO_REUSE") == "0"
    ):
        return 0
    sdir = station_memory_dir()
    if sdir is None or sdir.is_symlink():
        return 0
    studies_d = sdir / "studies"
    if studies_d.is_symlink() or not studies_d.is_dir():
        return 0
    try:
        from gx_libs.services.study_memory import MAX_CARD_BYTES, verify_study_card_live
    except Exception:
        return 0
    valid_n = 0
    checked_other = 0
    cap = max(1, int(limit))
    for fp in sorted(studies_d.glob("*.json"), reverse=True)[:100]:
        if checked_other >= cap:
            break
        try:
            if fp.is_symlink() or not fp.is_file() or fp.stat().st_size > MAX_CARD_BYTES:
                continue
            card = strict_json_loads(fp.read_bytes(), require_object=True)
        except Exception:
            continue
        orig = card.get("origin") if isinstance(card.get("origin"), Mapping) else {}
        srun = str(orig.get("source_run") or "")
        if not srun or (current_run_id and srun == current_run_id):
            continue
        checked_other += 1
        st, _reasons, _ms = verify_study_card_live(card)
        if st == "VALID":
            valid_n += 1
    return valid_n


def build_ambient_station_snapshot(
    catalog: Any,
    *,
    gpu_allocator: Any = None,
    task: str = "",
    store: Any = None,
    run_id: str | None = None,
    site_envs_fn: Callable[[], Mapping[str, Mapping[str, Any]]] | None = None,
) -> str:
    """Observational <=1100 B, <=9-line station capability manifest for Lead boot (0 imperatives, never blind)."""
    del store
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
                    gpu_line = f"Station GPU probe error: {str(raw_probe.get('error') or 'probe_failed')[:48]} | {py_exe}"
                else:
                    devs = list(raw_probe.get("devices") or ())
            elif isinstance(raw_probe, (list, tuple)):
                devs = list(raw_probe)
            if devs:
                free_mibs = [
                    float(
                        (dv.get("memory_free_mib") if dv.get("memory_free_mib") is not None else dv.get("free_mib", 0))
                        if isinstance(dv, Mapping)
                        else getattr(dv, "memory_free_mib", getattr(dv, "free_mib", 0)) or 0
                    )
                    for dv in devs
                ]
                dev_names = [
                    str((dv.get("name", "GPU") if isinstance(dv, Mapping) else getattr(dv, "name", "GPU")) or "GPU")
                    .replace("NVIDIA ", "")
                    .strip()[:24]
                    or "GPU"
                    for dv in devs
                ]
                dname = dev_names[0] if len(set(dev_names)) == 1 else "mixed GPU"
                tot_g = int(round(sum(free_mibs) / 1024.0))
                min_g = int(round(min(free_mibs) / 1024.0))
                if len(devs) > 1:
                    gpu_line = f"Station {len(devs)}x {dname} free {tot_g} GiB (min {min_g}) | {py_exe}"
                else:
                    gpu_line = f"Station 1x {dname} free {tot_g} GiB | {py_exe}"
        except Exception as exc:
            gpu_line = f"Station GPU probe error: {type(exc).__name__} | {py_exe}"

    catalog._ensure_library_methods()
    all_cands = [sp for sp, _ in catalog._dedup_methods() if sp.tier in ("general", "diagnostic")]
    gen_by_id = {sp.method_id: sp for sp in all_cands if sp.tier == "general"}
    diag_by_id = {sp.method_id: sp for sp in all_cands if sp.tier == "diagnostic"}
    gen_chosen: list[Any] = []
    diag_pick: Any = None
    seen_ids: set[str] = set()
    if task:
        hits = catalog.search(query=task[:4000], kind="method", limit=12, compact=True, ambient=True)
        for h in hits:
            mid = str(h.get("id") or "")
            if h.get("kind") != "method" or mid in seen_ids:
                continue
            if mid in gen_by_id:
                gen_chosen.append(gen_by_id[mid])
                seen_ids.add(mid)
            elif mid in diag_by_id and diag_pick is None:
                diag_pick = diag_by_id[mid]
                seen_ids.add(mid)
    if not task and not gen_chosen and diag_pick is None:
        for sp in sorted(gen_by_id.values(), key=lambda x: x.method_id):
            if sp.method_id not in seen_ids:
                gen_chosen.append(sp)
                seen_ids.add(sp.method_id)
        if diag_by_id:
            diag_pick = sorted(diag_by_id.values(), key=lambda x: x.method_id)[0]

    def _fit_utf8(s: str, limit_b: int) -> str:
        raw = s.encode("utf-8")
        return raw[:limit_b].decode("utf-8", errors="ignore") if len(raw) > limit_b else s

    def _short_desc(text: str, max_b: int = 80) -> str:
        clean = " ".join(str(text or "").split())
        if len(clean.encode("utf-8")) <= max_b:
            return clean
        cut = _fit_utf8(clean, max_b - 3).rsplit(" ", 1)[0].rstrip(",;:-")
        return f"{cut}..." if cut else _fit_utf8(clean, max_b)

    def _fmt_method(sp: Any) -> str:
        g_spec = sp.resources.get("gpu") or sp.gpu_resources.get("gpu")
        if isinstance(g_spec, Mapping) and g_spec.get("memory_mib"):
            g_txt = f"{int(round(int(g_spec.get('memory_mib', 0)) / 1024.0))} GiB"
        else:
            g_txt = "CPU"
        if not sp.resources.get("gpu") and sp.gpu_resources:
            g_txt = f"CUDA {g_txt} opt"
        b_tag = " | batch" if isinstance((sp.method_card or {}).get("batch"), Mapping) else ""
        v_tag = " | verified" if (sp.method_card or {}).get("verified") else ""
        mid_clean = " ".join(str(sp.method_id or "").split())[:64]
        return f"- {mid_clean} ({g_txt}{b_tag}{v_tag}): {_short_desc(sp.description, 80)}"

    env_line = ""
    envs_loader = site_envs_fn or load_site_environments
    try:
        present_dirs: dict[str, int] = {}
        present_n = 0
        for eid, einfo in envs_loader().items():
            ep = str(einfo.get("python") or "")
            has_container = bool(einfo.get("argv_prefix"))
            if eid != "control-plane-python" and ((ep and os.path.isfile(ep)) or has_container):
                present_n += 1
                pref = str(einfo.get("prefix") or "").strip()
                if pref:
                    proot = str(Path(os.path.normpath(pref)).parent)
                elif ep and os.path.isfile(ep):
                    ep_parents = Path(os.path.normpath(ep)).parents
                    proot = str(ep_parents[min(2, len(ep_parents) - 1)])
                else:
                    proot = "container"
                present_dirs[proot] = present_dirs.get(proot, 0) + 1
        if present_n > 0 and present_dirs:
            top_root, top_n = max(present_dirs.items(), key=lambda kv: (kv[1], kv[0]))
            label_n = f"{top_n}/{present_n}" if len(present_dirs) > 1 else str(top_n)
            env_line = _fit_utf8(f"Envs ({label_n}): {top_root}", 115)
    except Exception:
        env_line = ""

    mem_n = 0
    if station_memory_enabled() and os.environ.get("GX_STUDY_MEMORY") != "0":
        sdir_b = station_memory_dir()
        if sdir_b is not None and not sdir_b.is_symlink() and (sdir_b / "studies").is_dir() and not (sdir_b / "studies").is_symlink():
            try:
                for p in sorted((sdir_b / "studies").glob("*.json"), reverse=True)[:32]:
                    if p.is_symlink() or not p.is_file() or p.stat().st_size > 4096:
                        continue
                    cdoc = strict_json_loads(p.read_bytes(), require_object=True)
                    orig = cdoc.get("origin") if isinstance(cdoc.get("origin"), Mapping) else {}
                    srun = str(orig.get("source_run") or "")
                    if srun and (not run_id or srun != run_id):
                        mem_n += 1
            except Exception:
                mem_n = 0
    mem_seg = f" | mem {mem_n}" if mem_n > 0 else ""
    budget_b = 980
    max_lines = 9
    header = _fit_utf8(" ".join(str(gpu_line).split()), 120)
    footer = f"gx_find(ref=<id>) | gx_run('wait',...) | skills {len(discover_optional_skills())} | dbs {len(discover_databases())}{mem_seg}"
    tail_lines = ([env_line] if env_line else []) + [footer]
    max_mid = max(1, max_lines - 1 - len(tail_lines))
    diag_line = _fmt_method(diag_pick) if diag_pick is not None else ""
    reserve_tail = ([diag_line] if diag_line else []) + tail_lines
    mid_lines: list[str] = []
    for sp in gen_chosen[: max_mid - (1 if diag_line else 0)]:
        line = _fmt_method(sp)
        cand_lines = [header, *mid_lines, line, *reserve_tail]
        if len(cand_lines) <= max_lines and len("\n".join(cand_lines).encode("utf-8")) <= budget_b:
            mid_lines.append(line)
        else:
            break
    if diag_line:
        cand_with_diag = [header, *mid_lines, diag_line, *tail_lines]
        if len(cand_with_diag) <= max_lines and len("\n".join(cand_with_diag).encode("utf-8")) <= budget_b:
            mid_lines.append(diag_line)
    lines_out = [header, *mid_lines, *tail_lines]
    return _fit_utf8("\n".join(lines_out), budget_b)
