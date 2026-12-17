"""Per-Goal method selection. A revision changes future admissions, never historical runs or Jobs."""
import json
import re

from .. import config
from . import harness_policy
from ..capabilities import manifest, shipped
from ..domain import ids
from ..errors import DependencyUnmet, SchemaInvalid, ScopeDenied, StaleRevision, VersionImmutable
from ..persistence import store
from ..plugins import goal
from ..plugins.catalog import Catalog
from ..plugins.manifest import check_identity

EVENT = "research.capabilities.changed"
PINNED = "research.capability.option_pinned"
DISCOVERY_POLICY = "gx.catalog/1"


def latest(conn, run_id):
    row = conn.execute("SELECT payload_json FROM events WHERE run_id=? AND kind=? ORDER BY event_id DESC LIMIT 1",
                       (run_id, EVENT)).fetchone()
    return json.loads(row[0]) if row else None


def current(conn, run_id):
    row = conn.execute("""SELECT capabilities_json,(SELECT payload_json FROM events
        WHERE run_id=g.run_id AND kind=? ORDER BY event_id DESC LIMIT 1) AS change
        FROM v6_goals g WHERE run_id=?""", (EVENT, run_id)).fetchone()
    if row is None:
        raise ScopeDenied("Capability selection needs an existing Goal")
    if row["change"]:
        change = json.loads(row["change"])
        return {key:change[key] for key in ("revision", "digest", "active")}
    pins = json.loads(row["capabilities_json"])
    return {"revision":0, "digest":ids.sha256_of_obj(pins), "active":pins}


def historical_method(conn, run_id, ref):
    """Look up the exact earlier binding for result projection or re-selection."""
    history = conn.execute("""SELECT c.value FROM events e,json_each(e.payload_json,'$.catalog') c
        WHERE e.run_id=? AND e.kind=? AND json_extract(c.value,'$.capability_version')=?
        ORDER BY e.event_id DESC LIMIT 1""", (run_id, EVENT, ref)).fetchone()
    if history:
        return json.loads(history[0])
    original = conn.execute("""SELECT c.value FROM runs r,json_each(r.inputs_json,'$.inputs.capability_catalog') c
        WHERE r.run_id=? AND json_extract(c.value,'$.capability_version')=?""", (run_id, ref)).fetchone()
    return json.loads(original[0]) if original else None


def require_for_node(conn, run_id, capability):
    change = latest(conn, run_id)
    if change and capability not in change["active"]:
        raise DependencyUnmet(f"Method {capability} was disabled before Job admission; select another method",
                              details={"reason":"capability_disabled", "capability":capability,
                                       "revision":change["revision"]})


def options(spec):
    items = spec.get("capability_options", [])
    if not isinstance(items, list):
        raise SchemaInvalid("capability_options must be a list of exact method choices")
    result = {}
    for item in items:
        if (not isinstance(item, dict) or set(item) - {"method", "provider", "digest", "provider_digest"} or
                not isinstance(item.get("method"), str) or
                ("digest" in item and not re.fullmatch("[0-9a-f]{64}", str(item["digest"])))):
            raise SchemaInvalid("Each capability option needs an exact method and portable SHA-256 digest")
        ref = item["method"]
        manifest.parse_capability_version(ref)
        if ref in result or ("provider" in item and
                (not isinstance(item["provider"], str) or item["provider"].count("@") != 1)):
            raise SchemaInvalid("Declare each method option once with an exact provider id@version")
        if "digest" not in item:
            if set(item) != {"method", "provider"}:
                raise SchemaInvalid("A future capability needs an exact method and versioned provider")
            try:
                check_identity(*item["provider"].split("@"))
            except ValueError as exc:
                raise SchemaInvalid(str(exc)) from exc
        if "provider_digest" in item and ("provider" not in item or
                not re.fullmatch("[0-9a-f]{64}", str(item["provider_digest"]))):
            raise SchemaInvalid("A provider digest needs an exact provider and package SHA-256")
        result[ref] = item
    return result


