"""Register Holo enzyme co-fold & Near-Attack Conformation (NAC) geometric evaluator."""
from __future__ import annotations

METHOD = "eval-enzyme-holo@2"
ROLES = ("structure", "catalytic_motif", "fold_provenance", "apo_structure")
ALLOWED_PARAMS = {
    "motif_rmsd_max_angstrom",
    "clash_cutoff_angstrom",
    "metal_coordination_cutoff_angstrom",
    "plddt_min_threshold",
}


def roles(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return ROLES


def validate(ctx, capability, inputs, parameters, *, producers):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    if len(inputs) not in (3, 4) or len(set(inputs[:3])) != 3:
        raise ValueError(
            "Supply 3 required inputs in order ('structure', 'catalytic_motif', 'fold_provenance'), "
            "optionally followed by 'apo_structure'."
        )
    extra = set(parameters) - ALLOWED_PARAMS
    if extra:
        raise ValueError(f"Unexpected parameters for {METHOD}: {sorted(extra)}")
    prods = producers or {}
    if inputs[1] not in prods:
        doc = ctx.read_json(inputs[1])
        if doc.get("schema") != "gx.catalytic_motif/1":
            raise ValueError(
                f"Expected gx.catalytic_motif/1 at catalytic_motif, got {doc.get('schema')!r}. "
                f"(Non-enzyme macrocycle/binder specs cannot be evaluated with eval-enzyme-holo@2.)"
            )


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    bound = {
        "structure": refs[0],
        "catalytic_motif": refs[1],
        "fold_provenance": refs[2],
        "apo_structure": refs[3] if len(refs) == 4 else refs[2],
    }
    return bound, dict(parameters)


def register(ctx):
    ctx.capabilities.add_manifest("methods/eval-enzyme-holo.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind)
