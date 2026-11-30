"""Bind an end-to-end BindCraft binder campaign to any supplied target.

Two input roles, both required. ``structure`` is the target. ``target_spec`` is a
gx.target_spec/1 naming the target chain, the interface hotspots, and the binder length
range the campaign may sample from.

Any compliant target is accepted. What is refused is a request BindCraft cannot carry out as
written: more than one target chain, because it takes a single chain string; or a hotspot on
another chain, because its hotspot string carries no chain and the residue would be applied
to the target chain instead.
"""
METHOD = "bindcraft-binder-campaign@2"
PRESETS = ("default_4stage_multimer", "default_4stage_multimer_mpnn",
           "betasheet_4stage_multimer", "betasheet_4stage_multimer_mpnn",
           "peptide_3stage_multimer", "peptide_3stage_multimer_flexible")
FILTER_SETS = ("default", "relaxed", "peptide", "peptide_relaxed", "no")
ROLES = ("structure", "target_spec")


def _parameters(parameters):
    given = dict(parameters)
    if given.get("preset") not in PRESETS:
        raise ValueError(f"preset must be one of {list(PRESETS)}; each names an upstream "
                         "settings_advanced file")
    if given.get("filter_set") not in FILTER_SETS:
        raise ValueError(f"filter_set must be one of {list(FILTER_SETS)}")
    low, high = given.get("binder_length_min"), given.get("binder_length_max")
    for name, value in (("binder_length_min", low), ("binder_length_max", high)):
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 400:
            raise ValueError(f"{name} must be an integer from 1 to 400")
    if low > high:
        raise ValueError("binder_length_min must not exceed binder_length_max; BindCraft draws "
                         "a fresh length from this range for each trajectory")
    finals = given.get("number_of_final_designs")
    if not isinstance(finals, int) or isinstance(finals, bool) or not 1 <= finals <= 100:
        raise ValueError("number_of_final_designs must be an integer from 1 to 100")
    cap = given.get("max_trajectories")
    if not isinstance(cap, int) or isinstance(cap, bool) or not 1 <= cap <= 500:
        raise ValueError("max_trajectories must be an integer from 1 to 500. Note it bounds "
                         "RELAXED trajectories, not attempts: upstream counts PDBs in "
                         "Trajectory/Relaxed, so a configuration that produces none never "
                         "increments it and the Job's wall clock is the real bound")
    unknown = sorted(set(given) - {"preset", "filter_set", "binder_length_min",
                                   "binder_length_max", "number_of_final_designs",
                                   "max_trajectories"})
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply the target structure, then a gx.target_spec/1 naming the "
                         "target chain, the interface hotspots and the station's screening "
                         "receipt")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    _parameters(parameters)
    if len(refs) != 2:
        raise ValueError("Supply one target structure followed by one target specification")
    return {"structure": refs[0], "target_spec": refs[1]}, dict(parameters)


def project(content):
    """A Lead brief needs the four counts and which bound stopped the campaign.

    One number cannot carry this: a campaign that attempted fourteen trajectories and
    accepted none is a different result from one that attempted none, and both differ from
    one that was still running when its wall clock expired. The brief keeps them apart.
    """
    if not isinstance(content, dict) or content.get("schema") != "gx.candidate_cohort/1":
        return content
    counts = content.get("denominators", {}) or {}
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "trajectories_attempted": counts.get("trajectories_attempted"),
        "trajectories_relaxed": counts.get("trajectories_relaxed"),
        "mpnn_designs": counts.get("mpnn_designs"),
        "accepted": counts.get("accepted"),
        "campaign_outcome": content.get("campaign_outcome"),
        "conditioning_applied": content.get("conditioning_applied"),
        "candidate_ids": [c.get("candidate_id") for c in content.get("candidates", [])],
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/bindcraft-binder-campaign.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind, project=project)
