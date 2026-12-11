"""Offline SSD GPU RFDpoly + NA-MPNN + ViennaRNA plugin for RNA aptamer design."""

RFDPOLY_METHOD = "rfdpoly-rna-aptamer-design@1"
NAMPNN_METHOD = "nampnn-rna-sequence-design@1"

RFDPOLY_MODES = ("protein_aptamer", "rna_denovo", "motif_scaffold", "partial_diffusion")
RFDPOLY_CKPTS = ("multi_polymer", "rna_only")
RFDPOLY_ALLOWED = frozenset({
    "mode",
    "checkpoint",
    "rna_length",
    "target_chain",
    "hotspots",
    "contig",
    "polymer_chains",
    "target_ss",
    "target_ss_pairs",
    "diffuser_t",
    "partial_t",
    "num_designs",
    "update_seq_t",
    "aa_decode_steps",
    "deterministic",
    "seed",
})

NAMPNN_CKPTS = ("rfdpoly_rna", "design", "specificity")
NAMPNN_ALLOWED = frozenset({
    "checkpoint",
    "design_na_only",
    "chains_to_design",
    "fixed_residues",
    "target_ss",
    "num_seqs",
    "num_batches",
    "temperature",
    "seed",
})


def _check_bool_str(name, val):
    if isinstance(val, bool) or not isinstance(val, str) or val.strip().lower() not in ("true", "false"):
        raise ValueError(f"{name} must be the string 'true' or 'false'")
    return val.strip().lower()


def _check_safe_str(name, val):
    if not isinstance(val, str) or val.startswith("-"):
        raise ValueError(f"{name} must be a string not starting with '-'")
    return val.strip()


def _check_int(name, val, lo, hi):
    if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
        raise ValueError(f"{name} must be an integer in [{lo}, {hi}]")
    return val


def _rfdpoly_parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - RFDPOLY_ALLOWED)
    if unknown:
        raise ValueError(f"{RFDPOLY_METHOD} takes no parameter(s) {unknown}")
    if given.get("mode") not in RFDPOLY_MODES:
        raise ValueError(f"mode must be one of {list(RFDPOLY_MODES)}")
    if given.get("checkpoint", "multi_polymer") not in RFDPOLY_CKPTS:
        raise ValueError(f"checkpoint must be one of {list(RFDPOLY_CKPTS)}")
    given["update_seq_t"] = _check_bool_str("update_seq_t", given.get("update_seq_t", "true"))
    given["deterministic"] = _check_bool_str("deterministic", given.get("deterministic", "true"))
    for sname in ("target_chain", "hotspots", "contig", "polymer_chains", "target_ss", "target_ss_pairs"):
        given[sname] = _check_safe_str(sname, given.get(sname, ""))
    given["rna_length"] = _check_int("rna_length", given.get("rna_length", 36), 8, 300)
    given["diffuser_t"] = _check_int("diffuser_t", given.get("diffuser_t", 50), 15, 200)
    given["partial_t"] = _check_int("partial_t", given.get("partial_t", 0), 0, 199)
    given["num_designs"] = _check_int("num_designs", given.get("num_designs", 2), 1, 32)
    given["aa_decode_steps"] = _check_int("aa_decode_steps", given.get("aa_decode_steps", 40), 0, 200)
    given["seed"] = _check_int("seed", given.get("seed", 0), 0, 1000000)
    if given["mode"] in ("motif_scaffold", "partial_diffusion") and not given["contig"]:
        raise ValueError(f"mode={given['mode']} requires a non-empty contig string")
    if given["partial_t"] >= given["diffuser_t"]:
        raise ValueError("partial_t must be strictly less than diffuser_t")
    return given


