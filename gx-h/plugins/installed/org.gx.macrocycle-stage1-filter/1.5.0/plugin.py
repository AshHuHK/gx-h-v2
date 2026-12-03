"""Authoritative Stage-1 macrocycle closure, chirality, sidechain-coverage, and fixed-receptor QC (@6).

Key upgrades over @4/@5:
- Preserves occupancy <= 0 valid backbone atoms (fixes 6EQE RFD4 Gly truncation).
- Refuses binding target_spec as parent_cohort (or omitting parent_cohort) when input structure
  originated from a generation job, while allowing truly external standalone structures.
- Incorporates valid_sidechain_atom_fraction (0-sidechain conformers evaluate backbone metrics
  for backbone downstream and mark all-atom clash UNASSESSED).
- Enforces full fixed-receptor conservation, tetrahedral chirality V check, 3-control
  self-calibration (4DJS/7BOB/6RLV), require_struct_conn='true' default, and append-only lineage_chain.
"""
import math

METHOD = "macrocycle-stage1-filter@7"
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
_GENERATION_CAP_PREFIXES = (
    "rfd4-",
    "macrocycle-boltzgen-",
    "rfpeptides-",
    "colabdesign-",
    "rosetta-macrocycle-bridge",
    "bindcraft-",
)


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

    binder_chain = given.get("binder_chain", "")
    if not isinstance(binder_chain, str) or binder_chain.startswith("-"):
        raise ValueError("binder_chain must be a string (empty for auto-detection) not starting with '-'")

    bmin, bmax = given.get("bond_min_angstrom", 1.28), given.get("bond_max_angstrom", 1.38)
    for name, val in (("bond_min_angstrom", bmin), ("bond_max_angstrom", bmax)):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or not (0.5 <= float(val) <= 5.0):
            raise ValueError(f"{name} must be a finite number in [0.5, 5.0]")
    if float(bmin) >= float(bmax):
        raise ValueError("bond_min_angstrom must be strictly less than bond_max_angstrom")

    given["require_struct_conn"] = _normalize_bool_str(given.get("require_struct_conn", "true"))

    clash = given.get("min_clash_angstrom", 2.0)
    if isinstance(clash, bool) or not isinstance(clash, (int, float)) or not math.isfinite(float(clash)) or not (0.0 < float(clash) <= 100.0):
        raise ValueError("min_clash_angstrom must be a finite number in (0, 100]")

    forb = given.get("forbidden_clearance_angstrom", -1.0)
    if isinstance(forb, bool) or not isinstance(forb, (int, float)) or not math.isfinite(float(forb)):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or a finite number in (0, 100]")
    fval = float(forb)
    if fval != -1.0 and not (0.0 < fval <= 100.0):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or a finite number in (0, 100]")
    return given


def _is_generated_structure_artifact(ctx, structure_ref):
    conn = getattr(ctx, "_conn", None) or getattr(ctx, "conn", None)
    run_id = getattr(ctx, "_run_id", None) or getattr(ctx, "run_id", None)
    if conn is None or not isinstance(structure_ref, str) or not structure_ref.startswith("gxa_"):
        return False
    try:
        row = conn.execute(
            "SELECT a.job_id, a.origin, j.capability_id FROM artifacts a "
            "LEFT JOIN jobs j ON j.job_id=a.job_id WHERE a.artifact_ref=? AND (a.run_id=? OR ? IS NULL)",
            (structure_ref, run_id, run_id),
        ).fetchone()
    except Exception:
        return False
    if row is None:
        return False
    cap = str(row["capability_id"] or "").lower()
    if any(cap.startswith(p) for p in _GENERATION_CAP_PREFIXES):
        return True
    return False


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3):
        raise ValueError(
            "Supply [structure, target_spec] for standalone external structures, or "
            "[structure, target_spec, parent_cohort] for generated conformers"
        )
    _parameters(parameters)
    # Reject explicit target_spec-as-parent_cohort spoofing when structure originated from a generation job
    struct_ref = inputs[0]
    spec_ref = inputs[1]
    parent_ref = inputs[2] if len(inputs) == 3 else None
    is_gen = False
    if struct_ref in (producers or {}):
        up_cap = str(producers[struct_ref] or "").lower()
        is_gen = any(up_cap.startswith(p) for p in _GENERATION_CAP_PREFIXES)
    else:
        is_gen = _is_generated_structure_artifact(ctx, struct_ref)
    if is_gen and (parent_ref is None or parent_ref == spec_ref):
        raise ValueError(
            "parent_cohort_required_for_generated_structure: Input structure originated from a generation "
            "job and MUST inherit its real parent_cohort; omitting parent_cohort or binding target_spec as "
            "parent_cohort is forbidden."
        )


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) not in (2, 3):
        raise ValueError("Supply 2 inputs [structure, target_spec] or 3 inputs [structure, target_spec, parent_cohort]")
    struct_ref, spec_ref = refs[0], refs[1]
    parent_ref = refs[2] if len(refs) == 3 else None
    is_gen = _is_generated_structure_artifact(ctx, struct_ref)
    if is_gen:
        same_sha = (parent_ref == spec_ref)
        conn = getattr(ctx, "_conn", None) or getattr(ctx, "conn", None)
        if not same_sha and conn is not None and parent_ref and spec_ref:
            try:
                r1 = conn.execute("SELECT sha256 FROM artifacts WHERE artifact_ref=?", (spec_ref,)).fetchone()
                r2 = conn.execute("SELECT sha256 FROM artifacts WHERE artifact_ref=?", (parent_ref,)).fetchone()
                if r1 and r2 and r1["sha256"] == r2["sha256"]:
                    same_sha = True
            except Exception:
                pass
        if parent_ref is None or same_sha:
            raise ValueError(
                "parent_cohort_required_for_generated_structure: Input structure originated from a generation "
                "job and MUST be paired with its real parent_cohort (binding target_spec as parent_cohort is blocked)."
            )
    if len(refs) == 2:
        return {"structure": refs[0], "target_spec": refs[1], "parent_cohort": refs[1]}, clean
    return {"structure": refs[0], "target_spec": refs[1], "parent_cohort": refs[2]}, clean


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
        "lineage_chain": cand.get("lineage_chain"),
        "canonical_entity_key": cand.get("canonical_entity_key"),
        "valid_backbone_fraction": cand.get("valid_backbone_fraction"),
        "valid_sidechain_atom_fraction": cand.get("valid_sidechain_atom_fraction"),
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
