"""First-class executable Eval Cards for macrocycle & globular protein binder workflows."""
import math

FREEZE = "eval-macrocycle-profile-freeze@1"
AF2_EVAL = "eval-macrocycle-af2-cyclic-refold@1"
CONSENSUS = "eval-macrocycle-orthogonal-consensus@1"
DEV_EVAL = "eval-macrocycle-interface-developability@1"
PROT_EVAL = "eval-protein-binder-standard@1"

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


def _af2_eval_params(parameters):
    g = dict(parameters)
    unknown = sorted(set(g) - {"tier"})
    if unknown:
        raise ValueError(f"{AF2_EVAL} takes no parameter(s) {unknown}")
    if g.get("tier", "standard") not in ("standard", "strict"):
        raise ValueError("tier must be 'standard' or 'strict'")
    return g


def validate_af2_eval(ctx, cap, inputs, params, *, producers):
    if len(inputs) not in (1, 2):
        raise ValueError("Supply [af2_cohort] or [af2_cohort, evaluation_criteria]")
    _af2_eval_params(params)


def bind_af2_eval(ctx, cap, refs, params):
    clean = _af2_eval_params(params)
    if len(refs) == 1:
        return {"af2_cohort": refs[0], "evaluation_criteria": refs[0]}, clean
    if len(refs) == 2:
        return {"af2_cohort": refs[0], "evaluation_criteria": refs[1]}, clean
    raise ValueError("Supply 1 or 2 inputs")


def _consensus_params(parameters):
    g = dict(parameters)
    unknown = sorted(set(g) - {"min_independent_architectures", "max_pose_rmsd_spread_angstrom"})
    if unknown:
        raise ValueError(f"{CONSENSUS} takes no parameter(s) {unknown}")
    ma = g.get("min_independent_architectures", 2)
    if isinstance(ma, bool) or not isinstance(ma, int) or not (1 <= ma <= 4):
        raise ValueError("min_independent_architectures must be an int in [1, 4]")
    sp = g.get("max_pose_rmsd_spread_angstrom", 2.0)
    if isinstance(sp, bool) or not isinstance(sp, (int, float)) or not math.isfinite(float(sp)) or not (0.1 <= float(sp) <= 20.0):
        raise ValueError("max_pose_rmsd_spread_angstrom must be in [0.1, 20.0]")
    return g


def validate_consensus(ctx, cap, inputs, params, *, producers):
    if len(inputs) not in (2, 3):
        raise ValueError("Supply [primary_cohort, secondary_cohort] or [primary_cohort, secondary_cohort, tertiary_cohort]")
    _consensus_params(params)


def bind_consensus(ctx, cap, refs, params):
    clean = _consensus_params(params)
    if len(refs) == 2:
        return {"primary_cohort": refs[0], "secondary_cohort": refs[1], "tertiary_cohort": refs[1]}, clean
    if len(refs) == 3:
        return {"primary_cohort": refs[0], "secondary_cohort": refs[1], "tertiary_cohort": refs[2]}, clean
    raise ValueError("Supply 2 or 3 inputs")


def _dev_params(parameters):
    g = dict(parameters)
    unknown = sorted(set(g) - {"binder_chain", "max_ddg_reu", "min_dsasa_a2", "min_sc", "max_sap", "max_buns"})
    if unknown:
        raise ValueError(f"{DEV_EVAL} takes no parameter(s) {unknown}")
    bc = g.get("binder_chain", "")
    if not isinstance(bc, str) or bc.startswith("-") or len(bc) > 16:
        raise ValueError("binder_chain must be a string <=16 chars not starting with '-'")
    g["binder_chain"] = bc.strip()
    for name in ("max_ddg_reu", "min_dsasa_a2", "min_sc", "max_sap"):
        v = g.get(name)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError(f"{name} must be a finite number")
    buns = g.get("max_buns", 3)
    if isinstance(buns, bool) or not isinstance(buns, int) or buns < 0:
        raise ValueError("max_buns must be a non-negative integer")
    return g


def validate_dev(ctx, cap, inputs, params, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply [structure, target_spec]")
    _dev_params(params)


def bind_dev(ctx, cap, refs, params):
    if len(refs) != 2:
        raise ValueError("Supply [structure, target_spec]")
    return {"structure": refs[0], "target_spec": refs[1]}, _dev_params(params)


def _prot_params(parameters):
    g = dict(parameters)
    unknown = sorted(set(g) - {"min_length", "min_plddt", "min_iptm", "max_ipae_angstrom"})
    if unknown:
        raise ValueError(f"{PROT_EVAL} takes no parameter(s) {unknown}")
    ml = g.get("min_length", 40)
    if isinstance(ml, bool) or not isinstance(ml, int) or ml < 25:
        raise ValueError("min_length must be an int >= 25 (isolates globular binders from macrocycles)")
    for name in ("min_plddt", "min_iptm", "max_ipae_angstrom"):
        v = g.get(name)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError(f"{name} must be a finite number")
    return g


def validate_prot(ctx, cap, inputs, params, *, producers):
    if len(inputs) != 1:
        raise ValueError("Supply [report_json]")
    _prot_params(params)


def bind_prot(ctx, cap, refs, params):
    if len(refs) != 1:
        raise ValueError("Supply [report_json]")
    return {"report_json": refs[0]}, _prot_params(params)


def describe_target_governed(capability):
    return {"required_governed_roles": ["target_spec"]}


def project_passthrough(content):
    return content


def register(ctx):
    for mf in (
        "methods/eval-macrocycle-profile-freeze.json",
        "methods/eval-macrocycle-af2-cyclic-refold.json",
        "methods/eval-macrocycle-orthogonal-consensus.json",
        "methods/eval-macrocycle-interface-developability.json",
        "methods/eval-protein-binder-standard.json",
    ):
        ctx.capabilities.add_manifest(mf)
    ctx.goal_methods.register(FREEZE, describe=describe_target_governed, validate=validate_freeze, bind=bind_freeze, project=project_passthrough)
    ctx.goal_methods.register(AF2_EVAL, validate=validate_af2_eval, bind=bind_af2_eval, project=project_passthrough)
    ctx.goal_methods.register(CONSENSUS, validate=validate_consensus, bind=bind_consensus, project=project_passthrough)
    ctx.goal_methods.register(DEV_EVAL, describe=describe_target_governed, validate=validate_dev, bind=bind_dev, project=project_passthrough)
    ctx.goal_methods.register(PROT_EVAL, validate=validate_prot, bind=bind_prot, project=project_passthrough)
