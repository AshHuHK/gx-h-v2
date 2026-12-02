"""Atomic method selection + version disambiguation inside gx_decide_revision.

Preserves gx_query_catalog and gx_select_capability for explicit comparison, while allowing
an unambiguous authorized method choice in gx_decide_revision to perform scope intersection,
unique default version binding, and node admission in a single atomic transaction.
Explicit disables and active human bans ALWAYS take precedence.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
from typing import Any

from .. import config
from ..capabilities import shipped
from ..domain import ids
from ..errors import SchemaInvalid, ScopeDenied, StaleRevision, VersionImmutable
from ..persistence import store
from ..plugins import goal as goal_plugins
from . import capability_views, intent, module_methods, pi_method_scope, v62_catalog


@dataclass(frozen=True)
class PreparedSelection:
    capability: str
    descriptor: dict[str, Any]
    choice: dict[str, Any]
    future_pin: dict[str, Any] | None = None


@dataclass(frozen=True)
class PendingSelections:
    scope: str
    expected_revision: int
    items: tuple[PreparedSelection, ...]
    lead_catalog: tuple[dict[str, Any], ...] = ()

    @property
    def preview_bindings(self) -> dict[str, dict[str, Any]]:
        return {
            item.capability: {"descriptor": item.descriptor, "atomic_preview": True}
            for item in self.items
        }


def _site_access_default_versions() -> dict[str, set[str]]:
    """Map capability_id -> set of capability@version entries listed in science_site_access.json."""
    path = config.CONFIG_DIR / "science_site_access.json"
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    by_id: dict[str, set[str]] = {}
    if isinstance(doc, dict):
        for providers in doc.values():
            if not isinstance(providers, dict):
                continue
            for caps in providers.values():
                if not isinstance(caps, list):
                    continue
                for ref in caps:
                    if isinstance(ref, str) and "@" in ref:
                        cid = ref.rpartition("@")[0]
                        by_id.setdefault(cid, set()).add(ref)
    return by_id


def explicitly_disabled_run(conn: sqlite3.Connection, run_id: str) -> set[str]:
    """Capabilities whose latest Run-level capability_views event explicitly disabled them."""
    return {
        row[0]
        for row in conn.execute(
            """SELECT e.subject_id FROM events e
            WHERE e.run_id=? AND e.kind=? AND json_extract(e.payload_json,'$.disabled')=e.subject_id
            AND NOT EXISTS (
                SELECT 1 FROM events newer WHERE newer.run_id=e.run_id AND newer.kind=e.kind
                AND newer.subject_id=e.subject_id AND newer.event_id>e.event_id
            )""",
            (run_id, capability_views.EVENT),
        )
    }


def explicitly_disabled_module(conn: sqlite3.Connection, run_id: str, module_instance_id: str) -> set[str]:
    """Capabilities whose latest module-level method selection event explicitly disabled them."""
    return {
        row[0]
        for row in conn.execute(
            """SELECT json_extract(e.payload_json,'$.method') AS m FROM events e
            WHERE e.run_id=? AND e.kind=? AND e.subject_id=?
            AND json_extract(e.payload_json,'$.action')='disable'
            AND NOT EXISTS (
                SELECT 1 FROM events newer WHERE newer.run_id=e.run_id AND newer.kind=e.kind
                AND newer.subject_id=e.subject_id
                AND json_extract(newer.payload_json,'$.method')=json_extract(e.payload_json,'$.method')
                AND newer.event_id>e.event_id
            )""",
            (run_id, module_methods.EVENT, module_instance_id),
        )
        if row[0]
    }


def authorized_scope(
    conn: sqlite3.Connection,
    run_id: str,
    goal_row: sqlite3.Row,
    *,
    scope: str,
    module: sqlite3.Row | None = None,
) -> dict[str, Any]:
    """Compute effective enabled, selectable, disabled, and banned capabilities for this actor."""
    bans = intent.active_items(conn, run_id, intent.BAN_TYPES)

    def _is_banned(cap: str) -> bool:
        if "@" not in cap:
            return any(cap in (r["value"].get("forbidden_capabilities") or ()) for r in bans.values())
        return intent.forbidden_capability(*cap.rsplit("@", 1), bans)

    goal_caps = set(json.loads(goal_row["capabilities_json"] or "{}"))
    run_disabled = explicitly_disabled_run(conn, run_id)

    if module is not None:
        grant = json.loads(module["grant_json"])
        inherited = goal_caps & v62_catalog.effective_methods(conn, run_id, grant)
        local_bound = {r["capability_version"] for r in module_methods.catalog(conn, run_id, scope)}
        enabled = {c for c in (inherited | local_bound) if c not in run_disabled and not _is_banned(c)}
        mod_disabled = explicitly_disabled_module(conn, run_id, module["module_instance_id"])
        disabled = run_disabled | mod_disabled
        raw_options = module_methods.options(conn, run_id, scope)
        # Honor explicit module-level method_choices ceilings (where Lead explicitly designated
        # gx_select_capability options alongside capabilities=[]) without bypassing explicit selection.
        if grant.get("explicit_method_choices"):
            selectable = {}
        else:
            selectable = {
                c: pin for c, pin in raw_options.items()
                if c not in enabled and c not in disabled and not _is_banned(c)
            }
        return {
            "enabled": enabled,
            "selectable": selectable,
            "disabled": disabled,
            "is_banned": _is_banned,
            "revision": grant.get("local_binding_revision", 0),
        }

    # Run Lead (or delegated non-module branch)
    enabled = {c for c in goal_caps if not _is_banned(c)}
    if scope != "run":
        return {
            "enabled": enabled,
            "selectable": {},
            "disabled": run_disabled,
            "is_banned": _is_banned,
            "revision": capability_views.current(conn, run_id)["revision"],
        }
    run_row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    inputs = json.loads(run_row[0])["inputs"] if run_row else {}
    raw_options = capability_views.active_options(conn, run_id, inputs)
    selectable = {
        c: pin for c, pin in raw_options.items()
        if c not in enabled and c not in run_disabled and not _is_banned(c)
    }
    return {
        "enabled": enabled,
        "selectable": selectable,
        "disabled": run_disabled,
        "is_banned": _is_banned,
        "revision": capability_views.current(conn, run_id)["revision"],
    }


def resolve_capability_ref(
    cap: str,
    scope_info: dict[str, Any],
) -> tuple[str | None, list[str], str | None]:
    """Resolve a capability name (with or without ``@version``) against authorized scope.

    Returns ``(resolved_cap, choices, refusal_reason)``.
    - If ``cap`` includes ``@version``: returns ``(cap, [], None)`` if enabled or selectable;
      otherwise returns ``(None, [], reason)``.
    - If ``cap`` omits ``@version``:
      1. If exactly 1 version exists in ``enabled | selectable``, binds it directly.
      2. If multiple versions exist, checks whether the active site default set defines a
         unique default published version within the authorized matches; otherwise returns
         ``(None, sorted_matches, "selection_required")``.
    """
    enabled = scope_info["enabled"]
    selectable = scope_info["selectable"]
    disabled = scope_info["disabled"]
    is_banned = scope_info["is_banned"]
    eligible = enabled | set(selectable)

    if "@" in cap:
        if is_banned(cap):
            return None, [], "banned"
        if cap in disabled:
            return None, [], "explicitly_disabled"
        if cap in eligible:
            return cap, [], None
        return None, [], "outside_scope"

    # Version omitted
    if is_banned(cap):
        return None, [], "banned"
    matches = sorted(k for k in eligible if k.rpartition("@")[0] == cap)
    if not matches:
        disabled_matches = sorted(k for k in disabled if k.rpartition("@")[0] == cap)
        if disabled_matches:
            return None, [], "explicitly_disabled"
        return None, [], "outside_scope"
    if len(matches) == 1:
        return matches[0], [], None

    # Multiple eligible versions: bind directly ONLY if the active site set uniquely designates
    # one published default version among the eligible matches.
    site_versions = _site_access_default_versions().get(cap, set())
    site_matches = sorted(m for m in matches if m in site_versions)
    if len(site_matches) == 1:
        return site_matches[0], [], None
    # Multiple co-equal versions remain -> return choices list for explicit disambiguation.
    return None, matches, "selection_required"


def prepare_selections(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    goal_row: sqlite3.Row,
    scope: str,
    module: sqlite3.Row | None,
    requested_caps: set[str],
    scope_info: dict[str, Any] | None = None,
) -> PendingSelections | None:
    """Prepare descriptors outside the SQLite writer for authorized capabilities not yet enabled."""
    if not requested_caps:
        return None
    if conn.in_transaction:
        raise RuntimeError("Prepare atomic capability selections outside the SQLite writer")

    info = scope_info or authorized_scope(conn, run_id, goal_row, scope=scope, module=module)
    needed = sorted(c for c in requested_caps if c not in info["enabled"])
    if not needed:
        return None

    from .driver import context

    prepared_items: list[PreparedSelection] = []
    if module is not None:
        grant = json.loads(module["grant_json"])
        for cap in needed:
            if info["is_banned"](cap):
                raise ScopeDenied(f"Current human intent forbids method {cap}")
            if cap in info["disabled"]:
                raise ScopeDenied(
                    f"Method {cap} was explicitly disabled and cannot be auto-enabled",
                    details={"reason": "capability_disabled", "capability": cap},
                )
            choice = info["selectable"].get(cap)
            if not choice:
                raise ScopeDenied(
                    f"Capability {cap} is outside this module's authorized method catalog",
                    details={"capability": cap},
                )
            module_methods.require_available(conn, run_id, cap)
            provider = choice.get("provider")
            records, _ = goal_plugins.for_start(
                context(conn),
                [cap],
                [provider] if provider else [],
                module_catalog={"methods": True},
                required_providers={cap: choice.get("provider_digest")},
            )
            descriptor = records[0]
            if descriptor["portable_sha256"] != choice["digest"]:
                raise VersionImmutable("Installed method differs from the delegated content pin")
            prepared_items.append(PreparedSelection(capability=cap, descriptor=descriptor, choice=dict(choice)))
        return PendingSelections(
            scope=scope,
            expected_revision=grant.get("local_binding_revision", 0),
            items=tuple(prepared_items),
        )

    # Run Lead atomic selection
    if scope != "run":
        raise ScopeDenied("Only the Run Lead or a delegated module may select capabilities")
    state = capability_views.current(conn, run_id)
    prior = list(goal_plugins.catalog(conn, run_id))
    prior_by_cap = {row["capability_version"]: row for row in prior}
    for cap in needed:
        if info["is_banned"](cap):
            raise ScopeDenied(f"Current human intent forbids method {cap}")
        if cap in info["disabled"]:
            raise ScopeDenied(
                f"Method {cap} was explicitly disabled for this Run and cannot be auto-enabled",
                details={"reason": "capability_disabled", "capability": cap},
            )
        choice = info["selectable"].get(cap)
        if not choice:
            raise ScopeDenied(
                f"Capability {cap} is outside the authorized method catalog",
                details={"capability": cap},
            )
        pi_method_scope.require(conn, run_id, cap)
        provider = choice.get("provider")
        expected_digest = choice.get("digest")
        expected_provider_digest = choice.get("provider_digest")
        future_pin = capability_views._future_selection(conn, run_id, cap, provider)
        if future_pin:
            if expected_digest is not None and expected_digest != future_pin["digest"]:
                raise VersionImmutable("Requested digest differs from the verified method")
            if expected_provider_digest is not None and expected_provider_digest != future_pin["provider_digest"]:
                raise VersionImmutable("Requested digest differs from the verified provider")
            provider = future_pin["provider"]
            expected_digest = future_pin["digest"]
            expected_provider_digest = future_pin["provider_digest"]
        selected = prior_by_cap.get(cap) or capability_views.historical_method(conn, run_id, cap)
        if selected is not None:
            owner = selected.get("plugin")
            if provider and (not owner or provider != owner["id"] + "@" + owner["version"]):
                raise VersionImmutable("Selected capability already binds a different provider")
        else:
            rows, _ = goal_plugins.for_start(
                context(conn),
                [cap],
                [provider] if provider else [],
                module_catalog={"methods": True},
                required_providers={cap: expected_provider_digest},
            )
            selected = rows[0]
            if not selected.get("plugin") and cap not in shipped.MANIFESTS:
                raise ScopeDenied("Selecting a new method requires an installed package or a shipped release pin")
        if expected_digest is not None and selected["portable_sha256"] != expected_digest:
            raise VersionImmutable("Requested digest differs from installed method")
        if expected_provider_digest is not None and selected.get("plugin", {}).get("sha256") != expected_provider_digest:
            raise VersionImmutable("Installed provider differs from the package frozen for this Goal")
        prior_by_cap[cap] = selected
        prepared_items.append(
            PreparedSelection(
                capability=cap,
                descriptor=selected,
                choice=dict(choice),
                future_pin=future_pin,
            )
        )

    merged_catalog = sorted(prior_by_cap.values(), key=lambda r: r["capability_version"])
    goal_plugins.tools_for_catalog(merged_catalog)
    return PendingSelections(
        scope="run",
        expected_revision=state["revision"],
        items=tuple(prepared_items),
        lead_catalog=tuple(merged_catalog),
    )


def commit_selections(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    goal_row: sqlite3.Row,
    module: sqlite3.Row | None,
    pending: PendingSelections,
    actor: str,
    decision_ref: str | None = None,
) -> dict[str, Any]:
    """Atomically apply prepared selections inside the V6Decision SQLite transaction.

    Returns ``{"module_events": {cap: event_id}, "lead_revision": rev_or_None, "selected": [cap, ...]}``.
    """
    bans = intent.active_items(conn, run_id, intent.BAN_TYPES)
    run_disabled = explicitly_disabled_run(conn, run_id)

    if module is not None:
        grant = json.loads(module["grant_json"])
        rev = grant.get("local_binding_revision", 0)
        if rev != pending.expected_revision:
            raise StaleRevision("Local capability choices changed before adoption", details={"revision": rev, "scope": module["scope"]})
        mod_disabled = explicitly_disabled_module(conn, run_id, module["module_instance_id"])
        bindings = dict(grant.get("local_bindings", {}))
        module_events: dict[str, int] = {}
        selected_caps: list[str] = []
        for item in pending.items:
            cap = item.capability
            if intent.forbidden_capability(*cap.rsplit("@", 1), bans):
                raise ScopeDenied(f"Current human intent forbids method {cap}")
            if cap in run_disabled or cap in mod_disabled:
                raise ScopeDenied(
                    f"Method {cap} was explicitly disabled before adoption",
                    details={"reason": "capability_disabled", "capability": cap},
                )
            module_methods.require_available(conn, run_id, cap)
            if cap not in grant.get("method_options", {}):
                raise ScopeDenied(f"Method {cap} is outside this module's delegated choices")
            if cap in bindings:
                module_events[cap] = bindings[cap]
                continue
            rev += 1
            event_id = store.append_event(
                conn,
                run_id=run_id,
                actor=actor,
                kind=module_methods.EVENT,
                subject_kind="module",
                subject_id=module["module_instance_id"],
                payload={
                    "action": "enable",
                    "method": cap,
                    "revision": rev,
                    "descriptor": item.descriptor,
                    "atomic_decision": True,
                    "atomic_selection": True,
                    **({"decision_ref": decision_ref} if decision_ref else {}),
                },
            )
            bindings[cap] = event_id
            module_events[cap] = event_id
            selected_caps.append(cap)
        grant.update(local_bindings=bindings, local_binding_revision=rev)
        conn.execute(
            "UPDATE v62_modules SET grant_json=? WHERE module_instance_id=?",
            (store._j(grant), module["module_instance_id"]),
        )
        return {"module_events": module_events, "lead_revision": None, "selected": selected_caps}

    # Run Lead commit
    actual = capability_views.current(conn, run_id)
    if actual["revision"] != pending.expected_revision:
        raise StaleRevision("Concurrent capability selection before adoption", details=actual)
    active = dict(actual["active"])
    prior_by_cap = {row["capability_version"]: row for row in goal_plugins.catalog(conn, run_id)}
    rev = actual["revision"]
    selected_caps = []
    for item in pending.items:
        cap = item.capability
        if intent.forbidden_capability(*cap.rsplit("@", 1), bans):
            raise ScopeDenied(f"Current human intent forbids method {cap}")
        if cap in run_disabled:
            raise ScopeDenied(
                f"Method {cap} was explicitly disabled for this Run",
                details={"reason": "capability_disabled", "capability": cap},
            )
        pi_method_scope.require(conn, run_id, cap)
        if item.future_pin:
            capability_views.save_pins(conn, run_id, [item.future_pin])
        if cap in active:
            continue
        active[cap] = item.descriptor["portable_sha256"]
        prior_by_cap[cap] = item.descriptor
        merged = sorted(prior_by_cap.values(), key=lambda r: r["capability_version"])
        rev += 1
        answer = {
            "revision": rev,
            "active": dict(active),
            "digest": ids.sha256_of_obj({"active": active, "catalog": merged}),
        }
        conn.execute("UPDATE v6_goals SET capabilities_json=? WHERE run_id=?", (store._j(active), run_id))
        store.append_event(
            conn,
            run_id=run_id,
            kind=capability_views.EVENT,
            actor=actor,
            subject_kind="capability",
            subject_id=cap,
            payload={
                **answer,
                "goal_version": goal_row["goal_version"],
                "enabled": cap,
                "disabled": None,
                "catalog": merged,
                "atomic_decision": True,
                "atomic_selection": True,
                **({"decision_ref": decision_ref} if decision_ref else {}),
            },
        )
        from . import capability_wait
        capability_wait.refresh(conn, run_id)
        selected_caps.append(cap)
    return {"module_events": {}, "lead_revision": rev, "selected": selected_caps}
