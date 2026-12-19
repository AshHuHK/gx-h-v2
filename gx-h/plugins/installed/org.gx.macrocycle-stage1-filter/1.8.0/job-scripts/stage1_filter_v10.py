#!/usr/bin/env python3
"""Unified Stage-1 Macrocycle Structural QC Filter (`macrocycle-stage1-filter@10`).

Thin plugin shell over PEP 660 `gx_bio_entity` (zero `gx_struct_math` imports):
  1. Self-calibrates on 3 public wwPDB controls (`4DJS` head-to-tail amide, `7BOB` disulfide,
     `6RLV` sidechain lactam) via `gbe.assess_complex`.
  2. Assesses the input macrocycle monomer or target-macrocycle complex via `gbe.assess_complex`
     (covalent closure, Gemmi L/D-AA chirality, receptor sequence conservation, heavy-atom
     interface clashes, and forbidden-residue clearance).
  3. Emits strict Draft 2020-12 `candidate-cohort.json` (`gbe.build_cohort_v4`), companion
     `stage1-qc.json`, `assessed-candidate.cif` (always staged for verifier audit), and
     `passing-candidate.cif` ONLY when all QC dimensions pass.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import sys
from pathlib import Path
from typing import Any

import gemmi
import numpy as np

import gx_bio_entity as gbe

CAPABILITY = "macrocycle-stage1-filter@10"
ENV_ID = "control-plane-python"
CONTROLS = (
    ("4DJS", "cpsea_head_tail_4djs.cif.gz", "head_to_tail_amide"),
    ("7BOB", "cpsea_disulfide_7bob.cif.gz", "disulfide"),
    ("6RLV", "cpsea_isopeptide_6rlv.cif.gz", "sidechain_lactam"),
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_bool(val: str) -> bool:
    return str(val).strip().lower() in ("true", "1", "yes")


def _write_cif_copy(src: Path, dst: Path) -> str:
    low = src.name.lower()
    if low.endswith((".cif", ".mmcif")):
        shutil.copyfile(src, dst)
    else:
        st = gemmi.read_structure(str(src))
        st.make_mmcif_document().write_file(str(dst))
    return _sha256_file(dst)


def _min_forbidden_clearance(
    bundle: gbe.EntityBundle,
    binder_chain: str,
    target_spec: dict[str, Any],
) -> float | None:
    raw = target_spec.get("forbidden_residues") or []
    if not raw:
        return None
    binder_inst = next((i for i in bundle.polymers() if i.auth_asym_id == binder_chain), None)
    if binder_inst is None or binder_inst.heavy_coords.size == 0:
        return None
    forbidden_keys: set[tuple[str, int, str]] = set()
    for entry in raw:
        if isinstance(entry, dict):
            ch = str(entry.get("chain") or entry.get("chain_id") or "").strip()
            num = entry.get("number") if entry.get("number") is not None else entry.get("auth_seq_id")
            ins = str(entry.get("ins_code") or "").strip()
            if ch and num is not None:
                forbidden_keys.add((ch, int(num), ins))
    if not forbidden_keys:
        return None
    st = gemmi.read_structure(bundle.path)
    if len(st) == 0:
        return None
    forb_pts: list[tuple[float, float, float]] = []
    for chain in st[0]:
        cname = chain.name.strip()
        for res in chain:
            key = (cname, int(res.seqid.num), (res.seqid.icode or "").strip())
            if key in forbidden_keys:
                for atom in res:
                    el = atom.element.name.upper() if atom.element else ""
                    if el in ("H", "D", "T"):
                        continue
                    if math.isfinite(atom.pos.x) and math.isfinite(atom.pos.y) and math.isfinite(atom.pos.z):
                        forb_pts.append((float(atom.pos.x), float(atom.pos.y), float(atom.pos.z)))
    if not forb_pts:
        return None
    a = binder_inst.heavy_coords
    b = np.asarray(forb_pts, dtype=np.float64).reshape((-1, 3))
    diff = a[:, None, :] - b[None, :, :]
    d2 = np.sum(diff * diff, axis=2)
    return round(float(math.sqrt(float(np.min(d2)))), 4)


def _intra_ring_clash_count(
    bundle: gbe.EntityBundle,
    binder_chain: str,
    min_clash_angstrom: float,
) -> int | None:
    st = gemmi.read_structure(bundle.path)
    if len(st) == 0:
        return None
    chain = next((c for c in st[0] if c.name.strip() == binder_chain), None)
    if chain is None:
        return None
    res_atoms: list[list[tuple[float, float, float]]] = []
    for res in chain:
        if res.is_water():
            continue
        pts = [
            (float(a.pos.x), float(a.pos.y), float(a.pos.z))
            for a in res
            if (a.element.name.upper() if a.element else "") not in ("H", "D", "T")
            and math.isfinite(a.pos.x) and math.isfinite(a.pos.y) and math.isfinite(a.pos.z)
        ]
        if pts:
            res_atoms.append(pts)
    n_res = len(res_atoms)
    if n_res < 4:
        return 0
    clashes = 0
    thr2 = float(min_clash_angstrom) ** 2
    for i in range(n_res):
        ai = np.asarray(res_atoms[i], dtype=np.float64)
        for j in range(i + 2, n_res):
            if i == 0 and j == n_res - 1:
                continue  # cyclization-adjacent terminal pair
            aj = np.asarray(res_atoms[j], dtype=np.float64)
            diff = ai[:, None, :] - aj[None, :, :]
            d2 = np.sum(diff * diff, axis=2)
            clashes += int(np.sum(d2 < thr2))
    return clashes


def _resolve_binder_and_receptors(
    bundle: gbe.EntityBundle,
    spec: dict[str, Any],
    binder_override: str,
) -> tuple[str, list[str]]:
    polys = [i.auth_asym_id for i in bundle.polymers()]
    if not polys:
        raise RuntimeError(f"No polymer chains found in {bundle.path}")
    spec_receptors: list[str] = []
    for ent in spec.get("entities") or ():
        if not isinstance(ent, dict):
            continue
        role = str(ent.get("role") or "").strip().lower()
        cid = str(ent.get("chain") or ent.get("auth_asym_id") or "").strip()
        if role in ("target", "receptor", "scaffold") and cid in polys and cid not in spec_receptors:
            spec_receptors.append(cid)
    if binder_override and binder_override in polys:
        binder_chain = binder_override
    elif len(polys) == 1:
        binder_chain = polys[0]
    else:
        non_rec = [c for c in polys if c not in spec_receptors]
        if non_rec:
            binder_chain = min(
                non_rec,
                key=lambda c: next((i.length for i in bundle.polymers() if i.auth_asym_id == c), 10**9),
            )
        else:
            binder_chain = min(
                polys,
                key=lambda c: next((i.length for i in bundle.polymers() if i.auth_asym_id == c), 10**9),
            )
    receptor_chains = [c for c in spec_receptors if c != binder_chain]
    return binder_chain, receptor_chains


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--parent-cohort", default="")
    ap.add_argument("--parent-member-id", default="")
    ap.add_argument("--controls", required=True, type=Path)
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--bond-min-angstrom", type=float, default=-1.0)
    ap.add_argument("--bond-max-angstrom", type=float, default=-1.0)
    ap.add_argument("--require-struct-conn", default="true")
    ap.add_argument("--min-clash-angstrom", type=float, default=2.0)
    ap.add_argument("--forbidden-clearance-angstrom", type=float, default=-1.0)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise SystemExit(f"Unsupported target_spec schema {spec.get('schema')!r}")
    screening_decision = (spec.get("screening") or {}).get("decision")
    if screening_decision is not None and screening_decision != "permitted":
        raise SystemExit(f"Target screening decision is not 'permitted' (got {screening_decision!r})")

    # 1. Self-calibrate on the 3 wwPDB cyclic closure controls via gx_bio_entity
    control_rows: list[dict[str, Any]] = []
    controls_passed = 0
    for pdb_id, fname, chem_mode in CONTROLS:
        cpath = args.controls / fname
        if not cpath.is_file():
            raise SystemExit(f"Missing self-calibration control {cpath}")
        cbundle = gbe.parse_structure(cpath)
        cchain = cbundle.polymers()[0].auth_asym_id
        cassess = gbe.assess_complex(
            cpath,
            binder_chains=[cchain],
            chemistry=chem_mode,
            evaluation_criteria={"topology": {"require_struct_conn": True}},
        )
        ok = cassess["closure"].get("verdict") == "PASS"
        if ok:
            controls_passed += 1
        control_rows.append({
            "pdb_id": pdb_id,
            "file": fname,
            "chemistry": chem_mode,
            "verdict": cassess["closure"].get("verdict"),
            "bond_length_angstrom": cassess["closure"].get("bond_length_angstrom"),
            "matching_struct_conn_count": cassess["closure"].get("matching_struct_conn_count"),
            "passed": ok,
        })
    if controls_passed != len(CONTROLS):
        raise SystemExit(f"Self-calibration controls failed ({controls_passed}/{len(CONTROLS)}): {control_rows}")

    # 2. Assess target candidate structure via gx_bio_entity
    bundle = gbe.parse_structure(args.structure)
    binder_chain, receptor_chains = _resolve_binder_and_receptors(bundle, spec, args.binder_chain.strip())

    eval_crit: dict[str, Any] = {
        "topology": {"require_struct_conn": _parse_bool(args.require_struct_conn)},
        "geometry": {"clash_cutoff_angstrom": float(args.min_clash_angstrom)},
    }
    if args.bond_min_angstrom > 0.0 and args.bond_max_angstrom > 0.0:
        eval_crit["topology"]["bond_range_angstrom"] = [
            float(args.bond_min_angstrom),
            float(args.bond_max_angstrom),
        ]

    assessed = gbe.assess_complex(
        args.structure,
        target_spec=spec,
        evaluation_criteria=eval_crit,
        binder_chains=[binder_chain],
        receptor_chains=receptor_chains,
    )

    closure = dict(assessed["closure"])
    closure["declared_connections"] = int(closure.get("matching_struct_conn_count") or 0)
    closure["oxt_absent_at_c_terminus"] = (
        not bool(closure["residual_oxt_present"])
        if closure.get("residual_oxt_present") is not None
        else None
    )
    chirality = assessed["chirality"]
    rec_cons = assessed["receptor_conservation"]
    iface = assessed["interface"]
    binder_inst = next(i for i in assessed["bundle"].polymers() if i.auth_asym_id == binder_chain)

    intra_clashes = _intra_ring_clash_count(bundle, binder_chain, float(args.min_clash_angstrom))
    forb_dist = _min_forbidden_clearance(bundle, binder_chain, spec)
    forb_thr = (
        float(args.forbidden_clearance_angstrom)
        if args.forbidden_clearance_angstrom > 0.0
        else float(
            (((spec.get("evaluation_criteria") or {}).get("dimensions") or {}).get("geometry") or {}).get(
                "forbidden_clearance_angstrom"
            )
            or spec.get("forbidden_clearance_angstrom")
            or 0.0
        )
    )

    rejection_reasons: list[str] = []
    unassessed_reasons: list[str] = []
    if closure.get("verdict") == "FAIL":
        rejection_reasons.append(f"closure:{closure.get('reason')}")
    elif closure.get("verdict") == "UNASSESSED":
        unassessed_reasons.append(f"closure:{closure.get('reason')}")

    if chirality.get("verdict") == "FAIL":
        rejection_reasons.append(
            f"chirality:inversions={chirality.get('inverted_centers')},proxy={chirality.get('proxy_residue_substitution_count')}"
        )
    elif chirality.get("verdict") == "UNASSESSED":
        unassessed_reasons.append("chirality:unassessed")

    rec_muts = int(rec_cons.get("total_receptor_mutations") or 0)
    if rec_muts > 0 or rec_cons.get("all_receptors_conserved") is False:
        rejection_reasons.append(f"receptor_mutations:{rec_muts}")

    cross_clashes = int(iface.get("cross_interface_severe_clashes") or 0) if iface else 0
    if cross_clashes > 0:
        rejection_reasons.append(f"cross_interface_clashes:{cross_clashes}")
    if intra_clashes is not None and intra_clashes > 0:
        rejection_reasons.append(f"intra_ring_clashes:{intra_clashes}")
    if forb_thr > 0.0 and forb_dist is not None and forb_dist < forb_thr:
        rejection_reasons.append(f"forbidden_clearance:{forb_dist:.3f}<{forb_thr:.3f}")

    if rejection_reasons:
        overall_verdict = "REJECTED"
        passed_all = False
    elif unassessed_reasons:
        overall_verdict = "INSUFFICIENT_EVIDENCE"
        passed_all = False
    else:
        overall_verdict = "PROMOTABLE"
        passed_all = True

    # Stage audited mmCIF always; publish passing-candidate.cif ONLY when passed_all is True
    assessed_cif = out / "assessed-candidate.cif"
    assessed_sha = _write_cif_copy(args.structure, assessed_cif)
    primary_rel = assessed_cif.name
    if passed_all:
        passing_cif = out / "passing-candidate.cif"
        shutil.copyfile(assessed_cif, passing_cif)
        primary_rel = passing_cif.name

    parent_lineage: list[dict[str, Any]] = []
    parent_cohort_path = Path(args.parent_cohort) if str(args.parent_cohort).strip() else None
    if parent_cohort_path and parent_cohort_path.is_file():
        try:
            pdoc = json.loads(parent_cohort_path.read_text(encoding="utf-8"))
            if isinstance(pdoc, dict) and str(pdoc.get("schema") or "").startswith("gx.candidate_cohort/"):
                parent_lineage = [dict(x) for x in (pdoc.get("lineage_chain") or ()) if isinstance(x, dict)]
        except Exception:
            pass

    member_id = args.parent_member_id.strip() or "stage1-mc-000"
    scores = [
        {"metric": "controls_passed", "value": int(controls_passed), "capability": CAPABILITY, "unit": "1"},
        {"metric": "closure_bond_angstrom", "value": closure.get("bond_length_angstrom"), "capability": CAPABILITY, "unit": "angstrom"},
        {"metric": "valid_backbone_fraction", "value": binder_inst.valid_backbone_fraction, "capability": CAPABILITY, "unit": "1"},
        {"metric": "valid_sidechain_atom_fraction", "value": binder_inst.valid_sidechain_atom_fraction, "capability": CAPABILITY, "unit": "1"},
        {"metric": "receptor_mutation_count", "value": rec_muts, "capability": CAPABILITY, "unit": "1"},
        {"metric": "intra_ring_clash_count", "value": intra_clashes, "capability": CAPABILITY, "unit": "1"},
    ]
    raw_measurements = {
        "controls_passed": int(controls_passed),
        "declared_connections": closure["declared_connections"],
        "closure_bond_length_angstrom": closure.get("bond_length_angstrom"),
        "valid_backbone_fraction": binder_inst.valid_backbone_fraction,
        "valid_sidechain_atom_fraction": binder_inst.valid_sidechain_atom_fraction,
        "receptor_mutation_count": rec_muts,
        "intra_ring_clash_count": intra_clashes,
        "cross_interface_severe_clashes": cross_clashes,
        "min_forbidden_clearance_angstrom": forb_dist,
        "d_aa_count": chirality.get("d_aa_count"),
        "inverted_chiral_centers": chirality.get("inverted_centers"),
    }
    verdicts_doc = {
        "geometry_verdict": "PASS" if closure.get("verdict") == "PASS" else ("FAIL" if closure.get("verdict") == "FAIL" else "UNASSESSED"),
        "chirality_verdict": chirality.get("verdict") if chirality.get("verdict") in ("PASS", "FAIL", "UNASSESSED") else "UNASSESSED",
        "receptor_conservation_verdict": "PASS" if rec_muts == 0 else "FAIL",
        "overall_verdict": overall_verdict,
        "passed_all": passed_all,
        "rejection_reasons": rejection_reasons,
        "insufficient_evidence_reasons": unassessed_reasons,
    }
    cand_state = {
        "member_id": member_id,
        "evaluation_id": f"{member_id}:stage1",
        "chemistry": assessed["chemistry"],
        "files": [{"artifact_ref": primary_rel, "format": "mmcif", "sha256": assessed_sha}],
        "chain_mapping": {
            "binder_chain": binder_chain,
            "receptor_chains": receptor_chains,
        },
        "chemical_identity": {
            "confirmed": chirality.get("verdict") != "FAIL" and rec_muts == 0,
            "comp_ids": list(binder_inst.comp_ids),
            "d_aa_count": chirality.get("d_aa_count", 0),
        },
        "closure": closure,
        "chirality_verification": chirality,
        "verdicts": verdicts_doc,
        "scores": scores,
        "raw_measurements": raw_measurements,
        "status_verdict": {"status": "PASS" if passed_all else ("FAIL" if rejection_reasons else "UNASSESSED")},
    }
    cohort = gbe.build_cohort_v4(
        job_id=f"stage1-{assessed_sha[:12]}",
        capability=CAPABILITY,
        stage="stage1",
        architecture_family="deterministic_geometry",
        stage_role="evaluation",
        target_id=str(spec.get("target_id") or "unspecified"),
        env_id=ENV_ID,
        chemistry=assessed["chemistry"],
        randomness={"mode": "deterministic", "seed": None},
        parent_lineage_chain=parent_lineage,
        candidates=[{
            "candidate_id": member_id,
            "sequence": binder_inst.sequence,
            "chemistry": assessed["chemistry"],
            "canonical_entity_key": assessed["canonical_key"],
            "states": [cand_state],
        }],
    )
    (out / "candidate-cohort.json").write_text(
        json.dumps(cohort, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    qc_summary = {
        "schema": "gx.macrocycle_stage1_qc/2",
        "capability": CAPABILITY,
        "target_id": spec.get("target_id"),
        "input_structure_sha256": _sha256_file(args.structure),
        "controls_passed": controls_passed,
        "controls_total": len(CONTROLS),
        "controls": control_rows,
        "denominators": {
            "evaluated": 1,
            "passed": 1 if passed_all else 0,
            "rejected": 1 if rejection_reasons else 0,
        },
        "binder_chain": binder_chain,
        "receptor_chains": receptor_chains,
        "member_entity_sha256": assessed["member_entity_sha256"],
        "member_entity_digest_version": assessed["member_entity_digest_version"],
        "closure": closure,
        "chirality": chirality,
        "receptor_conservation": rec_cons,
        "interface": iface,
        "intra_ring_clash_count": intra_clashes,
        "min_forbidden_clearance_angstrom": forb_dist,
        "verdicts": verdicts_doc,
        "passing_candidate_published": passed_all,
    }
    (out / "stage1-qc.json").write_text(
        json.dumps(qc_summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
