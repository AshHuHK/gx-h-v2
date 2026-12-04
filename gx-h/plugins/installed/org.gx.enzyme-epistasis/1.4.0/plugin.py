"""Resolve only the original identities already recorded in the assigned panel."""
METHODS = ("enzyme-sa-mpnn", "enzyme-thermompnn")


def validate(ctx, capability, inputs, parameters, *, producers):
    if parameters or len(inputs) not in (1, 2) or len(set(inputs)) != len(inputs):
        raise ValueError("Supply a panel and optionally its original structure, with empty parameters.")


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    panel = ctx.read_json(refs[0])
    if not isinstance(panel, dict):
        raise ValueError("The assigned panel must be a JSON object.")
    accepted = (panel.get("structure_sha256"), panel.get("normalized_backbone_sha256"))
    if len(refs) == 2 and ctx.describe(refs[1])["sha256"] in accepted:
        return {"panel": refs[0], "structure": refs[1]}, {}
    options = ctx.matching_materials(accepted)
    if len(refs) == 1 and len(options) == 1:
        return {"panel": refs[0], "structure": options[0]}, {}
    ctx.binding_error("structure", "Use the panel's original structure or normalized backbone.", options)


def register(ctx):
    for method in METHODS:
        ctx.capabilities.add_manifest("methods/" + method + ".json")
        ctx.goal_methods.register(method + "@3", validate=validate, bind=bind)
