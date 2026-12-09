"""Bindings for receptor-aligned macrocycle consensus."""
import json

METHOD = 'eval-macrocycle-orthogonal-consensus@4'


def _parameters(parameters):
    g = dict(parameters)
    unknown = sorted(set(g) - {"min_independent_architectures", "candidate_mapping"})
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")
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


def validate_consensus(ctx, cap, inputs, params, *, producers):
    if len(inputs) not in (2, 3, 4, 5, 6):
        raise ValueError(
            "Supply [primary_cohort, secondary_cohort] (GX auto-resolves both .cif structures, target_spec & criteria) "
            "or explicitly up to 6 inputs [primary_cohort, secondary_cohort, primary_structure, secondary_structure, target_spec, evaluation_criteria]"
        )
    _parameters(params)


def bind_consensus(ctx, cap, refs, params):
    clean = _parameters(params)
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


def project_passthrough(content):
    return content


def science_contract(capability):
    view = "gx.consensus_cohort_input/1"
    return {"version": view, "input_views": {"primary_cohort": view, "secondary_cohort": view}}


def register(ctx):
    ctx.capabilities.add_manifest("methods/eval-macrocycle-orthogonal-consensus.json")
    ctx.goal_methods.register(METHOD, validate=validate_consensus, bind=bind_consensus, project=project_passthrough,
                              science_contract=science_contract)
