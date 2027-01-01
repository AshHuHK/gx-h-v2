"""Zero-boilerplate all-atom physics primitive: parallel PyRosetta interface/mutant ddG & GPU GNINA CNN docking.

Protocols (zero `target_spec`!):
  - `pyrosetta_ddg` (default): parallel 224-core PyRosetta `beta_nov16` local neighborhood repacking +
    `InterfaceAnalyzerMover` dG_separated / ddG_bind / dSASA / delta_unsatHbonds / energy decomposition
    for ANY multi-chain PDB/mmCIF + variant list/CSV!
  - `pyrosetta_interface`: wild-type interface energetics & packing audit on any multi-chain complex.
  - `gnina_dock`: 3D-CNN protein-ligand docking from raw receptor PDB/mmCIF + SMILES/SDF + pocket residues or autobox ligand.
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
import sys
import tempfile
import time
from typing import Any

from _batch_utils import derive_item_seed, item_out_dir, parse_batch_manifest, write_batch_outputs
from _item_cache import code_fingerprint, compute_item_key, lookup_items, store_items

GX_METHOD_SPEC = {
    "id": "bio-physics-energy@1",
    "tier": "general",
    "description": "All-atom physics engine: GNINA 3D-CNN protein-ligand docking and fast PyRosetta beta_nov16 initial screen for mutant/interface ddG_bind.",
    "env_id": "gx-rosetta-mcp",
    "inputs": [
        {"role": "structure", "required": True},
        {"role": "variants", "required": False},
        {"role": "ligands", "required": False},
        {"role": "autobox_ligand", "required": False},
        {"role": "batch", "required": False},
    ],
    "outputs": [
        {"name": "summary.json", "object_type": "bio.physics_summary/1"},
    ],
    "parameter_defaults": {
        "protocol": "pyrosetta_ddg",
        "partner_chains": "A_B",
        "variant_list": "",
        "ligand_smiles": "",
        "pocket_residues": "",
        "repack_radius": 8.0,
        "replicates": 1,
        "workers": 8,
        "exhaustiveness": 8,
        "num_modes": 9,
        "device": "cpu",
        "seed": 42,
    },
    "resources": {"cpu_threads": 8, "memory_mib": 32768, "wall_seconds": 1200},
    "gpu_resources": {
        "gpu": {"count": 1, "memory_mib": 8192, "scope": "physics_docking"},
        "cpu_threads": 4,
        "memory_mib": 16384,
        "wall_seconds": 1200,
    },
    "method_card": {
        "family": "physics_energy",
        "mechanism": "pyrosetta_all_atom_ddg_and_gnina_cnn_docking",
        "applicable_domain": {"inputs": ["pdb", "mmcif", "ppi", "interface", "binding", "ddg", "epistasis", "ligand", "dock", "docking", "gnina", "pyrosetta", "cartesian", "smiles", "batch"]},
        "contract": {
            "protocols": "pyrosetta_ddg (local repacking), pyrosetta_cart (Cartesian backbone+sidechain relaxation), pyrosetta_interface (WT audit), gnina_dock (GPU 3D-CNN docking)",
            "partner_chains": "group1_group2 underscore format (e.g. 'A_B' or 'ABC_DE')",
            "variant_syntax": "Ch:WTposMT joined by '+' for multi-mutants; CSV columns 'mutations' or 'variant_id' supported",
            "score_semantics": "Rosetta Energy Units (REU); negative ddG_bind_reu favors tighter binding",
        },
        "batch": {
            "input_role": "batch",
            "schema": "gx.batch/1",
            "warm_state": "pyrosetta_warm_verified_gnina_cli_unverified",
            "protocols": {
                "pyrosetta_ddg": "warm_verified",
                "pyrosetta_cart": "warm_verified",
                "pyrosetta_interface": "warm_verified",
                "gnina_dock": "batch_supported_warm_unverified",
            },
        },
    },
    "input_slots": {
        "structure": {"object_type": "bio.structure/1"},
        "variants": {"object_type": "table"},
        "ligands": {"object_type": "ligand"},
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


def _science_root() -> Path:
    if os.environ.get("GX_SCIENCE_ROOT"):
        return Path(os.environ["GX_SCIENCE_ROOT"]).resolve()
    hroot = Path(os.environ["GX_HARNESS_ROOT"]).resolve() if os.environ.get("GX_HARNESS_ROOT") else Path(__file__).resolve().parents[3]
    for c in (hroot.parent / "science-root", hroot.parent.parent.parent / "gx" / "science-root"):
        if c.is_dir():
            return c.resolve()
    return hroot.parent / "science-root"


def _parse_variants(vpath: Path | None, inline: str) -> list[tuple[str, list[dict[str, Any]]]]:
    raw: list[tuple[str, str]] = []
    if vpath and vpath.is_file():
        txt = vpath.read_text(encoding="utf-8", errors="replace").strip()
        if txt.startswith(("[", "{")):
            doc = json.loads(txt)
            items = doc.get("variants") if isinstance(doc, dict) else doc
            for it in items or ():
                if isinstance(it, str):
                    raw.append((it, it))
                elif isinstance(it, dict):
                    vid = str(it.get("variant_id") or it.get("id") or "")
                    ms = it.get("mutations") or it.get("mutations_pdb") or vid
                    mstr = "+".join(ms) if isinstance(ms, list) else str(ms)
                    raw.append((vid or mstr, mstr))
        else:
            rdr = csv.DictReader(txt.splitlines())
            cols = list(rdr.fieldnames or ())
            ic = next((c for c in ("variant_id", "id", "variant", "mutant") if c in cols), cols[0])
            mc = next((c for c in ("mutations", "mutation", "mutations_pdb", "variant_id") if c in cols), ic)
            for row in rdr:
                vid = str(row.get(ic) or "").strip()
                ms = str(row.get(mc) or vid).strip()
                if vid or ms:
                    raw.append((vid or ms, ms))
    if inline.strip():
        for tok in re.split(r"[,;\n]+", inline.strip()):
            if tok.strip():
                raw.append((tok.strip(), tok.strip()))
    parsed: list[tuple[str, list[dict[str, Any]]]] = []
    for vid, mstr in raw:
        if mstr.upper() == "WT":
            parsed.append((vid, []))
            continue
        pts = []
        seen_pos: set[tuple[str, int, str]] = set()
        for t in [x.strip() for x in re.split(r"[+/\s]+", mstr) if x.strip()]:
            m = _MUT_RE.match(t) or re.match(r"^(?P<wt>[A-Z])(?P<ch>[A-Z])(?P<pos>-?\d+)(?P<ins>[A-Za-z]?)(?P<mut>[A-Z])$", t)
            if not m:
                raise ValueError(f"Unrecognized mutation token {t!r}")
            pk = (m.group("ch") or "A", int(m.group("pos")), m.group("ins") or " ")
            if pk in seen_pos:
                raise ValueError(f"Duplicate mutation position {pk[0]}:{pk[1]}{pk[2].strip()} in variant {vid!r}")
            seen_pos.add(pk)
            pts.append({"chain": pk[0], "wt": m.group("wt"), "pos": pk[1], "ins": pk[2], "mut": m.group("mut")})
        parsed.append((vid, pts))
    return parsed


def _eval_pyrosetta_worker(task: dict[str, Any]) -> dict[str, Any]:
    try:
        import pyrosetta
        from pyrosetta.rosetta.core.kinematics import MoveMap
        from pyrosetta.rosetta.core.pack.task import TaskFactory
        from pyrosetta.rosetta.core.pack.task.operation import IncludeCurrent, OperateOnResidueSubset, PreventRepackingRLT, RestrictToRepackingRLT
        from pyrosetta.rosetta.core.select.residue_selector import NeighborhoodResidueSelector, NotResidueSelector, ResidueIndexSelector
        from pyrosetta.rosetta.protocols.analysis import InterfaceAnalyzerMover
        from pyrosetta.rosetta.protocols.minimization_packing import MinMover, PackRotamersMover
        from pyrosetta.rosetta.protocols.simple_moves import MutateResidue

        use_cart = bool(task.get("cartesian"))
        sfxn_name = "beta_nov16_cart" if use_cart else "beta_nov16"
        if not getattr(_eval_pyrosetta_worker, "_inited", False):
            flags = "-mute all -beta_nov16 -ignore_unrecognized_res true -constant_seed -jran 42"
            if use_cart:
                flags += " -beta_nov16_cart"
            pyrosetta.init(flags)
            _eval_pyrosetta_worker._inited = True

        # Shared pose_seed guarantees identical missing-atom/H pose construction for BOTH mutants and matched WT (closes P0-23!)
        pose_seed = int(task.get("pose_seed", task["seed"])) or 1
        cache_key = (task["pdb_path"], sfxn_name, pose_seed)
        if getattr(_eval_pyrosetta_worker, "_cache_key", None) != cache_key:
            pyrosetta.rosetta.basic.random.init_random_generators(pose_seed, "mt19937")
            _eval_pyrosetta_worker._sfxn = pyrosetta.create_score_function(sfxn_name)
            _eval_pyrosetta_worker._base_pose = pyrosetta.pose_from_file(task["pdb_path"])
            _eval_pyrosetta_worker._cache_key = cache_key

        sfxn = _eval_pyrosetta_worker._sfxn
        base_pose = _eval_pyrosetta_worker._base_pose
        pdb_info = base_pose.pdb_info()
        partners = str(task["partner_chains"])
        radius = float(task["repack_radius"])
        reps = max(1, int(task["replicates"]))

        def _run_once(pts: list[dict[str, Any]], rep_idx: int) -> dict[str, float]:
            seed_lbl = str(task.get("seed_key") or task["variant_id"])
            h = hashlib.sha256(f"{task['seed']}:{seed_lbl}:{rep_idx}".encode("utf-8")).digest()
            vseed = 1 + (int.from_bytes(h[:4], "big") % 2_000_000_000)
            pyrosetta.rosetta.basic.random.init_random_generators(vseed, "mt19937")

            pose = base_pose.clone()
            mut_indices: list[int] = []
            seen_mut_pos: set[int] = set()
            for pt in pts:
                ic = pt["ins"] if len(pt["ins"]) == 1 else " "
                p_idx = pdb_info.pdb2pose(pt["chain"], int(pt["pos"]), ic)
                if p_idx <= 0:
                    raise ValueError(f"Residue {pt['chain']}:{pt['pos']}{ic.strip()} not found in pose")
                if p_idx in seen_mut_pos:
                    raise ValueError(f"Duplicate mutation position {pt['chain']}:{pt['pos']}{ic.strip()} in variant")
                seen_mut_pos.add(p_idx)
                actual_wt = pose.residue(p_idx).name1()
                if actual_wt != pt["wt"]:
                    raise ValueError(f"WT mismatch at {pt['chain']}:{pt['pos']}{ic.strip()}: expected {pt['wt']!r}, pose has {actual_wt!r}")
                mut_indices.append(p_idx)
                MutateResidue(p_idx, _AA1_TO_3[pt["mut"]]).apply(pose)

            if mut_indices:
                ref_indices = mut_indices
            else:
                ref_indices = sorted({
                    pdb_info.pdb2pose(rp["chain"], int(rp["pos"]), rp["ins"] if len(rp["ins"]) == 1 else " ")
                    for rp in task["ref_repack_pts"]
                    if pdb_info.pdb2pose(rp["chain"], int(rp["pos"]), rp["ins"] if len(rp["ins"]) == 1 else " ") > 0
                })
            if ref_indices:
                idx_str = ",".join(str(i) for i in sorted(set(ref_indices)))
                nbr = NeighborhoodResidueSelector(ResidueIndexSelector(idx_str), radius, True)
                tf = TaskFactory()
                tf.push_back(IncludeCurrent())
                tf.push_back(OperateOnResidueSubset(RestrictToRepackingRLT(), nbr))
                tf.push_back(OperateOnResidueSubset(PreventRepackingRLT(), NotResidueSelector(nbr)))
                PackRotamersMover(sfxn, tf.create_task_and_apply_taskoperations(pose)).apply(pose)
                if use_cart:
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
                    minm.cartesian(True)
                    minm.max_iter(60)
                    minm.apply(pose)

            total_e = float(sfxn(pose))
            out_m = {"total_score": total_e}
            if "_" in partners:
                iam = InterfaceAnalyzerMover(partners)
                iam.set_scorefunction(sfxn)
                iam.set_pack_separated(True)
                iam.set_compute_interface_sc(False)
                iam.apply(pose)
                out_m["dg_separated"] = float(iam.get_interface_dG())
                out_m["dsasa"] = float(iam.get_interface_delta_sasa())
                out_m["delta_unsat_hbonds"] = float(iam.get_interface_delta_hbond_unsat())
            return out_m

        reps_out = [_run_once(task["pts"], r) for r in range(reps)]
        avg = {k: sum(x[k] for x in reps_out) / len(reps_out) for k in reps_out[0]}
        return {"variant_id": task["variant_id"], "status": "SUCCEEDED", "n_mutations": len(task["pts"]), **avg}
    except Exception as exc:
        return {"variant_id": task.get("variant_id", "unknown"), "status": "FAILED", "n_mutations": len(task.get("pts") or ()), "error": f"{type(exc).__name__}: {exc}"}


def _run_pyrosetta_protocol(args: argparse.Namespace) -> dict[str, Any]:
    t0 = time.monotonic()
    # Convert mmCIF -> PDB (using gemmi in gx-cycpep-tools) and keep ONLY partner chains if partner_chains specified
    pdb_in = args.structure
    tmp_clean: Path | None = None
    src_pdb = pdb_in
    tmp_cif: Path | None = None
    if pdb_in.suffix.lower() in (".cif", ".mmcif"):
        cyc_py = _science_root() / "conda/envs/gx-cycpep-tools/bin/python"
        tf0 = tempfile.NamedTemporaryFile(suffix=".pdb", delete=False)
        tf0.close()
        tmp_cif = Path(tf0.name)
        cproc = subprocess.run([str(cyc_py), "-B", "-c", "import sys, gemmi; gemmi.read_structure(sys.argv[1]).write_pdb(sys.argv[2])", str(pdb_in), str(tmp_cif)], capture_output=True, text=True)
        if cproc.returncode != 0:
            tmp_cif.unlink(missing_ok=True)
            raise RuntimeError(f"mmCIF->PDB conversion failed: {cproc.stderr}")
        src_pdb = tmp_cif
    if "_" in args.partner_chains:
        keep = set(args.partner_chains.replace("_", ""))
        lines = [
            ln for ln in src_pdb.read_text(encoding="utf-8", errors="replace").splitlines()
            if (not ln.startswith(("ATOM  ", "HETATM")))
            or (ln[21:22].strip() in keep and ln[17:20].strip() not in ("HOH", "WAT"))
        ]
        tf = tempfile.NamedTemporaryFile(suffix=".pdb", mode="w", delete=False)
        tf.write("\n".join(lines) + "\n")
        tf.close()
        tmp_clean = Path(tf.name)
        pdb_in = tmp_clean
    else:
        pdb_in = src_pdb

    try:
        batch_items = parse_batch_manifest(args.batch) if (args.batch and args.batch.is_file()) else None
        pre_failed: list[dict[str, Any]] = []
        variants: list[tuple[str, list[dict[str, Any]]]] = []
        item_meta_by_vid: dict[str, tuple[int, str, int]] = {}
        if batch_items is not None:
            for it in batch_items:
                idx_b, iid = int(it["_index"]), str(it["item_id"])
                mraw = it.get("mutations") if it.get("mutations") is not None else (it.get("variant") or it.get("variant_id") or iid)
                it_seed = derive_item_seed(args.seed, iid, {"protocol": args.protocol, "partner_chains": args.partner_chains, "mutations": mraw, "repack_radius": float(args.repack_radius), "replicates": int(args.replicates)})
                item_meta_by_vid[iid] = (idx_b, str(mraw), it_seed)
                try:
                    if isinstance(mraw, list):
                        if any(not isinstance(x, str) or not x.strip() for x in mraw):
                            raise ValueError(f"Invalid mutation list for {iid!r}")
                        mstr = "+".join(x.strip() for x in mraw)
                    else:
                        mstr = "+".join(x.strip() for x in re.split(r"[,;+/\s]+", str(mraw).strip()) if x.strip())
                    if not mstr:
                        raise ValueError(f"Empty mutation specification for {iid!r}")
                    p_one = _parse_variants(None, mstr)
                    if len(p_one) != 1:
                        raise ValueError(f"Expected 1 variant for {iid!r}, got {len(p_one)}")
                    variants.append((iid, p_one[0][1]))
                except Exception as exc:
                    pre_failed.append({"variant_id": iid, "status": "FAILED", "n_mutations": 0, "error": f"{type(exc).__name__}: {exc}"})
        elif args.protocol in ("pyrosetta_ddg", "pyrosetta_cart"):
            variants = _parse_variants(args.variants, args.variant_list)
        # Use per-run unforgeable internal WT/matched-WT sentinels so NO user item_id can collide (closes P0-23!)
        import uuid as _uuid_pe
        wt_base_id = f"__GX_INT_WT_BASE_{_uuid_pe.uuid4().hex[:10]}__"
        wt_match_pref = f"__GX_INT_WT_MATCH_{_uuid_pe.uuid4().hex[:10]}__:"
        has_unmutated_wt = any(vid.upper() == "WT" and not pts for vid, pts in variants)
        if not has_unmutated_wt:
            variants = [(wt_base_id, []), *variants]

        site_key_by_idx: list[tuple[tuple[str, int, str], ...]] = []
        wt_site_sets: dict[tuple[tuple[str, int, str], ...], list[dict[str, Any]]] = {}
        for vid, pts in variants:
            sk = tuple(sorted({(pt["chain"], int(pt["pos"]), pt["ins"]) for pt in pts}))
            site_key_by_idx.append(sk)
            if sk and sk not in wt_site_sets:
                wt_site_sets[sk] = [{"chain": k[0], "pos": k[1], "ins": k[2]} for k in sk]

        tasks: list[dict[str, Any]] = []
        for idx_v, (vid, pts) in enumerate(variants):
            eff_seed = item_meta_by_vid[vid][2] if vid in item_meta_by_vid else args.seed
            tasks.append({
                "pdb_path": str(pdb_in), "partner_chains": args.partner_chains,
                "repack_radius": args.repack_radius, "replicates": args.replicates,
                "seed": eff_seed, "pose_seed": args.seed, "variant_id": vid,
                "seed_key": "__GX_CANON_WT_BASE__" if vid == wt_base_id else vid,
                "pts": pts, "ref_repack_pts": [],
                "cartesian": args.protocol == "pyrosetta_cart", "_is_matched_wt": False, "_var_idx": idx_v,
            })
        for sk, rpts in sorted(wt_site_sets.items()):
            sk_sites = "+".join(f"{c}:{p}{i.strip()}" for c, p, i in sk)
            sk_label = wt_match_pref + sk_sites
            tasks.append({
                "pdb_path": str(pdb_in), "partner_chains": args.partner_chains,
                "repack_radius": args.repack_radius, "replicates": args.replicates,
                "seed": args.seed, "pose_seed": args.seed, "variant_id": sk_label,
                "seed_key": "__GX_CANON_WT_MATCH__:" + sk_sites,
                "pts": [], "ref_repack_pts": rpts,
                "cartesian": args.protocol == "pyrosetta_cart", "_is_matched_wt": True,
            })

        pdb_sha = hashlib.sha256(pdb_in.read_bytes()).hexdigest()
        code_sha = code_fingerprint([Path(__file__), Path(__file__).with_name("_item_cache.py")])
        task_keys = [
            compute_item_key("bio-physics-energy@1", {
                "code_sha": code_sha, "protocol": args.protocol, "pdb_sha256": pdb_sha,
                "partner_chains": args.partner_chains, "repack_radius": float(args.repack_radius),
                "replicates": int(args.replicates), "seed": int(t["seed"]), "pose_seed": int(t["pose_seed"]),
                "seed_key": str(t["seed_key"]), "cartesian": bool(t["cartesian"]),
                "pts": sorted([p["chain"], p["wt"], int(p["pos"]), p["ins"], p["mut"]] for p in t["pts"]),
                "ref_repack_pts": sorted([rp["chain"], int(rp["pos"]), rp["ins"]] for rp in t["ref_repack_pts"]),
            })
            for t in tasks
        ]
        ic_hits, item_cache_origins = lookup_items("bio-physics-energy@1", task_keys)
        cached_rows: list[dict[str, Any]] = []
        missed_tasks: list[dict[str, Any]] = []
        missed_keys: list[str] = []
        for k_t, t in zip(task_keys, tasks):
            if k_t in ic_hits:
                row_c = {**ic_hits[k_t], "variant_id": t["variant_id"]}
                if "_var_idx" in t:
                    row_c["_var_idx"] = t["_var_idx"]
                cached_rows.append(row_c)
            else:
                missed_tasks.append(t)
                missed_keys.append(k_t)
        fresh_rows: list[dict[str, Any]] = []
        pending_ic_store: dict[str, dict[str, Any]] = {}
        if missed_tasks:
            n_w = min(max(1, int(args.workers)), len(missed_tasks))
            if n_w > 1:
                with ProcessPoolExecutor(max_workers=n_w, mp_context=multiprocessing.get_context("fork")) as ex:
                    fresh_rows = list(ex.map(_eval_pyrosetta_worker, missed_tasks))
            else:
                fresh_rows = [_eval_pyrosetta_worker(t) for t in missed_tasks]
            for t_m, r_m in zip(missed_tasks, fresh_rows):
                if "_var_idx" in t_m:
                    r_m["_var_idx"] = t_m["_var_idx"]
            pending_ic_store = {
                k_m: {rk: rv for rk, rv in r_m.items() if rk not in ("variant_id", "_var_idx")}
                for k_m, r_m in zip(missed_keys, fresh_rows)
                if r_m.get("status") == "SUCCEEDED"
            }
        item_cache_hits = sum(len(o.get("item_keys") or ()) for o in item_cache_origins)
        all_rows = [*cached_rows, *fresh_rows, *pre_failed]
    finally:
        if tmp_clean is not None:
            tmp_clean.unlink(missing_ok=True)
        if tmp_cif is not None:
            tmp_cif.unlink(missing_ok=True)

    wt_row = next((r for r in all_rows if r["variant_id"] == wt_base_id and r.get("status") == "SUCCEEDED"), None)
    if wt_row is None:
        wt_row = next((r for r in all_rows if r["variant_id"].upper() == "WT" and r.get("n_mutations") == 0 and r.get("status") == "SUCCEEDED"), None)
    if wt_row is None:
        raise RuntimeError(f"WT evaluation failed: {next((r.get('error') for r in all_rows if r['variant_id'] in (wt_base_id, 'WT')), 'missing WT')}")
    row_by_idx = {int(r["_var_idx"]): r for r in all_rows if "_var_idx" in r}
    rows_with_sk: list[tuple[dict[str, Any], tuple[tuple[str, int, str], ...]]] = []
    for idx_v, (vid, _pts) in enumerate(variants):
        if vid == wt_base_id and batch_items is not None:
            continue
        if idx_v in row_by_idx and not vid.startswith(wt_match_pref):
            rows_with_sk.append((row_by_idx[idx_v], site_key_by_idx[idx_v]))
    for pf in pre_failed:
        rows_with_sk.append((pf, ()))
    rows = [r for r, _ in rows_with_sk]
    for r in rows:
        r.pop("_var_idx", None)
        if r["variant_id"] == wt_base_id:
            r["variant_id"] = "WT"
    matched_wt_by_label = {str(r["variant_id"]): r for r in all_rows if str(r["variant_id"]).startswith(wt_match_pref)}
    n_failed = 0
    for r, sk in rows_with_sk:
        if r.get("status") != "SUCCEEDED":
            n_failed += 1
            continue
        sk_label = wt_match_pref + "+".join(f"{c}:{p}{i.strip()}" for c, p, i in sk) if sk else ""
        ref_w = matched_wt_by_label.get(sk_label, wt_row)
        if ref_w.get("status") != "SUCCEEDED":
            r["status"], r["error"] = "FAILED", ref_w.get("error") or "matched WT failed"
            n_failed += 1
            continue
        r["ddg_total_reu"] = round(r["total_score"] - ref_w["total_score"], 4)
        if "dg_separated" in r and "dg_separated" in ref_w:
            r["ddg_bind_reu"] = round(r["dg_separated"] - ref_w["dg_separated"], 4)
    if pending_ic_store and n_failed == 0 and not pre_failed and all(r.get("status") == "SUCCEEDED" for r in all_rows):
        store_items("bio-physics-energy@1", pending_ic_store)

    cols = ["variant_id", "status", "n_mutations", "ddg_bind_reu", "dg_separated", "ddg_total_reu", "total_score", "dsasa", "delta_unsat_hbonds", "error"]
    cols = [c for c in cols if any(c in r for r in rows)]
    with (args.out / "energies.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: round(r[c], 4) if isinstance(r.get(c), float) else r.get(c, "") for c in cols})

    elapsed = round(time.monotonic() - t0, 2)
    if batch_items is not None:
        by_vid = {str(r["variant_id"]): r for r in rows}
        brecs: list[dict[str, Any]] = []
        for it in batch_items:
            idx_b, iid = int(it["_index"]), str(it["item_id"])
            r_it = by_vid.get(iid, {"status": "FAILED", "error": "missing result"})
            idir = item_out_dir(args.out, idx_b)
            (idir / "energy.json").write_text(json.dumps(r_it, indent=2) + "\n", encoding="utf-8")
            brecs.append({
                "item_id": iid, "index": idx_b, "status": r_it.get("status", "FAILED"),
                "seed": item_meta_by_vid[iid][2], "item_dir": f"items/{idx_b:06d}",
                **({"metrics": {k: round(r_it[k], 4) for k in ("ddg_bind_reu", "dg_separated", "ddg_total_reu", "total_score") if isinstance(r_it.get(k), (int, float))}} if r_it.get("status") == "SUCCEEDED" else {"error": r_it.get("error") or "failed"}),
            })
        return write_batch_outputs(
            args.out, method="bio-physics-energy@1", protocol=args.protocol,
            warm_state="warm_verified", records=brecs,
            extra_summary={
                "partner_chains": args.partner_chains,
                "units_note": "PyRosetta beta_nov16 scores are in Rosetta Energy Units (REU), not calibrated experimental kcal/mol.",
                "wt_metrics": {k: round(v, 4) if isinstance(v, float) else v for k, v in wt_row.items()},
                "item_cache_hits": item_cache_hits,
                **({"item_cache_origins": item_cache_origins} if item_cache_origins else {}),
                "gx_metrics": {"wt_dg_separated_reu": round(float(wt_row.get("dg_separated", 0.0)), 3), "elapsed_s": elapsed, "item_cache_hits": item_cache_hits},
            },
        )
    n_succeeded = len(rows) - n_failed
    status = "SUCCEEDED" if n_failed == 0 else ("PARTIAL" if n_succeeded > 0 else "FAILED")
    return {
        "schema": "bio.physics_summary/1",
        "method": "bio-physics-energy@1",
        "protocol": args.protocol,
        "status": status,
        "warm_state": "warm_verified",
        "partner_chains": args.partner_chains,
        "n_total": len(rows), "n_succeeded": n_succeeded, "n_failed": n_failed,
        "units_note": "PyRosetta beta_nov16 scores are in Rosetta Energy Units (REU), not calibrated experimental kcal/mol.",
        "wt_metrics": {k: round(v, 4) if isinstance(v, float) else v for k, v in wt_row.items()},
        "item_cache_hits": item_cache_hits,
        **({"item_cache_origins": item_cache_origins} if item_cache_origins else {}),
        "gx_metrics": {
            "n_variants": len(rows), "n_failed": n_failed,
            "wt_dg_separated_reu": round(float(wt_row.get("dg_separated", 0.0)), 3),
            "elapsed_s": elapsed, "item_cache_hits": item_cache_hits,
        },
    }


def _run_gnina_protocol(args: argparse.Namespace) -> dict[str, Any]:
    t0 = time.monotonic()
    sroot = _science_root()
    cyc_py = sroot / "conda/envs/gx-cycpep-tools/bin/python"
    cyc_lib = sroot / "conda/envs/gx-cycpep-tools/lib"
    gnina_bin = sroot / "code/gnina-bin/gnina"
    work = args.out / "_gnina"
    work.mkdir(exist_ok=True)

    # Collect ligands (SMILES or SDF)
    lig_items: list[tuple[str, str, Path | None]] = []
    if args.ligand_smiles.strip():
        lig_items.append(("lig_1", args.ligand_smiles.strip(), None))
    if args.ligands and args.ligands.is_file():
        suf = args.ligands.suffix.lower()
        if suf in (".sdf", ".mol2", ".pdb"):
            lig_items.append((args.ligands.stem, "", args.ligands))
        else:
            txt = args.ligands.read_text(encoding="utf-8", errors="replace").strip()
            if txt.startswith(("[", "{")):
                doc = json.loads(txt)
                arr = doc.get("ligands") if isinstance(doc, dict) else doc
                for i, it in enumerate(arr or (), 1):
                    if isinstance(it, str):
                        lig_items.append((f"lig_{i}", it, None))
                    elif isinstance(it, dict):
                        lig_items.append((str(it.get("id") or f"lig_{i}"), str(it.get("smiles") or ""), None))
            else:
                rdr = csv.DictReader(txt.splitlines())
                cols = list(rdr.fieldnames or ())
                sc = next((c for c in ("smiles", "SMILES", "canonical_smiles") if c in cols), cols[-1])
                ic = next((c for c in ("id", "ligand_id", "name") if c in cols), cols[0])
                for i, row in enumerate(rdr, 1):
                    lig_items.append((str(row.get(ic) or f"lig_{i}"), str(row[sc]).strip(), None))
    if args.batch and args.batch.is_file():
        for it in parse_batch_manifest(args.batch):
            lig_items.append((str(it["item_id"]), str(it.get("smiles") or it.get("ligand_smiles") or "").strip(), None))
    if not lig_items:
        raise ValueError("gnina_dock requires --ligand-smiles, --ligands, or --batch")

    rec_pdb = args.structure
    if rec_pdb.suffix.lower() in (".cif", ".mmcif"):
        rec_pdb = work / "receptor.pdb"
        cproc = subprocess.run([str(cyc_py), "-B", "-c", "import sys, gemmi; gemmi.read_structure(sys.argv[1]).write_pdb(sys.argv[2])", str(args.structure), str(rec_pdb)], capture_output=True, text=True)
        if cproc.returncode != 0:
            raise RuntimeError(f"Receptor mmCIF->PDB conversion failed: {cproc.stderr}")

    # Compute pocket box from --autobox-ligand OR --pocket-residues OR whole receptor centroid
    box_args: list[str] = []
    if args.autobox_ligand and args.autobox_ligand.is_file():
        box_args = ["--autobox_ligand", str(args.autobox_ligand), "--autobox_add", "4"]
    else:
        coords: list[tuple[float, float, float]] = []
        want_res = set()
        for tok in re.split(r"[,;\s]+", args.pocket_residues.strip()):
            if ":" in tok:
                c, p = tok.split(":", 1)
                want_res.add((c.strip(), p.strip()))
        for ln in rec_pdb.read_text(encoding="utf-8", errors="replace").splitlines():
            if ln.startswith("ATOM  "):
                ch, rn = ln[21:22].strip(), ln[22:26].strip()
                if not want_res or (ch, rn) in want_res:
                    coords.append((float(ln[30:38]), float(ln[38:46]), float(ln[46:54])))
        if not coords:
            raise ValueError("Could not compute docking box from receptor/pocket_residues")
        xs, ys, zs = [c[0] for c in coords], [c[1] for c in coords], [c[2] for c in coords]
        cx, cy, cz = sum(xs) / len(xs), sum(ys) / len(ys), sum(zs) / len(zs)
        sx = max(20.0, min(36.0, max(xs) - min(xs) + 10.0))
        sy = max(20.0, min(36.0, max(ys) - min(ys) + 10.0))
        sz = max(20.0, min(36.0, max(zs) - min(zs) + 10.0))
        box_args = ["--center_x", f"{cx:.2f}", "--center_y", f"{cy:.2f}", "--center_z", f"{cz:.2f}", "--size_x", f"{sx:.1f}", "--size_y", f"{sy:.1f}", "--size_z", f"{sz:.1f}"]

    cyc_prefix = sroot / "conda/envs/gx-cycpep-tools"
    nv_dirs = [str(d.resolve()) for d in sorted(cyc_prefix.glob("lib/python*/site-packages/nvidia/*/lib")) if d.is_dir()]
    nv_dirs.append(str(cyc_lib))
    existing_ld = os.environ.get("LD_LIBRARY_PATH", "")
    env = {**os.environ, "LD_LIBRARY_PATH": ":".join(nv_dirs + ([existing_ld] if existing_ld else []))}
    cvd = os.environ.get("CUDA_VISIBLE_DEVICES")
    use_gpu = (args.device.lower() in ("cuda", "gpu")) and (cvd is None or cvd.strip() not in ("", "-1"))
    dock_rows: list[dict[str, Any]] = []
    batch_records: list[dict[str, Any]] = []
    subprocess_calls = 0
    for idx_l, (lid, smi, fpath) in enumerate(lig_items):
        t_l = time.monotonic()
        safe_lid = re.sub(r"[^A-Za-z0-9._-]+", "_", str(lid)).strip("._") or f"lig_{idx_l}"
        it_seed = derive_item_seed(args.seed, lid, {"smiles": smi, "exhaustiveness": int(args.exhaustiveness), "num_modes": int(args.num_modes)})
        try:
            lig_sdf = fpath
            if lig_sdf is None:
                if not smi:
                    raise ValueError(f"Empty SMILES for ligand {lid!r}")
                lig_sdf = work / f"{idx_l:06d}_{safe_lid}.sdf"
                prep = subprocess.run(
                    [str(cyc_py), "-B", "-c",
                     "import sys; from rdkit import Chem; from rdkit.Chem import AllChem\n"
                     "mol = Chem.MolFromSmiles(sys.argv[1])\n"
                     "assert mol is not None, 'invalid SMILES'\n"
                     "m = Chem.AddHs(mol); assert AllChem.EmbedMolecule(m, AllChem.ETKDGv3()) == 0, 'embed failed'\n"
                     "AllChem.MMFFOptimizeMolecule(m); w = Chem.SDWriter(sys.argv[2]); w.write(m); w.close()\n", smi, str(lig_sdf)],
                    capture_output=True, text=True,
                )
                if prep.returncode != 0:
                    raise RuntimeError(f"RDKit 3D prep failed for {lid}: {prep.stderr.strip()}")
            out_sdf = (item_out_dir(args.out, idx_l) / f"docked_{safe_lid}.sdf") if (args.batch and args.batch.is_file()) else (args.out / f"docked_{safe_lid}.sdf")
            cmd = [
                str(gnina_bin), "-r", str(rec_pdb), "-l", str(lig_sdf), "-o", str(out_sdf),
                *box_args, "--exhaustiveness", str(int(args.exhaustiveness)), "--num_modes", str(int(args.num_modes)),
                "--seed", str(it_seed if (args.batch and args.batch.is_file()) else int(args.seed)), "--cpu", "4",
            ]
            if not use_gpu:
                cmd.append("--no_gpu")
            subprocess_calls += 1
            proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
            if proc.returncode != 0:
                raise RuntimeError(f"GNINA failed for {lid}: {proc.stderr[-1500:]}")
            best: dict[str, Any] = {"ligand_id": lid, "status": "SUCCEEDED", "smiles": smi, "vina_kcal": None, "cnn_pose_score": None, "cnn_affinity": None, "out_sdf": out_sdf.name, "error": ""}
            for ln in proc.stdout.splitlines():
                m = re.match(r"^\s*1\s+(-?\d+\.\d+)\s+(-?\d+\.\d+)\s+(\d+\.\d+)\s+(-?\d+\.\d+)", ln)
                if m:
                    best["vina_kcal"] = float(m.group(1))
                    best["cnn_pose_score"] = float(m.group(3))
                    best["cnn_affinity"] = float(m.group(4))
                    break
            if best["vina_kcal"] is None or not out_sdf.is_file():
                raise RuntimeError(f"GNINA produced no parseable mode-1 pose for {lid!r}")
            dock_rows.append(best)
            batch_records.append({"item_id": lid, "index": idx_l, "status": "SUCCEEDED", "seed": it_seed, "item_dir": f"items/{idx_l:06d}", "elapsed_s": round(time.monotonic() - t_l, 3), "metrics": {k: best[k] for k in ("vina_kcal", "cnn_pose_score", "cnn_affinity")}})
        except Exception as exc:
            err_s = f"{type(exc).__name__}: {exc}"
            dock_rows.append({"ligand_id": lid, "status": "FAILED", "smiles": smi, "vina_kcal": None, "cnn_pose_score": None, "cnn_affinity": None, "out_sdf": "", "error": err_s})
            batch_records.append({"item_id": lid, "index": idx_l, "status": "FAILED", "seed": it_seed, "item_dir": f"items/{idx_l:06d}", "elapsed_s": round(time.monotonic() - t_l, 3), "error": err_s})

    import shutil
    shutil.rmtree(work, ignore_errors=True)
    with (args.out / "docking.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["ligand_id", "status", "smiles", "vina_kcal", "cnn_pose_score", "cnn_affinity", "out_sdf", "error"])
        w.writeheader()
        w.writerows(dock_rows)
    elapsed = round(time.monotonic() - t0, 2)
    n_succ = sum(1 for r in dock_rows if r["status"] == "SUCCEEDED")
    n_fail = len(dock_rows) - n_succ
    top_vina = min((r["vina_kcal"] for r in dock_rows if r["vina_kcal"] is not None), default=None)
    top_cnn = max((r["cnn_pose_score"] for r in dock_rows if r["cnn_pose_score"] is not None), default=None)
    if args.batch and args.batch.is_file():
        return write_batch_outputs(
            args.out, method="bio-physics-energy@1", protocol="gnina_dock",
            warm_state="batch_supported_warm_unverified", records=batch_records,
            extra_summary={
                "gpu_used": use_gpu, "subprocess_calls": subprocess_calls,
                "gx_metrics": {
                    "n_ligands": len(dock_rows), "subprocess_calls": subprocess_calls,
                    **({"top_vina_kcal": top_vina} if top_vina is not None else {}),
                    **({"top_cnn_pose": top_cnn} if top_cnn is not None else {}),
                    "elapsed_s": elapsed,
                },
            },
        )
    return {
        "schema": "bio.physics_summary/1", "method": "bio-physics-energy@1", "protocol": "gnina_dock",
        "status": "SUCCEEDED" if n_fail == 0 else ("PARTIAL" if n_succ > 0 else "FAILED"),
        "warm_state": "batch_supported_warm_unverified", "gpu_used": use_gpu, "subprocess_calls": subprocess_calls,
        "n_total": len(dock_rows), "n_succeeded": n_succ, "n_failed": n_fail,
        "gx_metrics": {
            "n_ligands": len(dock_rows), "n_failed": n_fail, "subprocess_calls": subprocess_calls,
            **({"top_vina_kcal": top_vina} if top_vina is not None else {}),
            **({"top_cnn_pose": top_cnn} if top_cnn is not None else {}),
            "elapsed_s": elapsed,
        },
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--variants", type=Path, default=None)
    ap.add_argument("--ligands", type=Path, default=None)
    ap.add_argument("--autobox-ligand", type=Path, default=None)
    ap.add_argument("--batch", type=Path, default=None)
    ap.add_argument("--protocol", default="pyrosetta_ddg", choices=("pyrosetta_ddg", "pyrosetta_cart", "pyrosetta_interface", "gnina_dock"))
    ap.add_argument("--partner-chains", default="A_B")
    ap.add_argument("--variant-list", default="")
    ap.add_argument("--ligand-smiles", default="")
    ap.add_argument("--pocket-residues", default="")
    ap.add_argument("--repack-radius", type=float, default=8.0)
    ap.add_argument("--replicates", type=int, default=1)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--exhaustiveness", type=int, default=8)
    ap.add_argument("--num-modes", type=int, default=9)
    ap.add_argument("--device", default="cpu", choices=("cpu", "cuda", "gpu"))
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    summary = _run_gnina_protocol(args) if args.protocol == "gnina_dock" else _run_pyrosetta_protocol(args)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    if int(summary.get("n_succeeded") or 0) == 0 and int(summary.get("n_total") or 0) > 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
