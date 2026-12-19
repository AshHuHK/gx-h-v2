"""Bind exact installed capability providers to one Goal's explicit method grants."""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
import json

from .. import config, contracts
from ..capabilities import manifest, registry, shipped
from ..errors import SchemaInvalid, VersionImmutable
from ..governance import assets
from . import loader, static_catalog_index
from .catalog import Catalog, Pin
from .selection import _references


def _pin(data):
    return Pin(data["id"], data["version"], data["sha256"])


def _document(pin):
    return {"id": pin.id, "version": pin.version, "sha256": pin.digest}


def _compatibility():
    path = config.CONFIG_DIR / "goal_provider_compatibility.json"
    if not path.is_file():
        return {}
    return {_pin(row["from"]): _pin(row["to"]) for row in json.loads(path.read_text())["providers"]}


def _load(roots, closure=None):
    loaded = loader.bootstrap(selected=roots, frozen_closure=closure)
    if loaded.failures:
        raise VersionImmutable("Goal provider unavailable: " + "; ".join(loaded.failures.values()))
    return loaded


def _methods(plugin):
    return loader.capability_references(plugin, plugin.contributions)


def _select_matching_providers(
    requested, explicit, candidate_rows, *, catalog, saved, module_providers
):
    """Single canonical provider selection over normalized `(pin, cap_refs, has_workflows, goal_methods)` rows."""
    legacy = _compatibility()
    release = json.loads((config.CONFIG_DIR / "shipped.json").read_text())
    standalone = release.get("standalone_goal_methods", ())
    provided = {}
    used = set(module_providers)
    for cap in requested:
        matches = []
        archived_choice = False
        for pin, cap_refs, has_workflows, goal_methods in candidate_rows:
            ref = cap_refs.get(cap)
            if ref is None:
                continue
            if catalog.method_archived((pin.id, pin.version), cap) and saved.get(cap) != pin.digest:
                archived_choice = archived_choice or (pin.id, pin.version) in explicit
                continue
            # Static workflow packages may refer to a shipped method without providing its behavior.
            if not explicit and has_workflows and ref == cap and cap not in goal_methods:
                continue
            matches.append((pin, ref))
        if not explicit:
            matches = [(pin, ref) for pin, ref in matches if pin not in legacy or
                       all(cand_pin != legacy[pin] for cand_pin, _ in matches)]
        if len(matches) > 1:
            labels = [f"{p.id}@{p.version}" for p, _ in matches]
            raise SchemaInvalid(f"Multiple installed providers for {cap}: {', '.join(labels)}. Select an exact plugin")
        if matches:
            pin, _ = provided[cap] = matches[0]
            used.add((pin.id, pin.version))
        elif cap not in standalone and (cap in release["capabilities"] or archived_choice):
            raise SchemaInvalid(f"No installed Goal provider for {cap}; the method needs a registered provider")
    if set(explicit) - used:
        raise SchemaInvalid("Selected Goal plugin supplies none of the requested capabilities: "
                            + ", ".join("@".join(key) for key in sorted(set(explicit) - used)))
    return provided


