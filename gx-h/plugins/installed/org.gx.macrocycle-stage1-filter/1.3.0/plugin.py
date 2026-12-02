"""Executable Eval Card #1: Stage-1 macrocycle topology, stereochemistry, geometry & clearance QC (@5)."""
import math

METHOD = "macrocycle-stage1-filter@5"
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


def _norm_bool(val):
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, str) and val.strip().lower() in ("true", "false"):
        return val.strip().lower()
    raise ValueError("require_struct_conn must be 'true' or 'false'")


def _parameters(parameters):
    given = dict(parameters)
    given.setdefault("parent_member_id", "")
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")
    for sname in ("binder_chain", "parent_member_id"):
        val = given.get(sname, "")
        if not isinstance(val, str) or val.startswith("-") or len(val) > 128:
            raise ValueError(f"{sname} must be a string (<=128 chars) not starting with '-'")
        given[sname] = val.strip()
    bmin, bmax = given.get("bond_min_angstrom", -1.0), given.get("bond_max_angstrom", -1.0)
    for name, val in (("bond_min_angstrom", bmin), ("bond_max_angstrom", bmax)):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f"{name} must be -1.0 (per-chemistry default) or in [0.5, 5.0]")
        f = float(val)
        if f != -1.0 and not (0.5 <= f <= 5.0):
            raise ValueError(f"{name} must be -1.0 (per-chemistry default) or in [0.5, 5.0]")
    if float(bmin) > 0 and float(bmax) > 0 and float(bmin) >= float(bmax):
        raise ValueError("bond_min_angstrom must be < bond_max_angstrom")
    given["require_struct_conn"] = _norm_bool(given.get("require_struct_conn", "false"))
    clash = given.get("min_clash_angstrom", 2.0)
    if isinstance(clash, bool) or not isinstance(clash, (int, float)) or not math.isfinite(float(clash)) or not (0.0 < float(clash) <= 100.0):
        raise ValueError("min_clash_angstrom must be in (0, 100]")
    forb = given.get("forbidden_clearance_angstrom", -1.0)
    if isinstance(forb, bool) or not isinstance(forb, (int, float)) or not math.isfinite(float(forb)):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or in (0, 100]")
    if float(forb) != -1.0 and not (0.0 < float(forb) <= 100.0):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or in (0, 100]")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3):
        raise ValueError("Supply [structure, target_spec] or [structure, target_spec, parent_cohort]")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) == 2:
        return {"structure": refs[0], "target_spec": refs[1], "parent_cohort": refs[1]}, clean
    if len(refs) == 3:
        return {"structure": refs[0], "target_spec": refs[1], "parent_cohort": refs[2]}, clean
    raise ValueError("Supply 2 or 3 inputs")


def project(content):
    if not isinstance(content, dict) or not str(content.get("schema", "")).startswith("gx.candidate_cohort/"):
        return content
    cands = content.get("candidates", [])
    cand = cands[0] if cands else {}
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "denominators": content.get("denominators"),
        "evaluation_id": cand.get("evaluation_id"),
        "canonical_entity_key": cand.get("canonical_entity_key"),
        "closure": cand.get("closure"),
        "topology_evidence": cand.get("topology_evidence"),
        "verdicts": cand.get("verdicts"),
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
