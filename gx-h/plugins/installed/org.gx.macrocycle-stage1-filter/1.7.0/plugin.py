"""Unified Stage-1 Macrocycle Structural QC Filter (`macrocycle-stage1-filter@9`)."""
import math

METHOD = "macrocycle-stage1-filter@9"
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


def _norm_bool_str(val):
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
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")
    for sname in ("parent_member_id", "binder_chain"):
        sval = given.get(sname, "")
        if not isinstance(sval, str) or sval.startswith("-"):
            raise ValueError(f"{sname} must be a string not starting with '-'")
        given[sname] = sval.strip()
    bmin = given.get("bond_min_angstrom", -1.0)
    bmax = given.get("bond_max_angstrom", -1.0)
    for name, val in (("bond_min_angstrom", bmin), ("bond_max_angstrom", bmax)):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f"{name} must be -1.0 (inherit) or a positive finite number")
        if float(val) != -1.0 and float(val) <= 0.0:
            raise ValueError(f"{name} must be -1.0 (inherit) or > 0")
    if float(bmin) > 0.0 and float(bmax) > 0.0 and float(bmin) >= float(bmax):
        raise ValueError("bond_min_angstrom must be strictly less than bond_max_angstrom")
    given["require_struct_conn"] = _norm_bool_str(given.get("require_struct_conn", "true"))
    clash = given.get("min_clash_angstrom", 2.0)
    if isinstance(clash, bool) or not isinstance(clash, (int, float)) or not math.isfinite(float(clash)) or float(clash) <= 0.0:
        raise ValueError("min_clash_angstrom must be a positive finite number")
    forb = given.get("forbidden_clearance_angstrom", -1.0)
    if isinstance(forb, bool) or not isinstance(forb, (int, float)) or not math.isfinite(float(forb)):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or > 0")
    if float(forb) != -1.0 and float(forb) <= 0.0:
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or > 0")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3):
        raise ValueError("Supply [structure, target_spec] or [structure, target_spec, parent_cohort]")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) == 2:
        return {"structure": refs[0], "target_spec": refs[1]}, clean
    if len(refs) == 3:
        return {"structure": refs[0], "target_spec": refs[1], "parent_cohort": refs[2]}, clean
    raise ValueError("Supply 2 or 3 inputs: [structure, target_spec, parent_cohort?]")


def project(content):
    if not isinstance(content, dict):
        return content
    if content.get("schema") == "gx.candidate_cohort/4":
        cands = content.get("candidates") or []
        c0 = cands[0] if cands else {}
        return {
            "schema": content["schema"],
            "cohort_id": content.get("cohort_id"),
            "target_id": content.get("target_id"),
            "produced_by": content.get("produced_by"),
            "closure": c0.get("closure"),
            "verdicts": c0.get("verdicts"),
            "raw_measurements": c0.get("raw_measurements"),
            "scores": c0.get("scores", []),
            "read_full_cohort_with": "gx_read_artifact",
        }
    return content


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def dependencies(capability, executable, *, probe):
    return probe(
        executable,
        {"gx-bio-entity": ">=1.0.0", "gemmi": ">=0.6.7", "numpy": ">=1.24"},
        content_digest_packages=["gx-bio-entity"],
    )


def register(ctx):
    ctx.capabilities.add_manifest("methods/macrocycle-stage1-filter.json")
    ctx.goal_methods.register(
        METHOD,
        describe=describe,
        validate=validate,
        bind=bind,
        project=project,
        dependencies=dependencies,
    )