def select_providers_from_index(
    requested,
    references,
    *,
    module_providers=(),
    required_providers=None,
    indexed=None,
):
    """Pure-data provider selection from the verified static catalog index (zero plugin imports).

    Returns `{cap: (Pin, ref)}` on index hit, or `None` when the static index is unavailable
    or an explicit reference requires live loader diagnostics.
    """
    if not isinstance(references, list):
        raise SchemaInvalid("plugins must be a list of exact provider id@version references")
    explicit = _references(references)
    if not requested:
        if set(explicit) - set(module_providers):
            raise SchemaInvalid("Selecting a Goal provider also requires a capability grant")
        return {}
    saved = required_providers or {}
    saved_digests = {digest for digest in saved.values() if digest}
    catalog = Catalog.current(saved_digests=saved_digests)
    need_archived = bool(saved_digests) or any(f"{k[0]}/{k[1]}" in catalog._archived_packages for k in explicit)
    doc = (
        indexed
        if indexed is not None
        else static_catalog_index.load_valid(config.HARNESS_ROOT, config.CONFIG_DIR, include_archived=need_archived)
    )
    if doc is None:
        return None
    roots = explicit or catalog.keys()
    visible_keys = set(catalog.keys())
    expected_keys = set(explicit)
    by_key = {(p["pin"]["id"], p["pin"]["version"]): p for p in doc["providers"]}
    failures = doc.get("failures") or {}
    if explicit and any(key not in by_key or key not in visible_keys or "@".join(key) in failures for key in explicit):
        return None
    candidate_pins = {}

    def _plan_root(root_key):
        batch = {}
        seen = set()

        def _visit(key):
            if key in seen:
                return True
            if key not in by_key or key not in visible_keys or "@".join(key) in failures:
                return False
            seen.add(key)
            entry = by_key[key]
            batch[_pin(entry["pin"])] = entry
            for dep in entry.get("dependencies") or ():
                dep_key = (dep["id"], dep["version"])
                # Exact same visibility rule as loader._Planner (loader.py:191-199).
                if not dep.get("optional") or dep_key in visible_keys or dep_key in expected_keys:
                    if not _visit(dep_key):
                        return False
            return True

        return batch if _visit(root_key) else None

    for key in roots:
        planned = _plan_root(key)
        if planned is None:
            if explicit:
                return None
            continue
        candidate_pins.update(planned)
    rows = [
        (pin, entry["capability_refs"], bool(entry["has_workflows"]), entry["goal_methods"])
        for pin, entry in candidate_pins.items()
    ]
    return _select_matching_providers(
        requested, explicit, rows, catalog=catalog, saved=saved, module_providers=module_providers,
    )


def _discover(requested, references, *, module_providers=(), required_providers=None):
    if not isinstance(references, list):
        raise SchemaInvalid("plugins must be a list of exact provider id@version references")
    explicit = _references(references)
    if not requested:
        if set(explicit) - set(module_providers):
            raise SchemaInvalid("Selecting a Goal provider also requires a capability grant")
        return {}
    saved = required_providers or {}
    saved_digests = {digest for digest in saved.values() if digest}
    selected_pins = select_providers_from_index(
        requested, references, module_providers=module_providers, required_providers=required_providers,
    )
    if selected_pins is not None:
        if not selected_pins:
            return {}
        winning_pins = sorted({pin for pin, _ in selected_pins.values()}, key=lambda p: (p.id, p.version))
        loaded = loader.bootstrap(selected=winning_pins, saved_digests=saved_digests)
        if loaded.failures:
            raise SchemaInvalid("Requested Goal provider unavailable: " + "; ".join(loaded.failures.values()))
        return {cap: (loaded.get(pin.id, pin.version, pin.digest), ref) for cap, (pin, ref) in selected_pins.items()}
    catalog = Catalog.current(saved_digests=saved_digests)
    roots = explicit or catalog.keys()
    available = loader.bootstrap(selected=roots, saved_digests=saved_digests)
    if explicit and available.failures:
        raise SchemaInvalid("Requested Goal provider unavailable: " + "; ".join(available.failures.values()))
    rows = [
        (pkg.pin, _methods(pkg), bool(pkg.contributions.workflows), pkg.contributions.goal_methods)
        for pkg in available.plugins.values()
    ]
    selected = _select_matching_providers(
        requested, explicit, rows, catalog=catalog, saved=saved, module_providers=module_providers,
    )
    return {cap: (available.plugins[pin], ref) for cap, (pin, ref) in selected.items()}


