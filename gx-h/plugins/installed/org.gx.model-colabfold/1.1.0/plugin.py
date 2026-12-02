"""Primary offline AlphaFold 2.3.2 / ColabFold 1.6.2 structure & complex prediction plugin (@2)."""

FOLD = "colabfold-af2-fold@2"

FOLD_PARAMS = frozenset({
    "model_type",
    "num_models",
    "num_recycles",
    "num_seeds",
    "random_seed",
    "amber_relax",
    "use_gpu_relax",
    "chain_id",
})


def _check_bool_str(name, val):
    if isinstance(val, bool) or not isinstance(val, str) or val.strip().lower() not in ("true", "false"):
        raise ValueError(f"{name} must be the string 'true' or 'false'")
    return val.strip().lower()


def _fold_params(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - FOLD_PARAMS)
    if unknown:
        raise ValueError(f"{FOLD} takes no parameter(s) {unknown}")
    mtype = given.get("model_type", "auto")
    if mtype not in ("auto", "alphafold2_ptm", "alphafold2_multimer_v3"):
        raise ValueError("model_type must be one of 'auto', 'alphafold2_ptm', 'alphafold2_multimer_v3'")
    for name, lo, hi in (("num_models", 1, 5), ("num_recycles", 1, 20), ("num_seeds", 1, 5), ("random_seed", 0, 1000000)):
        val = given.get(name)
        if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
            raise ValueError(f"{name} must be an integer in [{lo}, {hi}]")
    given["amber_relax"] = _check_bool_str("amber_relax", given.get("amber_relax", "false"))
    given["use_gpu_relax"] = _check_bool_str("use_gpu_relax", given.get("use_gpu_relax", "false"))
    cid = given.get("chain_id", "")
    if not isinstance(cid, str) or cid.startswith("-"):
        raise ValueError("chain_id must be a string not starting with '-'")
    given["chain_id"] = cid.strip()
    return given


def validate_fold(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (1, 2):
        raise ValueError("Supply [input] (FASTA/A3M/PDB/mmCIF/JSON) or [input, msa_a3m]")
    _fold_params(parameters)


def bind_fold(ctx, capability, refs, parameters):
    clean = _fold_params(parameters)
    if len(refs) == 1:
        return {"input": refs[0], "msa_a3m": refs[0]}, clean
    if len(refs) == 2:
        return {"input": refs[0], "msa_a3m": refs[1]}, clean
    raise ValueError("Supply 1 or 2 inputs")


def project_fold(content):
    if not isinstance(content, dict) or not str(content.get("schema", "")).startswith("gx.colabfold_af2_fold/"):
        return content
    return {
        "schema": content["schema"],
        "query_name": content.get("query_name"),
        "model_type": content.get("model_type"),
        "msa": content.get("msa"),
        "msa_depth": content.get("msa_depth"),
        "settings": content.get("settings"),
        "best": content.get("best"),
        "denominators": content.get("denominators"),
        "predictions": [
            {k: row.get(k) for k in ("rank", "state", "model", "seed", "plddt", "ptm", "iptm")}
            for row in content.get("predictions", [])
        ],
        "elapsed_seconds": content.get("elapsed_seconds"),
        "read_full_record_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/colabfold-af2-fold.json")
    ctx.goal_methods.register(FOLD, validate=validate_fold, bind=bind_fold, project=project_fold)
