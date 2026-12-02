"""Offline ColabDesign v2 plugin: general protein design (@2) + AfCycDesign cyclic macrocycle design (@1)."""

PROTEIN_METHOD = "colabdesign-protein-design@2"
MACROCYCLE_METHOD = "colabdesign-macrocycle-design@1"

PROTEIN_PARAMS = frozenset({
    "protocol", "mode", "use_multimer", "initial_guess",
    "target_chain", "design_chain", "binder_chain", "allow_receptor_redesign",
    "binder_len", "hotspots",
    "soft_iters", "temp_iters", "hard_iters",
    "num_recycles", "num_models", "seed", "rm_aa",
})

MACRO_PARAMS = frozenset({
    "protocol", "design_mode", "use_multimer",
    "target_chain", "binder_chain", "ring_length", "hotspots",
    "linear_priming_iters", "soft_iters", "temp_iters", "hard_iters",
    "num_recycles", "num_models", "seed", "rm_aa",
})


def _bool_str(name, val):
    if isinstance(val, bool) or not isinstance(val, str) or val.strip().lower() not in ("true", "false"):
        raise ValueError(f"{name} must be the string 'true' or 'false'")
    return val.strip().lower()


def _clean_str(name, val, max_len=512):
    if not isinstance(val, str) or val.startswith("-") or len(val) > max_len:
        raise ValueError(f"{name} must be a string (<= {max_len} chars) not starting with '-'")
    return val.strip()


def _protein_params(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - PROTEIN_PARAMS)
    if unknown:
        raise ValueError(f"{PROTEIN_METHOD} takes no parameter(s) {unknown}")
    if given.get("protocol") not in ("fixbb", "binder", "hallucination", "partial"):
        raise ValueError("protocol must be one of 'fixbb', 'binder', 'hallucination', 'partial'")
    if given.get("mode") not in ("design_3stage", "design_semigreedy", "predict"):
        raise ValueError("mode must be one of 'design_3stage', 'design_semigreedy', 'predict'")
    for b in ("use_multimer", "initial_guess", "allow_receptor_redesign"):
        given[b] = _bool_str(b, given.get(b, "false"))
    for s in ("target_chain", "design_chain", "binder_chain", "hotspots", "rm_aa"):
        given[s] = _clean_str(s, given.get(s, ""))
    for name, lo, hi in (
        ("binder_len", 5, 500), ("soft_iters", 0, 500), ("temp_iters", 0, 500),
        ("hard_iters", 0, 200), ("num_recycles", 0, 12), ("num_models", 1, 5), ("seed", 0, 1000000),
    ):
        val = given.get(name)
        if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
            raise ValueError(f"{name} must be an integer in [{lo}, {hi}]")
    return given


def _macro_params(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - MACRO_PARAMS)
    if unknown:
        raise ValueError(f"{MACROCYCLE_METHOD} takes no parameter(s) {unknown}")
    if given.get("protocol") not in ("cyclic_binder_hallucination", "cyclic_monomer_hallucination", "cyclic_fixbb_redesign"):
        raise ValueError("protocol must be one of 'cyclic_binder_hallucination', 'cyclic_monomer_hallucination', 'cyclic_fixbb_redesign'")
    if given.get("design_mode") not in ("pssm_semigreedy", "3stage"):
        raise ValueError("design_mode must be 'pssm_semigreedy' or '3stage'")
    given["use_multimer"] = _bool_str("use_multimer", given.get("use_multimer", "true"))
    for s in ("target_chain", "binder_chain", "hotspots", "rm_aa"):
        given[s] = _clean_str(s, given.get(s, ""))
    for name, lo, hi in (
        ("ring_length", 6, 24), ("linear_priming_iters", 0, 100),
        ("soft_iters", 0, 300), ("temp_iters", 0, 300), ("hard_iters", 0, 200),
        ("num_recycles", 0, 12), ("num_models", 1, 5), ("seed", 0, 1000000),
    ):
        val = given.get(name)
        if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
            raise ValueError(f"{name} must be an integer in [{lo}, {hi}]")
    return given


def validate_protein(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (1, 2):
        raise ValueError("Supply [input] or [input, target_spec]")
    _protein_params(parameters)


def bind_protein(ctx, capability, refs, parameters):
    clean = _protein_params(parameters)
    if len(refs) == 1:
        return {"input": refs[0], "target_spec": refs[0]}, clean
    if len(refs) == 2:
        return {"input": refs[0], "target_spec": refs[1]}, clean
    raise ValueError("Supply 1 or 2 inputs")


def project_protein(content):
    if not isinstance(content, dict) or not str(content.get("schema", "")).startswith("gx.colabdesign_protein_design/"):
        return content
    return {
        "schema": content["schema"],
        "protocol": content.get("protocol"),
        "mode": content.get("mode"),
        "weight_family": content.get("weight_family"),
        "receptor_mutation_count": content.get("receptor_mutation_count"),
        "settings": content.get("settings"),
        "designed_sequences": content.get("designed_sequences"),
        "best": content.get("best"),
        "denominators": content.get("denominators"),
        "elapsed_seconds": content.get("elapsed_seconds"),
        "read_full_record_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def validate_macro(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply [structure, target_spec] (target_spec with screening.decision='permitted')")
    _macro_params(parameters)


def bind_macro(ctx, capability, refs, parameters):
    clean = _macro_params(parameters)
    if len(refs) != 2:
        raise ValueError("Supply [structure, target_spec]")
    return {"structure": refs[0], "target_spec": refs[1]}, clean


def project_macro(content):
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
        "canonical_entity_key": cand.get("canonical_entity_key"),
        "sequence": cand.get("sequence"),
        "closure": cand.get("closure"),
        "verdicts": cand.get("verdicts"),
        "raw_measurements": cand.get("raw_measurements"),
        "scores": cand.get("scores", []),
        "filters": cand.get("filters", []),
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def describe_macro(capability):
    if capability != MACROCYCLE_METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": ["target_spec"]}


def describe_protein(capability):
    if capability != PROTEIN_METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": ["target_spec"]}


def register(ctx):
    ctx.capabilities.add_manifest("methods/colabdesign-protein-design.json")
    ctx.capabilities.add_manifest("methods/colabdesign-macrocycle-design.json")
    ctx.goal_methods.register(
        PROTEIN_METHOD, describe=describe_protein, validate=validate_protein, bind=bind_protein, project=project_protein,
    )
    ctx.goal_methods.register(
        MACROCYCLE_METHOD, describe=describe_macro, validate=validate_macro, bind=bind_macro, project=project_macro,
    )
