#!/usr/bin/env python3
"""Executable Eval Card #4 (@2): PyRosetta cyclic-aware interface physics & developability gate.

Fixes EC4@1 (F9) defect:
- Explicitly forbids passing interface gates when monomer `SAP=false` OR when required cyclic
  closure (`cyclized_in_pyrosetta`) failed!
- Monomer-only structures NEVER pass `interface_passed` (`interface_passed=0`) and fail
  (`passed=0`, `disposition='FAIL'`) whenever `binder_sap > max_sap` or cyclization is incomplete.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# Resolve the shared coordinate reader under the package runner's isolated Python.
for ancestor in Path(__file__).resolve().parents:
    if (ancestor / "gx_libs" / "gx_struct_math").is_dir():
        sys.path.insert(0, str(ancestor / "gx_libs"))
        break
from gx_struct_math.rosetta_input import chain_reading, structure_chains


CAPABILITY = "eval-macrocycle-interface-developability@4"
EVAL_CARD_ID = "eval-macrocycle-interface-developability@4"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def evaluate_developability_gate(
    *,
    mode: str,
    chemistry: str,
    cyclized_in_rosetta: bool,
    binder_sap: float,
    max_sap: float,
    ddg_reu: float | None = None,
    max_ddg_reu: float = -15.0,
    dsasa_a2: float | None = None,
    min_dsasa_a2: float = 450.0,
    sc_val: float | None = None,
    min_sc: float = 0.60,
    buns: int | None = None,
    max_buns: int = 3,
    spps_warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Pure deterministic EC4@2 gate evaluator (never passes interface gate on monomer SAP=false or uncyclized!)."""
    checks: list[dict[str, Any]] = []
    failures: list[str] = []
    sap_ok = float(binder_sap) <= float(max_sap)
    is_cyclic = (chemistry or "head_to_tail_amide").lower() != "linear"
    cyc_ok = (not is_cyclic) or bool(cyclized_in_rosetta)

    checks.append({
        "metric": "cyclized_in_pyrosetta",
        "measured": bool(cyclized_in_rosetta),
        "threshold": "True" if is_cyclic else "N/A (linear)",
        "passed": cyc_ok,
    })
    if not cyc_ok:
        failures.append("cyclized_in_pyrosetta: False (cyclic chemistry closure incomplete)")

    checks.append({
        "metric": "binder_sap",
        "measured": round(float(binder_sap), 3),
        "threshold": f"<= {max_sap}",
        "passed": sap_ok,
    })
    if not sap_ok:
        failures.append(f"binder_sap: {round(float(binder_sap), 3)} fails <= {max_sap}")

    if mode == "complex":
        for name, meas, thr, ok in (
            ("ddg_reu", None if ddg_reu is None else round(float(ddg_reu), 3), f"<= {max_ddg_reu}", ddg_reu is not None and float(ddg_reu) <= float(max_ddg_reu)),
            ("dsasa_a2", None if dsasa_a2 is None else round(float(dsasa_a2), 2), f">= {min_dsasa_a2}", dsasa_a2 is not None and float(dsasa_a2) >= float(min_dsasa_a2)),
            ("shape_complementarity_sc", None if sc_val is None else round(float(sc_val), 4), f">= {min_sc}", sc_val is not None and float(sc_val) >= float(min_sc)),
            ("buried_unsat_hbonds", buns, f"<= {max_buns}", buns is not None and int(buns) <= int(max_buns)),
        ):
            checks.append({"metric": name, "measured": meas, "threshold": thr, "passed": ok})
            if not ok:
                failures.append(f"{name}: {meas} fails {thr}")
        if failures:
            disposition = "FAIL"
            interface_passed = 0
            passed = 0
        elif spps_warnings:
            disposition = "PASS_WITH_SYNTHESIS_WARNINGS"
            interface_passed = 1
            passed = 1
        else:
            disposition = "PASS"
            interface_passed = 1
            passed = 1
    else:
        # Monomer mode: NEVER passes interface gate!
        interface_passed = 0
        if not cyc_ok or not sap_ok:
            disposition = "FAIL"
            passed = 0
        else:
            disposition = "MONOMER_DEVELOPABILITY_ONLY"
            passed = 0  # Interface gate NOT passed; monomer developability only

    return {
        "mode": mode,
        "cyclized_in_pyrosetta": bool(cyclized_in_rosetta),
        "sap_passed": sap_ok,
        "checks": checks,
        "failures": failures,
        "disposition": disposition,
        "interface_passed": interface_passed,
        "passed": passed,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--max-ddg-reu", default=-15.0, type=float)
    ap.add_argument("--min-dsasa-a2", default=450.0, type=float)
    ap.add_argument("--min-sc", default=0.60, type=float)
    ap.add_argument("--max-sap", default=30.0, type=float)
    ap.add_argument("--max-buns", default=3, type=int)
    ap.add_argument("--metrics-override-json", default="", help="Optional precomputed physics JSON for offline testing")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    t0 = time.monotonic()
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    chemistry = str((spec.get("design_constraints") or {}).get("chemistry") or "head_to_tail_amide")

    if args.metrics_override_json:
        m = json.loads(Path(args.metrics_override_json).read_text(encoding="utf-8"))
        gate = evaluate_developability_gate(
            mode=str(m.get("mode") or "monomer"),
            chemistry=str(m.get("chemistry") or chemistry),
            cyclized_in_rosetta=bool(m.get("cyclized_in_pyrosetta", False)),
            binder_sap=float(m.get("binder_sap", 999.0)),
            max_sap=args.max_sap,
            ddg_reu=m.get("ddg_reu"),
            max_ddg_reu=args.max_ddg_reu,
            dsasa_a2=m.get("dsasa_a2"),
            min_dsasa_a2=args.min_dsasa_a2,
            sc_val=m.get("shape_complementarity_sc"),
            min_sc=args.min_sc,
            buns=m.get("buried_unsat_hbonds"),
            max_buns=args.max_buns,
            spps_warnings=list(m.get("spps_warnings") or []),
        )
        interface_metrics = dict(m)
        binder_chain = str(m.get("binder_chain") or args.binder_chain or "B")
        target_chains = list(m.get("target_chains") or ([] if gate["mode"] == "monomer" else ["A"]))
        spps_warnings = list(m.get("spps_warnings") or [])
    else:
        # Delegate coordinate cleaning & PyRosetta scoring using standard PyRosetta runtime
        import pyrosetta  # type: ignore[import-untyped]
        pyrosetta.init("-mute all -ignore_unrecognized_res true -ignore_zero_occupancy false -detect_disulf false")
        from pyrosetta.rosetta.protocols.cyclic_peptide import PeptideCyclizeMover  # type: ignore[import-untyped]
        from pyrosetta.rosetta.protocols.analysis import InterfaceAnalyzerMover  # type: ignore[import-untyped]
        from pyrosetta.rosetta.core.pack.guidance_scoreterms.sap import calculate_sap  # type: ignore[import-untyped]
        from pyrosetta.rosetta.core.select.residue_selector import ChainSelector, TrueResidueSelector  # type: ignore[import-untyped]
        from pyrosetta.rosetta.protocols.simple_filters import ShapeComplementarityFilter  # type: ignore[import-untyped]
        from pyrosetta.rosetta.protocols.simple_moves import DeclareBond  # type: ignore[import-untyped]

        pose = pyrosetta.pose_from_file(str(args.structure))
        sfxn = pyrosetta.get_fa_scorefxn()
        source = structure_chains(args.structure)
        chains_present = sorted(source)
        spec_targets = [
            str(e["chain"])[0] for e in (spec.get("entities") or [])
            if isinstance(e, dict) and e.get("role") in ("target", "receptor") and str(e.get("chain") or "")[:1] in chains_present
        ]
        if len(chains_present) == 1:
            binder_chain = chains_present[0]
            target_chains = []
        else:
            target_chains = spec_targets or [chains_present[0]]
            non_t = [c for c in chains_present if c not in target_chains]
            binder_chain = args.binder_chain.strip()[:1] if args.binder_chain.strip() else (non_t[0] if non_t else chains_present[-1])
            target_chains = [c for c in target_chains if c != binder_chain]

        if binder_chain in source:
            reading = chain_reading(source, pose, binder_chain)
            if reading["identity_lost"] or not reading["paired_ca_count"]:
                # Only the receptor may have survived a permissive PyRosetta import.
                # Keep the original polymer identity visible and record no interface score.
                report = {"schema": "gx.eval_card_developability/2", "eval_card": EVAL_CARD_ID,
                          "capability": CAPABILITY, "structure_sha256": sha256_file(args.structure),
                          "target_spec_sha256": sha256_file(args.target_spec), "binder_chain": binder_chain,
                          "target_chains": target_chains, "coordinate_reading": reading, "interface_physics": {},
                          "disposition": "INSUFFICIENT_EVIDENCE", "checks": [], "failures": [],
                          "insufficient_evidence_reasons": ["binder_input_coordinates_unavailable"],
                          "interface_passed": 0, "passed": 0}
                args.out.mkdir(parents=True, exist_ok=True)
                (args.out / "developability-report.json").write_text(json.dumps(report, indent=2) + "\n")
                return 0

        b_sel = ChainSelector(binder_chain)
        b_vec = b_sel.apply(pose)
        b_indices = [i for i in range(1, pose.total_residue() + 1) if b_vec[i]]
        cyclized_in_rosetta = False
        if chemistry == "head_to_tail_amide" and len(b_indices) >= 3:
            pcm = PeptideCyclizeMover()
            pcm.set_selector(b_sel)
            pcm.apply(pose)
            cyclized_in_rosetta = True
        elif chemistry == "disulfide":
            cys_idx = [i for i in b_indices if pose.residue(i).name1() == "C"]
            if len(cys_idx) == 2:
                db = DeclareBond()
                db.set(cys_idx[0], "SG", cys_idx[1], "SG", False)
                db.apply(pose)
                cyclized_in_rosetta = True

        all_sel = TrueResidueSelector()
        binder_sap = float(calculate_sap(pose, b_sel, b_sel, b_sel))
        complex_sap = float(calculate_sap(pose, all_sel, all_sel, all_sel))
        ddg = dsasa = sc_val = None
        buns = None
        interface_metrics: dict[str, Any] = {
            "mode": "complex" if target_chains else "monomer",
            "cyclized_in_pyrosetta": cyclized_in_rosetta,
            "binder_sap": round(binder_sap, 3),
            "complex_sap": round(complex_sap, 3),
        }
        if target_chains:
            iface_str = f"{''.join(target_chains)}_{binder_chain}"
            iam = InterfaceAnalyzerMover(iface_str)
            iam.set_scorefunction(sfxn)
            iam.set_pack_separated(True)
            iam.set_compute_interface_sc(True)
            iam.set_compute_packstat(True)
            iam.apply(pose)
            ddg = float(iam.get_separated_interface_energy())
            dsasa = float(iam.get_interface_delta_sasa())
            idata = iam.get_all_data()
            buns = int(idata.delta_unsat_hbonds)
            sc_filter = ShapeComplementarityFilter()
            sc_filter.use_rosetta_radii(True)
            sc_filter.selector1(ChainSelector(target_chains[0]))
            sc_filter.selector2(ChainSelector(binder_chain))
            sc_val = float(sc_filter.score(pose))
            interface_metrics.update({
                "interface_chains": iface_str,
                "ddg_reu": round(ddg, 3),
                "dsasa_a2": round(dsasa, 2),
                "buried_unsat_hbonds": buns,
                "shape_complementarity_sc": round(sc_val, 4),
            })
        spps_warnings = []
        gate = evaluate_developability_gate(
            mode="complex" if target_chains else "monomer",
            chemistry=chemistry,
            cyclized_in_rosetta=cyclized_in_rosetta,
            binder_sap=binder_sap,
            max_sap=args.max_sap,
            ddg_reu=ddg,
            max_ddg_reu=args.max_ddg_reu,
            dsasa_a2=dsasa,
            min_dsasa_a2=args.min_dsasa_a2,
            sc_val=sc_val,
            min_sc=args.min_sc,
            buns=buns,
            max_buns=args.max_buns,
            spps_warnings=spps_warnings,
        )

    report = {
        "schema": "gx.eval_card_developability/2",
        "eval_card": EVAL_CARD_ID,
        "capability": CAPABILITY,
        "structure_sha256": sha256_file(args.structure) if args.structure.is_file() else None,
        "target_spec_sha256": sha256_file(args.target_spec),
        "binder_chain": binder_chain,
        "target_chains": target_chains,
        "interface_physics": interface_metrics,
        "checks": gate["checks"],
        "failures": gate["failures"],
        "disposition": gate["disposition"],
        "interface_passed": gate["interface_passed"],
        "passed": gate["passed"],
        "elapsed_seconds": round(time.monotonic() - t0, 2),
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "developability-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "eval_card": EVAL_CARD_ID,
        "disposition": gate["disposition"],
        "interface_passed": gate["interface_passed"],
        "passed": gate["passed"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
