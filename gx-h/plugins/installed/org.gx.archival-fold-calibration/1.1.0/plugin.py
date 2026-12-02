"""Goal bridge for station-pinned Top7 AlphaFold 3 calibration inference."""

METHOD = "archived-fold-calibration@2"


def validate(ctx, capability, inputs, parameters, *, producers):
    if capability != METHOD or len(inputs) != 1 or parameters:
        raise ValueError("Ordered inputs required: specimen. No parameters.")


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    return {"specimen": refs[0]}, {}


def register(ctx):
    ctx.capabilities.add_manifest("methods/archived-fold-calibration.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind)
