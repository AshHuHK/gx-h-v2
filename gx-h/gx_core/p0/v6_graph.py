"""Compile a Lead's operation list against one immutable instance graph, outside the writer."""
from collections import Counter
from graphlib import CycleError, TopologicalSorter
from itertools import islice
import json

from .. import budgets, contracts, schema
from ..domain import ids
from ..errors import BudgetExceeded, SchemaInvalid, ScopeDenied
from . import harness_policy, v6_routes


ADOPT_GOVERNING_SCHEMA = v6_routes.ADOPT_GOVERNING_SCHEMA
with_governing_adoption = v6_routes.with_governing_adoption


def decision_schema():
    return contracts.native_goal_tool_spec("gx_decide_revision")["inputSchema"]["properties"]["decision"]


def _shape(value, spec, *, measurement_branch=None, path="$", operation=None, variants=(), budget_issues=None):
    def reject(reason, *, field=path, public_field=None, **details):
        prefix = f"{operation} at {field}" if operation else field
        details["field"] = field.removeprefix("$.")
        if operation:
            details["operation"] = operation
        if public_field is not None:
            details["public_field"] = public_field.removeprefix("$.")
        return SchemaInvalid(f"{prefix}: {reason}", details=details)

    issues = list(islice(schema.validation_issues(value, spec, pointer=path), 4))
    if issues:
        first = issues[0]
        public_field = None
        # Project only contract-declared keys into public events. A private receipt
        # can show the exact misspelling or a key from another operation.
        if first.unknown_field and not any(
                first.field == f"{path}.{name}" for variant in variants for name in variant["properties"]):
            public_field = first.container
        reason = "; ".join([first.reason] + [f"{item.field}: {item.reason}" for item in issues[1:]])
        if budget_issues is not None and path == "$" and first.field.startswith("$.pi_dispositions["):
            prefix = first.field.split("]")[0].removeprefix("$.") + "]"
            outcomes = spec["properties"]["pi_dispositions"]["items"]["properties"]["outcome"]["enum"]
            reason += f". Supply {prefix}.feedback_id, {prefix}.outcome (one of {', '.join(outcomes)}) and {prefix}.reason."
            ops = value.get("ops")
            if isinstance(ops, list) and len(ops) == 1 and isinstance(ops[0], dict) and ops[0].get("op") == "close_run":
                if "unresolved" not in ops[0]:
                    reason += " Supply ops[0].unresolved; use [] only if you judge that no issues remain."
        raise reject(reason, field=first.field, public_field=public_field)
    if isinstance(value, str) and spec.get("minLength") and not value.strip():
        raise reject("Decision text and references must be nonempty")
    if isinstance(value, list) and "items" in spec:
        if len(value) < spec.get("minItems", 0):
            raise reject("A reconsideration event is required")
        if spec.get("uniqueItems") and len(set(map(ids.canonical_json, value))) != len(value):
            raise reject("Repeated decision reference or watch")
        for i, item in enumerate(value):
            _shape(item, spec["items"], measurement_branch=measurement_branch, path=f"{path}[{i}]",
                   operation=operation, budget_issues=budget_issues)
    if "oneOf" in spec and not isinstance(value, dict):
        raise reject("Expected a graph operation object")
    if isinstance(value, dict):
        if "oneOf" in spec:
            variant = next((candidate for candidate in spec["oneOf"]
                            if candidate["properties"]["op"]["const"] == value.get("op")), None)
            if not variant:
                raise reject(f"Unknown graph operation {value.get('op')!r}", field=f"{path}.op")
            _shape(value, variant, measurement_branch=measurement_branch, path=path,
                   operation=value["op"], variants=spec["oneOf"], budget_issues=budget_issues)
        for name, child in spec.get("properties", {}).items():
            if name in value:
                _shape(value[name], child, measurement_branch=measurement_branch, path=f"{path}.{name}",
                       operation=operation, budget_issues=budget_issues)
        if "propertyNames" in spec:
            allowed = spec["propertyNames"]["enum"]
            unknown = sorted(value.keys() - set(allowed))
            if unknown:
                reason = f"Unknown branch budget unit(s) {', '.join(unknown)}. Allowed: {', '.join(allowed)}"
                error = reject(reason, field=f"{path}.{unknown[0]}", public_field=path,
                               unknown_units=unknown, allowed_units=allowed)
                if budget_issues is None:
                    raise error
                budget_issues.append(error)
                return
            try:
                budgets.check_amounts(value, what="branch budget")
            except OverflowError as exc:
                raise reject("Branch budget exceeds the supported numeric range") from exc


