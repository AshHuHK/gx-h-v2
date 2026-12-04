"""Register ligand- and metal-cofactor-aware LigandMPNN enzyme inverse folding."""
from __future__ import annotations

METHOD = "ligandmpnn-enzyme-design@1"
ROLES = ("structure", "catalytic_motif")
ALLOWED_PARAMS = {
    "design_chain",
    "num_sequences",
    "temperature",
    "seed",
    "second_shell_cutoff_angstrom",
    "omit_aas",
    "allow_catalytic_knockout_control",
}


def roles(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return ROLES


def validate(ctx, capability, inputs, parameters, *, producers):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    if len(inputs) != len(ROLES) or len(set(inputs)) != len(inputs):
        raise ValueError(f"Supply distinct inputs in order {ROLES}.")
    extra = set(parameters) - ALLOWED_PARAMS
    if extra:
        raise ValueError(f"Unexpected parameters for {METHOD}: {sorted(extra)}")
    if inputs[1] not in (producers or {}):
        doc = ctx.read_json(inputs[1])
        schema = doc.get("schema")
        if schema not in ("gx.catalytic_motif/1", "gx.target_spec/1", "gx.target_spec/2"):
            raise ValueError(
                f"Expected gx.catalytic_motif/1 or gx.target_spec/1|2 at catalytic_motif, got {schema!r}."
            )
        allow_ko = str(parameters.get("allow_catalytic_knockout_control", "false")).strip().lower() in ("1", "true", "yes")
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
