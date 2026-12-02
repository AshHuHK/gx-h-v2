#!/usr/bin/env python3
"""Executable Eval Card #3: Cross-architecture orthogonal consensus & anti-circular-validation adjudicator."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

CAPABILITY = "eval-macrocycle-orthogonal-consensus@1"
EVAL_CARD_ID = "eval-macrocycle-orthogonal-consensus@1"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def detect_engine_family(cap: str) -> str:
    c = cap.lower()
    if "af2" in c or "colabfold" in c or "colabdesign" in c:
        return "alphafold2"
    if "protenix" in c:
        return "protenix"
    if "boltz2" in c or "boltz-2" in c:
        return "boltz2"
    if "af3" in c:
        return "alphafold3"
    return c.split("@", 1)[0] or "unknown"


def extract_engine_summary(path: Path) -> dict[str, Any]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    if not str(doc.get("schema") or "").startswith("gx.candidate_cohort/"):
        raise ValueError(f"{path.name} is not a gx.candidate_cohort/* artifact")
    cands = doc.get("candidates") or []
    if not cands:
        raise ValueError(f"{path.name} contains 0 candidates")
    cand = cands[0]
    pb = doc.get("produced_by") or {}
    cap = str(pb.get("capability") or "unknown")
    model_id = pb.get("model_identity") or {}
    raw = cand.get("raw_measurements") or {}
    verdicts = cand.get("verdicts") or {}
    chem_legacy = cand.get("chemical_identity") or {}
    lineage = cand.get("evaluation_lineage") or {}

    chem_ok = True
    if isinstance(chem_legacy, dict) and chem_legacy:
        if chem_legacy.get("confirmed") is False or int(chem_legacy.get("proxy_substitution_count") or 0) > 0:
            chem_ok = False
    if raw.get("chemical_identity_confirmed_flag") == 0 or float(raw.get("proxy_substitution_count") or 0) > 0:
        chem_ok = False

    non_af2_req = (
        float(raw.get("orthogonality_non_af2_required_flag") or 0) > 0
        or model_id.get("orthogonality_status") in ("same_architecture_heldout_weights", "same_architecture_same_weights")
    )
    overall = str(verdicts.get("overall_verdict") or "INSUFFICIENT_EVIDENCE")
    if not chem_ok and overall == "PROMOTABLE":
        overall = "INSUFFICIENT_EVIDENCE"

    return {
        "file": path.name,
        "sha256": sha256_file(path),
        "capability": cap,
        "engine_family": detect_engine_family(cap),
        "canonical_entity_key": cand.get("canonical_entity_key"),
        "target_spec_sha256": lineage.get("target_spec_sha256"),
        "overall_verdict": overall,
        "chemical_identity_confirmed": chem_ok,
        "non_af2_orthogonal_required": non_af2_req,
        "orthogonality_status": model_id.get("orthogonality_status"),
        "binder_mean_plddt": raw.get("binder_mean_plddt"),
        "iptm": raw.get("iptm"),
        "pose_rmsd_angstrom": raw.get("complex_binder_pose_rmsd_angstrom"),
        "binder_rmsd_angstrom": raw.get("binder_backbone_rmsd_angstrom"),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--primary-cohort", required=True, type=Path)
    ap.add_argument("--secondary-cohort", required=True, type=Path)
    ap.add_argument("--tertiary-cohort", required=True, type=Path)
    ap.add_argument("--min-independent-architectures", required=True, type=int)
    ap.add_argument("--max-pose-rmsd-spread-angstrom", required=True, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    inputs = [args.primary_cohort, args.secondary_cohort]
    seen_shas = {sha256_file(args.primary_cohort), sha256_file(args.secondary_cohort)}
    if args.tertiary_cohort.is_file() and sha256_file(args.tertiary_cohort) not in seen_shas:
        inputs.append(args.tertiary_cohort)

    summaries: list[dict[str, Any]] = []
    for p in inputs:
        try:
            summaries.append(extract_engine_summary(p))
        except (ValueError, OSError) as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 2

    # Fail-closed identity & target-spec consistency across engines!
    keys = {s["canonical_entity_key"] for s in summaries if s["canonical_entity_key"]}
    if len(keys) != 1:
        print(f"REFUSED: Cross-engine canonical_entity_key mismatch: {sorted(keys)}", file=sys.stderr)
        return 2
    ts_shas = {s["target_spec_sha256"] for s in summaries if s["target_spec_sha256"]}
    if len(ts_shas) > 1:
        print(f"REFUSED: Cross-engine target_spec_sha256 mismatch: {sorted(ts_shas)}", file=sys.stderr)
        return 2

    canon_key = next(iter(keys))
    arch_families = sorted({s["engine_family"] for s in summaries})
    passing_families = sorted({s["engine_family"] for s in summaries if s["overall_verdict"] == "PROMOTABLE"})
    non_af2_passing = [f for f in passing_families if f != "alphafold2"]
    verdicts = {s["overall_verdict"] for s in summaries}
    any_non_af2_req = any(s["non_af2_orthogonal_required"] for s in summaries)
    all_chem_ok = all(s["chemical_identity_confirmed"] for s in summaries)

    pose_rmsds = [float(s["pose_rmsd_angstrom"]) for s in summaries if s["pose_rmsd_angstrom"] is not None]
    pose_spread = (max(pose_rmsds) - min(pose_rmsds)) if len(pose_rmsds) >= 2 else 0.0
    pose_divergent = bool(len(pose_rmsds) >= 2 and pose_spread > args.max_pose_rmsd_spread_angstrom)

    reasons: list[str] = []
    if not all_chem_ok:
        reasons.append("One or more engines flagged unconfirmed chemical identity / D-AA proxy substitution")
    if len(arch_families) < args.min_independent_architectures:
        reasons.append(f"Only {len(arch_families)} distinct architecture(s) {arch_families}, need >= {args.min_independent_architectures}")
    if any_non_af2_req and not non_af2_passing:
        reasons.append(
            "Anti-circular-validation gate: AF2-generated candidate lacks a passing non-AF2 orthogonal refolder "
            "(Protenix-20250630 / Boltz-2 / AF3)"
        )
    if pose_divergent:
        reasons.append(
            f"Cross-engine complex pose L-RMSD spread {pose_spread:.3f} A exceeds limit {args.max_pose_rmsd_spread_angstrom} A"
        )

    if "REJECTED" in verdicts and "PROMOTABLE" in verdicts:
        consensus_disposition = "DIVERGENT"
        reasons.append(f"Conflicting engine verdicts: {sorted(verdicts)}")
    elif verdicts == {"REJECTED"}:
        consensus_disposition = "CONSENSUS_REJECTED"
    elif pose_divergent:
        consensus_disposition = "DIVERGENT"
    elif (not all_chem_ok) or ("INSUFFICIENT_EVIDENCE" in verdicts) or (any_non_af2_req and not non_af2_passing) or (len(passing_families) < args.min_independent_architectures):
        consensus_disposition = "INSUFFICIENT_EVIDENCE"
    else:
        consensus_disposition = "CONSENSUS_PROMOTABLE"

    report = {
        "schema": "gx.eval_card_consensus/1",
        "eval_card": EVAL_CARD_ID,
        "capability": CAPABILITY,
        "canonical_entity_key": canon_key,
        "target_spec_sha256": next(iter(ts_shas)) if ts_shas else None,
        "architectures_evaluated": arch_families,
        "architectures_passing": passing_families,
        "non_af2_architectures_passing": non_af2_passing,
        "anti_circular_validation_triggered": any_non_af2_req,
        "anti_circular_validation_satisfied": (not any_non_af2_req) or bool(non_af2_passing),
        "all_chemical_identities_confirmed": all_chem_ok,
        "pose_rmsd_spread_angstrom": round(pose_spread, 4),
        "consensus_disposition": consensus_disposition,
        "promotable": 1 if consensus_disposition == "CONSENSUS_PROMOTABLE" else 0,
        "reasons": reasons,
        "engine_summaries": summaries,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "consensus-verdict.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "eval_card": EVAL_CARD_ID,
        "canonical_entity_key": canon_key,
        "architectures_evaluated": arch_families,
        "architectures_passing": passing_families,
        "consensus_disposition": consensus_disposition,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
