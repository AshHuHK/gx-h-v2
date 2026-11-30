"""Bind catalytic-motif scaffolding to any supplied active site.

Two input roles, both required. ``structure`` is the catalytic site as coordinates.
``target_spec`` must declare ``design_constraints.catalytic_site``: the residues that make up
the site, in the input structure's author numbering.

The site is required rather than inferred. AP.Novo places whatever motif it is given, and a
motif read in the wrong numbering space lands somewhere else while the run still succeeds, so
there is nothing to fall back on.
"""
METHOD = "apnovo-motif-scaffold@2"
ROLES = ("structure", "target_spec")


def _parameters(parameters):
    given = dict(parameters)
    designs = given.get("num_designs")
    if not isinstance(designs, int) or isinstance(designs, bool) or not 1 <= designs <= 32:
        raise ValueError("num_designs must be an integer from 1 to 32")
    steps = given.get("num_sampling_steps")
    if not isinstance(steps, int) or isinstance(steps, bool) or not 1 <= steps <= 1000:
        raise ValueError("num_sampling_steps must be an integer from 1 to 1000. Sequence "
                         "quality tracks it: upstream's benchmarks use 1000, and a 20-step run "
                         "produces a compositionally skewed sequence that is not a design")
    seed = given.get("seed_start")
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ValueError("seed_start must be a non-negative integer; design n uses seed_start + n")
    low, high = given.get("seq_length_min"), given.get("seq_length_max")
    for name, value in (("seq_length_min", low), ("seq_length_max", high)):
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 600:
            raise ValueError(f"{name} must be an integer from 1 to 600")
    if low > high:
        raise ValueError("seq_length_min must not exceed seq_length_max")
    unknown = sorted(set(given) - {"num_designs", "num_sampling_steps", "seed_start",
                                   "seq_length_min", "seq_length_max"})
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")
    return given


def _site(spec):
    if not isinstance(spec, dict):
        raise ValueError("target_spec must be an object")
    site = (spec.get("design_constraints") or {}).get("catalytic_site")
    if not isinstance(site, list) or not site:
        raise ValueError("design_constraints.catalytic_site must list the catalytic residues, "
                         "each with chain, residue_name and residue_number in the input "
                         "structure's author numbering. It is never inferred: a motif read in "
                         "the wrong numbering space is placed elsewhere and the run succeeds")
    for entry in site:
        if not isinstance(entry, dict):
            raise ValueError("each catalytic_site entry must be an object")
        for field in ("chain", "residue_name", "residue_number"):
            if field not in entry:
                raise ValueError(f"catalytic_site entry is missing {field}: {entry}")
        if not isinstance(entry["residue_number"], int) or isinstance(entry["residue_number"], bool):
            raise ValueError("catalytic_site residue_number must be an integer")
    return site


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply the catalytic site structure, then a gx.target_spec/1 whose "
                         "design_constraints.catalytic_site names its residues")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    _parameters(parameters)
    if len(refs) != 2:
        raise ValueError("Supply one structure followed by one target specification")
    return {"structure": refs[0], "target_spec": refs[1]}, dict(parameters)


def project(content):
    """A Lead brief needs whether the motif landed, not only that a design appeared.

    For an enzyme the motif placement is the result, so the verification travels in the
    brief. A design count on its own would read as progress whether or not the catalytic
    residues ended up anywhere near each other.
    """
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
            {"candidate_id": c.get("candidate_id"),
             "landed": (c.get("motif_verification") or {}).get("motif_landed"),
             "placed": [(p["residue_name"], p["residue_number"])
                        for p in (c.get("motif_verification") or {}).get("placed", [])],
             "segments": (c.get("motif_verification") or {}).get("scaffold_segments"),
             "layout_consistent": (c.get("motif_verification") or {}).get("layout_consistent")}
            for c in candidates],
        "rejected": content.get("rejected"),
        "output_terms": content.get("output_terms"),
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/apnovo-motif-scaffold.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind, project=project)