def for_start(ctx, requested, references, *, module_catalog=None, required_providers=None):
    """Attach approved bytes, then persist the composition with Run creation before Job admission."""
    owners = [_pin(m["plugin"]) for m in (module_catalog or {}).get("modules", [])]
    providers = _discover(requested, references, module_providers=[(p.id, p.version) for p in owners],
                          required_providers=required_providers)
    roots = {package.pin for package, _ in providers.values()}
    loaded = _load(roots) if roots else None
    pins = sorted(loaded.plugins, key=lambda p: (p.id, p.version)) if loaded else []
    catalog = []
    receipts = []
    for cap in requested:
        name, version = manifest.parse_capability_version(cap)
        package, ref = providers.get(cap, (None, cap))
        required = (required_providers or {}).get(cap)
        if required and (not package or package.pin.digest != required):
            raise VersionImmutable("Installed provider differs from the package frozen for this Goal")
        receipt = shipped.attach(ctx, ref, package=package)
        if package is None and cap not in shipped.MANIFESTS:
            owner = assets.get(ctx.conn, name, version, kind=registry.ASSET_KIND)["source"].get("installed_package")
            if owner and Catalog.current().method_archived((owner["id"], owner["version"]), cap):
                raise SchemaInvalid(f"No registered Goal provider for the installed asset {cap}")
        view = registry.candidate(ctx.conn, cap)
        method = view["manifest"]
        from ..capabilities import contract as capability_contract
        projected_outputs = capability_contract.project_manifest_outputs(method)
        output_types = capability_contract.manifest_output_object_types(method)
        in_types, grouped_ot = capability_contract.project_input_object_types(method)
        descriptor = {"method": method.get("method_card"), "inputs": manifest.ordered_input_roles(method),
                      "outputs": projected_outputs, "limitations": method.get("limitations")}
        if in_types:
            descriptor["input_object_types"] = in_types
        if grouped_ot is not None:
            descriptor["grouped_item_object_type"] = grouped_ot
        param_sig = capability_contract.project_parameter_specs(method)
        if param_sig is not None:
            descriptor["parameter_specs"] = param_sig
            if method.get("parameter_defaults"):
                descriptor["parameter_defaults"] = dict(method["parameter_defaults"])
        if method.get("applicable_domain"):
            descriptor["applicable_domain"] = method["applicable_domain"]
        if module_catalog:
            descriptor.update(manifest.cost_card(method["resources"]))
            descriptor["family"] = method["method_card"]["family"]
            descriptor["output_summary"] = capability_contract.project_output_summary(
                method["outputs"], output_object_types=output_types,
            )
        provider = {}
        if package:
            hooks = package.contributions.goal_methods.get(cap)
            if hooks and hooks.describe:
                extra = hooks.describe(cap) or {}
                descriptor.update({k: v for k, v in extra.items() if k not in capability_contract.CONTRACT_RESERVED_KEYS})
            root_pkg = loaded.plugins.get(package.pin, package) if loaded else package
            reachable = dependency_closure(loaded.plugins.values(), root_pkg) if loaded else [package]
            provider_pins = sorted({p.pin for p in reachable}, key=lambda p: (p.id, p.version))
            provider = {"plugin": _document(package.pin), "provider_closure": [_document(p) for p in provider_pins]}
        catalog.append({**descriptor, **receipt, **provider})
        receipts.append(receipt)
    # Verify native tool names before the first Task can be issued.
    tools_for_catalog(catalog)
    closure = set(pins) | {_pin(p) for row in (module_catalog or {}).get("modules", [])
                            for p in row["provider_closure"]}
    return catalog, {"kind": "goal", "packages": [_document(p) for p in sorted(closure, key=lambda x: (x.id, x.version))],
                     "capabilities": receipts}


@lru_cache(maxsize=128)
def _restore(install_root, catalog_path, owner, closure, adapter):
    """The process keeps verified immutable code. A cold host verifies installed bytes again."""
    held = _load([owner], closure)
    package = held.get(owner.id, owner.version, owner.digest)
    if adapter:
        held = _load([adapter])
        package = held.get(adapter.id, adapter.version, adapter.digest)
    return package, held


def _provider(row):
    if not row.get("plugin"):
        return None
    owner = _pin(row["plugin"])
    closure = tuple(_pin(p) for p in row.get("provider_closure", ()))
    adapter = _compatibility().get(owner)
    return _restore(config.HARNESS_ROOT, config.CONFIG_DIR, owner, closure or None, adapter)[0]


def _pin_tuple(doc):
    if not isinstance(doc, Mapping):
        return None
    pid, ver, sha = doc.get("id"), doc.get("version"), doc.get("sha256")
    if not all(isinstance(v, str) and v for v in (pid, ver, sha)):
        return None
    return (pid, ver, sha)


