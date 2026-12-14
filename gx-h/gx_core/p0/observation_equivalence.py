"""Explicit observation replacement. Use the graph's existing grants, binding and Job receipts."""
import json

from ..errors import GxError, SchemaInvalid, StaleRevision
from . import capability_views, manifest as execution, observation_contract, scientific_readings, scientific_units
from . import v621_metrics, v6_jobs


def _node(conn, rid, node):
    row = conn.execute("""SELECT n.status,n.job_id,n.result_ref,m.completion_sha256 FROM v6_nodes n
        LEFT JOIN p0_execution_manifests m ON m.job_id=n.job_id
        WHERE n.run_id=? AND n.node_id=?""", (rid, node)).fetchone()
    return list(row) if row else None


def _publication(conn, rid, ref):
    row = conn.execute("SELECT sha256 FROM artifacts WHERE run_id=? AND artifact_ref=? AND published=1",
                       (rid, ref)).fetchone()
    return row[0] if row else None


def recheck(conn, request):
    """Fence mutable premises inside adoption. The graph and capability pins are checked by the caller."""
    rid, pins = request["run_id"], request["observation_pins"]
    if (any(_node(conn, rid, key) != value for key, value in pins["nodes"].items())
            or any(_publication(conn, rid, ref) != sha for ref, sha in pins["sources"].items())):
        raise StaleRevision("The observation or its source changed during preparation",
                            details={"reason": "observation_context_changed"})


def _provider(conn, rid, spec, local):
    """Mirror the grant that the Job will seal. A capability version is not a plugin version."""
    if local:
        return scientific_readings.provider({"module_capability": local["descriptor"]})
    revision = capability_views.latest(conn, rid)
    if revision:
        grant = next((row for row in revision["catalog"] if row["capability_version"] == spec["capability"]), None)
        return scientific_readings.provider({"goal_capability": grant})
    return None


def _binding(conn, rid, spec, pins, pending=None):
    view, local = v6_jobs.authorized_method(conn, rid, spec, pending)
    # Wait-only dependencies are not observations. Resolve named producer outputs by their actual publications.
    for key in spec["inputs"]:
        row = _node(conn, rid, key)
        if row:
            pins["nodes"].setdefault(key, row)
    edges = []
    refs = v6_jobs._dependencies(conn, dict(run_id=rid, node_id=spec["node"]),
                                dict(spec, depends_on=[]), graph_inputs=edges)
    if not refs:
        return None
    for ref in refs:
        if ref not in pins["sources"]:
            if not (sha := _publication(conn, rid, ref)):
                return None
            pins["sources"][ref] = sha
    inputs, params = v6_jobs.bind_inputs(
        conn, rid, spec["capability"], view, list(refs), spec["parameters"], writable=False,
        module_binding=local, graph_inputs=edges, input_role_order=spec.get("input_role_order"),
        input_edges=spec.get("input_edges"))
    subscription = v6_jobs.condition_parameters(conn, rid, spec["branch"], spec, local, params, [], {})
    if any(v.get("unit_status", "RESOLVED") != "RESOLVED"
           for v in (subscription or {}).get("subscribed", {}).values()):
        return None
    definition = observation_contract.describe(view["manifest"], params, plugin=_provider(conn, rid, spec, local))
    # An omitted calibration or mask may alter the measurement as much as the primary signal.
    if (definition is None or inputs.keys() != set(definition["source_roles"])
            or not set(inputs.values()) <= set(refs)):
        return None
    return dict(definition=definition, sources=inputs, manifest_sha256=view["manifest_sha256"],
                **observation_contract.scope_pin(conn, rid))


def _compare(left, right):
    if not left or not right:
        return "unknown", "binding_or_definition"
    status, why = observation_contract.compare(left["definition"], right["definition"])
    if status != "equivalent":
        return status, why
    a, b = left["sources"], right["sources"]
    if len(a) == len(b) == 1:
        same = next(iter(a.values())) == next(iter(b.values()))
    elif a.keys() != b.keys():
        return "unknown", "source_roles"
    else:
        same = a == b
    return ("equivalent", None) if same else ("incompatible", "source")


