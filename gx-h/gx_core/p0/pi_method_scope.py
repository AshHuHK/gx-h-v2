"""Run-scoped method authority: policy-versioned working_plan (v2.5+) and legacy pi_method_scope (v1).

Under ``gx.working_plan/1`` (default for new research Runs):
- There is NO opening clause-approval gate; Lead may immediately inspect the catalog,
  read materials, choose methods, and dispatch authorized work on Turn 1.
- Available capabilities are bounded ONLY by station config and explicit deterministic PI
  restrictions (``goal_config.disabled_capabilities`` / ``paused_capabilities``, active PI
  Intent bans, or explicit Run-level disables).
- Lead statements such as ``unclear``, ``phase``, ``preference``, ``defer``, or ``avoid``
  update a revisable ``working_plan`` and NEVER permanently shrink ``allowed_methods``.
  If Lead later selects or dispatches a method previously marked deferred/avoid/unclear,
  GX proceeds immediately and attaches a single non-blocking advisory note.

Under ``gx.method_scope/1`` (legacy policy for archived Runs and explicit historical tests):
- Preserves the exact historical opening interpretation and hard clause filtering semantics.
"""
import json

from .. import config
from ..domain import clock, ids
from ..errors import SchemaInvalid, ScopeDenied, StaleRevision
from ..persistence import store
from . import harness_policy

EVENT = "research.pi.method_scope"
WORKING_PLAN_EVENT = "research.working_plan.updated"

POLICY_LEGACY = "gx.method_scope/1"
POLICY_WORKING_PLAN = "gx.working_plan/1"
POLICIES = (POLICY_WORKING_PLAN, POLICY_LEGACY)

KINDS = ("only", "exclude", "phase", "preference", "unclear", "release")
HARD = {"only", "exclude", "unclear"}
WORKING_PLAN_KINDS = ("phase", "preference", "defer", "avoid", "unclear", "note")
ADVISORY_KINDS = frozenset({"defer", "avoid", "unclear", "exclude"})

FIELD = {
    "type": "array",
    "description": (
        "Interpret the current PI Goal during your opening overview. Read the full Goal if clipped. "
        "Supply [] if it has no method restrictions or preferences. Quote only the PI's own words. "
        "only/exclude are explicit whole-study boundaries, phase is ordering, preference is advisory. "
        "unclear holds just its targets. A quoted author's position is not a PI instruction. "
        "Targets are listed collection names or exact method@version. On a new PI Goal use release "
        "with inherited clause IDs only where the new PI wording explicitly permits relaxation."
    ),
    "items": {
        "type": "object", "additionalProperties": False, "required": ["kind", "quote", "targets"],
        "properties": {
            "kind": {"enum": list(KINDS)},
            "quote": {"type": "string", "minLength": 1},
            "targets": {"type": "array", "minItems": 1, "uniqueItems": True,
                        "items": {"type": "string", "minLength": 1}},
        },
    },
}

WORKING_PLAN_FIELD = {
    "type": "array",
    "description": (
        "Optional revisable research working plan entries (phase ordering, preferences, temporary defer/avoid, "
        "unclear items, or notes). Updating working_plan NEVER removes methods from allowed_methods; you may "
        "revise your plan or directly select/dispatch any authorized method later without requesting permission."
    ),
    "items": {
        "type": "object", "additionalProperties": False, "required": ["kind", "targets"],
        "properties": {
            "kind": {"enum": list(WORKING_PLAN_KINDS)},
            "targets": {"type": "array", "minItems": 1, "uniqueItems": True,
                        "items": {"type": "string", "minLength": 1}},
            "note": {"type": "string", "minLength": 1},
            "quote": {"type": "string", "minLength": 1},
        },
    },
}

# Backward-compatible optional alias for callers that still pass pi_method_scope under gx.working_plan/1.
WORKING_PLAN_ALIAS_FIELD = {
    "type": "array",
    "description": (
        "Optional backward-compatible alias for working_plan under gx.working_plan/1. Entries are recorded as "
        "revisable working_plan notes and NEVER permanently remove methods from allowed_methods."
    ),
    "items": {
        "type": "object", "additionalProperties": False, "required": ["kind", "targets"],
        "properties": {
            "kind": {"enum": list(dict.fromkeys((*KINDS, *WORKING_PLAN_KINDS)))},
            "targets": {"type": "array", "minItems": 1, "uniqueItems": True,
                        "items": {"type": "string", "minLength": 1}},
            "note": {"type": "string", "minLength": 1},
            "quote": {"type": "string", "minLength": 1},
        },
    },
}


