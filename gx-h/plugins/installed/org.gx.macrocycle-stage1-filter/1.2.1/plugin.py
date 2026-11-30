"""Deterministic Stage-1 macrocycle closure, chemical geometry, steric, and clearance QC (@4).

Input roles:
- ``structure`` (required): macrocycle monomer or target-binder complex in mmCIF/PDB format
- ``target_spec`` (required, governed): gx.target_spec/1 or gx.target_spec/2
- ``parent_cohort`` (optional): upstream gx.candidate_cohort/* artifact; when omitted in a
  2-input call, binds target_spec as fallback and inspects GX-tagged _struct_conn directly.
Declares required_governed_roles=['target_spec'], prevents _struct_conn laundering across stages,
checks closing amide chemical geometry (OXT absence, angles, CA-CA distance), and emits gx.candidate_cohort/3.
Zero target whitelist.
"""
import math

METHOD = "macrocycle-stage1-filter@4"
ROLES = ("structure", "target_spec", "parent_cohort")
REQUIRED_GOVERNED_ROLES = ("target_spec",)
ALLOWED_PARAMS = frozenset({
    "parent_member_id",
    "binder_chain",
    "bond_min_angstrom",
    "bond_max_angstrom",
    "require_struct_conn",
    "min_clash_angstrom",
    "forbidden_clearance_angstrom",
})


def _normalize_bool_str(val):
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int) and val in (0, 1):
        return "true" if val == 1 else "false"
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes"):
            return "true"
        if low in ("false", "0", "no"):
            return "false"
    raise ValueError("require_struct_conn must be 'true' or 'false'")


def _parameters(parameters):
    given = dict(parameters)
    parent_member_id = given.setdefault("parent_member_id", "")
    if not isinstance(parent_member_id, str) or len(parent_member_id) > 128:
        raise ValueError("parent_member_id must be a string of up to 128 characters")
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")

    binder_chain = given.get("binder_chain")
    if not isinstance(binder_chain, str) or binder_chain.startswith("-"):
        raise ValueError("binder_chain must be a string (empty for auto-detection) not starting with '-'")

    bmin, bmax = given.get("bond_min_angstrom"), given.get("bond_max_angstrom")
    for name, val in (("bond_min_angstrom", bmin), ("bond_max_angstrom", bmax)):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or not (0.5 <= float(val) <= 5.0):
            raise ValueError(f"{name} must be a finite number in [0.5, 5.0]")
    if float(bmin) >= float(bmax):
        raise ValueError("bond_min_angstrom must be strictly less than bond_max_angstrom")

    given["require_struct_conn"] = _normalize_bool_str(given.get("require_struct_conn"))

    clash = given.get("min_clash_angstrom")
    if isinstance(clash, bool) or not isinstance(clash, (int, float)) or not math.isfinite(float(clash)) or not (0.0 < float(clash) <= 100.0):
        raise ValueError("min_clash_angstrom must be a finite number in (0, 100]")

    forb = given.get("forbidden_clearance_angstrom")
    if isinstance(forb, bool) or not isinstance(forb, (int, float)) or not math.isfinite(float(forb)):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or a finite number in (0, 100]")
    fval = float(forb)
    if fval != -1.0 and not (0.0 < fval <= 100.0):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or a finite number in (0, 100]")

    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3):
        raise ValueError(
            "Supply [structure, target_spec] or [structure, target_spec, parent_cohort]"
        )
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) == 2:
        return {"structure": refs[0], "target_spec": refs[1], "parent_cohort": refs[1]}, clean
    if len(refs) == 3:
        return {"structure": refs[0], "target_spec": refs[1], "parent_cohort": refs[2]}, clean
    raise ValueError("Supply 2 inputs [structure, target_spec] or 3 inputs [structure, target_spec, parent_cohort]")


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
        "verdicts": cand.get("verdicts"),
        "mapping_denominators": cand.get("mapping_denominators"),
        "raw_measurements": cand.get("raw_measurements"),
        "filters": cand.get("filters", []),
        "scores": cand.get("scores", []),
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def register(ctx):
    ctx.capabilities.add_manifest("methods/macrocycle-stage1-filter.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
