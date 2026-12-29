"""Adopt an authenticated Scientific Lead decision and its dispatch intents atomically."""
from dataclasses import dataclass, replace
from itertools import chain
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..artifacts import ArtifactService, delivery, document_origin
from ..domain import clock, ids
from ..errors import BudgetExceeded, IdempotencyConflict, SchemaInvalid, ScopeDenied, StaleRevision
from ..persistence import store
from . import harness_policy, intent, v6_graph, v6_routes, v62_graph

INSTANCE = "gx.v6.instance"
decision_schema = v6_graph.decision_schema


class GraphAdvanced(Exception):
    """Another decision won the graph CAS. Recompile the original draft after rollback."""
    def __init__(self, plan):
        self.original = plan


def head(conn, run_id):
    row = conn.execute("SELECT version,sha256 FROM v6_graph_versions WHERE run_id=? "
                       "ORDER BY version DESC LIMIT 1", (run_id,)).fetchone()
    return dict(row) if row else None


def compatible_head(conn, run_id, task, current):
    """An immutable Lead brief can survive graph revisions owned solely by private modules of its Goal."""
    base = json.loads(task["base_json"] or "null")
    if base == current:
        return True
    first = base["version"] if base else 0
    if task["scope"] != "run" or not current or current["version"] <= first:
        return False
    return not conn.execute("""SELECT 1 FROM v6_graph_versions g
        LEFT JOIN v6_decisions d ON d.run_id=g.run_id AND d.decision_ref=g.decision_ref
        LEFT JOIN v6_decision_tasks t ON t.task_id=d.task_id
        LEFT JOIN artifacts a ON a.run_id=g.run_id AND a.artifact_ref=g.decision_ref
        WHERE g.run_id=? AND g.version>? AND g.version<=?
          AND COALESCE(a.kind, '') <> 'workspace_step'
          AND (t.scope IS NULL OR t.scope NOT LIKE 'module:%' OR t.goal_version<>?) LIMIT 1""",
        (run_id, first, current["version"], task["goal_version"])).fetchone()


def replay(conn, *, run_id, thread_id, turn_id, call_id, decision):
    """Read a committed receipt after disconnect, lease retirement, or Run closure."""
    row = conn.execute("SELECT run_id,turn_id,request_json,receipt_json FROM v6_decisions "
                       "WHERE thread_id=? AND call_id=?", (thread_id, call_id)).fetchone()
    if row is None:
        return None
    original = json.loads(row["request_json"])
    if (row["run_id"], row["turn_id"], original["draft_sha256"]) != (
            run_id, turn_id, ids.sha256_of_obj(decision)):
        raise IdempotencyConflict("A native decision call was replayed with different identity or content")
    return json.loads(row["receipt_json"])


@dataclass(frozen=True)
class Prepared:
    request: dict
    thread_id: str
    turn_id: str
    call_id: str
    manifest: object
    graph_json: str
    result_head: dict | None
    resolved_ops: list
    aliases: dict
    watches: list
    funding_pin: tuple | None
    funding_terms: tuple | None
    config_pin: tuple
    capability_pins: dict
    module_demand: dict
    module_dependencies: dict
    endpoint_inventory: tuple | None
    comparison_registration: dict | None
    selected_receipts: dict | None
    observed_close_prompt: bool | None = None
    quantity_progress: tuple | None = None
    governing_adoptions: tuple = ()
    pending_selections: object | None = None
    env_notices: tuple = ()
    requested_named_slots: tuple = ()
    routing_receipts: tuple = ()
    closeout_evidence_table: dict | None = None
    closeout_presentation_zh: bool = True
    formal_readings: tuple = ()
    formal_reading_audit: dict | None = None
    claim_lineage: dict | None = None
    claim_lineage_snapshot: dict | None = None
    precomputed_read_process_refs: frozenset | None = None
    diagnostic_help_request: dict | None = None
    prepared_recipe_defs: tuple = ()
    dropped_watches: tuple = ()


def authority(conn, *, run_id, task_id, lease_id, thread_id, turn_id):
    return _authority(conn, run_id=run_id, task_id=task_id, lease_id=lease_id,
                      thread_id=thread_id, turn_id=turn_id)[:4]


def module_authority(conn, **identity):
    """Bind module reads and decisions to the same current native turn and active grant."""
    _, task, _, _, instance = _authority(conn, **identity)
    if instance is None:
        raise ScopeDenied("This native task has no module delegation")
    return task, instance


def _authority(conn, *, run_id, task_id, lease_id, thread_id, turn_id):
    from .roots import require_binding
    root = require_binding(conn, run_id, thread_id)
    if (root["task_id"], root["lease_id"]) != (task_id, lease_id):
        raise ScopeDenied("The native callback does not own this decision task and lease")
    task = conn.execute("""SELECT dt.*,t.kind,c.event_cursor,c.snapshot_json,c.run_id AS context_run
        FROM v6_decision_tasks dt JOIN tasks t USING(task_id)
        JOIN research_contexts c USING(context_ref) WHERE dt.task_id=? AND dt.run_id=?""",
                        (task_id, run_id)).fetchone()
    if task is None or task["kind"] != "decide_revision" or task["context_run"] != run_id:
        raise ScopeDenied("This native task has no decision delegation for this Run")
    turn = conn.execute("""SELECT d.turn_id,u.terminal_status FROM p0_root_deliveries d
        LEFT JOIN p0_root_turn_usage u USING(thread_id,turn_id)
        WHERE d.run_id=? AND d.thread_id=? AND d.method='turn/start' AND d.state='acknowledged'
        ORDER BY d.rowid DESC LIMIT 1""", (run_id, thread_id)).fetchone()
    if turn is None or turn["turn_id"] != turn_id or turn["terminal_status"]:
        raise ScopeDenied("The native turn is unacknowledged, superseded, or terminal")
    goal = conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
    objective = conn.execute("SELECT version,status FROM p0_intent_versions WHERE run_id=? AND item_id='objective' "
                             "ORDER BY version DESC LIMIT 1", (run_id,)).fetchone()
    if (not goal or goal["status"] != "OPEN" or goal["goal_version"] != task["goal_version"] or
            not objective or objective["status"] != "active" or objective["version"] != task["goal_version"]):
        raise StaleRevision("The human Goal or decision delegation changed before adoption")
    module = None
    if task["scope"].startswith("module:"):
        from . import v62_modules
        module = v62_modules.require_active(conn, run_id, task["scope"])
    elif task["scope"] != "run":
        from .v6_delegation import require_grant
        require_grant(conn, run_id, task_id, task["scope"])
        branch = conn.execute("SELECT status FROM v6_branches WHERE run_id=? AND branch_id=?",
                              (run_id, task["scope"].removeprefix("branch:"))).fetchone()
        if not branch or branch[0] != "OPEN":
            raise ScopeDenied("This decision branch is no longer open")
    base = json.loads(task["base_json"]) if task["base_json"] else None
    current = head(conn, run_id)
    if module is None and not compatible_head(conn, run_id, task, current):
        raise StaleRevision("The scoped brief is based on an older graph", details={"current_head": current})
    return root, task, goal, base, module


def _input_refs(conn, task):
    from . import pi_materials, python_transform
    refs = python_transform.task_input_refs(conn, task)
    if task["scope"].startswith("module:"):
        refs.update(s["artifact_ref"] for s in pi_materials.specifications(conn, task["run_id"], task["goal_version"], task["scope"]))
    return refs


def _selected_op_input_refs(resolved_ops) -> list[str]:
    refs: list[str] = []
    for item in resolved_ops:
        spec = item["spec"]
        if spec.get("op") != "add_node":
            continue
        refs.extend(ref for ref in (spec.get("inputs") or ()) if isinstance(ref, str))
        gate = spec.get("evidence_gate")
        if isinstance(gate, dict) and isinstance(gate.get("source_ref"), str):
            refs.append(gate["source_ref"])
    return refs


def _visible(conn, task, lease_id, thread_id, turn_id, decision):
    from . import v6_claims
    rid, tid, context = task["run_id"], task["task_id"], task["context_ref"]
    refs = _input_refs(conn, task)
    refs.update(v6_claims.evaluation_refs(conn, rid, tid, lease_id, thread_id, turn_id))
    claim_refs = {ref for op in decision["ops"] for ref in op.get("claim_refs", [])}
    adopt_items = decision.get("adopt_governing_versions") or ()
    adopt_refs = {
        item["artifact_ref"]
        for item in adopt_items
        if isinstance(item, dict) and isinstance(item.get("artifact_ref"), str)
    }
    cited = set(decision["evidence_refs"]) | claim_refs | adopt_refs
    staged = set(v6_claims.staged_refs(conn, rid, tid, lease_id, context, cited))
    denied = cited - refs - staged
    if denied:
        from . import v62_reports, v62_sources
        # Evidence-tool records and exact method cards are citeable only as decision references.
        missing_citations = denied.intersection(set(decision["evidence_refs"]) | adopt_refs)
        scoped_citations = v62_sources.decision_citations(conn, task, lease_id, thread_id, turn_id, missing_citations)
        denied_citations = missing_citations - scoped_citations
        missing_ce = denied_citations.intersection(set(decision["evidence_refs"]))
        if missing_ce:
            turns = v62_sources.receipt_turns(conn, rid, thread_id, turn_id)
            ce_citations = v62_reports.received_counterevidence_citations(conn, task, thread_id, turns, missing_ce)
        else:
            ce_citations = set()
        denied_evidence = denied_citations - ce_citations
        for index, ref in enumerate(decision["evidence_refs"]):
            if ref in denied_evidence:
                raise ScopeDenied("The decision cites evidence outside its frozen context and scoped tool receipts. "
                                  "Use an evidence reference here. A delivered source#row key belongs in metric_refs.",
                                  details={"field": f"evidence_refs[{index}]"})
        for index, item in enumerate(adopt_items):
            ref = item.get("artifact_ref") if isinstance(item, dict) else None
            if ref in denied_citations:
                raise ScopeDenied("The decision adopts a governing artifact outside its frozen context and scoped tool receipts.",
                                  details={"field": f"adopt_governing_versions[{index}].artifact_ref"})
        for op_index, op in enumerate(decision["ops"]):
            for index, ref in enumerate(op.get("claim_refs", [])):
                if ref in denied:
                    raise ScopeDenied(
                        "The decision cites evidence outside its frozen context and scoped tool receipts. "
                        "Draft claims staged in a superseded task or prior lease are not inherited across tasks; "
                        "reassess against new evidence and restage with gx_stage_claim if still supported, "
                        "or cite a visible claim revision.",
                        details={"field": f"ops[{op_index}].claim_refs[{index}]"},
                    )
    for ref in claim_refs - staged:
        if not v6_claims.read_revision(conn, rid, ref):
            raise SchemaInvalid("A close_run claim reference must identify an adopted or staged claim")
    return refs


def _prepare_governing_adoptions(conn, *, run_id, task, module, decision, aliases, ops=None):
    """Validate and resolve explicit governing version adoptions + auto-record first conflict-free use."""
    from . import pi_method_scope, seat_routing

    items = decision.get("adopt_governing_versions") or ()
    auto_enabled = bool(ops) and pi_method_scope.is_working_plan_policy(conn, run_id)
    if not items and not auto_enabled:
        return ()
    if module is not None:
        default_branch = seat_routing.normalize_branch_id(module["branch_id"])
    elif task["scope"].startswith("branch:"):
        default_branch = seat_routing.normalize_branch_id(task["scope"])
    else:
        default_branch = "run"

    assets = ArtifactService(conn)
    seen_by_key = {}
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise SchemaInvalid(
                "Each adopt_governing_versions entry must be an object",
                details={"field": f"adopt_governing_versions[{idx}]"},
            )
        role = item.get("role")
        artifact_ref = item.get("artifact_ref")
        if role not in seat_routing.RESEARCH_ROLES:
            raise SchemaInvalid(
                f"Unsupported governing adoption role {role!r}; expected one of {seat_routing.RESEARCH_ROLES}",
                details={"field": f"adopt_governing_versions[{idx}].role", "role": role},
            )
        if not isinstance(artifact_ref, str) or not artifact_ref.strip():
            raise SchemaInvalid(
                "adopt_governing_versions artifact_ref must be a nonempty string",
                details={"field": f"adopt_governing_versions[{idx}].artifact_ref"},
            )
        raw_branch = item.get("branch")
        if raw_branch is not None:
            if not isinstance(raw_branch, str) or not raw_branch.strip():
                raise SchemaInvalid(
                    "adopt_governing_versions branch must be a nonempty string when supplied",
                    details={"field": f"adopt_governing_versions[{idx}].branch"},
                )
            if raw_branch.startswith("local:"):
                if raw_branch not in (aliases or {}):
                    raise SchemaInvalid(
                        f"Unknown local branch alias {raw_branch!r} in adopt_governing_versions[{idx}]",
                        details={
                            "field": f"adopt_governing_versions[{idx}].branch",
                            "reason": "unknown_branch_alias",
                            "branch": raw_branch,
                        },
                    )
                resolved_branch = aliases[raw_branch]
            else:
                resolved_branch = raw_branch
            norm_branch = seat_routing.normalize_branch_id(resolved_branch)
        else:
            norm_branch = default_branch

        if task["scope"] != "run" and norm_branch != default_branch:
            raise ScopeDenied(
                "A delegated scope may only adopt governing versions for its own branch",
                details={
                    "field": f"adopt_governing_versions[{idx}].branch",
                    "branch_id": norm_branch,
                    "allowed_branch": default_branch,
                },
            )

        art_row = conn.execute(
            "SELECT sha256 FROM artifacts WHERE artifact_ref=? AND (run_id=? OR run_id IS NULL)",
            (artifact_ref, run_id),
        ).fetchone()
        if art_row is None or not art_row["sha256"]:
            raise SchemaInvalid(
                f"Governing artifact {artifact_ref!r} does not exist in run {run_id}",
                details={
                    "field": f"adopt_governing_versions[{idx}].artifact_ref",
                    "reason": "unknown_governing_artifact",
                    "artifact_ref": artifact_ref,
                },
            )
        sha256 = art_row["sha256"]

        classified = seat_routing.classify_governing_artifact_role(conn, run_id, artifact_ref, assets=assets)
        embedded_criteria = False
        if classified != role:
            if (
                role == "evaluation_criteria"
                and classified == "target_spec"
                and seat_routing.has_embedded_evaluation_criteria(conn, run_id, artifact_ref, assets=assets)
            ):
                embedded_criteria = True
            else:
                raise SchemaInvalid(
                    f"Artifact {artifact_ref!r} (classified as {classified!r}) does not match declared governing role {role!r}",
                    details={
                        "field": f"adopt_governing_versions[{idx}]",
                        "reason": "governing_role_mismatch",
                        "declared_role": role,
                        "classified_role": classified,
                        "artifact_ref": artifact_ref,
                    },
                )

        key = (norm_branch, role)
        if key in seen_by_key:
            prev = seen_by_key[key]
            if (prev["artifact_ref"], prev["artifact_sha256"]) != (artifact_ref, sha256):
                raise SchemaInvalid(
                    f"Conflicting governing version adoption for branch {norm_branch!r} and role {role!r}: "
                    f"{prev['artifact_ref']} vs {artifact_ref}",
                    details={
                        "reason": "conflicting_governing_version_adoption",
                        "field": f"adopt_governing_versions[{idx}]",
                        "branch_id": norm_branch,
                        "role": role,
                        "artifact_refs": [prev["artifact_ref"], artifact_ref],
                        "artifact_sha256s": [prev["artifact_sha256"], sha256],
                    },
                )
            continue

        entry = {
            "branch_id": norm_branch,
            "artifact_role": role,
            "artifact_ref": artifact_ref,
            "artifact_sha256": sha256,
            "adoption_mode": "explicit",
        }
        if embedded_criteria:
            entry["embedded_in_target_spec"] = True
        seen_by_key[key] = entry

    # Auto-record first conflict-free governing spec version on actual add_node use.
    # Never silently overwrite an already-frozen different governing version on that branch.
    if auto_enabled:
        candidates_by_key = {}
        for item in ops or ():
            spec = item.get("spec") if isinstance(item, dict) else None
            if not isinstance(spec, dict) or spec.get("op") != "add_node":
                continue
            b_id = seat_routing.normalize_branch_id(spec.get("branch") or default_branch)
            for ref in spec.get("inputs") or ():
                if not isinstance(ref, str) or not ref.startswith("gxa_"):
                    continue
                role = seat_routing.classify_governing_artifact_role(conn, run_id, ref, assets=assets)
                if role not in seat_routing.RESEARCH_ROLES:
                    continue
                art_row = conn.execute(
                    "SELECT sha256 FROM artifacts WHERE artifact_ref=? AND (run_id=? OR run_id IS NULL)",
                    (ref, run_id),
                ).fetchone()
                if not art_row or not art_row["sha256"]:
                    continue
                key = (b_id, role)
                if key in seen_by_key:
                    continue
                candidates_by_key.setdefault(key, set()).add((ref, art_row["sha256"]))
        for key, ref_shas in candidates_by_key.items():
            if len(ref_shas) != 1:
                continue  # Conflicting specs in same decision: require explicit Lead decision
            b_id, role = key
            existing = conn.execute(
                "SELECT artifact_ref FROM p0_branch_adopted_versions WHERE run_id=? AND branch_id=? AND artifact_role=?",
                (run_id, b_id, role),
            ).fetchone() if seat_routing._has_table(conn, "p0_branch_adopted_versions") else None
            if existing is not None:
                continue  # Already frozen: changing a frozen governing version requires explicit Lead decision
            ref, sha256 = next(iter(ref_shas))
            seen_by_key[key] = {
                "branch_id": b_id,
                "artifact_role": role,
                "artifact_ref": ref,
                "artifact_sha256": sha256,
                "adoption_mode": "auto_first_use",
            }

    from . import design_charter
    declarations = {"target_spec": ("declared_scope", design_charter.declared_scope),
                    "research_conditions": ("declared_conditions", design_charter.declared_conditions)}
    for adoption in seen_by_key.values():
        if definition := declarations.get(adoption["artifact_role"]):
            name, project = definition
            adoption[name] = project(design_charter.read_condition_doc(assets, adoption["artifact_ref"]))
    return tuple(seen_by_key.values())


