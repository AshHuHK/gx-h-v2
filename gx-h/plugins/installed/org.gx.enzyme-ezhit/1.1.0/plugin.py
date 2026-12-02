"""Expose EzHit reaction compatibility scores as an ordinary Goal method."""

from .query import METHOD, validate_query


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 1 or parameters:
        raise ValueError("Provide one EzHit query JSON attachment and empty parameters")
    if inputs[0] not in producers:
        validate_query(ctx.read_json(inputs[0]))


def bind(ctx, capability, inputs, parameters):
    validate(ctx, capability, inputs, parameters, producers={})
    return {"query": inputs[0]}, {}


def register(ctx):
    ctx.capabilities.add_manifest("methods/ezhit.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind)
