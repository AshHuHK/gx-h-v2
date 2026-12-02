"""Goal method bindings for read-only GitHub and Zenodo source snapshots."""
from .methods import open_repos

GITHUB = "github-source-readonly@1"
ZENODO = "zenodo-source-readonly@1"


def _csv_paths(value):
    if value is None:
        return "README.md,"
    if isinstance(value, (list, tuple)):
        items = [open_repos.validate_rel_path(str(x)) for x in value]
    elif isinstance(value, str):
        items = [open_repos.validate_rel_path(x) for x in value.split(",")]
    else:
        raise ValueError("paths must be a list of strings or a comma-separated string")
    dedup = list(dict.fromkeys(items))
    if len(dedup) > 16:
        raise ValueError("At most 16 repository paths per call")
    return ",".join(dedup)


def _csv_ints(value, field_name):
    if value is None or value == "":
        return ""
    if isinstance(value, (list, tuple)):
        raw_items = value
    elif isinstance(value, int) and not isinstance(value, bool):
        raw_items = [value]
    elif isinstance(value, str):
        raw_items = [x.strip() for x in value.split(",") if x.strip()]
    else:
        raise ValueError(f"{field_name} must be a list of positive integers or comma-separated string")
    nums = []
    for item in raw_items:
        if isinstance(item, bool):
            raise ValueError(f"{field_name} entries must be positive integers")
        n = int(item)
        if n <= 0:
            raise ValueError(f"{field_name} entries must be positive integers")
        nums.append(str(n))
    dedup = list(dict.fromkeys(nums))
    if len(dedup) > 10:
        raise ValueError(f"At most 10 {field_name} per call")
    return ",".join(dedup)


def _normalize_github(parameters):
    given = dict(parameters or {})
    unknown = sorted(set(given) - {"repo", "ref", "paths", "issues", "prs", "include_comments"})
    if unknown:
        raise ValueError(f"{GITHUB} takes no parameter(s) {unknown}")
    repo = open_repos.validate_repo(given.get("repo", ""))
    ref = open_repos.validate_ref(str(given.get("ref", "") or ""))
    paths = _csv_paths(given.get("paths"))
    issues = _csv_ints(given.get("issues"), "issues")
    prs = _csv_ints(given.get("prs"), "prs")
    inc = given.get("include_comments", "true")
    if isinstance(inc, bool):
        inc_str = "true" if inc else "false"
    elif isinstance(inc, str) and inc.strip().lower() in ("true", "false", "1", "0"):
        inc_str = "true" if inc.strip().lower() in ("true", "1") else "false"
    else:
        raise ValueError("include_comments must be a boolean or 'true'/'false'")
    return {
        "repo": repo,
        "ref": ref,
        "paths": paths,
        "issues": issues,
        "prs": prs,
        "include_comments": inc_str,
    }


def _normalize_zenodo(parameters):
    given = dict(parameters or {})
    unknown = sorted(set(given) - {"record_id", "query", "size"})
    if unknown:
        raise ValueError(f"{ZENODO} takes no parameter(s) {unknown}")
    rid = str(given.get("record_id", "") or "").strip()
    query = str(given.get("query", "") or "").strip()
    if bool(rid) == bool(query):
        raise ValueError("Provide exactly one of record_id or query")
    if rid and not open_repos.RECORD_ID_RE.fullmatch(rid):
        raise ValueError("record_id must be a numeric Zenodo record identifier")
    if query and len(query) > 300:
        raise ValueError("query must be at most 300 characters")
    size = given.get("size", 5)
    if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= 10:
        raise ValueError("size must be an integer between 1 and 10")
    return {"record_id": rid, "query": query, "size": size}


def validate(ctx, capability, inputs, parameters, *, producers):
    if inputs:
        raise ValueError(f"{capability} takes inputs=[] and parameters only")
    if capability == GITHUB:
        _normalize_github(parameters)
    elif capability == ZENODO:
        _normalize_zenodo(parameters)
    else:
        raise ValueError(f"Unknown capability {capability}")


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    if capability == GITHUB:
        return {}, _normalize_github(parameters)
    return {}, _normalize_zenodo(parameters)


def register(ctx):
    ctx.capabilities.add_manifest("methods/github-source-readonly.json")
    ctx.capabilities.add_manifest("methods/zenodo-source-readonly.json")
    ctx.goal_methods.register(GITHUB, validate=validate, bind=bind)
    ctx.goal_methods.register(ZENODO, validate=validate, bind=bind)
