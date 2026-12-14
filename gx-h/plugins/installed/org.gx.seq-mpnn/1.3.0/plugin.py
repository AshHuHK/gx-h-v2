"""Unified receptor-locked ProteinMPNN inverse folding (`mpnn-sequence-design@4`).

Control-plane Gemmi + gx_bio_entity wrapper dispatching ProteinMPNN in the isolated ligandmpnn
worker interpreter with file-only exchange, worker self-observation, host-enforced
`disable_cross_node_reuse: true`, and zero arbitrary upper parameter caps.
"""
import math
import re

METHOD = "mpnn-sequence-design@4"
ROLES = ("structure", "target_spec")
REQUIRED_GOVERNED_ROLES = ("target_spec",)
WEIGHT_SETS = ("vanilla", "soluble", "ca")
PROTECTED_ROLES = ("target", "receptor", "scaffold")
DESIGNABLE_ROLES = ("binder", "design", "designed", "ligand_protein")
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

    num_seq = given.get("num_sequences", 8)
    if isinstance(num_seq, bool) or not isinstance(num_seq, int) or num_seq < 1:
        raise ValueError("num_sequences must be an integer >= 1")
    given["num_sequences"] = num_seq

    temp = given.get("sampling_temp", 0.15)
    if isinstance(temp, bool) or not isinstance(temp, (int, float)) or not math.isfinite(float(temp)) or float(temp) <= 0.0:
        raise ValueError("sampling_temp must be a finite number > 0")
    given["sampling_temp"] = float(temp)

    seed = given.get("seed", 37)
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a non-negative integer")
    given["seed"] = seed

    weights = given.get("weights", "vanilla")
    if weights not in WEIGHT_SETS:
        raise ValueError(f"weights must be one of {list(WEIGHT_SETS)}")
    given["weights"] = weights

    for name in ("binder_chain", "omit_aas", "fixed_positions"):
        val = given.get(name, "")
        if not isinstance(val, str) or val.startswith("-"):
            raise ValueError(f"{name} must be a string not starting with '-'")
        given[name] = val

    given["lock_receptor_chains"] = _norm_bool_str("lock_receptor_chains", given.get("lock_receptor_chains", "true"))
    given["allow_single_chain_redesign"] = _norm_bool_str(
        "allow_single_chain_redesign", given.get("allow_single_chain_redesign", "false")
    )
    return given


def _check_chain_mapping_pre_dispatch(ctx, struct_ref, spec_ref, clean, *, producers=None):
    prods = producers or {}
    if not isinstance(spec_ref, str) or spec_ref in prods:
        return
    try:
        spec = ctx.read_json(spec_ref)
    except Exception:
        return
    if not isinstance(spec, dict):
        return

    entities = spec.get("entities") or []
    protected_declared = [
        str(e.get("chain")).strip()
        for e in entities
        if isinstance(e, dict) and e.get("role") in PROTECTED_ROLES and e.get("chain")
    ]
    for tc in spec.get("target_chains") or []:
        if isinstance(tc, str) and tc.strip() and tc.strip() not in protected_declared:
            protected_declared.append(tc.strip())

    explicit_spec_designable = [
        str(e.get("chain")).strip()
        for e in entities
        if isinstance(e, dict) and e.get("role") in DESIGNABLE_ROLES and e.get("chain")
    ]
    cm = spec.get("chain_mapping") if isinstance(spec.get("chain_mapping"), dict) else {}
    dc = spec.get("design_constraints") if isinstance(spec.get("design_constraints"), dict) else {}
    for src_list in (cm.get("designable_chains"), dc.get("designable_chains")):
        if isinstance(src_list, list):
            for c in src_list:
                if isinstance(c, str) and c.strip() and c.strip() not in explicit_spec_designable:
                    explicit_spec_designable.append(c.strip())

    param_binders = [c.strip() for c in re.split(r"[,;\s]+", clean.get("binder_chain", "").strip()) if c.strip()]
    allow_single = clean.get("allow_single_chain_redesign", "false") == "true"
    lock_receptor = clean.get("lock_receptor_chains", "true") == "true"

    if protected_declared and not explicit_spec_designable and not param_binders and not allow_single:
        raise ValueError(
            f"missing_designable_chain_mapping: target_spec declares protected chain(s) {protected_declared} "
            f"without any designable/binder chain mapping or binder_chain parameter."
        )
    if param_binders and explicit_spec_designable and set(param_binders) != set(explicit_spec_designable):
        raise ValueError(
            f"Conflicting designable chain mapping: binder_chain={param_binders} disagrees with "
            f"target_spec designable chains={explicit_spec_designable}"
        )
    designed = param_binders or explicit_spec_designable
    overlap = sorted(set(designed) & set(protected_declared))
    if overlap and (lock_receptor or not allow_single):
        raise ValueError(
            f"designed chain(s) {overlap} overlap locked protected target/receptor chain(s) {protected_declared}"
        )


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply [structure, target_spec]")
    clean = _parameters(parameters)
    _check_chain_mapping_pre_dispatch(ctx, inputs[0], inputs[1], clean, producers=producers)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) != 2:
        raise ValueError("Supply one complex backbone structure followed by one target_spec")
    _check_chain_mapping_pre_dispatch(ctx, refs[0], refs[1], clean)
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
