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
        for row_index, row in enumerate(panel.get("variants") or ()):
            if not isinstance(row, dict):
                errors.append(f"panel.variants[{row_index}] must be a JSON object")
                continue
            for change_index, change in enumerate(row.get("mutations") or ()):
                try:
                    # The signed panel reader uses int(m["pos"]) for every input position.
                    int(change["pos"])
                except (KeyError, TypeError, ValueError, OverflowError):
                    errors.append(f"panel.variants[{row_index}].mutations[{change_index}].pos "
                                  "must be present and readable as an integer")
    duration = assay.get("duration_minutes") if isinstance(assay, dict) else None
    if type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0:
        errors.append("assay.duration_minutes must be a finite positive number")
    if errors:
        raise ValueError(". ".join(errors))
    return {"panel": refs[0], "assay": refs[1]}, {}


def register(ctx):
    for method in METHODS:
        ctx.capabilities.add_manifest("methods/" + method + ".json")
        ctx.goal_methods.register(method + "@4", validate=validate, bind=bind)
