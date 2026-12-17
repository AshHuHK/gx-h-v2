"""Independent Protenix v2 all-atom structure prediction (`protenix-v2-fold@2`) verified by `org.gx.bio-verifier@3.0.0`."""

V2 = "protenix-v2-fold@2"
PARAMETERS = ("seeds", "cycle", "step", "samples", "use_msa", "use_rna_msa", "use_template")


def _parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - set(PARAMETERS))
    if unknown:
        raise ValueError(f"this method takes no parameter(s) {unknown}")

    seeds = given.get("seeds")
    if not isinstance(seeds, str) or not seeds.strip():
        raise ValueError("seeds must be a non-empty comma separated string, e.g. \"101\" or "
                         "\"101,102\"; it is recorded with every prediction")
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
        if isinstance(value, bool) or not isinstance(value, str) or \
                value.strip().lower() not in ("true", "false"):
            raise ValueError(f"{name} must be the string 'true' or 'false'")
        truth[name] = value.strip().lower() == "true"
    if truth["use_rna_msa"] and not truth["use_msa"]:
        raise ValueError("use_rna_msa requires use_msa: upstream's --use_msa false suppresses the "
                         "RNA MSA features too, so the pair would not do what it says")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (1, 2):
        raise ValueError("Supply a prepared Protenix request JSON, optionally followed by one A3M "
                         "for its protein chain. This capability does not derive a request from "
                         "coordinates")
    given = _parameters(parameters)
    if len(inputs) == 2 and given["use_msa"].strip().lower() != "true":
        raise ValueError("an MSA was supplied as a second input but use_msa is 'false'; upstream "
                         "would read the file and drop the features, which reads afterwards as an "
                         "MSA run that used none")


def bind(ctx, capability, refs, parameters):
    _parameters(parameters)
    if len(refs) not in (1, 2):
        raise ValueError("Supply one request JSON, optionally followed by one A3M")
    bound = {"request": refs[0]}
    if len(refs) == 2:
        bound["msa_a3m"] = refs[1]
    return bound, dict(parameters)


def project(content):
    if not isinstance(content, dict) or content.get("schema") != "gx.protenix_fold/1":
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
    ctx.capabilities.add_manifest("methods/protenix-v2-fold.json")
    ctx.goal_methods.register(V2, validate=validate, bind=bind, project=project)