def _check_bans(conn, run_id, ops, *, references=()):
    forbidden = {cap for rule in intent.active_items(conn, run_id, intent.BAN_TYPES).values()
                 for cap in rule["value"]["forbidden_capabilities"]}
    for cap in chain((op["spec"].get("capability") for op in ops), references):
        if cap and (cap in forbidden or cap.split("@")[0] in forbidden):
            raise ScopeDenied("This capability is prohibited by current human intent")


def _capability_pins(conn, capabilities):
    pins = {}
    for capability in capabilities:
        name, version = capability.rsplit("@", 1)
        row = conn.execute("""SELECT c.manifest_sha256,a.content_sha256,a.status,a.content_artifact_ref
            FROM capabilities c JOIN assets a ON a.asset_id=c.capability_id AND a.version=c.version
            WHERE c.capability_id=? AND c.version=? AND a.kind='TOOL_ADAPTER'""", (name, version)).fetchone()
        pins[capability] = tuple(row) if row else None
    return pins


def _decision_artifact(conn, request, root, identity):
    artifacts = ArtifactService(conn)
    with NamedTemporaryFile(dir=artifacts.inbox_dir(request["run_id"]), suffix=".json", mode="w",
                            encoding="utf-8") as source:
        source.write(ids.canonical_json(request["decision"]))
        source.flush()
        params = dict(run_id=request["run_id"], task_id=root["task_id"], attempt=root["attempt"])
        ref = delivery.prepare_manifest(artifacts, **params,
                    entries=[dict(inbox_path=Path(source.name).name, kind="research_decision",
                                  media_type="application/json")], provenance=identity)
        return delivery.load_manifest(artifacts, ref, **params)


