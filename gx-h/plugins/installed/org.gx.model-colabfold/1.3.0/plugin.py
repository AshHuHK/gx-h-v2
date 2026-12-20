"""Primary offline AlphaFold 2.3.2 / ColabFold 1.6.2 structure & complex prediction plugin (@4).

Declarative parameter_specs validate all 8 scalar/enum/range parameters in gx_core;
plugin.py keeps only input-arity, CLI-safety chain_id guard, binding, and summary projection.
"""

FOLD = "colabfold-af2-fold@4"


def _fold_params(parameters):
    """CLI-safety invariant not expressible in flat scalar parameter_specs."""
    given = dict(parameters)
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
