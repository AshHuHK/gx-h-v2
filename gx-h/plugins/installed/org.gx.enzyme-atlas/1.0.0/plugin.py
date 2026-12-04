"""Register cross-species enzyme atlas search and dual-use 3D catalytic motif extraction."""
from __future__ import annotations

METHODS = {
    "enzyme-atlas-search@1": "methods/enzyme-atlas-search.json",
    "enzyme-catalytic-motif-extract@1": "methods/enzyme-catalytic-motif-extract.json",
}
ROLE_MAP = {
    "enzyme-atlas-search@1": ("query",),
    "enzyme-catalytic-motif-extract@1": ("structure", "motif_spec"),
}


def roles(capability):
    if capability not in ROLE_MAP:
        raise ValueError(f"Unknown capability {capability!r}")
    return ROLE_MAP[capability]


def validate(ctx, capability, inputs, parameters, *, producers):
    if capability not in ROLE_MAP:
        raise ValueError(f"Unknown capability {capability!r}")
    expected = ROLE_MAP[capability]
    if len(inputs) != len(expected) or len(set(inputs)) != len(inputs) or parameters:
        raise ValueError(f"Supply distinct inputs in order {expected} with empty parameters.")


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    return dict(zip(ROLE_MAP[capability], refs)), {}


def register(ctx):
    for method, manifest_path in METHODS.items():
        ctx.capabilities.add_manifest(manifest_path)
        ctx.goal_methods.register(method, validate=validate, bind=bind)