def for_start(spec):
    """Determine the immutable Run-level method scope policy at Run admission."""
    explicit = spec.get("method_scope_policy")
    if explicit is not None:
        if explicit not in POLICIES:
            raise SchemaInvalid("method_scope_policy must be one of " + ", ".join(POLICIES))
        return explicit
    if spec.get("historical_replay"):
        return POLICY_LEGACY
    from . import capability_views
    if harness_policy.enabled(spec) and spec.get("discovery_policy") == capability_views.DISCOVERY_POLICY:
        return POLICY_WORKING_PLAN
    return POLICY_LEGACY


def policy(conn, run_id):
    """Read the Run's pinned policy version. Pre-Wave 2.5+ Runs replay as gx.method_scope/1."""
    row = conn.execute(
        "SELECT json_extract(inputs_json,'$.inputs.method_scope_policy') AS p, "
        "json_extract(inputs_json,'$.inputs.p0_spec.method_scope_policy') AS sp "
        "FROM runs WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if row is None:
        return POLICY_LEGACY
    value = row["p"] or row["sp"]
    return value if value in POLICIES else POLICY_LEGACY


def is_working_plan_policy(conn, run_id):
    return policy(conn, run_id) == POLICY_WORKING_PLAN


def freeze_groups(choices, attached, *, collections: dict | None = None):
    """Label exact station-authorized pins once, before the Lead has interpreted any wording.

    Uses the single resolved effective-collections map shared with `capability_views.freeze_scope`
    so named groups and scope expansion never diverge.
    """
    if collections is None:
        from . import capability_views
        _, collections, _ = capability_views.resolve_site_collections()
    pins = {choice["method"]: choice.get("provider") for choice in choices}
    for entry in attached:
        owner = entry.get("plugin")
        pins[entry["capability_version"]] = f'{owner["id"]}@{owner["version"]}' if owner else None
    groups = {name: sorted(ref for provider, methods in providers.items() for ref in methods
                           if ref in pins and pins[ref] == provider) for name, providers in collections.items()}
    groups["*"] = sorted(pins)
    return groups


def freeze_disabled(disabled, paused, groups):
    """Validate and expand explicit deterministic PI disabled/paused capabilities at Run start."""
    entries = []
    for field_name, raw in (("disabled_capabilities", disabled), ("paused_capabilities", paused)):
        if raw is None:
            continue
        if not isinstance(raw, list) or any(not isinstance(item, str) or not item.strip() for item in raw):
            raise SchemaInvalid(f"{field_name} must be a list of nonempty capability IDs, capability@version, or collection names")
        entries.extend(item.strip() for item in raw)
    expanded = set()
    universe = set(groups.get("*", ()))
    for entry in entries:
        if entry in groups and entry != "*":
            expanded.update(groups[entry])
        elif "@" in entry:
            expanded.add(entry)
        else:
            expanded.add(entry)
            for ref in universe:
                if ref.rpartition("@")[0] == entry:
                    expanded.add(ref)
    return sorted(expanded)


def _has_working_plan_table(conn):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_working_plans'"
    ).fetchone() is not None


def _state(conn, run_id, *, through_event=None):
    if through_event is not None:
        row = conn.execute(
            """SELECT g.goal, g.goal_version, json_extract(r.inputs_json,'$.inputs.pi_method_groups') groups,
                      json_extract(r.inputs_json,'$.inputs.method_scope_policy') scope_policy,
                      json_extract(r.inputs_json,'$.inputs.p0_spec.method_scope_policy') spec_policy,
                      json_extract(r.inputs_json,'$.inputs.pi_disabled_capabilities') pi_disabled,
                      json_extract(r.inputs_json,'$.inputs.p0_spec.disabled_capabilities') spec_disabled,
                      json_extract(r.inputs_json,'$.inputs.p0_spec.paused_capabilities') spec_paused,
                      (SELECT e.payload_json FROM events e WHERE e.run_id=g.run_id AND e.kind=?
                       AND e.event_id<=? ORDER BY e.event_id DESC LIMIT 1) record
               FROM v6_goals g JOIN runs r USING(run_id) WHERE g.run_id=?""",
            (EVENT, int(through_event), run_id),
        ).fetchone()
    else:
        row = conn.execute(
            """SELECT g.goal, g.goal_version, json_extract(r.inputs_json,'$.inputs.pi_method_groups') groups,
                      json_extract(r.inputs_json,'$.inputs.method_scope_policy') scope_policy,
                      json_extract(r.inputs_json,'$.inputs.p0_spec.method_scope_policy') spec_policy,
                      json_extract(r.inputs_json,'$.inputs.pi_disabled_capabilities') pi_disabled,
                      json_extract(r.inputs_json,'$.inputs.p0_spec.disabled_capabilities') spec_disabled,
                      json_extract(r.inputs_json,'$.inputs.p0_spec.paused_capabilities') spec_paused,
                      (SELECT e.payload_json FROM events e WHERE e.run_id=g.run_id AND e.kind=?
                       ORDER BY e.event_id DESC LIMIT 1) record
               FROM v6_goals g JOIN runs r USING(run_id) WHERE g.run_id=?""",
            (EVENT, run_id),
        ).fetchone()
    if row is None or row["groups"] is None:
        return None
    return row, json.loads(row["groups"]), json.loads(row["record"]) if row["record"] else {}