def validate_body(decision, *, measurement_branch=None, lead_routes=False, reinterpretation=False, equivalence=False):
    try:
        json.dumps(decision, allow_nan=False)
    except (TypeError, ValueError, OverflowError) as exc:
        raise SchemaInvalid("Expected finite JSON decision values") from exc
    body = with_governing_adoption(decision_schema())
    if lead_routes:
        body = v6_routes.with_operations(body, reinterpretation=reinterpretation)
        harness_policy.allow_branch_hypothesis_refs(body)
    if equivalence:
        harness_policy.allow_equivalence(body)
    _shape(decision, body, measurement_branch=measurement_branch)
    ops = decision["ops"]
    if any(not isinstance(op, dict) for op in ops):
        raise SchemaInvalid("Expected a graph operation object")
    if (decision["mode"] == "amend") != bool(ops):
        if lead_routes:
            raise SchemaInvalid("Use mode=resolve for empty ops, or mode=amend with the intended graph operations. "
                                "You can omit mode when ops already expresses your decision.",
                                details={"field": "mode", "options": ["resolve", "amend"]})
        raise SchemaInvalid("An amendment requires operations; a resolve carries an empty list")
    if any(op["op"] == "close_run" for op in ops) and len(ops) != 1:
        raise SchemaInvalid("close_run must be the sole operation")


def _completed_dependency(conn, node):
    row = conn.execute("SELECT status,result_ref FROM v6_nodes WHERE node_id=?", (node,)).fetchone()
    return bool(row and row["status"] in ("SUCCEEDED", "REUSED") and row["result_ref"])


def require_cancellable(conn, run_id, node_id):
    from ..jobs.service import TERMINAL
    row = conn.execute("""SELECT n.status,j.status AS job_status FROM v6_nodes n
        LEFT JOIN jobs j ON j.job_id=n.job_id WHERE n.run_id=? AND n.node_id=?""",
        (run_id, node_id)).fetchone()
    if not row or row["status"] not in ("PENDING", "RUNNING") or row["job_status"] in TERMINAL:
        raise SchemaInvalid("Only pending or in-flight work can be cancelled")


def _aliases(operations, request_key):
    aliases = {}
    for idx, op in enumerate(operations):
        target = {"open_branch": "branch", "add_node": "node", "open_intent": "intent"}.get(op["op"])
        if not target:
            continue
        local = op.get(target)
        pub_field = f"ops[{idx}].{target}"
        if not isinstance(local, str) or not local.strip():
            raise SchemaInvalid(
                "New graph subjects require a nonempty local: name",
                details={"field": pub_field, "public_field": pub_field, "reason": "missing_local_subject_name"},
            )
        if not local.startswith("local:") or not local[6:].strip():
            raise SchemaInvalid(
                "New graph subjects require a local:<name> identifier",
                details={"field": pub_field, "public_field": pub_field, "reason": "invalid_local_subject_name"},
            )
        if local in aliases:
            raise SchemaInvalid(
                "New graph subjects require distinct local: names",
                details={"field": pub_field, "public_field": pub_field, "reason": "duplicate_local_subject_name"},
            )
        aliases[local] = f"{target}_" + ids.sha256_of_obj([request_key, local])[:32]
    return aliases


def parse_hypothesis_ref(raw, *, field="hypothesis_ref"):
    from . import object_envelope
    return object_envelope.parse_hypothesis_ref(raw, field=field)


def auto_branch_hypothesis_id(run_id, branch_id):
    return "hyp_" + ids.sha256_of_obj(["gx.v6.branch_hypothesis/1", run_id, branch_id])[:24]


