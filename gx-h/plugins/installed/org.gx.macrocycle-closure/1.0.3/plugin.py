"""Check a declared closing bond from explicit endpoints or a deposited covalent connection."""
METHOD = "macrocycle-closure-check@4"
CHEMISTRIES = ("head_tail", "disulfide", "isopeptide")
ROLES = ("structure", "target_spec")


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply a structure followed by its target specification")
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
    if not isinstance(content, dict) or content.get("schema") not in ("gx.candidate_cohort/1", "gx.candidate_cohort/4"):
        return content
    candidates = content.get("candidates", [])
    closure = candidates[0].get("closure", {}) if candidates else {}
    controls = content.get("produced_by", {}).get("model_identity", {}).get("self_calibration", {}).get("controls", [])
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "denominators": content.get("denominators"),
        "closed": closure.get("closed"),
        "source_chain": closure.get("source_chain"),
        **({"status": closure["status"]} if "status" in closure else {}),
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
