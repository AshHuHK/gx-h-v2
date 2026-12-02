#!/usr/bin/env python3
"""Executable Eval Card #2: AF2-cyclic macrocycle refolding gate evaluator (eval-macrocycle-af2-cyclic-refold@1).

Audits an af2-macrocycle-cofold-eval@1 candidate-cohort.json against literature-grounded
AF2-cyclic macrocycle thresholds (RFpeptides PMC12643943, AfCycDesign PMC12095755,
BindCraft peptide_filters.json) with strict vs standard tiers and anti-circular-validation awareness.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

CAPABILITY = "eval-macrocycle-af2-cyclic-refold@1"
EVAL_CARD_ID = "eval-macrocycle-af2-cyclic-refold@1"

TIERS = {
    "strict": {
        "min_binder_plddt": 85.0,
        "min_iptm": 0.80,
        "max_ipae_angstrom": 5.0,
        "max_binder_rmsd_angstrom": 1.5,
        "max_pose_rmsd_angstrom": 2.0,
        "max_circular_shift_rmsd_angstrom": 1.5,
        "closure_range_angstrom": [1.15, 1.80],
    },
    "standard": {
        "min_binder_plddt": 80.0,
        "min_iptm": 0.65,
        "max_ipae_angstrom": 10.0,
        "max_binder_rmsd_angstrom": 2.0,
        "max_pose_rmsd_angstrom": 2.5,
        "max_circular_shift_rmsd_angstrom": 2.0,
        "closure_range_angstrom": [1.15, 1.80],
    },
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--af2-cohort", required=True, type=Path)
    ap.add_argument("--evaluation-criteria", required=True, type=Path)
    ap.add_argument("--tier", required=True, choices=("standard", "strict"))
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    cohort = json.loads(args.af2_cohort.read_text(encoding="utf-8"))
    if not str(cohort.get("schema") or "").startswith("gx.candidate_cohort/"):
        print("REFUSED: --af2-cohort must be a gx.candidate_cohort/* artifact", file=sys.stderr)
        return 2
    produced_by = cohort.get("produced_by") or {}
    cap = str(produced_by.get("capability") or "")
    if "af2-macrocycle" not in cap and "colabfold" not in cap:
        print(f"REFUSED: {EVAL_CARD_ID} expects an AF2-cyclic cohort, got {cap!r}", file=sys.stderr)
        return 2

    cands = cohort.get("candidates") or []
    if not cands:
        print("REFUSED: af2-cohort contains 0 candidates", file=sys.stderr)
        return 2

    # Allow frozen evaluation_criteria.confidence_gates to override tier thresholds when provided
    thresholds = dict(TIERS[args.tier])
    ec_sha = None
    if args.evaluation_criteria.is_file() and sha256_file(args.evaluation_criteria) != sha256_file(args.af2_cohort):
        ec = json.loads(args.evaluation_criteria.read_text(encoding="utf-8"))
        if str(ec.get("schema") or "").startswith("gx.evaluation_criteria/"):
            ec_sha = sha256_file(args.evaluation_criteria)
            cg = ec.get("confidence_gates")
            if isinstance(cg, dict):
                for k in ("min_binder_plddt", "min_iptm", "max_ipae_angstrom", "max_binder_rmsd_angstrom"):
                    if k in cg and cg[k] is not None:
                        thresholds[k] = float(cg[k])
            elif isinstance(cg, list):
                metric_to_key = {
                    "binder_mean_plddt": "min_binder_plddt",
                    "iptm": "min_iptm",
                    "mean_ipae_angstrom": "max_ipae_angstrom",
                    "binder_backbone_rmsd_angstrom": "max_binder_rmsd_angstrom",
                }
                for gate in cg:
                    if isinstance(gate, dict) and gate.get("metric") in metric_to_key and gate.get("threshold") is not None:
                        thresholds[metric_to_key[gate["metric"]]] = float(gate["threshold"])
            pose_d = (ec.get("dimensions") or {}).get("pose_preservation") or {}
            if pose_d.get("max_pose_rmsd_angstrom") is not None:
                thresholds["max_pose_rmsd_angstrom"] = float(pose_d["max_pose_rmsd_angstrom"])

    cand = cands[0]
    raw = cand.get("raw_measurements") or {}
    verdicts = cand.get("verdicts") or {}
    model_id = produced_by.get("model_identity") or {}
    mode = str(model_id.get("mode") or ("complex" if raw.get("iptm") is not None else "monomer"))

    checks: list[dict[str, Any]] = []
    failures: list[str] = []
    insuff: list[str] = []

    def add_check(name: str, measured: Any, threshold: Any, passed: bool, severity: str = "fail", note: str = ""):
        checks.append({"metric": name, "measured": measured, "threshold": threshold, "passed": passed, "severity": severity, "note": note})
        if not passed:
            if severity == "insufficient":
                insuff.append(f"{name}: {note or measured}")
            else:
                failures.append(f"{name}: measured={measured}, threshold={threshold}")

    # 1. Chemical identity check
    chem_ok = (raw.get("chemical_identity_confirmed_flag", 1.0) == 1.0 and float(raw.get("proxy_substitution_count") or 0) == 0.0)
    add_check(
        "chemical_identity_confirmed",
        raw.get("chemical_identity_confirmed_flag"),
        1.0,
        chem_ok,
        severity="insufficient",
        note="D-AA/non-canonical proxy detected; AF2 cannot promote non-canonical macrocycles",
    )

    # 2. Closure geometry
    bond = raw.get("closure_bond_length_angstrom")
    lo, hi = thresholds["closure_range_angstrom"]
    if cand.get("chemistry") != "linear":
        add_check("closure_bond_length_angstrom", bond, f"[{lo}, {hi}]", bond is not None and lo <= float(bond) <= hi)

    # 3. Clashes
    clashes = raw.get("intra_ring_clash_count")
    add_check("intra_ring_clash_count", clashes, 0, clashes is not None and float(clashes) == 0.0)

    # 4. Binder pLDDT
    b_plddt = raw.get("binder_mean_plddt")
    add_check("binder_mean_plddt", b_plddt, f">= {thresholds['min_binder_plddt']}", b_plddt is not None and float(b_plddt) >= thresholds["min_binder_plddt"])

    # 5. Binder self-consistency RMSD
    b_rmsd = raw.get("binder_backbone_rmsd_angstrom")
    if b_rmsd is not None:
        add_check("binder_backbone_rmsd_angstrom", b_rmsd, f"<= {thresholds['max_binder_rmsd_angstrom']}", float(b_rmsd) <= thresholds["max_binder_rmsd_angstrom"])

    # 6. Complex interface gates
    if mode == "complex":
        iptm = raw.get("iptm")
        add_check("iptm", iptm, f">= {thresholds['min_iptm']}", iptm is not None and float(iptm) >= thresholds["min_iptm"])
        ipae = raw.get("mean_ipae_angstrom")
        add_check("mean_ipae_angstrom", ipae, f"<= {thresholds['max_ipae_angstrom']}", ipae is not None and float(ipae) <= thresholds["max_ipae_angstrom"])
        prmsd = raw.get("complex_binder_pose_rmsd_angstrom")
        if prmsd is not None:
            add_check("complex_binder_pose_rmsd_angstrom", prmsd, f"<= {thresholds['max_pose_rmsd_angstrom']}", float(prmsd) <= thresholds["max_pose_rmsd_angstrom"])

    # 7. Optional circular shift invariance check
    cshift = raw.get("circular_shift_rmsd_angstrom")
    if cshift is not None:
        add_check("circular_shift_rmsd_angstrom", cshift, f"<= {thresholds['max_circular_shift_rmsd_angstrom']}", float(cshift) <= thresholds["max_circular_shift_rmsd_angstrom"])

    # 8. Anti-circular-validation check
    needs_non_af2 = (
        float(raw.get("orthogonality_non_af2_required_flag") or 0) > 0
        or model_id.get("orthogonality_status") in ("same_architecture_heldout_weights", "same_architecture_same_weights")
    )
    same_weights_violation = (model_id.get("orthogonality_status") == "same_architecture_same_weights")
    if same_weights_violation:
        add_check("anti_circular_weight_holdout", model_id.get("orthogonality_status"), "heldout_weights", False)

    if not chem_ok:
        disposition = "INSUFFICIENT_EVIDENCE"
    elif verdicts.get("overall_verdict") == "REJECTED" or failures:
        disposition = "REJECTED"
    elif insuff or verdicts.get("overall_verdict") == "INSUFFICIENT_EVIDENCE":
        disposition = "INSUFFICIENT_EVIDENCE"
    elif needs_non_af2:
        disposition = "NEEDS_NON_AF2_ORTHOGONAL"
    else:
        disposition = "STRICT_TIER1" if args.tier == "strict" else "STANDARD_TIER2"

    report = {
        "schema": "gx.eval_card_verdict/1",
        "eval_card": EVAL_CARD_ID,
        "capability": CAPABILITY,
        "tier": args.tier,
        "mode": mode,
        "source_cohort_sha256": sha256_file(args.af2_cohort),
        "evaluation_criteria_sha256": ec_sha,
        "canonical_entity_key": cand.get("canonical_entity_key"),
        "weight_profile": model_id.get("weight_profile"),
        "orthogonality_status": model_id.get("orthogonality_status"),
        "requires_non_af2_orthogonal_refolder": needs_non_af2,
        "thresholds_applied": thresholds,
        "disposition": disposition,
        "passed_af2_gate": disposition in ("STRICT_TIER1", "STANDARD_TIER2", "NEEDS_NON_AF2_ORTHOGONAL"),
        "passed_count": sum(1 for c in checks if c["passed"]),
        "total_checks": len(checks),
        "checks": checks,
        "failures": failures,
        "insufficient_evidence_reasons": insuff,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "eval-verdict.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "eval_card": EVAL_CARD_ID,
        "tier": args.tier,
        "disposition": disposition,
        "passed_count": report["passed_count"],
        "total_checks": report["total_checks"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
