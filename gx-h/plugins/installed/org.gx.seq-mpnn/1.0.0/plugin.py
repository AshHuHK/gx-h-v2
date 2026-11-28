"""Bind inverse-folding sequence design to any supplied backbone.

Two input roles. ``structure`` is required: the backbone to design onto. ``target_spec``
is optional and carries the chains to redesign, fixed residues, chemistry and the
station's screening receipt, in the shape of gx.target_spec/1.

There is no target whitelist: the method accepts any compliant backbone. What it refuses
is a request it cannot carry out exactly, and it says which field is wrong.
"""
METHOD = "mpnn-sequence-design@1"
WEIGHT_SETS = ("vanilla", "soluble", "ca")
ROLES = ("structure", "target_spec")


def _parameters(parameters):
    given = dict(parameters)
    count = given.get("num_sequences")
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 256:
        raise ValueError("num_sequences must be an integer from 1 to 256")
    temp = given.get("sampling_temp")
    if isinstance(temp, bool) or not isinstance(temp, (int, float)) or not 0 < float(temp) <= 1.0:
        raise ValueError("sampling_temp must be a number in (0, 1]; 0.1 is the upstream default")
    seed = given.get("seed")
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ValueError("seed must be a non-negative integer; it is recorded with the cohort")
    weights = given.get("weights")
    if weights not in WEIGHT_SETS:
        raise ValueError(f"weights must be one of {list(WEIGHT_SETS)}")
    unknown = sorted(set(given) - {"num_sequences", "sampling_temp", "seed", "weights"})
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply the backbone to design onto, then a gx.target_spec/1 naming the "
                         "chains to redesign, any fixed residues, the chemistry and the station's "
                         "screening receipt")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    """Name each supplied reference by role: the backbone first, its specification second."""
    _parameters(parameters)
    if len(refs) != 2:
        raise ValueError("Supply one backbone followed by one target specification")
    return {"structure": refs[0], "target_spec": refs[1]}, dict(parameters)


def project(content):
    """Keep a Lead brief readable: the cohort's identity, counts and best scores.

    A brief that inlines every designed sequence crowds out the evidence the Lead is
    deciding on, and the full cohort stays available through its artifact.
    """
    if not isinstance(content, dict) or content.get("schema") != "gx.candidate_cohort/1":
        return content
    candidates = content.get("candidates", [])

    def best(metric, *, lower_is_better=True):
        values = [score["value"] for candidate in candidates
                  for score in candidate.get("scores", [])
                  if score.get("metric") == metric and isinstance(score.get("value"), (int, float))]
        if not values:
            return None
        return min(values) if lower_is_better else max(values)

    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "denominators": content.get("denominators"),
        "best_mpnn_score": best("mpnn_score"),
        "best_seq_recovery": best("seq_recovery", lower_is_better=False),
        "candidate_ids": [candidate.get("candidate_id") for candidate in candidates],
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/mpnn-sequence-design.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind, project=project)
