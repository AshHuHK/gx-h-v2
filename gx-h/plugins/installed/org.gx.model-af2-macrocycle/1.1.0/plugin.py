"""Unified AlphaFold 2.3.2 cyclic-offset macrocycle refolding & evaluation plugin (af2-macrocycle-cofold-eval@5).

Backed by PEP 660 gx_bio_entity + Gemmi (zero gx_struct_math, zero hand-rolled parsers)
and verified by org.gx.bio-verifier@2.0.0. Uses true optional evaluation_criteria/parent_cohort
slots and zero artificial upper parameter caps (num_models validated strictly against installed AF2 weights).
"""
import math

METHOD = "af2-macrocycle-cofold-eval@5"
ROLES = ("structure", "target_spec", "evaluation_criteria", "parent_cohort")
REQUIRED_GOVERNED_ROLES = ("target_spec", "evaluation_criteria")
MODES = ("auto", "monomer", "complex")
WEIGHT_PROFILES = ("auto", "complex_multimer_default", "complex_ptm_template_holdout", "monomer_ptm_5model")
CYCLIC_OPTS = ("inherit", "true", "false")
BOOL_STRS = ("true", "false")
INSTALLED_AF2_MAX_MODELS = 5
INSTALLED_AF2_COMPLEX_PTM_MODELS = 2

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
    wp = _norm_choice("weight_profile", given.get("weight_profile", "auto"), WEIGHT_PROFILES)
    given["weight_profile"] = wp
    given["cyclic"] = _norm_choice("cyclic", given.get("cyclic", "inherit"), CYCLIC_OPTS)
    given["strict_holdout"] = _norm_choice("strict_holdout", given.get("strict_holdout", "true"), BOOL_STRS)
    given["circular_shift_check"] = _norm_choice("circular_shift_check", given.get("circular_shift_check", "false"), BOOL_STRS)

    for sname in ("binder_chain", "parent_member_id"):
        sval = given.get(sname, "")
        if not isinstance(sval, str) or sval.startswith("-"):
            raise ValueError(f"{sname} must be a string not starting with '-'")
        given[sname] = sval.strip()

    max_models = INSTALLED_AF2_COMPLEX_PTM_MODELS if wp == "complex_ptm_template_holdout" else INSTALLED_AF2_MAX_MODELS
    nm = given.get("num_models")
    if isinstance(nm, bool) or not isinstance(nm, int) or not (1 <= nm <= max_models):
        raise ValueError(f"num_models must be in [1, {max_models}] matching installed AF2 weights for weight_profile={wp}")

    nr = given.get("num_recycles")
    if isinstance(nr, bool) or not isinstance(nr, int) or nr < 1:
        raise ValueError("num_recycles must be an integer >= 1")

    sd = given.get("seed")
    if isinstance(sd, bool) or not isinstance(sd, int) or sd < 0:
        raise ValueError("seed must be a non-negative integer")

    cutoff = given.get("hotspot_contact_cutoff", 4.0)
    if isinstance(cutoff, bool) or not isinstance(cutoff, (int, float)) or not math.isfinite(float(cutoff)) or float(cutoff) <= 0.0:
        raise ValueError("hotspot_contact_cutoff must be a positive finite number")

    forb = given.get("forbidden_clearance_angstrom", -1.0)
    if isinstance(forb, bool) or not isinstance(forb, (int, float)) or not math.isfinite(float(forb)):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or a positive finite number")
    if float(forb) != -1.0 and float(forb) <= 0.0:
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or > 0")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3, 4):
        raise ValueError(
            "Supply [structure, target_spec], [structure, target_spec, evaluation_criteria], "
            "or [structure, target_spec, evaluation_criteria, parent_cohort]"
        )
    _parameters(parameters)


def _classify_optional_port(ctx, ref):
    try:
        doc = ctx.json(ref)
        if isinstance(doc, dict):
            sch = str(doc.get("schema") or "")
            if sch.startswith("gx.candidate_cohort/"):
                return "parent_cohort"
            if sch.startswith("gx.evaluation_criteria/"):
                return "evaluation_criteria"
    except Exception:
        pass
    try:
        desc = ctx.describe(ref) or {}
        kind = str(desc.get("kind") or "")
        if "cohort" in kind:
            return "parent_cohort"
        if "criteria" in kind:
            return "evaluation_criteria"
    except Exception:
        pass
    return None


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) < 2 or len(refs) > 4:
        raise ValueError("Supply 2, 3, or 4 inputs")
    ports = {"structure": refs[0], "target_spec": refs[1]}
    default_order = ("evaluation_criteria", "parent_cohort")
    for ref in refs[2:]:
        role = _classify_optional_port(ctx, ref)
        if role is None or role in ports:
            role = next(r for r in default_order if r not in ports)
        ports[role] = ref
    return ports, clean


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
        "raw_measurements": cand.get("raw_measurements"),
        "scores": cand.get("scores", []),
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
