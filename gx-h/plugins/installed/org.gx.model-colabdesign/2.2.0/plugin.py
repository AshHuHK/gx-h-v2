"""Unified ColabDesign / AfCycDesign cyclic macrocycle plugin (colabdesign-macrocycle-design@3).

Backed by PEP 660 `gx_bio_entity`, Gemmi, `org.gx.bio-verifier@2.0.0`, and declarative `parameter_specs`.
Co-loads cleanly alongside org.gx.model-colabdesign@2.0.0 (which serves colabdesign-protein-design@2).
"""

MACROCYCLE_METHOD = "colabdesign-macrocycle-design@3"
INSTALLED_AF2_MULTIMER_MODELS = 5
INSTALLED_AF2_COMPLEX_PTM_MODELS = 2


def _macro_params(parameters):
    """Cross-parameter and CLI-safety invariants not expressible in flat scalar parameter_specs."""
    given = dict(parameters)
    for name in ("target_chain", "binder_chain", "hotspots", "rm_aa"):
        val = given[name]
        if val.startswith("-"):
            raise ValueError(f"{name} must be a string not starting with '-'")
        given[name] = val.strip()
    protocol = given["protocol"]
    use_multimer = given["use_multimer"]
    max_models = (
        INSTALLED_AF2_COMPLEX_PTM_MODELS
        if (protocol == "cyclic_binder_hallucination" and use_multimer == "false")
        else INSTALLED_AF2_MULTIMER_MODELS
    )
    if given["num_models"] > max_models:
        raise ValueError(
            f"num_models must be in [1, {max_models}] matching installed AF2 weight files "
            f"for protocol={protocol}, use_multimer={use_multimer}"
        )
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