def goal_options(inputs):
    """The installation can change after admission. Read the Goal's saved choices."""
    return options(inputs.get("method_scope", inputs.get("p0_spec", {})))


def _saved_pins(conn, rid, *, through_event=None):
    if through_event is not None:
        rows = conn.execute(
            "SELECT subject_id,payload_json FROM events WHERE run_id=? AND kind=? AND event_id<=? "
            "ORDER BY event_id ASC",
            (rid, PINNED, int(through_event)),
        )
    else:
        rows = conn.execute(
            "SELECT subject_id,payload_json FROM events WHERE run_id=? AND kind=? ORDER BY event_id ASC",
            (rid, PINNED),
        )
    return {row[0]: json.loads(row[1]) for row in rows}


def bound_options(conn, rid, inputs, *, through_event=None):
    """Overlay the first verified installation on the operator's prospective choices."""
    choices = goal_options(inputs)
    if any("digest" not in choice for choice in choices.values()):
        choices.update(_saved_pins(conn, rid, through_event=through_event))
    return choices


def _future_providers(conn, rid):
    return dict(conn.execute("""SELECT json_extract(c.value,'$.method'), json_extract(c.value,'$.provider')
        FROM runs r, json_each(r.inputs_json,'$.inputs.method_scope.capability_options') c
        WHERE r.run_id=? AND json_type(c.value,'$.digest') IS NULL""", (rid,)))


def new_pins(conn, rid):
    """Inspect only explicitly named, unbound provider/method pairs in this Goal."""
    from . import catalog_index
    declared = _future_providers(conn, rid)
    if not declared:
        return []
    saved = _saved_pins(conn, rid)
    missing = {ref: provider for ref, provider in declared.items() if ref not in saved}
    if not missing:
        return []
    # These exact prospective choices were frozen when the Goal was admitted.
    return [catalog_pin(row) for row in catalog_index.installed_methods()
            if row["capability_version"] in missing and row["provider"] == missing[row["capability_version"]]]


def catalog_pin(row):
    pin = {"method": row["capability_version"], "digest": row["portable_sha256"]}
    if row.get("provider"):
        pin.update(provider=row["provider"], provider_digest=row["provider_sha256"])
    return pin


def save_pins(conn, rid, pins):
    if not pins:
        return
    saved = _saved_pins(conn, rid)
    for pin in pins:
        ref = pin["method"]
        if ref in saved:
            if saved[ref] != pin:
                raise VersionImmutable("The first verified package for this Goal already has different bytes")
            continue
        store.append_event(conn, run_id=rid, kind=PINNED, actor="GX", subject_kind="capability_option",
                           subject_id=ref, payload=pin)


def active_options(conn, rid, inputs, *, through_event=None, goal_version=None):
    from . import pi_method_scope
    choices = bound_options(conn, rid, inputs, through_event=through_event)
    allowed = pi_method_scope.ceiling(conn, rid, through_event=through_event, goal_version=goal_version)
    return {ref: pin for ref, pin in choices.items() if "digest" in pin and (allowed is None or ref in allowed)}


SITE_ACCESS_V2_SCHEMA = "gx.site_access/2"
_SITE_ACCESS_V2_KEYS = frozenset({"schema", "default_collections", "extra_grants", "deny"})