def _closure_map(owner_doc, closure_docs):
    owner = _pin_tuple(owner_doc)
    if owner is None or not isinstance(closure_docs, list):
        return None, None
    by_key = {}
    for item in closure_docs:
        tup = _pin_tuple(item)
        if tup is None:
            return None, None
        key = (tup[0], tup[1])
        prev = by_key.get(key)
        if prev is not None and prev != tup[2]:
            return None, None
        by_key[key] = tup[2]
    owner_key = (owner[0], owner[1])
    if by_key.get(owner_key) != owner[2]:
        return None, None
    return owner, by_key


def _verified_manifest_deps(key, sha256, *, index_by_key=None, catalog=None):
    """Return verified manifest dependency declarations for an exact (id, version, sha256) without importing code."""
    if index_by_key is not None:
        entry = index_by_key.get(key)
        if entry is not None and isinstance(entry.get("pin"), Mapping) and entry["pin"].get("sha256") == sha256:
            return [
                {"id": d["id"], "version": d["version"], "optional": bool(d.get("optional"))}
                for d in (entry.get("dependencies") or ())
            ]
    if catalog is not None:
        try:
            pkg = catalog.verified(key)
        except (ValueError, OSError):
            pkg = None
        if pkg is not None and pkg.pin.digest == sha256:
            return [
                {"id": d.id, "version": d.version, "optional": bool(d.optional)}
                for d in pkg.manifest.dependencies
            ]
    return None


def _cached_static_index(include_archived, resolver_ctx=None):
    key = ("static_index", bool(include_archived))
    if resolver_ctx is not None and key in resolver_ctx:
        return resolver_ctx[key]
    doc = static_catalog_index.load_valid(config.HARNESS_ROOT, config.CONFIG_DIR, include_archived=bool(include_archived))
    if resolver_ctx is not None:
        resolver_ctx[key] = doc
    return doc


def _cached_catalog(saved_digests, *, include_archived=False, resolver_ctx=None):
    digests = frozenset(saved_digests)
    key = ("catalog", digests, bool(include_archived))
    if resolver_ctx is not None and key in resolver_ctx:
        return resolver_ctx[key]
    try:
        cat = Catalog.current(saved_digests=digests, include_archived=bool(include_archived))
    except (ValueError, OSError):
        cat = None
    if resolver_ctx is not None:
        resolver_ctx[key] = cat
    return cat


def provider_pin_equivalence(actual, saved, *, resolver_ctx=None):
    """Compare two full provider pins (owner + reachable dependency closure).

    Returns:
      - 'equivalent': identical owner & provably identical reachable dependency closure
        (excluding proven-unrelated batch roots while preserving required and visible optional deps).
      - 'mismatch': owner differs, closure malformed, or a proven-reachable dependency differs
        (digest drift or optional dependency presence mismatch).
      - 'insufficient_evidence': identical owner but differing closures and verified manifest
        evidence for a reachable package is unavailable on disk.
    """
    if actual is None and saved is None:
        return "equivalent"
    if not isinstance(actual, Mapping) or not isinstance(saved, Mapping):
        return "mismatch"
    owner_a, map_a = _closure_map(actual.get("plugin"), actual.get("closure"))
    owner_s, map_s = _closure_map(saved.get("plugin"), saved.get("closure"))
    if owner_a is None or owner_s is None or owner_a != owner_s:
        return "mismatch"
    if map_a == map_s:
        return "equivalent"

    # Historical batch-union compatibility BFS (deletion trigger: retire this block once
    # all active recipe_archive records post-date Step 8C per-root provider_closure freezes).
    all_digests = set(map_a.values()) | set(map_s.values())
    doc = _cached_static_index(True, resolver_ctx)
    index_by_key = (
        {(p["pin"]["id"], p["pin"]["version"]): p for p in doc["providers"]}
        if isinstance(doc, Mapping) and isinstance(doc.get("providers"), list)
        else None
    )
    cat = _cached_catalog(all_digests, include_archived=True, resolver_ctx=resolver_ctx)

    owner_key = (owner_a[0], owner_a[1])
    queue = [owner_key]
    visited = set()
    while queue:
        key = queue.pop(0)
        if key in visited:
            continue
        visited.add(key)
        sha_a = map_a.get(key)
        sha_s = map_s.get(key)
        if sha_a != sha_s:
            # key is already proven reachable from the shared owner (via verified ancestor manifests).
            return "mismatch"
        deps = _verified_manifest_deps(key, sha_a, index_by_key=index_by_key, catalog=cat)
        if deps is None:
            return "insufficient_evidence"
        for dep in sorted(deps, key=lambda item: (item["id"], item["version"])):
            dep_key = (dep["id"], dep["version"])
            in_a = dep_key in map_a
            in_s = dep_key in map_s
            if in_a != in_s:
                return "mismatch"
            if not in_a and not in_s:
                if dep["optional"]:
                    continue
                return "insufficient_evidence"
            queue.append(dep_key)
    return "equivalent"