def pi_disabled_capabilities(conn, run_id, *, state=None):
    """Exact set of capabilities disabled or paused by deterministic PI configuration."""
    row = None
    groups = {}
    if state is not None:
        row, groups, _ = state
    else:
        row = conn.execute(
            "SELECT json_extract(inputs_json,'$.inputs.pi_method_groups') groups, "
            "json_extract(inputs_json,'$.inputs.pi_disabled_capabilities') pi_disabled, "
            "json_extract(inputs_json,'$.inputs.p0_spec.disabled_capabilities') spec_disabled, "
            "json_extract(inputs_json,'$.inputs.p0_spec.paused_capabilities') spec_paused "
            "FROM runs WHERE run_id=?",
            (run_id,),
        ).fetchone()
        if row and row["groups"]:
            groups = json.loads(row["groups"])
    if row is None:
        return set()
    raw = set()
    for col in ("pi_disabled", "spec_disabled", "spec_paused"):
        if row[col]:
            for item in json.loads(row[col]):
                if isinstance(item, str) and item.strip():
                    raw.add(item.strip())
    if not raw:
        return set()
    expanded = set()
    universe = set(groups.get("*", ()))
    for entry in raw:
        if entry in groups and entry != "*":
            expanded.update(groups[entry])
        elif "@" in entry:
            expanded.add(entry)
        else:
            expanded.add(entry)
            for ref in universe:
                if ref.rpartition("@")[0] == entry:
                    expanded.add(ref)
    return expanded


def _matches_disabled(method, disabled_set):
    if not disabled_set:
        return False
    if method in disabled_set:
        return True
    if "@" in method and method.rpartition("@")[0] in disabled_set:
        return True
    return False