def resolve_site_collections(
    site: dict | None = None,
    release_collections: dict | None = None,
    *,
    catalog: Catalog | None = None,
) -> tuple[list[str], dict[str, dict[str, list[str]]], dict[str, set[str]]]:
    """Single source of truth for effective collection membership and default site collections.

    - `workflow_packages.json#research_method_collections` is the SOLE authoritative source for
      shipped collection membership (automatically filtered via `Catalog.method_archived()`).
    - Under `gx.site_access/2`, `science_site_access.json` expresses ONLY site-local policy:
      `default_collections` (omitted -> inherit shipped collections; `[]` -> explicit empty),
      `extra_grants` (per-collection local additions), and `deny` (per-collection member exclusions,
      applied last across release, package labels, and `extra_grants`). Legacy collection-mirror
      keys on a `gx.site_access/2` document are rejected loudly with `SchemaInvalid`.
    - Legacy v1 site files (without `"schema"`) remain read-only compatible for external/historical
      fixtures without union-masking divergence.
    """
    if site is None:
        site_path = config.CONFIG_DIR / "science_site_access.json"
        site = json.loads(site_path.read_text(encoding="utf-8")) if site_path.is_file() else {}
    if release_collections is None:
        wp_path = config.CONFIG_DIR / "workflow_packages.json"
        wp_doc = json.loads(wp_path.read_text(encoding="utf-8")) if wp_path.is_file() else {}
        release_collections = wp_doc.get("research_method_collections", {}) if isinstance(wp_doc, dict) else {}
    if not isinstance(site, dict):
        raise SchemaInvalid("science_site_access.json must be a JSON object")
    cat = catalog or Catalog.current()

    def _clean_members(source: dict) -> dict[str, dict[str, list[str]]]:
        out: dict[str, dict[str, list[str]]] = {}
        for col_name, providers in (source or {}).items():
            if not isinstance(providers, dict):
                continue
            bucket: dict[str, list[str]] = {}
            for prov, methods in providers.items():
                if not isinstance(methods, list):
                    continue
                prov_key = tuple(prov.split("@", 1)) if isinstance(prov, str) and "@" in prov else None
                for ref in methods:
                    if not isinstance(ref, str) or not ref:
                        continue
                    if prov_key and cat.method_archived(prov_key, ref):
                        continue
                    existing = bucket.setdefault(prov, [])
                    if ref not in existing:
                        existing.append(ref)
            out[col_name] = bucket
        return out

    effective = _clean_members(release_collections)
    shipped_names = list(effective)
    deny_map: dict[str, set[str]] = {}

    schema_ver = site.get("schema")
    if schema_ver is not None:
        if schema_ver != SITE_ACCESS_V2_SCHEMA:
            raise SchemaInvalid(f"Unsupported science_site_access schema {schema_ver!r}")
        unknown = sorted(set(site) - _SITE_ACCESS_V2_KEYS)
        if unknown:
            raise SchemaInvalid(
                f"gx.site_access/2 forbids legacy collection-mirror or unknown keys: {unknown}"
            )
        extra_raw = site.get("extra_grants")
        if extra_raw is not None:
            if not isinstance(extra_raw, dict):
                raise SchemaInvalid("gx.site_access/2 extra_grants must be an object")
            for col_name, providers in _clean_members(extra_raw).items():
                bucket = effective.setdefault(col_name, {})
                for prov, methods in providers.items():
                    existing = bucket.setdefault(prov, [])
                    for ref in methods:
                        if ref not in existing:
                            existing.append(ref)

        deny_raw = site.get("deny")
        if deny_raw is not None:
            if not isinstance(deny_raw, dict):
                raise SchemaInvalid("gx.site_access/2 deny must be an object mapping collection -> list[str]")
            for col_name, items in deny_raw.items():
                if not isinstance(items, list) or not all(isinstance(x, str) and x for x in items):
                    raise SchemaInvalid(f"gx.site_access/2 deny[{col_name!r}] must be a list of non-empty strings")
                denied = set(items)
                deny_map[col_name] = denied
                if col_name in effective:
                    if "*" in denied:
                        effective[col_name] = {}
                    else:
                        pruned: dict[str, list[str]] = {}
                        for prov, methods in effective[col_name].items():
                            kept = [m for m in methods if m not in denied and f"{prov}:{m}" not in denied]
                            if kept:
                                pruned[prov] = kept
                        effective[col_name] = pruned

        if "default_collections" in site:
            raw_defs = site["default_collections"]
            if not isinstance(raw_defs, list) or not all(isinstance(x, str) and x for x in raw_defs):
                raise SchemaInvalid("gx.site_access/2 default_collections must be a list of collection names")
            default_names = [c for c in raw_defs if "*" not in deny_map.get(c, ())]
        else:
            default_names = [c for c in shipped_names if "*" not in deny_map.get(c, ())]
        return default_names, effective, deny_map

    # Legacy v1 site file (read-only compatibility for synthetic/external v1 fixtures).
    # Keep v1 site declarations authoritative for collections named in the v1 file (no unioning
    # with release_collections, preserving legacy site_unique_default behavior).
    legacy_cols = _clean_members(site)
    for col_name, providers in legacy_cols.items():
        effective[col_name] = {prov: list(methods) for prov, methods in providers.items()}
    default_names = list(site.keys())
    return default_names, effective, deny_map


