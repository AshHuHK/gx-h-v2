"""Unified RFpeptides Cyclic Macrocycle Backbone Generator (`rfpeptides-macrocycle-design@4`)."""

METHOD = "rfpeptides-macrocycle-design@4"
REQUIRED_GOVERNED_ROLES = ("target_spec",)


def _parameters(parameters):
    """Cross-parameter and domain invariants not expressible in flat scalar parameter_specs."""
    given = dict(parameters)
    low, high = given["length_min"], given["length_max"]
    if low > 0 and high > 0 and low > high:
        raise ValueError("length_min must not exceed length_max")
    fval = float(given["forbidden_clearance_angstrom"])
    if fval != -1.0 and fval <= 0.0:
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or > 0")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply [structure, target_spec]")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) != 2:
        raise ValueError("Supply one target structure followed by one target specification")
    return {"structure": refs[0], "target_spec": refs[1]}, clean


def project(content):
    if not isinstance(content, dict) or content.get("schema") != "gx.candidate_cohort/4":
        return content
    cands = content.get("candidates") or []
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "candidate_ids": [c.get("candidate_id") for c in cands],
        "top_candidate_closure": cands[0].get("closure") if cands else None,
        "read_full_cohort_with": "gx_read_artifact",
    }


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def register(ctx):
    ctx.capabilities.add_manifest("methods/rfpeptides-macrocycle-design.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
