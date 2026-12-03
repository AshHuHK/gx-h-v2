"""Generate cyclic macrocycle backbones against any compliant target with RFpeptides (@2).

Reuses the station's existing SE(3) environment (gx-rfpeptides -> conda/envs/gx-rfdiffusion1-se3),
upstream RFdiffusion-rfpeptides code mount, and Complex_base_ckpt.pt / Base_ckpt.pt weights.
Enforces inference.cyclic=True, inference.cyc_chains='a', reuses gx_struct_math's unified target
residue map, generates chain-break-preserving positive-integer temporary target PDBs whenever
author numbers include <=0 or insertion codes (or non-monotonic / gapped geometry), maps hotspots
synchronously, and restores exact original residue identities, author numbers, and insertion codes
via each design's .trb mapping with verified zero receptor mutations.
"""
import math

METHOD = "rfpeptides-macrocycle-design@2"
ROLES = ("structure", "target_spec")
REQUIRED_GOVERNED_ROLES = ("target_spec",)
ALLOWED_PARAMS = frozenset({
    "num_designs",
    "length_min",
    "length_max",
    "diffuser_t",
    "seed",
    "forbidden_clearance_angstrom",
})


def _parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")

    num_designs = given.get("num_designs")
    if isinstance(num_designs, bool) or not isinstance(num_designs, int) or not (1 <= num_designs <= 32):
        raise ValueError("num_designs must be an integer from 1 to 32")

    low, high = given.get("length_min"), given.get("length_max")
    for name, val in (("length_min", low), ("length_max", high)):
        if isinstance(val, bool) or not isinstance(val, int) or not (0 <= val <= 64):
            raise ValueError(f"{name} must be an integer from 0 to 64 (0 = inherit from target_spec)")
    if low > 0 and high > 0 and low > high:
        raise ValueError("length_min must not exceed length_max")

    diffuser_t = given.get("diffuser_t")
    if isinstance(diffuser_t, bool) or not isinstance(diffuser_t, int) or not (10 <= diffuser_t <= 200):
        raise ValueError("diffuser_t must be an integer from 10 to 200")

    seed = given.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a non-negative integer")

    forb = given.get("forbidden_clearance_angstrom")
    if isinstance(forb, bool) or not isinstance(forb, (int, float)) or not math.isfinite(float(forb)):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or a finite number in (0, 100]")
    fval = float(forb)
    if fval != -1.0 and not (0.0 < fval <= 100.0):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or in (0, 100]")

    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply [structure, target_spec]")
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
        "conditioning_applied": content.get("conditioning_applied"),
        "receptor_immutability": content.get("receptor_immutability"),
        "denominators": content.get("denominators"),
        "candidate_ids": [c.get("candidate_id") for c in candidates],
        "top_candidate_closure": top.get("closure") if top else None,
        "top_candidate_verdicts": top.get("verdicts") if top else None,
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def register(ctx):
    ctx.capabilities.add_manifest("methods/rfpeptides-macrocycle-design.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
