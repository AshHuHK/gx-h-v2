"""Generate cyclic macrocycle binders against any compliant target with BoltzGen (v4 / @4).

Two required input roles: ``structure`` (prepared target mmCIF/PDB) and ``target_spec``
(a gx.target_spec/1 or gx.target_spec/2 with screening.decision == 'permitted').
Declares required_governed_roles=['target_spec'], refuses bare parameter overrides
that conflict with frozen TargetSpec constraints, tags GX-appended _struct_conn with
GX_DERIVED_CLOSURE_ANNOTATION, and emits strict gx.candidate_cohort/4 with structure-bound conformer members.
Zero target whitelist: any compliant protein target is accepted.
"""
import math

METHOD = "macrocycle-boltzgen-generate@4"
ROLES = ("structure", "target_spec")
REQUIRED_GOVERNED_ROLES = ("target_spec",)
ALLOWED_PARAMS = frozenset({
    "num_designs",
    "length_min",
    "length_max",
    "seed",
    "inverse_fold_avoid",
    "step_scale",
    "noise_scale",
    "forbidden_clearance_angstrom",
})


def _parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")

    num_designs = given.get("num_designs")
    if isinstance(num_designs, bool) or not isinstance(num_designs, int) or not (1 <= num_designs <= 64):
        raise ValueError("num_designs must be an integer from 1 to 64")

    low, high = given.get("length_min"), given.get("length_max")
    for name, val in (("length_min", low), ("length_max", high)):
        if isinstance(val, bool) or not isinstance(val, int) or not (0 <= val <= 128):
            raise ValueError(f"{name} must be an integer from 0 to 128 (0 = inherit from target_spec)")
    if low > 0 and high > 0 and low > high:
        raise ValueError("length_min must not exceed length_max")

    seed = given.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a non-negative integer")

    avoid = given.get("inverse_fold_avoid")
    if not isinstance(avoid, str) or avoid.startswith("-"):
        raise ValueError("inverse_fold_avoid must be a string not starting with '-'")

    for name in ("step_scale", "noise_scale"):
        val = given.get(name)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or not (0.0 < float(val) <= 10.0):
            raise ValueError(f"{name} must be a finite number in (0, 10]")

    forb = given.get("forbidden_clearance_angstrom")
    if isinstance(forb, bool) or not isinstance(forb, (int, float)) or not math.isfinite(float(forb)):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or a finite number in (0, 100]")
    fval = float(forb)
    if fval != -1.0 and not (0.0 < fval <= 100.0):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or in (0, 100]")

    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError(
            "Supply the target structure first, then a gx.target_spec/1 or gx.target_spec/2 naming "
            "the target chains, hotspots, forbidden residues, design constraints, and permitted screening"
        )
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) != 2:
        raise ValueError("Supply one target structure followed by one target specification")
    return {"structure": refs[0], "target_spec": refs[1]}, clean


def project(content):
    if not isinstance(content, dict) or content.get("schema") not in (
        "gx.candidate_cohort/1",
        "gx.candidate_cohort/2",
        "gx.candidate_cohort/3",
        "gx.candidate_cohort/4",
    ):
        return content
    candidates = content.get("candidates", [])
    top = candidates[0] if candidates else None
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "denominators": content.get("denominators"),
        "candidate_ids": [c.get("candidate_id") for c in candidates],
        "evaluation_ids": [c.get("evaluation_id") for c in candidates if c.get("evaluation_id")],
        "canonical_entity_keys": [c.get("canonical_entity_key") for c in candidates],
        "top_candidate_evaluation_id": top.get("evaluation_id") if top else None,
        "top_candidate_evaluation_lineage": top.get("evaluation_lineage") if top else None,
        "top_candidate_closure": top.get("closure") if top else None,
        "top_candidate_verdicts": top.get("verdicts") if top else None,
        "top_candidate_topology_evidence": top.get("topology_evidence") if top else None,
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def register(ctx):
    ctx.capabilities.add_manifest("methods/macrocycle-boltzgen-generate.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
