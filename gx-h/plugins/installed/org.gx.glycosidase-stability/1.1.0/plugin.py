"""Bind the shared structure and panel, keeping experimental measurements out of inference."""
from .panel import parse_panel

METHODS = {
    "sa-mpnn-stability@2": "methods/sa_mpnn.json",
    "thermompnn-stability@2": "methods/thermompnn.json",
    "glycosidase-stability-compare@2": "methods/compare.json",
}
COMPARE = "glycosidase-stability-compare@2"


def roles(capability):
    return ("scores_a", "scores_b", "measurements") if capability == COMPARE else ("panel", "structure")


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != len(roles(capability)) or len(set(inputs)) != len(inputs) or parameters:
        raise ValueError(f"Supply distinct inputs in order {roles(capability)} with empty parameters.")
    if capability != COMPARE:
        if inputs[0] not in producers:
            parse_panel(ctx.read_json(inputs[0]))
        return
    methods = []
    for role, ref in zip(roles(capability), inputs):
        if ref in producers:
            continue
        content = ctx.read_json(ref)
        if role == "measurements":
            if content.get("schema") != "gx.glycosidase_stability_measurements/1":
                raise ValueError("Supply the paired measurements as the third input.")
        elif content.get("schema") == "gx.glycosidase_stability_scores/1":
            methods.append(content.get("method"))
        else:
            raise ValueError("Supply the two native score reports as the first two inputs.")
    if len(set(methods)) != len(methods) or any(method not in METHODS or method == COMPARE for method in methods):
        raise ValueError("Expected one report from each distinct stability model.")


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    return dict(zip(roles(capability), refs)), {}


def register(ctx):
    for method, manifest in METHODS.items():
        ctx.capabilities.add_manifest(manifest)
        ctx.goal_methods.register(method, validate=validate, bind=bind)
