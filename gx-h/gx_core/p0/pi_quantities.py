"""The Lead's reading of explicit PI counts, and the Job evidence for its chosen measure."""
import json
import re
from decimal import Decimal

from .. import budgets
from ..capabilities import registry
from ..domain import ids
from ..errors import GxError, SchemaInvalid, ScopeDenied, StaleRevision
from ..persistence import store
from . import intent, manifest, v621_metrics, v6_jobs

POLICY = "gx.pi-quantities/1"
EVENT = "research.pi.quantities"
GENERATED_ENTITIES = "gx.cohort.unique_entities_generated"
TEXT = {"type":"string", "minLength":1}
MEASUREMENT = {"type":"object", "additionalProperties":False,
    "required":["capability","inputs","parameters","output_name","metric_id","unit"], "properties":{
        "capability":TEXT, "inputs":{"type":"array","items":TEXT,"uniqueItems":True}, "parameters":{"type":"object"},
        "output_name":TEXT, "metric_id":TEXT, "unit":TEXT}}
FIELD = {"type":"array", "description": (
    "Optional: bind explicit PI minimum counts to exact PI quotes (omitting leaves read-only catalog search unaffected; "
    "[] explicitly declares none). Copy quantity_text verbatim as a single numeric minimum (not a range); use item_id for "
    "a named quantitative_commitment and source_version after clarifications. When known, attach measurement (capability, "
    "ordered visible inputs, parameters, integer output_name/metric_id/unit, or gx.cohort.unique_entities_generated / entities "
    "for generated_cohort). Do not bind dates, identifiers, or illustrative numbers."),
    "items":{"type":"object","additionalProperties":False,"required":["quote","quantity_text","minimum"],
             "properties":{"quote":TEXT,"quantity_text":TEXT,"minimum":{"type":"integer","minimum":1},
                           "source_version":{"type":"integer","minimum":1},"item_id":TEXT,"measurement":MEASUREMENT}}}


def _latest(conn, rid):
    return conn.execute("SELECT event_id,payload_json FROM events WHERE run_id=? AND kind=? "
                        "ORDER BY event_id DESC LIMIT 1", (rid, EVENT)).fetchone()


def _current_bindings(conn, rid, row):
    if not row:
        return {}
    from . import research_closeout
    withdrawals = research_closeout._withdrawals(conn, rid)
    named = intent.active_items(conn, rid, "quantitative_commitment")
    result = {}
    for binding in json.loads(row["payload_json"])["bindings"]:
        key = binding.get("item_id")
        if key:
            if key not in named:
                continue
            if named[key]["version"] != binding["source_version"] and conn.execute("""
                SELECT 1 FROM p0_intent_versions WHERE run_id=? AND item_id=? AND version>?
                AND (status<>'active' OR instr(coalesce(json_extract(value_json,'$'),''),?)=0) LIMIT 1""",
                (rid, key, binding["source_version"], binding["quote"])).fetchone():
                continue
        else:
            source = intent.read_item(conn, rid, "objective", binding["source_version"])["value"]
            revoked = [w["quote"] for w in withdrawals if w.get("goal_version") == binding["source_version"]]
            if binding["quote"] not in research_closeout._remaining_text(source, revoked):
                continue
        result[binding["id"]] = binding
    return result


def description(conn, rid):
    row = _latest(conn, rid)
    bound = list(_current_bindings(conn, rid, row).values())
    if not row:
        return {"status": "pending", "bindings": []}
    receipt = json.loads(row["payload_json"])
    interpretation = receipt["interpretation"] if bound or not receipt["bindings"] else "no_active_declared_count"
    return {"status": "recorded", "bindings": bound, "interpretation": interpretation,
            "last_interpreted_goal_version": receipt["goal_version"]}


def _check_quantity(source, quote, token, minimum):
    # Codex selects the literal. Check its numeric value and boundaries in the PI source
    # without guessing which of the other figures in an objective are commitments.
    if not quote.strip() or quote not in source or not token.strip() or token not in quote:
        raise SchemaInvalid(
            "Quote the PI source and copy its quantity expression verbatim.",
            details={"reason": "invalid_pi_quantity", "field": "pi_quantities"},
        )
    if not any(c.isdecimal() for c in token):
        return  # The authenticated Lead interprets spelled-out counts in the original language.
    if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?", token) or Decimal(token.replace(",", "")) != minimum:
        raise SchemaInvalid(
            "The typed minimum needs the complete numeric expression selected from the PI clause (use a single number, not a range).",
            details={"reason": "invalid_pi_quantity", "field": "pi_quantities"},
        )
    for occurrence in re.finditer(re.escape(quote), source):
        for found in re.finditer(re.escape(token), quote):
            start, end = occurrence.start() + found.start(), occurrence.start() + found.end()
            left, right = source[:start], source[end:]
            if not (re.search(r"[0-9A-Za-z_+−-]$|\d[.,]$", left)
                    or re.match(r"\d|[.,]\d|[eE][+-]?\d", right)):
                return
    raise SchemaInvalid(
        "The selected quantity is part of another number or identifier in the PI source.",
        details={"reason": "invalid_pi_quantity", "field": "pi_quantities"},
    )


