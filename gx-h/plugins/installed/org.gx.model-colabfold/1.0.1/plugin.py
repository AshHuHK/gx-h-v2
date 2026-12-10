"""Offline ColabFold MMseqs2 search."""

SEARCH = "colabfold-mmseqs-search@2"

SEARCH_PARAMS = frozenset({"search_mode", "use_env", "use_templates", "db_load_mode", "threads", "chain_id"})


def _check_bool_str(name, val):
    if isinstance(val, bool) or not isinstance(val, str) or val.strip().lower() not in ("true", "false"):
        raise ValueError(f"{name} must be the string 'true' or 'false'")
    return val.strip().lower()


def _search_params(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - SEARCH_PARAMS)
    if unknown:
        raise ValueError(f"{SEARCH} takes no parameter(s) {unknown}")
    sm = given.get("search_mode", "fast_uniref30")
    if sm not in ("fast_uniref30", "full_colabfold"):
        raise ValueError("search_mode must be 'fast_uniref30' or 'full_colabfold'")
    given["search_mode"] = sm
    given["use_env"] = _check_bool_str("use_env", given.get("use_env", "false"))
    given["use_templates"] = _check_bool_str("use_templates", given.get("use_templates", "true"))
    dlm = given.get("db_load_mode", 2)
    if isinstance(dlm, bool) or not isinstance(dlm, int) or dlm not in (0, 2):
        raise ValueError("db_load_mode must be 0 or 2")
    threads = given.get("threads", 8)
    if isinstance(threads, bool) or not isinstance(threads, int) or not (1 <= threads <= 64):
        raise ValueError("threads must be an integer in [1, 64]")
    cid = given.get("chain_id", "")
    if not isinstance(cid, str) or cid.startswith("-"):
        raise ValueError("chain_id must be a string not starting with '-'")
    given["chain_id"] = cid.strip()
    return given


def validate_search(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (1, 2):
        raise ValueError("Supply [input] or [input, target_spec]")
    _search_params(parameters)


def bind_search(ctx, capability, refs, parameters):
    clean = _search_params(parameters)
    if len(refs) == 1:
        return {"input": refs[0], "target_spec": refs[0]}, clean
    if len(refs) == 2:
        return {"input": refs[0], "target_spec": refs[1]}, clean
    raise ValueError("Supply 1 or 2 inputs")


def project_search(content):
    if not isinstance(content, dict) or content.get("schema") != "gx.colabfold_search/1":
        return content
    return {
        "schema": content["schema"],
        "query_name": content.get("query_name"),
        "query_sequence_length": content.get("query_sequence_length"),
        "is_multimer": content.get("is_multimer"),
        "settings": content.get("settings"),
        "msa": content.get("msa"),
        "templates": content.get("templates"),
        "denominators": content.get("denominators"),
        "elapsed_seconds": content.get("elapsed_seconds"),
        "read_full_record_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def register(ctx):
    ctx.capabilities.add_manifest("methods/colabfold-mmseqs-search.json")
    ctx.goal_methods.register(SEARCH, validate=validate_search, bind=bind_search, project=project_search)
