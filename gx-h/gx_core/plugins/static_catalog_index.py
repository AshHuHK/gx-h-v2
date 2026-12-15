"""External regenerable pure-data static catalog index for zero-import discovery and selection.

Design invariants:
- Pure JSON data only — NEVER serializes Python callbacks, hooks, or runtime handles.
- Stored outside all signed plugin packages (`config/static_catalog_index.json`), safely deletable
  and regenerable from verified release inputs (`gx-p0 plugin verify-catalog --write-index`).
- Composite `invalidation_key` hashes release manifest & retirement scope, dependency manifests,
  builtin shipped packages & scripts, taxonomy errata & package-local taxonomy files, version
  routing, site access policy, provider compatibility, legacy slot contracts, and projection version.
- Cache miss / stale / corrupt index falls back transparently to the exact same compilation path.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from .. import config
from ..capabilities import shipped
from ..domain import ids

SCHEMA_VERSION = "gx.static_catalog_index/1"
PROJECTION_VERSION = 1
INDEX_FILENAME = "static_catalog_index.json"

_CONFIG_KEY_FILES = (
    "workflow_packages.json",
    "goal_provider_compatibility.json",
    "shipped.json",
    "method_card_taxonomy.json",
    "version_routing.json",
    "science_site_access.json",
)


def _file_sha256(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def index_path(config_dir: Path | None = None) -> Path:
    return (config_dir or config.CONFIG_DIR) / INDEX_FILENAME


def index_stat_key(config_dir: Path | None = None) -> tuple[int, int, int]:
    path = index_path(config_dir)
    try:
        st = path.stat()
        return (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        return (0, 0, 0)


def compute_invalidation_key(
    harness_root: Path | None = None,
    config_dir: Path | None = None,
    install_root: Path | None = None,
) -> str:
    """Compute a deterministic content digest over all inputs that determine catalog projections."""
    root = harness_root or config.HARNESS_ROOT
    cfg = config_dir or config.CONFIG_DIR
    pkg_root = install_root or (root / "plugins" / "installed")

    config_digests = {name: _file_sha256(cfg / name) for name in _CONFIG_KEY_FILES}

    # Builtin shipped manifests and their referenced entry_script / parser files.
    shipped_files: dict[str, Any] = {}
    for cap, rel in sorted(shipped.MANIFESTS.items()):
        mpath = root / rel
        msha = _file_sha256(mpath)
        entry: dict[str, Any] = {"manifest": rel, "manifest_sha256": msha}
        if msha is not None:
            try:
                bundle = json.loads(mpath.read_bytes())
                if isinstance(bundle, dict):
                    for slot in ("entry_script", "parser"):
                        srel = bundle.get(slot)
                        if isinstance(srel, str) and srel:
                            entry[slot] = {"path": srel, "sha256": _file_sha256(root / srel)}
            except (ValueError, OSError):
                entry["parse_error"] = True
        shipped_files[cap] = entry

    # Package-level metadata files (gx_plugin.json for dependency edges/labels and optional
    # catalog_taxonomy.json) read purely as bytes — zero Python imports.
    package_meta: list[list[Any]] = []
    wp_path = cfg / "workflow_packages.json"
    if wp_path.is_file():
        try:
            wp = json.loads(wp_path.read_bytes())
        except (ValueError, OSError):
            wp = {}
        seen_paths: set[str] = set()
        for group in ("plugins", "archived_plugins"):
            for row in wp.get(group) or ():
                if not isinstance(row, dict) or not isinstance(row.get("path"), str):
                    continue
                rel_path = row["path"]
                if rel_path in seen_paths:
                    continue
                seen_paths.add(rel_path)
                pdir = pkg_root / rel_path
                package_meta.append([
                    rel_path,
                    row.get("sha256"),
                    _file_sha256(pdir / "gx_plugin.json"),
                    _file_sha256(pdir / "catalog_taxonomy.json"),
                ])
        package_meta.sort(key=lambda item: item[0])

    legacy_slots_sha = _file_sha256(root / "adapters" / "scientific" / "legacy_slot_contracts.py")

    basis = {
        "schema": SCHEMA_VERSION,
        "projection_version": PROJECTION_VERSION,
        "configs": config_digests,
        "shipped": shipped_files,
        "package_meta": package_meta,
        "legacy_slot_contracts_sha256": legacy_slots_sha,
    }
    return ids.sha256_of_obj(basis)


def load_valid(
    harness_root: Path | None = None,
    config_dir: Path | None = None,
    *,
    install_root: Path | None = None,
    expected_key: str | None = None,
) -> dict[str, Any] | None:
    """Return the verified pure-data index dict when present and matching `invalidation_key`."""
    root = harness_root or config.HARNESS_ROOT
    cfg = config_dir or config.CONFIG_DIR
    path = index_path(cfg)
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    if doc.get("schema") != SCHEMA_VERSION or doc.get("projection_version") != PROJECTION_VERSION:
        return None
    want_key = expected_key or compute_invalidation_key(root, cfg, install_root=install_root)
    if doc.get("invalidation_key") != want_key:
        return None
    required_keys = (
        "active_methods",
        "archived_extra_methods",
        "active_skills",
        "archived_extra_skills",
        "active_unavailable",
        "full_unavailable",
        "builtin_cards",
        "builtin_unavailable",
        "research_modules",
        "providers",
    )
    if not all(k in doc for k in required_keys):
        return None
    return doc


def _method_row_identity(row: dict[str, Any]) -> tuple[Any, ...]:
    return (
        row.get("capability_version"),
        row.get("provider"),
        row.get("portable_sha256"),
        bool(row.get("_archived")),
    )


def _skill_row_identity(row: dict[str, Any]) -> tuple[Any, ...]:
    return (
        row.get("reference"),
        row.get("provider"),
        row.get("digest"),
    )


def build_index(
    harness_root: Path | None = None,
    config_dir: Path | None = None,
    *,
    install_root: Path | None = None,
    registry: Any = None,
) -> dict[str, Any]:
    """Compile the complete pure-data static catalog index from verified release packages.

    Accepts an optional pre-bootstrapped `registry` (e.g. from `catalog_invariants.release_catalog_report`)
    so release verification and index generation reuse the exact same verified pins and contributions.
    """
    from types import MappingProxyType
    from ..p0 import catalog_index, v62_catalog
    from . import goal, loader
    from .author_api import _copy_schema
    from .catalog import Catalog, Pin

    root = harness_root or config.HARNESS_ROOT
    cfg = config_dir or config.CONFIG_DIR
    pkg_root = install_root or (root / "plugins" / "installed")
    wp_path = cfg / "workflow_packages.json"

    inv_key = compute_invalidation_key(root, cfg, install_root=pkg_root)

    wp = json.loads(wp_path.read_text(encoding="utf-8"))
    active_rows = [r for r in (wp.get("plugins") or ()) if isinstance(r, dict) and isinstance(r.get("path"), str)]
    archived_rows = [r for r in (wp.get("archived_plugins") or ()) if isinstance(r, dict) and isinstance(r.get("path"), str)]
    active_paths = {r["path"] for r in active_rows}
    archived_paths = {r["path"] for r in archived_rows}

    active_catalog = Catalog(pkg_root, wp_path, include_archived=False)
    full_catalog = Catalog(pkg_root, wp_path, include_archived=True)

    if registry is None:
        all_pins = [
            Pin(*r["path"].split("/", 1), r["sha256"])
            for r in [*active_rows, *archived_rows]
            if "/" in r["path"] and r.get("sha256")
        ]
        registry = loader.bootstrap(install_root=pkg_root, catalog_path=wp_path, selected=all_pins)

    # Split active-only registry view from full registry without re-bootstrapping any plugin.
    active_keys = set(active_catalog.keys())
    all_loaded_plugins = list(registry.plugins.values())

    # Active closure includes active roots AND any dependency they pull in.
    active_pin_map: dict[Pin, Any] = {}
    for pin, pkg in registry.plugins.items():
        if (pin.id, pin.version) in active_keys:
            for dep_pkg in goal.dependency_closure(all_loaded_plugins, pkg):
                active_pin_map[dep_pkg.pin] = dep_pkg
    active_failures = {k: v for k, v in registry.failures.items() if k in active_keys}
    active_registry = loader.Registry(
        MappingProxyType(active_pin_map),
        tuple((p.id, p.version) for p in active_pin_map),
        MappingProxyType(active_failures),
    )

    active_compiled = catalog_index._compile_from_registry(
        root, cfg, active_registry, active_catalog, include_archived=False
    )
    full_compiled = catalog_index._compile_from_registry(
        root, cfg, registry, full_catalog, include_archived=True
    )

    active_method_keys = {_method_row_identity(m) for m in active_compiled.methods}
    full_method_keys = {_method_row_identity(m) for m in full_compiled.methods}
    archived_extra_methods = [
        m for m in full_compiled.methods if _method_row_identity(m) not in active_method_keys
    ]
    full_excluded_active_methods = [
        list(_method_row_identity(m)) for m in active_compiled.methods if _method_row_identity(m) not in full_method_keys
    ]
    active_skill_keys = {_skill_row_identity(s) for s in active_compiled.skills}
    archived_extra_skills = [
        s for s in full_compiled.skills if _skill_row_identity(s) not in active_skill_keys
    ]

    # Builtin shipped cards (metric_contract=False, for v62_catalog._release_method_cards / _choice_cards).
    builtin_unavailable: list[str] = []
    builtin_cards = v62_catalog._release_method_cards_live(
        harness_root=root, config_dir=cfg, unavailable=builtin_unavailable
    )

    # Active research module declarations + their dependency closures.
    research_modules: list[dict[str, Any]] = []
    for pkg in sorted(active_pin_map.values(), key=lambda p: (p.pin.id, p.pin.version, p.pin.digest)):
        if not pkg.contributions.research_modules:
            continue
        closure = goal.dependency_closure(all_loaded_plugins, pkg)
        closure_docs = [
            goal._document(p.pin)
            for p in sorted(closure, key=lambda x: (x.pin.id, x.pin.version, x.pin.digest))
        ]
        for (mod_id, mod_ver), reg_decl in sorted(pkg.contributions.research_modules.items()):
            declaration = _copy_schema(reg_decl, freeze=False)
            research_modules.append({
                "module_id": mod_id,
                "version": mod_ver,
                "plugin": goal._document(pkg.pin),
                "provider_closure": closure_docs,
                "declaration": declaration,
                "declaration_sha256": ids.sha256_of_obj(declaration),
            })

    # Provider capability map + dependency closure for zero-import goal._discover & _choice_cards.
    providers: list[dict[str, Any]] = []
    for pkg in sorted(all_loaded_plugins, key=lambda p: (p.pin.id, p.pin.version, p.pin.digest)):
        rel_path = f"{pkg.pin.id}/{pkg.pin.version}"
        closure = goal.dependency_closure(all_loaded_plugins, pkg)
        closure_docs = [
            goal._document(p.pin)
            for p in sorted(closure, key=lambda x: (x.pin.id, x.pin.version, x.pin.digest))
        ]
        cap_refs = dict(sorted(goal._methods(pkg).items()))
        providers.append({
            "pin": goal._document(pkg.pin),
            "active": rel_path in active_paths,
            "archived": rel_path in archived_paths,
            "has_workflows": bool(pkg.contributions.workflows),
            "goal_methods": sorted(pkg.contributions.goal_methods),
            "capability_refs": cap_refs,
            "dependency_closure": closure_docs,
        })

    doc = {
        "schema": SCHEMA_VERSION,
        "projection_version": PROJECTION_VERSION,
        "invalidation_key": inv_key,
        "active_methods": list(active_compiled.methods),
        "archived_extra_methods": archived_extra_methods,
        "full_excluded_active_methods": full_excluded_active_methods,
        "active_skills": list(active_compiled.skills),
        "archived_extra_skills": archived_extra_skills,
        "active_unavailable": list(active_compiled.unavailable),
        "full_unavailable": list(full_compiled.unavailable),
        "builtin_cards": builtin_cards,
        "builtin_unavailable": builtin_unavailable,
        "research_modules": research_modules,
        "providers": providers,
        "failures": {"@".join(k): v for k, v in sorted(registry.failures.items())},
    }
    # Normalize to strict JSON-native types (e.g. tuple -> list) so in-memory builds and disk reads match identically.
    return json.loads(json.dumps(doc, ensure_ascii=False, sort_keys=True))


def write_index(
    doc: dict[str, Any],
    config_dir: Path | None = None,
) -> Path:
    """Atomically write the regenerable pure-data index outside all signed plugin packages."""
    target = index_path(config_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            json.dump(doc, tmp, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
        finally:
            tmp_path.unlink(missing_ok=True)
    return target
