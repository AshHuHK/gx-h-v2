"""Expose both validated CPU scoring modes as ordinary research Goal methods."""
from .query import normalize

METHODS = {
    "horizyn1-screen@1": ("selected", "s288c"),
    "horizyn1-author-search@1": ("author", "horizyn_author"),
}


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 1 or parameters:
        raise ValueError("Supply one JSON query material and empty parameters.")
    if inputs[0] not in producers:
        normalize(ctx.read_json(inputs[0]), METHODS[capability][1])


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    return {"query": refs[0]}, {}


def project(content):
    if not isinstance(content, dict) or "n_scored" not in content:
        return content
    return {key: content[key] for key in ("source_pool", "query_rhea_id", "n_pool",
                                          "n_scored", "top_k", "best_score") if key in content} | {
        "ranking_preview": content.get("ranking", [])[:6],
        "read_full_result_with": "gx_read_artifact",
    }


def register(ctx):
    for capability, (name, _) in METHODS.items():
        ctx.capabilities.add_manifest(f"methods/{name}.json")
        ctx.goal_methods.register(capability, validate=validate, bind=bind, project=project)