def _resolve_branch_hypotheses(
    conn,
    run_id,
    spec,
    *,
    branch_id,
    op_index,
    event_cursor=None,
    visible_refs=None,
    scope=None,
):
    """Validate explicit hypothesis_ref/hypothesis_refs via shared visibility helper or plan auto-registration."""
    from . import object_envelope
    raw_items = ([(f"ops[{op_index}].hypothesis_ref", spec["hypothesis_ref"])] if "hypothesis_ref" in spec else []) + [
        (f"ops[{op_index}].hypothesis_refs[{i}]", item) for i, item in enumerate(spec.get("hypothesis_refs", ()))
    ]
    if raw_items:
        parsed, seen = [], set()
        for field, raw in raw_items:
            hid, rev = parse_hypothesis_ref(raw, field=field)
            if (hid, rev) in seen:
                continue
            status, _doc = object_envelope.check_hypothesis_revision_visibility(
                conn, run_id, hid, rev, as_of_seq=event_cursor, visible_refs=visible_refs, scope=scope
            )
            if status == "unknown":
                raise SchemaInvalid(f"Unknown hypothesis reference {hid}@{rev} in this Run",
                                    details={"field": field, "reason": "unknown_hypothesis_ref", "hypothesis_ref": f"{hid}@{rev}"})
            if status == "not_visible_at_cursor":
                raise ScopeDenied(f"Hypothesis revision {hid}@{rev} is not yet visible at this decision cursor",
                                  details={"field": field, "reason": "hypothesis_revision_not_visible", "hypothesis_ref": f"{hid}@{rev}"})
            if status == "scope_denied":
                raise ScopeDenied(f"Hypothesis revision {hid}@{rev} is outside this seat's authorized evidence scope",
                                  details={"field": field, "reason": "hypothesis_revision_not_authorized", "hypothesis_ref": f"{hid}@{rev}"})
            seen.add((hid, rev))
            parsed.append({"hypothesis_id": hid, "revision": rev})
        spec["hypothesis_refs"] = parsed
        spec["hypothesis_ref"] = f"{parsed[0]['hypothesis_id']}@{parsed[0]['revision']}"
        return
    if isinstance(spec.get("hypothesis"), str) and spec["hypothesis"].strip() and harness_policy.current(conn, run_id):
        hid = auto_branch_hypothesis_id(run_id, branch_id)
        spec["hypothesis_ref"], spec["hypothesis_refs"] = f"{hid}@1", [{"hypothesis_id": hid, "revision": 1}]


