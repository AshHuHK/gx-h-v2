"""Register single-capability upgraded enzyme-epistasis-review@6 (preserving @1 models untouched)."""
from __future__ import annotations

METHODS = {
    "enzyme-epistasis-review@6": "methods/enzyme-epistasis-review.json",
}

ROLE_MAP = {
    "enzyme-epistasis-review@6": (
        "panel",
        "activity_a",
        "activity_b",
        "temperature_model",
        "coupled_stability",
        "measurements",
        "assay",
        "single_site_a",
        "single_site_b",
    ),
}

REVIEW_REQUIRED = ("panel", "activity_a", "activity_b", "temperature_model", "coupled_stability", "measurements", "assay")


def roles(capability):
    if capability not in ROLE_MAP:
        raise ValueError(f"Unknown capability {capability!r}")
    return ROLE_MAP[capability]


def validate(ctx, capability, inputs, parameters, *, producers):
    if capability not in ROLE_MAP:
        raise ValueError(f"Unknown capability {capability!r}")
    expected = ROLE_MAP[capability]
    if parameters:
        raise ValueError("enzyme-epistasis-review@6 expects empty parameters.")
    if not (len(REVIEW_REQUIRED) <= len(inputs) <= len(expected)):
        raise ValueError(
            f"Supply 7 to 9 inputs in order {expected} (last two single_site_a, single_site_b are optional)."
        )
    if len(set(inputs)) != len(inputs):
        raise ValueError("Supply distinct input artifacts to enzyme-epistasis-review@6.")


def register(ctx):
    for method, manifest_path in METHODS.items():
        ctx.capabilities.add_manifest(manifest_path)
        ctx.goal_methods.register(method, validate=validate)
