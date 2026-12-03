"""Upgraded Eval Cards (@2): EC3 orthogonal consensus, EC4 interface/developability, EC5 protein binder.

Guardrail #2 (Minimal Lead UX for EC3@2):
Lead may supply ONLY 2 inputs `[primary_cohort_or_node, secondary_cohort_or_node]` (plus optional
parameters). `bind_consensus_v3` automatically resolves both predicted complex `.cif` structures,
frozen `target_spec`, and frozen `evaluation_criteria` from the upstream jobs' sealed execution
manifests so Lead never has to hand-type SHA-256 hashes or extra wiring arguments.
"""
import json
import math

CONSENSUS_V3 = "eval-macrocycle-orthogonal-consensus@3"
DEV_V3 = "eval-macrocycle-interface-developability@3"
PROT_V3 = "eval-protein-binder-standard@3"


def _consensus_v2_params(parameters):
    g = dict(parameters)
    unknown = sorted(set(g) - {"min_independent_architectures", "candidate_mapping"})
    if unknown:
        raise ValueError(f"{CONSENSUS_V3} takes no parameter(s) {unknown}")
    ma = g.get("min_independent_architectures", 2)
    if isinstance(ma, bool) or not isinstance(ma, int) or not (1 <= ma <= 4):
        raise ValueError("min_independent_architectures must be an int in [1, 4]")
    cm = g.get("candidate_mapping", "")
    if not isinstance(cm, str) or len(cm) > 4096:
        raise ValueError("candidate_mapping must be a string (empty or JSON mapping)")
    g["min_independent_architectures"] = ma
    g["candidate_mapping"] = cm
    return g


def _resolve_upstream_job_artifacts(ctx, artifact_ref):
    """Look up structure (.cif/.pdb), target_spec, and evaluation_criteria bound to an upstream cohort's Job."""
    conn = getattr(ctx, "_conn", None) or getattr(ctx, "conn", None)
    run_id = getattr(ctx, "_run_id", None) or getattr(ctx, "run_id", None)
    if conn is None or not isinstance(artifact_ref, str) or not artifact_ref.startswith("gxa_"):
        return {}
    art = conn.execute(
        "SELECT job_id, kind, rel_path FROM artifacts WHERE artifact_ref=? AND (run_id=? OR ? IS NULL)",
        (artifact_ref, run_id, run_id),
    ).fetchone()
    if art is None or not art["job_id"]:
        return {}
    jid = art["job_id"]
    out = {}
    # Find primary complex structure output from the same job (prefer refolded-complex.cif / passing-candidate.cif / *.cif)
    cifs = conn.execute(
        "SELECT artifact_ref, rel_path, kind FROM artifacts WHERE job_id=? AND published=1 "
        "AND (rel_path LIKE '%.cif' OR rel_path LIKE '%.pdb' OR kind='mmcif_structure') ORDER BY created_at ASC",
        (jid,),
    ).fetchall()
    if cifs:
        preferred = next(
            (r for r in cifs if str(r["rel_path"]).endswith(("refolded-complex.cif", "passing-candidate.cif", "bridged-candidate.cif"))),
            cifs[0],
        )
        out["structure"] = preferred["artifact_ref"]
    # Look up frozen target_spec & evaluation_criteria from job admission manifest
    mrow = conn.execute(
        "SELECT admission_json FROM p0_execution_manifests WHERE job_id=?",
        (jid,),
    ).fetchone()
    if mrow and mrow["admission_json"]:
        try:
            adm = json.loads(mrow["admission_json"])
            for inp in adm.get("inputs") or ():
                role = inp.get("role")
                ref = inp.get("artifact_ref")
                if role in ("target_spec", "evaluation_criteria") and isinstance(ref, str):
                    out[role] = ref
        except Exception:
            pass
    return out


def validate_consensus_v3(ctx, cap, inputs, params, *, producers):
    if len(inputs) not in (2, 3, 4, 5, 6):
        raise ValueError(
            "Supply [primary_cohort, secondary_cohort] (GX auto-resolves both .cif structures, target_spec & criteria) "
            "or explicitly up to 6 inputs [primary_cohort, secondary_cohort, primary_structure, secondary_structure, target_spec, evaluation_criteria]"
        )
    _consensus_v2_params(params)