def record(conn, task, identity, clauses):
    """The opening receipt records what the authenticated Lead declared about this PI Goal."""
    rid, version = task["run_id"], task["goal_version"]
    snapshot = json.loads(task["snapshot_json"])
    if task["scope"] != "run" or "pi_quantity_scope" not in snapshot:
        raise ScopeDenied("Only the Run Lead can bind PI quantities in this study.")
    previous = _latest(conn, rid)
    bindings = _current_bindings(conn, rid, previous)
    if previous and not clauses:
        return description(conn, rid)
    visible = set(json.loads(task["visible_refs_json"]))
    for clause in clauses:
        key = clause.get("item_id", "objective")
        current = intent.read_item(conn, rid, key)
        source_version = clause.get("source_version", current["version"])
        quote, token, minimum = clause["quote"], clause["quantity_text"], clause["minimum"]
        retained = next((b for b in bindings.values() if b.get("item_id") == key
                         and b["quote"] == quote and b["quantity_text"] == token), None)
        if key != "objective" and (current["item_type"] != "quantitative_commitment" or
                current["status"] != "active" or (current["version"] != source_version and
                (not retained or retained["source_version"] != source_version))):
            raise SchemaInvalid("Use the exact current named PI quantitative commitment.",
                                details={"reason": "invalid_pi_quantity", "field": "pi_quantities"})
        item = intent.read_item(conn, rid, key, source_version)
        if key == "objective" and source_version != version:
            source = next((p["text"] for p in snapshot.get("prior_pi_objectives", ())
                           if p["goal_version"] == source_version), "")
        else:
            source = item["value"]
            if key == "objective":
                from .research_closeout import _remaining_text
                source = _remaining_text(source, snapshot.get("withdrawn_goal_passages", ()))
        _check_quantity(source, quote, token, minimum)
        if retained:
            source_version = retained["source_version"]
        bind_id = "quantity_" + ids.sha256_of_obj([rid,key,source_version,quote,token])[:32]
        prior = bindings.get(bind_id)
        if prior and prior["minimum"] != minimum:
            raise SchemaInvalid("A revised PI quantity needs its amended PI source.",
                                details={"reason": "invalid_pi_quantity", "field": "pi_quantities"})
        new = {**clause, "source_version":source_version, "id":bind_id}
        if key == "objective":
            new.pop("item_id", None)
        if measure := clause.get("measurement"):
            if prior and "measurement" in prior and ids.canonical_json(prior["measurement"]) != ids.canonical_json(measure):
                raise SchemaInvalid("The counted method, inputs and output are already bound to this PI clause.",
                                    details={"reason": "invalid_pi_quantity", "field": "pi_quantities"})
            if "@" not in measure["capability"] or set(measure["inputs"]) - visible:
                raise ScopeDenied("Name a versioned method and only inputs visible to the Run Lead.")
        elif prior and "measurement" in prior:
            new["measurement"] = prior["measurement"]
        bindings[bind_id] = new
    values = list(bindings.values())
    if not previous or json.loads(previous["payload_json"])["bindings"] != values:
        store.append_event(conn,run_id=rid,kind=EVENT,actor=identity["thread_id"],subject_kind="goal",subject_id=rid,
            payload={"goal_version":version, "objective_sha256":ids.sha256_of_obj(snapshot["goal"]),
                     "interpretation":"count_declared_by_lead" if values else "no_count_declared_by_lead",
                     "bindings":values,
                     **{k:identity[k] for k in ("task_id","thread_id","turn_id","call_id")}})
    return description(conn, rid)