def compile_graph(conn, request, previous, visible_refs, capabilities, *, module=None, module_jobs=None,
                  pending_bindings=None, watch_citations=(), node_role_orders=None, node_input_edges=None,
                  event_cursor=None, candidate_definitions=None, target_version=None, dropped_watches_out=None):
    from . import v6_jobs

    scope, run_id = request["scope"], request["run_id"]
    decision = request["decision"]
    aliases = _aliases(decision["ops"], [run_id, request["context_ref"], request["idempotency_key"]])
    graph = json.loads(previous) if previous else {"branches": {}, "nodes": {}, "closed": False}
    next_version = (
        int(target_version)
        if target_version is not None
        else (int(graph.get("version") or 0) + 1 if previous else 1)
    )
    branches, nodes = graph["branches"], graph["nodes"]
    own_branch = module["branch_id"] if module is not None else scope.removeprefix("branch:")
    if module is not None:
        from . import v62_graph
        v62_graph.require_operations(decision["ops"])
        if own_branch in branches and branches[own_branch].get("module_instance_id") != module["module_instance_id"]:
            raise ScopeDenied("The allocated branch is bound to a different owner")
        if own_branch not in branches and any(op["op"] == "add_node" for op in decision["ops"]):
            branches[own_branch] = dict(v62_graph.branch_spec(module), state="OPEN")
    resolved_ops = []
    staged_definitions = {}
    changed = set()
    for index, source in enumerate(decision["ops"]):
        spec = dict(source)
        op = spec["op"]
        if op in v6_routes.OPERATIONS:
            resolved_ops.append(dict(source_index=index, op_digest=ids.sha256_of_obj(source), spec=spec))
            continue
        for key in ("branch", "node"):
            if key in spec:
                spec[key] = aliases.get(spec[key], spec[key])
        for key in ("inputs", "depends_on"):
            if key in spec:
                spec[key] = [aliases.get(ref, ref) for ref in spec[key]]
        if op == "add_node" and "recipe_decision" in spec:
            from . import v6_recipes
            if scope != "run":
                raise ScopeDenied("Only the Run Lead may commission a reusable Lead decision point")
            _, definition = v6_recipes.decision_for(
                conn,
                spec,
                run_id=run_id,
                with_definition=True,
                pending_bindings=pending_bindings,
                candidate_definitions=candidate_definitions,
            )
            if definition["schema"] == v6_recipes.recipe_stages.SCHEMA:
                staged_definitions[spec["node"]] = definition
        if op == "add_node" and "evidence_gate" in spec:
            gate = dict(spec["evidence_gate"])
            if ("output_name" in gate or "source_role" in gate) and not harness_policy.current(conn, run_id):
                raise ScopeDenied("This archived Goal has no named filter output contract")
            raw_producer = gate["producer_node"]
            gate["producer_node"] = aliases.get(raw_producer, raw_producer)
            if raw_producer in aliases and gate.get("producer_version") in (1, next_version):
                gate["producer_version"] = next_version
            if gate["source_ref"] not in visible_refs or gate["producer_node"] not in spec["depends_on"]:
                raise ScopeDenied("A conditional Job needs a visible source and a declared producing dependency")
            spec["evidence_gate"] = gate
        node = spec.get("node")
        branch = spec.get("branch") or nodes.get(node, {}).get("branch")
        if op == "add_node" and (owner := branches.get(branch, {}).get("module_instance_id")):
            if module is None or module["module_instance_id"] != owner:
                raise ScopeDenied("Only the commissioned module may spend its branch allocation")
        if scope != "run" and (op in ("open_branch", "close_run") or own_branch != branch):
            raise ScopeDenied("Operation exceeds the delegated branch")
        target = node or branch or run_id
        if target in changed:
            raise SchemaInvalid("Conflicting operations target the same subject")
        changed.add(target)
        if op == "open_branch":
            _resolve_branch_hypotheses(
                conn, run_id, spec, branch_id=branch, op_index=index,
                event_cursor=event_cursor, visible_refs=visible_refs, scope=scope,
            )
            branches[branch] = dict(spec, state="OPEN")
        elif op == "add_node":
            if spec["capability"] not in capabilities:
                raise ScopeDenied("Capability is outside the Run's pinned catalog", details={
                    "field": f"ops[{index}].capability", "reason": "capability_not_in_catalog",
                    "node": source["node"], "capability": spec["capability"],
                    "correction": "Select an allowed method before adding the node or choose an active method."})
            if module is not None:
                bound = json.loads(module["grant_json"]).get("local_bindings", {}).get(spec["capability"])
                if bound is not None:
                    spec["module_method_event"] = bound
            if source["node"] in (node_role_orders or {}):
                spec["input_role_order"] = node_role_orders[source["node"]]
            if source["node"] in (node_input_edges or {}):
                spec["input_edges"] = [
                    {**edge, "ref": aliases.get(edge["ref"], edge["ref"])}
                    for edge in node_input_edges[source["node"]]
                ]
            nodes[node] = dict(spec, state="ACTIVE")
        elif op == "stop_branch":
            if branch not in branches or branches[branch]["state"] != "OPEN":
                raise SchemaInvalid("Only an open branch can be stopped")
            branches[branch] = dict(branches[branch], state="STOPPED")
        elif op == "cancel_node":
            if node not in nodes or nodes[node]["state"] != "ACTIVE":
                raise SchemaInvalid("Only an active graph node can be cancelled")
            require_cancellable(conn, run_id, node)
            nodes[node] = dict(nodes[node], state="CANCELLED")
        elif op == "close_run":
            graph["closed"] = True
        resolved_ops.append(dict(source_index=index, op_digest=ids.sha256_of_obj(source), spec=spec))

    # Capture only prior subscriptions. compile_intents mutates the graph and
    # already checks the new basis before a settled intent can return to OPEN.
    prior_wakes = {key: dict(route["wake_condition"]) for key, route in graph.get("intents", {}).items()
                   if route["goal_version"] == request["goal_version"] and route.get("wake_condition")}
    v6_routes.compile_intents(conn, request, graph, resolved_ops, aliases)
    producers = {nid: entry["capability"] for nid, entry in nodes.items()}
    for item in resolved_ops:
        spec = item["spec"]
        if spec["op"] != "add_node":
            continue
        if branches.get(spec["branch"], {}).get("state") != "OPEN":
            raise SchemaInvalid(
                "A new node requires an open branch",
                details={"node": decision["ops"][item["source_index"]]["node"], "capability": spec["capability"]},
            )
        for ref in spec["depends_on"]:
            if ref not in nodes:
                raise SchemaInvalid(
                    "New dependency references an absent node",
                    details={"node": decision["ops"][item["source_index"]]["node"], "capability": spec["capability"]},
                )
            if scope == "run" and branches[nodes[ref]["branch"]].get("module_instance_id") and (
                    ref in spec["inputs"] or ref == spec.get("evidence_gate", {}).get("producer_node")):
                if harness_policy.active(conn, run_id):
                    raise ScopeDenied("Use the module's delivered artifact reference for this input or condition")
            if scope != "run" and nodes[ref]["branch"] != own_branch:
                raise ScopeDenied("A branch may reuse granted artifacts; a cross-branch dependency requires the Lead")
        for index, ref in enumerate(spec["inputs"]):
            if ref in nodes:
                if ref not in spec["depends_on"]:
                    raise SchemaInvalid("An input supplied by another node needs a dependency edge", details={
                        "node": spec["node"], "input_index": index, "upstream": ref,
                        "correction": "Add the producing node to depends_on."})
            elif ref not in visible_refs:
                raise ScopeDenied("Node input was not granted in this decision context", details={
                    "node": spec["node"], "input_index": index,
                    "correction": "Use a visible artifact reference or a declared upstream node."})
        try:
            minimum = v6_jobs.validate_node(
                conn,
                run_id,
                spec,
                node_ids=producers,
                limits=branches[spec["branch"]]["budget_limits"],
                pending_bindings=pending_bindings,
                budget_ref=module["budget_ref"] if module is not None else None,
                visible_refs=visible_refs,
                material_dependencies=[dep for dep in spec["depends_on"]
                                       if nodes[dep]["branch"] == spec["branch"] or
                                       not branches[nodes[dep]["branch"]].get("module_instance_id")],
            )
        except (SchemaInvalid, ScopeDenied) as exc:
            exc.details.setdefault("node", decision["ops"][item["source_index"]]["node"])
            exc.details.setdefault("capability", spec["capability"])
            raise
        if spec["node"] in staged_definitions:
            from . import recipe_stages
            recipe_stages.verify_commission(
                conn, run_id, staged_definitions[spec["node"]], spec, nodes, target_version=next_version
            )
        nodes[spec["node"]] = dict(spec, state="ACTIVE")
        if module_jobs is not None:
            module_jobs.append((spec, minimum))
    if staged_definitions:
        from . import recipe_stages
        recipe_stages.verify_instance_slot_consistency(list(staged_definitions), staged_definitions, nodes)
    for node, spec in nodes.items():
        if spec["state"] == "ACTIVE" and branches[spec["branch"]]["state"] == "OPEN":
            for dep in spec["depends_on"]:
                if nodes[dep]["state"] != "ACTIVE" or branches[nodes[dep]["branch"]]["state"] != "OPEN":
                    # Completed evidence is still available even after a branch is stopped.
                    if not _completed_dependency(conn, dep):
                        current = conn.execute("SELECT status FROM v6_nodes WHERE node_id=?", (node,)).fetchone()
                        if current is None or current["status"] not in v6_jobs.NODE_TERMINAL:
                            raise SchemaInvalid("The amendment leaves a live consumer of withdrawn work")
    try:
        list(TopologicalSorter({node: spec["depends_on"] for node, spec in nodes.items()}).static_order())
    except CycleError as exc:
        raise SchemaInvalid("Execution dependencies contain a cycle") from exc
    watches = [dict(watch, subject_ref=aliases.get(watch["subject_ref"], watch["subject_ref"]))
               for watch in decision["reconsider_when"]]
    for node, spec in nodes.items():
        if scope == "run" and spec.get("recipe_decision") and spec["state"] == "ACTIVE":
            trigger = {"event": "job_settled", "subject_ref": node}
            if trigger not in watches:
                watches.append(trigger)
    subjects = {*branches, *nodes, *visible_refs, run_id, "run", "objective"}
    if scope == "run":
        for mrow in conn.execute("SELECT module_instance_id, scope FROM v62_modules WHERE run_id=?", (run_id,)):
            subjects.add(mrow["module_instance_id"])
            subjects.add(mrow["scope"])
    else:
        subjects = {*visible_refs, own_branch, "run", run_id, "objective",
                    *(nid for nid, spec in nodes.items() if spec["branch"] == own_branch)}
        if module is not None:
            subjects.add(module["module_instance_id"])
            subjects.add(module["scope"])
    # A receipt in this turn can be watched without granting it as a node input.
    subjects.update(watch_citations)
    if scope == "run":
        successors = None
        for key, route in graph.get("intents", {}).items():
            wake = route.get("wake_condition")
            if (not wake or route["phase"] != "OPEN" or route["goal_version"] != request["goal_version"]
                    or wake in watches):
                continue
            if (wake["event"] == "claim_changed" and wake["subject_ref"] not in subjects
                    and wake == prior_wakes.get(key)):
                if successors is None:
                    from . import v6_goal
                    successors = v6_goal.visible_claim_successors(conn, run_id, visible_refs)
                successor = successors.get(wake["subject_ref"])
                if not successor:
                    raise SchemaInvalid(
                        f"Intent {key} has no visible successor for its claim watch. "
                        "Converge the intent with supporting evidence or withdraw its reopen operation.",
                        details={"field": f"intents[{key}].wake_condition", "intent": key,
                                 "reason": "inherited_claim_not_visible"})
                wake = dict(wake, subject_ref=successor)
            if wake not in watches:
                watches.append(wake)
    kept_watches = []
    dropped_watches = []
    new_node_ids = {
        item["spec"]["node"] for item in resolved_ops if item["spec"]["op"] == "add_node"
    }
    for index, watch in enumerate(watches):
        subject = watch["subject_ref"]
        if (watch["event"] == "job_settled" and subject not in subjects and subject in capabilities
                and harness_policy.active(conn, run_id)):
            # Resolve only Jobs commissioned in this validated submission. Older
            # nodes and other modules' results are outside this shorthand.
            local = [decision["ops"][row["source_index"]]["node"] for row in resolved_ops
                     if row["spec"]["op"] == "add_node" and row["spec"]["capability"] == subject]
            if len(local) > 1:
                raise SchemaInvalid("Choose the submitted node whose Job should wake this decision", details={
                    "field": f"reconsider_when[{index}].subject_ref", "reason": "watch_subject_ambiguous",
                    "options": local})
            if local:
                watch["subject_ref"] = subject = aliases[local[0]]
        if watch["event"] == "module_report":
            from . import v62_maturity
            if scope != "run" or not v62_maturity.enrolled(conn, run_id):
                raise ScopeDenied("Only the Run Lead can request an early module report")
            if subject not in ("run", run_id) and not conn.execute(
                "SELECT 1 FROM v62_modules WHERE run_id=? AND ? IN (module_instance_id,scope)",
                (run_id, subject),
            ).fetchone():
                raise SchemaInvalid(
                    "The report watch must identify this Run or one of its assigned modules",
                    details={
                        "field": f"reconsider_when[{index}].subject_ref",
                        "reason": "invalid_watch_subject",
                        "valid_subject_refs": sorted(subjects)[:25],
                    },
                )
            kept_watches.append(watch)
        elif (
            watch["event"] == "job_settled"
            and harness_policy.active(conn, run_id)
            and subject not in new_node_ids
            and (subject not in subjects or subject in nodes)
        ):
            # Resolve visible in-scope job_settled watches uniformly whether named by node_id
            # or job_id: filter by scope first, preserve every active visible node (e.g. shared
            # Job where one node was cancelled and a sibling node is still running), and drop as
            # already_settled only when all matching in-scope nodes are terminal.
            handled = False
            node_rows = conn.execute(
                "SELECT node_id, branch_id, status, job_id FROM v6_nodes "
                "WHERE run_id=? AND (node_id=? OR job_id=?) ORDER BY rowid",
                (run_id, subject, subject),
            ).fetchall()
            in_scope_rows = []
            for node_row in node_rows:
                b_id = node_row["branch_id"]
                b_in_scope = (
                    (b_id == own_branch)
                    if scope != "run"
                    else not conn.execute(
                        "SELECT 1 FROM v62_modules WHERE run_id=? AND branch_id=? "
                        "AND json_extract(grant_json,'$.communication')='isolated' LIMIT 1",
                        (run_id, b_id),
                    ).fetchone()
                )
                if b_in_scope:
                    in_scope_rows.append(node_row)
            if in_scope_rows:
                from . import v6_jobs
                terminal_states = v6_jobs.NODE_TERMINAL
                active_rows = [
                    r for r in in_scope_rows
                    if r["status"] not in terminal_states and r["node_id"] in subjects
                ]
                if active_rows:
                    for active_row in active_rows:
                        mapped = dict(watch, subject_ref=active_row["node_id"])
                        if mapped not in kept_watches:
                            kept_watches.append(mapped)
                    handled = True
                elif all(r["status"] in terminal_states for r in in_scope_rows):
                    last_row = in_scope_rows[-1]
                    dropped_watches.append({
                        "event": watch["event"],
                        "subject_ref": subject,
                        "node_id": last_row["node_id"],
                        "status": last_row["status"],
                        "reason": "already_settled",
                    })
                    handled = True
            if not handled:
                if subject in subjects:
                    kept_watches.append(watch)
                else:
                    raise SchemaInvalid(
                        f"Watch subject is outside the current graph and visible evidence: {subject}. "
                        "Omit reconsider_when to use default wakes.",
                        details={
                            "field": f"reconsider_when[{index}].subject_ref",
                            "reason": "invalid_watch_subject",
                            "valid_subject_refs": sorted(subjects)[:25],
                        },
                    )
        elif subject not in subjects:
            raise SchemaInvalid(
                f"Watch subject is outside the current graph and visible evidence: {subject}. "
                "Omit reconsider_when to use default wakes.",
                details={
                    "field": f"reconsider_when[{index}].subject_ref",
                    "reason": "invalid_watch_subject",
                    "valid_subject_refs": sorted(subjects)[:25],
                },
            )
        else:
            kept_watches.append(watch)
    if dropped_watches:
        if dropped_watches_out is not None:
            dropped_watches_out.extend(dropped_watches)
        if not kept_watches:
            # Never leave a wait decision silently asleep when its last custom watch was already settled.
            kept_watches = [
                {"event": "evidence_added", "subject_ref": "run"},
                {"event": "budget_changed", "subject_ref": "run"},
            ]
    return graph, resolved_ops, aliases, kept_watches


