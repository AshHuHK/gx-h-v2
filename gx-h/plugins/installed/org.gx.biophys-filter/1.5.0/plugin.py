"""Unified BindCraft/PyRosetta interface scorer (`rosetta-interface-filter@6`).

Backed by PEP 660 `gx_bio_entity`, Gemmi, `org.gx.bio-verifier@2.0.0`, and declarative `parameter_specs`.
"""

METHOD = "rosetta-interface-filter@6"
REQUIRED_GOVERNED_ROLES = ("target_spec",)


def _parameters(parameters):
    """CLI-safety invariant not expressible in flat scalar parameter_specs."""
    given = dict(parameters)
    if given["candidate_id"].startswith("-"):
        raise ValueError("candidate_id must be a string not starting with '-'")
    return given


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def _check_cohort_binding(ctx, refs, clean, *, producers=None):
    prods = producers or {}
    if clean["scoring_role"] == "derived_candidate":
        if len(refs) != 3:
            raise ValueError(
                "missing_candidate_cohort: scoring_role='derived_candidate' requires 3 inputs "
                "[structure, target_spec, candidate_cohort]; use scoring_role='baseline_control' for baseline scoring."
            )
        if refs[2] == refs[1]:
            raise ValueError("candidate_cohort_spoof_blocked: cannot alias target_spec as candidate_cohort")
        if isinstance(refs[2], str) and refs[2] not in prods:
            try:
                doc = ctx.read_json(refs[2])
            except Exception:
                doc = None
            if isinstance(doc, dict) and str(doc.get("schema") or "").startswith("gx.target_spec/"):
                raise ValueError("candidate_cohort_spoof_blocked: 3rd input is gx.target_spec/* rather than gx.candidate_cohort/*")


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3):
        raise ValueError("Supply [structure, target_spec, candidate_cohort] (or [structure, target_spec] for baseline_control)")
    clean = _parameters(parameters)
    _check_cohort_binding(ctx, inputs, clean, producers=producers)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) not in (2, 3):
        raise ValueError("Supply 3 inputs [structure, target_spec, candidate_cohort] (or 2 for baseline_control)")
    _check_cohort_binding(ctx, refs, clean)
    if len(refs) == 2:
        return {"structure": refs[0], "target_spec": refs[1]}, clean
    return {"structure": refs[0], "target_spec": refs[1], "candidate_cohort": refs[2]}, clean


def project(content):
    if not isinstance(content, dict) or not str(content.get("schema", "")).startswith("gx.candidate_cohort/"):
        return content
    candidates = content.get("candidates", [])
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "denominators": content.get("denominators"),
        "candidate_ids": [c.get("candidate_id") for c in candidates],
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/rosetta-interface-filter.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind, project=project, describe=describe)
