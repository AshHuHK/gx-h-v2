"""Transparent dual-forcefield PyRosetta paired thermodynamic-cycle ddG engine (`ref2015` + `beta_nov16`).

Readable, forkable single-file scientific primitive:
  - Evaluates each variant AND its site-matched WT control with identical local neighborhood repacking
    + Cartesian/torsion minimization across BOTH `ref2015` and `beta_nov16` (configurable via `--scorefxns`).
  - Reports decomposed interface binding (`ddg_bind_*`), complex stability (`ddg_total_*`),
    `dsasa`, and `delta_unsat_hbonds` in `ddg_cycle.csv` + `summary.json`.
  - Runnable via `gx_run('bio-pyrosetta-cycle@1', ...)` OR directly from native shell / Python import.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
import csv
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any

from _batch_utils import derive_item_seed, parse_batch_manifest, write_batch_outputs

GX_METHOD_SPEC = {
    "id": "bio-pyrosetta-cycle@1",
    "tier": "general",
    "description": "Dual-forcefield (ref2015 + beta_nov16) paired site-matched PyRosetta Cartesian/torsion thermodynamic-cycle PPI ddG engine.",
    "env_id": "gx-rosetta-mcp",
    "inputs": [
        {"role": "structure", "required": True},
        {"role": "variants", "required": False},
        {"role": "batch", "required": False},
    ],
    "outputs": [
        {"name": "ddg_cycle.csv", "object_type": "table"},
        {"name": "summary.json", "object_type": "bio.pyrosetta_cycle_summary/1"},
    ],
    "parameter_defaults": {
        "partner_chains": "A_B",
        "variant_list": "",
        "scorefxns": "ref2015,beta_nov16",
        "repack_radius": 8.0,
        "replicates": 2,
        "cartesian": True,
        "workers": 8,
        "seed": 42,
    },
    "resources": {"cpu_threads": 8, "memory_mib": 32768, "wall_seconds": 900},
    "method_card": {
        "family": "physics_energy",
        "mechanism": "pyrosetta_dual_forcefield_paired_thermodynamic_cycle",
        "applicable_domain": {
            "inputs": ["pdb", "mmcif", "ppi", "interface", "binding", "ddg", "pyrosetta", "ref2015", "beta_nov16", "cartesian", "cycle", "epistasis", "batch"],
        },
        "batch": {
            "input_role": "batch",
            "schema": "gx.batch/1",
            "warm_state": "warm_verified",
            "protocols": {"pyrosetta_cycle": "warm_verified"},
        },
    },
    "input_slots": {
        "structure": {"object_type": "bio.structure/1"},
        "variants": {"object_type": "table"},
        "batch": {"object_type": "gx.batch/1"},
    },
    "reusable": True,
}

_AA1_TO_3 = {
    "A": "ALA", "C": "CYS", "D": "ASP", "E": "GLU", "F": "PHE", "G": "GLY", "H": "HIS", "I": "ILE",
    "K": "LYS", "L": "LEU", "M": "MET", "N": "ASN", "P": "PRO", "Q": "GLN", "R": "ARG", "S": "SER",
    "T": "THR", "V": "VAL", "W": "TRP", "Y": "TYR",
}
_MUT_RE = re.compile(r"^(?:(?P<ch>[A-Za-z0-9]+):)?(?P<wt>[A-Z])(?P<pos>-?\d+)(?P<ins>[A-Za-z]?)(?P<mut>[A-Z])$")


def _parse_variants(vpath: Path | None, inline: str, batch_path: Path | None = None) -> list[tuple[str, list[dict[str, Any]]]]:
    raw: list[tuple[str, str]] = []
    if batch_path and batch_path.is_file():
        for it in parse_batch_manifest(batch_path):
            iid = str(it["item_id"])
            mraw = it.get("mutations") if it.get("mutations") is not None else (it.get("variant") or it.get("variant_id") or iid)
            mstr = "+".join(str(x).strip() for x in mraw) if isinstance(mraw, list) else str(mraw).strip()
            raw.append((iid, mstr))
    elif vpath and vpath.is_file():
        txt = vpath.read_text(encoding="utf-8", errors="replace").strip()
        lines = [ln for ln in txt.splitlines() if ln.strip()]
        if lines and ("," in lines[0] or "\t" in lines[0] or lines[0].strip().lower() in ("variant_id", "variant", "mutations")):
            delim = "\t" if ("\t" in lines[0] and "," not in lines[0]) else ","
            for row in csv.DictReader(lines, delimiter=delim):
                vid = str(row.get("variant_id") or row.get("id") or row.get("variant") or "").strip()
                ms = str(row.get("mutations") or row.get("mutations_pdb") or row.get("mutation") or vid).strip()
                if ms:
                    raw.append((vid or ms, ms))
        else:
            for ln in lines:
                if not ln.strip().startswith("#"):
                    raw.append((ln.strip(), ln.strip()))
    if inline.strip():
        for tok in re.split(r"[\s,;]+", inline.strip()):
            if tok:
                raw.append((tok, tok))
    out: list[tuple[str, list[dict[str, Any]]]] = []
    for vid, mstr in raw:
        pts: list[dict[str, Any]] = []
        for part in re.split(r"[+;,\s]+", mstr.strip()):
            if not part or part.upper() == "WT":
                continue
            m = _MUT_RE.match(part)
            if not m:
                raise ValueError(f"Unsupported mutation token {part!r} in {vid!r}")
            pts.append({"chain": m.group("ch") or "", "wt": m.group("wt"), "pos": int(m.group("pos")), "ins": m.group("ins") or "", "mut": m.group("mut")})
        out.append((vid, pts))
    return out


def _eval_pair_worker(task: dict[str, Any]) -> dict[str, Any]:
    try:
        import pyrosetta
        from pyrosetta.rosetta.core.kinematics import MoveMap
        from pyrosetta.rosetta.core.pack.task import TaskFactory
        from pyrosetta.rosetta.core.pack.task.operation import IncludeCurrent, OperateOnResidueSubset, PreventRepackingRLT, RestrictToRepackingRLT
        from pyrosetta.rosetta.core.select.residue_selector import NeighborhoodResidueSelector, NotResidueSelector, ResidueIndexSelector
        from pyrosetta.rosetta.protocols.analysis import InterfaceAnalyzerMover
        from pyrosetta.rosetta.protocols.minimization_packing import MinMover, PackRotamersMover
        from pyrosetta.rosetta.protocols.simple_moves import MutateResidue

        sfxns = list(task["scorefxns"])
        want_beta = any("beta" in s for s in sfxns)
        if not getattr(_eval_pair_worker, "_inited", False):
            flags = "-mute all -ignore_unrecognized_res true -ignore_zero_occupancy false -ex1 -ex2aro"
            if want_beta:
                flags += " -beta_nov16"
            pyrosetta.init(extra_options=flags, silent=True)
            _eval_pair_worker._inited = True

        pose_seed = int(task["seed"]) or 1
        cache_key = (task["pdb_path"], tuple(sfxns), pose_seed)
        if getattr(_eval_pair_worker, "_cache_key", None) != cache_key:
            pyrosetta.rosetta.basic.random.init_random_generators(pose_seed, "mt19937")
            _eval_pair_worker._base_pose = pyrosetta.pose_from_file(task["pdb_path"])
            _eval_pair_worker._sfxn_map = {}
            for sname in sfxns:
                sf = pyrosetta.create_score_function(sname)
                if task["cartesian"]:
                    sf.set_weight(pyrosetta.rosetta.core.scoring.cart_bonded, 0.5)
                    sf.set_weight(pyrosetta.rosetta.core.scoring.pro_close, 0.0)
                _eval_pair_worker._sfxn_map[sname] = sf
            _eval_pair_worker._cache_key = cache_key

        base_pose = _eval_pair_worker._base_pose
        pdb_info = base_pose.pdb_info()
        partners = str(task["partner_chains"])
        radius = float(task["repack_radius"])
        reps = max(1, int(task["replicates"]))
        use_cart = bool(task["cartesian"])

        def _relax_and_score(sfxn: Any, pts: list[dict[str, Any]], apply_muts: bool, rep_idx: int) -> dict[str, float]:
            h = hashlib.sha256(f"{task['seed']}:{task['variant_id']}:{rep_idx}:{apply_muts}".encode("utf-8")).digest()
            vseed = 1 + (int.from_bytes(h[:4], "big") % 2_000_000_000)
            pyrosetta.rosetta.basic.random.init_random_generators(vseed, "mt19937")
            pose = base_pose.clone()
            site_indices: list[int] = []
            for pt in pts:
                ic = pt["ins"] if len(pt["ins"]) == 1 else " "
                p_idx = pdb_info.pdb2pose(pt["chain"], int(pt["pos"]), ic)
                if p_idx <= 0:
                    raise ValueError(f"Residue {pt['chain']}:{pt['pos']}{ic.strip()} not found in pose")
                actual_wt = pose.residue(p_idx).name1()
                if actual_wt != pt["wt"]:
                    raise ValueError(f"WT mismatch at {pt['chain']}:{pt['pos']}: expected {pt['wt']!r}, got {actual_wt!r}")
                site_indices.append(p_idx)
                if apply_muts:
                    MutateResidue(p_idx, _AA1_TO_3[pt["mut"]]).apply(pose)

            if site_indices:
                nbr = NeighborhoodResidueSelector(ResidueIndexSelector(",".join(str(i) for i in sorted(set(site_indices)))), radius, True)
                tf = TaskFactory()
                tf.push_back(IncludeCurrent())
                tf.push_back(OperateOnResidueSubset(RestrictToRepackingRLT(), nbr))
                tf.push_back(OperateOnResidueSubset(PreventRepackingRLT(), NotResidueSelector(nbr)))
                PackRotamersMover(sfxn, tf.create_task_and_apply_taskoperations(pose)).apply(pose)
                mm = MoveMap()
                mm.set_bb(False)
                mm.set_chi(False)
                mm.set_jump(False)
                nbr_vec = nbr.apply(pose)
                for ri in range(1, pose.total_residue() + 1):
                    if nbr_vec[ri]:
                        mm.set_bb(ri, True)
                        mm.set_chi(ri, True)
                minm = MinMover(mm, sfxn, "lbfgs_armijo_nonmonotone", 0.01, True)
                if use_cart:
                    minm.cartesian(True)
                minm.max_iter(60)
                minm.apply(pose)

            tot = float(sfxn(pose))
            iam = InterfaceAnalyzerMover(partners)
            iam.set_scorefunction(sfxn)
            iam.set_pack_separated(True)
            iam.set_compute_interface_sc(False)
            iam.apply(pose)
            return {
                "total": tot,
                "dg_sep": float(iam.get_interface_dG()),
                "dsasa": float(iam.get_interface_delta_sasa()),
                "unsat": float(iam.get_interface_delta_hbond_unsat()),
            }

        row: dict[str, Any] = {"variant_id": task["variant_id"], "status": "SUCCEEDED", "n_mutations": len(task["pts"]), "error": ""}
        for sname in sfxns:
            sf = _eval_pair_worker._sfxn_map[sname]
            mut_reps = [_relax_and_score(sf, task["pts"], True, r) for r in range(reps)]
            wt_reps = [_relax_and_score(sf, task["pts"], False, r) for r in range(reps)]
            ddg_bind = sum(m["dg_sep"] - w["dg_sep"] for m, w in zip(mut_reps, wt_reps)) / reps
            ddg_tot = sum(m["total"] - w["total"] for m, w in zip(mut_reps, wt_reps)) / reps
            dsasa_d = sum(m["dsasa"] - w["dsasa"] for m, w in zip(mut_reps, wt_reps)) / reps
            unsat_d = sum(m["unsat"] - w["unsat"] for m, w in zip(mut_reps, wt_reps)) / reps
            tag = "beta16" if "beta" in sname else sname
            row[f"ddg_bind_{tag}"] = round(ddg_bind, 4)
            row[f"ddg_total_{tag}"] = round(ddg_tot, 4)
            if "dsasa_delta" not in row:
                row["dsasa_delta"] = round(dsasa_d, 2)
                row["delta_unsat_hbonds"] = round(unsat_d, 3)
        return row
    except Exception as exc:
        return {"variant_id": task.get("variant_id", "unknown"), "status": "FAILED", "n_mutations": len(task.get("pts") or ()), "error": f"{type(exc).__name__}: {exc}"}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--variants", type=Path, default=None)
    ap.add_argument("--batch", type=Path, default=None)
    ap.add_argument("--partner-chains", default="A_B")
    ap.add_argument("--variant-list", default="")
    ap.add_argument("--scorefxns", default="ref2015,beta_nov16")
    ap.add_argument("--repack-radius", type=float, default=8.0)
    ap.add_argument("--replicates", type=int, default=2)
    ap.add_argument("--cartesian", default="true")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    t0 = time.monotonic()
    args.out.mkdir(parents=True, exist_ok=True)
    sfxns = [s.strip() for s in args.scorefxns.split(",") if s.strip()]
    use_cart = str(args.cartesian).strip().lower() not in ("0", "false", "no")
    variants = _parse_variants(args.variants, args.variant_list, args.batch)
    if not variants:
        raise ValueError("bio-pyrosetta-cycle@1 requires at least one variant via --variants, --variant-list, or --batch")

    src_pdb = args.structure
    tmp_cif: Path | None = None
    if args.structure.suffix.lower() in (".cif", ".mmcif"):
        hroot = Path(os.environ["GX_HARNESS_ROOT"]).resolve() if os.environ.get("GX_HARNESS_ROOT") else Path(__file__).resolve().parents[3]
        sroot = Path(os.environ["GX_SCIENCE_ROOT"]).resolve() if os.environ.get("GX_SCIENCE_ROOT") else next(
            (c.resolve() for c in (hroot.parent / "science-root", hroot.parent.parent.parent / "gx" / "science-root") if c.is_dir()),
            hroot.parent / "science-root",
        )
        cyc_py = sroot / "conda/envs/gx-cycpep-tools/bin/python"
        tf0 = tempfile.NamedTemporaryFile(suffix=".pdb", delete=False)
        tf0.close()
        tmp_cif = Path(tf0.name)
        cproc = subprocess.run([str(cyc_py), "-B", "-c", "import sys, gemmi; gemmi.read_structure(sys.argv[1]).write_pdb(sys.argv[2])", str(args.structure), str(tmp_cif)], capture_output=True, text=True)
        if cproc.returncode != 0:
            tmp_cif.unlink(missing_ok=True)
            raise RuntimeError(f"mmCIF->PDB conversion failed: {cproc.stderr}")
        src_pdb = tmp_cif

    keep = set(args.partner_chains.replace("_", ""))
    clean_lines = [
        ln for ln in src_pdb.read_text(encoding="utf-8", errors="replace").splitlines()
        if (not ln.startswith(("ATOM  ", "HETATM")))
        or (ln[21:22].strip() in keep and ln[17:20].strip() not in ("HOH", "WAT"))
    ]
    tf = tempfile.NamedTemporaryFile(suffix=".pdb", mode="w", delete=False)
    tf.write("\n".join(clean_lines) + "\n")
    tf.close()
    tmp_pdb = Path(tf.name)
    try:
        tasks = [
            {
                "variant_id": vid, "pts": pts, "pdb_path": str(tmp_pdb),
                "partner_chains": args.partner_chains, "scorefxns": sfxns,
                "repack_radius": args.repack_radius, "replicates": args.replicates,
                "cartesian": use_cart, "seed": derive_item_seed(args.seed, vid, {"pts": pts, "sfxns": sfxns}),
            }
            for vid, pts in variants
        ]
        n_workers = max(1, min(int(args.workers), len(tasks) or 1))
        if n_workers == 1:
            rows = [_eval_pair_worker(t) for t in tasks]
        else:
            ctx = multiprocessing.get_context("spawn")
            with ProcessPoolExecutor(max_workers=n_workers, mp_context=ctx) as ex:
                rows = list(ex.map(_eval_pair_worker, tasks))
    finally:
        tmp_pdb.unlink(missing_ok=True)
        if tmp_cif is not None:
            tmp_cif.unlink(missing_ok=True)

    fnames = ["variant_id", "status", "n_mutations"]
    for sname in sfxns:
        tag = "beta16" if "beta" in sname else sname
        fnames.extend([f"ddg_bind_{tag}", f"ddg_total_{tag}"])
    fnames.extend(["dsasa_delta", "delta_unsat_hbonds", "error"])
    with (args.out / "ddg_cycle.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fnames, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    n_succ = sum(1 for r in rows if r.get("status") == "SUCCEEDED")
    n_fail = len(rows) - n_succ
    elapsed = round(time.monotonic() - t0, 2)
    extra = {
        "schema": "bio.pyrosetta_cycle_summary/1", "method": "bio-pyrosetta-cycle@1", "protocol": "pyrosetta_cycle",
        "scorefxns": sfxns, "cartesian": use_cart, "replicates": args.replicates,
        "n_total": len(rows), "n_succeeded": n_succ, "n_failed": n_fail,
        "gx_metrics": {"n_variants": len(rows), "n_failed": n_fail, "elapsed_s": elapsed},
    }
    if args.batch and args.batch.is_file():
        recs = [{"item_id": r["variant_id"], "index": i, "status": r["status"], "error": r.get("error", "")} for i, r in enumerate(rows)]
        summary = write_batch_outputs(args.out, method="bio-pyrosetta-cycle@1", protocol="pyrosetta_cycle", warm_state="warm_verified", records=recs, extra_summary=extra)
    else:
        summary = {"status": "SUCCEEDED" if n_fail == 0 else ("PARTIAL" if n_succ > 0 else "FAILED"), **extra}
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    if n_succ == 0 and rows:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
