"""Bind a natural enzyme ranking and the target measurement conditions."""
from .contract import METHOD, parse_candidates, parse_conditions

ROLES = ("candidates", "conditions")


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2 or inputs[0] == inputs[1] or parameters:
        raise ValueError("Supply the candidate report followed by the conditions JSON, with no parameters.")
    for ref, parse in zip(inputs, (parse_candidates, parse_conditions)):
        if ref not in producers:
            parse(ctx.read_json(ref))


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    return {"candidates": refs[0], "conditions": refs[1]}, {}


def register(ctx):
    ctx.capabilities.add_manifest("methods/thermal.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind)
