"""Provenance-closed BindCraft/PyRosetta interface scorer (`rosetta-interface-filter@2`).

Ordered input roles:
  1. structure (required): complex mmCIF/PDB structure to score
  2. target_spec (required): gx.target_spec/1 or gx.target_spec/2 naming target and binder chains
  3. candidate_cohort (optional): gx.candidate_cohort JSON carrying derived structure SHA & sequence
"""
METHOD = "rosetta-interface-filter@2"
ROLES = ("structure", "target_spec", "candidate_cohort")
REQUIRED_GOVERNED_ROLES = ("target_spec",)
FILTER_SETS = ("default", "relaxed", "peptide", "peptide_relaxed", "no")
SCORING_ROLES = ("derived_candidate", "baseline_control")
ALLOWED_PARAMS = frozenset({
    "filter_set",
    "relax_repeats",
    "candidate_id",
    "scoring_role",
})


def _parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")
    chosen = given.get("filter_set", "default")
    if chosen not in FILTER_SETS:
        raise ValueError(f"filter_set must be one of {list(FILTER_SETS)}")
    given["filter_set"] = chosen
    repeats = given.get("relax_repeats", 1)
    if not isinstance(repeats, int) or isinstance(repeats, bool) or not 1 <= repeats <= 5:
        raise ValueError("relax_repeats must be an integer from 1 to 5")
    given["relax_repeats"] = repeats
    cid = given.get("candidate_id", "")
    if not isinstance(cid, str) or cid.startswith("-"):
        raise ValueError("candidate_id must be a string not starting with '-'")
    given["candidate_id"] = cid
    srole = given.get("scoring_role", "derived_candidate")
    if srole not in SCORING_ROLES:
        raise ValueError(f"scoring_role must be one of {list(SCORING_ROLES)}")
    given["scoring_role"] = srole
    return given


def describe(capability):
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3):
        raise ValueError("Supply [structure, target_spec] or [structure, target_spec, candidate_cohort]")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) == 2:
        return {"structure": refs[0], "target_spec": refs[1], "candidate_cohort": refs[1]}, clean
    if len(refs) == 3:
        return {"structure": refs[0], "target_spec": refs[1], "candidate_cohort": refs[2]}, clean
    raise ValueError("Supply 2 inputs [structure, target_spec] or 3 inputs [structure, target_spec, candidate_cohort]")


def project(content):
    if not isinstance(content, dict) or not str(content.get("schema", "")).startswith("gx.candidate_cohort/"):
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
        "coordinate_provenance": content.get("coordinate_provenance"),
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
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind, project=project, describe=describe)
