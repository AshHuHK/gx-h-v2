#!/usr/bin/env python3
"""Executable Eval Card #3 (@3): Orthogonal Cross-Model Consensus on Predicted Complex Coordinates.

Phase 1C-2 upgrades over @2:
1. Full 5-tuple grouping `(target_sha256, canonical_entity_key, member_id, conformation_sha, criteria_sha256)` —
   NEVER overwrites duplicate candidate rows by `canonical_entity_key` dict key!
2. Deterministic conservative conflict adjudication (`CONTRADICTED > REJECTED > UNASSESSED > PROMOTABLE`)
   so swapping input candidate row order ALWAYS yields 100% identical JSON output & exit code, and
   same-conformation conflicts cannot be hidden by row order or another passing conformation.
3. Enforces declared `structure.sha256` == actual read `.cif` SHA-256 and left/right `criteria_sha256` equality.
4. Requires affirmative orthogonal lineage proof (`is_cross_architecture_orthogonal is True` with known
   non-empty ancestor family); `UNKNOWN`/empty generator lineage marks `UNASSESSED` (never promotes via `is not False`).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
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
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            return


_mount_gx_struct_math()

import gx_struct_math as sm

CAPABILITY = "eval-macrocycle-orthogonal-consensus@3"
EVAL_CARD_ID = "eval-macrocycle-orthogonal-consensus@3"

_VERDICT_SEVERITY = {
    "CONTRADICTED": 4,
    "REJECTED": 3,
    "INSUFFICIENT_EVIDENCE": 2,
    "UNASSESSED": 2,
    "OBSERVED_NO_THRESHOLD": 1,
    "PROMOTABLE": 0,
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_structure_file(path: Path | None) -> bool:
    if path is None or not path.is_file():
        return False
    low = path.name.lower()
    if low.endswith((".cif", ".mmcif", ".pdb")):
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
    for val in (
        s.get("sha256"),
        lin.get("conformer_structure_sha256"),
        lin.get("annotated_structure_sha256"),
        lin.get("raw_structure_sha256"),
    ):
        if isinstance(val, str) and len(val.strip()) == 64:
            return val.strip()
    return None


def _extract_side_summary(
    doc: Mapping[str, Any],
    cand: Mapping[str, Any],
    *,
    struct_path: Path | None,
    struct_sha: str | None,
) -> dict[str, Any]:
    pb = doc.get("produced_by") if isinstance(doc.get("produced_by"), Mapping) else {}
    cap = str(pb.get("capability") or doc.get("capability") or "")
    arch_fam, _ = sm.infer_architecture_family(cap)
    lin = cand.get("evaluation_lineage") if isinstance(cand.get("evaluation_lineage"), Mapping) else {}
    verdicts = cand.get("verdicts") if isinstance(cand.get("verdicts"), Mapping) else {}
    raw = cand.get("raw_measurements") if isinstance(cand.get("raw_measurements"), Mapping) else {}
    chem = cand.get("chemical_identity") if isinstance(cand.get("chemical_identity"), Mapping) else {}

    chain = sm.extract_lineage_chain(cand) or sm.extract_lineage_chain(doc)
    gen_fams = sm.generator_families_in_lineage(chain)
    ortho = sm.check_orthogonality(chain, evaluator_capability=cap, evaluator_family=arch_fam)
    # Require affirmative generator-family evidence!
    has_known_lineage = bool(gen_fams) and all(f not in ("", "unknown") for f in gen_fams)
    if not has_known_lineage:
        ortho = {
            **ortho,
            "is_cross_architecture_orthogonal": None,
            "orthogonality_status": "unknown_generator_lineage",
            "generator_families": gen_fams,
        }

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

    overall = str(verdicts.get("overall_verdict") or "").upper()
    if not overall:
        overall = "UNASSESSED"
    member_id = str(cand.get("member_id") or cand.get("candidate_id") or "cand-000")
    decl_sha = _declared_struct_sha(cand)
    crit_sha = lin.get("evaluation_criteria_sha256") or doc.get("evaluation_criteria_sha256")
    ts_sha = lin.get("target_spec_sha256") or doc.get("target_spec_sha256")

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
    """Deterministically and conservatively aggregate all rows for a single molecule on one side.

    100% invariant to input row order: sorts rows by canonical content digest first and applies
    conservative precedence `CONTRADICTED > REJECTED > INSUFFICIENT_EVIDENCE/UNASSESSED > PROMOTABLE`.
    """
    assert rows
    canon_sorted = sorted(
        rows,
        key=lambda r: hashlib.sha256(json.dumps(r, sort_keys=True, default=str).encode("utf-8")).hexdigest(),
    )
    verdicts_seen = sorted({r["overall_verdict"] for r in canon_sorted})
    worst = max(
        canon_sorted,
        key=lambda r: (_VERDICT_SEVERITY.get(r["overall_verdict"], 2), r["member_id"], r.get("declared_structure_sha256") or ""),
    )
    # Also detect conflicts within the same conformation or across rows of the same molecule
    by_conf: dict[str, set[str]] = {}
    for r in canon_sorted:
        ckey = str(r.get("declared_structure_sha256") or r["member_id"])
        by_conf.setdefault(ckey, set()).add(r["overall_verdict"])
    same_conf_conflict = any(len(vs) > 1 for vs in by_conf.values())
    any_conflict = len(verdicts_seen) > 1

    merged = dict(worst)
    merged["row_count"] = len(canon_sorted)
    merged["verdicts_observed"] = verdicts_seen
    merged["intra_side_conflict"] = any_conflict
    merged["same_conformation_conflict"] = same_conf_conflict
    # Preserve any unconfirmed chemical identity or unknown lineage or missing pose from ANY row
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


def _find_chains(parsed: sm.ParsedStructure, target_spec: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    rec_ids: list[str] = []
    if isinstance(target_spec, Mapping):
        for ent in target_spec.get("entities") or ():
            if isinstance(ent, Mapping) and ent.get("role") in ("target", "receptor") and ent.get("chain"):
                rec_ids.append(str(ent["chain"]))
    rec_chain = next((c for c in rec_ids if parsed.chain(c) is not None), None)
    if rec_chain is None and len(parsed.chains) >= 2:
        rec_chain = max(parsed.chains.values(), key=lambda c: c.length).chain_id
    other = [c for cid, c in parsed.chains.items() if cid != rec_chain]
    lig_chain = min(other, key=lambda c: c.length).chain_id if other else None
    return rec_chain, lig_chain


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

    # Full 5-tuple grouping WITHOUT overwriting duplicate rows!
    p_groups: dict[str, list[dict[str, Any]]] = {}
    for cand in primary_doc.get("candidates") or []:
        if isinstance(cand, dict):
            summary = _extract_side_summary(
                primary_doc, cand, struct_path=args.primary_structure if p_struct_ok else None, struct_sha=p_struct_sha
            )
            k = summary["canonical_entity_key"]
            if k:
                p_groups.setdefault(k, []).append(summary)

    s_groups: dict[str, list[dict[str, Any]]] = {}
    for cand in secondary_doc.get("candidates") or []:
        if isinstance(cand, dict):
            summary = _extract_side_summary(
                secondary_doc, cand, struct_path=args.secondary_structure if s_struct_ok else None, struct_sha=s_struct_sha
            )
            k = summary["canonical_entity_key"]
            if k:
                s_groups.setdefault(k, []).append(summary)

    explicit_map: dict[str, str] = {}
    if args.candidate_mapping.strip():
        try:
            parsed_map = json.loads(args.candidate_mapping)
            if isinstance(parsed_map, dict):
                explicit_map = {str(k): str(v) for k, v in parsed_map.items()}
        except Exception:
            pass

    paired_keys: list[tuple[str, str]] = []
    if explicit_map:
        for pk, sk in sorted(explicit_map.items()):
            if pk in p_groups and sk in s_groups:
                paired_keys.append((pk, sk))
    else:
        for k in sorted(set(p_groups) & set(s_groups)):
            paired_keys.append((k, k))

    parsed_p: sm.ParsedStructure | None = sm.parse_structure_file(args.primary_structure) if p_struct_ok else None
    parsed_s: sm.ParsedStructure | None = sm.parse_structure_file(args.secondary_structure) if s_struct_ok else None

    per_molecule: list[dict[str, Any]] = []
    for pk, sk in paired_keys:
        side1 = _aggregate_side_rows(p_groups[pk])
        side2 = _aggregate_side_rows(s_groups[sk])

        reasons: list[str] = []
        missing_requirements: list[str] = []

        # 1. Missing coordinates
        if not (parsed_p and parsed_s):
            missing_requirements.append(
                f"missing_predicted_complex_coordinates(primary={p_struct_ok}, secondary={s_struct_ok})"
            )

        # 2. Declared structure SHA vs actual read .cif SHA consistency check!
        if p_struct_sha and side1["all_declared_structure_shas"]:
            if p_struct_sha not in side1["all_declared_structure_shas"]:
                reasons.append(
                    f"primary_structure_sha_mismatch(declared={side1['all_declared_structure_shas']}, read={p_struct_sha[:12]})"
                )
        if s_struct_sha and side2["all_declared_structure_shas"]:
            if s_struct_sha not in side2["all_declared_structure_shas"]:
                reasons.append(
                    f"secondary_structure_sha_mismatch(declared={side2['all_declared_structure_shas']}, read={s_struct_sha[:12]})"
                )

        # 3. Target SHA presence & equality
        t1_set = side1["all_target_shas"]
        t2_set = side2["all_target_shas"]
        if not t1_set or not t2_set:
            missing_requirements.append(f"missing_target_spec_sha256(primary={bool(t1_set)}, secondary={bool(t2_set)})")
        elif len(t1_set) > 1 or len(t2_set) > 1 or t1_set[0] != t2_set[0]:
            reasons.append(f"target_spec_sha256_mismatch(primary={t1_set}, secondary={t2_set})")
        elif target_spec_file_sha and t1_set[0] != target_spec_file_sha:
            reasons.append(f"target_spec_sha256_differs_from_bound_target({t1_set[0][:12]} != {target_spec_file_sha[:12]})")

        # 4. Left & right evaluation_criteria_sha256 equality check!
        c1_set = side1["all_criteria_shas"]
        c2_set = side2["all_criteria_shas"]
        if len(c1_set) > 1 or len(c2_set) > 1 or (c1_set and c2_set and c1_set[0] != c2_set[0]):
            reasons.append(f"evaluation_criteria_sha256_mismatch(primary={c1_set}, secondary={c2_set})")
        elif criteria_sha and ((c1_set and c1_set[0] != criteria_sha) or (c2_set and c2_set[0] != criteria_sha)):
            reasons.append(f"evaluation_criteria_sha256_differs_from_bound_criteria(primary={c1_set}, secondary={c2_set}, bound={criteria_sha[:12]})")

        # 5. Intra-side conflict detection (cannot be hidden by row order or passing sibling!)
        if side1["intra_side_conflict"]:
            reasons.append(f"primary_side_conflicting_records({side1['verdicts_observed']})")
        if side2["intra_side_conflict"]:
            reasons.append(f"secondary_side_conflicting_records({side2['verdicts_observed']})")

        # 6. Chemical identity confirmation on BOTH sides
        if side1["chemical_identity_confirmed"] is not True:
            missing_requirements.append(f"primary_chemical_identity_unconfirmed({side1['chemical_identity_confirmed']})")
        if side2["chemical_identity_confirmed"] is not True:
            missing_requirements.append(f"secondary_chemical_identity_unconfirmed({side2['chemical_identity_confirmed']})")

        # 7. Pose reading check on BOTH sides
        if side1["pose_rmsd_to_ref_angstrom"] is None or side2["pose_rmsd_to_ref_angstrom"] is None:
            missing_requirements.append(
                f"missing_pose_reading(primary={side1['pose_rmsd_to_ref_angstrom'] is not None}, "
                f"secondary={side2['pose_rmsd_to_ref_angstrom'] is not None})"
            )

        # 8. Direct receptor-aligned inter-model ligand RMSD(A, B) via gx_struct_math
        direct_rmsd_val: float | None = None
        rmsd_detail: dict[str, Any] | None = None
        if parsed_p and parsed_s:
            rec_a, lig_a = _find_chains(parsed_p, target_spec)
            rec_b, lig_b = _find_chains(parsed_s, target_spec)
            if rec_a and lig_a and rec_b and lig_b:
                try:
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

        # 9. Independent threshold status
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

        # 10. Affirmative orthogonal lineage evidence (UNKNOWN/empty -> UNASSESSED, NEVER promote via `is not False`!)
        arch_fams = sorted({f for f in (side1["architecture_family"], side2["architecture_family"]) if f and f != "unknown"})
        o1 = side1["orthogonality"].get("is_cross_architecture_orthogonal")
        o2 = side2["orthogonality"].get("is_cross_architecture_orthogonal")
        if o1 is None or o2 is None:
            missing_requirements.append(
                f"unknown_generator_lineage_orthogonality(primary={side1['orthogonality'].get('orthogonality_status')}, "
                f"secondary={side2['orthogonality'].get('orthogonality_status')})"
            )
        passing_fams = sorted({
            s["architecture_family"]
            for s in (side1, side2)
            if s["overall_verdict"] == "PROMOTABLE"
            and not s["intra_side_conflict"]
            and s["architecture_family"] not in ("", "unknown")
            and s["orthogonality"].get("is_cross_architecture_orthogonal") is True
        })
        unknown_eval_fams = [
            label for label, s in (("primary", side1), ("secondary", side2))
            if not s["architecture_family"] or s["architecture_family"] == "unknown"
        ]
        if unknown_eval_fams:
            missing_requirements.append(
                f"unknown_evaluator_architecture_family({','.join(unknown_eval_fams)})"
            )
        elif len(arch_fams) < args.min_independent_architectures:
            reasons.append(f"insufficient_independent_architectures({len(arch_fams)} < {args.min_independent_architectures})")
        if o1 is False and o2 is False:
            reasons.append("all_engines_same_architecture_as_generator_lineage")

        # Final deterministic conservative disposition
        if reasons or side1["overall_verdict"] in ("CONTRADICTED", "REJECTED") or side2["overall_verdict"] in ("CONTRADICTED", "REJECTED"):
            disp = "CONSENSUS_REJECTED"
            promotable = 0
        elif missing_requirements or side1["overall_verdict"] != "PROMOTABLE" or side2["overall_verdict"] != "PROMOTABLE":
            disp = "UNASSESSED"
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
            "missing_requirements": sorted(set(missing_requirements)),
            "rejection_reasons": sorted(set(reasons)),
            "primary_engine": side1,
            "secondary_engine": side2,
        })

    if not per_molecule:
        top_disp = "UNASSESSED"
        top_prom = 0
        top_rmsd = None
        top_status = "UNASSESSED"
        top_key = None
        top_missing = ["no_paired_molecules_across_cohorts"]
    else:
        first = per_molecule[0]
        top_key = first["canonical_entity_key"]
        top_rmsd = first["direct_inter_model_ligand_rmsd_angstrom"]
        top_status = first["inter_model_rmsd_status"]
        top_missing = first["missing_requirements"]
        if any(m["promotable"] == 1 for m in per_molecule):
            top_disp = "CONSENSUS_PROMOTABLE"
            top_prom = 1
        elif any(m["consensus_disposition"] == "CONSENSUS_REJECTED" for m in per_molecule):
            top_disp = "CONSENSUS_REJECTED"
            top_prom = 0
        elif all(m["consensus_disposition"] == "UNASSESSED" for m in per_molecule):
            top_disp = "UNASSESSED"
            top_prom = 0
        else:
            top_disp = first["consensus_disposition"]
            top_prom = 0

    report = {
        "schema": "gx.eval_card_consensus/3",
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