def _expand_scope_with_groups(spec, *, resolved_site: tuple[list[str], dict, dict] | None = None):
    """Expand authorized collections once and return `(scope_dict, expanded_group_collections)`.

    Both `freeze_scope` and `pi_method_scope.freeze_groups` consume the exact same resolved
    `(collection -> provider -> [methods])` membership so package-label hits on explicitly
    selected collections are always governed by PI group disable/pause controls while independent
    explicit `capability_options` are never misassigned to a collection.
    """
    explicit = options(spec)
    policy = spec.get("discovery_policy")
    if policy not in (None, DISCOVERY_POLICY):
        raise SchemaInvalid("Unknown method discovery policy")
    if any("digest" not in opt for opt in explicit.values()) and policy != DISCOVERY_POLICY:
        raise SchemaInvalid("Future method choices require a research Goal with catalog discovery")
    if spec.get("historical_replay"):
        if policy or "capability_collections" in spec:
            raise SchemaInvalid("Historical replay uses the original method scope")
        return None, None
    if policy is None and "capability_collections" not in spec:
        return None, None
    names = spec.get("capability_collections")
    default_site = (harness_policy.enabled(spec) and names is None and
                    not any(k in spec for k in ("capability_collections", "capabilities", "capability_options")))
    default_names, collections, deny_map = resolved_site if resolved_site is not None else resolve_site_collections()
    if default_site:
        names = list(default_names)
    elif "capability_collections" not in spec:
        names = [] if "capabilities" in spec or "capability_options" in spec else ["public_sources"]
    if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
        raise SchemaInvalid("capability_collections must be a list of collection names")
    from . import catalog_index
    installed = catalog_index.installed_methods(registered_only=True) if explicit or names else ()
    choices = {}
    unresolved = []
    catalog = Catalog.current() if any("digest" not in choice for choice in explicit.values()) else None
    for ref, choice in explicit.items():
        if "digest" not in choice:
            if catalog.method_archived(tuple(choice["provider"].split("@")), ref):
                unresolved.append(dict(choice))
                continue
            # The operator authorized this pair. The catalog owner binds its first verified bytes.
            choices[ref] = choice
            continue
        matching = [r for r in installed if r["capability_version"] == ref and
                    r["portable_sha256"] == choice["digest"] and
                    ("provider" not in choice or r.get("provider") == choice["provider"])]
        if len(matching) > 1:
            raise SchemaInvalid(f"Multiple providers offer {ref}; specify its provider in capability_options")
        if not matching:
            if not choice.get("provider_digest"):
                unresolved.append(dict(choice))
                continue
            # A successor can retain an exact package pin while its deployment is unavailable.
            choices[ref] = dict(choice)
        elif provider := matching[0].get("provider"):
            digest = matching[0]["provider_sha256"]
            choices[ref] = {"provider": provider, "provider_digest": digest, **choice}
        else:
            choices[ref] = dict(choice)
    expanded_groups: dict[str, dict[str, list[str]]] = {
        col: {prov: list(ms) for prov, ms in provs.items()}
        for col, provs in collections.items()
    }
    if names:
        known = {"public_sources", "public_databases", "cpu_analysis", "archived_structure"} | collections.keys()
        if len(set(names)) != len(names) or set(names) - known:
            raise SchemaInvalid("Choose distinct capability_collections from " + ", ".join(sorted(known)))
        for row in installed:
            ref, provider = row["capability_version"], row.get("provider")
            labels = () if default_site else row.get("collections", ())
            matched_cols: list[str] = []
            for name in names:
                denied = deny_map.get(name, ())
                if "*" in denied or ref in denied or (provider and f"{provider}:{ref}" in denied):
                    continue
                if (name in labels or ref in collections.get(name, {}).get(provider, ())) and (
                    name != "cpu_analysis" or row.get("cost_class") == "local_cpu"
                ):
                    matched_cols.append(name)
            if not matched_cols:
                continue
            pin = catalog_pin(row)
            if ref in explicit:
                chosen = choices.get(ref)
                if chosen is None or chosen.get("provider") != provider:
                    continue
                if "digest" in chosen and chosen["digest"] != pin["digest"]:
                    continue
            else:
                if ref in choices and choices[ref] != pin:
                    raise SchemaInvalid(f"Multiple providers offer {ref} in this scope; pin one in capability_options")
                choices[ref] = pin
            for col_name in matched_cols:
                prov_bucket = expanded_groups.setdefault(col_name, {}).setdefault(provider, [])
                if ref not in prov_bucket:
                    prov_bucket.append(ref)
    scope = {"capability_collections": names, "capability_options": [choices[ref] for ref in sorted(choices)],
             **({"unavailable_options": unresolved} if unresolved else {})}
    return scope, expanded_groups


