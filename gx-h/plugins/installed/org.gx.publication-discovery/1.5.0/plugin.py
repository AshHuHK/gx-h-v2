"""Goal bindings for unified public scholarly discovery & acquisition (v5: Nature Portfolio, bioRxiv/medRxiv, arXiv, Europe PMC, Crossref)."""
from __future__ import annotations

from .methods import unified_scholarly as us

QUERY = "literature-query@6"
PAGE = "literature-page@6"
ORIGINAL = "literature-original@6"
PAGE_METHODS = (QUERY, PAGE)


def _normalize_query_params(parameters):
    given = dict(parameters or {})
    allowed = {"query", "providers", "page_size", "categories", "date_from", "date_to", "sort_by", "sort_order"}
    unknown = sorted(set(given) - allowed)
    if unknown:
        raise ValueError(f"{QUERY} does not accept parameter(s): {unknown}")
    query = us.validate_query_text(given.get("query"))
    providers = ",".join(us.normalize_providers(given.get("providers")))
    page_size = given.get("page_size", us.DEFAULT_PAGE_SIZE)
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not (1 <= page_size <= us.MAX_PAGE_SIZE):
        raise ValueError(f"page_size must be an integer between 1 and {us.MAX_PAGE_SIZE}")
    sort_by = str(given.get("sort_by", "relevance")).strip()
    if sort_by not in ("relevance", "date"):
        raise ValueError("sort_by must be 'relevance' or 'date'")
    sort_order = str(given.get("sort_order", "descending")).strip()
    if sort_order not in ("descending", "ascending"):
        raise ValueError("sort_order must be 'descending' or 'ascending'")
    out = {
        "query": query,
        "providers": providers,
        "page_size": page_size,
        "categories": str(given.get("categories", "") or "").strip(),
        "date_from": str(given.get("date_from", "") or "").strip(),
        "date_to": str(given.get("date_to", "") or "").strip(),
        "sort_by": sort_by,
        "sort_order": sort_order,
    }
    return out


def _normalize_original_params(parameters):
    given = dict(parameters or {})
    unknown = sorted(set(given) - {"record_key", "identifier"})
    if unknown:
        raise ValueError(f"{ORIGINAL} does not accept parameter(s): {unknown}")
    record_key = str(given.get("record_key", "") or "").strip()
    identifier = str(given.get("identifier", "") or "").strip()
    if record_key and identifier:
        raise ValueError(
            f"{ORIGINAL} requires mutually exclusive modes: pass either record_key (with candidates.json) "
            "or identifier, never both"
        )
    if not record_key and not identifier:
        raise ValueError(f"{ORIGINAL} requires either record_key (from candidates.json) or a standalone identifier (PMCID/DOI/PMID/arXiv ID)")
    return {"record_key": record_key, "identifier": identifier}


CANDIDATE_SET_OBJECT_TYPE = "literature.candidate_set/2"


def _require_v5_output(ctx, ref, producers, name):
    if ref in producers:
        if producers[ref] not in PAGE_METHODS:
            raise ValueError(f"Bind {name} from {QUERY} or {PAGE}")
        return
    for method in PAGE_METHODS:
        try:
            ctx.job_output(ref, method, name)
            return
        except Exception as error:
            if getattr(error, "code", None) != "SCHEMA_INVALID":
                raise
    raise ValueError(f"Use the verified {name} from a successful {QUERY}/{PAGE} Job in this Run")


def _require_portable_candidates(ctx, ref, producers):
    """Accept any verified literature.candidate_set/2 output (same-run Job or sealed successor transfer)."""
    if ref in producers:
        if not ctx.producer_declares_output_type(producers[ref], CANDIDATE_SET_OBJECT_TYPE):
            raise ValueError(
                f"Bind candidates.json from a method declaring output object_type {CANDIDATE_SET_OBJECT_TYPE}"
            )
        return
    ctx.verified_object(ref, CANDIDATE_SET_OBJECT_TYPE)


def validate(ctx, method, inputs, parameters, *, producers):
    if method == QUERY:
        if inputs:
            raise ValueError(f"Start a fresh search with {QUERY} using inputs=[]")
        _normalize_query_params(parameters)
        return
    if method == PAGE:
        if len(inputs) != 1:
            raise ValueError(f"{PAGE} requires exactly one search-snapshot.json input")
        if set(parameters or {}) != {"action"} or parameters.get("action") not in ("next", "replay"):
            raise ValueError(f"{PAGE} requires parameter action in ['next', 'replay']")
        _require_v5_output(ctx, inputs[0], producers, "search-snapshot.json")
        return
    if method == ORIGINAL:
        if len(inputs) > 1:
            raise ValueError(f"{ORIGINAL} accepts at most one candidates.json input (or inputs=[] with identifier)")
        norm = _normalize_original_params(parameters)
        if len(inputs) == 1:
            ref = inputs[0]
            _require_portable_candidates(ctx, ref, producers)
            if ref not in producers:
                doc = ctx.read_json(ref)
                us.resolve_original_target(
                    candidates_doc=doc,
                    record_key=norm["record_key"] or None,
                    identifier=norm["identifier"] or None,
                )
        else:
            if norm["record_key"]:
                raise ValueError(
                    f"{ORIGINAL} with inputs=[] forbids record_key; pass standalone identifier or bind candidates.json"
                )
            us.resolve_original_target(
                candidates_doc=None,
                record_key=None,
                identifier=norm["identifier"] or None,
            )
        return
    raise ValueError(f"Unknown publication-discovery v5 method: {method}")


def bind(ctx, method, refs, parameters):
    validate(ctx, method, refs, parameters, producers={})
    if method == QUERY:
        return {}, _normalize_query_params(parameters)
    if method == PAGE:
        return {"snapshot": refs[0]}, {"action": parameters["action"]}
    norm = _normalize_original_params(parameters)
    return ({"candidates": refs[0]} if refs else {}), norm


def register(ctx):
    for ref in (QUERY, PAGE, ORIGINAL):
        ctx.capabilities.add_manifest("methods/" + ref.split("@")[0] + ".json")
        ctx.goal_methods.register(ref, validate=validate, bind=bind)
