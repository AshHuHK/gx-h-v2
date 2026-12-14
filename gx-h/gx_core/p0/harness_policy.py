"""Freeze the research control contract independently of scientific evidence grading."""
VERSION = "gx.harness/3"


def enabled(snapshot):
    return (snapshot or {}).get("harness_policy") == VERSION


def version(conn, run_id):
    row = conn.execute(
        "SELECT json_extract(inputs_json, '$.inputs.harness_policy') FROM runs WHERE run_id=?", (run_id,)
    ).fetchone()
    return row[0] if row is not None else None


def current(conn, run_id):
    return version(conn, run_id) == VERSION


active = current


def named_method_inputs(snapshot):
    """Only the current execution policy normalizes named input rows before graph validation."""
    from . import v621_policy
    return (snapshot.get("harness_policy") == VERSION
            and snapshot.get("evidence_policy") == v621_policy.VERSION)


def allow_equivalence(decision_body):
    """Only the current harness may request this check, on a private schema copy."""
    for variant in decision_body["properties"]["ops"]["items"]["oneOf"]:
        if variant["properties"]["op"]["const"] == "add_node":
            variant["properties"]["equivalent_to"] = {"type": "string", "minLength": 1}


_HYPOTHESIS_REF_SCHEMA = {"type": ["string", "object"], "minLength": 1}


def allow_branch_hypothesis_refs(decision_body):
    """Allow explicit hypothesis_ref / hypothesis_refs bindings on open_branch (private copy)."""
    for variant in decision_body["properties"]["ops"]["items"]["oneOf"]:
        if variant["properties"]["op"]["const"] == "open_branch":
            variant["properties"]["hypothesis_ref"] = _HYPOTHESIS_REF_SCHEMA
            variant["properties"]["hypothesis_refs"] = {
                "type": "array",
                "minItems": 1,
                "uniqueItems": True,
                "items": _HYPOTHESIS_REF_SCHEMA,
            }
    return decision_body


def inferable_fields(decision_body):
    """Project the caller-owned draft schema; selected inputs are checked before Job admission."""
    allow_branch_hypothesis_refs(decision_body)
    for variant in decision_body["properties"]["ops"]["items"]["oneOf"]:
        kind = variant["properties"]["op"]["const"]
        field = {"add_node": "inputs", "close_run": "reason", "open_intent": "intent"}.get(kind)
        if field in variant["required"]:
            variant["required"].remove(field)
        if kind == "close_run":
            variant["properties"]["reason"] = dict(variant["properties"]["reason"],
                                                   description="Defaults to the submitted rationale for a sole close_run.")
        elif kind == "open_intent":
            variant["properties"]["intent"] = dict(variant["properties"]["intent"],
                                                   description="New local: label. Optional when this is the only operation.")
    pi_q = decision_body.get("properties", {}).get("pi_questions")
    if isinstance(pi_q, dict) and isinstance(pi_q.get("items"), dict):
        req = pi_q["items"].get("required")
        if isinstance(req, list) and "blocking" in req:
            req.remove("blocking")
        props = pi_q["items"].get("properties")
        if isinstance(props, dict) and isinstance(props.get("blocking"), dict):
            props["blocking"] = dict(
                props["blocking"],
                description=(
                    "Optional; defaults to false (asynchronous/non-blocking) for ordinary PI inquiries. "
                    "Set true only when work strictly blocks on the PI answer."
                ),
            )
    return decision_body
