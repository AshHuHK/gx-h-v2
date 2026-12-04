import math

PROT_V4 = "eval-protein-binder-standard@4"


def _parameters(parameters):
    g = dict(parameters)
    unknown = sorted(set(g) - {"min_length", "min_plddt", "min_iptm", "max_ipae_angstrom"})
    if unknown:
        raise ValueError(f"{PROT_V4} takes no parameter(s) {unknown}")
    ml = g.get("min_length", 40)
    if isinstance(ml, bool) or not isinstance(ml, int) or ml < 25:
        raise ValueError("min_length must be an int >= 25")
    g["min_length"] = ml
    for name, default in (("min_plddt", 80.0), ("min_iptm", 0.80), ("max_ipae_angstrom", 10.85)):
        v = g.get(name, default)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError(f"{name} must be a finite number")
        g[name] = float(v)
    return g


def validate_prot(ctx, cap, inputs, params, *, producers):
    if len(inputs) != 1:
        raise ValueError("Supply [report_json]")
    _parameters(params)


def bind_prot(ctx, cap, refs, params):
    if len(refs) != 1:
        raise ValueError("Supply [report_json]")
    return {"report_json": refs[0]}, _parameters(params)


def project(content):
    return content


def register(ctx):
    ctx.capabilities.add_manifest("methods/eval-protein-binder-standard.json")
    ctx.goal_methods.register(PROT_V4, validate=validate_prot, bind=bind_prot, project=project)
