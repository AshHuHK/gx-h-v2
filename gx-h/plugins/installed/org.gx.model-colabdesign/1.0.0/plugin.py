"""Offline SSD GPU ColabDesign plugin (AF2 backpropagation design and initial-guess scoring)."""

METHOD = "colabdesign-af2-design@1"
PROTOCOLS = ("fixbb", "binder", "hallucination", "partial")
MODES = ("design_3stage", "design_semigreedy", "predict")
ALLOWED_PARAMS = frozenset({
    "protocol",
    "mode",
    "use_multimer",
    "initial_guess",
    "target_chain",
    "binder_chain",
    "binder_len",
    "hotspots",
    "soft_iters",
    "temp_iters",
    "hard_iters",
    "num_recycles",
    "num_models",
    "seed",
    "rm_aa",
})


def _check_bool_str(name, val):
    if isinstance(val, bool) or not isinstance(val, str) or val.strip().lower() not in ("true", "false"):
        raise ValueError(f"{name} must be the string 'true' or 'false'")
    return val.strip().lower()


def _parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")
    if given.get("protocol") not in PROTOCOLS:
        raise ValueError(f"protocol must be one of {list(PROTOCOLS)}")
    if given.get("mode") not in MODES:
        raise ValueError(f"mode must be one of {list(MODES)}")
    given["use_multimer"] = _check_bool_str("use_multimer", given.get("use_multimer", "false"))
    given["initial_guess"] = _check_bool_str("initial_guess", given.get("initial_guess", "false"))
    for name in ("target_chain", "binder_chain", "hotspots", "rm_aa"):
        val = given.get(name, "")
        if not isinstance(val, str) or val.startswith("-"):
            raise ValueError(f"{name} must be a string not starting with '-'")
        given[name] = val.strip()
    bounds = (
        ("binder_len", 8, 400),
        ("soft_iters", 0, 500),
        ("temp_iters", 0, 500),
        ("hard_iters", 0, 200),
        ("num_recycles", 0, 6),
        ("num_models", 1, 5),
        ("seed", 0, 1000000),
    )
    for name, lo, hi in bounds:
        val = given.get(name)
        if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
            raise ValueError(f"{name} must be an integer in [{lo}, {hi}]")
    if given["mode"] == "design_3stage" and (given["soft_iters"] + given["temp_iters"] + given["hard_iters"]) <= 0:
        raise ValueError("design_3stage requires soft_iters + temp_iters + hard_iters > 0")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (1, 2):
        raise ValueError("Supply [input] (PDB/mmCIF or spec) or [input, target_spec]")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) == 1:
        return {"input": refs[0], "target_spec": refs[0]}, clean
    if len(refs) == 2:
        return {"input": refs[0], "target_spec": refs[1]}, clean
    raise ValueError("Supply 1 or 2 inputs")


def project(content):
    if not isinstance(content, dict) or content.get("schema") != "gx.colabdesign_af2/1":
        return content
    return {
        "schema": content["schema"],
        "protocol": content.get("protocol"),
        "mode": content.get("mode"),
        "settings": content.get("settings"),
        "designed_sequences": content.get("designed_sequences"),
        "best": content.get("best"),
        "denominators": content.get("denominators"),
        "elapsed_seconds": content.get("elapsed_seconds"),
        "read_full_record_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/colabdesign-af2-design.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind, project=project)
