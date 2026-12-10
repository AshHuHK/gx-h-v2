#!/usr/bin/env python3
"""Executable Eval Card #4 (@6): PyRosetta cyclic-aware interface physics & developability gate.

Fixes the asymmetric energy reference bug present in EC4@1..@4:
- Applies cyclic covalent topology (PeptideCyclizeMover / DeclareBond) BEFORE any relaxation or scoring.
- Runs fixed-backbone sidechain FastRelax (bb=False, chi=True, jump=False) under pure ref2015 so
  ML-predicted or crystallographic sidechain rotamer micro-clashes are resolved while strictly
  preserving receptor and macrocycle backbone coordinates (0.0 A backbone drift; severe backbone
  clashes are never hidden by backbone movement).
- Evaluates InterfaceAnalyzerMover symmetrically (set_pack_input(True) and set_pack_separated(True))
  under pure ref2015 (zero constraint leakage) and reports both pre-relax raw and post-relax
  symmetric readings side by side.
- Supplies and verifies station DAlphaBall.gcc + libgfortran.so.5 up front and computes buried
  unsatisfied polar atoms via Rosetta's DAlphaBall BuriedUnsatHbonds filter (same protocol as
  GX's BindCraft interface filter), while preserving strict monomer/cyclization non-conflation
  and gx_struct_math.rosetta_input coordinate identity verification.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

# Resolve the shared coordinate reader under the package runner's isolated Python.
for ancestor in Path(__file__).resolve().parents:
    if (ancestor / "gx_libs" / "gx_struct_math").is_dir():
        sys.path.insert(0, str(ancestor / "gx_libs"))
        break
from gx_struct_math.rosetta_input import chain_reading, structure_chains


CAPABILITY = "eval-macrocycle-interface-developability@6"
EVAL_CARD_ID = "eval-macrocycle-interface-developability@6"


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
    """Pure deterministic EC4 gate evaluator (never passes interface gate on monomer or uncyclized!)."""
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


def _configure_dalphaball(bindcraft_root: Path, library_path: Path) -> Path:
    """Verify DAlphaBall.gcc and its libgfortran.so.5 dependency before launching PyRosetta."""
    dalphaball = bindcraft_root / "functions/DAlphaBall.gcc"
    if not dalphaball.exists():
        raise SystemExit(f"required upstream helper is missing: {dalphaball}")
    library = library_path.resolve()
    if not (library / "libgfortran.so.5").exists():
        raise SystemExit(
            f"{library} does not hold libgfortran.so.5, which DAlphaBall.gcc links; "
            "without it Rosetta fails inside BuriedUnsatHbonds"
        )
    os.environ["LD_LIBRARY_PATH"] = os.pathsep.join(
        [str(library)] + ([os.environ["LD_LIBRARY_PATH"]] if os.environ.get("LD_LIBRARY_PATH") else [])
    )
    probe = subprocess.run([str(dalphaball)], capture_output=True, text=True, timeout=120)
    if "shared libraries" in (probe.stderr or ""):
        raise SystemExit(f"DAlphaBall.gcc failed to load shared libraries: {probe.stderr.strip()}")
    return dalphaball


def _chain_ca_rmsd(p1: Any, p2: Any, chains: list[str]) -> float | None:
    chain_set = set(chains)
    info = p1.pdb_info()
    idxs = [
        i for i in range(1, p1.total_residue() + 1)
        if info.chain(i) in chain_set and p1.residue(i).has("CA") and p2.residue(i).has("CA")
    ]
    if not idxs:
        return None
    sq = sum(p1.residue(i).xyz("CA").distance_squared(p2.residue(i).xyz("CA")) for i in idxs)
    return round(math.sqrt(sq / len(idxs)), 4)


def _closing_cn_distance(pose: Any, binder_chain: str) -> float | None:
    info = pose.pdb_info()
    idxs = [i for i in range(1, pose.total_residue() + 1) if info.chain(i) == binder_chain]
    if len(idxs) < 2:
        return None
    first, last = pose.residue(idxs[0]), pose.residue(idxs[-1])
    if first.has("N") and last.has("C"):
        return round(float(first.xyz("N").distance(last.xyz("C"))), 4)
    return None


def _score_pose_symmetric(
    pose: Any,
    *,
    sfxn: Any,
    target_chains: list[str],
    binder_chain: str,
    cyclized_in_rosetta: bool,
) -> dict[str, Any]:
    """Compute symmetric ref2015 interface physics + DAlphaBall BuriedUnsatHbonds on a clone of pose."""
    from pyrosetta import rosetta  # type: ignore[import-untyped]
    from pyrosetta.rosetta.core.pack.guidance_scoreterms.sap import calculate_sap  # type: ignore[import-untyped]
    from pyrosetta.rosetta.core.select.residue_selector import ChainSelector, TrueResidueSelector  # type: ignore[import-untyped]
    from pyrosetta.rosetta.protocols.analysis import InterfaceAnalyzerMover  # type: ignore[import-untyped]
    from pyrosetta.rosetta.protocols.rosetta_scripts import XmlObjects  # type: ignore[import-untyped]
    from pyrosetta.rosetta.protocols.simple_filters import ShapeComplementarityFilter  # type: ignore[import-untyped]

    work = pose.clone()
    # Ensure pure ref2015 scoring without any constraint artifacts during bound-vs-separated ddG.
    work.remove_constraints()
    b_sel = ChainSelector(binder_chain)
    all_sel = TrueResidueSelector()
    binder_sap = float(calculate_sap(work, b_sel, b_sel, b_sel))
    complex_sap = float(calculate_sap(work, all_sel, all_sel, all_sel))

    metrics: dict[str, Any] = {
        "mode": "complex" if target_chains else "monomer",
        "cyclized_in_pyrosetta": bool(cyclized_in_rosetta),
        "binder_sap": round(binder_sap, 3),
        "complex_sap": round(complex_sap, 3),
    }
    if not target_chains:
        return metrics

    iface_str = f"{''.join(target_chains)}_{binder_chain}"
    iam = InterfaceAnalyzerMover(iface_str)
    iam.set_scorefunction(sfxn)
    iam.set_pack_input(True)
    iam.set_pack_separated(True)
    iam.set_compute_interface_sc(True)
    iam.set_compute_packstat(True)
    iam.apply(work)

    ddg = float(iam.get_separated_interface_energy())
    dsasa = float(iam.get_interface_delta_sasa())
    packstat = float(iam.get_interface_packstat())
    idata = iam.get_all_data()
    iam_buns = int(idata.delta_unsat_hbonds)

    t_sel = ChainSelector(",".join(target_chains))
    sc_filter = ShapeComplementarityFilter()
    sc_filter.use_rosetta_radii(True)
    sc_filter.selector1(t_sel)
    sc_filter.selector2(b_sel)
    sc_val = float(sc_filter.score(work))

    # DAlphaBall BuriedUnsatHbonds using the exact same Rosetta filter configuration as BindCraft.
    binder_jump = int(rosetta.core.pose.get_jump_id_from_chain(binder_chain, work))
    if binder_jump >= 1 or work.num_chains() == 2:
        jump_num = binder_jump if binder_jump >= 1 else 1
        buns_filter = XmlObjects.static_get_filter(
            f'<BuriedUnsatHbonds report_all_heavy_atom_unsats="true" ignore_surface_res="false" '
            f'use_ddG_style="true" jump_number="{jump_num}" dalphaball_sasa="1" '
            f'probe_radius="1.1" burial_cutoff_apo="0.2" confidence="0" />'
        )
        buns = int(round(float(buns_filter.report_sm(work))))
        buns_method = f"BuriedUnsatHbonds(dalphaball_sasa=1,probe_radius=1.1,burial_cutoff_apo=0.2,jump={jump_num})"
    else:
        # Multi-chain complex where binder is the root chain (jump 0): fall back to InterfaceAnalyzerMover's
        # chain-partitioned delta_unsat_hbonds which handles arbitrary fixed-chain splits.
        buns = iam_buns
        buns_method = "InterfaceAnalyzerMover.delta_unsat_hbonds(dalphaball)"

    metrics.update({
        "interface_chains": iface_str,
        "ddg_reu": round(ddg, 3),
        "dsasa_a2": round(dsasa, 2),
        "shape_complementarity_sc": round(sc_val, 4),
        "interface_packstat": round(packstat, 4),
        "buried_unsat_hbonds": buns,
        "iam_delta_unsat_hbonds": iam_buns,
        "buns_method": buns_method,
    })
    return metrics


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--bindcraft", default="", type=str, help="BindCraft mount root containing functions/DAlphaBall.gcc")
    ap.add_argument("--library-path", default="", type=str, help="Directory holding libgfortran.so.5 for DAlphaBall.gcc")
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--max-ddg-reu", default=-15.0, type=float)
    ap.add_argument("--min-dsasa-a2", default=450.0, type=float)
    ap.add_argument("--min-sc", default=0.60, type=float)
    ap.add_argument("--max-sap", default=30.0, type=float)
    ap.add_argument("--max-buns", default=3, type=int)
    ap.add_argument("--relax-repeats", default=1, type=int)
    ap.add_argument("--seed", default=42, type=int)
    ap.add_argument("--metrics-override-json", default="", help="Optional precomputed physics JSON for offline testing")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    t0 = time.monotonic()
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    chemistry = str((spec.get("design_constraints") or {}).get("chemistry") or "head_to_tail_amide")

    raw_metrics: dict[str, Any] = {}
    scoring_protocol: dict[str, Any] = {}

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
        scoring_protocol = {"mode": "metrics_override"}
    else:
        if not args.bindcraft or not args.library_path:
            raise SystemExit("--bindcraft and --library-path are required for live PyRosetta scoring")
        dalphaball = _configure_dalphaball(Path(args.bindcraft), Path(args.library_path))

        import pyrosetta  # type: ignore[import-untyped]
        from pyrosetta.rosetta.core.kinematics import MoveMap  # type: ignore[import-untyped]
        from pyrosetta.rosetta.core.select.residue_selector import ChainSelector  # type: ignore[import-untyped]
        from pyrosetta.rosetta.protocols.cyclic_peptide import PeptideCyclizeMover  # type: ignore[import-untyped]
        from pyrosetta.rosetta.protocols.relax import FastRelax  # type: ignore[import-untyped]
        from pyrosetta.rosetta.protocols.simple_moves import DeclareBond  # type: ignore[import-untyped]

        pyrosetta.init(
            f"-mute all -ignore_unrecognized_res true -ignore_zero_occupancy false -detect_disulf false "
            f"-holes:dalphaball {dalphaball} -relax:default_repeats {args.relax_repeats} "
            f"-run:constant_seed true -run:jran {args.seed}"
        )
        sfxn = pyrosetta.create_score_function("ref2015")
        pose = pyrosetta.pose_from_file(str(args.structure))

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
                report = {
                    "schema": "gx.eval_card_developability/2",
                    "eval_card": EVAL_CARD_ID,
                    "capability": CAPABILITY,
                    "structure_sha256": sha256_file(args.structure),
                    "target_spec_sha256": sha256_file(args.target_spec),
                    "binder_chain": binder_chain,
                    "target_chains": target_chains,
                    "coordinate_reading": reading,
                    "interface_physics": {},
                    "disposition": "INSUFFICIENT_EVIDENCE",
                    "checks": [],
                    "failures": [],
                    "insufficient_evidence_reasons": ["binder_input_coordinates_unavailable"],
                    "interface_passed": 0,
                    "passed": 0,
                }
                args.out.mkdir(parents=True, exist_ok=True)
                (args.out / "developability-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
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

        # Snapshot pre-relax pose and compute raw symmetric readings so relax sensitivity stays visible.
        start_pose = pose.clone()
        energy_before = float(sfxn(pose))
        raw_metrics = _score_pose_symmetric(
            pose,
            sfxn=sfxn,
            target_chains=target_chains,
            binder_chain=binder_chain,
            cyclized_in_rosetta=cyclized_in_rosetta,
        )

        # Fixed-backbone sidechain FastRelax: resolves rotamer micro-clashes while keeping receptor and
        # macrocycle backbones strictly fixed (0.0 A backbone drift; never masks backbone clashes).
        mm = MoveMap()
        mm.set_bb(False)
        mm.set_chi(True)
        mm.set_jump(False)
        relax = FastRelax()
        relax.set_scorefxn(sfxn)
        relax.set_movemap(mm)
        relax.apply(pose)
        energy_after = float(sfxn(pose))

        interface_metrics = _score_pose_symmetric(
            pose,
            sfxn=sfxn,
            target_chains=target_chains,
            binder_chain=binder_chain,
            cyclized_in_rosetta=cyclized_in_rosetta,
        )
        interface_metrics["receptor_ca_rmsd_a"] = _chain_ca_rmsd(start_pose, pose, target_chains) if target_chains else None
        interface_metrics["binder_ca_rmsd_a"] = _chain_ca_rmsd(start_pose, pose, [binder_chain])
        if chemistry == "head_to_tail_amide":
            interface_metrics["closing_cn_bond_a"] = _closing_cn_distance(pose, binder_chain)

        scoring_protocol = {
            "scorefunction": "ref2015",
            "relax_mode": "fixed_backbone_sidechain_fastrelax",
            "movemap": {"bb": False, "chi": True, "jump": False},
            "relax_repeats": args.relax_repeats,
            "seed": args.seed,
            "pack_input": True,
            "pack_separated": True,
            "dalphaball": True,
            "energy_before_relax_reu": round(energy_before, 3),
            "energy_after_relax_reu": round(energy_after, 3),
        }

        gate = evaluate_developability_gate(
            mode="complex" if target_chains else "monomer",
            chemistry=chemistry,
            cyclized_in_rosetta=cyclized_in_rosetta,
            binder_sap=float(interface_metrics["binder_sap"]),
            max_sap=args.max_sap,
            ddg_reu=interface_metrics.get("ddg_reu"),
            max_ddg_reu=args.max_ddg_reu,
            dsasa_a2=interface_metrics.get("dsasa_a2"),
            min_dsasa_a2=args.min_dsasa_a2,
            sc_val=interface_metrics.get("shape_complementarity_sc"),
            min_sc=args.min_sc,
            buns=interface_metrics.get("buried_unsat_hbonds"),
            max_buns=args.max_buns,
            spps_warnings=[],
        )

    report = {
        "schema": "gx.eval_card_developability/2",
        "eval_card": EVAL_CARD_ID,
        "capability": CAPABILITY,
        "structure_sha256": sha256_file(args.structure) if args.structure.is_file() else None,
        "target_spec_sha256": sha256_file(args.target_spec),
        "binder_chain": binder_chain,
        "target_chains": target_chains,
        "scoring_protocol": scoring_protocol,
        "raw_interface_physics": raw_metrics,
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