def _measurement(conn, rid, measure, visible):
    """Reuse admission's actual input binder and declared output reader without submitting a Job."""
    method = measure["capability"]
    if set(measure["inputs"]) - visible:
        return None
    spec = {"node":"pi-quantity","branch":"run","capability":method,
            "inputs":measure["inputs"],"parameters":measure["parameters"],"depends_on":[]}
    try:
        view = registry.candidate(conn, method)
        output = next((d for d in view["manifest"]["outputs"] if d["name"] == measure["output_name"]), {})
        metric = output.get("metric_specs", {}).get(measure["metric_id"], {})
        if measure["metric_id"] == GENERATED_ENTITIES:
            if (measure["unit"] != "entities" or output.get("kind", "").split(":")[-1] != "generated_cohort" or
                    output.get("nature") not in ("analysis", "model_prediction")):
                return None
        elif metric.get("op") != "integer/1" or metric.get("unit") != measure["unit"] or metric.get("scale", 1) != 1:
            return None
        demand = v6_jobs.validate_node(conn, rid, spec, limits={})
        if not registry.active_view(conn, view,run_id=rid)["environment"]["ready"]:
            return None
        inputs, parameters = v6_jobs.bind_inputs(conn,rid,method,view,measure["inputs"],measure["parameters"],writable=False)
    except (GxError, OSError, ValueError):
        return None
    return inputs, parameters, view["manifest_sha256"], demand


def _scalar_progress(conn, rid, measure, metrics, inputs, parameters, digest):
    best, refs = 0, []
    for metric in metrics.values():
        cap = metric.get("method", {})
        if (metric.get("schema") != v621_metrics.SCHEMA or metric["metric_id"] != measure["metric_id"]
                or metric["unit"] != measure["unit"] or metric["output_name"] != measure["output_name"]
                or cap.get("sha256") != digest or metric.get("op") != "integer/1"
                or f"{cap.get('id')}@{cap.get('version')}" != measure["capability"]):
            continue
        try:
            admission = manifest.read_manifest(conn, metric["job_id"])["admission"]
            if ({i["role"]:i["artifact_ref"] for i in admission["inputs"]} != inputs or
                    ids.canonical_json(admission["parameters"]) != ids.canonical_json(parameters)):
                continue
            # A released module can cite a metric; credit only its immutable producing Job bytes.
            exact = next((m for m in v621_metrics.from_output(conn,rid,metric["artifact_ref"])
                          if m["metric_ref"] == metric["metric_ref"] and m.get("schema") == v621_metrics.SCHEMA), None)
            if not exact or type(exact["value"]) is not int or exact["value"] < best:
                continue
            best, refs = exact["value"], [exact["artifact_ref"]]
        except (GxError, OSError, ValueError):
            continue
    return best, refs


def prepare(conn, task, metrics):
    """Resolve only a deficient, applicable measurement. The writer rechecks resource availability."""
    rid = task["run_id"]
    row = _latest(conn, rid)
    bindings = _current_bindings(conn,rid,row)
    visible = set(json.loads(task["visible_refs_json"]))
    result = []
    generated = None
    for binding in bindings.values():
        measure = binding.get("measurement")
        if not measure or not (call := _measurement(conn, rid, measure, visible)):
            continue
        inputs, parameters, digest, demand = call
        unreadable = []
        if measure["metric_id"] == GENERATED_ENTITIES:
            from . import candidate_cohort
            if generated is None:
                generated = candidate_cohort.generated_progress(conn, rid, visible)
            best, refs, unreadable = generated
        else:
            best, refs = _scalar_progress(conn, rid, measure, metrics, inputs, parameters, digest)
        if best < binding["minimum"]:
            progress = {"measurement_status": "verified" if refs else "no_matching_verified_output",
                        "remaining": binding["minimum"] - best}
            if unreadable:
                progress = {"measurement_status": "verified_lower_bound", "unreadable_jobs": unreadable,
                            "remaining_upper_bound": binding["minimum"] - best}
            result.append({"id":binding["id"], "quote":binding["quote"], "minimum":binding["minimum"], "observed":best,
                **progress,
                "unit":measure["unit"], "metric_id":measure["metric_id"], "output_name":measure["output_name"],
                "capability":measure["capability"],"evidence":refs,"inputs":measure["inputs"],"demand":demand})
    return (row["event_id"] if row else None, result)


def actionable(conn, task, prepared):
    if not prepared:
        return []
    rid = task["run_id"]
    observed_event, candidates = prepared
    current = _latest(conn, rid)
    if (current["event_id"] if current else None) != observed_event:
        raise StaleRevision("A PI count binding changed while preparing this close. Reconsider using its current measurement.",
                            details={"reason":"pi_quantity_binding_changed"})
    if not candidates:
        return []
    result = []
    budget_ref = budgets.budget_for(conn, run_id=rid)
    for candidate in candidates:
        try:
            budgets.check_job_room(conn, budget_ref, candidate["id"], candidate["demand"])
            manifest.check_capability(conn,rid,candidate["capability"])
        except GxError:
            continue
        result.append({k:v for k,v in candidate.items() if k != "demand"})
    return result
