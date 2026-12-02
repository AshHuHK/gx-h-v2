#!/usr/bin/env python3
"""Executable Eval Card #3 (@2): Authoritative direct-coordinate orthogonal consensus adjudicator.

Fixes every EC3@1 (F9) vulnerability:
1. Explicitly binds two predicted complex `.cif`/`.pdb` structures (and computes their exact SHAs),
   target receptor, candidate mapping, and frozen evaluation criteria (auto-resolved by GX admission
   binder when Lead passes just two upstream prediction cohorts/nodes).
2. Calls `gx_struct_math.receptor_aligned_ligand_rmsd` to compute direct inter-model ligand RMSD(A, B)
   in the same fixed receptor frame (det(R) = +1 Kabsch, no ligand re-fit, no free cyclic shift).
3. Uses an independent inter-model metric definition (`direct_inter_model_ligand_rmsd_angstrom`);
   NEVER borrows the old distance-to-reference spread threshold. When `evaluation_criteria` does not
   freeze `dimensions.inter_model_consensus.max_inter_model_rmsd_angstrom`, marks the metric
   `OBSERVED_NO_THRESHOLD`.
4. Strict row-order invariance: pairs candidates across cohorts by sorted `canonical_entity_key`
   (or explicit `candidate_mapping`), NEVER blindly reading `candidates[0]`.
5. Zero promotion on missing data: missing coordinates, missing pose reading, missing/unconfirmed
   `chemical_identity`, or missing/mismatched `target_spec_sha256` on EITHER side strictly yields
   `UNASSESSED` / `INSUFFICIENT_EVIDENCE` (`promotable=0`, never `0.0 A` or `CONSENSUS_PROMOTABLE`).
6. Checks full append-only `lineage_chain` via `gx_struct_math.check_orthogonality` so
   `ColabDesign -> Rosetta -> AF2` cannot pass off as independent orthogonal architecture.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any, Mapping


def _mount_gx_struct_math() -> None:
    env_dir = os.environ.get("GX_STRUCT_MATH_DIR")
    if env_dir and (Path(env_dir) / "gx_struct_math").is_dir():
        if env_dir not in sys.path:
            sys.path.insert(0, env_dir)
        return
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "gx_libs"
        if (cand / "gx_struct_math").is_dir():
            sys.path.insert(0, str(cand))
            return
    fallback = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/repo/gx-h/gx_libs")
    if (fallback / "gx_struct_math").is_dir():
        sys.path.insert(0, str(fallback))


_mount_gx_struct_math()
import gx_struct_math as sm  # noqa: E402

CAPABILITY = "eval-macrocycle-orthogonal-consensus@2"
EVAL_CARD_ID = "eval-macrocycle-orthogonal-consensus@2"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _duval_least_rotation(seq: str) -> str:
    if not seq:
        return seq
    n = len(seq)
    doubled = seq + seq
    i, j, k = 0, 1, 0
    while i < n and j < n and k < n:
        a, b = doubled[i + k], doubled[j + k]
        if a == b:
            k += 1
        elif a > b:
            i += k + 1
            if i == j:
                i += 1
            k = 0
        else:
            j += k + 1
            if i == j:
                j += 1
            k = 0
    s = min(i, j)
    return doubled[s:s + n]


def _canonical_key(cand: Mapping[str, Any]) -> str | None:
    k = cand.get("canonical_entity_key")
    if isinstance(k, str) and k.strip():
        return k.strip()
    seq = cand.get("sequence")
    if isinstance(seq, str) and seq.strip():
        chem = str(cand.get("chemistry") or "head_to_tail_amide")
        if chem == "head_to_tail_amide":
            return f"head_tail:{_duval_least_rotation(seq.strip())}"
        return f"{chem}:{seq.strip()}"
    return None


def _is_structure_file(path: Path | None) -> bool:
    if path is None or not path.is_file():
        return False
    low = path.name.lower()
    if low.endswith((".cif", ".mmcif", ".pdb")):
        return True
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:512]
        return "_atom_site." in head or head.lstrip().startswith(("data_", "ATOM  ", "HETATM", "HEADER"))
    except Exception:
        return False


def _extract_side_summary(
    cohort: Mapping[str, Any],
    cand: Mapping[str, Any],
    *,
    struct_path: Path | None,
    struct_sha: str | None,
) -> dict[str, Any]:
    pb = cohort.get("produced_by") if isinstance(cohort.get("produced_by"), Mapping) else {}
    cap = str(pb.get("capability") or "")
    model_id = pb.get("model_identity") if isinstance(pb.get("model_identity"), Mapping) else {}
    arch_fam, _ = sm.infer_architecture_family(cap, model_id)
    lineage = sm.extract_lineage_chain(cand) or sm.extract_lineage_chain(cohort)
    ortho = sm.check_orthogonality(lineage, evaluator_capability=cap, evaluator_family=arch_fam)

    lin = cand.get("evaluation_lineage") if isinstance(cand.get("evaluation_lineage"), Mapping) else {}
    verdicts = cand.get("verdicts") if isinstance(cand.get("verdicts"), Mapping) else {}
    raw = cand.get("raw_measurements") if isinstance(cand.get("raw_measurements"), Mapping) else {}
    chem = cand.get("chemical_identity") if isinstance(cand.get("chemical_identity"), Mapping) else None

    # Strict chemical identity check: missing chemical_identity is NEVER assumed confirmed=True!
    chem_confirmed: bool | None = None
    proxy_subs = 0
    if isinstance(chem, Mapping):
        if "confirmed" in chem and chem["confirmed"] is not None:
            chem_confirmed = bool(chem["confirmed"])
        proxy_subs = int(chem.get("proxy_substitution_count") or 0)
        if proxy_subs > 0 or chem.get("same_sequence_entity_collision") is True or chem.get("receptor_present") is False:
            chem_confirmed = False
    elif "chemical_identity_confirmed_flag" in raw and raw["chemical_identity_confirmed_flag"] is not None:
        chem_confirmed = bool(float(raw["chemical_identity_confirmed_flag"]) > 0)
        proxy_subs = int(float(raw.get("proxy_substitution_count") or 0))
        if proxy_subs > 0:
            chem_confirmed = False

    pose_rmsd = raw.get("pose_rmsd_angstrom")
    if pose_rmsd is None:
        pose_rmsd = raw.get("receptor_aligned_ligand_rmsd_angstrom")
    if pose_rmsd is None:
        pose_rmsd = raw.get("ligand_rmsd_angstrom")
    if pose_rmsd is None:
        for sc in cand.get("scores") or ():
            if isinstance(sc, Mapping) and sc.get("metric") in ("pose_rmsd_angstrom", "ligand_rmsd_angstrom"):
                pose_rmsd = sc.get("value")
                break

    target_sha = lin.get("target_spec_sha256")
    if not isinstance(target_sha, str) or len(target_sha) != 64:
        target_sha = None

    overall = str(verdicts.get("overall_verdict") or "").upper() or None
    return {
        "capability": cap,
        "architecture_family": arch_fam,
        "canonical_entity_key": _canonical_key(cand),
        "member_id": cand.get("member_id") or cand.get("candidate_id"),
        "sequence": cand.get("sequence"),
        "target_spec_sha256": target_sha,
        "evaluation_criteria_sha256": lin.get("evaluation_criteria_sha256"),
        "overall_verdict": overall,
        "pose_rmsd_to_ref_angstrom": float(pose_rmsd) if isinstance(pose_rmsd, (int, float)) else None,
        "chemical_identity_confirmed": chem_confirmed,
        "proxy_substitution_count": proxy_subs,
        "structure_present": _is_structure_file(struct_path),
        "structure_sha256": struct_sha,
        "lineage_chain": lineage,
        "orthogonality": ortho,
    }


def _find_chains(struct: sm.ParsedStructure, target_spec: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    locked = []
    if isinstance(target_spec, Mapping):
        for ent in target_spec.get("entities") or ():
            if isinstance(ent, Mapping) and ent.get("role") in ("target", "receptor"):
                ch = str(ent.get("chain") or "")
                if ch and struct.chain(ch) is not None:
                    locked.append(struct.chain(ch).chain_id)  # type: ignore[union-attr]
    if len(struct.chains) < 2:
        return (locked[0] if locked else None), None
    rec = locked[0] if locked else max(struct.chains.values(), key=lambda c: c.length).chain_id
    others = [c for cid, c in struct.chains.items() if cid != rec]
    lig = min(others, key=lambda c: c.length).chain_id if others else None
    return rec, lig


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--primary-cohort", required=True, type=Path)
    ap.add_argument("--secondary-cohort", required=True, type=Path)
    ap.add_argument("--primary-structure", required=True, type=Path)
    ap.add_argument("--secondary-structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--evaluation-criteria", required=True, type=Path)
    ap.add_argument("--min-independent-architectures", default=2, type=int)
    ap.add_argument("--candidate-mapping", default="")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    primary_doc = json.loads(args.primary_cohort.read_text(encoding="utf-8"))
    secondary_doc = json.loads(args.secondary_cohort.read_text(encoding="utf-8"))

    target_spec: dict[str, Any] | None = None
    target_spec_file_sha: str | None = None
    if args.target_spec.is_file():
        try:
            td = json.loads(args.target_spec.read_text(encoding="utf-8"))
            if isinstance(td, dict) and str(td.get("schema") or "").startswith("gx.target_spec/"):
                target_spec = td
                target_spec_file_sha = sha256_file(args.target_spec)
        except Exception:
            pass

    criteria_doc: dict[str, Any] | None = None
    criteria_sha: str | None = None
    if args.evaluation_criteria.is_file():
        try:
            cd = json.loads(args.evaluation_criteria.read_text(encoding="utf-8"))
            if isinstance(cd, dict):
                if str(cd.get("schema") or "").startswith("gx.evaluation_criteria/"):
                    criteria_doc = cd
                    criteria_sha = sha256_file(args.evaluation_criteria)
                elif isinstance(cd.get("evaluation_criteria"), dict):
                    criteria_doc = cd["evaluation_criteria"]
                    criteria_sha = sha256_file(args.evaluation_criteria)
        except Exception:
            pass

    # Extract ONLY an explicit frozen inter-model consensus threshold (NEVER borrow reference-spread cutoff!)
    inter_model_threshold: float | None = None
    if isinstance(criteria_doc, dict):
        dims = criteria_doc.get("dimensions") if isinstance(criteria_doc.get("dimensions"), dict) else {}
        cons_dim = dims.get("inter_model_consensus") if isinstance(dims.get("inter_model_consensus"), dict) else {}
        if cons_dim.get("max_inter_model_rmsd_angstrom") is not None:
            inter_model_threshold = float(cons_dim["max_inter_model_rmsd_angstrom"])

    p_struct_ok = _is_structure_file(args.primary_structure)
    s_struct_ok = _is_structure_file(args.secondary_structure)
    p_struct_sha = sha256_file(args.primary_structure) if p_struct_ok else None
    s_struct_sha = sha256_file(args.secondary_structure) if s_struct_ok else None

    # Build row-order-invariant canonical_entity_key maps for both cohorts
    p_map: dict[str, dict[str, Any]] = {}
    for cand in primary_doc.get("candidates") or []:
        if isinstance(cand, dict):
            k = _canonical_key(cand)
            if k:
                p_map[k] = cand
    s_map: dict[str, dict[str, Any]] = {}
    for cand in secondary_doc.get("candidates") or []:
        if isinstance(cand, dict):
            k = _canonical_key(cand)
            if k:
                s_map[k] = cand

    explicit_map: dict[str, str] = {}
    if args.candidate_mapping.strip():
        try:
            parsed_map = json.loads(args.candidate_mapping)
            if isinstance(parsed_map, dict):
                explicit_map = {str(k): str(v) for k, v in parsed_map.items()}
        except Exception:
            pass

    # Pair keys deterministically (100% invariant to candidate row order!)
    paired_keys: list[tuple[str, str]] = []
    if explicit_map:
        for pk, sk in sorted(explicit_map.items()):
            if pk in p_map and sk in s_map:
                paired_keys.append((pk, sk))
    else:
        for k in sorted(set(p_map) & set(s_map)):
            paired_keys.append((k, k))

    # Pre-parse predicted structures if present
    parsed_p: sm.ParsedStructure | None = sm.parse_structure_file(args.primary_structure) if p_struct_ok else None
    parsed_s: sm.ParsedStructure | None = sm.parse_structure_file(args.secondary_structure) if s_struct_ok else None

    per_molecule: list[dict[str, Any]] = []
    for pk, sk in paired_keys:
        c1 = p_map[pk]
        c2 = s_map[sk]
        side1 = _extract_side_summary(primary_doc, c1, struct_path=args.primary_structure if p_struct_ok else None, struct_sha=p_struct_sha)
        side2 = _extract_side_summary(secondary_doc, c2, struct_path=args.secondary_structure if s_struct_ok else None, struct_sha=s_struct_sha)

        reasons: list[str] = []
        missing_requirements: list[str] = []

        # 1. Missing coordinates check
        if not (parsed_p and parsed_s):
            missing_requirements.append(
                f"missing_predicted_complex_coordinates(primary={p_struct_ok}, secondary={s_struct_ok})"
            )

        # 2. Target SHA presence & equality check
        t1 = side1["target_spec_sha256"]
        t2 = side2["target_spec_sha256"]
        if not t1 or not t2:
            missing_requirements.append(f"missing_target_spec_sha256(primary={t1 is not None}, secondary={t2 is not None})")
        elif t1 != t2:
            reasons.append(f"target_spec_sha256_mismatch({t1[:12]} != {t2[:12]})")
        elif target_spec_file_sha and t1 != target_spec_file_sha:
            reasons.append(f"target_spec_sha256_differs_from_bound_target({t1[:12]} != {target_spec_file_sha[:12]})")

        # 3. Chemical identity confirmation check on BOTH sides (never default missing -> True!)
        if side1["chemical_identity_confirmed"] is not True:
            missing_requirements.append(f"primary_chemical_identity_unconfirmed({side1['chemical_identity_confirmed']})")
        if side2["chemical_identity_confirmed"] is not True:
            missing_requirements.append(f"secondary_chemical_identity_unconfirmed({side2['chemical_identity_confirmed']})")

        # 4. Pose reading check on BOTH sides
        if side1["pose_rmsd_to_ref_angstrom"] is None or side2["pose_rmsd_to_ref_angstrom"] is None:
            missing_requirements.append(
                f"missing_pose_reading(primary={side1['pose_rmsd_to_ref_angstrom'] is not None}, "
                f"secondary={side2['pose_rmsd_to_ref_angstrom'] is not None})"
            )

        # 5. Direct receptor-aligned inter-model ligand RMSD(A, B) via gx_struct_math
        direct_rmsd_val: float | None = None
        rmsd_detail: dict[str, Any] | None = None
        if parsed_p and parsed_s:
            rec_a, lig_a = _find_chains(parsed_p, target_spec)
            rec_b, lig_b = _find_chains(parsed_s, target_spec)
            if rec_a and lig_a and rec_b and lig_b:
                try:
                    # Only compute direct RMSD when the two bound structures match this molecule's sequence
                    ch_a = parsed_p.chain(lig_a)
                    ch_b = parsed_s.chain(lig_b)
                    seq_expected = side1.get("sequence") or side2.get("sequence")
                    if (
                        ch_a is not None
                        and ch_b is not None
                        and ch_a.sequence == ch_b.sequence
                        and (not seq_expected or ch_a.sequence == seq_expected)
                    ):
                        rmsd_detail = sm.receptor_aligned_ligand_rmsd(
                            parsed_p,
                            parsed_s,
                            receptor_chain_a=rec_a,
                            receptor_chain_b=rec_b,
                            ligand_chain_a=lig_a,
                            ligand_chain_b=lig_b,
                        )
                        direct_rmsd_val = round(float(rmsd_detail["ligand_rmsd_angstrom"]), 4)
                    else:
                        missing_requirements.append("bound_structure_sequence_does_not_match_candidate")
                except Exception as exc:
                    missing_requirements.append(f"direct_rmsd_computation_failed({exc})")
            else:
                missing_requirements.append("missing_receptor_or_ligand_chain_in_predicted_structure")

        # 6. Independent threshold status (NEVER borrow reference-spread cutoff!)
        if direct_rmsd_val is None:
            inter_model_rmsd_status = "UNASSESSED"
        elif inter_model_threshold is None:
            inter_model_rmsd_status = "OBSERVED_NO_THRESHOLD"
        elif direct_rmsd_val <= inter_model_threshold:
            inter_model_rmsd_status = "MET"
        else:
            inter_model_rmsd_status = "UNMET"
            reasons.append(
                f"direct_inter_model_ligand_rmsd_exceeds_frozen_threshold({direct_rmsd_val:.4f} > {inter_model_threshold:.4f} A)"
            )

        # 7. Independent orthogonal architectures (using full lineage_chain!)
        arch_fams = sorted({f for f in (side1["architecture_family"], side2["architecture_family"]) if f and f != "unknown"})
        passing_fams = sorted({
            s["architecture_family"]
            for s in (side1, side2)
            if s["overall_verdict"] == "PROMOTABLE"
            and s["architecture_family"] not in ("", "unknown")
            and s["orthogonality"]["is_cross_architecture_orthogonal"] is not False
        })
        if len(arch_fams) < args.min_independent_architectures:
            reasons.append(f"insufficient_independent_architectures({len(arch_fams)} < {args.min_independent_architectures})")
        if side1["orthogonality"]["is_cross_architecture_orthogonal"] is False and side2["orthogonality"]["is_cross_architecture_orthogonal"] is False:
            reasons.append("all_engines_same_architecture_as_generator_lineage")

        # Final disposition per molecule
        if missing_requirements:
            disp = "UNASSESSED"
            promotable = 0
        elif reasons or side1["overall_verdict"] != "PROMOTABLE" or side2["overall_verdict"] != "PROMOTABLE":
            disp = "CONSENSUS_REJECTED"
            promotable = 0
        elif inter_model_rmsd_status == "OBSERVED_NO_THRESHOLD":
            disp = "OBSERVED_NO_THRESHOLD"
            promotable = 0
        elif inter_model_rmsd_status == "MET" and len(passing_fams) >= args.min_independent_architectures:
            disp = "CONSENSUS_PROMOTABLE"
            promotable = 1
        else:
            disp = "INSUFFICIENT_EVIDENCE"
            promotable = 0

        per_molecule.append({
            "canonical_entity_key": pk,
            "sequence": side1.get("sequence") or side2.get("sequence"),
            "direct_inter_model_ligand_rmsd_angstrom": direct_rmsd_val,
            "inter_model_rmsd_threshold_angstrom": inter_model_threshold,
            "inter_model_rmsd_status": inter_model_rmsd_status,
            "rmsd_alignment_detail": rmsd_detail,
            "architectures_evaluated": arch_fams,
            "architectures_passing_orthogonal": passing_fams,
            "consensus_disposition": disp,
            "promotable": promotable,
            "missing_requirements": missing_requirements,
            "rejection_reasons": reasons,
            "primary_engine": side1,
            "secondary_engine": side2,
        })

    # Overall summary across paired molecules (100% deterministic & row-order invariant!)
    if not per_molecule:
        top_disp = "UNASSESSED"
        top_prom = 0
        top_rmsd = None
        top_status = "UNASSESSED"
        top_key = None
        top_missing = ["no_paired_molecules_across_cohorts"]
    else:
        # Select primary summary deterministically by sorted canonical_entity_key
        first = per_molecule[0]
        top_key = first["canonical_entity_key"]
        top_rmsd = first["direct_inter_model_ligand_rmsd_angstrom"]
        top_status = first["inter_model_rmsd_status"]
        top_missing = first["missing_requirements"]
        if any(m["promotable"] == 1 for m in per_molecule):
            top_disp = "CONSENSUS_PROMOTABLE"
            top_prom = 1
        elif all(m["consensus_disposition"] == "UNASSESSED" for m in per_molecule):
            top_disp = "UNASSESSED"
            top_prom = 0
        elif any(m["consensus_disposition"] == "CONSENSUS_REJECTED" for m in per_molecule):
            top_disp = "CONSENSUS_REJECTED"
            top_prom = 0
        else:
            top_disp = first["consensus_disposition"]
            top_prom = 0

    report = {
        "schema": "gx.eval_card_consensus/2",
        "eval_card": EVAL_CARD_ID,
        "capability": CAPABILITY,
        "operator_version": sm.OPERATOR_VERSION,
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
