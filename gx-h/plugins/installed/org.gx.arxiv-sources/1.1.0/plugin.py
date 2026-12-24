"""Goal method bindings for upgraded arXiv Atom search & versioned PDF acquisition (v2)."""
from __future__ import annotations

from .methods import arxiv_v2 as ax

SEARCH = "arxiv-search@2"
FETCH = "arxiv-fetch@2"


def _normalize_search_params(parameters):
    given = dict(parameters or {})
    allowed = {"query", "action", "categories", "date_from", "date_to", "sort_by", "sort_order", "start", "max_results"}
    unknown = sorted(set(given) - allowed)
    if unknown:
        raise ValueError(f"{SEARCH} does not accept parameter(s): {unknown}")
    action = str(given.get("action", "first")).strip()
    if action not in ("first", "next", "replay"):
        raise ValueError("action must be 'first', 'next', or 'replay'")
    query = str(given.get("query", "") or "").strip()
    if action == "first":
        query = ax.query_text(query)
    sort_by = str(given.get("sort_by", "relevance")).strip()
    if sort_by not in ("relevance", "submittedDate", "lastUpdatedDate"):
        raise ValueError("sort_by must be 'relevance', 'submittedDate', or 'lastUpdatedDate'")
    sort_order = str(given.get("sort_order", "descending")).strip()
    if sort_order not in ("descending", "ascending"):
        raise ValueError("sort_order must be 'descending' or 'ascending'")
    start = given.get("start", 0)
    if isinstance(start, bool) or not isinstance(start, int) or not (0 <= start <= 1000):
        raise ValueError("start must be an integer between 0 and 1000")
    max_results = given.get("max_results", 10)
    if isinstance(max_results, bool) or not isinstance(max_results, int) or not (1 <= max_results <= 25):
        raise ValueError("max_results must be an integer between 1 and 25")
    return {
        "query": query,
        "action": action,
        "categories": str(given.get("categories", "") or "").strip(),
        "date_from": str(given.get("date_from", "") or "").strip(),
        "date_to": str(given.get("date_to", "") or "").strip(),
        "sort_by": sort_by,
        "sort_order": sort_order,
        "start": start,
        "max_results": max_results,
    }


def validate(ctx, capability, inputs, parameters, *, producers):
    if capability == SEARCH:
        norm = _normalize_search_params(parameters)
        if norm["action"] == "first":
            if inputs:
                raise ValueError(f"{SEARCH} with action='first' takes inputs=[]")
        else:
            if len(inputs) != 1:
                raise ValueError(f"{SEARCH} with action={norm['action']!r} requires one search-snapshot.json input")
            ref = inputs[0]
            if ref in producers:
                if producers[ref] != SEARCH:
                    raise ValueError(f"Snapshot must come from {SEARCH}")
            else:
                ctx.job_output(ref, SEARCH, "search-snapshot.json")
        return
    if capability == FETCH:
        if len(inputs) > 1:
            raise ValueError(f"{FETCH} accepts at most one candidates.json input (or inputs=[] with versioned arxiv_id)")
        if set(parameters or {}) != {"arxiv_id"} or not isinstance(parameters.get("arxiv_id"), str):
            raise ValueError(f"{FETCH} requires parameter arxiv_id including its vN revision")
        cleaned = parameters["arxiv_id"].strip().removeprefix("arXiv:").removeprefix("arxiv:").removesuffix(".pdf")
        if not ax.VERSIONED.fullmatch(cleaned):
            raise ValueError("Select a versioned arXiv accession including vN (e.g. 2401.12345v2)")
        if len(inputs) == 1:
            ref = inputs[0]
            if ref in producers:
                if producers[ref] != SEARCH:
                    raise ValueError(f"Candidates must come from {SEARCH}")
            else:
                ctx.job_output(ref, SEARCH, "candidates.json")
        return
    raise ValueError(f"Unknown arXiv v2 capability: {capability}")


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    if capability == SEARCH:
        norm = _normalize_search_params(parameters)
        return ({"snapshot": refs[0]} if refs else {}), norm
    return ({"candidates": refs[0]} if refs else {}), {"arxiv_id": parameters["arxiv_id"].strip()}


def register(ctx):
    for capability, name in ((SEARCH, "search"), (FETCH, "fetch")):
        ctx.capabilities.add_manifest(f"methods/{name}.json")
        ctx.goal_methods.register(capability, validate=validate, bind=bind)