def resolve_selectable_provider_pin(provider_ref, expected_provider_digest=None, *, resolver_ctx=None):
    """Resolve the full verified provider pin ({plugin, closure}) that atomic_select will bind for a selectable option.

    Uses the exact same active/saved catalog visibility and optional-dependency rule as
    loader._Planner (loader.py:191-199) and select_providers_from_index (zero plugin code import).
    Returns None when the package or any required/visible dependency cannot be verified on disk.
    """
    if not isinstance(provider_ref, str) or "@" not in provider_ref:
        return None
    norm_digest = expected_provider_digest if isinstance(expected_provider_digest, str) and expected_provider_digest else None
    cache_key = ("selectable_root", provider_ref, norm_digest)
    if resolver_ctx is not None and cache_key in resolver_ctx:
        return resolver_ctx[cache_key]
    pid, pver = provider_ref.rsplit("@", 1)
    root_key = (pid, pver)
    saved_digests = {norm_digest} if norm_digest else set()
    cat = _cached_catalog(saved_digests, include_archived=False, resolver_ctx=resolver_ctx)
    if cat is None:
        if resolver_ctx is not None:
            resolver_ctx[cache_key] = None
        return None
    visible_keys = set(cat.keys())
    if root_key not in visible_keys:
        if resolver_ctx is not None:
            resolver_ctx[cache_key] = None
        return None
    doc = _cached_static_index(True, resolver_ctx)
    index_by_key = (
        {(p["pin"]["id"], p["pin"]["version"]): p for p in doc["providers"]}
        if isinstance(doc, Mapping) and isinstance(doc.get("providers"), list)
        else None
    )
    failures = (doc.get("failures") or {}) if isinstance(doc, Mapping) else {}

    visited = {}

    def _visit(key, expected_sha=None):
        if key in visited:
            return expected_sha is None or visited[key]["sha256"] == expected_sha
        if key not in visible_keys or "@".join(key) in failures:
            return False
        sha = None
        deps = None
        if index_by_key is not None and key in index_by_key:
            entry = index_by_key[key]
            pin_doc = entry.get("pin") if isinstance(entry.get("pin"), Mapping) else None
            if pin_doc and isinstance(pin_doc.get("sha256"), str):
                sha = pin_doc["sha256"]
                deps = [
                    {"id": d["id"], "version": d["version"], "optional": bool(d.get("optional"))}
                    for d in (entry.get("dependencies") or ())
                ]
        if sha is None:
            try:
                pkg = cat.verified(key)
            except (ValueError, OSError):
                return False
            sha = pkg.pin.digest
            deps = [
                {"id": d.id, "version": d.version, "optional": bool(d.optional)}
                for d in pkg.manifest.dependencies
            ]
        if expected_sha is not None and sha != expected_sha:
            return False
        visited[key] = {"id": key[0], "version": key[1], "sha256": sha}
        for dep in sorted(deps or (), key=lambda item: (item["id"], item["version"])):
            dep_key = (dep["id"], dep["version"])
            # Exact same visibility rule as loader._Planner (loader.py:191-199):
            # required deps must resolve; optional deps resolve iff visible in the target catalog.
            if not dep["optional"] or dep_key in visible_keys:
                if not _visit(dep_key):
                    return False
        return True

    result = None
    if _visit(root_key, expected_sha=norm_digest):
        result = {
            "plugin": visited[root_key],
            "closure": [visited[k] for k in sorted(visited)],
        }
    if resolver_ctx is not None:
        resolver_ctx[cache_key] = result
    return result


