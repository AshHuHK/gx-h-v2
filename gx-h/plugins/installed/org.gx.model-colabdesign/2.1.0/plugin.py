"""Unified ColabDesign / AfCycDesign cyclic macrocycle plugin (colabdesign-macrocycle-design@2).

Co-loads cleanly alongside org.gx.model-colabdesign@2.0.0 (which serves colabdesign-protein-design@2).
Zero artificial upper parameter caps; num_models validated strictly against installed AF2 weight count.
"""

MACROCYCLE_METHOD = "colabdesign-macrocycle-design@2"
INSTALLED_AF2_MULTIMER_MODELS = 5
INSTALLED_AF2_PTM_MODELS = 5
INSTALLED_AF2_COMPLEX_PTM_MODELS = 2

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


def _clean_str(name, val):
    if not isinstance(val, str) or val.startswith("-"):
        raise ValueError(f"{name} must be a string not starting with '-'")
    return val.strip()


def _macro_params(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - MACRO_PARAMS)
    if unknown:
        raise ValueError(f"{MACROCYCLE_METHOD} takes no parameter(s) {unknown}")
    protocol = given.get("protocol")
    if protocol not in ("cyclic_binder_hallucination", "cyclic_monomer_hallucination", "cyclic_fixbb_redesign"):
        raise ValueError("protocol must be one of 'cyclic_binder_hallucination', 'cyclic_monomer_hallucination', 'cyclic_fixbb_redesign'")
    if given.get("design_mode") not in ("pssm_semigreedy", "3stage"):
        raise ValueError("design_mode must be 'pssm_semigreedy' or '3stage'")
    use_multimer = _bool_str("use_multimer", given.get("use_multimer", "true"))
    given["use_multimer"] = use_multimer
    for s in ("target_chain", "binder_chain", "hotspots", "rm_aa"):
        given[s] = _clean_str(s, given.get(s, ""))

    ring_len = given.get("ring_length")
    if isinstance(ring_len, bool) or not isinstance(ring_len, int) or ring_len < 3:
        raise ValueError("ring_length must be an integer >= 3")

    for name in ("linear_priming_iters", "soft_iters", "temp_iters", "hard_iters", "num_recycles", "seed"):
        val = given.get(name)
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValueError(f"{name} must be a non-negative integer")

    max_models = (
        INSTALLED_AF2_COMPLEX_PTM_MODELS
        if (protocol == "cyclic_binder_hallucination" and use_multimer == "false")
        else INSTALLED_AF2_MULTIMER_MODELS
    )
    num_models = given.get("num_models")
    if isinstance(num_models, bool) or not isinstance(num_models, int) or not (1 <= num_models <= max_models):
        raise ValueError(f"num_models must be in [1, {max_models}] matching installed AF2 weight files for protocol={protocol}, use_multimer={use_multimer}")

    return given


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
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def describe_macro(capability):
    if capability != MACROCYCLE_METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": ["target_spec"]}


def register(ctx):
    ctx.capabilities.add_manifest("methods/colabdesign-macrocycle-design.json")
    ctx.goal_methods.register(
        MACROCYCLE_METHOD,
        describe=describe_macro,
        validate=validate_macro,
        bind=bind_macro,
        project=project_macro,
    )
