"""Primary AF2-cyclic macrocycle refolding & interface evaluation plugin (af2-macrocycle-cofold-eval@4)."""
import math

METHOD = "af2-macrocycle-cofold-eval@4"
ROLES = ("structure", "target_spec", "evaluation_criteria", "parent_cohort")
REQUIRED_GOVERNED_ROLES = ("target_spec", "evaluation_criteria")
MODES = ("auto", "monomer", "complex")
WEIGHT_PROFILES = ("auto", "complex_multimer_default", "complex_ptm_template_holdout", "monomer_ptm_5model")
CYCLIC_OPTS = ("inherit", "true", "false")
BOOL_STRS = ("true", "false")
ALLOWED_PARAMS = frozenset({
    "mode",
    "weight_profile",
    "cyclic",
    "binder_chain",
    "parent_member_id",
    "num_models",
    "num_recycles",
    "seed",
    "strict_holdout",
    "circular_shift_check",
    "hotspot_contact_cutoff",
    "forbidden_clearance_angstrom",
})


def _norm_choice(name, val, choices):
    if isinstance(val, bool) and "true" in choices and "false" in choices:
        return "true" if val else "false"
    if isinstance(val, str) and val.strip().lower() in choices:
        return val.strip().lower()
    raise ValueError(f"{name} must be one of {list(choices)}")


def _parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")
    given["mode"] = _norm_choice("mode", given.get("mode", "auto"), MODES)
    given["weight_profile"] = _norm_choice("weight_profile", given.get("weight_profile", "auto"), WEIGHT_PROFILES)
    given["cyclic"] = _norm_choice("cyclic", given.get("cyclic", "inherit"), CYCLIC_OPTS)
    given["strict_holdout"] = _norm_choice("strict_holdout", given.get("strict_holdout", "true"), BOOL_STRS)
    given["circular_shift_check"] = _norm_choice("circular_shift_check", given.get("circular_shift_check", "false"), BOOL_STRS)

    for sname in ("binder_chain", "parent_member_id"):
        sval = given.get(sname, "")
        if not isinstance(sval, str) or sval.startswith("-") or len(sval) > 128:
            raise ValueError(f"{sname} must be a string (<=128 chars) not starting with '-'")
        given[sname] = sval.strip()

    for name, lo, hi in (("num_models", 1, 5), ("num_recycles", 1, 20), ("seed", 0, 1000000)):
        val = given.get(name)
        if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
            raise ValueError(f"{name} must be an integer in [{lo}, {hi}]")

    cutoff = given.get("hotspot_contact_cutoff", 4.0)
    if isinstance(cutoff, bool) or not isinstance(cutoff, (int, float)) or not math.isfinite(float(cutoff)) or not (0.5 <= float(cutoff) <= 100.0):
        raise ValueError("hotspot_contact_cutoff must be a finite number in [0.5, 100]")

    forb = given.get("forbidden_clearance_angstrom", -1.0)
    if isinstance(forb, bool) or not isinstance(forb, (int, float)) or not math.isfinite(float(forb)):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or in (0, 100]")
    if float(forb) != -1.0 and not (0.0 < float(forb) <= 100.0):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or in (0, 100]")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3, 4):
        raise ValueError(
            "Supply [structure, target_spec], [structure, target_spec, evaluation_criteria], "
            "or [structure, target_spec, evaluation_criteria, parent_cohort]"
        )
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) == 2:
        return {
            "structure": refs[0],
            "target_spec": refs[1],
            "evaluation_criteria": refs[1],
            "parent_cohort": refs[1],
        }, clean
    if len(refs) == 3:
        return {
            "structure": refs[0],
            "target_spec": refs[1],
            "evaluation_criteria": refs[2],
            "parent_cohort": refs[1],
        }, clean
    if len(refs) == 4:
        return {
            "structure": refs[0],
            "target_spec": refs[1],
            "evaluation_criteria": refs[2],
            "parent_cohort": refs[3],
        }, clean
    raise ValueError("Supply 2, 3, or 4 inputs")


def project(content):
    if not isinstance(content, dict) or not str(content.get("schema", "")).startswith("gx.candidate_cohort/"):
        return content
    candidates = content.get("candidates", [])
    cand = candidates[0] if candidates else {}
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "denominators": content.get("denominators"),
        "evaluation_id": cand.get("evaluation_id"),
        "evaluation_lineage": cand.get("evaluation_lineage"),
        "canonical_entity_key": cand.get("canonical_entity_key"),
        "closure": cand.get("closure"),
        "topology_evidence": cand.get("topology_evidence"),
        "verdicts": cand.get("verdicts"),
        "mapping_denominators": cand.get("mapping_denominators"),
        "raw_measurements": cand.get("raw_measurements"),
        "scores": cand.get("scores", []),
        "filters": cand.get("filters", []),
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def register(ctx):
    ctx.capabilities.add_manifest("methods/af2-macrocycle-cofold-eval.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
