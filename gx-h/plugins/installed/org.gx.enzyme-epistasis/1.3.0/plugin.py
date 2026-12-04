"""Check the two shared fields before the three existing kinetics workers start."""
import math


METHODS = ("enzyme-catapro", "enzyme-catpred", "enzyme-dltkcat")


def validate(ctx, capability, inputs, parameters, *, producers):
    if parameters or len(inputs) != 2 or len(set(inputs)) != 2:
        raise ValueError("Supply distinct panel and assay inputs, in that order, with empty parameters.")


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    panel = ctx.read_json(refs[0])
    assay = ctx.read_json(refs[1])
    errors = []
    if not isinstance(panel, dict):
        errors.append("panel must be a JSON object")
    else:
        for row in panel.get("variants") or ():
            if not isinstance(row, dict):
                errors.append("panel variants must be JSON objects")
                break
            if any(not isinstance(change, dict) or "pos" not in change for change in row.get("mutations") or ()):
                errors.append("panel.variants[].mutations[].pos is missing")
                break
    duration = assay.get("duration_minutes") if isinstance(assay, dict) else None
    if type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0:
        errors.append("assay.duration_minutes must be a finite positive number")
    if errors:
        raise ValueError(". ".join(errors))
    return {"panel": refs[0], "assay": refs[1]}, {}


def register(ctx):
    for method in METHODS:
        ctx.capabilities.add_manifest("methods/" + method + ".json")
        ctx.goal_methods.register(method + "@3", validate=validate, bind=bind)
