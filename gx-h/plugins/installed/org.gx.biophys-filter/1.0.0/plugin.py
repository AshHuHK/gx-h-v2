"""Score and filter a designed interface against published thresholds.

Two input roles, both required. ``structure`` is the complex to score. ``target_spec`` is a
gx.target_spec/1 that must say which chain is the target and which is the designed binder,
because upstream's scorer compares a hardcoded pair and a wrong mapping returns plausible
numbers for an interface nobody asked about.

Any compliant complex is accepted; there is no whitelist. What this refuses is a complex
whose interface cannot be identified without guessing.
"""
METHOD = "rosetta-interface-filter@1"
FILTER_SETS = ("default", "relaxed", "peptide", "peptide_relaxed", "no")
ROLES = ("structure", "target_spec")


def _parameters(parameters):
    given = dict(parameters)
    chosen = given.get("filter_set")
    if chosen not in FILTER_SETS:
        raise ValueError(f"filter_set must be one of {list(FILTER_SETS)}; each names an upstream "
                         "settings_filters file whose thresholds are read at run time")
    repeats = given.get("relax_repeats")
    if not isinstance(repeats, int) or isinstance(repeats, bool) or not 1 <= repeats <= 5:
        raise ValueError("relax_repeats must be an integer from 1 to 5; upstream runs 1")
    unknown = sorted(set(given) - {"filter_set", "relax_repeats"})
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply the complex to score, then a gx.target_spec/1 naming the "
                         "target chain and the designed binder chain")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    _parameters(parameters)
    if len(refs) != 2:
        raise ValueError("Supply one complex followed by one target specification")
    return {"structure": refs[0], "target_spec": refs[1]}, dict(parameters)


def project(content):
    """A Lead brief needs the verdict, the margin, and that relax moved the numbers.

    The raw reading travels with the relaxed one because the published thresholds are
    calibrated on relaxed structures and the gap between the two is large enough to flip a
    near-threshold design. A brief that showed only the verdict would hide that.
    """
    if not isinstance(content, dict) or content.get("schema") != "gx.candidate_cohort/1":
        return content
    candidates = content.get("candidates", [])
    checks = candidates[0].get("filters", []) if candidates else []
    protocol = content.get("scoring_protocol", {})
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "denominators": content.get("denominators"),
        "chain_mapping": protocol.get("chain_mapping"),
        "relax": protocol.get("relax"),
        "failed_filters": [{"metric": check["metric"], "value": check.get("value"),
                            "threshold": check.get("threshold")}
                           for check in checks if not check.get("passed")],
        "passed_filters": [check["metric"] for check in checks if check.get("passed")],
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/rosetta-interface-filter.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind, project=project)