def freeze_scope(spec, *, resolved_site: tuple[list[str], dict, dict] | None = None):
    """Expand authorized collections once, without attaching or enabling a method."""
    scope, _ = _expand_scope_with_groups(spec, resolved_site=resolved_site)
    return scope


def _future_selection(conn, rid, ref, provider):
    """Enforce the same exact-pair grant on operator and Lead admission, including a first enable."""
    declared = _future_providers(conn, rid).get(ref)
    if declared is None:
        return None
    if provider is not None and provider != declared:
        raise ScopeDenied("This Goal authorized a different provider for the future capability")
    if pin := _saved_pins(conn, rid).get(ref):
        return pin
    for pin in new_pins(conn, rid):
        if pin["method"] == ref:
            return pin
    raise DependencyUnmet("The authorized versioned provider has not installed this method")


def change(conn, run_id, *, enable=None, disable=None, provider=None, expected_digest=None, expected_provider_digest=None,
           expected_revision, request_id, actor="operator", authority=None):
    """Prepare immutable bytes outside SQLite and atomically change one selected method."""
    from . import intent, v62_catalog
    from .driver import context
    from .v6_claims import lookup_replay

    if (bool(enable) == bool(disable) or type(expected_revision) is not int or expected_revision < 0
            or not isinstance(request_id, str) or not request_id.strip()):
        raise SchemaInvalid("Select one method to enable or disable and supply the base revision and request ID")
    ref = enable or disable
    manifest.parse_capability_version(ref)
    key = "goal.capabilities:" + ids.sha256_of_obj([run_id, request_id])
    request = dict(enable=enable, disable=disable, provider=provider, digest=expected_digest, revision=expected_revision)
    if expected_provider_digest is not None:
        request["provider_digest"] = expected_provider_digest
    replay = lookup_replay(conn, key, request)
    if replay is not None:
        return replay
    state = current(conn, run_id)
    if expected_revision != state["revision"]:
        replay = lookup_replay(conn, key, request)
        if replay is not None:
            return replay
        raise StaleRevision("Capability view moved; read the current revision", details=state)
    prior = list(goal.catalog(conn, run_id))
    active = dict(state["active"])
    selected = next((row for row in prior if row["capability_version"] == ref), None)
    future_pin = None
    if enable:
        future_pin = _future_selection(conn, run_id, ref, provider)
        if future_pin:
            if expected_digest is not None and expected_digest != future_pin["digest"]:
                raise VersionImmutable("Requested digest differs from the verified method")
            if expected_provider_digest is not None and expected_provider_digest != future_pin["provider_digest"]:
                raise VersionImmutable("Requested digest differs from the verified provider")
            provider = future_pin["provider"]
            expected_digest = future_pin["digest"]
            expected_provider_digest = future_pin["provider_digest"]
        if selected is None:
            selected = historical_method(conn, run_id, ref)
            if selected:
                prior.append(selected)
        if selected is not None:
            owner = selected.get("plugin")
            if provider and (not owner or provider != owner["id"]+"@"+owner["version"]):
                raise VersionImmutable("Selected capability already binds a different provider")
        else:
            saved = goal_options(v62_catalog._inputs(conn, run_id)).get(ref, {})
            provider = provider or saved.get("provider")
            if provider == saved.get("provider"):
                expected_provider_digest = expected_provider_digest or saved.get("provider_digest")
            rows, _ = goal.for_start(context(conn), [ref], [provider] if provider else [], module_catalog={"methods":True},
                                     required_providers={ref: expected_provider_digest})
            selected = rows[0]
            if not selected.get("plugin") and ref not in shipped.MANIFESTS:
                raise ScopeDenied("Selecting a new method requires an installed package or a shipped release pin")
            prior.append(selected)
        if expected_digest is not None and selected["portable_sha256"] != expected_digest:
            raise VersionImmutable("Requested digest differs from installed method")
        if expected_provider_digest is not None and selected.get("plugin", {}).get("sha256") != expected_provider_digest:
            raise VersionImmutable("Installed provider differs from the package frozen for this Goal")
        active[ref] = selected["portable_sha256"]
    else:
        if ref not in active:
            raise SchemaInvalid(f"Cannot disable unselected method {ref}")
        del active[ref]
        prior = [r for r in prior if r["capability_version"] != ref]
    prior.sort(key=lambda r:r["capability_version"])
    goal.tools_for_catalog(prior)
    with store.transaction(conn, transaction_owner="GoalCapabilities", operation="select", run_id=run_id):
        idem = store.begin_idempotent(conn, key, "goal.capabilities", request)
        if idem.replay:
            return idem.response
        if authority:
            authority()
        actual = current(conn, run_id)
        if actual["revision"] != expected_revision:
            raise StaleRevision("Concurrent capability selection; read the current revision", details=actual)
        status = conn.execute("SELECT status,goal_version FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
        if status["status"] != "OPEN":
            raise ScopeDenied("A closed Goal cannot select new capabilities")
        if enable:
            from . import pi_method_scope
            pi_method_scope.require(conn, run_id, ref)
        if enable and intent.forbidden_capability(*ref.rsplit("@", 1), intent.active_items(conn, run_id, intent.BAN_TYPES)):
            raise ScopeDenied("Current human intent forbids the requested method")
        if future_pin:
            save_pins(conn, run_id, [future_pin])
        if active == actual["active"]:
            store.complete_idempotent(conn, key, actual)
            return actual
        answer = {"revision": expected_revision + 1, "active":active,
                  "digest":ids.sha256_of_obj({"active":active, "catalog":prior})}
        conn.execute("UPDATE v6_goals SET capabilities_json=? WHERE run_id=?", (store._j(active), run_id))
        store.append_event(conn, run_id=run_id, kind=EVENT, actor=actor, subject_kind="capability",
                           subject_id=ref, payload={**answer, "goal_version":status["goal_version"],
                           "enabled":enable, "disabled":disable, "catalog":prior})
        if enable:
            from . import capability_wait
            capability_wait.refresh(conn, run_id)
        if disable:
            from . import v6_jobs
            # Same writer as JobService admission. An admitted Job already owns its ID;
            # a pending assignment instead delivers a specific gap to its decision owner.
            nodes = conn.execute("""SELECT node_id FROM v6_nodes WHERE run_id=? AND status='PENDING'
                AND job_id IS NULL AND json_extract(spec_json,'$.capability')=?""", (run_id, ref)).fetchall()
            for node in nodes:
                v6_jobs._finish(conn, v6_jobs._node(conn, run_id, node[0]), "BLOCKED",
                                reason=f"Method {ref} disabled before Job admission",
                                dependency={"reason":"capability_disabled", "capability":ref,
                                            "revision":answer["revision"]})
        store.complete_idempotent(conn, key, answer)
        return answer
