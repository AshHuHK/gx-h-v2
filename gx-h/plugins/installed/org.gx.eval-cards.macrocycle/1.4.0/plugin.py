"""Goal binding for the released evaluation-profile freezer."""

FREEZE = "eval-macrocycle-profile-freeze@2"

FREEZE_PROFILES = (
    "macrocycle_strict_rfpeptides",
    "macrocycle_colabdesign_antigaming",
    "macrocycle_monomer_afcycdesign",
    "macrocycle_noncanonical_boltz2_protenix",
    "protein_binder_bindcraft_standard",
)


def _freeze_params(parameters):
    g = dict(parameters)
    unknown = sorted(set(g) - {"profile", "goal_version", "branch_revision", "divergence_policy"})
    if unknown:
        raise ValueError(f"{FREEZE} takes no parameter(s) {unknown}")
    if g.get("profile") not in FREEZE_PROFILES:
        raise ValueError(f"profile must be one of {list(FREEZE_PROFILES)}")
    gv = g.get("goal_version", 1)
    if isinstance(gv, bool) or not isinstance(gv, int) or gv < 1:
        raise ValueError("goal_version must be an integer >= 1")
    br = g.get("branch_revision", "r0")
    if not isinstance(br, str) or not br.strip() or br.startswith("-"):
        raise ValueError("branch_revision must be a non-empty string")
    g["branch_revision"] = br.strip()
    dp = g.get("divergence_policy", "inherit")
    if dp not in ("inherit", "unanimous_pass", "conformer_scoped_unanimous"):
        raise ValueError("divergence_policy must be inherit, unanimous_pass, or conformer_scoped_unanimous")
    return g


def validate_freeze(ctx, cap, inputs, params, *, producers):
    if len(inputs) != 1:
        raise ValueError("Supply [target_spec]")
    _freeze_params(params)


def bind_freeze(ctx, cap, refs, params):
    if len(refs) != 1:
        raise ValueError("Supply [target_spec]")
    return {"target_spec": refs[0]}, _freeze_params(params)


def describe_target_governed(capability):
    return {"required_governed_roles": ["target_spec"]}


def project_passthrough(content):
    return content


def register(ctx):
    ctx.capabilities.add_manifest("methods/eval-macrocycle-profile-freeze.json")
    ctx.goal_methods.register(FREEZE, describe=describe_target_governed, validate=validate_freeze,
                              bind=bind_freeze, project=project_passthrough)
