"""Unified pure-CPU macrocycle evaluation cards: profile freezer (@3) + orthogonal consensus (@6).

Uses sanctioned `ctx.sibling_job_output(...)` for minimal-UX structure resolution (ZERO `ctx._conn`
direct SQL, ZERO artificial upper parameter caps, ZERO fake self-aliasing of target_spec).
"""

FREEZE = "eval-macrocycle-profile-freeze@3"
CONSENSUS = "eval-macrocycle-orthogonal-consensus@6"

FREEZE_PROFILES = (
    "macrocycle_strict_rfpeptides",
    "macrocycle_colabdesign_antigaming",
    "macrocycle_monomer_afcycdesign",
    "macrocycle_noncanonical_boltz2_protenix",
    "protein_binder_bindcraft_standard",
)

_SIBLING_STRUCTURE_CANDIDATES = (
    "refolded-complex.cif",
    "passing-candidate.cif",
    "bridged-candidate.cif",
    "top-candidate.cif",
    "best-design.cif",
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


def describe_freeze(capability):
    if capability != FREEZE:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": ["target_spec"]}


def _consensus_params(parameters):
    g = dict(parameters)
    unknown = sorted(set(g) - {"min_independent_architectures", "candidate_mapping"})
    if unknown:
        raise ValueError(f"{CONSENSUS} takes no parameter(s) {unknown}")
    ma = g.get("min_independent_architectures", 2)
    if isinstance(ma, bool) or not isinstance(ma, int) or ma < 1:
        raise ValueError("min_independent_architectures must be an integer >= 1")
    cm = g.get("candidate_mapping", "")
    if not isinstance(cm, str):
        raise ValueError("candidate_mapping must be a string (empty or JSON mapping)")
    g["min_independent_architectures"] = ma
    g["candidate_mapping"] = cm
    return g


def _resolve_sibling_structure(ctx, cohort_ref, *, role):
    lookup = getattr(ctx, "sibling_job_output", None)
    if not callable(lookup) or not isinstance(cohort_ref, str) or not cohort_ref:
        return None
    for name in _SIBLING_STRUCTURE_CANDIDATES:
        try:
            found = lookup(cohort_ref, name, role=role)
        except Exception as exc:
            details = getattr(exc, "details", None)
            if isinstance(details, dict) and details.get("reason") == "missing_or_ambiguous_sibling_output":
                continue
            raise
        if found:
            return found
    return None


def validate_consensus(ctx, cap, inputs, params, *, producers):
    if len(inputs) not in (2, 3, 4, 5, 6):
        raise ValueError(
            "Supply [primary_cohort, secondary_cohort] (GX resolves sibling structures via sanctioned API), "
            "[primary_cohort, secondary_cohort, evaluation_criteria], "
            "or explicitly up to 6 inputs [primary_cohort, secondary_cohort, primary_structure, secondary_structure, target_spec, evaluation_criteria]"
        )
    _consensus_params(params)


def bind_consensus(ctx, cap, refs, params):
    clean = _consensus_params(params)
    primary_cohort = refs[0]
    secondary_cohort = refs[1]
    bound = {
        "primary_cohort": primary_cohort,
        "secondary_cohort": secondary_cohort,
    }
    if len(refs) == 2:
        p_struct = _resolve_sibling_structure(ctx, primary_cohort, role="primary_structure")
        s_struct = _resolve_sibling_structure(ctx, secondary_cohort, role="secondary_structure")
        if p_struct:
            bound["primary_structure"] = p_struct
        if s_struct:
            bound["secondary_structure"] = s_struct
        return bound, clean
    if len(refs) == 3:
        p_struct = _resolve_sibling_structure(ctx, primary_cohort, role="primary_structure")
        s_struct = _resolve_sibling_structure(ctx, secondary_cohort, role="secondary_structure")
        if p_struct:
            bound["primary_structure"] = p_struct
        if s_struct:
            bound["secondary_structure"] = s_struct
        bound["evaluation_criteria"] = refs[2]
        return bound, clean
    if len(refs) >= 4:
        bound["primary_structure"] = refs[2]
        bound["secondary_structure"] = refs[3]
    if len(refs) >= 5:
        bound["target_spec"] = refs[4]
    if len(refs) == 6:
        bound["evaluation_criteria"] = refs[5]
    return bound, clean


def science_contract_consensus(capability):
    view = "gx.consensus_cohort_input/1"
    return {"version": view, "input_views": {"primary_cohort": view, "secondary_cohort": view}}


def project_passthrough(content):
    return content


def register(ctx):
    ctx.capabilities.add_manifest("methods/eval-macrocycle-profile-freeze.json")
    ctx.capabilities.add_manifest("methods/eval-macrocycle-orthogonal-consensus.json")
    ctx.goal_methods.register(
        FREEZE,
        describe=describe_freeze,
        validate=validate_freeze,
        bind=bind_freeze,
        project=project_passthrough,
    )
    ctx.goal_methods.register(
        CONSENSUS,
        validate=validate_consensus,
        bind=bind_consensus,
        project=project_passthrough,
        science_contract=science_contract_consensus,
    )
