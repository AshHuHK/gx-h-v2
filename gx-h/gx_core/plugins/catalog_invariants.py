"""Pure, side-effect-free structural invariants for GX release catalogs and verified plugin packages.

Shared between operator verification (`gx-p0 plugin verify`), release checks, and automated tests.
Validates raw signed package originals and config files directly — never projections.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import json
from pathlib import Path
import re
from typing import Any

from .. import config
from ..capabilities import contract as cap_contract
from ..p0 import capability_views, catalog_taxonomy
from . import loader, static_catalog_index
from .catalog import Catalog, Pin

PLUGIN_TAXONOMY_SCHEMA = "gx.plugin_catalog_taxonomy/1"
VALID_MANIFEST_KINDS = frozenset({"bundle", "workflow", "knowledge", "evaluator", "tool_provider"})
BUILTIN_COLLECTIONS = frozenset({"public_sources", "public_databases", "cpu_analysis", "archived_structure"})
LEGACY_ROUTING_SPLIT_KEYS = frozenset({"verified_default_version", "verified_fallback_versions"})


class _IndexedRef(str):
    def __new__(cls, val: str, idx: int):
        obj = super().__new__(cls, val)
        obj.input_index = idx
        return obj


def _active_bind_order_problems(loaded_pkg: Any, archived_methods: set[str]) -> list[str]:
    """Release-time check catching active non-archived bind hooks whose slot order disagrees with the manifest contract."""
    problems: list[str] = []
    manifests = {}
    for ref in loaded_pkg.contributions.capabilities:
        if isinstance(ref, str) and ref.endswith(".json"):
            man = (json.loads(loaded_pkg.read_file(ref)) or {}).get("manifest")
            if isinstance(man, Mapping) and "capability_id" in man and "version" in man:
                manifests[f"{man['capability_id']}@{man['version']}"] = man
    prov = f"{loaded_pkg.pin.id}@{loaded_pkg.pin.version}"
    for cap_ver, gm in sorted((loaded_pkg.contributions.goal_methods or {}).items()):
        man = None if (cap_ver in archived_methods or getattr(gm, "bind", None) is None) else manifests.get(cap_ver)
        if not man:
            continue
        slots = [s.role for s in cap_contract.compile_contract(man, capability_version=cap_ver).fixed_slots if not s.authorized_lookup]
        if len(slots) < 2:
            continue
        dummy = [_IndexedRef(f"gxa_probe_{i}_{r}", i) for i, r in enumerate(slots)]
        probe_idx = {str(ref): i for i, ref in enumerate(dummy)}
        selected: dict[str, Any] = {}
        probe = type("_P", (), {"inputs": dummy, "selected_slots": selected, "bind_slots": lambda self, p: selected.update({r: dummy[i] for r, i in p.items()}) or dict(selected)})()
        bound: Mapping[str, Any] | None = None
        try:
            res = gm.bind(probe, cap_ver, dummy, {})
            cand = res[0] if isinstance(res, tuple) else res
            bound = cand if isinstance(cand, Mapping) else None
        except Exception:
            bound = None
        seen_bad: set[tuple[str, int]] = set()
        for mapping in (selected, bound or {}):
            for role, val in mapping.items():
                if role not in slots:
                    continue
                idx = getattr(val, "input_index", None)
                if idx is None and isinstance(val, str):
                    idx = probe_idx.get(val)
                if idx is not None and idx != slots.index(role) and (role, idx) not in seen_bad:
                    seen_bad.add((role, idx))
                    problems.append(f"{prov} ({cap_ver}): bind() slot order mismatch for role {role!r} (manifest {slots.index(role)}, bind {idx})")
    return problems


def _declared_capability_refs(loaded_pkg: Any) -> set[str]:
    """Return exact `capability_id@version` refs declared directly by `loaded_pkg`."""
    caps: set[str] = set()
    for ref in loaded_pkg.contributions.capabilities:
        if "@" in ref and "/" not in ref:
            caps.add(ref)
        else:
            doc = json.loads(loaded_pkg.read_file(ref))
            manifest = doc["manifest"]
            caps.add(f"{manifest['capability_id']}@{manifest['version']}")
    return caps


def package_taxonomy_warnings(loaded_pkg: Any) -> list[str]:
    """Non-blocking observations for raw `catalog_taxonomy.json` key drift against declared methods."""
    warnings: list[str] = []
    try:
        raw_bytes = loaded_pkg.read_file("catalog_taxonomy.json")
    except (KeyError, AttributeError, OSError):
        return warnings
    try:
        doc = json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return warnings
    methods = doc.get("methods")
    if not isinstance(methods, dict):
        return warnings
    declared = _declared_capability_refs(loaded_pkg)
    label = f"{loaded_pkg.pin.id}@{loaded_pkg.pin.version}"
    for cap_ref in sorted(set(methods) - declared):
        warnings.append(
            f"{label}: catalog_taxonomy.json references undeclared capability {cap_ref!r} "
            f"(declared={sorted(declared)})"
        )
    return warnings


def package_taxonomy_problems(loaded_pkg: Any, *, strict_method_keys: bool = False) -> list[str]:
    """Validate raw `catalog_taxonomy.json` and per-kind manifest invariants on one verified package."""
    problems: list[str] = []
    label = f"{loaded_pkg.pin.id}@{loaded_pkg.pin.version}"
    kind = getattr(loaded_pkg.manifest, "kind", None)
    contribs = loaded_pkg.contributions

    # 1. Per-kind structural contract
    if kind not in VALID_MANIFEST_KINDS:
        problems.append(f"{label}: unsupported manifest kind {kind!r}")
    elif kind == "knowledge":
        skill = getattr(loaded_pkg, "knowledge_skill", None)
        if not isinstance(skill, Mapping) or not skill.get("reference") or not skill.get("title") or not skill.get("instructions"):
            problems.append(f"{label}: kind='knowledge' must provide valid knowledge_skill metadata and instructions")
        if contribs.capabilities or contribs.workflows or contribs.tools or contribs.research_modules or contribs.verifiers:
            problems.append(f"{label}: kind='knowledge' must not declare executable capabilities/workflows/tools/modules/verifiers")
    elif kind == "evaluator":
        if not (contribs.verifiers or contribs.capabilities or contribs.tools or loaded_pkg.manifest.extensions):
            problems.append(f"{label}: kind='evaluator' must declare at least one verifier, extension, capability, or tool")
    elif kind == "workflow":
        if not (contribs.workflows or contribs.research_modules):
            problems.append(f"{label}: kind='workflow' must declare at least one workflow or research_module")
    elif kind == "tool_provider":
        if not (contribs.tools or contribs.goal_tools or contribs.capabilities):
            problems.append(f"{label}: kind='tool_provider' must declare at least one tool or capability")

    # 2. Per-contribution sanity checks (research_modules / verifiers)
    for mod_ref, mod_spec in (contribs.research_modules or {}).items():
        if not isinstance(mod_spec, Mapping) or not mod_spec.get("module_id") or not mod_spec.get("version"):
            problems.append(f"{label}: research_module {mod_ref!r} missing required module_id/version")
    for ver_id, ver_spec in (contribs.verifiers or {}).items():
        if not (
            getattr(ver_spec, "verifier_id", None)
            and getattr(ver_spec, "operator_version", None)
            and callable(getattr(ver_spec, "evaluate", None))
        ):
            problems.append(f"{label}: verifier {ver_id!r} missing required verifier_id/operator_version/evaluate")

    # 3. Raw `catalog_taxonomy.json` validation (reads raw package file directly, never projections)
    try:
        raw_bytes = loaded_pkg.read_file("catalog_taxonomy.json")
    except (KeyError, AttributeError, OSError):
        raw_bytes = None
    if raw_bytes is not None:
        try:
            doc = json.loads(raw_bytes.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            problems.append(f"{label}: catalog_taxonomy.json invalid JSON: {exc}")
            return problems
        if not isinstance(doc, dict):
            problems.append(f"{label}: catalog_taxonomy.json must be a JSON object")
            return problems
        if doc.get("schema") != PLUGIN_TAXONOMY_SCHEMA:
            problems.append(
                f"{label}: catalog_taxonomy.json schema must be {PLUGIN_TAXONOMY_SCHEMA!r}, got {doc.get('schema')!r}"
            )
        methods = doc.get("methods")
        if not isinstance(methods, dict):
            problems.append(f"{label}: catalog_taxonomy.json 'methods' must be a JSON object")
            return problems
        for cap_ref, entry in sorted(methods.items()):
            if not isinstance(entry, dict):
                problems.append(f"{label}: catalog_taxonomy.json methods[{cap_ref!r}] must be an object")
                continue
            pc = entry.get("plugin_category")
            if pc is not None and catalog_taxonomy.normalize_plugin_category(pc) is None:
                problems.append(f"{label}: catalog_taxonomy.json methods[{cap_ref!r}] invalid plugin_category {pc!r}")
            views = entry.get("views")
            if views is not None:
                if not isinstance(views, list) or not all(isinstance(v, str) and v in catalog_taxonomy.QUICK_VIEWS for v in views):
                    problems.append(f"{label}: catalog_taxonomy.json methods[{cap_ref!r}] invalid views {views!r}")
            paths = entry.get("taxonomy_paths")
            if paths is not None:
                if not isinstance(paths, list):
                    problems.append(f"{label}: catalog_taxonomy.json methods[{cap_ref!r}] taxonomy_paths must be a list")
                else:
                    for idx, p in enumerate(paths):
                        if not isinstance(p, dict) or not (
                            isinstance(p.get("domain"), str) and p["domain"].strip()
                            and isinstance(p.get("activity"), str) and p["activity"].strip()
                            and isinstance(p.get("task"), str) and p["task"].strip()
                        ):
                            problems.append(
                                f"{label}: catalog_taxonomy.json methods[{cap_ref!r}].taxonomy_paths[{idx}] "
                                "requires non-empty domain, activity, and task"
                            )
            for tag_key in ("object_tags", "capability_tags"):
                tags = entry.get(tag_key)
                if tags is not None and (
                    not isinstance(tags, list) or not all(isinstance(t, str) and t.strip() for t in tags)
                ):
                    problems.append(f"{label}: catalog_taxonomy.json methods[{cap_ref!r}].{tag_key} must be list[str]")
        if strict_method_keys:
            problems.extend(package_taxonomy_warnings(loaded_pkg))
    from ..capabilities import contract as capability_contract
    for ref in loaded_pkg.contributions.capabilities:
        if "@" in ref and "/" not in ref:
            continue
        try:
            doc = json.loads(loaded_pkg.read_file(ref).decode("utf-8"))
            m = doc.get("manifest") if isinstance(doc, Mapping) else None
            if isinstance(m, Mapping):
                cap = f"{m['capability_id']}@{m['version']}"
                gm = loaded_pkg.contributions.goal_methods.get(cap)
                if gm and gm.project is not None and capability_contract.manifest_summary_projection(m) is not None:
                    problems.append(
                        f"{label}: {cap} cannot declare both goal_methods.project() and manifest summary_projection"
                    )
        except Exception:
            pass
    return problems


def _declares_strict_taxonomy(loaded_pkg: Any) -> bool:
    """Return True iff `loaded_pkg` ships a `catalog_taxonomy.json` declaring `plugin_category`."""
    try:
        raw = json.loads(loaded_pkg.read_file("catalog_taxonomy.json").decode("utf-8"))
        methods = raw.get("methods")
        return isinstance(methods, Mapping) and any(
            isinstance(v, Mapping) and "plugin_category" in v for v in methods.values()
        )
    except Exception:
        return False


def release_catalog_report(
    *,
    config_dir: Path | None = None,
    install_root: Path | None = None,
    check_new_knowledge_pins: Iterable[str] | None = None,
    strict_taxonomy_packages: Iterable[str] | None = None,
    expected_default_methods: Iterable[str] | None = None,
    return_registry: bool = False,
) -> dict[str, Any]:
    """Run all release-level catalog, routing, site-policy, and taxonomy invariants.

    When `strict_taxonomy_packages` is omitted (`None`), strict taxonomy method-key validation is
    derived automatically from the catalog for every active package explicitly declaring
    `gx.method_contract/1` (older pre-contract packages emit non-blocking advisories).
    When `check_new_knowledge_pins` is omitted (`None`), bare-name governance is derived
    automatically for every active knowledge skill in a multi-version routed family in
    `version_routing.json` (other active skills emit non-blocking advisories).
    Never mutates disk or runtime state.
    """
    cfg = config_dir or config.CONFIG_DIR
    root = install_root or (config.HARNESS_ROOT / "plugins" / "installed")
    problems: list[str] = []
    advisories: list[str] = []

    wp_path = cfg / "workflow_packages.json"
    vr_path = cfg / "version_routing.json"
    ssa_path = cfg / "science_site_access.json"

    try:
        wp = json.loads(wp_path.read_text(encoding="utf-8"))
        vr = json.loads(vr_path.read_text(encoding="utf-8"))
        ssa = json.loads(ssa_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "problems": [f"failed to load release configs: {exc}"],
            "advisories": [],
            "checked": {},
        }

    # --- 1. Raw pre-filter workflow_packages.json registration integrity ---
    active_rows = wp.get("plugins") or []
    archived_rows = wp.get("archived_plugins") or []
    archived_methods = wp.get("archived_methods") or {}

    active_paths: list[str] = [r["path"] for r in active_rows if isinstance(r, dict) and isinstance(r.get("path"), str)]
    archived_paths: list[str] = [r["path"] for r in archived_rows if isinstance(r, dict) and isinstance(r.get("path"), str)]

    if len(active_paths) != len(set(active_paths)):
        problems.append("workflow_packages.json: duplicate path in plugins")
    if len(archived_paths) != len(set(archived_paths)):
        problems.append("workflow_packages.json: duplicate path in archived_plugins")
    overlap = sorted(set(active_paths) & set(archived_paths))
    if overlap:
        problems.append(f"workflow_packages.json: paths present in both plugins and archived_plugins: {overlap}")

    all_registered_paths = set(active_paths) | set(archived_paths)
    active_provs = {p.replace("/", "@", 1) for p in active_paths}

    for path_key, refs in sorted(archived_methods.items()):
        if path_key not in all_registered_paths:
            problems.append(f"workflow_packages.json: archived_methods key {path_key!r} is not a registered package")
        if not isinstance(refs, list) or not all(isinstance(r, str) and "@" in r for r in refs):
            problems.append(f"workflow_packages.json: archived_methods[{path_key!r}] must be list of cap@ver strings")

    # Verify all active + archived pins directly from signed package bytes
    all_pins = [
        Pin(*r["path"].split("/", 1), r["sha256"])
        for r in [*active_rows, *archived_rows]
        if isinstance(r, dict) and "/" in str(r.get("path", "")) and r.get("sha256")
    ]
    reg_all = loader.bootstrap(install_root=root, catalog_path=wp_path, selected=all_pins)
    for ident, reason in sorted(reg_all.failures.items()):
        problems.append(f"package load/digest failure {ident[0]}@{ident[1]}: {reason}")

    prov_caps: dict[str, set[str]] = {}
    active_caps: set[str] = set()
    active_skills: set[str] = set()
    all_caps: set[str] = set()
    all_skills: set[str] = set()
    active_skill_docs: dict[str, dict[str, Any]] = {}
    explicit_strict_pkgs = set(strict_taxonomy_packages) if strict_taxonomy_packages is not None else None
    checked_strict_pkgs: list[str] = []

    for ident in reg_all.order:
        loaded = reg_all.get(*ident)
        prov = f"{ident[0]}@{ident[1]}"
        rel_path = f"{ident[0]}/{ident[1]}"
        caps = _declared_capability_refs(loaded)
        prov_caps[prov] = caps
        all_caps |= caps
        if loaded.knowledge_skill:
            ref = loaded.knowledge_skill["reference"]
            all_skills.add(ref)
        if prov in active_provs:
            arch_set = set(archived_methods.get(rel_path, ()))
            active_pkg_caps = caps - arch_set
            active_caps |= active_pkg_caps
            if loaded.knowledge_skill:
                ref = loaded.knowledge_skill["reference"]
                active_skills.add(ref)
                active_skill_docs[ref] = loaded.knowledge_skill
            is_strict = (
                (prov in explicit_strict_pkgs or rel_path in explicit_strict_pkgs)
                if explicit_strict_pkgs is not None
                else _declares_strict_taxonomy(loaded)
            )
            if is_strict:
                checked_strict_pkgs.append(rel_path)
            # Validate raw taxonomy + kind + active bind-slot order invariants for every active package
            problems.extend(package_taxonomy_problems(loaded, strict_method_keys=is_strict))
            problems.extend(_active_bind_order_problems(loaded, arch_set))
            if not is_strict:
                advisories.extend(package_taxonomy_warnings(loaded))

    # Raw pre-filter collection checks (providers must be active, methods declared & not archived, unique per collection)
    raw_collections = wp.get("research_method_collections") or {}
    if not isinstance(raw_collections, dict):
        problems.append("workflow_packages.json: research_method_collections must be a JSON object")
        raw_collections = {}
    for col_name, providers in sorted(raw_collections.items()):
        if not isinstance(providers, dict):
            problems.append(f"workflow_packages.json: collection {col_name!r} must be a JSON object")
            continue
        seen_methods: dict[str, str] = {}
        for prov, methods in sorted(providers.items()):
            if prov not in active_provs:
                problems.append(f"collection {col_name!r}: provider {prov!r} is not in active plugins")
                continue
            rel_path = prov.replace("@", "/", 1)
            arch_set = set(archived_methods.get(rel_path, ()))
            if not isinstance(methods, list):
                problems.append(f"collection {col_name!r}: provider {prov!r} methods must be a list")
                continue
            for m in methods:
                if m in arch_set:
                    problems.append(f"collection {col_name!r}: provider {prov!r} lists archived_method {m!r}")
                if m not in prov_caps.get(prov, set()):
                    problems.append(f"collection {col_name!r}: provider {prov!r} does not declare {m!r}")
                if m in seen_methods and seen_methods[m] != prov:
                    problems.append(
                        f"collection {col_name!r}: duplicate provider for {m!r}: {seen_methods[m]!r} vs {prov!r}"
                    )
                seen_methods[m] = prov

    # --- 2. version_routing.json single-chain & contribution-kind-aware active/recoverable checks ---
    families = vr.get("families") if isinstance(vr, dict) else None
    if not isinstance(families, dict):
        problems.append("version_routing.json: missing or non-object 'families'")
        families = {}
    for fam, spec in sorted(families.items()):
        if not isinstance(spec, dict):
            problems.append(f"version_routing.json[{fam!r}]: spec must be a JSON object")
            continue
        legacy_found = sorted(set(spec) & LEGACY_ROUTING_SPLIT_KEYS)
        if legacy_found:
            problems.append(
                f"version_routing.json[{fam!r}]: forbids legacy split keys {legacy_found}; use verified_versions"
            )
        chain = spec.get("verified_versions")
        if chain is not None:
            if not isinstance(chain, list) or not chain or not all(isinstance(v, str) and "@" in v for v in chain):
                problems.append(f"version_routing.json[{fam!r}]: verified_versions must be a non-empty list of cap@ver")
                continue
            if len(chain) != len(set(chain)):
                problems.append(f"version_routing.json[{fam!r}]: verified_versions contains duplicate versions")
            for v in chain:
                if v.rpartition("@")[0] != fam:
                    problems.append(f"version_routing.json[{fam!r}]: verified_versions entry {v!r} mismatches family")
            head = chain[0]
            head_kind = "method" if head in active_caps else ("skill" if head in active_skills else None)
            if head_kind is None:
                problems.append(f"version_routing.json[{fam!r}]: chain head {head!r} is not active")
            for tail in chain[1:]:
                if head_kind == "method" and tail not in all_caps:
                    problems.append(f"version_routing.json[{fam!r}]: fallback {tail!r} is not a recoverable method")
                elif head_kind == "skill" and tail not in all_skills:
                    problems.append(f"version_routing.json[{fam!r}]: fallback {tail!r} is not a recoverable knowledge skill")
                elif head_kind is None and tail not in all_caps and tail not in all_skills:
                    problems.append(f"version_routing.json[{fam!r}]: fallback {tail!r} is not recoverable")
        flag_off = spec.get("default_when_flag_off")
        if isinstance(flag_off, str):
            if not chain or flag_off not in chain:
                problems.append(
                    f"version_routing.json[{fam!r}]: string default_when_flag_off {flag_off!r} must be in verified_versions"
                )
        elif flag_off is not None and not isinstance(flag_off, bool):
            problems.append(f"version_routing.json[{fam!r}]: default_when_flag_off must be bool or version string")
        cand = spec.get("candidate_newer_version")
        if cand is not None:
            if not isinstance(cand, str) or cand.rpartition("@")[0] != fam:
                problems.append(f"version_routing.json[{fam!r}]: invalid candidate_newer_version {cand!r}")
            else:
                head_kind = (
                    ("method" if chain[0] in active_caps else ("skill" if chain[0] in active_skills else None))
                    if chain else None
                )
                if head_kind == "method" and cand not in active_caps:
                    problems.append(f"version_routing.json[{fam!r}]: candidate_newer_version {cand!r} is not an active method")
                elif head_kind == "skill" and cand not in active_skills:
                    problems.append(f"version_routing.json[{fam!r}]: candidate_newer_version {cand!r} is not an active knowledge skill")
                elif head_kind is None and cand not in active_caps and cand not in active_skills:
                    problems.append(f"version_routing.json[{fam!r}]: candidate_newer_version {cand!r} is not an active capability or skill")
        quarantined = spec.get("quarantined_versions") or []
        if not isinstance(quarantined, list):
            problems.append(f"version_routing.json[{fam!r}]: quarantined_versions must be a list")
        else:
            q_set = set(quarantined)
            if chain and (q_set & set(chain)):
                problems.append(
                    f"version_routing.json[{fam!r}]: quarantined_versions overlaps verified_versions: {sorted(q_set & set(chain))}"
                )

    # --- 3. science_site_access.json gx.site_access/2 shape lock & release template coverage ---
    if not isinstance(ssa, dict) or ssa.get("schema") != capability_views.SITE_ACCESS_V2_SCHEMA:
        problems.append(
            f"science_site_access.json: release template must use schema {capability_views.SITE_ACCESS_V2_SCHEMA!r}"
        )
    else:
        try:
            cat = Catalog(root, wp_path)
            default_names, effective_cols, deny_map = capability_views.resolve_site_collections(
                site=ssa, release_collections=raw_collections, catalog=cat,
            )
        except Exception as exc:
            problems.append(f"science_site_access.json: invalid gx.site_access/2 policy: {exc}")
        else:
            known_cols = BUILTIN_COLLECTIONS | set(raw_collections) | set((ssa.get("extra_grants") or {}).keys())
            if "default_collections" in ssa:
                raw_defs = ssa["default_collections"]
                if len(raw_defs) != len(set(raw_defs)):
                    problems.append("science_site_access.json: default_collections contains duplicate names")
                unknown_defs = sorted(set(raw_defs) - known_cols)
                if unknown_defs:
                    problems.append(f"science_site_access.json: default_collections lists unknown collections: {unknown_defs}")
                covered = set(raw_defs) | {c for c, items in deny_map.items() if "*" in items}
                uncovered = sorted(set(raw_collections) - covered)
                if uncovered:
                    problems.append(
                        f"science_site_access.json: shipped collections neither in default_collections nor denied with '*': {uncovered}"
                    )
            unknown_deny = sorted(set(deny_map) - known_cols)
            if unknown_deny:
                problems.append(f"science_site_access.json: deny references unknown collections: {unknown_deny}")
            # Reverse default-site visibility report using the exact same capability_views parser
            # (never auto-opens installed packages; only fails when an explicit expected_default_methods promise is violated).
            in_any_release_col: set[str] = {
                m
                for provs in raw_collections.values()
                if isinstance(provs, dict)
                for ms in provs.values()
                if isinstance(ms, list)
                for m in ms
            }
            default_selectable: set[str] = {
                m
                for col in default_names
                for provs in (effective_cols.get(col) or {}).values()
                if isinstance(provs, list)
                for m in provs
            }
            site_restricted = sorted((active_caps & in_any_release_col) - default_selectable)
            explicit_only = sorted(active_caps - in_any_release_col)
            # Automatically enforce release-membership for explicit version_routing.json heads only:
            # - Never blocks new explicit-only capability families not declared in version_routing.json.
            # - Never turns a legitimate operator science_site_access.json deny policy into a publish veto
            #   unless the caller explicitly promised default-site visibility via expected_default_methods.
            routed_method_heads = {
                spec["verified_versions"][0]
                for spec in families.values()
                if isinstance(spec, dict)
                and isinstance(spec.get("verified_versions"), list)
                and spec["verified_versions"]
                and spec["verified_versions"][0] in active_caps
            }
            default_site_visibility = {
                "default_selectable_count": len(active_caps & default_selectable),
                "auto_enforced_routed_heads_count": len(routed_method_heads),
                "site_restricted": site_restricted,
                "explicit_only_not_in_release_collection": explicit_only,
            }
            explicit_promises = set(expected_default_methods) if expected_default_methods is not None else set()
            for ref in sorted(routed_method_heads - explicit_promises):
                if ref not in in_any_release_col:
                    problems.append(
                        f"routed method head {ref!r} is missing from workflow_packages.json#research_method_collections (explicit_only)"
                    )
            for ref in sorted(explicit_promises):
                if ref not in active_caps:
                    problems.append(f"expected default method {ref!r} is not an active capability")
                elif ref not in in_any_release_col:
                    problems.append(
                        f"expected default method {ref!r} is missing from workflow_packages.json#research_method_collections (explicit_only)"
                    )
                elif ref not in default_selectable:
                    problems.append(
                        f"expected default method {ref!r} is restricted by science_site_access.json default site policy (site_restricted)"
                    )

    # --- 4. Knowledge cards: forbid governed `@<digits>` execution pins ---
    governed_method_families = sorted(
        fam for fam, spec in families.items()
        if isinstance(spec, dict) and spec.get("verified_versions")
        and spec["verified_versions"][0] not in all_skills
    )
    if check_new_knowledge_pins is None:
        routed_multi_skills = {
            spec["verified_versions"][0]
            for spec in families.values()
            if isinstance(spec, dict)
            and isinstance(spec.get("verified_versions"), list)
            and len(spec["verified_versions"]) >= 2
            and spec["verified_versions"][0] in active_skill_docs
        }
        enforced_skills = sorted(routed_multi_skills)
        advisory_skills = sorted(set(active_skill_docs) - routed_multi_skills)
    else:
        enforced_skills = list(check_new_knowledge_pins)
        advisory_skills = []

    if governed_method_families and (enforced_skills or advisory_skills):
        pat = re.compile(
            r"(?<![A-Za-z0-9_.-])("
            + "|".join(re.escape(f) for f in governed_method_families)
            + r")@([0-9]+)(?![A-Za-z0-9_.-])"
        )
        for skill_ref in enforced_skills:
            skill_doc = active_skill_docs.get(skill_ref)
            if skill_doc is None:
                problems.append(f"knowledge pin check: active knowledge skill {skill_ref!r} not found")
                continue
            instr = str(skill_doc.get("instructions") or "")
            hits = sorted({f"{m.group(1)}@{m.group(2)}" for m in pat.finditer(instr)})
            if hits:
                problems.append(
                    f"knowledge skill {skill_ref!r}: instructions must use bare capability names, "
                    f"found governed version pins {hits}"
                )
        for skill_ref in advisory_skills:
            skill_doc = active_skill_docs.get(skill_ref)
            if skill_doc is None:
                continue
            instr = str(skill_doc.get("instructions") or "")
            hits = sorted({f"{m.group(1)}@{m.group(2)}" for m in pat.finditer(instr)})
            if hits:
                advisories.append(
                    f"knowledge skill {skill_ref!r} (pre-5C single-version): contains governed version pins {hits}"
                )

    # --- 5. Static catalog index verification (read-only; verifies key & content when present) ---
    idx_file = static_catalog_index.index_path(cfg)
    harness_root = root.parent.parent if (root.name == "installed" and root.parent.name == "plugins") else config.HARNESS_ROOT
    static_index_status = "absent"
    if idx_file.is_file():
        expected_key = static_catalog_index.compute_invalidation_key(harness_root, cfg, install_root=root)
        loaded_idx = static_catalog_index.load_valid(
            harness_root, cfg, install_root=root, expected_key=expected_key, include_archived=True,
        )
        if loaded_idx is None:
            static_index_status = "stale_or_invalid"
            problems.append(
                f"{static_catalog_index.INDEX_FILENAME}: stale or invalid against current release inputs "
                "(regenerate via `gx-p0 plugin verify-catalog --write-index`)"
            )
        else:
            fresh_idx = static_catalog_index.build_index(
                harness_root, cfg, install_root=root, registry=reg_all,
            )
            if loaded_idx != fresh_idx:
                static_index_status = "content_drift"
                problems.append(
                    f"{static_catalog_index.INDEX_FILENAME}: content differs from verified release packages "
                    "(regenerate via `gx-p0 plugin verify-catalog --write-index`)"
                )
            else:
                static_index_status = "valid"

    # --- 5b. Non-blocking GPU switch scope visibility check against site limits.json ---
    gpu_scope_unlisted: list[str] = []
    limits_path = cfg / "limits.json"
    if limits_path.is_file():
        try:
            from ..jobs import limits as job_limits
            limits_doc = json.loads(limits_path.read_text(encoding="utf-8"))
            for ident in reg_all.order:
                prov = f"{ident[0]}@{ident[1]}"
                if prov not in active_provs:
                    continue
                loaded = reg_all.get(*ident)
                arch_set = set(archived_methods.get(f"{ident[0]}/{ident[1]}", ()))
                for ref in loaded.contributions.capabilities:
                    if "@" in ref and "/" not in ref:
                        continue
                    try:
                        doc = json.loads(loaded.read_file(ref).decode("utf-8"))
                    except (OSError, ValueError, UnicodeDecodeError):
                        continue
                    m = doc.get("manifest") if isinstance(doc, Mapping) else None
                    if not isinstance(m, Mapping):
                        continue
                    cap_ref = f"{m.get('capability_id')}@{m.get('version')}"
                    if cap_ref in arch_set:
                        continue
                    gpu = (m.get("resources") or {}).get("gpu")
                    if isinstance(gpu, Mapping) and gpu.get("scope"):
                        if job_limits.switch_finding(limits_doc, "gpu_jobs", gpu["scope"]) is not None:
                            gpu_scope_unlisted.append(f"{cap_ref}:{gpu['scope']}")
                            advisories.append(
                                f"active GPU method {cap_ref!r} declares gpu.scope={gpu['scope']!r} not enabled in limits.json#switches.gpu_jobs"
                            )
        except (OSError, ValueError):
            pass

    report: dict[str, Any] = {
        "ok": not problems,
        "problems": problems,
        "advisories": advisories,
        "checked": {
            "active_packages": len(active_paths),
            "archived_packages": len(archived_paths),
            "active_skills": len(active_skill_docs),
            "strict_taxonomy_packages": sorted(checked_strict_pkgs),
            "checked_knowledge_skills": enforced_skills,
            "static_catalog_index": static_index_status,
            "gpu_scope_unlisted": sorted(gpu_scope_unlisted),
            **({"default_site_visibility": default_site_visibility} if "default_site_visibility" in locals() else {}),
        },
    }
    if return_registry:
        report["_registry"] = reg_all
    return report


def release_catalog_problems(
    *,
    config_dir: Path | None = None,
    install_root: Path | None = None,
    check_new_knowledge_pins: Iterable[str] | None = None,
    strict_taxonomy_packages: Iterable[str] | None = None,
) -> list[str]:
    """Check all release-level catalog, routing, site-policy, and taxonomy invariants.

    Returns an empty list when clean; otherwise returns human-readable problem descriptions.
    Never mutates disk or runtime state.
    """
    return release_catalog_report(
        config_dir=config_dir,
        install_root=install_root,
        check_new_knowledge_pins=check_new_knowledge_pins,
        strict_taxonomy_packages=strict_taxonomy_packages,
    )["problems"]
