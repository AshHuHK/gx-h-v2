"""Goal method binding for read-only social workflow clue search with fail-closed fallback."""

METHOD = "social-workflow-search@1"
ALLOWED_SOURCES = frozenset({"wechat", "xhs"})


def _normalize_params(parameters):
    given = dict(parameters or {})
    unknown = sorted(set(given) - {"query", "sources", "xhs_port"})
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")
    query = given.get("query")
    if not isinstance(query, str) or not query.strip() or len(query.strip()) > 300:
        raise ValueError("Provide query as a non-empty string up to 300 characters")
    raw_sources = given.get("sources", "wechat,xhs")
    if isinstance(raw_sources, (list, tuple)):
        items = [str(x).strip().lower() for x in raw_sources if str(x).strip()]
    elif isinstance(raw_sources, str):
        items = [x.strip().lower() for x in raw_sources.split(",") if x.strip()]
    else:
        raise ValueError("sources must be a comma-separated string or list containing wechat/xhs")
    if not items or set(items) - ALLOWED_SOURCES:
        raise ValueError("sources must select one or both of: wechat, xhs")
    xhs_port = given.get("xhs_port", 1954)
    if isinstance(xhs_port, bool) or not isinstance(xhs_port, int) or xhs_port != 1954:
        raise ValueError("xhs_port must be 1954 (loopback-only local read-only broker)")
    return {
        "query": query.strip(),
        "sources": ",".join(dict.fromkeys(items)),
        "xhs_port": xhs_port,
    }


def validate(ctx, capability, inputs, parameters, *, producers):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability}")
    if inputs:
        raise ValueError(f"{METHOD} takes inputs=[] and query parameters only")
    _normalize_params(parameters)


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    return {}, _normalize_params(parameters)


def register(ctx):
    ctx.capabilities.add_manifest("methods/social-workflow-search.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind)
