"""External regenerable pure-data static catalog index for zero-import discovery and selection.

Design invariants:
- Pure JSON data only — NEVER serializes Python callbacks, hooks, or runtime handles.
- Stored outside all signed plugin packages (`config/static_catalog_index.json`), safely deletable
  and regenerable from verified release inputs (`gx-p0 plugin verify-catalog --write-index`).
- Content SHA-256 and `invalidation_key` of `static_catalog_index.json` are pinned in the trusted
  release record (`config/workflow_packages.json#static_catalog_index`). An unpinned or modified
  index file is rejected immediately and falls back transparently to live verified loading.
- Composite `invalidation_key` hashes release manifest & retirement scope (excluding the index
  pin itself), builtin shipped packages & scripts, taxonomy errata, version routing, site access
  policy, provider compatibility, legacy slot contracts, and projection version.
- Actual installed package directories are verified against `workflow_packages.json` package
  digests (`package_digest`, zero Python imports) on first load and whenever any file stat in a
  package tree changes — catching in-place package tampering without re-hashing unchanged trees or
  importing plugins.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
import threading
from typing import Any, Iterable

from .. import config
from ..capabilities import shipped
from ..domain import ids
from .catalog import package_digest

SCHEMA_VERSION = "gx.static_catalog_index/1"
PROJECTION_VERSION = 4
INDEX_FILENAME = "static_catalog_index.json"
RELEASE_PIN_KEY = "static_catalog_index"
_HEX64 = re.compile(r"[a-f0-9]{64}")

_CONFIG_KEY_FILES = (
    "goal_provider_compatibility.json",
    "shipped.json",
    "method_card_taxonomy.json",
    "version_routing.json",
    "science_site_access.json",
)

_CACHE_LOCK = threading.RLock()
# (str(pkg_root), rel_path) -> (verified_package_sha256, physical_root_sig, stat_tree_signature)
_VERIFIED_PACKAGES: dict[tuple[str, str], tuple[str, tuple[Any, ...], tuple[Any, ...]]] = {}
# (str(harness_root), str(config_dir)) -> (idx_bytes_sha256, invalidation_key, parsed_doc)
_LOADED_INDEX_DOCS: dict[tuple[str, str], tuple[str, str, dict[str, Any]]] = {}


def clear_caches() -> None:
    """Clear in-process verified package and parsed index caches."""
    with _CACHE_LOCK:
        _VERIFIED_PACKAGES.clear()
        _LOADED_INDEX_DOCS.clear()


def _file_sha256(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _read_wp_doc(cfg: Path) -> dict[str, Any] | None:
    wp_path = cfg / "workflow_packages.json"
    if not wp_path.is_file():
        return None
    try:
        doc = json.loads(wp_path.read_bytes())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _wp_release_sha256(wp: dict[str, Any] | None) -> str | None:
    """Hash all release fields of workflow_packages.json excluding the self-referential index pin."""
    if wp is None:
        return None
    release_body = {k: v for k, v in wp.items() if k != RELEASE_PIN_KEY}
    return ids.sha256_of_obj(release_body)


def index_path(config_dir: Path | None = None) -> Path:
    return (config_dir or config.CONFIG_DIR) / INDEX_FILENAME


def index_stat_key(config_dir: Path | None = None) -> tuple[int, int, int, int]:
    path = index_path(config_dir)
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return (0, 0, 0, 0)
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        return (0, 0, 0, 0)


def _physical_root_signature(path: Path) -> tuple[Any, ...] | None:
    """Verify every ancestor component from anchor to `path` is a real directory (matching catalog._physical_directory)."""
    try:
        physical = Path(os.path.abspath(path))
        cur = Path(physical.anchor)
        st_anchor = os.lstat(cur)
        if stat.S_ISLNK(st_anchor.st_mode) or not stat.S_ISDIR(st_anchor.st_mode):
            return None
        sig: list[tuple[Any, ...]] = [(physical.anchor, st_anchor.st_dev, st_anchor.st_ino, st_anchor.st_mode)]
        for part in physical.parts[1:]:
            cur = cur / part
            st_part = os.lstat(cur)
            if stat.S_ISLNK(st_part.st_mode) or not stat.S_ISDIR(st_part.st_mode):
                return None
            sig.append((part, st_part.st_dev, st_part.st_ino, st_part.st_mode))
        return tuple(sig)
    except OSError:
        return None


def _stat_package_tree(pkg_dir: Path, *, root: Path | None = None) -> tuple[Any, ...] | None:
    """Return a deterministic lstat signature of a physical package tree, or None on missing/symlink."""
    try:
        if root is not None:
            cur = Path(os.path.abspath(root))
            rel_parts = Path(os.path.abspath(pkg_dir)).relative_to(cur).parts
            for part in rel_parts[:-1]:
                cur = cur / part
                st_mid = os.lstat(cur)
                if stat.S_ISLNK(st_mid.st_mode) or not stat.S_ISDIR(st_mid.st_mode):
                    return None
        root_str = os.path.abspath(pkg_dir)
        st0 = os.lstat(root_str)
        if stat.S_ISLNK(st0.st_mode) or not stat.S_ISDIR(st0.st_mode):
            return None
        out: list[tuple[Any, ...]] = [("", st0.st_mode, st0.st_ino, st0.st_mtime_ns, st0.st_ctime_ns)]
        stack: list[tuple[str, str]] = [(root_str, "")]
        while stack:
            cur_dir, prefix = stack.pop()
            with os.scandir(cur_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
            for entry in entries:
                est = entry.stat(follow_symlinks=False)
                rel = prefix + entry.name
                if stat.S_ISLNK(est.st_mode):
                    return None
                if stat.S_ISDIR(est.st_mode):
                    out.append((rel + "/", est.st_mode, est.st_ino, est.st_mtime_ns, est.st_ctime_ns))
                    stack.append((entry.path, rel + "/"))
                elif stat.S_ISREG(est.st_mode):
                    out.append((rel, est.st_mode, est.st_ino, est.st_size, est.st_mtime_ns, est.st_ctime_ns))
                else:
                    return None
        return tuple(out)
    except OSError:
        return None


def _packages_integrity_ok(
    pkg_root: Path,
    wp: dict[str, Any],
    *,
    include_archived: bool = True,
    scope_packages: Iterable[str] | None = None,
) -> bool:
    """Verify actual on-disk package bytes against workflow_packages.json pins (zero Python imports).

    Runs `package_digest` on first check in this process and whenever any file/directory stat in a
    package tree changes; unchanged trees hit the in-process verified cache without re-hashing.
    """
    expected: dict[str, str] = {}
    groups = ("plugins", "archived_plugins") if include_archived or scope_packages is not None else ("plugins",)
    for group in groups:
        for row in wp.get(group) or ():
            if isinstance(row, dict) and isinstance(row.get("path"), str) and isinstance(row.get("sha256"), str):
                expected[row["path"]] = row["sha256"]

    if scope_packages is not None:
        targets = list(dict.fromkeys(scope_packages))
        if any(rel not in expected for rel in targets):
            return False
    else:
        targets = sorted(expected)

    root_sig = _physical_root_signature(pkg_root)
    if root_sig is None:
        return False

    root_key = os.path.abspath(pkg_root)
    for rel in targets:
        want_sha = expected[rel]
        if not _HEX64.fullmatch(want_sha):
            return False
        pkg_dir = pkg_root / rel
        sig = _stat_package_tree(pkg_dir, root=pkg_root)
        if sig is None:
            with _CACHE_LOCK:
                _VERIFIED_PACKAGES.pop((root_key, rel), None)
            return False
        cache_key = (root_key, rel)
        with _CACHE_LOCK:
            cached = _VERIFIED_PACKAGES.get(cache_key)
        if cached is not None and cached[0] == want_sha and cached[1] == root_sig and cached[2] == sig:
            continue
        try:
            actual = package_digest(pkg_dir)
        except (ValueError, OSError):
            with _CACHE_LOCK:
                _VERIFIED_PACKAGES.pop(cache_key, None)
            return False
        if actual != want_sha:
            with _CACHE_LOCK:
                _VERIFIED_PACKAGES.pop(cache_key, None)
            return False
        with _CACHE_LOCK:
            _VERIFIED_PACKAGES[cache_key] = (want_sha, root_sig, sig)
    return True


def package_tree_signature(
    harness_root: Path | None = None,
    config_dir: Path | None = None,
    *,
    install_root: Path | None = None,
    include_archived: bool = False,
) -> str:
    """Lightweight stat fingerprint over physical install root and registered package trees."""
    root = harness_root or config.HARNESS_ROOT
    cfg = config_dir or config.CONFIG_DIR
    pkg_root = install_root or (root / "plugins" / "installed")
    root_sig = _physical_root_signature(pkg_root)
    if root_sig is None:
        return "invalid_root"
    wp = _read_wp_doc(cfg)
    if wp is None:
        return "no_wp"
    groups = ("plugins", "archived_plugins") if include_archived else ("plugins",)
    items = []
    for group in groups:
        for row in wp.get(group) or ():
            if isinstance(row, dict) and isinstance(row.get("path"), str):
                rel = row["path"]
                items.append((rel, _stat_package_tree(pkg_root / rel, root=pkg_root)))
    items.sort(key=lambda x: x[0])
    return ids.sha256_of_obj([root_sig, items])


def compute_invalidation_key(
    harness_root: Path | None = None,
    config_dir: Path | None = None,
    install_root: Path | None = None,
) -> str:
    """Compute a deterministic content digest over all release inputs that determine catalog projections."""
    del install_root
    root = harness_root or config.HARNESS_ROOT
    cfg = config_dir or config.CONFIG_DIR

    wp = _read_wp_doc(cfg)
    config_digests: dict[str, str | None] = {"workflow_packages.json": _wp_release_sha256(wp)}
    for name in _CONFIG_KEY_FILES:
        config_digests[name] = _file_sha256(cfg / name)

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

    legacy_slots_sha = _file_sha256(root / "adapters" / "scientific" / "legacy_slot_contracts.py")

    basis = {
        "schema": SCHEMA_VERSION,
        "projection_version": PROJECTION_VERSION,
        "configs": config_digests,
        "shipped": shipped_files,
        "legacy_slot_contracts_sha256": legacy_slots_sha,
    }
    return ids.sha256_of_obj(basis)


def load_valid(
    harness_root: Path | None = None,
    config_dir: Path | None = None,
    *,
    install_root: Path | None = None,
    expected_key: str | None = None,
    include_archived: bool = True,
    scope_packages: Iterable[str] | None = None,
) -> dict[str, Any] | None:
    """Return the verified pure-data index dict only when pinned, intact, and matching on-disk packages."""
    root = harness_root or config.HARNESS_ROOT
    cfg = config_dir or config.CONFIG_DIR
    pkg_root = install_root or (root / "plugins" / "installed")
    path = index_path(cfg)
    try:
        ist = os.lstat(path)
        if stat.S_ISLNK(ist.st_mode) or not stat.S_ISREG(ist.st_mode):
            return None
    except OSError:
        return None
    wp = _read_wp_doc(cfg)
    if wp is None:
        return None
    pin_rec = wp.get(RELEASE_PIN_KEY)
    if (
        not isinstance(pin_rec, dict)
        or pin_rec.get("schema") != SCHEMA_VERSION
        or pin_rec.get("projection_version") != PROJECTION_VERSION
        or not isinstance(pin_rec.get("sha256"), str)
        or not _HEX64.fullmatch(pin_rec["sha256"])
        or not isinstance(pin_rec.get("invalidation_key"), str)
        or not _HEX64.fullmatch(pin_rec["invalidation_key"])
    ):
        return None

    want_key = expected_key or compute_invalidation_key(root, cfg, install_root=pkg_root)
    if pin_rec["invalidation_key"] != want_key:
        return None

    try:
        raw_bytes = path.read_bytes()
    except OSError:
        return None
    actual_idx_sha = hashlib.sha256(raw_bytes).hexdigest()
    if actual_idx_sha != pin_rec["sha256"]:
        return None

    if not _packages_integrity_ok(
        pkg_root, wp, include_archived=include_archived, scope_packages=scope_packages,
    ):
        return None

    doc_key = (os.path.abspath(root), os.path.abspath(cfg))
    with _CACHE_LOCK:
        cached = _LOADED_INDEX_DOCS.get(doc_key)
    if cached is not None and cached[0] == actual_idx_sha and cached[1] == want_key:
        return cached[2]

    try:
        doc = json.loads(raw_bytes)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    if (
        doc.get("schema") != SCHEMA_VERSION
        or doc.get("projection_version") != PROJECTION_VERSION
        or doc.get("invalidation_key") != want_key
    ):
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
    with _CACHE_LOCK:
        _LOADED_INDEX_DOCS[doc_key] = (actual_idx_sha, want_key, doc)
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

    # Reuse the exact real loader for active-catalog visibility (matching loader.py:191-199
    # optional-dependency visibility without parallel closure rules; already-verified Pins reuse
    # loader._registered in memory with zero re-imports).
    active_keys = set(active_catalog.keys())
    all_loaded_plugins = list(registry.plugins.values())
    active_registry = loader.bootstrap(
        install_root=pkg_root, catalog_path=wp_path, selected=active_catalog.keys(),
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

    # Grantable active research module declarations + their exact active loader closures.
    # Strictly iterates active_keys roots so archived dependencies can never become grantable modules.
    research_modules: list[dict[str, Any]] = []
    for pkg in sorted(active_registry.plugins.values(), key=lambda p: (p.pin.id, p.pin.version, p.pin.digest)):
        if (pkg.pin.id, pkg.pin.version) not in active_keys or not pkg.contributions.research_modules:
            continue
        mod_loaded = loader.bootstrap(install_root=pkg_root, catalog_path=wp_path, selected=[pkg.pin])
        if mod_loaded.failures:
            continue
        closure_docs = [
            goal._document(p)
            for p in sorted(mod_loaded.plugins, key=lambda x: (x.id, x.version, x.digest))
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

    # Provider capability map + exact manifest dependencies (with optional flag) for zero-import goal._discover.
    providers: list[dict[str, Any]] = []
    for pkg in sorted(all_loaded_plugins, key=lambda p: (p.pin.id, p.pin.version, p.pin.digest)):
        rel_path = f"{pkg.pin.id}/{pkg.pin.version}"
        cap_refs = dict(sorted(goal._methods(pkg).items()))
        deps = [
            {"id": dep.id, "version": dep.version, "optional": bool(dep.optional)}
            for dep in sorted(pkg.manifest.dependencies, key=lambda item: (item.id, item.version))
        ]
        providers.append({
            "pin": goal._document(pkg.pin),
            "active": rel_path in active_paths,
            "archived": rel_path in archived_paths,
            "has_workflows": bool(pkg.contributions.workflows),
            "goal_methods": sorted(pkg.contributions.goal_methods),
            "capability_refs": cap_refs,
            "dependencies": deps,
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


def _atomic_write_bytes(target: Path, payload: bytes, *, mode: int | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="wb", dir=target.parent, delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
            if mode is not None:
                os.chmod(tmp_path, mode)
            elif target.is_file():
                os.chmod(tmp_path, target.stat().st_mode & 0o777)
            else:
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
        finally:
            tmp_path.unlink(missing_ok=True)


def write_index(
    doc: dict[str, Any],
    config_dir: Path | None = None,
) -> Path:
    """Atomically write the regenerable pure-data index and bind its SHA-256 in workflow_packages.json."""
    cfg = config_dir or config.CONFIG_DIR
    target = index_path(cfg)
    raw = (json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    idx_sha = hashlib.sha256(raw).hexdigest()
    _atomic_write_bytes(target, raw, mode=0o600)

    wp_path = cfg / "workflow_packages.json"
    if wp_path.is_file():
        wp = json.loads(wp_path.read_text(encoding="utf-8"))
        if isinstance(wp, dict):
            wp[RELEASE_PIN_KEY] = {
                "schema": SCHEMA_VERSION,
                "projection_version": PROJECTION_VERSION,
                "invalidation_key": doc["invalidation_key"],
                "sha256": idx_sha,
            }
            wp_bytes = (json.dumps(wp, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            _atomic_write_bytes(wp_path, wp_bytes)
    clear_caches()
    return target
