#!/usr/bin/env python3
"""Unified orthogonal pose consensus evaluator (`eval-macrocycle-orthogonal-consensus@6`).

Backed strictly by PEP 660 `gx_bio_entity` + Gemmi (ZERO `gx_struct_math`, ZERO hand-rolled parsers):
  - Measures direct receptor-aligned inter-model ligand RMSD(A, B) via `gbe.compute_receptor_aligned_rmsd`.
  - Evaluates tri-state cross-architecture orthogonality via `gbe.check_orthogonality` (explicit True
    required for independent family credit; False/None never promoted).
  - Row-order invariant conservative aggregation across duplicate rows.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

import gx_bio_entity as gbe

CAPABILITY = "eval-macrocycle-orthogonal-consensus@6"
EVAL_CARD_ID = "eval-macrocycle-orthogonal-consensus@6"

_VERDICT_SEVERITY = {
    "CONTRADICTED": 4,
    "REJECTED": 3,
    "INSUFFICIENT_EVIDENCE": 2,
    "UNASSESSED": 2,
    "OBSERVED_NO_THRESHOLD": 1,
    "PROMOTABLE": 0,
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _opt_path(raw: str) -> Path | None:
    s = str(raw or "").strip()
    if not s:
        return None
    p = Path(s)
    return p if p.is_file() else None


def _is_structure_file(path: Path | None) -> bool:
    if path is None or not path.is_file():
        return False
    low = path.name.lower()
    if low.endswith((".cif", ".mmcif", ".pdb", ".cif.gz", ".mmcif.gz", ".pdb.gz")):
        return True
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:2048]
        return "_atom_site." in head or "\nATOM  " in head or head.startswith("ATOM  ")
    except OSError:
        return False


def _canonical_key(cand: Mapping[str, Any]) -> str:
    key = cand.get("canonical_entity_key")
    if isinstance(key, str) and key.strip():
        return key.strip()
    seq = cand.get("sequence")
    if isinstance(seq, str) and seq.strip():
        return f"seq:{seq.strip().upper()}"
    return str(cand.get("member_id") or cand.get("candidate_id") or "").strip()


def _declared_struct_sha(cand: Mapping[str, Any]) -> str | None:
    s = cand.get("structure") if isinstance(cand.get("structure"), Mapping) else {}
    lin = cand.get("evaluation_lineage") if isinstance(cand.get("evaluation_lineage"), Mapping) else {}
    for val in (s.get("sha256"), lin.get("conformer_structure_sha256"), lin.get("annotated_structure_sha256"), lin.get("raw_structure_sha256")):
        if isinstance(val, str) and len(val.strip()) == 64:
            return val.strip()
    return None


def _extract_lineage_chain(obj: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = obj.get("lineage_chain")
    if isinstance(raw, list) and raw:
        return [dict(x) for x in raw if isinstance(x, Mapping)]
    ev_lin = obj.get("evaluation_lineage")
    if isinstance(ev_lin, Mapping) and isinstance(ev_lin.get("lineage_chain"), list):
        return [dict(x) for x in ev_lin["lineage_chain"] if isinstance(x, Mapping)]
    return []


def _extract_side_summary(
    doc: Mapping[str, Any],
    cand: Mapping[str, Any],
    *,
    struct_path: Path | None,
    struct_sha: str | None,
) -> dict[str, Any]:
    pb = doc.get("produced_by") if isinstance(doc.get("produced_by"), Mapping) else {}
    cap = str(pb.get("capability") or doc.get("capability") or "")
    mi = pb.get("model_identity") if isinstance(pb.get("model_identity"), Mapping) else {}
    arch_fam, _ = gbe.infer_architecture_family(cap, mi)
    lin = cand.get("evaluation_lineage") if isinstance(cand.get("evaluation_lineage"), Mapping) else {}
    verdicts = cand.get("verdicts") if isinstance(cand.get("verdicts"), Mapping) else {}
    raw = cand.get("raw_measurements") if isinstance(cand.get("raw_measurements"), Mapping) else {}
    chem = cand.get("chemical_identity") if isinstance(cand.get("chemical_identity"), Mapping) else {}

    chain = _extract_lineage_chain(cand) or _extract_lineage_chain(doc)
    gen_fams = gbe.generator_families_in_lineage(chain)
    ortho = gbe.check_orthogonality(chain, evaluator_capability=cap, evaluator_family=arch_fam)

    pose_rmsd = raw.get("complex_binder_pose_rmsd_angstrom")
    if pose_rmsd is None:
        for sc in cand.get("scores") or ():
            if isinstance(sc, Mapping) and sc.get("metric") in (
                "complex_binder_pose_rmsd_angstrom",
                "pose_rmsd_angstrom",
                "design_complex_pose_rmsd_angstrom",
            ) and sc.get("value") is not None:
                pose_rmsd = sc["value"]
                break

    chem_confirmed = chem.get("confirmed")
    if chem_confirmed is None:
        cv = str(verdicts.get("chemical_identity_verdict") or "").upper()
        if cv == "PASS":
            chem_confirmed = True
        elif cv in ("FAIL", "CONTRADICTED"):
            chem_confirmed = False

    overall = str(verdicts.get("overall_verdict") or "").upper() or "UNASSESSED"
    member_id = str(cand.get("member_id") or cand.get("candidate_id") or "cand-000")
    decl_sha = _declared_struct_sha(cand)
    crit_sha = lin.get("evaluation_criteria_sha256") or doc.get("evaluation_criteria_sha256")
    ts_sha = lin.get("target_spec_sha256") or chem.get("target_spec_sha256") or doc.get("target_spec_sha256")

    return {
        "capability": cap,
        "architecture_family": arch_fam,
        "member_id": member_id,
        "sequence": cand.get("sequence"),
        "canonical_entity_key": _canonical_key(cand),
        "target_spec_sha256": ts_sha,
        "evaluation_criteria_sha256": crit_sha,
        "declared_structure_sha256": decl_sha,
        "structure_file": struct_path.name if struct_path else None,
        "structure_sha256": struct_sha,
        "overall_verdict": overall,
        "passed_all": verdicts.get("passed_all"),
        "chemical_identity_confirmed": chem_confirmed,
        "pose_rmsd_to_ref_angstrom": float(pose_rmsd) if pose_rmsd is not None else None,
        "lineage_chain": chain,
        "generator_families": gen_fams,
        "orthogonality": ortho,
    }


def _aggregate_side_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    canon_sorted = sorted(
        rows,
        key=lambda r: hashlib.sha256(json.dumps(r, sort_keys=True, default=str).encode("utf-8")).hexdigest(),
    )
    verdicts_seen = sorted({r["overall_verdict"] for r in canon_sorted})
    worst = max(
        canon_sorted,
        key=lambda r: (_VERDICT_SEVERITY.get(r["overall_verdict"], 2), r["member_id"], r.get("declared_structure_sha256") or ""),
    )
    by_conf: dict[str, set[str]] = {}
    for r in canon_sorted:
        by_conf.setdefault(str(r.get("declared_structure_sha256") or r["member_id"]), set()).add(r["overall_verdict"])
    merged = dict(worst)
    merged["row_count"] = len(canon_sorted)
    merged["verdicts_observed"] = verdicts_seen
    merged["intra_side_conflict"] = len(verdicts_seen) > 1
    merged["same_conformation_conflict"] = any(len(vs) > 1 for vs in by_conf.values())
    if any(r["chemical_identity_confirmed"] is not True for r in canon_sorted):
        merged["chemical_identity_confirmed"] = False if any(r["chemical_identity_confirmed"] is False for r in canon_sorted) else None
    if any(r["pose_rmsd_to_ref_angstrom"] is None for r in canon_sorted):
        merged["pose_rmsd_to_ref_angstrom"] = None
    if any(r["orthogonality"].get("is_cross_architecture_orthogonal") is False for r in canon_sorted):
        merged["orthogonality"] = next(r["orthogonality"] for r in canon_sorted if r["orthogonality"].get("is_cross_architecture_orthogonal") is False)
    elif any(r["orthogonality"].get("is_cross_architecture_orthogonal") is not True for r in canon_sorted):
        merged["orthogonality"] = next(r["orthogonality"] for r in canon_sorted if r["orthogonality"].get("is_cross_architecture_orthogonal") is not True)
    merged["all_declared_structure_shas"] = sorted({r["declared_structure_sha256"] for r in canon_sorted if r.get("declared_structure_sha256")})
    merged["all_criteria_shas"] = sorted({r["evaluation_criteria_sha256"] for r in canon_sorted if r.get("evaluation_criteria_sha256")})
    merged["all_target_shas"] = sorted({r["target_spec_sha256"] for r in canon_sorted if r.get("target_spec_sha256")})
    return merged


def _select_for_rmsd(bundle: gbe.EntityBundle, target_spec: dict[str, Any] | None) -> gbe.BoundSelection:
    polys = bundle.polymers()
    spec_targets: list[str] = []
    spec_binders: list[str] = []
    if isinstance(target_spec, Mapping):
        for ent in target_spec.get("entities") or ():
            if not isinstance(ent, Mapping):
                continue
            cid = str(ent.get("chain") or "").strip()
            role = str(ent.get("role") or "").strip().lower()
            if cid and any(p.auth_asym_id == cid for p in polys):
                if role in ("target", "receptor", "scaffold"):
                    spec_targets.append(cid)
                elif role in ("binder", "design"):
                    spec_binders.append(cid)
    if not spec_binders:
        non_t = [p for p in polys if p.auth_asym_id not in spec_targets]
        if non_t:
            spec_binders = [min(non_t, key=lambda p: len(p.residue_details)).auth_asym_id]
    if not spec_targets:
        spec_targets = [p.auth_asym_id for p in polys if p.auth_asym_id not in spec_binders]
    return gbe.select_bound_entities(bundle, binder_chains=spec_binders, target_chains=spec_targets)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--primary-cohort", required=True, type=Path)
    ap.add_argument("--secondary-cohort", required=True, type=Path)
    ap.add_argument("--primary-structure", default="")
    ap.add_argument("--secondary-structure", default="")
    ap.add_argument("--target-spec", default="")
    ap.add_argument("--evaluation-criteria", default="")
    ap.add_argument("--min-independent-architectures", default=2, type=int)
    ap.add_argument("--candidate-mapping", default="")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    primary_doc = json.loads(args.primary_cohort.read_text(encoding="utf-8"))
    secondary_doc = json.loads(args.secondary_cohort.read_text(encoding="utf-8"))

    ts_path = _opt_path(args.target_spec)
    target_spec: dict[str, Any] | None = None
    target_spec_file_sha: str | None = None
    if ts_path is not None:
        try:
            td = json.loads(ts_path.read_text(encoding="utf-8"))
            if isinstance(td, dict) and str(td.get("schema") or "").startswith("gx.target_spec/"):
                target_spec = td
                target_spec_file_sha = _sha256_file(ts_path)
        except Exception:
            pass

    ec_path = _opt_path(args.evaluation_criteria)
    criteria_doc: dict[str, Any] | None = None
    criteria_sha: str | None = None
    if ec_path is not None:
        try:
            cd = json.loads(ec_path.read_text(encoding="utf-8"))
            if isinstance(cd, dict):
                if str(cd.get("schema") or "").startswith("gx.evaluation_criteria/"):
                    criteria_doc = cd
                    criteria_sha = _sha256_file(ec_path)
                elif isinstance(cd.get("evaluation_criteria"), dict):
                    criteria_doc = cd["evaluation_criteria"]
                    criteria_sha = _sha256_file(ec_path)
        except Exception:
            pass

    inter_model_threshold: float | None = None
    if isinstance(criteria_doc, dict):
        dims = criteria_doc.get("dimensions") if isinstance(criteria_doc.get("dimensions"), dict) else {}
        cons_dim = dims.get("inter_model_consensus") if isinstance(dims.get("inter_model_consensus"), dict) else {}
        if cons_dim.get("max_inter_model_rmsd_angstrom") is not None:
            inter_model_threshold = float(cons_dim["max_inter_model_rmsd_angstrom"])

    p_struct_path = _opt_path(args.primary_structure)
    s_struct_path = _opt_path(args.secondary_structure)
    p_struct_ok = _is_structure_file(p_struct_path)
    s_struct_ok = _is_structure_file(s_struct_path)
    p_struct_sha = _sha256_file(p_struct_path) if (p_struct_ok and p_struct_path) else None
    s_struct_sha = _sha256_file(s_struct_path) if (s_struct_ok and s_struct_path) else None

    p_groups: dict[str, list[dict[str, Any]]] = {}
    for cand in primary_doc.get("candidates") or []:
        if isinstance(cand, dict):
            s = _extract_side_summary(primary_doc, cand, struct_path=p_struct_path if p_struct_ok else None, struct_sha=p_struct_sha)
            if s["canonical_entity_key"]:
                p_groups.setdefault(s["canonical_entity_key"], []).append(s)

    s_groups: dict[str, list[dict[str, Any]]] = {}
    for cand in secondary_doc.get("candidates") or []:
        if isinstance(cand, dict):
            s = _extract_side_summary(secondary_doc, cand, struct_path=s_struct_path if s_struct_ok else None, struct_sha=s_struct_sha)
            if s["canonical_entity_key"]:
                s_groups.setdefault(s["canonical_entity_key"], []).append(s)

    explicit_map: dict[str, str] = {}
    if args.candidate_mapping.strip():
        try:
            pm = json.loads(args.candidate_mapping)
            if isinstance(pm, dict):
                explicit_map = {str(k): str(v) for k, v in pm.items()}
        except Exception:
            pass

    paired_keys = (
        [(pk, sk) for pk, sk in sorted(explicit_map.items()) if pk in p_groups and sk in s_groups]
        if explicit_map else [(k, k) for k in sorted(set(p_groups) & set(s_groups))]
    )

    bundle_p = gbe.parse_structure(p_struct_path) if (p_struct_ok and p_struct_path) else None
    bundle_s = gbe.parse_structure(s_struct_path) if (s_struct_ok and s_struct_path) else None

    per_molecule: list[dict[str, Any]] = []
    for pk, sk in paired_keys:
        side1 = _aggregate_side_rows(p_groups[pk])
        side2 = _aggregate_side_rows(s_groups[sk])
        reasons: list[str] = []
        missing: list[str] = []

        if not (bundle_p and bundle_s):
            missing.append(f"missing_predicted_complex_coordinates(primary={p_struct_ok}, secondary={s_struct_ok})")

        if p_struct_sha and side1["all_declared_structure_shas"] and p_struct_sha not in side1["all_declared_structure_shas"]:
            reasons.append(f"primary_structure_sha_mismatch(read={p_struct_sha[:12]})")
        if s_struct_sha and side2["all_declared_structure_shas"] and s_struct_sha not in side2["all_declared_structure_shas"]:
            reasons.append(f"secondary_structure_sha_mismatch(read={s_struct_sha[:12]})")

        t1_set, t2_set = side1["all_target_shas"], side2["all_target_shas"]
        if not t1_set or not t2_set:
            missing.append(f"missing_target_spec_sha256(primary={bool(t1_set)}, secondary={bool(t2_set)})")
        elif len(t1_set) > 1 or len(t2_set) > 1 or t1_set[0] != t2_set[0]:
            reasons.append("target_spec_sha256_mismatch")
        elif target_spec_file_sha and t1_set[0] != target_spec_file_sha:
            reasons.append("target_spec_sha256_differs_from_bound_target")

        c1_set, c2_set = side1["all_criteria_shas"], side2["all_criteria_shas"]
        if len(c1_set) > 1 or len(c2_set) > 1 or (c1_set and c2_set and c1_set[0] != c2_set[0]):
            reasons.append("evaluation_criteria_sha256_mismatch")
        elif criteria_sha and ((c1_set and c1_set[0] != criteria_sha) or (c2_set and c2_set[0] != criteria_sha)):
            reasons.append("evaluation_criteria_sha256_differs_from_bound_criteria")

        if side1["intra_side_conflict"]:
            reasons.append(f"primary_side_conflicting_records({side1['verdicts_observed']})")
        if side2["intra_side_conflict"]:
            reasons.append(f"secondary_side_conflicting_records({side2['verdicts_observed']})")

        if side1["chemical_identity_confirmed"] is not True:
            missing.append(f"primary_chemical_identity_unconfirmed({side1['chemical_identity_confirmed']})")
        if side2["chemical_identity_confirmed"] is not True:
            missing.append(f"secondary_chemical_identity_unconfirmed({side2['chemical_identity_confirmed']})")

        if side1["pose_rmsd_to_ref_angstrom"] is None or side2["pose_rmsd_to_ref_angstrom"] is None:
            missing.append("missing_pose_reading")

        direct_rmsd_val: float | None = None
        rmsd_detail: dict[str, Any] | None = None
        if bundle_p and bundle_s:
            try:
                sel_p = _select_for_rmsd(bundle_p, target_spec)
                sel_s = _select_for_rmsd(bundle_s, target_spec)
                rmsd_detail = gbe.compute_receptor_aligned_rmsd(sel_p, sel_s)
                direct_rmsd_val = rmsd_detail.get("ligand_ca_rmsd_receptor_aligned_A") if isinstance(rmsd_detail, Mapping) else None
                if direct_rmsd_val is None:
                    missing.append("whole_ligand_rmsd_unassessed")
            except Exception as exc:
                missing.append(f"direct_rmsd_computation_failed({exc})")

        if direct_rmsd_val is None:
            inter_status = "UNASSESSED"
        elif inter_model_threshold is None:
            inter_status = "OBSERVED_NO_THRESHOLD"
        elif direct_rmsd_val <= inter_model_threshold:
            inter_status = "MET"
        else:
            inter_status = "UNMET"
            reasons.append(f"direct_inter_model_ligand_rmsd_exceeds_frozen_threshold({direct_rmsd_val:.4f} > {inter_model_threshold:.4f} A)")

        arch_fams = sorted({f for f in (side1["architecture_family"], side2["architecture_family"]) if f and f != "unknown"})
        o1 = side1["orthogonality"].get("is_cross_architecture_orthogonal")
        o2 = side2["orthogonality"].get("is_cross_architecture_orthogonal")
        if o1 is None or o2 is None:
            missing.append("unknown_generator_lineage_orthogonality")
        passing_fams = sorted({
            s["architecture_family"]
            for s in (side1, side2)
            if s["overall_verdict"] == "PROMOTABLE"
            and not s["intra_side_conflict"]
            and s["architecture_family"] not in ("", "unknown")
            and s["orthogonality"].get("is_cross_architecture_orthogonal") is True
        })
        unknown_evals = [lbl for lbl, s in (("primary", side1), ("secondary", side2)) if not s["architecture_family"] or s["architecture_family"] == "unknown"]
        if unknown_evals:
            missing.append(f"unknown_evaluator_architecture_family({','.join(unknown_evals)})")
        elif len(arch_fams) < args.min_independent_architectures:
            reasons.append(f"insufficient_independent_architectures({len(arch_fams)} < {args.min_independent_architectures})")
        if o1 is False and o2 is False:
            reasons.append("all_engines_same_architecture_as_generator_lineage")

        if reasons or side1["overall_verdict"] in ("CONTRADICTED", "REJECTED") or side2["overall_verdict"] in ("CONTRADICTED", "REJECTED"):
            disp, prom = "CONSENSUS_REJECTED", 0
        elif missing or side1["overall_verdict"] != "PROMOTABLE" or side2["overall_verdict"] != "PROMOTABLE":
            disp, prom = "UNASSESSED", 0
        elif inter_status == "OBSERVED_NO_THRESHOLD":
            disp, prom = "OBSERVED_NO_THRESHOLD", 0
        elif inter_status == "MET" and len(passing_fams) >= args.min_independent_architectures:
            disp, prom = "CONSENSUS_PROMOTABLE", 1
        else:
            disp, prom = "INSUFFICIENT_EVIDENCE", 0

        per_molecule.append({
            "canonical_entity_key": pk,
            "sequence": side1.get("sequence") or side2.get("sequence"),
            "direct_inter_model_ligand_rmsd_angstrom": direct_rmsd_val,
            "inter_model_rmsd_threshold_angstrom": inter_model_threshold,
            "inter_model_rmsd_status": inter_status,
            "rmsd_alignment_detail": rmsd_detail,
            "architectures_evaluated": arch_fams,
            "architectures_passing_orthogonal": passing_fams,
            "consensus_disposition": disp,
            "promotable": prom,
            "missing_requirements": sorted(set(missing)),
            "rejection_reasons": sorted(set(reasons)),
            "primary_engine": side1,
            "secondary_engine": side2,
        })

    if not per_molecule:
        top_disp, top_prom, top_rmsd, top_status, top_key = "UNASSESSED", 0, None, "UNASSESSED", None
        top_missing = ["no_paired_molecules_across_cohorts"]
    else:
        first = per_molecule[0]
        top_key = first["canonical_entity_key"]
        top_rmsd = first["direct_inter_model_ligand_rmsd_angstrom"]
        top_status = first["inter_model_rmsd_status"]
        top_missing = first["missing_requirements"]
        if any(m["promotable"] == 1 for m in per_molecule):
            top_disp, top_prom = "CONSENSUS_PROMOTABLE", 1
        elif any(m["consensus_disposition"] == "CONSENSUS_REJECTED" for m in per_molecule):
            top_disp, top_prom = "CONSENSUS_REJECTED", 0
        elif all(m["consensus_disposition"] == "UNASSESSED" for m in per_molecule):
            top_disp, top_prom = "UNASSESSED", 0
        else:
            top_disp, top_prom = first["consensus_disposition"], 0

    report = {
        "schema": "gx.eval_card_consensus/3",
        "eval_card": EVAL_CARD_ID,
        "capability": CAPABILITY,
        "operator_version": gbe.OPERATOR_VERSION,
        "canonical_entity_key": top_key,
        "primary_structure_sha256": p_struct_sha,
        "secondary_structure_sha256": s_struct_sha,
        "target_spec_sha256": target_spec_file_sha,
        "evaluation_criteria_sha256": criteria_sha,
        "direct_inter_model_ligand_rmsd_angstrom": top_rmsd,
        "inter_model_rmsd_threshold_angstrom": inter_model_threshold,
        "inter_model_rmsd_status": top_status,
        "consensus_disposition": top_disp,
        "promotable": top_prom,
        "row_order_invariant": True,
        "missing_requirements": top_missing,
        "paired_molecule_count": len(per_molecule),
        "molecules": per_molecule,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "consensus-verdict.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({
        "eval_card": EVAL_CARD_ID,
        "canonical_entity_key": top_key,
        "direct_inter_model_ligand_rmsd_angstrom": top_rmsd,
        "inter_model_rmsd_status": top_status,
        "consensus_disposition": top_disp,
        "promotable": top_prom,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
