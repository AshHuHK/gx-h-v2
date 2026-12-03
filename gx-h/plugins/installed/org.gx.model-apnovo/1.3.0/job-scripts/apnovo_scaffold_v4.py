#!/usr/bin/env python3
"""Scaffold a protein around a catalytic motif with AP.Novo (@3) and verify DIRECTLY on predicted *.cif.

Fixes F10 defect in @2:
- NEVER verifies catalytic placement solely by reading upstream's `*_motif.cif` ground-truth file.
- Reads residue mapping, identifying sidechain atoms, segment `layout_ok`, and 3D catalytic motif
  Kabsch geometry (det(R) = +1 via `gx_struct_math`) DIRECTLY on the predicted output structure (`*.cif`),
  using `*_motif.cif` (or the input active site) ONLY to identify which residue positions were targeted
  and as the 3D geometric reference.
- Perturbing coordinates or identities in the predicted `*.cif` while leaving `*_motif.cif` fixed
  MUST fail `motif_landed`.
- `layout_consistent` (`layout_ok`) is strictly required for `motif_landed = True`.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any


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

IDENTIFYING: dict[str, tuple[str, ...]] = {
    "GLU": ("CG", "CD", "OE1", "OE2"), "ASP": ("CG", "OD1", "OD2"),
    "SER": ("OG",), "THR": ("OG1",), "CYS": ("SG",), "LYS": ("CD", "CE", "NZ"),
    "ARG": ("CD", "NE", "CZ"), "HIS": ("CG", "ND1", "CE1", "NE2"),
    "TYR": ("CG", "CZ", "OH"), "ASN": ("CG", "OD1", "ND2"), "GLN": ("CD", "OE1", "NE2"),
    "TRP": ("CG", "CD1", "NE1"), "MET": ("CG", "SD", "CE"), "PHE": ("CG", "CZ"),
    "ALA": ("CB",), "VAL": ("CG1", "CG2"), "LEU": ("CG", "CD1", "CD2"), "ILE": ("CG1", "CG2", "CD1"),
    "PRO": ("CG", "CD"), "GLY": ("N", "CA", "C"),
}


def digest(path: Path) -> str:
    out = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            out.update(chunk)
    return out.hexdigest()


def declared_motif(spec: dict[str, Any]) -> list[dict[str, Any]]:
    site = (spec.get("design_constraints") or {}).get("catalytic_site")
    if not isinstance(site, list) or not site:
        raise SystemExit("design_constraints.catalytic_site must list catalytic residues with chain, residue_name, residue_number")
    out = []
    for entry in site:
        if not isinstance(entry, dict):
            raise SystemExit("each catalytic_site entry must be an object")
        for field in ("chain", "residue_name", "residue_number"):
            if field not in entry:
                raise SystemExit(f"catalytic_site entry missing {field}: {entry}")
        out.append(dict(entry))
    return out


def segment_ranges(motif_str: str) -> list[tuple[int, int]]:
    tail = motif_str.split("|", 1)[1] if "|" in motif_str else motif_str
    tail = tail.split("/", 1)[0]
    ranges = []
    for piece in tail.split(","):
        piece = piece.strip()
        match = re.fullmatch(r"(\d+)-(\d+)", piece)
        if match:
            ranges.append((int(match.group(1)), int(match.group(2))))
    return ranges


def verify_motif_on_predicted(
    predicted_cif: Path,
    declared: list[dict[str, Any]],
    motif_str: str,
    *,
    motif_ref_cif: Path | None = None,
    max_motif_rmsd_angstrom: float = 2.0,
) -> dict[str, Any]:
    """Verify catalytic residue identity, identifying sidechain atoms, layout_ok, and 3D geometry
    DIRECTLY on the predicted output structure (`predicted_cif`), NEVER trusting `*_motif.cif` alone!
    """
    pred = sm.parse_structure_file(predicted_cif)
    if not pred.chains:
        return {
            "verified_on": predicted_cif.name,
            "placed": [],
            "declared": declared,
            "missing_identities": {e["residue_name"]: 1 for e in declared},
            "layout_consistent": False,
            "geometry_ok": False,
            "motif_rmsd_angstrom": None,
            "motif_landed": False,
            "why": f"Predicted structure {predicted_cif.name} has no parseable polymer chains.",
        }

    design_chain = max(pred.chains.values(), key=lambda c: c.length)
    pred_by_auth = design_chain.by_auth_seq()

    # Determine target positions in predicted structure:
    # If motif_ref_cif exists (upstream's *_motif.cif), read ONLY the target residue indices & reference 3D coords from it,
    # then inspect EVERY residue identity, atom, and 3D coordinate STRICTLY on `predicted_cif`!
    target_positions: list[tuple[str, int, str, sm.ResidueRecord | None]] = []
    if motif_ref_cif is not None and motif_ref_cif.is_file():
        mref = sm.parse_structure_file(motif_ref_cif)
        for ch in mref.chains.values():
            for res in ch.residues:
                rname = res.comp_id.upper()
                # Non-ALA residues carrying identifying sidechains in *_motif.cif mark the placed motif slots
                wanted = IDENTIFYING.get(rname)
                if rname != "ALA" and wanted and set(wanted) <= set(res.atoms.keys()):
                    target_positions.append((ch.chain_id, res.auth_seq_id, rname, res))
    else:
        for entry in declared:
            target_positions.append((str(entry["chain"]), int(entry["residue_number"]), str(entry["residue_name"]).upper(), None))

    placed: list[dict[str, Any]] = []
    ref_pts: list[tuple[float, float, float]] = []
    pred_pts: list[tuple[float, float, float]] = []
    identity_mismatches: list[dict[str, Any]] = []
    atom_missing_errors: list[str] = []

    for m_chain, m_num, expected_resname, ref_res in sorted(target_positions, key=lambda t: (t[0], t[1])):
        p_ch = pred.chain(m_chain) or design_chain
        p_res = p_ch.by_auth_seq().get(m_num)
        if p_res is None:
            identity_mismatches.append({"chain": m_chain, "residue_number": m_num, "expected": expected_resname, "observed": None})
            continue
        obs_name = p_res.comp_id.upper()
        wanted_atoms = IDENTIFYING.get(expected_resname, ("N", "CA", "C"))
        present_atoms = set(p_res.atoms.keys())
        if obs_name != expected_resname:
            identity_mismatches.append({"chain": p_ch.chain_id, "residue_number": m_num, "expected": expected_resname, "observed": obs_name})
            continue
        missing_a = sorted(set(wanted_atoms) - present_atoms)
        if missing_a:
            atom_missing_errors.append(f"{p_ch.chain_id}:{m_num}:{obs_name} missing {missing_a}")
            continue
        placed.append({
            "chain": p_ch.chain_id,
            "residue_number": m_num,
            "residue_name": obs_name,
            "atoms": sorted(present_atoms),
        })
        if ref_res is not None:
            for aname in ("N", "CA", "C", *wanted_atoms):
                ra = ref_res.atoms.get(aname)
                pa = p_res.atoms.get(aname)
                if ra is not None and pa is not None:
                    ref_pts.append(ra.coord)
                    pred_pts.append(pa.coord)

    wanted_names = collections.Counter(str(e["residue_name"]).upper() for e in declared)
    placed_names = collections.Counter(p["residue_name"] for p in placed)
    missing = {
        name: wanted_names[name] - placed_names.get(name, 0)
        for name in wanted_names
        if placed_names.get(name, 0) < wanted_names[name]
    }

    # Segment layout check on predicted structure
    positions = sorted(entry["residue_number"] for entry in placed if entry["chain"] == design_chain.chain_id)
    declared_ranges = segment_ranges(motif_str)
    segments: list[int] = []
    cursor = 0
    for pos in positions:
        segments.append(pos - 1 - cursor)
        cursor = pos
    segments.append(design_chain.length - cursor)
    if declared_ranges:
        layout_ok = (
            len(segments) == len(declared_ranges)
            and all(low <= length <= high for length, (low, high) in zip(segments, declared_ranges))
        )
    else:
        layout_ok = bool(placed)

    # 3D catalytic motif geometry check on predicted coordinates (proper Kabsch det(R)=+1).
    # Phase 1C-1: Missing independent reference motif coordinates MUST leave geometry_ok=None (UNASSESSED)
    # and passed=0 — NEVER default geometry_ok=True!
    motif_rmsd: float | None = None
    geometry_ok: bool | None = None
    geometry_status = "UNASSESSED"
    if len(ref_pts) >= 3 and len(ref_pts) == len(pred_pts):
        fit = sm.kabsch_align_proper(mobile_pts=pred_pts, ref_pts=ref_pts)
        motif_rmsd = round(float(fit["rmsd_angstrom"]), 4)
        geometry_ok = bool(motif_rmsd <= max_motif_rmsd_angstrom)
        geometry_status = "PASS" if geometry_ok else "FAIL"
    elif motif_ref_cif is not None:
        geometry_ok = False
        geometry_status = "FAIL"

    motif_landed = bool(
        not missing
        and not identity_mismatches
        and not atom_missing_errors
        and bool(placed)
        and layout_ok
        and (geometry_ok is True)
    )

    reasons: list[str] = []
    if missing:
        reasons.append(f"missing_identities={missing}")
    if identity_mismatches:
        reasons.append(f"predicted_identity_mismatches={identity_mismatches}")
    if atom_missing_errors:
        reasons.append(f"missing_sidechain_atoms={atom_missing_errors}")
    if not layout_ok:
        reasons.append(f"layout_inconsistent(segments={segments}, declared_ranges={declared_ranges})")
    if geometry_ok is None:
        reasons.append("motif_geometry_unassessed(missing_independent_reference_motif_coordinates)")
    elif geometry_ok is False:
        reasons.append(f"motif_geometry_rmsd_failed(rmsd={motif_rmsd}, max={max_motif_rmsd_angstrom})")

    return {
        "verified_on": predicted_cif.name,
        "reference_motif_file": motif_ref_cif.name if motif_ref_cif else None,
        "placed": placed,
        "declared": declared,
        "missing_identities": missing,
        "identity_mismatches": identity_mismatches,
        "atom_missing_errors": atom_missing_errors,
        "design_chain": design_chain.chain_id,
        "design_length": design_chain.length,
        "scaffold_segments": segments,
        "declared_segment_ranges": [list(r) for r in declared_ranges],
        "layout_consistent": bool(layout_ok),
        "motif_rmsd_angstrom": motif_rmsd,
        "max_motif_rmsd_angstrom": max_motif_rmsd_angstrom,
        "geometry_ok": geometry_ok,
        "geometry_status": geometry_status,
        "motif_landed": motif_landed,
        "why": (
            "verified directly on predicted output CIF: catalytic identities, sidechains, layout_ok, and 3D motif geometry passed"
            if motif_landed
            else "; ".join(reasons)
        ),
    }


def _motif_string(declared: list[dict[str, Any]], low: int, high: int) -> str:
    heads = ",".join(f"{entry['chain']}{entry['residue_number']}" for entry in declared)
    runs = ["10-" + str(max(10, high))]
    for _ in declared:
        runs.extend(["{}", "2-" + str(max(2, high))])
    runs[-1] = "10-" + str(max(10, high))
    return f"{heads}|{','.join(runs)}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--source-tree", required=True, type=Path)
    ap.add_argument("--weights", required=True, type=Path)
    ap.add_argument("--num-designs", default=1, type=int)
    ap.add_argument("--num-sampling-steps", default=200, type=int)
    ap.add_argument("--seed-start", default=0, type=int)
    ap.add_argument("--seq-length-min", default=120, type=int)
    ap.add_argument("--seq-length-max", default=160, type=int)
    ap.add_argument("--verify-existing-dir", default="", help="Optional offline verification of existing AP.Novo designs dir")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    (out / "designs").mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    declared = declared_motif(spec)
    motif_str = (spec.get("design_constraints") or {}).get("motif_str") or _motif_string(
        declared, args.seq_length_min, args.seq_length_max
    )

    if args.verify_existing_dir:
        designs_dir = Path(args.verify_existing_dir)
        structures = sorted(p for p in designs_dir.glob("*.cif") if not p.name.endswith("_motif.cif"))
        resolved = args.source_tree / "src"
    else:
        tree = args.source_tree.resolve()
        entry = tree / "run_generator.py"
        if not entry.is_file():
            raise SystemExit(f"no run_generator.py in {tree}")
        if not (args.weights / "generator.bin.zst").is_file():
            raise SystemExit(f"{args.weights} does not hold generator.bin.zst")
        ipc = Path(tempfile.mkdtemp(prefix="gxapn-", dir=os.environ.get("GX_SHORT_TMPDIR", "/tmp")))
        if len(str(ipc)) > 70:
            raise SystemExit(f"IPC directory {ipc} exceeds 70 chars")
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(
            [str(tree / "src")] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else [])
        )}
        env["TMPDIR"] = str(ipc)
        env["NUMPY_MADVISE_HUGEPAGE"] = "0"
        resolved = tree / "src"
        manifest = {
            "defaults": {"num_designs": args.num_designs, "seed_start": args.seed_start,
                         "num_sampling_steps": args.num_sampling_steps},
            "designs": [{
                "name": spec.get("target_id") or "design",
                "output_prefix": "design",
                "description": f"GX {spec.get('target_id') or 'design'}",
                "input_file": str(args.structure.resolve()),
                "motif_str": motif_str,
                "motif_atoms": (spec.get("design_constraints") or {}).get("motif_atoms", ""),
                "seq_length": f"{args.seq_length_min}-{args.seq_length_max}",
                "is_author_naming": True,
            }],
        }
        manifest_path = out / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        log = out / "upstream-run.log"
        argv = [os.environ.get("GX_APNOVO_PYTHON", "python"), "-u", str(entry),
                "--manifest", str(manifest_path), "--model_dir", str(args.weights.resolve()),
                "--output_dir", str(out / "designs")]
        with log.open("w", encoding="utf-8") as handle:
            handle.write(" ".join(argv) + "\n\n")
            handle.flush()
            code = subprocess.call(argv, stdout=handle, stderr=subprocess.STDOUT, env=env, cwd=tree)
        designs_dir = out / "designs"
        structures = sorted(p for p in designs_dir.glob("*.cif") if not p.name.endswith("_motif.cif"))
        if code != 0 or not structures:
            raise SystemExit(f"run_generator exited {code} with {len(structures)} structure(s)")

    finished = dt.datetime.now(dt.timezone.utc)
    candidates: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for pos, pred_path in enumerate(structures):
        motif_cif = pred_path.with_name(pred_path.stem + "_motif.cif")
        check = verify_motif_on_predicted(
            pred_path,
            declared,
            motif_str,
            motif_ref_cif=motif_cif if motif_cif.is_file() else None,
        )
        record = {
            "candidate_id": f"apnovo-{pos:03d}",
            "chemistry": {"kind": "linear", "length": check["design_length"]},
            "structure": {
                "path": pred_path.name,
                "sha256": digest(pred_path),
                "motif_path": motif_cif.name if motif_cif.is_file() else None,
            },
            "motif_verification": check,
            "provenance_routes": [{"stage": "motif_scaffolding", "capability": "apnovo-motif-scaffold@4", "seed": args.seed_start + pos}],
            "scores": [],
            "filters": [
                {"metric": "motif_landed", "passed": check["motif_landed"], "why": check["why"]},
                {"metric": "segment_layout_consistent", "passed": check["layout_consistent"],
                 "why": f"segments {check['scaffold_segments']} vs {check['declared_segment_ranges']}"},
                {"metric": "motif_geometry_ok", "passed": check["geometry_ok"],
                 "why": f"motif_rmsd_angstrom={check['motif_rmsd_angstrom']}"},
            ],
        }
        if check["motif_landed"]:
            candidates.append(record)
        else:
            rejected.append({"structure": pred_path.name, "why": check["why"], "verification": check})

    cohort = {
        "schema": "gx.candidate_cohort/1",
        "cohort_id": f"apnovo4-{started:%Y%m%dT%H%M%SZ}",
        "target_id": spec.get("target_id"),
        "produced_by": {
            "capability": "apnovo-motif-scaffold@4",
            "env_id": "alphaprotein_novo",
            "model_identity": {"library_resolved_to": str(resolved), "operator_version": sm.OPERATOR_VERSION},
            "randomness": {"seed": args.seed_start, "pinned": True},
        },
        "conditioning_applied": {"catalytic_site": declared, "motif_str": motif_str, "is_author_naming": True},
        "candidates": candidates,
        "rejected": rejected,
        "denominators": {
            "generated": len(structures),
            "distinct_entities": len(candidates),
            "evaluated": len(structures),
            "passed": len(candidates),
            "motif_verification_failed": len(rejected),
        },
        "limitations": "Verified directly on predicted output *.cif via gx_struct_math (identities, sidechains, layout_ok, and 3D motif RMSD).",
        "timing": {"started": started.isoformat(), "finished": finished.isoformat(),
                   "wall_seconds": round((finished - started).total_seconds(), 2)},
    }
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    if not (out / "upstream-run.log").is_file():
        (out / "upstream-run.log").write_text("offline verify_existing_dir run\n", encoding="utf-8")
    print(json.dumps({"generated": len(structures), "motif_verified": len(candidates), "motif_failed": len(rejected)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
