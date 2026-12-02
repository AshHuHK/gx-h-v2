"""Bind public-20261202 ranked proteins and neutral trehalase parent selection to GX Goals."""
METHODS = {
    "glycosidase-yeast-shortlist@2": ("shortlist", ("ranking", "search")),
    "trehalase-parent-prepare@2": ("parent", ("shortlist", "rerank", "thermal", "conditions")),
}
SCHEMAS = {
    "search": "gx.enzyme_horizyn/1",
    "shortlist": "gx.glycosidase_yeast_shortlist/1",
    "rerank": "gx.enzyme_ezhit/1",
    "thermal": "gx.enzyme_thermal_evidence/1",
}


def validate(ctx, capability, inputs, parameters, *, producers):
    _, roles = METHODS[capability]
    if parameters or len(inputs) != len(roles) or len(set(inputs)) != len(inputs):
        raise ValueError(f"Supply distinct attachments in order {roles} and empty parameters.")
    for role, ref in zip(roles, inputs):
        if role in SCHEMAS and ref not in producers:
            data = ctx.read_json(ref)
            if not isinstance(data, dict) or data.get("schema") != SCHEMAS[role]:
                raise ValueError(f"Expected {SCHEMAS[role]} in {role}.")


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    return dict(zip(METHODS[capability][1], refs)), {}


def register(ctx):
    for method, (manifest, _) in METHODS.items():
        ctx.capabilities.add_manifest(f"methods/{manifest}.json")
        ctx.goal_methods.register(method, validate=validate, bind=bind)