def dependency_closure(loaded_plugins, root_plugin, *, visible_keys=None):
    """Return the transitive closure of `root_plugin` within `loaded_plugins` (obeying loader.py optional visibility)."""
    seen = {}
    def visit(plugin):
        if plugin.pin in seen:
            return
        seen[plugin.pin] = plugin
        for dep in sorted(plugin.manifest.dependencies, key=lambda item: (item.id, item.version)):
            dep_key = (dep.id, dep.version)
            if visible_keys is not None and dep.optional and dep_key not in visible_keys:
                continue
            candidate = next(
                (p for p in loaded_plugins
                 if p.pin.id == dep.id and p.pin.version == dep.version),
                None,
            )
            if candidate is not None:
                visit(candidate)
    visit(root_plugin)
    return list(seen.values())


@lru_cache(maxsize=128)
def _effective_provider(install_root, catalog_path, owner, frozen, adapter):
    # Include only packages used by this provider. A seat may have unrelated plugins installed.
    package, loaded = _restore(install_root, catalog_path, owner, frozen or None, adapter)
    closure = dependency_closure(loaded.plugins.values(), package)
    seen = {p.pin for p in closure}
    return {"provider": _document(package.pin), "dependencies":
            [_document(pin) for pin in sorted(seen - {package.pin}, key=lambda p: (p.id, p.version, p.digest))]}


def effective_provider(row):
    if not row.get("plugin"):
        return None
    owner = _pin(row["plugin"])
    return _effective_provider(config.HARNESS_ROOT, config.CONFIG_DIR, owner,
                               tuple(_pin(p) for p in row.get("provider_closure", ())),
                               _compatibility().get(owner))


def catalog(conn, run_id):
    from ..p0.capability_views import latest
    revised = latest(conn, run_id)
    if revised is not None:
        return revised["catalog"]
    row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    return json.loads(row[0]).get("inputs", {}).get("capability_catalog", ()) if row else ()


def method(conn, run_id, capability, *, historical=False, module_binding=None):
    rows = [module_binding["descriptor"]] if module_binding else catalog(conn, run_id)
    for row in rows:
        if row["capability_version"] == capability:
            plugin = _provider(row)
            return plugin.contributions.goal_methods.get(capability) if plugin else None
    if historical:
        from ..p0.capability_views import historical_method
        prior = historical_method(conn, run_id, capability)
        if prior:
            plugin = _provider(prior)
            return plugin.contributions.goal_methods.get(capability) if plugin else None
    return None


def declared_contract(provider, capability):
    """None means there is no hook. An empty mapping explicitly opts out."""
    hook = getattr(provider, "science_contract", None)
    if hook is None:
        return None
    value = hook(capability)
    if not isinstance(value, Mapping):
        raise SchemaInvalid(f"science_contract for {capability} must return an object")
    return dict(value)


def science_contract(provider, capability):
    """A worker's sealed contribution, or the versioned adapter for its released input format."""
    from adapters.scientific.method_contracts import compatible_contract
    declared = declared_contract(provider, capability)
    return declared if declared is not None else compatible_contract(capability)


def tools_for_catalog(rows):
    result = {}
    reserved = (
        set(contracts.native_goal_tool_names())
        | {"gx_read_artifact", "gx_task_context", "gx_close_run", "gx_python_transform",
           "gx_request_guidance", "gx_reply_module"}
    )
    for row in rows:
        plugin = _provider(row)
        if plugin:
            for name, tool in plugin.contributions.goal_tools.items():
                if tool.capability == row["capability_version"]:
                    if name in reserved:
                        raise SchemaInvalid(f"Goal plugin tool {name} conflicts with a native tool")
                    if name in result:
                        raise SchemaInvalid(f"Duplicate Goal tool {name}")
                    result[name] = tool
    return result


def tools(conn, run_id):
    return tools_for_catalog(catalog(conn, run_id))