def bind_consensus_v3(ctx, cap, refs, params):
    clean = _consensus_v2_params(params)
    if len(refs) == 6:
        return {
            "primary_cohort": refs[0],
            "secondary_cohort": refs[1],
            "primary_structure": refs[2],
            "secondary_structure": refs[3],
            "target_spec": refs[4],
            "evaluation_criteria": refs[5],
        }, clean
    # Minimal Lead UX (Guardrail #2): auto-resolve structures, target_spec, and criteria from upstream Jobs!
    primary_cohort = refs[0]
    secondary_cohort = refs[1]
    up1 = _resolve_upstream_job_artifacts(ctx, primary_cohort)
    up2 = _resolve_upstream_job_artifacts(ctx, secondary_cohort)

    primary_struct = refs[2] if len(refs) >= 4 else up1.get("structure")
    secondary_struct = refs[3] if len(refs) >= 4 else up2.get("structure")
    target_spec = (
        refs[4] if len(refs) >= 5
        else (up1.get("target_spec") or up2.get("target_spec") or primary_cohort)
    )
    criteria = (
        refs[5] if len(refs) >= 6
        else (refs[2] if len(refs) == 3 else (up1.get("evaluation_criteria") or up2.get("evaluation_criteria") or target_spec))
    )
    # Fallback cleanly if upstream had no structure artifact: bind cohort ref so script reports UNASSESSED (never crashes admission)
    if not primary_struct:
        primary_struct = primary_cohort
    if not secondary_struct:
        secondary_struct = secondary_cohort
    return {
        "primary_cohort": primary_cohort,
        "secondary_cohort": secondary_cohort,
        "primary_structure": primary_struct,
        "secondary_structure": secondary_struct,
        "target_spec": target_spec,
        "evaluation_criteria": criteria,
    }, clean


def _dev_v2_params(parameters):
    g = dict(parameters)
    unknown = sorted(set(g) - {"binder_chain", "max_ddg_reu", "min_dsasa_a2", "min_sc", "max_sap", "max_buns"})
    if unknown:
        raise ValueError(f"{DEV_V3} takes no parameter(s) {unknown}")
    bc = g.get("binder_chain", "")
    if not isinstance(bc, str) or bc.startswith("-") or len(bc) > 16:
        raise ValueError("binder_chain must be a string <=16 chars not starting with '-'")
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
    return g


def validate_dev_v3(ctx, cap, inputs, params, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply [structure, target_spec]")
    _dev_v2_params(params)


def bind_dev_v3(ctx, cap, refs, params):
    if len(refs) != 2:
        raise ValueError("Supply [structure, target_spec]")
    return {"structure": refs[0], "target_spec": refs[1]}, _dev_v2_params(params)


def _prot_v2_params(parameters):
    g = dict(parameters)
    unknown = sorted(set(g) - {"min_length", "min_plddt", "min_iptm", "max_ipae_angstrom"})
    if unknown:
        raise ValueError(f"{PROT_V3} takes no parameter(s) {unknown}")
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


def validate_prot_v3(ctx, cap, inputs, params, *, producers):
    if len(inputs) != 1:
        raise ValueError("Supply [report_json]")
    _prot_v2_params(params)


def bind_prot_v3(ctx, cap, refs, params):
    if len(refs) != 1:
        raise ValueError("Supply [report_json]")
    return {"report_json": refs[0]}, _prot_v2_params(params)


def describe_target_governed(capability):
    return {"required_governed_roles": ["target_spec"]}


def project_passthrough(content):
    return content


def register(ctx):
    for mf in (
        "methods/eval-macrocycle-orthogonal-consensus.json",
        "methods/eval-macrocycle-interface-developability.json",
        "methods/eval-protein-binder-standard.json",
    ):
        ctx.capabilities.add_manifest(mf)
    ctx.goal_methods.register(CONSENSUS_V3, validate=validate_consensus_v3, bind=bind_consensus_v3, project=project_passthrough)
    ctx.goal_methods.register(DEV_V3, describe=describe_target_governed, validate=validate_dev_v3, bind=bind_dev_v3, project=project_passthrough)
    ctx.goal_methods.register(PROT_V3, validate=validate_prot_v3, bind=bind_prot_v3, project=project_passthrough)