def prepare(conn, request, previous, graph, ops, indices, allowed, pending):
    rid = request["run_id"]
    before = json.loads(previous) if previous else {"nodes": {}}
    pins = dict(nodes={}, sources={})
    baselines = {}
    for item in ops:
        spec = item["spec"]
        if "equivalent_to" not in spec:
            continue
        index = item["source_index"]
        local = request["decision"]["ops"][index]["node"]
        field = f"ops[{indices.get(local, index)}].equivalent_to"

        def reject(status, why):
            raise SchemaInvalid("Cannot establish the same observation definition", details={
                "field": field, "reason": "observation_" + status, "mismatch": why})

        key = spec["equivalent_to"]
        old = before["nodes"].get(key)
        if (not old or old["state"] != "ACTIVE" or old["capability"] not in allowed
                or before["branches"][old["branch"]].get("module_instance_id") != request.get("module_instance_id")
                or (request["scope"] != "run" and old["branch"] != spec["branch"])):
            reject("unknown", "reference")
        row = pins["nodes"].setdefault(key, _node(conn, rid, key))
        if not row:
            reject("unknown", "reference")
        try:
            left = _binding(conn, rid, old, pins)
            right = _binding(conn, rid, spec, pins, pending)
        except GxError:
            reject("unknown", "binding")
        status, why = _compare(left, right)
        if status != "equivalent":
            reject(status, why)
        if row[1] and (conflict := _check_job(conn, rid, left, row[1], reference=True)):
            reject("unknown", conflict)
        baselines[old["capability"]] = left["manifest_sha256"]
        proof = dict(right, reference=left)
        spec["observation_match"] = graph["nodes"][spec["node"]]["observation_match"] = proof
    pins["references"] = sorted(baselines)
    request["observation_pins"] = pins
    return baselines


def check_dispatch(conn, rid, spec, view, inputs, params, local):
    match = spec.get("observation_match")
    effective = observation_contract.describe(view["manifest"], params, plugin=_provider(conn, rid, spec, local))
    if (not match or match["manifest_sha256"] != view["manifest_sha256"]
            or inputs != match["sources"] or not scientific_units.same_value(match["definition"], effective)):
        raise SchemaInvalid("The admitted observation binding changed", details={"reason": "observation_unknown"})


def _check_job(conn, rid, match, job_id, *, reference=False):
    try:
        if "scope_rule" in match and match["scope_rule"] != observation_contract.SCOPE_RULE:
            return "observation_unverified"
        sealed = execution.read_manifest(conn, job_id)
        adm = sealed["admission"]
        bound = {entry["role"]: entry["artifact_ref"] for entry in adm["inputs"]}
        if (adm["run_id"] != rid or adm["capability"]["sha256"] != match["manifest_sha256"]
                or len(bound) != len(adm["inputs"]) or bound != match["sources"]):
            return "observation_binding_changed"
        definition = match["definition"]
        decl, = [d for d in adm["output_declarations"] if d["name"] == definition["output_name"]]
        metric = decl["metric_specs"][definition["metric_id"]]
        scale = scientific_readings.Scale.declared(metric["unit"], plugin=scientific_readings.provider(adm),
                                                    metric=definition["metric_id"], kind=metric.get("quantity_kind"))
        if (scale.unit, scale.kind) != (definition["unit"], definition["kind"]):
            return "observation_scale_changed"
        actual = observation_contract.condition_values(metric, adm["parameters"])
        if not scientific_units.same_value(actual, definition["conditions"]):
            return "observation_condition_changed"
        # A failed computation may need replacement. A successful physical Job can
        # refute the claim even when its graph node failed or was withdrawn.
        if reference and (sealed["completion"] or {}).get("status") != "SUCCEEDED":
            return None
        output, = [o for o in sealed["completion"]["outputs"] if o["output_name"] == definition["output_name"]]
        readings = v621_metrics.from_output(conn, rid, output["artifact_ref"], assess_scope="scope_rule" in match)
        reading, = [m for m in readings if m["metric_id"] == definition["metric_id"]]
        if "scope_rule" in match:
            if issue := reading.get("scope_issue"):
                return issue
            return None if reading["schema"] == v621_metrics.SCHEMA else "observation_unverified"
        if reading["schema"] != v621_metrics.SCHEMA:
            return "observation_unverified"
        # Reproduce the merged scope used by already pinned graph revisions.
        for key, value in definition["conditions"].items():
            if key in definition["scope"] and not scientific_units.same_value(value, reading["scope"].get(key)):
                return "observation_scope_conflict"
    except (GxError, ValueError, TypeError, KeyError, IndexError):
        return "observation_unverified"
    return None


def reference_state(conn, rid, spec):
    return _node(conn, rid, spec["equivalent_to"])


def reference_conflict(conn, rid, spec, row):
    if not row or not (match := spec.get("observation_match")):
        return "observation_unverified"
    if row[1]:
        return _check_job(conn, rid, match["reference"], row[1], reference=True)
    return None


def settlement(conn, rid, spec, job_id, reference):
    match = spec.get("observation_match")
    reason = reference_conflict(conn, rid, spec, reference) or _check_job(conn, rid, match, job_id)
    return dict(equivalent_to=spec["equivalent_to"], status="rejected" if reason else "confirmed", reason=reason)


