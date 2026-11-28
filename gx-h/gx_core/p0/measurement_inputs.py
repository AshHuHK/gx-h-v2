"""Preregister all inputs to one model comparison and its minimum population coverage."""
from decimal import Decimal
from fractions import Fraction

from ..errors import SchemaInvalid, ScopeDenied
from . import v62_outputs

SCHEMA = "gx.measurement-spec/3"


def freeze(conn, run, prediction, output, endpoint, *, visible, scope, through):
    method = prediction["method"]
    bindings = method.get("input_bindings", [])
    roles = [b["role"] for b in bindings]
    refs = [b["artifact_ref"] for b in bindings]
    primary = endpoint["input_role"]
    if (len(roles) < 2 or sorted(roles) != endpoint["source_roles"] or len(set(refs)) != len(refs)
            or not endpoint["metric_definition"] or endpoint["missing_parameters"]
            or output.get("nature") != "analysis" or prediction.get("target") != "analysis"):
        raise SchemaInvalid("Bind each role on the named analysis output once, with distinct artifacts and a complete metric.")
    if visible is None or not set(refs) <= visible:
        raise ScopeDenied("Every registered input must be visible in this decision.")
    observed = [b for b in bindings if b["kind"] == "observed"]
    if (len(observed) != 1 or observed[0]["role"] != primary
            or prediction.get("data_refs") != [observed[0]["artifact_ref"]]
            or not any(b["kind"] == "model" for b in bindings)):
        raise SchemaInvalid("Identify the observed comparator in data_refs and input_role, and bind the model separately.")
    coverage = method.get("coverage")
    if coverage is None:
        raise SchemaInvalid("Register the whole population size, count endpoint and minimum coverage for this comparison.")
    count = output["metric_specs"].get(coverage["count_metric_id"], {})
    if (count.get("op") != "integer/1" or count.get("unit") != "1"
            or count.get("scope", {}) != endpoint["metric_definition"].get("scope", {})
            or type(coverage["denominator"]) is not int or coverage["denominator"] <= 0
            or type(coverage["minimum"]) not in (int, float) or not 0 < coverage["minimum"] <= 1
            or not coverage["scope"].strip()):
        raise SchemaInvalid("Coverage requires a dimensionless count on the same output and selection, its whole "
                            "population size and scope, and a minimum fraction above zero and at most one.")
    pins = []
    for binding in sorted(bindings, key=lambda b: b["role"]):
        fact = v62_outputs.classify(conn, run, binding["artifact_ref"], scope=scope, through_event=through)
        source = input_source(conn, run, binding, fact, endpoint["applicability"])
        if source is None:
            raise SchemaInvalid(f"The published input for role {binding['role']} lacks its registered provenance or scope.")
        pins.append({**binding, "sha256": fact["sha256"], "source_kind": source})
    endpoint.update(schema=SCHEMA, input_bindings=pins, coverage={**coverage, "count_definition": count})


def input_source(conn, run, binding, fact, applicability):
    """An acquired comparator supplies the population scope. A model is separately attributable."""
    kind = fact["record_kind"]
    if kind in {"test_fixture", "conflicting_acquisition", "ambiguous_transfer", "execution_failure"}:
        return None
    pub = v62_outputs._publication(conn, run, binding["artifact_ref"])
    if binding["kind"] == "model":
        if fact["nature"] == "model_prediction" and kind in {"job_output", "transferred_output"}:
            return kind
        if pub["origin"] == "INGEST" and pub["source_role"] == "model_prediction" and kind == "unclassified":
            return "supplied_model"
    elif binding["kind"] == "observed":
        if (fact["nature"] == "observed" and fact.get("original_inputs_grounded")
                and set(fact["applicability_scopes"]) == {applicability}):
            return kind
    elif binding["kind"] == "auxiliary" and (pub["origin"] == "INGEST" or kind == "job_output"):
        return kind if kind != "unclassified" else "supplied_input"
    return None


def same_versions(bindings, inputs, *, chronology):
    fields = ("role", "sha256") if chronology else ("role", "artifact_ref", "sha256")
    return sorted(tuple(p[k] for k in fields) for p in bindings) == sorted(tuple(p[k] for k in fields) for p in inputs)


def at_admission(conn, spec, admission):
    for binding in spec["input_bindings"]:
        run = admission["run_id"]
        fact = v62_outputs.classify(conn, run, binding["artifact_ref"],
                                    scope=admission["owner"].get("branch_id") or "run",
                                    through_event=admission["provenance_cursor"])
        if input_source(conn, run, binding, fact, spec["applicability"]) != binding["source_kind"]:
            return False
    return True


def coverage_reading(rule, metrics, metric_schema):
    count = next((m for m in metrics if m["metric_id"] == rule["count_metric_id"] and m["schema"] == metric_schema), None)
    n = count["value"] if count else None
    d = rule["denominator"]
    fraction = Fraction(n, d) if type(n) is int and 0 <= n <= d else None
    return {**{k: rule[k] for k in ("count_metric_id", "denominator", "scope", "minimum")},
            "numerator": n, "count_metric_ref": count["metric_ref"] if count else None,
            "eligible": fraction is not None and fraction >= Decimal(str(rule["minimum"]))}