def prepare(conn, *, run_id, task_id, lease_id, thread_id, turn_id, call_id, decision):
    if conn.in_transaction:
        raise RuntimeError("Prepare the instance graph and decision original outside the writer")
    if not all(isinstance(x, str) and x.strip() for x in (run_id, task_id, lease_id, thread_id, turn_id, call_id)):
        raise ScopeDenied("The callback needs a complete native, Run, Task and Lease identity")
    identity = dict(run_id=run_id, thread_id=thread_id, turn_id=turn_id, call_id=call_id)
    saved = replay(conn, **identity, decision=decision)
    if saved is not None:
        if (saved["task_id"], saved["lease_id"]) != (task_id, lease_id):
            raise IdempotencyConflict("Replay supplied a different task or lease")
        return saved
    root, task, goal, base, module = _authority(conn, run_id=run_id, task_id=task_id, lease_id=lease_id,
                                        thread_id=thread_id, turn_id=turn_id)
    if module is not None:
        m_grant = json.loads(module["grant_json"] or "{}")
        if "gx_decide_revision" not in (m_grant.get("tools") or ()):
            raise ScopeDenied(
                "This module is read-only and has no authority to call gx_decide_revision or dispatch jobs",
                details={
                    "reason": "module_readonly_no_dispatch",
                    "module_instance_id": module["module_instance_id"],
                },
            )
    observed_prompt = None
    snapshot = json.loads(task["snapshot_json"]) if task["scope"] == "run" else {}
    quantity_study = "pi_quantity_scope" in snapshot
    requested_ops = decision.get("ops") if isinstance(decision, dict) else None
    quantity_close = quantity_study and isinstance(requested_ops, list) and any(
        isinstance(op, dict) and op.get("op") == "close_run" for op in requested_ops)
    if (isinstance(decision, dict) and (decision.get("stop_reason") in ("INSUFFICIENT_DATA", "UNREAD_EVIDENCE") or quantity_close)
            and task["scope"] == "run" and harness_policy.current(conn, run_id)):
        from . import research_closeout
        observed_prompt = research_closeout.observed_prompt(conn, run_id)
    if task["scope"] == "run":
        from . import catalog_survey
        catalog_survey.required(conn, snapshot)
    from . import atomic_select, prerequisites, python_transform, v621_policy, v623_endpoint_use
    execution = v621_policy.science_execution(conn, run_id)
    science = v621_policy.live_science(conn, run_id)
    original_decision = decision
    inventory, selected = None, None
    metrics = {}
    scope_info = None
    has_xform = False
    early_visible = _input_refs(conn, task)
    source_indices: dict[str, int] = {}
    caller_positions: dict[tuple[int, int], int] = {}
    named_inputs_map: dict[str, dict[str, str]] = {}
    node_role_orders = {}
    node_input_edges, diag_ops = {}, {}
    routing_receipts_map: dict[str, dict] = {}
    diagnostic_help_request = None
    equivalence = False
    if execution:
        from . import v624_operations, v62_native, v6_native
        wire = v62_native.evidence_tool(v6_native.DECIDE, v621_policy.VERSION)
        wire_body = wire["inputSchema"]["properties"]["decision"]
        updated = harness_policy.active(conn, run_id)
        reinterpretation = snapshot.get("harness_policy") == harness_policy.VERSION
        if updated:
            from . import pi_method_scope
            wp_policy = pi_method_scope.is_working_plan_policy(conn, run_id)
            scope_info = atomic_select.authorized_scope(conn, run_id, goal, scope=task["scope"], module=module)
            if module is not None:
                has_xform = python_transform.TOOL_NAME in json.loads(module["grant_json"]).get("tools", ())
            else:
                has_xform = task["scope"] == "run"
            if isinstance(decision, dict) and "request_diagnostic_help" in decision:
                raw_help = decision.get("request_diagnostic_help")
                if not isinstance(raw_help, dict) or not isinstance(raw_help.get("reason"), str) or not raw_help["reason"].strip():
                    raise SchemaInvalid(
                        "request_diagnostic_help must be an object with a nonempty 'reason' string",
                        details={"field": "request_diagnostic_help", "reason": "invalid_diagnostic_help"},
                    )
                diagnostic_help_request = dict(raw_help)
                decision = {k: v for k, v in decision.items() if k != "request_diagnostic_help"}
            try:
                decision = v624_operations.prepare_shorthand(
                    conn,
                    run_id,
                    decision,
                    scope_info=scope_info,
                    working_plan_policy=wp_policy,
                    named_inputs_out=named_inputs_map,
                    node_role_orders=node_role_orders,
                    node_input_edges=node_input_edges,
                    source_indices_out=source_indices, caller_positions=caller_positions, diagnostic_ops_out=diag_ops,
                )
            except SchemaInvalid as exc:
                if scope_info is not None:
                    if prerequisites.is_prerequisite_error(exc):
                        exc = prerequisites.enrich_and_record_miss(
                            conn, run_id=run_id, task=task, goal_row=goal, module=module,
                            decision=decision, error=exc, visible_refs=early_visible,
                            scope_info=scope_info, has_python_transform=has_xform, actor=thread_id,
                            source_indices=source_indices, node_input_edges=node_input_edges, diagnostic_ops=diag_ops,
                        )
                    else:
                        exc = prerequisites.pinpoint_op_field(
                            decision, exc, scope_info, original_decision=original_decision, source_indices=source_indices,
                        )
                raise exc
            from copy import deepcopy
            wire_body = (v6_routes.with_operations(wire_body, reinterpretation=reinterpretation)
                         if task["scope"] == "run" else deepcopy(wire_body))
            harness_policy.inferable_fields(wire_body)
            equivalence = (isinstance(decision, dict) and isinstance(decision.get("ops"), list)
                           and any(isinstance(op, dict) and "equivalent_to" in op for op in decision["ops"])
                           and harness_policy.current(conn, run_id))
            if equivalence:
                harness_policy.allow_equivalence(wire_body)
        issues = [] if updated else None
        if isinstance(decision, dict) and isinstance(decision.get("pi_questions"), list):
            if any(isinstance(q, dict) and "blocking" not in q for q in decision["pi_questions"]):
                decision = {
                    **decision,
                    "pi_questions": [
                        ({**q, "blocking": False} if isinstance(q, dict) and "blocking" not in q else q)
                        for q in decision["pi_questions"]
                    ],
                }
        try:
            v6_graph._shape(decision, wire_body, budget_issues=issues)
        except SchemaInvalid as exc:
            # The comparison owner still evaluates scientific intent after shape validation.
            if updated and isinstance(decision, dict) and decision.get("affected_scope") == "run":
                ops = decision.get("ops")
                if (isinstance(ops, list) and len(ops) == 1 and isinstance(ops[0], dict)
                        and ops[0].get("op") == "close_run" and decision.get("disposition")
                        and not decision.get("comparison_id")):
                    exc.message += (" For ordinary Run closure, omit top-level disposition and affected_scope. "
                                    "Keep stop_reason if it describes why the Run ended.")
            if updated and scope_info is not None:
                fixed_syntax = prerequisites.detect_field_spelling_fix(
                    decision, exc, wire_body=wire_body, visible_refs=early_visible
                )
                if fixed_syntax is not None:
                    exc.details["reason"] = "field_spelling_error"
                    exc.details["valid_syntax"] = (
                        fixed_syntax if (isinstance(fixed_syntax, dict) and "decision" in fixed_syntax)
                        else {"decision": fixed_syntax}
                    )
                    exc.retryable = True
                    exc.suggested_recovery = "Submit valid_syntax directly in gx_decide_revision."
                    raise exc
                # Inline payload attempts on an add_node with missing artifact inputs -> prerequisite receipt
                if isinstance(decision, dict) and isinstance(decision.get("ops"), list):
                    inline_ops = [
                        op for op in decision["ops"]
                        if isinstance(op, dict) and op.get("op") == "add_node" and (
                            set(op) & prerequisites._INLINE_DATA_FIELDS
                        )
                    ]
                    if inline_ops:
                        if len(inline_ops) == 1 and isinstance(inline_ops[0].get("node"), str):
                            exc.details.setdefault("node", inline_ops[0]["node"])
                        exc.details.setdefault("reason", "input_contract_mismatch")
                        exc = prerequisites.enrich_and_record_miss(
                            conn, run_id=run_id, task=task, goal_row=goal, module=module,
                            decision=decision, error=exc, visible_refs=early_visible,
                            scope_info=scope_info, has_python_transform=has_xform, actor=thread_id,
                            source_indices=source_indices, node_input_edges=node_input_edges,
                        )
                exc = prerequisites.pinpoint_op_field(
                    decision, exc, scope_info, original_decision=original_decision, source_indices=source_indices,
                )
            raise
        try:
            decision, implicit = v624_operations.normalize(
                conn,
                task,
                goal,
                decision,
                module=module,
                scope_info=scope_info,
                routing_receipts_out=routing_receipts_map,
                caller_positions=caller_positions,
            )
        except ScopeDenied:
            # An earlier wire failure is already sufficient. Do not enumerate choices outside this actor's scope.
            if issues:
                v624_operations.raise_choices(issues)
            raise
        except SchemaInvalid as exc:
            if not issues and updated and scope_info is not None and exc.details.get("reason") == "selection_required":
                if str(exc.details.get("field", "")).endswith(".inputs"):
                    exc = prerequisites.enrich_and_record_miss(
                        conn, run_id=run_id, task=task, goal_row=goal, module=module,
                        decision=decision, error=exc, visible_refs=early_visible,
                        scope_info=scope_info, has_python_transform=has_xform, actor=thread_id,
                        source_indices=source_indices,
                    )
                    raise exc
            if issues is None or exc.details.get("reason") not in {"selection_required", "branch_selection_required"}:
                if issues:
                    v624_operations.raise_choices(issues)
                raise
            issues.append(exc)
        if issues:
            if task["scope"] == "run":
                from . import v624_comparison
                delivered = v6_native.acknowledged_brief(conn, root, turn_id)
                if delivered and (choice := v624_comparison.independent_choice(conn, task, decision, delivered[0])):
                    issues.append(choice)
            v624_operations.raise_choices(issues)
        if task["scope"] == "run":
            from . import v621_metrics, v624_comparison
            metrics, received, selected = {}, {}, {}
            delivered = v6_native.acknowledged_brief(conn, root, turn_id)
            packet = delivered[0] if delivered else {}
            closing = any(op["op"] == "close_run" for op in decision["ops"])
            checks = None
            if (decision.get("metric_refs") and packet.get("comparisons")
                    and (not closing or decision.get("comparison_id") or decision.get("disposition"))):
                checks = v621_metrics.ReadingChecks()
            if decision.get("metric_refs") or closing:
                inventory = v623_endpoint_use.prepare(conn, task, metric_details=metrics, checks=checks)
                selected = v623_endpoint_use.resolve_delivered(conn, task, root, turn_id, decision, inventory,
                                                               received_metrics=received, metric_details=metrics,
                                                               checks=checks)
                if selected and closing:
                    v623_endpoint_use.verify_cross_candidate_attribution(
                        conn, run_id, decision, selected, metrics, inventory
                    )
            decision = v624_comparison.normalize(conn, task, decision, metrics, received,
                                                 packet=packet, precise=updated, selected=selected, checks=checks)
        try:
            v6_graph.validate_body(decision, measurement_branch=implicit, lead_routes=updated and task["scope"] == "run",
                                   reinterpretation=reinterpretation, equivalence=equivalence)
        except SchemaInvalid as exc:
            if scope_info is not None:
                exc = prerequisites.pinpoint_op_field(
                    decision, exc, scope_info, original_decision=original_decision, source_indices=source_indices,
                )
            raise exc
    else:
        v6_graph.validate_body(decision)
        if {"prediction", "reference_refs"}.intersection(decision.get("comparison_plan", {})):
            raise ScopeDenied("These comparison plan fields require the science execution policy")
    declared = any(key in decision for key in v623_endpoint_use.FIELDS)
    if declared and not (science and task["scope"] == "run"):
        raise ScopeDenied("Structured endpoint and comparison decisions require a V6.2.3 Run Lead")
    original = base
    if task["scope"] == "run" or module is not None:
        base = head(conn, run_id)
    if module is not None:
        v62_graph.require_operations(decision["ops"])
    if base is None:
        if module is None:
            limit = json.loads(task["snapshot_json"]).get("budget", {}).get("initial_job_limit")
        else:
            limit = conn.execute("SELECT json_extract(inputs_json,'$.inputs.p0_spec.initial_job_limit') "
                                 "FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
        if limit is not None and sum(op["op"] == "add_node" for op in decision["ops"]) > limit:
            raise BudgetExceeded(f"The first graph may commission at most {limit} Jobs")
    request = dict(schema_version="gx.v6.decision.1", run_id=run_id, decision_task_id=task_id, lease_id=lease_id,
                   scope=task["scope"], goal_version=task["goal_version"], context_ref=task["context_ref"],
                   base=base, idempotency_key="v6.decision:" + ids.sha256_of_obj([thread_id, call_id]),
                   draft_sha256=ids.sha256_of_obj(original_decision), decision=json.loads(ids.canonical_json(decision)))
    if execution:
        request.update(original_decision=json.loads(ids.canonical_json(original_decision)),
                       normalized_sha256=ids.sha256_of_obj(decision))
    refs = _visible(conn, task, lease_id, thread_id, turn_id, decision)
    if decision.get("hypothesis_relations"):
        from . import object_envelope
        norm_rels = []
        for idx_rel, rel in enumerate(decision["hypothesis_relations"]):
            f_base = f"decision.hypothesis_relations[{idx_rel}]"
            if not isinstance(rel, dict):
                raise SchemaInvalid("Each hypothesis_relation must be an object", details={"field": f_base, "reason": "invalid_parameter"})
            hid, rev = object_envelope.parse_hypothesis_ref(rel.get("hypothesis_ref"), field=f"{f_base}.hypothesis_ref")
            status, _doc = object_envelope.check_hypothesis_revision_visibility(
                conn, run_id, hid, rev, as_of_seq=task["event_cursor"], visible_refs=refs, scope=task["scope"]
            )
            if status == "unknown":
                raise SchemaInvalid(
                    f"Unknown hypothesis reference {hid}@{rev} in this Run",
                    details={"field": f"{f_base}.hypothesis_ref", "reason": "unknown_hypothesis_ref"},
                )
            if status in ("not_visible_at_cursor", "scope_denied"):
                raise ScopeDenied(
                    f"Hypothesis revision {hid}@{rev} is not visible in this decision scope",
                    details={"field": f"{f_base}.hypothesis_ref", "reason": "hypothesis_revision_not_visible"},
                )
            rel_kind = rel.get("relation")
            if rel_kind not in ("supports", "challenges", "inconclusive"):
                raise SchemaInvalid(
                    "hypothesis_relations.relation must be supports, challenges, or inconclusive",
                    details={"field": f"{f_base}.relation", "reason": "invalid_parameter"},
                )
            ev_refs = rel.get("evidence_refs")
            if not isinstance(ev_refs, list) or not ev_refs or any(not isinstance(r, str) or not r.strip() for r in ev_refs):
                raise SchemaInvalid(
                    "hypothesis_relations.evidence_refs must be a nonempty list of visible references",
                    details={"field": f"{f_base}.evidence_refs", "reason": "invalid_parameter"},
                )
            missing_ev = [r for r in ev_refs if r not in refs]
            if missing_ev:
                raise ScopeDenied(
                    f"Evidence reference(s) {missing_ev} are outside this decision scope",
                    details={"field": f"{f_base}.evidence_refs", "reason": "evidence_ref_not_visible"},
                )
            scope_txt = rel.get("scope")
            if not isinstance(scope_txt, str) or not scope_txt.strip():
                raise SchemaInvalid(
                    "hypothesis_relations.scope must be nonempty text",
                    details={"field": f"{f_base}.scope", "reason": "invalid_parameter"},
                )
            norm_rel = {
                "hypothesis_ref": f"{hid}@{rev}",
                "relation": rel_kind,
                "evidence_refs": list(dict.fromkeys(ev_refs)),
                "scope": scope_txt.strip(),
            }
            if isinstance(rel.get("note"), str) and rel["note"].strip():
                norm_rel["note"] = rel["note"].strip()
            norm_rels.append(norm_rel)
        request["decision"]["hypothesis_relations"] = norm_rels
        decision["hypothesis_relations"] = norm_rels
    if decision.get("resolved_gaps"):
        from . import v621_gaps, v621_policy
        if v621_policy.enabled(conn, run_id):
            request["gap_resolutions"] = v621_gaps.prepare(conn, task, decision)
    previous = v62_graph.graph_at(conn, run_id, base)
    allowed = json.loads(goal["capabilities_json"])
    from . import capability_views
    cap_revision = capability_views.current(conn, run_id)["revision"]
    if cap_revision:
        request["capability_view_revision"] = cap_revision
    config_pin = (goal["capabilities_json"], goal["materials_json"], cap_revision)
    if base != original:
        if equivalence:
            raise StaleRevision("Request equivalence on the current graph")
        request["original_base"] = original
        v62_graph.require_compatible(v62_graph.graph_at(conn, run_id, original), previous,
                                     module["branch_id"] if module is not None else None, decision)
    if module is not None:
        request.update(original_base=original, module_instance_id=module["module_instance_id"])
        grant = json.loads(module["grant_json"])
        if "gx_decide_revision" not in grant["tools"]:
            raise ScopeDenied("This module's grant excludes graph decisions")
        from .v62_catalog import effective_methods
        allowed = set(allowed) & effective_methods(conn, run_id, grant)
        if grant.get("local_bindings"):
            from . import module_methods
            allowed.update(row["capability_version"] for row in module_methods.catalog(conn, run_id, module["scope"]))
        config_pin = (module["grant_json"], module["snapshot_json"], module["budget_json"], cap_revision)
    caps = {op["capability"] for op in decision["ops"] if op["op"] == "add_node"}
    if any("@" not in cap for cap in caps):
        raise SchemaInvalid("A node requires a pinned capability id@version")
    if harness_policy.active(conn, run_id) and caps:
        from . import method_selection_guard
        auth_caps = set(allowed)
        if scope_info is not None:
            auth_caps |= set(scope_info.get("eligible") or ())
        method_selection_guard.enforce_decision_nodes(
            conn,
            run_id,
            decision,
            previous_graph=previous,
            authorized_caps=auth_caps,
        )
    pending_selections = None
    pending_bindings = None
    if scope_info is not None and caps:
        pending_selections = atomic_select.prepare_selections(
            conn,
            run_id=run_id,
            goal_row=goal,
            scope=task["scope"],
            module=module,
            requested_caps=caps,
            scope_info=scope_info,
        )
        if pending_selections is not None:
            pending_bindings = pending_selections.preview_bindings
            allowed = set(allowed) | set(pending_bindings)
    cap_pins = _capability_pins(conn, caps)
    module_jobs = [] if module is not None else None
    from . import v62_sources
    watch_refs = {w["subject_ref"] for w in decision.get("reconsider_when", ())
                  if w["subject_ref"].startswith("gxa_")} - refs
    watch_citations = v62_sources.decision_citations(conn, task, lease_id, thread_id, turn_id, watch_refs)
    # Resolve any unarchived dynamic candidate recipes referenced by `add_node.recipe_decision`
    # using the task's preview snapshot cursor (`snapshot_head_seq`) so prepare & preview agree.
    candidate_definitions: dict[tuple[str, str], dict] = {}
    candidate_sources: dict[tuple[str, str], str] = {}
    if any(isinstance(op, dict) and op.get("op") == "add_node" and "recipe_decision" in op for op in decision.get("ops", ())):
        from . import recipe_archive, v6_recipes
        snap_seq = json.loads(task["snapshot_json"] or "{}").get("snapshot_head_seq")
        as_of_seq = int(snap_seq) if type(snap_seq) is int else None
        for op in decision.get("ops", ()):
            if not isinstance(op, dict) or op.get("op") != "add_node" or "recipe_decision" not in op:
                continue
            marker = op["recipe_decision"]
            if not isinstance(marker, dict):
                continue
            r_ref, r_dig = marker.get("recipe"), marker.get("digest")
            if not isinstance(r_ref, str) or not isinstance(r_dig, str) or (r_ref, r_dig) in candidate_definitions:
                continue
            archived = conn.execute(
                f"SELECT 1 FROM {recipe_archive.RECORDS} WHERE reference=? AND digest=?",
                (r_ref, r_dig),
            ).fetchone()
            if archived is not None:
                continue
            cand = v6_recipes.find_visible_candidate(
                conn, run_id, reference=r_ref, digest=r_dig, as_of_seq=as_of_seq,
            )
            if cand is not None:
                candidate_definitions[(r_ref, r_dig)] = cand["definition"]
                candidate_sources[(r_ref, r_dig)] = cand["source_run"]
    dropped_watches: list[dict] = []
    try:
        graph, ops, aliases, watches = v6_graph.compile_graph(
            conn,
            request,
            previous,
            refs,
            allowed,
            module=module,
            module_jobs=module_jobs,
            pending_bindings=pending_bindings,
            watch_citations=watch_citations,
            node_role_orders=node_role_orders,
            node_input_edges=node_input_edges,
            event_cursor=task["event_cursor"],
            candidate_definitions=candidate_definitions or None,
            target_version=(base["version"] + 1 if base else 1),
            dropped_watches_out=dropped_watches,
        )
    except SchemaInvalid as exc:
        if scope_info is not None:
            if prerequisites.is_prerequisite_error(exc):
                exc = prerequisites.enrich_and_record_miss(
                    conn,
                    run_id=run_id,
                    task=task,
                    goal_row=goal,
                    module=module,
                    decision=decision,
                    error=exc,
                    visible_refs=refs,
                    scope_info=scope_info,
                    has_python_transform=has_xform,
                    actor=thread_id,
                    pending_bindings=pending_bindings,
                    source_indices=source_indices,
                    node_input_edges=node_input_edges,
                )
            else:
                exc = prerequisites.attach_non_prerequisite_syntax(
                    decision, exc, scope_info, original_decision=original_decision, source_indices=source_indices)
        raise exc
    python_transform.require_no_retracted_transforms(conn, run_id, _selected_op_input_refs(ops), recipient=thread_id)
    governing_adoptions = _prepare_governing_adoptions(
        conn, run_id=run_id, task=task, module=module, decision=decision, aliases=aliases, ops=ops
    )
    from . import design_charter
    env_notices = _probe_node_environments(
        conn, run_id, ops, pending_bindings=pending_bindings, visible_refs=refs
    )
    costs = v62_graph.job_demand(conn, run_id, module_jobs) if module_jobs else {}
    dependencies = v62_graph.dependency_pins(conn, run_id, ops) if module is not None else {}
    if costs:
        v62_graph.require_budget(conn, module, costs)
    demand = v6_graph.branch_demand(
        graph,
        ops,
        conn=conn,
        run_id=run_id,
        original_decision=original_decision,
        aliases=aliases,
    )
    _check_bans(conn, run_id, ops)
    funding = v6_graph.funding_pin(conn, run_id) if demand[1] else None
    terms = v6_graph.funding_terms(conn, run_id, demand[1]) if funding and harness_policy.current(conn, run_id) else None
    v6_graph.check_funding(conn, run_id, demand)
    manifest = _decision_artifact(conn, request, root, dict(identity, context_ref=task["context_ref"],
                                                             lease_id=lease_id, base=base))
    result = base
    if decision["mode"] == "amend":
        design_charter.freeze_branch_versions(conn, run_id, graph, ops, governing_adoptions, refs,
                                              manifest.entries[0]["artifact_ref"])
        if equivalence:
            from . import observation_equivalence
            baselines = observation_equivalence.prepare(
                conn, request, previous, graph, ops, source_indices, allowed, pending_bindings)
            reference_pins = _capability_pins(conn, baselines)
            if any(not reference_pins[cap] or reference_pins[cap][0] != digest for cap, digest in baselines.items()):
                raise StaleRevision("The reference method changed during observation matching")
            cap_pins.update(reference_pins)
        version = base["version"] + 1 if base else 1
        graph.update(run_id=run_id, version=version, parent=base, decision_ref=manifest.entries[0]["artifact_ref"])
        result = dict(version=version, sha256=ids.sha256_of_obj(graph))
    comparison = None
    if science and task["scope"] == "run":
        from . import v623_comparison
        comparison = v623_comparison.prepare(conn, task, decision)
        if inventory is None and (declared or any(op["op"] == "close_run" for op in decision["ops"])):
            inventory = v623_endpoint_use.prepare(conn, task, metric_details=metrics)
    quantity_progress = None
    if quantity_study and observed_prompt is False:
        from . import pi_quantities
        quantity_progress = pi_quantities.prepare(conn, task, metrics)
    requested_named_slots = []
    resolved_routing_receipts = []
    if any(item["spec"]["op"] == "add_node" for item in ops):
        reverse_aliases = {target: local for local, target in (aliases or {}).items()}
        for item in ops:
            spec = item["spec"]
            if spec["op"] != "add_node":
                continue
            node_id = spec["node"]
            raw_key = reverse_aliases.get(node_id, node_id)
            # One local graph alias identifies a call across every shorthand expansion,
            # including insertion of an implicit branch before the caller's operations.
            if raw_key in named_inputs_map:
                requested = {role: aliases.get(ref, ref) for role, ref in named_inputs_map[raw_key].items()}
                requested_named_slots.append((node_id, spec["capability"], requested))
            rec = routing_receipts_map.get(raw_key) or routing_receipts_map.get(node_id)
            if rec is None:
                rec = {
                    "requested_capability": spec["capability"],
                    "resolved_capability": spec["capability"],
                    "resolution_source": "explicit_pin",
                }
            resolved_routing_receipts.append((node_id, dict(rec)))
    closeout_evidence_table = None
    closeout_presentation_zh = True
    formal_readings = ()
    formal_reading_audit = None
    is_closing = any(item["spec"]["op"] == "close_run" for item in ops)
    if task["scope"] == "run" and (is_closing or decision.get("comparison_id") or comparison):
        from . import observation_equivalence
        observation_equivalence.review_decision(conn, request, graph)
    from . import v6_claims
    claim_lineage, claim_lineage_snapshot = v6_claims.prepare_lineage(
        conn,
        run_id,
        task_id,
        lease_id,
        task["context_ref"],
        decision,
        goal_version=task["goal_version"],
        closing=is_closing,
        visible_refs=refs,
    )
    precomputed_read_process_refs = None
    if is_closing:
        from . import evidence_audit_closeout, report_language, upgrade_flags, v623_endpoint_use as _v623_use
        precomputed_read_process_refs = frozenset(_v623_use.lead_read_sources(conn, task, root, decision["evidence_refs"]))
        pref = report_language.current(conn, run_id)
        if isinstance(pref, dict) and pref.get("language"):
            closeout_presentation_zh = pref["language"] == "zh"
        else:
            import re as _re
            closeout_presentation_zh = bool(_re.search(r"[\u3400-\u9fff]", str(goal["goal"] or "")))
        if upgrade_flags.evidence_table_and_async_audit(conn, run_id):
            closeout_evidence_table = evidence_audit_closeout.build_evidence_table(conn, run_id)
        if selected and inventory is not None:
            endpoints = [dict(metric_ref=ref, source_ref=proof["source_ref"], event_id=proof.get("event_id"),
                              reading=metrics[ref]) for ref, proof in selected.items()]
            formal_readings = tuple(v623_endpoint_use.build_formal_readings_from_used_endpoints(conn, run_id, endpoints))
            formal_reading_audit = v623_endpoint_use.formal_reading_summary(formal_readings, zh=closeout_presentation_zh)
    if any(item["spec"]["op"] == "add_node" for item in ops):
        extra = sorted(refs - set(json.loads(task["visible_refs_json"])))
        if extra:
            # The immutable task contains the base grant. Freeze only additional
            # same-seat grants available at adoption, before any later transforms.
            request = dict(request, binding_extra_refs=extra)
    prepared_recipe_defs = []
    if candidate_definitions:
        from . import v6_recipes
        arts = ArtifactService(conn)
        staged_keys = set()
        try:
            for item in ops:
                spec = item["spec"]
                if spec.get("op") != "add_node" or "recipe_decision" not in spec:
                    continue
                marker = spec["recipe_decision"]
                key = (marker["recipe"], marker["digest"])
                if key not in candidate_definitions or key in staged_keys:
                    continue
                staged_keys.add(key)
                defn = candidate_definitions[key]
                prep_pub = arts.stage_bytes(
                    namespace=run_id,
                    rel_path=f"adopted-recipes/{key[1]}.json",
                    kind=v6_recipes.ADOPTED_RECIPE_ARTIFACT_KIND,
                    data=ids.canonical_json(defn).encode("utf-8"),
                    run_id=run_id,
                    task_id=task_id,
                    media_type="application/json",
                    expected_sha256=key[1],
                    actor="backend",
                    origin="BACKEND",
                    provenance={
                        "recipe": key[0],
                        "digest": key[1],
                        "source_run": candidate_sources.get(key),
                    },
                )
                prepared_recipe_defs.append((key[0], key[1], prep_pub))
        except Exception:
            ArtifactService.cleanup_prepared([p for _, _, p in prepared_recipe_defs])
            raise
    return Prepared(request, thread_id, turn_id, call_id, manifest, ids.canonical_json(graph), result, ops,
                    aliases, watches, funding, terms, config_pin, cap_pins, costs, dependencies, inventory,
                    comparison, selected, observed_prompt, quantity_progress, governing_adoptions,
                    pending_selections, env_notices, tuple(requested_named_slots),
                    tuple(resolved_routing_receipts), closeout_evidence_table, closeout_presentation_zh,
                    formal_readings, formal_reading_audit, claim_lineage, claim_lineage_snapshot,
                    precomputed_read_process_refs, diagnostic_help_request, tuple(prepared_recipe_defs),
                    tuple(dropped_watches))


def _probe_node_environments(conn, run_id, ops, *, pending_bindings=None, visible_refs=()):
    """Lazily probe & register declared environments for add_node ops and collect 3-part missing notices."""
    if conn.in_transaction or not harness_policy.active(conn, run_id):
        return ()
    from ..capabilities import environments, manifest as cap_manifest, registry, science_sites
    import os

    add_nodes = [item["spec"] for item in ops if item["spec"]["op"] == "add_node"]
    if not add_nodes:
        return ()

    probed_envs = set()
    node_methods = []
    for spec in add_nodes:
        cap = spec["capability"]
        method = None
        if pending_bindings and cap in pending_bindings:
            method = pending_bindings[cap].get("manifest")
        if method is None:
            try:
                method = registry.candidate(conn, cap)["manifest"]
            except Exception:
                method = None
        if not isinstance(method, dict):
            continue
        env_id = method.get("env_id")
        if env_id and env_id not in probed_envs:
            probed_envs.add(env_id)
            science_sites.ensure_registered(conn, env_id, actor="gx-env-auto")
        node_methods.append((spec, method))

    if not node_methods:
        return ()

    ready_nodes = []
    missing_items = []
    for spec, method in node_methods:
        cap = spec["capability"]
        env_id = method.get("env_id")
        view = environments.readiness_view(conn, env_id) if env_id else {"ready": True}
        env_ok = bool(view.get("ready")) or env_id == "control-plane-python"
        env_obj = None
        if view.get("registered"):
            try:
                env_obj = environments.view(conn, env_id)
            except Exception:
                env_obj = None
        missing_weights = []
        for w in method.get("weights") or ():
            tmpl = w.get("path") if isinstance(w, dict) else w
            if not tmpl:
                continue
            try:
                path = cap_manifest.resolve_path(tmpl, env=env_obj)
                if not path.is_file() or not os.access(path, os.R_OK):
                    missing_weights.append(str(tmpl))
            except Exception:
                missing_weights.append(str(tmpl))
        missing_data = []
        for tmpl in method.get("required_data") or ():
            try:
                path = cap_manifest.resolve_path(tmpl, env=env_obj)
                if not os.access(path, os.R_OK | (os.X_OK if path.is_dir() else 0)):
                    missing_data.append(str(tmpl))
            except Exception:
                missing_data.append(str(tmpl))
        if env_ok and not missing_weights and not missing_data:
            ready_nodes.append({"node": spec["node"], "capability": cap, "env_id": env_id})
        else:
            reasons = list(view.get("probe_reasons") or view.get("reasons") or ())
            if not env_ok and not reasons:
                reasons = [f"environment {env_id!r} is not ready"]
            missing_items.append((spec, cap, env_id, view, reasons, missing_weights, missing_data))

    if not missing_items:
        return ()

    ready_envs = [
        r[0]
        for r in conn.execute("SELECT env_id FROM environments WHERE status='HEALTHY' ORDER BY env_id").fetchall()
    ]
    notices = []
    for spec, cap, env_id, view, reasons, missing_weights, missing_data in missing_items:
        notices.append(
            {
                "node": spec["node"],
                "capability": cap,
                "missing": {
                    "env_id": env_id,
                    "env_status": view.get("status") or "UNREGISTERED",
                    "reasons": reasons,
                    "missing_weights": missing_weights,
                    "missing_data": missing_data,
                },
                "available_now": {
                    "ready_envs": ready_envs,
                    "ready_sibling_nodes": ready_nodes,
                    "visible_materials_count": len(visible_refs),
                },
                "recovery_entry": (
                    "Only this dependent node will pause until its environment/assets are ready; "
                    "ready sibling nodes and other branches continue unaffected. Choose another "
                    "authorized ready method via add_node, or ask the operator to repair/register "
                    f"env {env_id!r} via `gx-p0 science-env register`."
                ),
            }
        )
    return tuple(notices)


def _revoke(conn, run_id, where, key):
    # SQL predicate is supplied by this module. Jobs already accepted keep their identity and receipts.
    conn.execute(f"UPDATE v6_nodes SET status='CANCEL_REQUESTED' WHERE run_id=? AND {where}=? "
                 "AND status IN ('PENDING','RUNNING')", (run_id, key))


def _apply_ops(conn, plan, decision_ref, module, decision_facts):
    run_id = plan.request["run_id"]
    dispatches = []
    if module is not None and any(item["spec"]["op"] == "add_node" for item in plan.resolved_ops):
        branch = v62_graph.branch_spec(module)
        conn.execute("INSERT INTO v6_branches(branch_id,run_id,decision_ref,spec_json) VALUES(?,?,?,?) "
                     "ON CONFLICT(branch_id) DO NOTHING",
                     (module["branch_id"], run_id, decision_ref, ids.canonical_json(branch)))
    # Declarations may be forward referenced in the same atomic draft.
    for item in plan.resolved_ops:
        spec = item["spec"]
        if spec["op"] == "open_branch":
            conn.execute("INSERT INTO v6_branches(branch_id,run_id,decision_ref,spec_json) VALUES(?,?,?,?)",
                         (spec["branch"], run_id, decision_ref, ids.canonical_json(spec)))
            hyp_text, href = spec.get("hypothesis"), spec.get("hypothesis_ref")
            if isinstance(hyp_text, str) and hyp_text.strip() and isinstance(href, str):
                auto_hid = v6_graph.auto_branch_hypothesis_id(run_id, spec["branch"])
                if href == f"{auto_hid}@1" and not conn.execute("SELECT 1 FROM hypotheses WHERE hypothesis_id=?", (auto_hid,)).fetchone():
                    now = clock.now_iso()
                    doc = {"schema": "gx.v6.branch_hypothesis/1", "hypothesis_id": auto_hid, "revision": 1,
                           "statement": hyp_text.strip(), "branch_id": spec["branch"], "decision_id": decision_ref,
                           "decision_ref": decision_ref, "status": "PROPOSED"}
                    conn.execute("INSERT OR IGNORE INTO hypotheses(hypothesis_id,run_id,head_revision,created_by,created_at) VALUES(?,?,1,?,?)",
                                 (auto_hid, run_id, plan.thread_id, now))
                    conn.execute("INSERT OR IGNORE INTO hypothesis_revisions(hypothesis_id,revision,parent_revision,document_json,sha256,"
                                 "author_principal,author_task_id,proposal_id,created_at) VALUES(?,1,NULL,?,?,?,?,?,?)",
                                 (auto_hid, ids.canonical_json(doc), ids.sha256_of_obj(doc), plan.thread_id,
                                  plan.request["decision_task_id"], decision_ref, now))
                    store.append_event(conn, run_id=run_id, kind="v6.branch.hypothesis_registered", actor=plan.thread_id,
                                       subject_kind="hypothesis", subject_id=auto_hid, new_revision=1,
                                       payload={"hypothesis_id": auto_hid, "revision": 1, "branch_id": spec["branch"],
                                                "decision_id": decision_ref, "schema": "gx.v6.branch_hypothesis/1"})
    for item in plan.resolved_ops:
        spec, digest = item["spec"], item["op_digest"]
        op = spec["op"]
        if op == "add_node":
            node = spec["node"]
            key = "v6.node:" + ids.sha256_of_obj([run_id, node, plan.result_head["sha256"]])
            conn.execute("INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,"
                         "spec_json,operation_key) VALUES(?,?,?,?,?,?,?)",
                         (node, run_id, spec["branch"], plan.result_head["version"], decision_ref,
                          ids.canonical_json(spec), key))
            dispatch = dict(run_id=run_id, node_id=node, branch=spec["branch"], operation_key=key,
                            decision_ref=decision_ref, op_digest=digest)
            store.enqueue_outbox(conn, topic="v6.node", idempotency_key=key, payload=dispatch)
            dispatches.append(dispatch)
        elif op == "cancel_node":
            v6_graph.require_cancellable(conn, run_id, spec["node"])
            _revoke(conn, run_id, "node_id", spec["node"])
            store.append_event(conn, run_id=run_id, kind="v6.node.cancel_requested", actor=plan.thread_id,
                subject_kind="node", subject_id=spec["node"], new_state="CANCEL_REQUESTED",
                payload=dict(decision_id=decision_ref, op_digest=digest))
        elif op in v6_routes.OPERATIONS:
            v6_routes.record(conn, plan, item, decision_ref)
        elif op == "stop_branch":
            conn.execute("UPDATE v6_branches SET status='STOPPING',stop_decision_ref=?,stop_op_digest=? "
                         "WHERE run_id=? AND branch_id=?",
                         (decision_ref, digest, run_id, spec["branch"]))
            store.append_event(conn, run_id=run_id, kind="v6.branch.stop_requested", actor=plan.thread_id,
                subject_kind="branch", subject_id=spec["branch"], prev_state="OPEN", new_state="STOPPING",
                payload=dict(decision_id=decision_ref, op_digest=digest))
            _revoke(conn, run_id, "branch_id", spec["branch"])
        elif op == "close_run":
            conn.execute("UPDATE v6_goals SET status='CLOSING',stop_decision_ref=?,stop_op_digest=? WHERE run_id=?",
                         (decision_ref, digest, run_id))
            store.append_event(conn, run_id=run_id, kind="v6.run.close_requested", actor=plan.thread_id,
                subject_kind="run", subject_id=run_id, prev_state="OPEN", new_state="CLOSING",
                payload=dict(decision_id=decision_ref, op_digest=digest, **decision_facts))
            _revoke(conn, run_id, "run_id", run_id)
    return dispatches


def accept_product(conn, root, content_sha256, product_ref):
    """Accept one native research product and retire just its short task/lease."""
    task_id = root["task_id"]
    states = ["SUBMITTED", "VALIDATING", "ACCEPTED"]
    if root["task_status"] == "CLAIMED":
        states.insert(0, "RUNNING")
    submission_id = ids.new_id("submission")
    conn.execute("""INSERT INTO submissions(submission_id,task_id,lease_id,attempt,brief_sha256,
        content_sha256,artifact_refs_json,accepted_count,result,created_at)
        VALUES(?,?,?,?,?,?,?,1,'ACCEPTED',?)""",
        (submission_id, task_id, root["lease_id"], root["attempt"], ids.sha256_of_obj(root["brief"]),
         content_sha256, ids.canonical_json([product_ref]), clock.now_iso()))
    for state in states:
        store.transition(conn, machine="task", subject_id=task_id, to_state=state, actor="v6.decision",
                         bump=False, reason="Scoped native research product accepted",
                         extra_updates={"owner": None, "lease_id": None} if state == "ACCEPTED" else None,
                         payload=dict(decision_ref=product_ref, submission_id=submission_id))
    store.release_lease(conn, root["lease_id"])
    return submission_id


def _own_close_reviews(conn, task, root, turn_id, decision):
    """A plain close can account for its own newly delivered untargeted reviews."""
    from . import v6_goal, v62_sources, v621_policy
    if (task["scope"] != "run" or not v621_policy.science_execution(conn, task["run_id"])
            or decision.get("convergence") is not None or decision.get("resolved_gaps")):
        return set()
    rid, cursor = task["run_id"], task["event_cursor"]
    turns = v62_sources.receipt_turns(conn, rid, root["thread_id"], turn_id)
    refs = set()
    for event in v6_goal._events(conn, rid, cursor):
        if event["kind"] != "v62.source.reviewed":
            return set()
        payload = store.loads(event, "payload_json")
        if ("target_claim_ref" not in payload or payload["target_claim_ref"] is not None
                or payload.get("scope") != "run" or payload.get("review_turn_id") not in turns):
            return set()
        refs.add(event["subject_id"])
    # A Job may already have changed while its node settlement has yet to be published.
    if not refs or conn.execute("SELECT 1 FROM events WHERE run_id=? AND event_id>? AND "
                                "kind IN ('job.created','job.transition') LIMIT 1", (rid, cursor)).fetchone():
        return set()
    returned = v62_sources.decision_citations(conn, task, root["lease_id"], root["thread_id"], turn_id, refs)
    return refs if refs == returned else set()


def _require_close_context(conn, run_id, task, root, turn_id, decision):
    # Early watches and sealed rounds are the only ways a module report enters a Run brief.
    # A report may already exist even while its commissioning Lead keeps the round unsealed.
    # Pure read-only diagnostic seats and ordinary L2 consultation workers do NOT block closeout
    # unless their report contains substantive counterevidence not yet delivered to Run Lead.
    from . import module_hierarchy, v621_goal_scope
    version = v621_goal_scope.active(conn, run_id)
    unseen_rows = conn.execute("""
        SELECT m.*, r.report_ref FROM v62_modules m JOIN v62_module_reports r USING(module_instance_id)
        WHERE m.run_id=? AND (? IS NULL OR m.goal_version=?) AND NOT EXISTS (
            SELECT 1 FROM v62_module_wakes w JOIN events e USING(event_id), json_each(e.payload_json,'$.module_instance_ids') member
            WHERE w.run_id=m.run_id AND w.round=m.round AND w.event_id<=? AND member.value=m.module_instance_id
        ) ORDER BY m.rowid""", (run_id, version, version, task["event_cursor"])).fetchall()
    unseen_module_ids = []
    for urow in unseen_rows:
        if module_hierarchy.exempt_from_run_closeout(conn, run_id, urow, report_ref=urow["report_ref"]):
            continue
        parent_mid = module_hierarchy.parent_of(conn, urow["module_instance_id"])
        if parent_mid is not None:
            parent_seen = conn.execute("""
                SELECT r.receipt_json FROM v62_module_reports r
                JOIN v62_modules pm USING(run_id, module_instance_id)
                WHERE r.run_id=? AND r.module_instance_id=?
                  AND EXISTS (
                      SELECT 1 FROM v62_module_wakes w JOIN events e USING(event_id),
                               json_each(e.payload_json,'$.module_instance_ids') member
                      WHERE w.run_id=pm.run_id AND w.round=pm.round AND w.event_id<=?
                        AND member.value=pm.module_instance_id
                  ) LIMIT 1""", (run_id, parent_mid, task["event_cursor"])).fetchone()
            if parent_seen is not None:
                prec = json.loads(parent_seen["receipt_json"])
                child_has_ce = module_hierarchy.report_has_counterevidence(conn, run_id, urow["report_ref"])
                if urow["report_ref"] in (prec.get("source_refs") or ()) and (
                    not child_has_ce or prec.get("has_counterevidence")
                ):
                    continue
        unseen_module_ids.append(urow["module_instance_id"])
    from . import v62_reports
    items = v62_reports.substantive_counterevidence(conn, run_id, scope="run", goal_version=task["goal_version"])
    pending = v62_reports.undelivered_corrections(conn, run_id, "run", task["goal_version"], items)
    open_mods = [
        r["module_instance_id"] for r in conn.execute(
            "SELECT * FROM v62_modules WHERE run_id=? AND status='OPEN' "
            "AND (? IS NULL OR goal_version=?) ORDER BY rowid", (run_id, version, version)
        ).fetchall()
        if not module_hierarchy.exempt_from_run_closeout(conn, run_id, r)
    ]
    # Collect ALL currently pending closeout blockers in one pass so Lead never plays whack-a-mole
    # across 3 serial gx_close_run refusals while preserving the exact primary exception semantics.
    all_blockers: list[dict[str, Any]] = []
    if unseen_module_ids:
        all_blockers.append({"reason": "unseen_module_report", "module_instance_ids": unseen_module_ids})
    if pending:
        all_blockers.append({
            "reason": "unseen_counterevidence",
            "count": len(pending),
            "items": [
                {k: it[k] for k in ("version", "fingerprint", "source_refs", "flag_ref", "report_ref") if k in it}
                for it in pending[:5]
            ],
        })
    if open_mods:
        all_blockers.append({"reason": "open_modules_pending", "open_module_ids": open_mods})

    if unseen_module_ids:
        details = {"reason": "unseen_module_report", "module_instance_id": unseen_module_ids[0],
                   "brief_cursor": task["event_cursor"]}
        if len(all_blockers) > 1:
            details["all_blockers"] = all_blockers
        raise StaleRevision("A completed module report needs a fresh Lead decision before closure",
                            details=details)
    if pending:
        item = pending[0]
        details = {"reason": "unseen_counterevidence", "version": item["version"],
                   "fingerprint": item["fingerprint"], "source_refs": item["source_refs"],
                   "brief_cursor": task["event_cursor"],
                   **{k: item[k] for k in ("flag_ref", "report_ref") if k in item}}
        if len(all_blockers) > 1:
            details["all_blockers"] = all_blockers
        err = StaleRevision(
            "A substantive correction needs to reach the deciding Lead before closure",
            details=details,
        )
        err.suggested_recovery = (
            "Read the named flag_ref or report_ref through gx_read_artifact, completing all pages. "
            "Reconsider the conclusion after confirmed delivery, then submit a revised decision with a new call ID."
        )
        raise err
    if open_mods:
        details = {"reason": "open_modules_pending", "open_module_ids": open_mods}
        if len(all_blockers) > 1:
            details["all_blockers"] = all_blockers
        raise ScopeDenied(
            "Collect pending module reports or explicitly cancel their delegations before closure",
            details=details,
        )
    from . import v621_policy, v62_rounds, v6_native
    if v621_policy.current(conn, run_id):
        delivered = v6_native.acknowledged_brief(conn, root, turn_id)
        if delivered is None:
            raise ScopeDenied("Closing requires an acknowledged research brief on the deciding Lead thread")
        packet, native_receipt = delivered
        cursor = packet["trigger"]["through_cursor"]
        if (packet["run_id"], packet["goal_version"], cursor) != (run_id, version, task["event_cursor"]):
            raise ScopeDenied("The delivered research brief and current Goal decision context disagree")
        vis_refs = json.loads(task["visible_refs_json"] or "[]")
        from . import pools as _pools_close
        root_dict = dict(root)
        root_pool = root_dict.get("pool_id") or (
            _pools_close.pool_for_provider(root_dict.get("provider")) if root_dict.get("provider") else None
        )
        late = v62_rounds.late_evidence(
            conn,
            run_id,
            cursor,
            closing_actor=root["thread_id"],
            visible_refs=vis_refs,
            closing_task_id=task["task_id"],
            closing_lease_id=root_dict.get("lease_id"),
            closing_turn_id=turn_id,
            closing_pool_id=root_pool,
        )
        if late is not None:
            delivered_reviews = _own_close_reviews(conn, task, root, turn_id, decision)
            missing = delivered_reviews.difference(decision["evidence_refs"])
            if missing and harness_policy.current(conn, run_id):
                # Every late fact is an untargeted review already delivered to
                # this author. No external result or Job changed its premises.
                error = SchemaInvalid("The closing decision omits reviews received by this Lead.",
                    details={"reason":"uncited_own_reviews", "field":"decision.evidence_refs",
                             "uncited_review_refs":sorted(missing)})
                error.retryable = True
                error.suggested_recovery = ("Add the listed review references to decision.evidence_refs and submit "
                                            "the corrected decision with a new call ID from this Lead.")
                raise error
            if harness_policy.current(conn, run_id):
                unseen_own_fails = v62_rounds.unseen_own_workspace_failure_only(
                    conn,
                    run_id,
                    cursor,
                    closing_actor=root["thread_id"],
                    visible_refs=vis_refs,
                    closing_task_id=task["task_id"],
                    closing_lease_id=root_dict.get("lease_id"),
                    closing_turn_id=turn_id,
                    closing_pool_id=root_pool,
                )
                if unseen_own_fails:
                    error = SchemaInvalid(
                        "Your own workspace step(s) settled with non-success status after the brief; "
                        "inspect them via gx_task_context() before closing.",
                        details={
                            "reason": "unseen_own_workspace_failures",
                            "unseen_own_failures": unseen_own_fails,
                            "brief_cursor": cursor,
                        },
                    )
                    error.retryable = True
                    error.suggested_recovery = (
                        "Call gx_task_context() to receive the grouped own_terminal_workspace_steps summary, "
                        "reconsider whether any conclusion changes, and resubmit gx_close_run on this same task."
                    )
                    raise error
            if not delivered_reviews or missing:
                details = {"reason": "close_context_changed", "event_id": late, "goal_version": version,
                           "brief_cursor": cursor, "context_ref": task["context_ref"]}
                message = "New research evidence arrived after the delivered brief; reconsider before closing"
                if missing:
                    details["uncited_review_refs"] = sorted(missing)
                    message += ". The refreshed Lead can cite the listed review refs in decision.evidence_refs"
                raise StaleRevision(message, details=details)
        return {"brief_cursor": cursor, "goal_version": version, "context_ref": task["context_ref"],
                "brief_sha256": native_receipt["text_sha256"], "brief_delivery": native_receipt["event_id"],
                "brief_turn": native_receipt["turn_id"], "closing_turn": turn_id}
    return None


def _record_decision_handoffs_and_versions(
    conn,
    *,
    run_id,
    task,
    module,
    plan,
    decision,
    decision_ref,
    event_id,
    claims,
):
    from . import seat_routing

    decision_refs = list(decision.get("evidence_refs", ()))
    for item in plan.resolved_ops:
        spec = item.get("spec") or {}
        for extra_ref in spec.get("evidence_refs") or ():
            if isinstance(extra_ref, str) and extra_ref:
                decision_refs.append(extra_ref)

    if task["scope"] == "run":
        adopted_reports = seat_routing.record_lead_adopted(
            conn,
            run_id,
            decision_refs,
            decision_ref=decision_ref,
            event_id=event_id,
            thread_id=plan.thread_id,
            turn_id=plan.turn_id,
            task_id=task["task_id"],
            call_id=plan.call_id,
        )
        if adopted_reports:
            recorded_action = False
            for item in plan.resolved_ops:
                spec = item.get("spec") or {}
                op = spec.get("op")
                action_kind = None
                action_ref = None
                detail = {"op": op}
                if op == "open_module":
                    action_kind = "module_opened"
                    action_ref = spec.get("module_instance_id") or spec.get("module_id") or decision_ref
                elif op == "bind_intent" and spec.get("module_instance_id"):
                    action_kind = "module_opened"
                    action_ref = spec["module_instance_id"]
                    detail["intent"] = spec.get("intent")
                elif op == "run_job":
                    action_kind = "job_admitted"
                    action_ref = spec.get("job_id") or spec.get("node") or decision_ref
                elif op == "add_node":
                    action_kind = "branch_revision"
                    action_ref = spec.get("node") or decision_ref
                    detail.update(branch=spec.get("branch"), capability=spec.get("capability"))
                elif op in ("open_branch", "revise_branch"):
                    action_kind = "branch_revision"
                    action_ref = spec.get("branch") or decision_ref
                elif op == "cancel_node":
                    action_kind = "branch_revision"
                    action_ref = spec.get("node") or decision_ref
                elif op == "stop_branch":
                    action_kind = "decision_stop"
                    action_ref = spec.get("branch") or decision_ref
                    if spec.get("reason"):
                        detail["reason"] = spec["reason"]
                elif op == "close_run":
                    action_kind = "decision_stop"
                    action_ref = run_id
                    if decision.get("stop_reason") or spec.get("reason"):
                        detail["reason"] = decision.get("stop_reason") or spec.get("reason")
                elif op in v6_routes.OPERATIONS:
                    action_kind = "branch_revision"
                    action_ref = spec.get("intent") or decision_ref
                if action_kind and action_ref:
                    seat_routing.record_action_materialized(
                        conn,
                        run_id,
                        adopted_reports,
                        decision_ref=decision_ref,
                        action_kind=action_kind,
                        action_ref=str(action_ref),
                        event_ref=event_id,
                        thread_id=plan.thread_id,
                        turn_id=plan.turn_id,
                        task_id=task["task_id"],
                        call_id=plan.call_id,
                        detail=detail,
                    )
                    recorded_action = True

            disposition = str(decision.get("disposition") or "").strip().upper()
            if disposition:
                disp_kind = {
                    "STOP": "decision_stop",
                    "CHANGE": "branch_revision",
                    "MAINTAIN": "decision_keep_unknown",
                    "REJECT": "decision_reject",
                    "FALSIFIED": "decision_reject",
                }.get(disposition)
                if disp_kind:
                    seat_routing.record_action_materialized(
                        conn,
                        run_id,
                        adopted_reports,
                        decision_ref=decision_ref,
                        action_kind=disp_kind,
                        action_ref=str(decision.get("comparison_id") or decision_ref),
                        event_ref=event_id,
                        thread_id=plan.thread_id,
                        turn_id=plan.turn_id,
                        task_id=task["task_id"],
                        call_id=plan.call_id,
                        detail={"disposition": disposition},
                    )
                    recorded_action = True

            for claim in claims or ():
                if not isinstance(claim, dict):
                    continue
                status_text = str(claim.get("status") or claim.get("disposition") or claim.get("level") or "").lower()
                if any(tok in status_text for tok in ("reject", "falsif", "refut")):
                    cid = claim.get("claim_revision_id") or claim.get("claim_id") or decision_ref
                    seat_routing.record_action_materialized(
                        conn,
                        run_id,
                        adopted_reports,
                        decision_ref=decision_ref,
                        action_kind="decision_reject",
                        action_ref=str(cid),
                        event_ref=event_id,
                        thread_id=plan.thread_id,
                        turn_id=plan.turn_id,
                        task_id=task["task_id"],
                        call_id=plan.call_id,
                        detail={"claim_status": status_text},
                    )
                    recorded_action = True

            if not recorded_action and decision.get("mode") == "maintain" and decision.get("rationale"):
                seat_routing.record_action_materialized(
                    conn,
                    run_id,
                    adopted_reports,
                    decision_ref=decision_ref,
                    action_kind="decision_keep_unknown",
                    action_ref=decision_ref,
                    event_ref=event_id,
                    thread_id=plan.thread_id,
                    turn_id=plan.turn_id,
                    task_id=task["task_id"],
                    call_id=plan.call_id,
                    detail={"mode": "maintain"},
                )

    # Persist ONLY explicitly declared governing version adoptions (adopt_governing_versions).
    # Ordinary evidence_refs citations for comparison/discussion and add_node inputs NEVER mutate
    # p0_branch_adopted_versions implicitly.
    explicit_adoptions = getattr(plan, "governing_adoptions", None)
    if not explicit_adoptions and decision.get("adopt_governing_versions"):
        explicit_adoptions = _prepare_governing_adoptions(
            conn,
            run_id=run_id,
            task=task,
            module=module,
            decision=decision,
            aliases=getattr(plan, "aliases", None) or {},
        )
    if explicit_adoptions:
        seat_routing.record_explicit_governing_adoptions(
            conn,
            run_id,
            decision_ref=decision_ref,
            event_id=event_id,
            actor=plan.thread_id,
            adoptions=explicit_adoptions,
        )


def _classify_failed_job(conn, run_id, node_row):
    """Distinguish technical/runtime job failures from verified scientific exclusions."""
    job_id = node_row["job_id"]
    node_id = node_row["node_id"]
    reason_code = None
    summary = None
    scientific_exclusion = False

    if job_id:
        jrow = conn.execute(
            "SELECT status, outcome_json FROM jobs WHERE run_id=? AND job_id=?",
            (run_id, job_id),
        ).fetchone()
        if jrow is not None and jrow["outcome_json"]:
            try:
                outcome = json.loads(jrow["outcome_json"])
            except Exception:
                outcome = {}
            if isinstance(outcome, dict):
                failure = outcome.get("failure") if isinstance(outcome.get("failure"), dict) else {}
                detail = failure.get("decision_detail") if isinstance(failure.get("decision_detail"), dict) else {}
                if detail.get("scientific_exclusion") is True or failure.get("kind") == "scientific_negative":
                    scientific_exclusion = True
                reason_code = (
                    detail.get("reason_code")
                    or failure.get("reason_code")
                    or failure.get("code")
                    or failure.get("observed")
                    or outcome.get("error_code")
                )
                summary = detail.get("summary") or failure.get("message") or failure.get("summary")

    settled = conn.execute(
        "SELECT payload_json FROM events WHERE run_id=? AND subject_kind='node' AND subject_id=? "
        "AND kind='v6.node.settled' AND new_state='FAILED' ORDER BY event_id DESC LIMIT 1",
        (run_id, node_id),
    ).fetchone()
    if settled is not None:
        try:
            sp = json.loads(settled["payload_json"])
        except Exception:
            sp = {}
        if isinstance(sp, dict):
            finfo = sp.get("failure") if isinstance(sp.get("failure"), dict) else {}
            if finfo.get("scientific_exclusion") is True or finfo.get("kind") == "scientific_negative":
                scientific_exclusion = True
            reason_code = reason_code or finfo.get("reason_code") or finfo.get("code") or sp.get("reason")
            summary = summary or finfo.get("summary") or finfo.get("message")

    is_technical = not scientific_exclusion
    return {
        "node_id": node_id,
        "job_id": job_id,
        "capability": node_row["cap"],
        "is_technical_failure": bool(is_technical),
        "reason_code": str(reason_code or "runtime_failure"),
        **({"summary": str(summary)} if summary else {}),
    }


def _build_closeout_evidence_record(conn, run_id, task, decision, close_context, *, wp_close, adopted_claims=()):
    """Build a structured closeout record separating execution, scientific verification, and claim maturity."""
    node_rows = conn.execute(
        "SELECT node_id, status, job_id, result_ref, json_extract(spec_json,'$.capability') AS cap "
        "FROM v6_nodes WHERE run_id=? ORDER BY rowid",
        (run_id,),
    ).fetchall()
    executed_jobs = [r for r in node_rows if r["job_id"] is not None]
    job_statuses = {}
    if executed_jobs:
        jids = [r["job_id"] for r in executed_jobs if r["job_id"]]
        if jids:
            for jrow in conn.execute(
                "SELECT job_id, status FROM jobs WHERE run_id=? AND job_id IN (SELECT value FROM json_each(?))",
                (run_id, ids.canonical_json(jids)),
            ).fetchall():
                job_statuses[jrow["job_id"]] = str(jrow["status"] or "").upper()
    succeeded_jobs = [r for r in executed_jobs if r["status"] in ("SUCCEEDED", "REUSED")]
    failed_jobs = [
        r for r in executed_jobs
        if r["status"] == "FAILED" and job_statuses.get(r["job_id"], "FAILED") not in ("CANCELLED", "CANCELED", "WITHDRAWN")
    ]
    cancelled_or_withdrawn_jobs = [
        r for r in executed_jobs
        if r not in succeeded_jobs and r not in failed_jobs
    ]
    unexecuted_scheduled = [
        {"node_id": r["node_id"], "capability": r["cap"], "status": r["status"],
         **({"job_id": r["job_id"]} if r["job_id"] else {})}
        for r in node_rows
        if (
            (r["job_id"] is None and r["status"] in ("PENDING", "FAILED", "CANCEL_REQUESTED", "CANCELLED", "BLOCKED"))
            or r in cancelled_or_withdrawn_jobs
        )
    ]
    failed_classifications = [_classify_failed_job(conn, run_id, r) for r in failed_jobs]
    technical_failures = [c for c in failed_classifications if c["is_technical_failure"]]
    scientific_negatives = [c for c in failed_classifications if not c["is_technical_failure"]]
    completed_jobs_count = len(succeeded_jobs) + len(failed_jobs)

    cited_refs = list(dict.fromkeys(decision.get("evidence_refs") or ()))
    read_sources_count = int(
        conn.execute(
            "SELECT count(*) FROM events WHERE run_id=? AND kind IN ('v62.source.read','v62.source.extracted','v623.endpoints.received')",
            (run_id,),
        ).fetchone()[0]
    )
    reviewed_sources_count = int(
        conn.execute(
            "SELECT count(*) FROM events WHERE run_id=? AND kind IN ('v62.source.reviewed','v6.observation.added')",
            (run_id,),
        ).fetchone()[0]
    )
    module_reports_count = int(
        conn.execute(
            "SELECT count(*) FROM v62_module_reports WHERE run_id=?",
            (run_id,),
        ).fetchone()[0]
    )
    claims_count = int(
        conn.execute(
            "SELECT count(*) FROM events WHERE run_id=? AND kind='v6.claim.adopted'",
            (run_id,),
        ).fetchone()[0]
    )
    if adopted_claims and claims_count < len(adopted_claims):
        claims_count = len(adopted_claims)
    sci_ver_counts: dict[str, int] = {}
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_sci_verification_receipts'"
    ).fetchone():
        for vrow in conn.execute(
            "SELECT overall_scientific_verdict AS verdict, count(*) AS c FROM p0_sci_verification_receipts WHERE run_id=? GROUP BY overall_scientific_verdict",
            (run_id,),
        ).fetchall():
            sci_ver_counts[str(vrow["verdict"] or "UNKNOWN")] = int(vrow["c"])
    claim_status_counts: dict[str, int] = {}
    for cl in adopted_claims or ():
        if isinstance(cl, dict):
            mat = cl.get("maturity")
            if isinstance(mat, dict) and mat.get("stage"):
                st = str(mat["stage"])
            else:
                st = str(cl.get("status") or cl.get("level") or (mat if isinstance(mat, str) else None) or "unknown")
            claim_status_counts[st] = claim_status_counts.get(st, 0) + 1
    has_qualitative_or_lit = bool(
        cited_refs
        or read_sources_count > 0
        or reviewed_sources_count > 0
        or module_reports_count > 0
        or claims_count > 0
    )

    stop_reason = decision.get("stop_reason") or close_context.get("stop_reason")
    all_failed_technically = bool(failed_jobs) and len(technical_failures) == len(failed_jobs) and not succeeded_jobs

    if unexecuted_scheduled and not succeeded_jobs and not failed_jobs:
        # Scheduled, withdrawn, or pre-start cancelled jobs NEVER establish a scientific negative!
        execution_status = "scheduled_compute_unexecuted"
        term_class = "scheduled_compute_unexecuted"
        support_class = "literature_or_qualitative_only" if has_qualitative_or_lit else "no_executed_compute_evidence"
        sci_neg_established = False
    elif stop_reason in ("INSUFFICIENT_DATA", "UNREAD_EVIDENCE"):
        execution_status = (
            "all_jobs_failed_technically"
            if all_failed_technically
            else ("jobs_executed" if completed_jobs_count else "no_jobs_executed")
        )
        term_class = "technical_failure_unassessed" if all_failed_technically else "insufficient_evidence"
        support_class = "unassessed_technical_failure" if all_failed_technically else "insufficient_evidence"
        sci_neg_established = False
    elif all_failed_technically:
        # Pure technical failures must NEVER be misclassified as scientific negative (`executed_negative`).
        execution_status = "all_jobs_failed_technically"
        term_class = "technical_failure_unassessed"
        support_class = (
            "literature_or_qualitative_supported_with_technical_failure"
            if (has_qualitative_or_lit and stop_reason == "SCIENTIFIC_COMPLETION")
            else "unassessed_technical_failure"
        )
        sci_neg_established = False
    elif scientific_negatives and not succeeded_jobs:
        # ONLY actual completed scientific-negative evaluations may establish `scientific_negative_established=True`!
        execution_status = "jobs_failed_scientific_exclusion"
        term_class = "executed_negative"
        support_class = "executed_negative"
        sci_neg_established = True
    elif not completed_jobs_count:
        execution_status = "no_jobs_executed"
        if has_qualitative_or_lit:
            term_class = "literature_or_qualitative_supported"
            support_class = "literature_or_qualitative_supported"
        else:
            term_class = "insufficient_evidence"
            support_class = "insufficient_evidence"
        sci_neg_established = False
    else:
        execution_status = "partial_technical_failure" if technical_failures else "jobs_executed"
        term_class = "executed_supported"
        support_class = "executed_supported"
        sci_neg_established = False

    execution_summary = {
        "execution_status": execution_status,
        "executed_jobs_count": completed_jobs_count,
        "succeeded_jobs_count": len(succeeded_jobs),
        "failed_jobs_count": len(failed_jobs),
        "cancelled_or_withdrawn_jobs_count": len(cancelled_or_withdrawn_jobs),
        "technical_failure_jobs_count": len(technical_failures),
        "scientific_negative_jobs_count": len(scientific_negatives),
        "unexecuted_scheduled_nodes": unexecuted_scheduled[:10],
        **({"technical_failures": technical_failures[:10]} if technical_failures else {}),
    }
    evidence_support = {
        "support_class": support_class,
        "has_qualitative_or_literature_evidence": has_qualitative_or_lit,
        "scientific_negative_established": sci_neg_established,
        "cited_evidence_refs_count": len(cited_refs),
        "read_sources_count": read_sources_count,
        "reviewed_sources_count": reviewed_sources_count,
        "module_reports_count": module_reports_count,
        "claims_count": claims_count,
        "scientific_verification_counts": sci_ver_counts,
        "claim_status_counts": claim_status_counts,
    }
    return {
        "terminal_evidence_class": term_class,
        "stop_reason": stop_reason,
        "executed_jobs_count": len(executed_jobs),
        "succeeded_jobs_count": len(succeeded_jobs),
        "failed_jobs_count": len(failed_jobs),
        "technical_failure_jobs_count": len(technical_failures),
        "scientific_negative_jobs_count": len(scientific_negatives),
        "unexecuted_scheduled_nodes": unexecuted_scheduled[:10],
        "execution_summary": execution_summary,
        "evidence_support": evidence_support,
        "scientific_verification_summary": sci_ver_counts,
        "claim_maturity_summary": claim_status_counts,
        "non_blocking_close": bool(wp_close),
    }


