"""Receptor-locked ProteinMPNN inverse folding supporting gx.target_spec/1 and gx.target_spec/2.

Locks every target/receptor chain named in target_spec (and verifies 0 receptor mutations
against the input structure), designs only the binder chain(s), applies excluded_amino_acids,
performs Duval cyclic rotation deduplication for head_to_tail_amide macrocycles, and emits
gx.candidate_cohort/4 plus designed-sequences.json for downstream PyRosetta closure bridging.
"""
import math

METHOD = "mpnn-sequence-design@2"
ROLES = ("structure", "target_spec")
REQUIRED_GOVERNED_ROLES = ("target_spec",)
WEIGHT_SETS = ("vanilla", "soluble", "ca")
ALLOWED_PARAMS = frozenset({
    "num_sequences",
    "sampling_temp",
    "seed",
    "weights",
    "binder_chain",
    "omit_aas",
    "lock_receptor_chains",
    "fixed_positions",
    "allow_single_chain_redesign",
})


def _norm_bool_str(name, val):
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, str) and val.strip().lower() in ("true", "false"):
        return val.strip().lower()
    raise ValueError(f"{name} must be 'true' or 'false'")


def _parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")

    num_seq = given.get("num_sequences")
    if isinstance(num_seq, bool) or not isinstance(num_seq, int) or not (1 <= num_seq <= 64):
        raise ValueError("num_sequences must be an integer from 1 to 64")

    temp = given.get("sampling_temp")
    if isinstance(temp, bool) or not isinstance(temp, (int, float)) or not math.isfinite(float(temp)) or not (0.0 < float(temp) <= 1.0):
        raise ValueError("sampling_temp must be a finite number in (0, 1]")

    seed = given.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a non-negative integer")

    weights = given.get("weights")
    if weights not in WEIGHT_SETS:
        raise ValueError(f"weights must be one of {list(WEIGHT_SETS)}")

    binder_chain = given.get("binder_chain", "")
    if not isinstance(binder_chain, str) or binder_chain.startswith("-"):
        raise ValueError("binder_chain must be a string not starting with '-'")
    given["binder_chain"] = binder_chain

    omit_aas = given.get("omit_aas", "")
    if not isinstance(omit_aas, str) or omit_aas.startswith("-"):
        raise ValueError("omit_aas must be a string of 1-letter AA codes (or empty to inherit target_spec)")
    given["omit_aas"] = omit_aas

    given["lock_receptor_chains"] = _norm_bool_str("lock_receptor_chains", given.get("lock_receptor_chains", "true"))
    fixed_pos = given.get("fixed_positions", "")
    if not isinstance(fixed_pos, str) or fixed_pos.startswith("-"):
        raise ValueError("fixed_positions must be a string (e.g. 'B:3,5' or '3,5') not starting with '-'")
    given["fixed_positions"] = fixed_pos
    given["allow_single_chain_redesign"] = _norm_bool_str(
        "allow_single_chain_redesign", given.get("allow_single_chain_redesign", "false")
    )
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply [structure, target_spec]")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) != 2:
        raise ValueError("Supply one complex backbone structure followed by one target_spec")
    return {"structure": refs[0], "target_spec": refs[1]}, clean


def project(content):
    if not isinstance(content, dict) or not str(content.get("schema", "")).startswith("gx.candidate_cohort/"):
        return content
    candidates = content.get("candidates", [])
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "receptor_immutability": content.get("receptor_immutability"),
        "denominators": content.get("denominators"),
        "candidate_ids": [c.get("candidate_id") for c in candidates],
        "sequences": [c.get("sequence") for c in candidates],
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def register(ctx):
    ctx.capabilities.add_manifest("methods/mpnn-sequence-design.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
