"""Dedicated PyRosetta cyclic-aware macrocycle interface & developability eval card (`eval-macrocycle-interface-developability@8`).

Backed by declarative `parameter_specs` and PEP 660 `gx_bio_entity`.
"""

DEV = "eval-macrocycle-interface-developability@8"


def _parameters(parameters):
    """Domain invariants not expressible in flat scalar parameter_specs."""
    g = dict(parameters)
    bc = g["binder_chain"]
    if bc.startswith("-"):
        raise ValueError("binder_chain must be a string not starting with '-'")
    g["binder_chain"] = bc.strip()
    for name in ("max_ddg_reu", "min_dsasa_a2", "min_sc", "max_sap"):
        g[name] = float(g[name])
    return g


def validate(ctx, cap, inputs, params, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply [structure, target_spec]")
    _parameters(params)


def bind(ctx, cap, refs, params):
    if len(refs) != 2:
        raise ValueError("Supply [structure, target_spec]")
    return {"structure": refs[0], "target_spec": refs[1]}, _parameters(params)


def describe_target_governed(capability):
    if capability != DEV:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": ["target_spec"]}


def project_passthrough(content):
    return content


def register(ctx):
    ctx.capabilities.add_manifest("methods/eval-macrocycle-interface-developability.json")
    ctx.goal_methods.register(
        DEV,
        describe=describe_target_governed,
        validate=validate,
        bind=bind,
        project=project_passthrough,
    )