def branch_demand(graph, resolved, *, conn=None, run_id=None, original_decision=None, aliases=None):
    from . import v6_jobs
    active, additional = {}, Counter()
    new_branch_ids = {
        item["spec"]["branch"]
        for item in resolved
        if item["spec"]["op"] == "open_branch"
    }
    for branch in graph["branches"].values():
        if branch["state"] == "OPEN" and not branch.get("module_instance_id"):
            if conn is not None and run_id:
                is_new = branch["branch"] in new_branch_ids
                if v6_jobs.branch_limits_auto_pooled(
                    conn,
                    run_id,
                    branch["branch"],
                    branch,
                    original_decision=original_decision if is_new else None,
                    aliases=aliases if is_new else None,
                ):
                    continue
            active[branch["branch"]] = branch["budget_limits"]
    for item in resolved:
        if item["spec"]["op"] == "open_branch":
            if conn is not None and run_id and v6_jobs.branch_limits_auto_pooled(
                conn,
                run_id,
                item["spec"]["branch"],
                item["spec"],
                original_decision=original_decision,
                aliases=aliases,
            ):
                continue
            additional.update(item["spec"]["budget_limits"])
    return active, additional


def funding_pin(conn, run_id):
    # Only parent funding events can change original Job exposure in this Run.
    # The indexed latest event also fences an ABA transfer between branches.
    row = conn.execute("""SELECT b.limits_json,b.spent_json,b.reserved_json,
        (SELECT event_id FROM events WHERE subject_kind IN ('budget','project_budget','change')
         ORDER BY event_id DESC LIMIT 1)
        FROM budgets b JOIN runs r USING(budget_ref) WHERE r.run_id=?""",
        (run_id,)).fetchone()
    return tuple(row) if row else None


