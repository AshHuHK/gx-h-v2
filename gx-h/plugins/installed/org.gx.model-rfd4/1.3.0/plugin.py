"""Bind de novo binder backbone generation to any supplied target.

Two input roles, both required. ``structure`` is the target to design against.
``target_spec`` is a gx.target_spec/1 naming which chain is the target, the binder length
to sample, the interface hotspots to engage, and the station's screening receipt.

There is no target whitelist: any compliant target is accepted. What this refuses is a
request it cannot carry out exactly, naming the field that is wrong, because the
alternative is a run that quietly designs against something other than what was asked.

One upstream property drives the validation here and is worth stating where it will be
read. RFD4 conditions on atoms, and its atom37 slots fingerprint the amino acid, so
conditioning on any sidechain atom also fixes that residue's identity
(``docs/how-to/input_prep/agent.md`` in the upstream tree). Backbone conditioning on
N, CA, C and O leaks nothing. The job script therefore restricts the target's rigid-group
conditioning to those four atom names, and ``C_SEQ`` is what supplies the target sequence
deliberately rather than as a side effect.
"""
METHOD = "rfd4-binder-design@3"
ROLES = ("structure", "target_spec")
MAX_BINDER_LENGTH = 300


def _parameters(parameters):
    given = dict(parameters)
    low, high = given.get("binder_length_min"), given.get("binder_length_max")
    for name, value in (("binder_length_min", low), ("binder_length_max", high)):
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= MAX_BINDER_LENGTH:
            raise ValueError(f"{name} must be an integer from 1 to {MAX_BINDER_LENGTH}")
    if low > high:
        raise ValueError("binder_length_min must not exceed binder_length_max; RFD4 samples a "
                         "length from this closed range for each replicate")
    designs = given.get("num_designs")
    if not isinstance(designs, int) or isinstance(designs, bool) or not 1 <= designs <= 64:
        raise ValueError("num_designs must be an integer from 1 to 64")
    steps = given.get("nsteps")
    if not isinstance(steps, int) or isinstance(steps, bool) or not 1 <= steps <= 400:
        raise ValueError("nsteps must be an integer from 1 to 400; the upstream quickstart uses 60")
    seed = given.get("seed")
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ValueError("seed must be a non-negative integer; it is recorded with the cohort")
    unknown = sorted(set(given) - {"binder_length_min", "binder_length_max", "num_designs",
                                   "nsteps", "seed"})
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply the target structure, then a gx.target_spec/1 naming the target "
                         "chain, the interface hotspots to engage, the binder chemistry and the "
                         "station's screening receipt")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    """Name each supplied reference by role: the target first, its specification second."""
    _parameters(parameters)
    if len(refs) != 2:
        raise ValueError("Supply one target structure followed by one target specification")
    return {"structure": refs[0], "target_spec": refs[1]}, dict(parameters)


def project(content):
    """Keep a Lead brief readable: identity, counts, and what was actually conditioned on.

    The conditioning summary is in the brief rather than only in the artifact because a
    design is only interpretable next to what was held fixed, and because a hotspot that
    was requested but not found in the target is the difference between a binder aimed at
    an interface and one aimed anywhere.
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
        "candidate_ids": [candidate.get("candidate_id") for candidate in candidates],
        "binder_lengths": [candidate.get("chemistry", {}).get("length") for candidate in candidates],
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/rfd4-binder-design.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind, project=project)
