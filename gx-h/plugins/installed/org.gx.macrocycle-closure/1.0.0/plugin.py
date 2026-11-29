"""Decide whether a claimed macrocycle carries the bond its specification claims.

Two input roles, both required. ``structure`` is the structure to check. ``target_spec`` is a
gx.target_spec/1 whose ``design_constraints.closure`` declares the chemistry and the two
endpoint residues.

The closure chemistry is required rather than inferred. Guessing it from coordinates would
pick whichever atom pair happens to be closest and return a confident verdict about a bond
nobody asked about, which is worse than refusing.
"""
METHOD = "macrocycle-closure-check@1"
CHEMISTRIES = ("head_tail", "disulfide", "isopeptide")
ROLES = ("structure", "target_spec")


def _closure(spec):
    """The declared closure, refused in the shape the job script would otherwise die on."""
    if not isinstance(spec, dict):
        raise ValueError("target_spec must be an object")
    declared = (spec.get("design_constraints") or {}).get("closure")
    if not isinstance(declared, dict):
        raise ValueError("design_constraints.closure is required: name the chemistry and the "
                         "two endpoint residues that form the closing bond")
    if declared.get("chemistry") not in CHEMISTRIES:
        raise ValueError(f"design_constraints.closure.chemistry must be one of "
                         f"{list(CHEMISTRIES)}; it decides which atoms form the bond and is "
                         "never inferred from the coordinates")
    endpoints = declared.get("endpoints")
    if not isinstance(endpoints, list) or len(endpoints) != 2:
        raise ValueError("design_constraints.closure.endpoints must be exactly two residues")
    for entry in endpoints:
        if not isinstance(entry, dict):
            raise ValueError("each closure endpoint must be an object")
        if "residue_name" not in entry or "residue_number" not in entry:
            raise ValueError("each closure endpoint needs residue_name and residue_number, in "
                             "the structure's author numbering")
        if not isinstance(entry["residue_number"], int) or isinstance(entry["residue_number"], bool):
            raise ValueError("closure endpoint residue_number must be an integer")
    return declared


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply the structure to check, then a gx.target_spec/1 whose "
                         "design_constraints.closure names the chemistry and endpoints")
    if parameters:
        raise ValueError(f"{METHOD} takes no parameters")


def bind(ctx, capability, refs, parameters):
    if len(refs) != 2:
        raise ValueError("Supply one structure followed by one target specification")
    if parameters:
        raise ValueError(f"{METHOD} takes no parameters")
    return {"structure": refs[0], "target_spec": refs[1]}, {}


def project(content):
    """A Lead brief needs the verdict, the margin, and that the instrument checked itself.

    controls_passed travels with the verdict because a criterion that rejected a real cycle
    would report every design as open, and that reads like a finding rather than a fault.
    """
    if not isinstance(content, dict) or content.get("schema") != "gx.candidate_cohort/1":
        return content
    candidates = content.get("candidates", [])
    closure = candidates[0].get("closure", {}) if candidates else {}
    controls = content.get("self_calibration", {}).get("controls", [])
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "denominators": content.get("denominators"),
        "closed": closure.get("closed"),
        "chemistry": closure.get("chemistry"),
        "measured_angstrom": closure.get("measured"),
        "reference_angstrom": closure.get("reference_angstrom"),
        "deviation_angstrom": closure.get("deviation_angstrom"),
        "why": closure.get("why"),
        "controls": [{"chemistry": row.get("chemistry"), "closed": row.get("closed"),
                      "measured": row.get("measured")} for row in controls],
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/macrocycle-closure-check.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind, project=project)