def funding_terms(conn, run_id, resources):
    """Describe the actual funding premises of this branch, outside the graph writer."""
    keys = tuple(sorted(key for key, amount in resources.items() if amount > 0))
    budget = conn.execute("""SELECT r.project_ref,b.* FROM runs r JOIN budgets b USING(budget_ref)
                            WHERE r.run_id=?""", (run_id,)).fetchone()
    if not budget or not keys:
        return None
    project = budget["project_ref"]
    def lines(values):
        return tuple((key, values[key]) for key in keys if key in values)
    project_limits = tuple(sorted((item["item_id"], item["version"], ids.canonical_json(item["value"]))
                                  for item in budgets._formal_project_limits(conn, project)
                                  if item["value"]["resource"] in keys))
    phase = budgets._current_phase(conn, project) or {}
    phase_limits = lines(phase.get("limits", {}))
    workspace = conn.execute("""SELECT b.limits_json FROM p0_workspace w JOIN budgets b USING(budget_ref)
                                WHERE w.project_ref=?""", (project,)).fetchone()
    workspace_limits = lines(json.loads(workspace[0])) if workspace else ()
    used, held = budgets._project_usage(conn, project, lines=set(keys))
    return (keys, *(lines(json.loads(budget[column])) for column in ("limits_json", "spent_json", "reserved_json")),
            project_limits, workspace_limits, (phase.get("phase_id"), phase_limits) if phase_limits else (),
            lines(used), lines(held))


