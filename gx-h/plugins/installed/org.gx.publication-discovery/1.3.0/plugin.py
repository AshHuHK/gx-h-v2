"""Goal bindings for question-first publication discovery (v4, typed candidate_set/search_snapshot + declarative parameter_specs)."""
import re

QUERY = "literature-query@4"
PAGE = "literature-page@4"
ORIGINAL = "literature-original@4"
PAGE_METHODS = (
    QUERY, PAGE,
    "literature-query@3", "literature-page@3",
    "literature-query@2", "literature-page@2", "scholarly-page-search@2",
    "literature-query@1", "literature-page@1", "scholarly-page-search@1",
)


def require_output(ctx, ref, producers, name):
    if ref in producers:
        if producers[ref] not in PAGE_METHODS:
            raise ValueError(f"Bind {name} from a publication-search Job")
        return
    # A page can come from the first search, a continuation, or a compatible legacy reader.
    for method in PAGE_METHODS:
        try:
            ctx.job_output(ref, method, name)
            return
        except Exception as error:
            if getattr(error, "code", None) != "SCHEMA_INVALID":
                raise
    raise ValueError(f"Use the verified {name} from a successful publication-search Job in this Run")


def validate(ctx, method, inputs, parameters, *, producers):
    if method == QUERY:
        query = parameters["query"]
        if inputs or not query.strip() or len(query) > 600:
            raise ValueError("Start a fresh search with inputs=[] and one nonempty query (at most 600 characters)")
        return
    if len(inputs) != 1:
        raise ValueError("Supply exactly one named output of the earlier search Job")
    ref, = inputs
    if method == PAGE:
        require_output(ctx, ref, producers, "search-snapshot.json")
    elif method == ORIGINAL:
        pmcid = parameters["pmcid"]
        if not re.fullmatch(r"PMC[1-9][0-9]{0,11}", pmcid, re.I):
            raise ValueError("Choose one open PMCID listed in candidates.json")
        require_output(ctx, ref, producers, "candidates.json")
        if ref not in producers and not any(pmcid.upper() in row["fetchable_pmcids"] for row in ctx.read_json(ref)["candidates"]):
            raise ValueError("The selected PMCID is not listed as open JATS on this page")
    else:
        raise ValueError("Unknown publication-discovery method")


def bind(ctx, method, refs, parameters):
    validate(ctx, method, refs, parameters, producers={})
    if method == QUERY:
        return {}, parameters
    return {"snapshot" if method == PAGE else "candidates": refs[0]}, parameters


def register(ctx):
    for ref in (QUERY, PAGE, ORIGINAL):
        ctx.capabilities.add_manifest("methods/" + ref.split("@")[0] + ".json")
        ctx.goal_methods.register(ref, validate=validate, bind=bind)