def _frozen_admission_binding(admission):
    """Extract exact frozen (owner Pin, closure tuple[Pin, ...]) from an execution admission manifest.

    Prefers ``execution_provider`` (the actual executed provider + frozen dependency closure recorded
    at admission in ``manifest.py``), falling back to ``module_capability`` / ``goal_capability``.
    """
    if not isinstance(admission, Mapping):
        return None
    ep = admission.get("execution_provider")
    if isinstance(ep, Mapping) and isinstance(ep.get("provider"), Mapping):
        owner = _pin(ep["provider"])
        deps = tuple(_pin(p) for p in (ep.get("dependencies") or ()) if isinstance(p, Mapping))
        return owner, (owner, *deps)
    for key in ("module_capability", "goal_capability"):
        block = admission.get(key)
        if isinstance(block, Mapping) and isinstance(block.get("plugin"), Mapping):
            owner = _pin(block["plugin"])
            raw_closure = block.get("provider_closure")
            if isinstance(raw_closure, (list, tuple)) and raw_closure:
                closure = tuple(_pin(p) for p in raw_closure)
            else:
                closure = (owner,)
            return owner, closure
    return None


@dataclass(frozen=True)
class VerifierResolution:
    """Structured result of resolving one capability's declared OutputVerifier inside its closure."""

    verifier: object | None
    error_code: str | None = None
    error_message: str | None = None


def resolve_verifier_in_plugins(
    plugins,
    *,
    owner: Pin | None,
    verifier_id: str,
    expected_digest: str | None = None,
) -> VerifierResolution:
    """Single-source verifier lookup over a method's exact effective plugin closure."""
    from ..jobs.verification import OutputVerifier

    matches = {}
    for pkg in plugins:
        contrib = pkg.contributions.verifiers.get(verifier_id)
        if contrib is not None:
            matches[pkg.pin.digest] = (pkg, contrib)

    if not matches:
        return VerifierResolution(None, "declared_verifier_missing", f"declared_verifier_missing: {verifier_id}")
    if len(matches) > 1:
        providers = ", ".join(
            f"{pkg.pin.id}@{pkg.pin.version}#{dig[:12]}"
            for dig, (pkg, _) in sorted(matches.items())
        )
        return VerifierResolution(
            None,
            "ambiguous_verifier_registration",
            f"ambiguous_verifier_registration: {verifier_id} ({providers})",
        )
    actual_digest, (pkg, contrib) = next(iter(matches.items()))
    if expected_digest is not None and actual_digest != expected_digest:
        return VerifierResolution(
            None,
            "verifier_digest_mismatch",
            f"verifier_digest_mismatch: expected {expected_digest}, got {actual_digest}",
        )
    scope = "same_package" if (owner is not None and pkg.pin == owner) else "independent_package"
    return VerifierResolution(
        OutputVerifier(
            operator_version=contrib.operator_version,
            evaluate=contrib.evaluate,
            verifier_id=contrib.verifier_id,
            verifier_digest=actual_digest,
            verifier_scope=scope,
            sandboxed=True,
        ),
        None,
        None,
    )


