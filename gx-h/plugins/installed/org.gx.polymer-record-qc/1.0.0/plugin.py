"""Bind the depositional record inventory to one selected original."""
METHOD = "deposited-polymer-record-qc@1"


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 1 or parameters:
        raise ValueError("Supply one deposited mmCIF structure and no parameters")


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    return {"structure": refs[0]}, {}


def register(ctx):
    ctx.capabilities.add_manifest("methods/polymer-records.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind)
