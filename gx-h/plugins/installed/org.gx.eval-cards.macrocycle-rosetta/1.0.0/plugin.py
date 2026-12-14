"""Dedicated PyRosetta cyclic-aware macrocycle interface & developability eval card (eval-macrocycle-interface-developability@7).

Split cleanly from pure-CPU org.gx.eval-cards.macrocycle. Zero artificial upper parameter caps.
"""
import math

DEV = "eval-macrocycle-interface-developability@7"


def _parameters(parameters):
    g = dict(parameters)
    allowed = {
        "binder_chain",
        "max_ddg_reu",
        "min_dsasa_a2",
        "min_sc",
        "max_sap",
        "max_buns",
        "relax_repeats",
        "seed",
    }
    unknown = sorted(set(g) - allowed)
    if unknown:
        raise ValueError(f"{DEV} takes no parameter(s) {unknown}")
    bc = g.get("binder_chain", "")
    if not isinstance(bc, str) or bc.startswith("-"):
        raise ValueError("binder_chain must be a string not starting with '-'")
    g["binder_chain"] = bc.strip()
    for name, default in (("max_ddg_reu", -15.0), ("min_dsasa_a2", 450.0), ("min_sc", 0.60), ("max_sap", 30.0)):
        v = g.get(name, default)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError(f"{name} must be a finite number")
        g[name] = float(v)
    buns = g.get("max_buns", 3)
    if isinstance(buns, bool) or not isinstance(buns, int) or buns < 0:
        raise ValueError("max_buns must be a non-negative integer")
    g["max_buns"] = buns
    repeats = g.get("relax_repeats", 1)
    if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
        raise ValueError("relax_repeats must be an integer >= 1")
    g["relax_repeats"] = repeats
    seed = g.get("seed", 42)
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a non-negative integer")
    g["seed"] = seed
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
