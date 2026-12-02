"""Orthogonal topology-preserving Boltz-2 co-folding and interface evaluation for macrocycles (@4).

Input roles:
- ``structure`` (required): Stage-1 passing complex or macrocycle monomer (e.g. 6BEN)
- ``target_spec`` (required, governed): gx.target_spec/1 or gx.target_spec/2
- ``evaluation_criteria`` (optional, governed): standalone frozen gx.evaluation_criteria/1; when omitted
  in a 2-input call, binds target_spec as fallback and reads embedded target_spec.evaluation_criteria.
- ``parent_cohort`` (optional): upstream gx.candidate_cohort/* artifact; when omitted in a 2- or
  3-input call, binds target_spec as fallback.
Declares required_governed_roles=['target_spec', 'evaluation_criteria'] and emits strict gx.candidate_cohort/3.
Zero target whitelist.
"""
import math

METHOD = "macrocycle-boltz2-cofold-eval@5"
ROLES = ("structure", "target_spec", "evaluation_criteria", "parent_cohort")
REQUIRED_GOVERNED_ROLES = ("target_spec", "evaluation_criteria")
MODES = ("auto", "monomer", "complex")
INHERIT_BOOL = ("inherit", "true", "false")
ALLOWED_PARAMS = frozenset({
    "parent_member_id",
    "mode",
    "binder_chain",
    "seed",
    "recycling_steps",
    "sampling_steps",
    "diffusion_samples",
    "hotspot_contact_cutoff",
    "forbidden_clearance_angstrom",
    "require_site_contact",
    "require_pose_preservation",
    "max_pose_rmsd_angstrom",
})


def _norm_inherit_bool(name, val):
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, str):
        low = val.strip().lower()
        if low in INHERIT_BOOL:
            return low
    raise ValueError(f"{name} must be one of {list(INHERIT_BOOL)}")


def _parameters(parameters):
    given = dict(parameters)
    parent_member_id = given.setdefault("parent_member_id", "")
    if not isinstance(parent_member_id, str) or len(parent_member_id) > 128:
        raise ValueError("parent_member_id must be a string of up to 128 characters")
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

    cutoff = given.get("hotspot_contact_cutoff")
    if isinstance(cutoff, bool) or not isinstance(cutoff, (int, float)) or not math.isfinite(float(cutoff)) or not (0.5 <= float(cutoff) <= 100.0):
        raise ValueError("hotspot_contact_cutoff must be a finite number in [0.5, 100]")

    for name in ("forbidden_clearance_angstrom", "max_pose_rmsd_angstrom"):
        val = given.get(name)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f"{name} must be -1.0 (inherit) or a finite number in (0, 100]")
        fval = float(val)
        if fval != -1.0 and not (0.0 < fval <= 100.0):
            raise ValueError(f"{name} must be -1.0 (inherit) or a finite number in (0, 100]")

    given["require_site_contact"] = _norm_inherit_bool("require_site_contact", given.get("require_site_contact"))
    given["require_pose_preservation"] = _norm_inherit_bool("require_pose_preservation", given.get("require_pose_preservation"))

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
    raise ValueError(
        "Supply 2 inputs [structure, target_spec], 3 inputs [structure, target_spec, evaluation_criteria], "
        "or 4 inputs [structure, target_spec, evaluation_criteria, parent_cohort]"
    )


def project(content):
    if not isinstance(content, dict) or content.get("schema") not in (
        "gx.candidate_cohort/1",
        "gx.candidate_cohort/2",
        "gx.candidate_cohort/3",
        "gx.candidate_cohort/4",
    ):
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
        "chemical_identity": cand.get("chemical_identity"),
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
    ctx.capabilities.add_manifest("methods/macrocycle-boltz2-cofold-eval.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