def resolve_verifier_structured(
    conn,
    run_id: str | None,
    capability: str,
    *,
    verifier_id: str,
    expected_digest: str | None = None,
    admission: Mapping | None = None,
    module_binding: Mapping | None = None,
) -> VerifierResolution:
    """Resolve a declared OutputVerifier strictly from the capability's frozen plugin closure.

    Resolution order:
    1. Frozen job admission binding (`execution_provider`, `module_capability`, or `goal_capability`).
       When present, ONLY the frozen closure is consulted — never patched from the live catalog.
    2. Fallback to the capability's own effective dependency closure (via `module_binding` or
       Run catalog / historical method / installed asset pin) — never merging unrelated plugins
       from the rest of the catalog into one method's verifier closure.
    Never loads untrusted paths or job-produced files. Distinguishes `same_package` vs
    `independent_package` verifier provenance.
    """
    owner: Pin | None = None
    loaded_registries = []
    frozen_binding = _frozen_admission_binding(admission)
    try:
        if frozen_binding is not None:
            owner, closure = frozen_binding
            # Strict frozen replay: load ONLY the exact admission-pinned closure — never consult
            # live `_compatibility()` or substitute an unpinned adapter after job admission.
            loaded_registries.append(_load([owner], closure))
        else:
            matched_row = (
                module_binding.get("descriptor")
                if isinstance(module_binding, Mapping) and isinstance(module_binding.get("descriptor"), Mapping)
                else None
            )
            if matched_row is None and run_id:
                rows = catalog(conn, run_id)
                matched_row = next((row for row in rows if row.get("capability_version") == capability), None)
                if matched_row is None:
                    from ..p0.capability_views import historical_method
                    matched_row = historical_method(conn, run_id, capability)
            if matched_row and matched_row.get("plugin"):
                ep = effective_provider(matched_row)
                owner = _pin(ep["provider"])
                closure = (owner, *(_pin(p) for p in ep.get("dependencies") or ()))
                loaded_registries.append(_load([owner], closure))
            elif conn is not None:
                cap_name, cap_ver = manifest.parse_capability_version(capability)
                try:
                    asset_row = assets.get(conn, cap_name, cap_ver, kind=registry.ASSET_KIND)
                except Exception:
                    asset_row = None
                inst = (asset_row or {}).get("source", {}).get("installed_package") if isinstance(asset_row, Mapping) else None
                if isinstance(inst, Mapping) and all(isinstance(inst.get(k), str) and inst.get(k) for k in ("id", "version", "sha256")):
                    owner = _pin(inst)
                    loaded_registries.append(_load([owner]))
    except (ValueError, VersionImmutable, SchemaInvalid, KeyError, OSError) as exc:
        return VerifierResolution(None, "verifier_load_failed", f"verifier_load_failed: {exc}")

    plugins = [pkg for reg in loaded_registries for pkg in reg.plugins.values()]
    return resolve_verifier_in_plugins(
        plugins,
        owner=owner,
        verifier_id=verifier_id,
        expected_digest=expected_digest,
    )


def resolve_verifier(
    conn,
    run_id: str | None,
    capability: str,
    *,
    verifier_id: str,
    expected_digest: str | None = None,
    admission: Mapping | None = None,
    module_binding: Mapping | None = None,
):
    """Compatibility wrapper returning `(OutputVerifier | None, error_message | None)`."""
    res = resolve_verifier_structured(
        conn,
        run_id,
        capability,
        verifier_id=verifier_id,
        expected_digest=expected_digest,
        admission=admission,
        module_binding=module_binding,
    )
    return res.verifier, res.error_message


def check_method_verifier_closure(
    conn,
    run_id: str | None,
    capability: str,
    manifest_doc: Mapping | None,
    *,
    module_binding: Mapping | None = None,
) -> dict | None:
    """Fail-loud admission pre-check ONLY for ambiguous duplicate verifier_id in this method's closure.

    - Checks ONLY the method's own explicitly declared `verifier_id` within its effective dependency
      closure (deduped by package digest), reusing `resolve_verifier_structured` directly.
    - Fails loud before job launch ONLY on `ambiguous_verifier_registration` (>1 distinct provider).
    - Missing / digest-mismatched verifiers continue to run and settle with a sealed `UNASSESSED`
      + `VerifierUnavailable` receipt per `jobs/verification.py` (preserving Wave-3 contract).
    - Sibling methods in the same package without that conflict are unaffected; cold replay never
      invokes admission.
    """
    from ..capabilities.contract import manifest_verifier_decl
    decl = manifest_verifier_decl(manifest_doc) if isinstance(manifest_doc, Mapping) else None
    if decl is None:
        return None
    res = resolve_verifier_structured(
        conn,
        run_id,
        capability,
        verifier_id=decl["id"],
        expected_digest=decl.get("digest"),
        module_binding=module_binding,
    )
    if res.error_code == "ambiguous_verifier_registration":
        raise SchemaInvalid(
            f"Declared verifier preflight failed for {capability}: {res.error_message}",
            details={
                "reason": res.error_code,
                "capability": capability,
                "verifier_id": decl["id"],
                "error": res.error_message,
            },
        )
    if res.verifier is None:
        return None
    return {
        "verifier_id": res.verifier.verifier_id,
        "verifier_digest": res.verifier.verifier_digest,
        "verifier_scope": res.verifier.verifier_scope,
    }
