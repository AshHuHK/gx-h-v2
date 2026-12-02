"""Audited Protenix base 20250630 v1.0.0 MSA-enabled structure prediction plugin (@2)."""

MSA_METHOD = "protenix-20250630-fold-msa@2"
FOLD_PARAMETERS = ("seeds", "cycle", "step", "samples", "use_msa", "use_rna_msa", "use_template")


def _fold_parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - set(FOLD_PARAMETERS))
    if unknown:
        raise ValueError(f"{MSA_METHOD} takes no parameter(s) {unknown}")
    seeds = given.get("seeds")
    if not isinstance(seeds, str) or not seeds.strip():
        raise ValueError("seeds must be a non-empty comma separated string of non-negative integers")
    parts = [s.strip() for s in seeds.split(",") if s.strip()]
    if not parts or any(not s.isdigit() for s in parts):
        raise ValueError("every seed must be a non-negative integer")
    for name in ("cycle", "step", "samples"):
        value = given.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    truth = {}
    for name in ("use_msa", "use_rna_msa", "use_template"):
        value = given.get(name)
        if isinstance(value, bool) or not isinstance(value, str) or value.strip().lower() not in ("true", "false"):
            raise ValueError(f"{name} must be the string 'true' or 'false'")
        truth[name] = value.strip().lower() == "true"
    if truth["use_rna_msa"] and not truth["use_msa"]:
        raise ValueError("use_rna_msa requires use_msa='true'")
    return given


def validate_msa(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply [request, msa_a3m]: a prepared Protenix request JSON and an A3M alignment")
    given = _fold_parameters(parameters)
    if given["use_msa"].strip().lower() != "true":
        raise ValueError(f"{MSA_METHOD} requires use_msa='true' so the supplied A3M is featurised")


def bind_msa(ctx, capability, refs, parameters):
    clean = _fold_parameters(parameters)
    if len(refs) != 2:
        raise ValueError("Supply [request, msa_a3m]")
    return {"request": refs[0], "msa_a3m": refs[1]}, clean


def project_msa(content):
    if not isinstance(content, dict) or not str(content.get("schema", "")).startswith("gx.protenix_fold/"):
        return content
    return {
        "schema": content["schema"],
        "model_name": content.get("model_name"),
        "training_data_cutoff": content.get("training_data_cutoff"),
        "settings": content.get("settings"),
        "msa": content.get("msa"),
        "msa_supplied": content.get("msa_supplied"),
        "n_msa_reported": content.get("n_msa_reported"),
        "denominators": content.get("denominators"),
        "best": content.get("best"),
        "predictions": [
            {k: row.get(k) for k in ("entry", "seed", "rank", "plddt", "ptm", "iptm")}
            for row in content.get("predictions", [])
        ],
        "read_full_record_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/protenix-20250630-fold-msa.json")
    ctx.goal_methods.register(MSA_METHOD, validate=validate_msa, bind=bind_msa, project=project_msa)