def current_working_plan(conn, run_id, *, goal_version=None):
    """Read the Lead's current revisable working_plan for this Run/goal_version."""
    if not _has_working_plan_table(conn):
        return {"plan_version": 0, "items": []}
    if goal_version is None:
        grow = conn.execute("SELECT goal_version FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
        if grow is None:
            return {"plan_version": 0, "items": []}
        goal_version = grow["goal_version"]
    row = conn.execute(
        "SELECT plan_version, items_json, updated_by, event_id, updated_at "
        "FROM p0_working_plans WHERE run_id=? AND goal_version=?",
        (run_id, goal_version),
    ).fetchone()
    if row is None:
        return {"plan_version": 0, "items": []}
    return {
        "plan_version": row["plan_version"],
        "items": json.loads(row["items_json"]),
        "updated_by": row["updated_by"],
        "event_id": row["event_id"],
        "updated_at": row["updated_at"],
    }


def update_working_plan(conn, packet, items, identity):
    """Record or revise the Lead's non-binding working plan. Never restricts allowed_methods."""
    run_id = identity["run_id"]
    state = _state(conn, run_id)
    if state is None or packet.get("scope") != "run":
        raise ScopeDenied("Only the current Run Lead may update working_plan")
    row, groups, _ = state
    version = row["goal_version"]
    if version != packet.get("goal_version", version):
        raise StaleRevision("Read the new PI Goal before updating working_plan")
    if not isinstance(items, list):
        raise SchemaInvalid("working_plan must be a list of plan entries")
    normalized = []
    for item in items:
        if not isinstance(item, dict):
            raise SchemaInvalid("Each working_plan entry must be an object with kind and targets")
        kind = item.get("kind")
        targets = item.get("targets")
        if kind not in (*WORKING_PLAN_KINDS, *KINDS):
            raise SchemaInvalid("Unsupported working_plan kind: " + str(kind))
        if not isinstance(targets, list) or not targets or any(not isinstance(t, str) or not t.strip() for t in targets):
            raise SchemaInvalid("Each working_plan entry needs a nonempty list of target names or capability refs")
        entry = {"kind": kind, "targets": list(dict.fromkeys(t.strip() for t in targets))}
        if isinstance(item.get("note"), str) and item["note"].strip():
            entry["note"] = item["note"].strip()
        if isinstance(item.get("quote"), str) and item["quote"].strip():
            entry["quote"] = item["quote"].strip()
        normalized.append(entry)

    prev = current_working_plan(conn, run_id, goal_version=version)
    if prev["plan_version"] > 0 and prev["items"] == normalized:
        return prev
    next_version = prev["plan_version"] + 1
    now = clock.now_iso()
    event_id = store.append_event(
        conn,
        run_id=run_id,
        actor=identity["thread_id"],
        kind=WORKING_PLAN_EVENT,
        subject_kind="goal",
        subject_id=run_id,
        payload={
            "goal_version": version,
            "plan_version": next_version,
            "items": normalized,
            **{k: identity[k] for k in ("thread_id", "turn_id", "call_id") if k in identity},
        },
    )
    if _has_working_plan_table(conn):
        conn.execute(
            """INSERT INTO p0_working_plans(run_id, goal_version, plan_version, items_json, updated_by, event_id, updated_at)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(run_id, goal_version) DO UPDATE SET
                   plan_version=excluded.plan_version,
                   items_json=excluded.items_json,
                   updated_by=excluded.updated_by,
                   event_id=excluded.event_id,
                   updated_at=excluded.updated_at""",
            (run_id, version, next_version, ids.canonical_json(normalized), identity["thread_id"], event_id, now),
        )
    return {
        "plan_version": next_version,
        "items": normalized,
        "updated_by": identity["thread_id"],
        "event_id": event_id,
        "updated_at": now,
    }


def advisory_for_capabilities(conn, run_id, capabilities):
    """Return non-blocking reminders if any requested capability was previously marked defer/avoid/unclear."""
    if not capabilities or not is_working_plan_policy(conn, run_id):
        return []
    state = _state(conn, run_id)
    if state is None:
        return []
    row, groups, _ = state
    plan = current_working_plan(conn, run_id, goal_version=row["goal_version"])
    if not plan["items"]:
        return []
    advisories = []
    seen = set()
    for cap in sorted(set(capabilities)):
        cap_id = cap.rpartition("@")[0] if "@" in cap else cap
        for item in plan["items"]:
            if item.get("kind") not in ADVISORY_KINDS:
                continue
            matched = False
            for target in item.get("targets", ()):
                if target == cap or target == cap_id or cap in groups.get(target, ()):
                    matched = True
                    break
            if matched and (cap, item["kind"]) not in seen:
                seen.add((cap, item["kind"]))
                advisories.append({
                    "capability": cap,
                    "working_plan_kind": item["kind"],
                    "note": item.get("note") or item.get("quote") or "",
                    "blocking": False,
                    "message": (
                        f"Non-blocking reminder: {cap} was previously marked '{item['kind']}' in working_plan; "
                        "proceeding as authorized."
                    ),
                })
    return advisories


def ceiling(conn, run_id, *, through_event=None, goal_version=None):
    state = _state(conn, run_id, through_event=through_event)
    if state is None:
        disabled = pi_disabled_capabilities(conn, run_id)
        return None if not disabled else None
    row, groups, last = state
    active_policy = (row["scope_policy"] or row["spec_policy"]) or POLICY_LEGACY
    if active_policy == POLICY_WORKING_PLAN:
        universe = set(groups["*"])
        disabled = pi_disabled_capabilities(conn, run_id, state=state)
        if not disabled:
            return universe
        return {ref for ref in universe if not _matches_disabled(ref, disabled)}
    effective_gv = row["goal_version"] if goal_version is None else goal_version
    return set(last["allowed_methods"]) if effective_gv == last.get("goal_version") else set()


def guidance(conn, run_id):
    state = _state(conn, run_id)
    if not state:
        return []
    row, _, last = state
    active_policy = (row["scope_policy"] or row["spec_policy"]) or POLICY_LEGACY
    if active_policy == POLICY_WORKING_PLAN:
        plan = current_working_plan(conn, run_id, goal_version=row["goal_version"])
        return list(plan["items"])
    if row["goal_version"] != last.get("goal_version"):
        return []
    return [{key: c[key] for key in ("kind", "quote", "targets")}
            for c in last.get("applied", ()) if c["kind"] in ("phase", "preference")]


def require(conn, run_id, method):
    disabled = pi_disabled_capabilities(conn, run_id)
    if _matches_disabled(method, disabled):
        raise ScopeDenied(
            f"PI configuration disabled or paused method {method} for this Run.",
            details={"reason": "pi_capability_restricted", "method": method},
        )
    allowed = ceiling(conn, run_id)
    if allowed is not None and method not in allowed:
        if is_working_plan_policy(conn, run_id):
            raise ScopeDenied(
                f"Method {method} is outside this Run's station-authorized capability scope.",
                details={"reason": "pi_method_scope", "method": method},
            )
        raise ScopeDenied("This binding requires a current PI method scope that permits it. The Run Lead "
                          "interprets the PI Goal in its opening gx_query_catalog overview.",
                          details={"reason": "pi_method_scope", "method": method})


def description(conn, run_id):
    row, groups, last = _state(conn, run_id)
    active_policy = (row["scope_policy"] or row["spec_policy"]) or POLICY_LEGACY
    if active_policy == POLICY_WORKING_PLAN:
        disabled = sorted(pi_disabled_capabilities(conn, run_id, state=(row, groups, last)))
        plan = current_working_plan(conn, run_id, goal_version=row["goal_version"])
        result = {
            "policy": POLICY_WORKING_PLAN,
            "collections": sorted(groups.keys() - {"*"}),
            "goal_version": row["goal_version"],
            "status": "open",
            "working_plan": plan,
        }
        if disabled:
            result["pi_disabled_capabilities"] = disabled
        return result
    recorded = row["goal_version"] == last.get("goal_version")
    result = {"policy": POLICY_LEGACY, "collections": sorted(groups.keys() - {"*"}), "goal_version": row["goal_version"],
              "status": "recorded" if recorded else "pending"}
    if recorded and last["applied"]:
        result["clauses"] = last["applied"]
    elif not recorded:
        inherited = [c for c in last.get("applied", ()) if c["kind"] in HARD]
        if inherited:
            result["inherited"] = inherited
    return result


def record(conn, packet, clauses, identity):
    # Called only under the authenticated native-call writer, after verifying the current decision lease.
    run_id = identity["run_id"]
    state = _state(conn, run_id)
    if state is None or packet.get("scope") != "run":
        raise ScopeDenied("Only the current Run Lead may interpret an immutable PI Goal")
    row, groups, previous = state
    active_policy = (row["scope_policy"] or row["spec_policy"]) or POLICY_LEGACY
    if active_policy == POLICY_WORKING_PLAN:
        update_working_plan(conn, packet, clauses, identity)
        return
    version = row["goal_version"]
    if version != packet["goal_version"]:
        raise StaleRevision("Read the new PI Goal before interpreting its scope")
    if previous.get("goal_version") == version:
        if clauses != previous["clauses"]:
            raise ScopeDenied("The PI method scope is already fixed for this Goal version")
        return
    inherited = {c["id"]: c for c in previous.get("applied", ()) if c["kind"] in HARD}
    current = {}
    universe = set(groups["*"])
    names = groups.keys() - {"*"}
    for clause in clauses:
        kind, quote = clause["kind"], clause["quote"]
        if not quote.strip() or quote not in row["goal"]:
            raise SchemaInvalid("Each method clause needs an exact quote from the current immutable PI Goal")
        targets = set(clause["targets"])
        if kind == "release":
            if not targets <= inherited.keys():
                raise ScopeDenied("Release must reference an inherited clause from a previous PI Goal")
            for target in targets:
                del inherited[target]
            continue
        if not targets <= names | universe:
            raise SchemaInvalid("Use a frozen collection name or exact method@version",
                                details={"collections": sorted(names)})
        clause_id = "pi-method:" + ids.sha256_of_obj([run_id, version, clause])[:24]
        current[clause_id] = {**clause, "id": clause_id, "goal_version": version}
    applied = [*inherited.values(), *current.values()]
    allowed = universe.copy()
    for clause in applied:
        matches = {ref for name in clause["targets"] for ref in groups.get(name, [name])}
        if clause["kind"] == "only":
            allowed.intersection_update(matches)
        elif clause["kind"] in ("exclude", "unclear"):
            allowed.difference_update(matches)
    store.append_event(conn, run_id=run_id, actor=identity["thread_id"], kind=EVENT,
                       subject_kind="goal", subject_id=run_id,
                       payload={"goal_version": version, "objective_sha256": ids.sha256_of_obj(row["goal"]),
                                "clauses": clauses, "applied": applied, "allowed_methods": sorted(allowed),
                                **{k: identity[k] for k in ("thread_id", "turn_id", "call_id")}})