def task_snapshot_audit(conn, run_id, task_id, context_ref, root=None, *, scope=None):
    """Build snapshot & native read-receipt audit fields from existing tables (zero new tables)."""
    audit = {}
    if scope is None and task_id is not None:
        trow = conn.execute(
            "SELECT scope FROM v6_decision_tasks WHERE task_id=? AND run_id=?",
            (task_id, run_id),
        ).fetchone()
        if trow:
            scope = trow["scope"]
    if context_ref is not None:
        ctx_row = conn.execute(
            "SELECT sha256, snapshot_json FROM research_contexts WHERE context_ref=? AND run_id=?",
            (context_ref, run_id),
        ).fetchone()
        if ctx_row:
            audit["context_sha256"] = ctx_row["sha256"]
            try:
                ctx_snap = json.loads(ctx_row["snapshot_json"])
            except (TypeError, ValueError):
                ctx_snap = None
            if isinstance(ctx_snap, dict) and type(ctx_snap.get("snapshot_head_seq")) is int:
                audit["snapshot_head_seq"] = ctx_snap["snapshot_head_seq"]
    if root and root.get("thread_id"):
        deliveries = [
            {"event_id": d["event_id"], "turn_id": d["turn_id"], "text_sha256": d["text_sha256"]}
            for d in conn.execute(
                """SELECT event_id, turn_id, text_sha256 FROM p0_root_deliveries
                   WHERE run_id=? AND thread_id=? AND state='acknowledged'
                   ORDER BY rowid""",
                (run_id, root["thread_id"]),
            )
        ]
        if deliveries:
            audit["confirmed_deliveries"] = deliveries
    read_receipts = []
    if task_id is not None:
        is_lead_scope = (scope == "run")
        for call_row in conn.execute(
            """SELECT c.call_id, c.turn_id, c.result_json FROM p0_root_calls c
               JOIN p0_roots r ON r.thread_id = c.thread_id
               WHERE r.run_id=? AND r.task_id=? ORDER BY c.rowid""",
            (run_id, task_id),
        ):
            try:
                body = json.loads(call_row["result_json"])
            except (TypeError, ValueError):
                continue
            if not isinstance(body, dict):
                continue
            if is_lead_scope:
                page_meta = body.get("research_topic_page")
                if isinstance(page_meta, dict) and type(page_meta.get("snapshot_head_seq")) is int:
                    read_receipts.append({
                        "kind": "lead_topic_page",
                        "call_id": call_row["call_id"],
                        "turn_id": call_row["turn_id"],
                        "snapshot_head_seq": page_meta["snapshot_head_seq"],
                        "before_topic_event": page_meta.get("before_topic_event"),
                        "topic": page_meta.get("topic"),
                        "result_sha256": ids.sha256_of_obj(body),
                    })
            else:
                sub_pages = body.get("research_topics")
                if isinstance(sub_pages, list) and sub_pages:
                    read_receipts.append({
                        "kind": "subscriber_topic_page",
                        "call_id": call_row["call_id"],
                        "turn_id": call_row["turn_id"],
                        "topics": [
                            {
                                "topic": p.get("topic"),
                                "cursor": p.get("cursor"),
                                "high_water": p.get("high_water"),
                                "has_more": bool(p.get("has_more")),
                                "entry_count": len(p.get("entries") or ()),
                            }
                            for p in sub_pages
                            if isinstance(p, dict) and isinstance(p.get("topic"), str)
                        ],
                        "result_sha256": ids.sha256_of_obj(body),
                    })
                elif (isinstance(body.get("topic"), str)
                      and isinstance(body.get("entries"), list)
                      and "cursor" in body):
                    read_receipts.append({
                        "kind": "subscriber_topic_page",
                        "call_id": call_row["call_id"],
                        "turn_id": call_row["turn_id"],
                        "topics": [{
                            "topic": body["topic"],
                            "cursor": body.get("cursor"),
                            "high_water": body.get("high_water"),
                            "has_more": bool(body.get("has_more")),
                            "entry_count": len(body["entries"]),
                        }],
                        "result_sha256": ids.sha256_of_obj(body),
                    })
    if read_receipts:
        audit["additional_read_receipts"] = read_receipts
    return audit


