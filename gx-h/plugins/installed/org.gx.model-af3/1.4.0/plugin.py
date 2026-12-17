"""Station-bound AlphaFold 3 general structure prediction (`af3-fold@3`) verified by `org.gx.bio-verifier@3.0.0`."""

FOLD = "af3-fold@3"
FOLD_PARAMETERS = ("seed", "diffusion_samples", "recycles", "buckets")


def _fold_parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - set(FOLD_PARAMETERS))
    if unknown:
        raise ValueError(f"{FOLD} takes no parameter(s) {unknown}")
    for name in ("seed", "diffusion_samples", "recycles"):
        value = given.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    buckets = given.get("buckets")
    if not isinstance(buckets, str) or not buckets.strip():
        raise ValueError("buckets must be a comma separated string of token bucket sizes")
    for piece in buckets.split(","):
        if not piece.strip().isdigit():
            raise ValueError(f"bucket {piece!r} is not a positive integer")
    return given


def validate_fold(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 1:
        raise ValueError("Supply exactly one AlphaFold 3 input JSON, normally the data.json an "
                         "af3-msa-template-search produced or a prepared AF3 request JSON. "
                         "This capability does not search: it folds the features the request carries")
    _fold_parameters(parameters)


def bind_fold(ctx, capability, refs, parameters):
    _fold_parameters(parameters)
    if len(refs) != 1:
        raise ValueError("Supply exactly one AlphaFold 3 input JSON")
    return {"request": refs[0]}, dict(parameters)


def project_fold(content):
    if not isinstance(content, dict) or content.get("schema") != "gx.af3_fold/1":
        return content
    return {
        "schema": content["schema"],
        "name": content.get("name"),
        "settings": content.get("settings"),
        "msa": content.get("msa"),
        "denominators": content.get("denominators"),
        "model_confidences": content.get("model_confidences"),
        "output_terms": content.get("output_terms"),
        "read_full_record_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/af3-fold.json")
    ctx.goal_methods.register(FOLD, validate=validate_fold, bind=bind_fold, project=project_fold)
