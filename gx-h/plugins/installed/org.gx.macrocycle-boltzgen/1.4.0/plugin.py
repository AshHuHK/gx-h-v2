"""Unified BoltzGen cyclic macrocycle generator (macrocycle-boltzgen-generate@6).

Backed by PEP 660 gx_bio_entity + Gemmi, org.gx.bio-verifier@2.0.0, and declarative parameter_specs.
"""

METHOD = "macrocycle-boltzgen-generate@6"
REQUIRED_GOVERNED_ROLES = ("target_spec",)


def _parameters(parameters):
    """Cross-parameter and domain invariants not expressible in flat scalar parameter_specs."""
    given = dict(parameters)
    low, high = given["length_min"], given["length_max"]
    if low > 0 and high > 0 and low > high:
        raise ValueError("length_min must not exceed length_max")
    if given["inverse_fold_avoid"].startswith("-"):
        raise ValueError("inverse_fold_avoid must be a string not starting with '-'")
    for name in ("step_scale", "noise_scale"):
        if float(given[name]) <= 0.0:
            raise ValueError(f"{name} must be a positive finite number")
    fval = float(given["forbidden_clearance_angstrom"])
    if fval != -1.0 and fval <= 0.0:
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or > 0")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError(
            "Supply the target structure first, then a gx.target_spec/1 or gx.target_spec/2 naming "
            "the target chains, hotspots, forbidden residues, design constraints, and permitted screening"
        )
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) != 2:
        raise ValueError("Supply one target structure followed by one target specification")
    return {"structure": refs[0], "target_spec": refs[1]}, clean


def project(content):
    if not isinstance(content, dict) or not str(content.get("schema", "")).startswith("gx.candidate_cohort/"):
        return content
    candidates = content.get("candidates", [])
    top = candidates[0] if candidates else None
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "denominators": content.get("denominators"),
        "candidate_ids": [c.get("candidate_id") for c in candidates],
        "evaluation_ids": [c.get("evaluation_id") for c in candidates if c.get("evaluation_id")],
        "canonical_entity_keys": [c.get("canonical_entity_key") for c in candidates],
        "top_candidate_evaluation_id": top.get("evaluation_id") if top else None,
        "top_candidate_evaluation_lineage": top.get("evaluation_lineage") if top else None,
        "top_candidate_closure": top.get("closure") if top else None,
        "top_candidate_verdicts": top.get("verdicts") if top else None,
        "top_candidate_topology_evidence": top.get("topology_evidence") if top else None,
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def register(ctx):
    ctx.capabilities.add_manifest("methods/macrocycle-boltzgen-generate.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
