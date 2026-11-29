"""Orthogonal topology-preserving Boltz-2 co-folding and interface evaluation for macrocycles.

Two required input roles: ``structure`` (Stage-1 passing complex or macrocycle monomer
such as 6BEN) and ``target_spec`` (a gx.target_spec/1). Zero target whitelist.
"""
METHOD = "macrocycle-boltz2-cofold-eval@1"
ROLES = ("structure", "target_spec")
MODES = ("auto", "monomer", "complex")
ALLOWED_PARAMS = frozenset({
    "mode",
    "binder_chain",
    "seed",
    "recycling_steps",
    "sampling_steps",
    "diffusion_samples",
    "hotspot_contact_cutoff",
    "forbidden_clearance_angstrom",
})


def _parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")

    mode = given.get("mode")
    if mode not in MODES:
        raise ValueError(f"mode must be one of {list(MODES)}")

    binder_chain = given.get("binder_chain")
    if not isinstance(binder_chain, str) or binder_chain.startswith("-"):
        raise ValueError("binder_chain must be a string (empty for auto-detection) not starting with '-'")

    seed = given.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a non-negative integer")

    for name, lo, hi in (
        ("recycling_steps", 1, 10),
        ("sampling_steps", 10, 400),
        ("diffusion_samples", 1, 10),
    ):
        val = given.get(name)
        if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
            raise ValueError(f"{name} must be an integer from {lo} to {hi}")

    for name in ("hotspot_contact_cutoff", "forbidden_clearance_angstrom"):
        val = given.get(name)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not (0.5 <= float(val) <= 100.0):
            raise ValueError(f"{name} must be a number in [0.5, 100]")

    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError(
            "Supply the macrocycle structure (Stage-1 passing complex or monomer) first, "
            "then its gx.target_spec/1"
        )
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
    cand = candidates[0] if candidates else {}
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "denominators": content.get("denominators"),
        "canonical_entity_key": cand.get("canonical_entity_key"),
        "closure": cand.get("closure"),
        "scores": cand.get("scores", []),
        "filters": cand.get("filters", []),
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/macrocycle-boltz2-cofold-eval.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind, project=project)
