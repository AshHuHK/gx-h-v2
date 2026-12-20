"""Register ligand- and metal-cofactor-aware LigandMPNN enzyme inverse folding (@3).

Declarative parameter_specs validate all 7 parameter types/choices/lower bounds in gx_core;
plugin.py retains only distinct-input, CLI-safety, temperature > 0, and catalytic-site domain guards.
"""
from __future__ import annotations

METHOD = "ligandmpnn-enzyme-design@3"
ROLES = ("structure", "catalytic_motif")


def roles(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return ROLES


def validate(ctx, capability, inputs, parameters, *, producers):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    if len(inputs) != len(ROLES) or len(set(inputs)) != len(inputs):
        raise ValueError(f"Supply distinct inputs in order {ROLES}.")
    if "temperature" in parameters and float(parameters["temperature"]) <= 0.0:
        raise ValueError("temperature must be > 0")
    for name in ("design_chain", "omit_aas"):
        if name in parameters and str(parameters[name]).startswith("-"):
            raise ValueError(f"{name} must be a string not starting with '-'")
    if inputs[1] not in (producers or {}):
        doc = ctx.read_json(inputs[1])
        schema = doc.get("schema")
        if schema not in ("gx.catalytic_motif/1", "gx.target_spec/1", "gx.target_spec/2"):
            raise ValueError(
                f"Expected gx.catalytic_motif/1 or gx.target_spec/1|2 at catalytic_motif, got {schema!r}."
            )
        allow_ko = str(parameters.get("allow_catalytic_knockout_control", "false")).strip().lower() == "true"
        if schema in ("gx.target_spec/1", "gx.target_spec/2") and not allow_ko:
            if not (doc.get("catalytic_site") or doc.get("catalytic_residues")):
                raise ValueError(
                    f"TargetSpec ({schema}) declares no catalytic_site or catalytic_residues; "
                    f"non-enzyme macrocycle/binder TargetSpecs cannot use {METHOD}."
                )


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    return dict(zip(ROLES, refs)), dict(parameters)


def register(ctx):
    ctx.capabilities.add_manifest("methods/ligandmpnn-enzyme-design.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind)
