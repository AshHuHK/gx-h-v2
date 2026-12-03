"""Provenance-locked BindCraft/PyRosetta interface scorer (`rosetta-interface-filter@3`).

Ordered input roles:
  1. structure (required): complex mmCIF/PDB structure to score
  2. target_spec (required): gx.target_spec/1 or gx.target_spec/2 naming target and binder chains
  3. candidate_cohort (required for scoring_role='derived_candidate'; optional for 'baseline_control'):
     gx.candidate_cohort JSON carrying candidate member_id & expected derived structure_sha256.
"""
METHOD = "rosetta-interface-filter@3"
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


def _check_cohort_binding(ctx, refs, clean, *, producers=None):
    prods = producers or {}
    if clean["scoring_role"] == "derived_candidate":
        if len(refs) != 3:
            raise ValueError(
                "missing_candidate_cohort: scoring_role='derived_candidate' requires 3 inputs "
                "[structure, target_spec, candidate_cohort] carrying candidate member_id and expected derived structure_sha256; "
                "use scoring_role='baseline_control' for unattributed parent-scaffold baseline scoring."
            )
        if refs[2] == refs[1]:
            raise ValueError(
                "candidate_cohort_spoof_blocked: cannot alias target_spec as candidate_cohort for scoring_role='derived_candidate'"
            )
        if isinstance(refs[2], str) and refs[2] not in prods:
            try:
                doc = ctx.read_json(refs[2])
            except Exception:
                doc = None
            if isinstance(doc, dict) and str(doc.get("schema") or "").startswith("gx.target_spec/"):
                raise ValueError(
                    "candidate_cohort_spoof_blocked: 3rd input is gx.target_spec/* rather than a gx.candidate_cohort/*"
                )


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3):
        raise ValueError("Supply [structure, target_spec, candidate_cohort] (or [structure, target_spec] for baseline_control)")
    clean = _parameters(parameters)
    _check_cohort_binding(ctx, inputs, clean, producers=producers)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) not in (2, 3):
        raise ValueError("Supply 3 inputs [structure, target_spec, candidate_cohort] (or 2 for baseline_control)")
    _check_cohort_binding(ctx, refs, clean)
    if len(refs) == 2:
        return {"structure": refs[0], "target_spec": refs[1], "candidate_cohort": refs[1]}, clean
    return {"structure": refs[0], "target_spec": refs[1], "candidate_cohort": refs[2]}, clean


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