def current_equivalence(conn, rid, node_id, *, cursor=None, goal_version=None):
    """Read one direct relation from the authorized graph. Never follow a chain or change a settlement."""
    row = conn.execute("""SELECT n.spec_json,e.payload_json,e.kind FROM v6_nodes n JOIN events e
        ON e.run_id=n.run_id AND e.subject_id=n.node_id AND e.kind='v6.node.settled'
        WHERE n.run_id=? AND n.node_id=? AND (? IS NULL OR e.event_id<=?)""",
        (rid, node_id, cursor, cursor)).fetchone()
    if not row:
        return None
    event = json.loads(row["payload_json"])
    if goal_version is not None:
        from . import v621_goal_scope
        if not v621_goal_scope.applies(conn, rid, row, event, goal_version):
            return None
    claim = event.get("observation_equivalence")
    if not claim:
        return None
    spec = json.loads(row["spec_json"])
    match = spec["observation_match"]
    old = spec["equivalent_to"]
    own = _check_job(conn, rid, match, event["job_id"])
    status = claim["status"]
    reason = claim["reason"] or own
    if status == "confirmed":
        if own:
            status = "rejected"
        else:
            baseline = reference_state(conn, rid, spec)
            if not baseline:
                status, reason = "rejected", "observation_unverified"
            elif baseline[1] and (cursor is None or _succeeded_by(conn, rid, old, baseline[1], cursor)):
                reason = reference_conflict(conn, rid, spec, baseline)
                if reason:
                    status = "rejected" if reason == "observation_unverified" else "baseline_refuted"
    return dict(node_id=node_id, equivalent_to=old, settled_status=claim["status"],
                current_status=status, candidate_self_valid=own is None, reason=reason)


def _succeeded_by(conn, rid, node_id, job_id, cursor):
    # A cancelled subscriber can settle before the physical owner. A reused
    # Job can also predate the point where this node first subscribed to it.
    return conn.execute("""SELECT 1 FROM events e JOIN p0_execution_manifests m ON m.job_id=e.subject_id
        WHERE e.run_id=? AND e.subject_id=? AND e.kind='job.transition' AND e.new_state='SUCCEEDED'
          AND (? IS NULL OR e.event_id<=?)
          AND (json_extract(m.admission_json,'$.owner.node_id')=? OR EXISTS (
            SELECT 1 FROM events s WHERE s.run_id=e.run_id AND s.subject_id=?
              AND s.kind IN ('v6.node.subscribed','v6.node.settled')
              AND json_extract(s.payload_json,'$.job_id')=e.subject_id AND (? IS NULL OR s.event_id<=?)))
        LIMIT 1""", (rid, job_id, cursor, cursor, node_id, node_id, cursor, cursor)).fetchone() is not None


def relations(conn, rid, node_ids, *, cursor=None, goal_version=None):
    """Callers pass only direct claims visible to this seat."""
    return [item for node in node_ids
            if (item := current_equivalence(conn, rid, node, cursor=cursor, goal_version=goal_version))]


def audit_relations(conn, rid, cursor):
    """An explicit re-evaluation may include older goal versions but never a module's private graph."""
    rows = conn.execute("""SELECT n.node_id FROM v6_nodes n
        WHERE n.run_id=? AND json_type(n.spec_json, '$.equivalent_to')='text'
        AND NOT EXISTS (SELECT 1 FROM v62_modules m WHERE m.run_id=n.run_id AND m.branch_id=n.branch_id)
        ORDER BY n.rowid""", (rid,))
    return relations(conn, rid, (row[0] for row in rows), cursor=cursor)


def prepare_review(conn, rid, claims, goal_version, *, pins=None):
    """Freeze both endpoints so a shared physical completion cannot race the reader."""
    pins = pins if pins is not None else dict(nodes={}, sources={})
    for key in claims.keys() | set(claims.values()):
        pins["nodes"].setdefault(key, _node(conn, rid, key))
    review = dict(run_id=rid, observation_pins=pins)
    if checks := relations(conn, rid, claims, goal_version=goal_version):
        review["observation_equivalences"] = checks
    return review


def review_decision(conn, request, graph):
    """Referencing either result alone asserts no equality."""
    claims = {node: spec["equivalent_to"] for node, spec in graph["nodes"].items()
              if "equivalent_to" in spec and not graph["branches"][spec["branch"]].get("module_instance_id")}
    if claims:
        request.update(prepare_review(conn, request["run_id"], claims, request["goal_version"],
                                      pins=request.get("observation_pins")))