def _nampnn_parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - NAMPNN_ALLOWED)
    if unknown:
        raise ValueError(f"{NAMPNN_METHOD} takes no parameter(s) {unknown}")
    if given.get("checkpoint", "rfdpoly_rna") not in NAMPNN_CKPTS:
        raise ValueError(f"checkpoint must be one of {list(NAMPNN_CKPTS)}")
    given["design_na_only"] = _check_bool_str("design_na_only", given.get("design_na_only", "true"))
    for sname in ("chains_to_design", "fixed_residues", "target_ss"):
        given[sname] = _check_safe_str(sname, given.get(sname, ""))
    given["num_seqs"] = _check_int("num_seqs", given.get("num_seqs", 8), 1, 128)
    given["num_batches"] = _check_int("num_batches", given.get("num_batches", 1), 1, 16)
    given["seed"] = _check_int("seed", given.get("seed", 42), 0, 1000000)
    temp = given.get("temperature", 0.1)
    if isinstance(temp, bool) or not isinstance(temp, (int, float)) or not (0.01 <= float(temp) <= 2.0):
        raise ValueError("temperature must be a float in [0.01, 2.0]")
    given["temperature"] = float(temp)
    return given


def validate_rfdpoly(ctx, capability, inputs, parameters, *, producers):
    clean = _rfdpoly_parameters(parameters)
    if clean["mode"] == "rna_denovo":
        if len(inputs) not in (0, 1, 2):
            raise ValueError("mode=rna_denovo accepts 0, 1 ([structure]), or 2 ([structure, target_spec]) inputs")
    elif len(inputs) not in (1, 2):
        raise ValueError("Supply [structure] (PDB/mmCIF) or [structure, target_spec]")


def bind_rfdpoly(ctx, capability, refs, parameters):
    clean = _rfdpoly_parameters(parameters)
    if len(refs) == 0:
        if clean["mode"] != "rna_denovo":
            raise ValueError(f"mode={clean['mode']} requires a target/motif structure input")
        return {}, clean
    if len(refs) == 1:
        return {"structure": refs[0]}, clean
    if len(refs) == 2:
        return {"structure": refs[0], "target_spec": refs[1]}, clean
    raise ValueError("Supply 0 (rna_denovo only), 1, or 2 inputs")


def _project_cohort(content):
    candidates = content.get("candidates") or []
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "chain_mapping": content.get("chain_mapping"),
        "denominators": content.get("denominators"),
        "candidate_ids": [c.get("candidate_id") for c in candidates if isinstance(c, dict)],
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def project_rfdpoly(content):
    if not isinstance(content, dict):
        return content
    if content.get("schema") == "gx.candidate_cohort/4":
        return _project_cohort(content)
    if content.get("schema") != "gx.rfdpoly_rna_aptamer_design/1":
        return content
    return {
        "schema": content["schema"],
        "mode": content.get("mode"),
        "checkpoint": content.get("checkpoint"),
        "settings": content.get("settings"),
        "denominators": content.get("denominators"),
        "best": content.get("best"),
        "summary_stats": content.get("summary_stats"),
        "elapsed_seconds": content.get("elapsed_seconds"),
        "read_full_record_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def validate_nampnn(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 1:
        raise ValueError("Supply [structure] (PDB or mmCIF RNA/nucleoprotein structure)")
    _nampnn_parameters(parameters)


def bind_nampnn(ctx, capability, refs, parameters):
    clean = _nampnn_parameters(parameters)
    if len(refs) != 1:
        raise ValueError("Supply exactly 1 structure input")
    return {"structure": refs[0]}, clean


def project_nampnn(content):
    if not isinstance(content, dict):
        return content
    if content.get("schema") == "gx.candidate_cohort/4":
        return _project_cohort(content)
    if content.get("schema") != "gx.nampnn_rna_sequence_design/1":
        return content
    return {
        "schema": content["schema"],
        "checkpoint": content.get("checkpoint"),
        "settings": content.get("settings"),
        "denominators": content.get("denominators"),
        "best": content.get("best"),
        "summary_stats": content.get("summary_stats"),
        "elapsed_seconds": content.get("elapsed_seconds"),
        "read_full_record_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/rfdpoly-rna-aptamer-design.json")
    ctx.capabilities.add_manifest("methods/nampnn-rna-sequence-design.json")
    ctx.goal_methods.register(
        RFDPOLY_METHOD,
        validate=validate_rfdpoly,
        bind=bind_rfdpoly,
        project=project_rfdpoly,
    )
    ctx.goal_methods.register(
        NAMPNN_METHOD,
        validate=validate_nampnn,
        bind=bind_nampnn,
        project=project_nampnn,
    )
