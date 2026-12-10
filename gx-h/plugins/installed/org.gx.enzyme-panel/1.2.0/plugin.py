"""Bind whitelist-free arbitrary-parent multi-mutation enzyme panel construction."""
from __future__ import annotations

METHOD = "enzyme-panel-build@2"
ROLES = ("parent_spec", "structure", "mutations_spec", "assay", "catalytic_motif")


def roles(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return ROLES


def validate(ctx, capability, inputs, parameters, *, producers):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    if parameters:
        raise ValueError(f"{METHOD} requires empty parameters.")
    if len(inputs) not in (4, 5) or len(set(inputs)) != len(inputs):
        raise ValueError(
            "Supply 4 required inputs in order ('parent_spec', 'structure', 'mutations_spec', 'assay'), "
            "optionally followed by 'catalytic_motif' (gx.catalytic_motif/1)."
        )
    if len(inputs) == 5 and inputs[4] not in (producers or {}):
        doc = ctx.read_json(inputs[4])
        if doc.get("schema") != "gx.catalytic_motif/1":
            raise ValueError(
                f"Expected gx.catalytic_motif/1 at catalytic_motif, got {doc.get('schema')!r}."
            )


def register(ctx):
    ctx.capabilities.add_manifest("methods/enzyme-panel-build.json")
    ctx.goal_methods.register(METHOD, validate=validate)
