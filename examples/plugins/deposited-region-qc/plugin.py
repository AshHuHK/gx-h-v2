"""Submit a region selection against a single archived mmCIF original."""
import json

METHOD = "deposited-region-qc@1"


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 1 or set(parameters) != {"selection"}:
        raise ValueError("Supply one structure and a selection with entry, label chain, region and optional reference_atoms")
    value = parameters["selection"]
    if not isinstance(value, (str, dict)) or not isinstance(json.loads(value) if isinstance(value, str) else value, dict):
        raise ValueError("selection must contain a JSON object")


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    value = parameters["selection"]
    selection = json.loads(value) if isinstance(value, str) else value
    return {"structure": refs[0]}, {"selection": json.dumps(selection, separators=(",", ":"), sort_keys=True)}


def register(ctx):
    ctx.capabilities.add_manifest("method.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind)
