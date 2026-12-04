"""Register whitelist-free multi-mutation enzyme scoring and epistasis review capabilities."""
from __future__ import annotations

METHODS = {
    "enzyme-catapro@1": "methods/enzyme-catapro.json",
    "enzyme-catpred@1": "methods/enzyme-catpred.json",
    "enzyme-dltkcat@1": "methods/enzyme-dltkcat.json",
    "enzyme-sa-mpnn@1": "methods/enzyme-sa-mpnn.json",
    "enzyme-thermompnn@1": "methods/enzyme-thermompnn.json",
    "enzyme-mpnn-epistasis@1": "methods/enzyme-mpnn-epistasis.json",
    "enzyme-epistasis-review@1": "methods/enzyme-epistasis-review.json",
}

ROLE_MAP = {
    "enzyme-catapro@1": ("panel", "assay"),
    "enzyme-catpred@1": ("panel", "assay"),
    "enzyme-dltkcat@1": ("panel", "assay"),
    "enzyme-sa-mpnn@1": ("panel", "structure"),
    "enzyme-thermompnn@1": ("panel", "structure"),
    "enzyme-mpnn-epistasis@1": ("panel", "structure"),
    "enzyme-epistasis-review@1": (
        "panel",
        "activity_a",
        "activity_b",
        "temperature_model",
        "coupled_stability",
        "measurements",
        "single_site_a",
        "single_site_b",
    ),
}

REVIEW_REQUIRED = ("panel", "activity_a", "activity_b", "temperature_model", "coupled_stability", "measurements")


def roles(capability):
    if capability not in ROLE_MAP:
        raise ValueError(f"Unknown capability {capability!r}")
    return ROLE_MAP[capability]


def validate(ctx, capability, inputs, parameters, *, producers):
    if capability not in ROLE_MAP:
        raise ValueError(f"Unknown capability {capability!r}")
    expected = ROLE_MAP[capability]
    if capability == "enzyme-epistasis-review@1":
        if parameters:
            raise ValueError("enzyme-epistasis-review@1 expects empty parameters.")
        if not (len(REVIEW_REQUIRED) <= len(inputs) <= len(expected)):
            raise ValueError(
                f"Supply 6 to 8 inputs in order {expected} (last two single_site_a, single_site_b are optional)."
            )
        if len(set(inputs)) != len(inputs):
            raise ValueError("Supply distinct input artifacts to enzyme-epistasis-review@1.")
        return

    if capability == "enzyme-mpnn-epistasis@1":
        if len(inputs) != len(expected) or len(set(inputs)) != len(inputs):
            raise ValueError(f"Supply distinct inputs in order {expected}.")
        allowed_p = {"model_type", "num_orders", "seed"}
        if set(parameters) - allowed_p:
            raise ValueError(f"Unexpected parameters for {capability}: {sorted(set(parameters) - allowed_p)}")
        return

    if len(inputs) != len(expected) or len(set(inputs)) != len(inputs) or parameters:
        raise ValueError(f"Supply distinct inputs in order {expected} with empty parameters.")


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    expected = ROLE_MAP[capability]
    if capability == "enzyme-epistasis-review@1":
        m_ref = refs[5]
        bound = dict(zip(expected, refs))
        for opt in ("single_site_a", "single_site_b"):
            if opt not in bound:
                bound[opt] = m_ref
        return bound, {}
    if capability == "enzyme-mpnn-epistasis@1":
        return dict(zip(expected, refs)), dict(parameters)
    return dict(zip(expected, refs)), {}


def register(ctx):
    for method, manifest_path in METHODS.items():
        ctx.capabilities.add_manifest(manifest_path)
        ctx.goal_methods.register(method, validate=validate, bind=bind)