def check_funding(conn, run_id, demand):
    active, additional = demand
    if not additional:
        return
    row = conn.execute("SELECT b.limits_json,b.spent_json,b.reserved_json,b.budget_ref FROM budgets b "
                       "JOIN runs r USING(budget_ref) WHERE r.run_id=?", (run_id,)).fetchone()
    if not row:
        raise BudgetExceeded("A Run budget is required for a funded branch")
    limits, spent, reserved = map(json.loads, tuple(row)[:3])
    available = budgets._available(limits, spent, reserved)
    # A branch ceiling promises its still-unused portion. Closed-branch and other Run
    # charges already reduced the parent room. Count each original Job once.
    from .v6_branch_budget import exposure
    promised = Counter()
    for branch_id, ceilings in active.items():
        used = exposure(conn, branch_id)
        promised.update({key: max(0, limit - used.get(key, 0)) for key, limit in ceilings.items()})
    # Formal project caps and workspace limits span Run boundaries; use the admission
    # owner's calculation, including other Runs' cumulative spending and held exposure.
    requested = {key: promised[key] for key in additional}
    for refusal in budgets._project_reservation_errors(conn, row["budget_ref"], requested):
        for line in refusal.details.get("shortfalls", [refusal.details]):
            key = line["key"]
            available[key] = min(available.get(key, 0), line["available"])
    for resource in additional:
        room = available.get(resource, 0)
        if promised[resource] > room:
            current = max(0, promised[resource] - additional[resource])
            remaining = max(0, room - current)
            raise BudgetExceeded(
                f"New branches requested {additional[resource]} {resource}; at most {remaining} "
                f"{resource} can be newly committed. Revise the branch ceilings and resubmit.",
                details={"resource": resource, "requested": additional[resource],
                         "available_for_new_branches": remaining, "prior_open_obligations": current,
                         "parent_remaining": room})
