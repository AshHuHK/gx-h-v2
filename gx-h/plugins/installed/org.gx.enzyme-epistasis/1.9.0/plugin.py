"""Bind full sequences, substrate chemistry and model-specific environmental inputs."""
from . import kinetic_inputs


METHODS = ("enzyme-catapro", "enzyme-catpred", "enzyme-dltkcat")


def validate(ctx, capability, inputs, parameters, *, producers):
    roles = ("panel", "substrate", "temperature") if capability == "enzyme-dltkcat@5" else ("panel", "substrate")
    if parameters or len(inputs) != len(roles) or len(set(inputs)) != len(roles):
        raise ValueError(f"Supply distinct {roles} inputs in this order with empty parameters.")
    return roles


def bind(ctx, capability, refs, parameters):
    roles = validate(ctx, capability, refs, parameters, producers={})
    panel = ctx.read_json(refs[0])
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
    if errors:
        raise ValueError(". ".join(errors))
    kinetic_inputs.substrate(ctx.read_json(refs[1]), panel.get("parent_id"))
    if "temperature" in roles:
        kinetic_inputs.temperature(ctx.read_json(refs[2]))
    return dict(zip(roles, refs)), {}


def register(ctx):
    for method in METHODS:
        ctx.capabilities.add_manifest("methods/" + method + ".json")
        ctx.goal_methods.register(method + "@5", validate=validate, bind=bind)
