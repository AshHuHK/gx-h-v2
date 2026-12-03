"""Bind catalytic-motif scaffolding (@3) with direct verification on predicted output coordinates."""
METHOD = "apnovo-motif-scaffold@4"
ROLES = ("structure", "target_spec")


def _parameters(parameters):
    given = dict(parameters)
    designs = given.get("num_designs", 1)
    if not isinstance(designs, int) or isinstance(designs, bool) or not 1 <= designs <= 32:
        raise ValueError("num_designs must be an integer from 1 to 32")
    steps = given.get("num_sampling_steps", 200)
    if not isinstance(steps, int) or isinstance(steps, bool) or not 1 <= steps <= 1000:
        raise ValueError("num_sampling_steps must be an integer from 1 to 1000")
    seed = given.get("seed_start", 0)
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ValueError("seed_start must be a non-negative integer")
    low, high = given.get("seq_length_min", 120), given.get("seq_length_max", 160)
    for name, value in (("seq_length_min", low), ("seq_length_max", high)):
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 600:
            raise ValueError(f"{name} must be an integer from 1 to 600")
    if low > high:
        raise ValueError("seq_length_min must not exceed seq_length_max")
    unknown = sorted(set(given) - {"num_designs", "num_sampling_steps", "seed_start", "seq_length_min", "seq_length_max"})
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply the catalytic site structure, then a gx.target_spec/1 with design_constraints.catalytic_site")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) != 2:
        raise ValueError("Supply one structure followed by one target specification")
    return {"structure": refs[0], "target_spec": refs[1]}, clean


def project(content):
    if not isinstance(content, dict) or content.get("schema") != "gx.candidate_cohort/1":
        return content
    candidates = content.get("candidates", [])
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "denominators": content.get("denominators"),
        "conditioning_applied": content.get("conditioning_applied"),
        "motif_placements": [
            {
                "candidate_id": c.get("candidate_id"),
                "landed": (c.get("motif_verification") or {}).get("motif_landed"),
                "verified_on": (c.get("motif_verification") or {}).get("verified_on"),
                "motif_rmsd_angstrom": (c.get("motif_verification") or {}).get("motif_rmsd_angstrom"),
                "layout_consistent": (c.get("motif_verification") or {}).get("layout_consistent"),
            }
            for c in candidates
        ],
        "rejected": content.get("rejected"),
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/apnovo-motif-scaffold.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind, project=project)