def commit(conn, plan):
    """Fence the prepared result and write only durable identities, receipts and dispatch intents."""
    from . import v6_claims
    if isinstance(plan, dict):  # Historical receipt returned by prepare.
        return plan
    staged_recipe_pubs = [prep for _, _, prep in getattr(plan, "prepared_recipe_defs", ())]
    try:
        return _commit_prepared(conn, plan, v6_claims)
    finally:
        if staged_recipe_pubs:
            ArtifactService.cleanup_prepared(staged_recipe_pubs)


def _commit_prepared(conn, plan, v6_claims):
    request = plan.request
    run_id, task_id, lease_id = request["run_id"], request["decision_task_id"], request["lease_id"]
    with store.transaction(conn, transaction_owner="V6Decision", operation="adopt_revision", run_id=run_id):
        saved = replay(conn, run_id=run_id, thread_id=plan.thread_id, turn_id=plan.turn_id, call_id=plan.call_id,
                       decision=request.get("original_decision", request["decision"]))
        if saved is not None:
            return saved
        root, task, goal, base, module = _authority(conn, run_id=run_id, task_id=task_id, lease_id=lease_id,
                                            thread_id=plan.thread_id, turn_id=plan.turn_id)
        # Older bindings may already have a native ACK without a correction receipt.
        if '"substantive_counterevidence"' in root["brief"] or '"counterevidence"' in root["brief"]:
            from . import v6_native, v62_reports
            if acknowledged := v6_native.acknowledged_brief(conn, root, plan.turn_id):
                packet, native_receipt = acknowledged
                v62_reports.record_brief_corrections(conn, root, native_receipt["turn_id"], native_receipt["event_id"], packet,
                                                     stage="TURN_ACKNOWLEDGED")
        close_context = None
        report_preference = None
        if any(item["spec"]["op"] == "close_run" for item in plan.resolved_ops):
            from . import report_language
            close_context = _require_close_context(conn, run_id, task, root, plan.turn_id, request["decision"])
            report_preference = report_language.current(conn, run_id)
            report_language.require_close(report_preference, request["decision"], plan.resolved_ops[0]["spec"])
        from . import v623_endpoint_use
        decision = request["decision"]
        decision_facts = {k: decision[k] for k in v623_endpoint_use.FIELDS if k in decision}
        if plan.selected_receipts is not None and decision.get("disposition") and close_context is None:
            from . import v62_rounds
            late = v62_rounds.late_evidence(conn, run_id, task["event_cursor"])
            if late:
                raise StaleRevision("New research evidence arrived after the delivered comparison brief",
                                    details={"reason": "comparison_context_changed", "event_id": late,
                                             "field": "comparison_id", "brief_cursor": task["event_cursor"]})
        if decision_facts:
            decision_facts.update(rationale=decision["rationale"], evidence_refs=decision["evidence_refs"])
        if plan.claim_lineage is not None and plan.claim_lineage_snapshot is not None:
            freshness = v6_claims.check_lineage_freshness(conn, run_id, plan.claim_lineage_snapshot)
            if freshness["status"] == "new_counterevidence":
                raise StaleRevision(
                    "Substantive new counterevidence arrived after preparation; refresh and evaluate before adopting.",
                    details={
                        "reason": "new_counterevidence_arrived",
                        "event_id": freshness.get("event_id"),
                        "counterevidence_refs": freshness.get("counterevidence_refs", []),
                        "counterevidence_reports": freshness.get("counterevidence_reports", []),
                        "goal_version": freshness.get("goal_version", task["goal_version"]),
                        "brief_cursor": task["event_cursor"],
                    },
                )
            if freshness["status"] == "recompute":
                raise GraphAdvanced(plan)
            claim_lineage = plan.claim_lineage
        else:
            claim_lineage = v6_claims.collect_lineage(
                conn, run_id, task_id, lease_id, request["context_ref"], decision,
                goal_version=task["goal_version"] if close_context is not None else None,
                include_goal_claims=close_context is not None,
            )
        if plan.endpoint_inventory is not None:
            read_process_refs = (
                plan.precomputed_read_process_refs
                if plan.precomputed_read_process_refs is not None
                else (v623_endpoint_use.lead_read_sources(conn, task, root, decision["evidence_refs"]) if close_context is not None else None)
            )
            endpoint_use = v623_endpoint_use.verify(
                conn, task, root, plan.turn_id, decision, plan.endpoint_inventory,
                closing=close_context is not None, selected=plan.selected_receipts,
                claim_covered_refs=claim_lineage["covered_evidence_refs"] or None,
                read_process_refs=read_process_refs,
            )
            if close_context is not None and plan.formal_readings:
                endpoint_use["formal_readings"] = list(plan.formal_readings)
                if plan.formal_reading_audit is not None:
                    endpoint_use["formal_reading_audit"] = dict(plan.formal_reading_audit)
            decision_facts["endpoint_use"] = endpoint_use
            if close_context is not None:
                close_context.update({k: v for k, v in endpoint_use.items() if k != "receipts"})
        from . import capability_views
        cap_revision = capability_views.current(conn, run_id)["revision"]
        config = (goal["capabilities_json"], goal["materials_json"], cap_revision)
        if module is not None:
            config = (module["grant_json"], module["snapshot_json"], module["budget_json"], cap_revision)
        if config != plan.config_pin:
            raise StaleRevision("The approved materials, scope or decision premises changed")
        if _capability_pins(conn, plan.capability_pins) != plan.capability_pins:
            raise StaleRevision("A capability approval or content pin changed before adoption")
        if "observation_pins" in request:
            from . import observation_equivalence
            if head(conn, run_id) != request["base"]:
                raise StaleRevision("The graph changed during observation matching")
            observation_equivalence.recheck(conn, request)
        if plan.funding_pin is not None and v6_graph.funding_pin(conn, run_id) != plan.funding_pin:
            if plan.funding_terms is not None:
                raise GraphAdvanced(plan)
            raise StaleRevision("Funding changed while preparing the amendment; retry against the current ledger")
        if task["scope"] == "run":
            base = head(conn, run_id)
            if base != request["base"]:
                if harness_policy.current(conn, run_id):
                    raise GraphAdvanced(plan)
                raise StaleRevision("The graph moved during preparation; retry the decision on the current graph")
        if module is not None:
            actual = head(conn, run_id)
            if base != request["original_base"] or actual != request["base"]:
                if base == request["original_base"] and harness_policy.current(conn, run_id):
                    raise GraphAdvanced(plan)
                raise StaleRevision("The graph moved after module preparation; obtain a fresh decision",
                                    details={"reason": "module_graph_conflict", "current_head": actual})
            if plan.module_dependencies:
                v62_graph.recheck_dependencies(conn, run_id, plan)
            if plan.module_demand:
                v62_graph.require_budget(conn, module, plan.module_demand)
            base = actual
        if (base, task["goal_version"], task["context_ref"], task["scope"]) != (
                request["base"], request["goal_version"], request["context_ref"], request["scope"]):
            raise StaleRevision("The approved materials, scope or decision premises changed")
        v6_routes.recheck_bindings(conn, request, plan.resolved_ops)
        _check_bans(conn, run_id, plan.resolved_ops,
                    references=request.get("observation_pins", {}).get("references", ()))
        from . import python_transform
        python_transform.require_no_retracted_transforms(
            conn, run_id, _selected_op_input_refs(plan.resolved_ops), recipient=plan.thread_id
        )
        closeout_evidence_record = None
        wp_close = False
        if close_context is not None:
            from . import pi_method_scope, research_closeout
            wp_close = pi_method_scope.is_working_plan_policy(conn, run_id)
            if harness_policy.active(conn, run_id) and (fact := research_closeout.maybe_prompt(
                    conn, task, decision, already_observed=plan.observed_close_prompt, quantity_progress=plan.quantity_progress)):
                return fact
        decision_ref, = delivery.register_manifest(ArtifactService(conn), plan.manifest, actor=plan.thread_id,
                                                   evidence_origin=document_origin(decision["evidence_refs"]))
        atomic_selected = None
        module_events: dict[str, Any] = {}
        if plan.pending_selections is not None:
            from . import atomic_select
            atomic_selected = atomic_select.commit_selections(
                conn,
                run_id=run_id,
                goal_row=goal,
                module=module,
                pending=plan.pending_selections,
                actor=plan.thread_id,
                decision_ref=decision_ref,
            )
            module_events = atomic_selected["module_events"] or {}
        installed_recipe_refs: dict[tuple[str, str], str] = {}
        if getattr(plan, "prepared_recipe_defs", ()):
            arts = ArtifactService(conn)
            for r_ref, r_dig, prep_pub in plan.prepared_recipe_defs:
                pub = arts.install_prepared(prep_pub)
                installed_recipe_refs[(r_ref, r_dig)] = pub.artifact_ref
        if module_events or installed_recipe_refs:
            graph_doc = json.loads(plan.graph_json)
            resolved_ops = []
            changed_graph = False
            for item in plan.resolved_ops:
                spec = dict(item["spec"])
                if spec["op"] == "add_node":
                    node_doc = graph_doc.get("nodes", {}).get(spec["node"])
                    if spec["capability"] in module_events:
                        ev = module_events[spec["capability"]]
                        spec["module_method_event"] = ev
                        if node_doc is not None:
                            node_doc["module_method_event"] = ev
                        changed_graph = True
                    if installed_recipe_refs and isinstance(spec.get("recipe_decision"), dict):
                        mk = dict(spec["recipe_decision"])
                        art_ref = installed_recipe_refs.get((mk.get("recipe"), mk.get("digest")))
                        if art_ref:
                            mk["definition_artifact_ref"] = art_ref
                            spec["recipe_decision"] = mk
                            if node_doc is not None:
                                node_doc["recipe_decision"] = dict(mk)
                            changed_graph = True
                resolved_ops.append({**item, "spec": spec})
            if changed_graph:
                new_graph_json = ids.canonical_json(graph_doc)
                new_result_head = (
                    dict(version=graph_doc["version"], sha256=ids.sha256_of_obj(graph_doc))
                    if request["decision"]["mode"] == "amend"
                    else plan.result_head
                )
                plan = replace(plan, graph_json=new_graph_json, result_head=new_result_head, resolved_ops=resolved_ops)
        from . import prerequisites, v62_rounds
        convergence = v62_rounds.adopt(conn, request, decision_ref, task)
        claims = v6_claims.adopt(conn, run_id, task_id, lease_id, request["context_ref"],
                                 decision_ref, request["decision"],
                                 precomputed_by_claim=claim_lineage.get("by_claim"))
        if close_context is not None:
            closeout_evidence_record = _build_closeout_evidence_record(
                conn, run_id, task, decision, close_context, wp_close=wp_close, adopted_claims=claims
            )
        # Record independent claim-inherited historical evidence & counterevidence for audit traceability
        # (never stuffed into decision['evidence_refs'] before v623_endpoint_use.verify).
        inherited_ev = list(dict.fromkeys([
            *claim_lineage["inherited_evidence_refs"],
            *(r for c in claims for r in c.get("inherited_evidence_refs") or ()),
        ]))
        inherited_cnt = list(dict.fromkeys([
            *claim_lineage["inherited_counterevidence_refs"],
            *(r for c in claims for r in c.get("inherited_counterevidence_refs") or ()),
        ]))
        inherited_cnt_records = v6_claims._dedup_counterevidence_records([
            *(claim_lineage.get("counterevidence_records") or ()),
            *(rec for c in claims for rec in c.get("inherited_counterevidence") or ()),
        ])
        if inherited_ev:
            decision_facts["inherited_claim_evidence_refs"] = inherited_ev
            if close_context is not None:
                close_context["inherited_claim_evidence_refs"] = inherited_ev
        if inherited_cnt:
            decision_facts["inherited_claim_counterevidence_refs"] = inherited_cnt
            if close_context is not None:
                close_context["inherited_claim_counterevidence_refs"] = inherited_cnt
        if inherited_cnt_records:
            decision_facts["inherited_claim_counterevidence"] = inherited_cnt_records
            if close_context is not None:
                close_context["inherited_claim_counterevidence"] = inherited_cnt_records
        checkpoint, dispatches = None, []
        if request["decision"]["mode"] == "amend":
            result = plan.result_head
            conn.execute("""INSERT INTO v6_graph_versions(run_id,version,sha256,parent_sha,
                graph_json,decision_ref) VALUES(?,?,?,?,?,?)""",
                (run_id, result["version"], result["sha256"], base["sha256"] if base else None,
                 plan.graph_json, decision_ref))
            dispatches = _apply_ops(conn, plan, decision_ref, module, decision_facts)
            if plan.requested_named_slots:
                from . import fault_triage
                for n_id, n_cap, n_map in plan.requested_named_slots:
                    fault_triage.record_requested_slots(conn, run_id, n_id, n_cap, n_map)
            if plan.routing_receipts:
                from . import upgrade_flags, version_routing
                emit_rr = upgrade_flags.formal_version_routing(conn, run_id)
                active_rrs = [
                    (n_id, rr) for n_id, rr in plan.routing_receipts
                    if emit_rr or rr.get("resolution_source") == "verified_default_route"
                ]
                if active_rrs:
                    rr_by_node = {}
                    for n_id, rr in active_rrs:
                        version_routing.record_routing_receipt(conn, run_id, n_id, rr)
                        rr_by_node[n_id] = dict(rr)
                    for d_item in dispatches:
                        if d_item.get("node_id") in rr_by_node:
                            d_item["routing_receipt"] = rr_by_node[d_item["node_id"]]
            checkpoint = store.save_checkpoint(conn, run_id=run_id, workflow_id=INSTANCE,
                workflow_version=str(result["version"]), node="decision", state=dict(head=result, decision_ref=decision_ref))
            admitted_caps = {item["spec"]["capability"] for item in plan.resolved_ops if item["spec"]["op"] == "add_node"}
            if admitted_caps:
                prerequisites.clear_resolved_for_caps(conn, run_id=run_id, capabilities=admitted_caps)
                from . import fault_triage
                action_keys = [k for c in admitted_caps for k in (c, f"add_node:{c}")]
                fault_triage.resolve_incidents_on_success(
                    conn,
                    run_id,
                    action_keys=action_keys,
                    event_id=None,
                    scope=task["scope"],
                    branch_id=module["branch_id"] if module is not None else None,
                )
            if close_context is not None:
                from . import fault_triage
                fault_triage.resolve_incidents_on_success(
                    conn, run_id, action_keys=("close_run",), event_id=None, scope=task["scope"],
                )
        if request["decision"].get("approve_nodes"):
            from . import v62_evidence
            v62_evidence.record_approvals(conn, request, decision_ref)
        submission = accept_product(conn, root, request.get("normalized_sha256", request["draft_sha256"]), decision_ref)
        receipt = dict(run_id=run_id, task_id=task_id, lease_id=lease_id, task_status="ACCEPTED",
                       decision_ref=decision_ref, decision_id=decision_ref, scope=task["scope"],
                       goal_version=task["goal_version"], context_ref=task["context_ref"], base=base,
                       result_head=plan.result_head, outcome="adopted" if checkpoint else "maintained",
                       draft_sha256=request["draft_sha256"], resolved_ops=plan.resolved_ops,
                       aliases=plan.aliases, reconsider_when=plan.watches, checkpoint_id=checkpoint,
                       dispatches=dispatches, submission_id=submission, claim_revisions=claims,
                       consumed_event_cursor=task["event_cursor"])
        receipt.update(
            task_snapshot_audit(conn, run_id, task_id, task["context_ref"], root=root, scope=task["scope"])
        )
        from . import v621_metrics, v621_policy
        receipt["render_version"] = v621_metrics.writing_renderer(v621_policy.pinned(conn, run_id))
        receipt.update(decision_facts)
        if checks := request.get("observation_equivalences"):
            receipt["observation_equivalences"] = checks
        if "normalized_sha256" in request:
            receipt["normalized_sha256"] = request["normalized_sha256"]
        if "gap_resolutions" in request:
            receipt["gap_resolutions"] = request["gap_resolutions"]
        if plan.dropped_watches:
            receipt["dropped_satisfied_watches"] = [dict(w) for w in plan.dropped_watches]
        if report_preference:
            receipt["report_presentation"] = report_preference
        if close_context is not None:
            receipt["close_context"] = close_context
        if closeout_evidence_record is not None:
            receipt["closeout_evidence_record"] = closeout_evidence_record
        if close_context is not None and plan.closeout_evidence_table is not None:
            from . import design_charter, evidence_audit_closeout
            close_op = next(
                (item["spec"] for item in plan.resolved_ops if item["spec"]["op"] == "close_run"),
                {},
            )
            closeout_audit = evidence_audit_closeout.consume_for_closeout(
                conn,
                run_id,
                current_draft_version=request["draft_sha256"],
                evidence_table=plan.closeout_evidence_table,
                draft_title=None,
                draft_summary=str(close_op.get("reason") or decision.get("rationale") or ""),
                draft_rationale=str(decision.get("rationale") or ""),
                zh=bool(plan.closeout_presentation_zh),
                site_charter_archive_path=design_charter.default_site_archive_path(conn),
            )
            receipt["closeout_audit"] = closeout_audit
            receipt["evidence_table_digest"] = plan.closeout_evidence_table["evidence_table_digest"]
            if closeout_audit.get("charter_archived") is not None:
                receipt["charter_archived"] = closeout_audit["charter_archived"]
        elif close_context is not None:
            # Even when evidence_table flag is off, auto-archive run's confirmed pointer charter with 0 tokens / 0 wait!
            try:
                from . import design_charter
                archived = design_charter.archive_on_closeout(
                    conn,
                    run_id,
                    site_archive_path=design_charter.default_site_archive_path(conn),
                    evidence_table=None,
                )
                if archived is not None:
                    receipt["charter_archived"] = archived
            except Exception:
                pass
        if plan.routing_receipts:
            from . import upgrade_flags
            emit_rr = upgrade_flags.formal_version_routing(conn, run_id)
            active_rrs = [
                (n_id, rr) for n_id, rr in plan.routing_receipts
                if emit_rr or rr.get("resolution_source") == "verified_default_route"
            ]
            if active_rrs:
                receipt["routing_receipts"] = [
                    {"node_id": n_id, **dict(rr)} for n_id, rr in active_rrs
                ]
        if convergence is not None:
            receipt["convergence"] = convergence
        if "module_instance_id" in request:
            receipt.update(module_instance_id=request["module_instance_id"],
                           original_base=request["original_base"], adopted_base=base)
        receipt["event_id"] = store.append_event(conn, run_id=run_id, kind="v6.decision.committed",
            actor=plan.thread_id, subject_kind="decision", subject_id=decision_ref,
            payload=dict(decision_id=decision_ref, result_head=plan.result_head, task_id=task_id,
                         turn_id=plan.turn_id, call_id=plan.call_id, draft_sha256=request["draft_sha256"],
                         **decision_facts))
        from . import fault_triage
        committed_ops = {
            str(item["spec"]["op"])
            for item in plan.resolved_ops
            if isinstance(item, dict) and isinstance(item.get("spec"), dict) and item["spec"].get("op")
        }
        fault_triage.resolve_incidents_on_success(
            conn,
            run_id,
            action_keys=(
                "gx_decide_revision",
                f"decide:{task['scope']}",
                "close_run" if close_context is not None else "decide",
                *sorted(committed_ops),
            ),
            event_id=receipt["event_id"],
            scope=task["scope"],
            branch_id=module["branch_id"] if module is not None else None,
        )
        from . import research_dialogue, v621_policy
        if decision.get("pi_questions"):
            receipt["pi_questions"] = research_dialogue.ask(conn, run_id, task, root, receipt, decision["pi_questions"])
        if decision.get("pi_dispositions"):
            receipt["pi_dispositions"] = research_dialogue.dispose(conn, run_id, root, plan.turn_id, task,
                decision["pi_dispositions"], product_ref=decision_ref, product_kind="decision",
                event_id=receipt["event_id"], evidence_refs=decision["evidence_refs"],
                effects=[op["spec"] for op in plan.resolved_ops])
        if task["scope"] == "run" and v621_policy.live_science(conn, run_id):
            from . import v623_comparison
            receipt.update(v623_comparison.adopt(conn, request, task, decision_ref, plan.resolved_ops,
                                                 receipt["event_id"], registered=plan.comparison_registration))
        if plan.governing_adoptions:
            receipt["adopted_governing_versions"] = [dict(entry) for entry in plan.governing_adoptions]
        if atomic_selected and atomic_selected.get("selected"):
            receipt["atomic_selections"] = list(atomic_selected["selected"])
        if plan.env_notices:
            receipt["environment_missing_notices"] = [dict(n) for n in plan.env_notices]
        admitted_caps = {item["spec"]["capability"] for item in plan.resolved_ops if item["spec"]["op"] == "add_node"}
        if admitted_caps:
            from . import pi_method_scope
            advisories = pi_method_scope.advisory_for_capabilities(conn, run_id, admitted_caps)
            if advisories:
                receipt["working_plan_advisory"] = advisories
        conn.execute("""INSERT INTO v6_decisions(decision_ref,run_id,task_id,context_ref,lease_id,thread_id,
            turn_id,call_id,request_json,receipt_json) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (decision_ref, run_id, task_id, task["context_ref"], lease_id, plan.thread_id, plan.turn_id,
             plan.call_id, ids.canonical_json(request), ids.canonical_json(receipt)))
        _record_decision_handoffs_and_versions(
            conn,
            run_id=run_id,
            task=task,
            module=module,
            plan=plan,
            decision=decision,
            decision_ref=decision_ref,
            event_id=receipt["event_id"],
            claims=claims,
        )
        if checkpoint:
            from .v6_delegation import retire_stale
            retire_stale(conn, run_id, cause_scope=task["scope"])
            for item in plan.resolved_ops:
                op = item["spec"]
                if op["op"] == "stop_branch":
                    from . import v62_modules
                    v62_modules.cancel_for_graph(conn, run_id, op["branch"], reason=op["reason"])
                elif op["op"] == "close_run":
                    from . import module_hierarchy, v62_modules, v621_goal_scope
                    c_ver = v621_goal_scope.active(conn, run_id)
                    for mrow in conn.execute(
                        "SELECT * FROM v62_modules WHERE run_id=? AND status='OPEN' "
                        "AND (? IS NULL OR goal_version=?) ORDER BY rowid",
                        (run_id, c_ver, c_ver),
                    ).fetchall():
                        if module_hierarchy.exempt_from_run_closeout(conn, run_id, mrow):
                            v62_modules._end(
                                conn,
                                mrow,
                                "CANCELLED",
                                "Run closed; exempt diagnostic or consultation module auto-settled",
                            )
        if task["scope"] == "run":
            from . import v62_reports
            v62_reports.release_parent_rounds(conn, run_id, task_id)
        return receipt


def reconsider_module_conflict(conn, identity, error):
    """After rollback retire the authenticated brief that can no longer support this decision."""
    reason = error.details.get("reason")
    if reason in ("convergence_context_changed", "close_context_changed",
                  "comparison_context_changed", "new_counterevidence_arrived"):
        from . import v62_rounds
        return v62_rounds.refresh(conn, identity, error)
    if reason not in ("module_graph_conflict", "lead_graph_conflict", "unseen_module_report"):
        return
    from . import v6_goal
    from ..errors import GxError
    run_id = identity["run_id"]
    with store.transaction(conn, transaction_owner="V6Decision", operation=reason, run_id=run_id):
        try:
            _, task, _, original = authority(conn, **{key: identity[key] for key in
                ("run_id", "thread_id", "turn_id", "task_id", "lease_id")})
        except GxError:
            return  # A competing decision, revocation or prior conflict already retired the lease.
        if reason in ("lead_graph_conflict", "unseen_module_report") and task["scope"] == "run":
            from . import v62_reports
            v6_goal.cancel_decision(conn, run_id, task["task_id"], reason=error.message)
            v62_reports.release_parent_rounds(conn, run_id, task["task_id"])
            if reason == "lead_graph_conflict":
                kind, payload = "v6.decision.superseded", {"scope": "run"}
            else:
                kind, payload = "v62.module.close_deferred", error.details
            store.append_event(conn, run_id=run_id, kind=kind, actor=identity["thread_id"],
                               subject_kind="task", subject_id=task["task_id"], payload=payload)
            return
        if reason != "module_graph_conflict" or not task["scope"].startswith("module:"):
            return
        v6_goal.cancel_decision(conn, run_id, task["task_id"], reason=error.message)
        store.append_event(conn, run_id=run_id, kind="v62.module.graph_conflict", actor=identity["thread_id"],
                           subject_kind="task", subject_id=task["task_id"],
                           payload={"scope": task["scope"], "original_base": original,
                                    "current_head": head(conn, run_id), **error.details})


def preserve_premises(plan, original):
    if original is None or not isinstance(plan, Prepared):
        return plan
    if original.funding_terms != plan.funding_terms:
        raise StaleRevision("Funding changed for a resource committed by this decision")
    # A callback already in flight cannot have seen a closeout reminder issued
    # while its graph was being recompiled.
    return replace(plan, observed_close_prompt=original.observed_close_prompt)


def adopt(conn, **native_call):
    original = None
    while True:
        try:
            plan = prepare(conn, **native_call)
            return commit(conn, preserve_premises(plan, original))
        except GraphAdvanced as advanced:
            original = original or advanced.original
        except StaleRevision as exc:
            reconsider_module_conflict(conn, native_call, exc)
            raise
