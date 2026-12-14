"""Unified RFdiffusion4 / RFD4-Proteina cyclic macrocycle generator (rfd4-macrocycle-design@2).

Backed by PEP 660 gx_bio_entity + Gemmi (zero gx_struct_math, zero hand-rolled parsers)
and verified by org.gx.bio-verifier@2.0.0. Zero artificial upper parameter caps.
"""
import math

METHOD = "rfd4-macrocycle-design@2"
ROLES = ("structure", "target_spec")
REQUIRED_GOVERNED_ROLES = ("target_spec",)
RECYCLE_STRATEGIES = (
    "medium/front_loaded",
    "low/front_loaded",
    "high/front_loaded",
    "thinking_medium",
)
ALLOWED_PARAMS = frozenset({
    "num_designs",
    "length_min",
    "length_max",
    "nsteps",
    "seed",
    "recycle_strategy",
    "forbidden_clearance_angstrom",
})


def _parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")

    num_designs = given.get("num_designs")
    if isinstance(num_designs, bool) or not isinstance(num_designs, int) or num_designs < 1:
        raise ValueError("num_designs must be an integer >= 1")

    low, high = given.get("length_min"), given.get("length_max")
    for name, val in (("length_min", low), ("length_max", high)):
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValueError(f"{name} must be an integer >= 0 (0 = inherit from target_spec)")
    if low > 0 and high > 0 and low > high:
        raise ValueError("length_min must not exceed length_max")

    nsteps = given.get("nsteps")
    if isinstance(nsteps, bool) or not isinstance(nsteps, int) or nsteps < 1:
        raise ValueError("nsteps must be an integer >= 1")

    seed = given.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a non-negative integer")

    recycle = given.get("recycle_strategy")
    if recycle not in RECYCLE_STRATEGIES:
        raise ValueError(f"recycle_strategy must be one of {list(RECYCLE_STRATEGIES)}")

    forb = given.get("forbidden_clearance_angstrom")
    if isinstance(forb, bool) or not isinstance(forb, (int, float)) or not math.isfinite(float(forb)):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or a positive finite number")
    fval = float(forb)
    if fval != -1.0 and fval <= 0.0:
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or > 0")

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
    if not isinstance(content, dict) or not str(content.get("schema", "")).startswith("gx.candidate_cohort/"):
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
        "evaluation_ids": [c.get("evaluation_id") for c in candidates if c.get("evaluation_id")],
        "canonical_entity_keys": [c.get("canonical_entity_key") for c in candidates],
        "top_candidate_evaluation_id": top.get("evaluation_id") if top else None,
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
    ctx.capabilities.add_manifest("methods/rfd4-macrocycle-design.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
