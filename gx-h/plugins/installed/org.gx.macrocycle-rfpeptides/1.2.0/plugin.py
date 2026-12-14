"""Unified RFpeptides Cyclic Macrocycle Backbone Generator (`rfpeptides-macrocycle-design@3`)."""
import math

METHOD = "rfpeptides-macrocycle-design@3"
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
    num_designs = given.get("num_designs", 4)
    if isinstance(num_designs, bool) or not isinstance(num_designs, int) or num_designs < 1:
        raise ValueError("num_designs must be an integer >= 1")
    low = given.get("length_min", 0)
    high = given.get("length_max", 0)
    for name, val in (("length_min", low), ("length_max", high)):
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValueError(f"{name} must be an integer >= 0 (0 = inherit from target_spec)")
    if low > 0 and high > 0 and low > high:
        raise ValueError("length_min must not exceed length_max")
    diffuser_t = given.get("diffuser_t", 50)
    if isinstance(diffuser_t, bool) or not isinstance(diffuser_t, int) or diffuser_t < 1:
        raise ValueError("diffuser_t must be an integer >= 1")
    seed = given.get("seed", 42)
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a non-negative integer")
    forb = given.get("forbidden_clearance_angstrom", -1.0)
    if isinstance(forb, bool) or not isinstance(forb, (int, float)) or not math.isfinite(float(forb)):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or > 0")
    if float(forb) != -1.0 and float(forb) <= 0.0:
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or > 0")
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
    if not isinstance(content, dict) or content.get("schema") != "gx.candidate_cohort/4":
        return content
    cands = content.get("candidates") or []
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "candidate_ids": [c.get("candidate_id") for c in cands],
        "top_candidate_closure": cands[0].get("closure") if cands else None,
        "read_full_cohort_with": "gx_read_artifact",
    }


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
    ctx.capabilities.add_manifest("methods/rfpeptides-macrocycle-design.json")
    ctx.goal_methods.register(
        METHOD,
        describe=describe,
        validate=validate,
        bind=bind,
        project=project,
        dependencies=dependencies,
    )
