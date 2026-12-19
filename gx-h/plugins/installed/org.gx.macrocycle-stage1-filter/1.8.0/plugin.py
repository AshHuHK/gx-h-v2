"""Unified Stage-1 Macrocycle Structural QC Filter (`macrocycle-stage1-filter@10`)."""

METHOD = "macrocycle-stage1-filter@10"
REQUIRED_GOVERNED_ROLES = ("target_spec",)


def _parameters(parameters):
    """Cross-parameter and domain invariants not expressible in flat scalar parameter_specs."""
    given = dict(parameters)
    for sname in ("parent_member_id", "binder_chain"):
        sval = given.get(sname, "")
        if sval.startswith("-"):
            raise ValueError(f"{sname} must be a string not starting with '-'")
        given[sname] = sval.strip()
    bmin = float(given.get("bond_min_angstrom", -1.0))
    bmax = float(given.get("bond_max_angstrom", -1.0))
    forb = float(given.get("forbidden_clearance_angstrom", -1.0))
    for name, val in (("bond_min_angstrom", bmin), ("bond_max_angstrom", bmax), ("forbidden_clearance_angstrom", forb)):
        if val != -1.0 and val <= 0.0:
            raise ValueError(f"{name} must be -1.0 (inherit) or > 0")
    if bmin > 0.0 and bmax > 0.0 and bmin >= bmax:
        raise ValueError("bond_min_angstrom must be strictly less than bond_max_angstrom")
    if float(given.get("min_clash_angstrom", 2.0)) <= 0.0:
        raise ValueError("min_clash_angstrom must be a positive finite number")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3):
        raise ValueError("Supply [structure, target_spec] or [structure, target_spec, parent_cohort]")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) == 2:
        return {"structure": refs[0], "target_spec": refs[1]}, clean
    if len(refs) == 3:
        return {"structure": refs[0], "target_spec": refs[1], "parent_cohort": refs[2]}, clean
    raise ValueError("Supply 2 or 3 inputs: [structure, target_spec, parent_cohort?]")


def project(content):
    if not isinstance(content, dict):
        return content
    if content.get("schema") == "gx.candidate_cohort/4":
        cands = content.get("candidates") or []
        c0 = cands[0] if cands else {}
        return {
            "schema": content["schema"],
            "cohort_id": content.get("cohort_id"),
            "target_id": content.get("target_id"),
            "produced_by": content.get("produced_by"),
            "closure": c0.get("closure"),
            "verdicts": c0.get("verdicts"),
            "raw_measurements": c0.get("raw_measurements"),
            "scores": c0.get("scores", []),
            "read_full_cohort_with": "gx_read_artifact",
        }
    return content


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def register(ctx):
    ctx.capabilities.add_manifest("methods/macrocycle-stage1-filter.json")
    ctx.goal_methods.register(
        METHOD,
        describe=describe,
        validate=validate,
        bind=bind,
        project=project,
    )
