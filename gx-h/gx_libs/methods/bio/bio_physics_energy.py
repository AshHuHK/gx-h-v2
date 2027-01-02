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
import base64
from concurrent.futures import ProcessPoolExecutor
import csv
import gzip
import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

_LIB_DIR = str(Path(__file__).resolve().parents[2] / "lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from gx_batch import derive_item_seed, item_out_dir, parse_batch_manifest, write_batch_outputs
import gx_item_cache
from gx_item_cache import code_fingerprint, compute_item_key, lookup_items, merge_origins, store_items

GX_METHOD_SPEC = {
    "id": "bio-physics-energy@1",
    "tier": "general",
    "description": "PyRosetta ref2015/beta_nov16 CRN ddG_bind (6-term/cart) & GNINA 3D-CNN protein-ligand docking.",
    "env_id": "gx-rosetta-mcp",
    "inputs": [
        {"role": "structure", "required": False},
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
        "scorefxn": "ref2015",
        "premin_wt": True,
        "pack_separated": False,
        "keep_relaxed_pdb": False,
        "partner_chains": "A_B",
        "variant_list": "",
        "ligand_smiles": "",
        "pocket_residues": "",
        "repack_radius": 8.0,
        "replicates": 1,
        "workers": 0,
        "exhaustiveness": 8,
        "num_modes": 9,
        "device": "cpu",
        "seed": 42,
    },
    "resources": {
        "cpu_threads": "auto",
        "cpu_min": 4,
        "cpu_max": 64,
        "memory_mib": 49152,
        "memory_per_cpu_mib": 1536,
        "wall_seconds": 900,
    },
    "gpu_resources": {
        "gpu": {"count": 1, "memory_mib": 8192, "scope": "physics_docking"},
        "cpu_threads": 4,
        "memory_mib": 16384,
        "wall_seconds": 1200,
    },
    "method_card": {
        "family": "physics_energy",
        "mechanism": "pyrosetta_all_atom_ddg_and_gnina_cnn_docking",
        "applicable_domain": {"inputs": ["pdb", "mmcif", "ppi", "protein", "ddg", "epistasis", "ligand", "dock", "docking", "gnina", "pyrosetta", "cartesian", "smiles"]},
        "contract": {
            "protocols": "pyrosetta_ddg (local repacking), pyrosetta_cart (Cartesian backbone+sidechain relaxation), pyrosetta_interface (single or multi-structure folded_batch.tar interface audit), gnina_dock (GPU 3D-CNN docking)",
            "scorefxn": "ref2015 (default, fast) or beta_nov16; premin_wt=true caches Cα-restrained WT pre-minimization; pack_separated=false (default, ~10x faster rigid frozen interface; set true for IAM unbound repacking + dSASA)",
            "partner_chains": "group1_group2 underscore format (e.g. 'A_B' or 'ABC_DE'); auto-computes intra-partner sub-interface ddg_intrapartner_reu when a group has >=2 chains",
            "variant_syntax": "Ch:WTposMT joined by '+' for multi-mutants; CSV columns 'mutations' or 'variant_id' supported",
            "score_semantics": "Rosetta Energy Units (REU); negative ddg_bind_frozen_reu / ddg_bind_reu favors tighter binding; includes paired CRN replicate SD and 6 weighted terms (fa_atr/fa_rep/fa_sol/fa_elec/hbond_sc/hbond_bb_sc)",
            "caching": "per-(variant, rep_idx) cross-project item cache so replicate subsets/supersets reuse exact CRN replicates",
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


_ENERGY_TERM_NAMES = ("fa_atr", "fa_rep", "fa_sol", "fa_elec", "hbond_sc", "hbond_bb_sc")


def _effective_cpu_count() -> int:
    """Respect BOTH CPU affinity mask AND container cgroup v2/v1 CPU quotas."""
    try:
        aff_n = len(os.sched_getaffinity(0))
    except Exception:
        aff_n = int(os.cpu_count() or 1)
    quota_n: int | None = None
    cg2 = Path("/sys/fs/cgroup/cpu.max")
    if cg2.is_file():
        try:
            parts = cg2.read_text(encoding="utf-8").strip().split()
            if len(parts) >= 2 and parts[0] != "max":
                q_us, p_us = int(parts[0]), int(parts[1])
                if q_us > 0 and p_us > 0:
                    quota_n = max(1, int(q_us // p_us))
        except Exception:
            pass
    if quota_n is None:
        for base in ("/sys/fs/cgroup/cpu", "/sys/fs/cgroup/cpu,cpuacct"):
            qf, pf = Path(base) / "cpu.cfs_quota_us", Path(base) / "cpu.cfs_period_us"
            if qf.is_file() and pf.is_file():
                try:
                    q_us = int(qf.read_text(encoding="utf-8").strip())
                    p_us = int(pf.read_text(encoding="utf-8").strip())
                    if q_us > 0 and p_us > 0:
                        quota_n = max(1, int(q_us // p_us))
                        break
                except Exception:
                    pass
    return max(1, min(aff_n, quota_n) if quota_n is not None else aff_n)


def _pyrosetta_init_for_family(sfxn_family: str, use_cart: bool) -> str:
    import pyrosetta

    fam = str(sfxn_family or "ref2015").strip().lower()
    if fam not in ("ref2015", "beta_nov16"):
        raise ValueError(f"Unsupported scorefxn {sfxn_family!r}; expected 'ref2015' or 'beta_nov16'")
    sfxn_name = f"{fam}_cart" if use_cart else fam
    prev = getattr(_pyrosetta_init_for_family, "_inited_key", None)
    if prev is None:
        flags = "-mute all -ignore_unrecognized_res true -ex1 -ex2aro -use_input_sc -constant_seed -jran 42"
        if fam == "beta_nov16":
            flags += " -beta_nov16"
            if use_cart:
                flags += " -beta_nov16_cart"
        pyrosetta.init(flags)
        _pyrosetta_init_for_family._inited_key = (fam, bool(use_cart))
    elif prev != (fam, bool(use_cart)):
        raise RuntimeError(f"PyRosetta already initialized for {prev}, cannot switch to {(fam, bool(use_cart))} in same worker")
    return sfxn_name


def _norm_pose_seed(raw: Any) -> int:
    val = int(raw) if raw is not None else 42
    return val if val != 0 else 1


def _premin_wt_worker(task: dict[str, Any]) -> dict[str, Any]:
    """Isolated child-process Cα-restrained WT pre-minimization (parent never imports PyRosetta before fork!)."""
    try:
        os.environ["OMP_NUM_THREADS"] = "1"
        os.environ["OPENBLAS_NUM_THREADS"] = "1"
        os.environ["MKL_NUM_THREADS"] = "1"
        import pyrosetta
        from pyrosetta.rosetta.core.id import AtomID
        from pyrosetta.rosetta.core.kinematics import MoveMap
        from pyrosetta.rosetta.core.pack.task import TaskFactory
        from pyrosetta.rosetta.core.pack.task.operation import ExtraRotamersGeneric, IncludeCurrent, RestrictToRepacking
        from pyrosetta.rosetta.core.pose import addVirtualResAsRoot
        from pyrosetta.rosetta.core.scoring import ScoreType
        from pyrosetta.rosetta.core.scoring.constraints import CoordinateConstraint
        from pyrosetta.rosetta.core.scoring.func import HarmonicFunc
        from pyrosetta.rosetta.protocols.minimization_packing import MinMover, PackRotamersMover

        sfxn_family = str(task.get("scorefxn") or "ref2015")
        use_cart = bool(task.get("cartesian"))
        pose_seed = _norm_pose_seed(task.get("pose_seed"))
        sfxn_name = _pyrosetta_init_for_family(sfxn_family, use_cart)
        pyrosetta.rosetta.basic.random.init_random_generators(pose_seed, "mt19937")
        sfxn = pyrosetta.create_score_function(sfxn_name)
        pose = pyrosetta.pose_from_file(str(task["pdb_path"]))

        # 1. Fast sidechain repacking with ex1/ex2aro
        tf = TaskFactory()
        tf.push_back(IncludeCurrent())
        tf.push_back(RestrictToRepacking())
        ex = ExtraRotamersGeneric()
        ex.ex1(True)
        ex.ex2aro(True)
        tf.push_back(ex)
        PackRotamersMover(sfxn, tf.create_task_and_apply_taskoperations(pose)).apply(pose)

        # 2. Cα & HETATM heavy-atom harmonic coordinate-restrained minimization
        n_orig = pose.total_residue()
        addVirtualResAsRoot(pose)
        vroot = pose.total_residue()
        anchor = AtomID(1, vroot)
        hfunc = HarmonicFunc(0.0, 0.5)
        for ri in range(1, n_orig + 1):
            res = pose.residue(ri)
            if res.is_protein() and res.has("CA"):
                aid = AtomID(res.atom_index("CA"), ri)
                pose.add_constraint(CoordinateConstraint(aid, anchor, res.xyz("CA"), hfunc))
            elif not res.is_protein() and res.nheavyatoms() > 0:
                aid = AtomID(1, ri)
                pose.add_constraint(CoordinateConstraint(aid, anchor, res.xyz(1), hfunc))

        sfxn_cst = sfxn.clone()
        sfxn_cst.set_weight(ScoreType.coordinate_constraint, 1.0)
        mm = MoveMap()
        mm.set_bb(True)
        mm.set_chi(True)
        mm.set_jump(True)
        mm.set_bb(vroot, False)
        mm.set_chi(vroot, False)
        ft = pose.fold_tree()
        for ri in range(1, n_orig + 1):
            if pose.residue(ri).is_metal():
                mm.set_bb(ri, False)
                mm.set_chi(ri, False)
                j_num = ft.get_jump_that_builds_residue(ri)
                if (
                    j_num > 0
                    and ft.downstream_jump_residue(j_num) == ri
                    and (ri == n_orig or ft.is_cutpoint(ri) or pose.chain(ri) != pose.chain(ri + 1))
                ):
                    mm.set_jump(j_num, False)
        minm = MinMover(mm, sfxn_cst, "lbfgs_armijo_nonmonotone", 0.01, True)
        if use_cart:
            minm.cartesian(True)
        minm.max_iter(200)
        minm.apply(pose)

        # Remove constraints BEFORE deleting virtual root to keep pose graph clean!
        pose.remove_constraints()
        pose.delete_residue_slow(vroot)

        oss = pyrosetta.rosetta.std.ostringstream()
        pose.dump_pdb(oss)
        raw_pdb = oss.str()
        clean_lines = [
            ln for ln in raw_pdb.splitlines()
            if ln.startswith(("ATOM  ", "HETATM", "TER")) and ln[17:20].strip() != "VRT"
        ]
        clean_pdb = "\n".join(clean_lines) + "\nEND\n"
        return {"status": "SUCCEEDED", "pdb_text": clean_pdb}
    except Exception as exc:
        return {"status": "FAILED", "error": f"{type(exc).__name__}: {exc}"}


def _shift_chains_xyz(pose: Any, chain_shifts: dict[str, tuple[float, float, float]]) -> None:
    """Fast vectorized chain translation via pose.batch_set_xyz (48x faster than atom-loop set_xyz, 0.0 diff)."""
    from pyrosetta.rosetta.core.id import AtomID
    from pyrosetta.rosetta.numeric import xyzVector_double_t
    from pyrosetta.rosetta.utility import vector1_core_id_AtomID, vector1_numeric_xyzVector_double_t

    pdb_info = pose.pdb_info()
    vecs = {ch: xyzVector_double_t(dx, dy, dz) for ch, (dx, dy, dz) in chain_shifts.items()}
    aids = vector1_core_id_AtomID()
    xyzs = vector1_numeric_xyzVector_double_t()
    for ri in range(1, pose.total_residue() + 1):
        vec = vecs.get(pdb_info.chain(ri))
        if vec is None:
            continue
        res = pose.residue(ri)
        for ai in range(1, res.natoms() + 1):
            aids.append(AtomID(ai, ri))
            xyzs.append(res.xyz(ai) + vec)
    if len(aids) > 0:
        pose.batch_set_xyz(aids, xyzs)


def _eval_pyrosetta_worker(task: dict[str, Any]) -> dict[str, Any]:
    try:
        os.environ["OMP_NUM_THREADS"] = "1"
        os.environ["OPENBLAS_NUM_THREADS"] = "1"
        os.environ["MKL_NUM_THREADS"] = "1"
        import pyrosetta
        from pyrosetta.rosetta.core.kinematics import MoveMap
        from pyrosetta.rosetta.core.pack.task import TaskFactory
        from pyrosetta.rosetta.core.pack.task.operation import (
            ExtraRotamersGeneric,
            IncludeCurrent,
            OperateOnResidueSubset,
            PreventRepackingRLT,
            RestrictToRepackingRLT,
        )
        from pyrosetta.rosetta.core.scoring import ScoreType
        from pyrosetta.rosetta.core.select.residue_selector import (
            NeighborhoodResidueSelector,
            NotResidueSelector,
            ResidueIndexSelector,
        )
        from pyrosetta.rosetta.protocols.analysis import InterfaceAnalyzerMover
        from pyrosetta.rosetta.protocols.minimization_packing import MinMover, PackRotamersMover
        from pyrosetta.rosetta.protocols.simple_moves import MutateResidue

        sfxn_family = str(task.get("scorefxn") or "ref2015")
        use_cart = bool(task.get("cartesian"))
        sfxn_name = _pyrosetta_init_for_family(sfxn_family, use_cart)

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
        score_types = {nm: getattr(ScoreType, nm) for nm in _ENERGY_TERM_NAMES}

        def _run_once(pts: list[dict[str, Any]], rep_idx: int) -> dict[str, float]:
            seed_lbl = str(task.get("seed_key") or task["variant_id"])
            h = hashlib.sha256(f"{int(task['seed'])}:{seed_lbl}:{int(rep_idx)}".encode("utf-8")).digest()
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
                active_pts = pts
            else:
                active_pts = list(task.get("ref_repack_pts") or ())
                ref_indices = sorted({
                    pdb_info.pdb2pose(rp["chain"], int(rp["pos"]), rp["ins"] if len(rp["ins"]) == 1 else " ")
                    for rp in active_pts
                    if pdb_info.pdb2pose(rp["chain"], int(rp["pos"]), rp["ins"] if len(rp["ins"]) == 1 else " ") > 0
                })
            if ref_indices:
                idx_str = ",".join(str(i) for i in sorted(set(ref_indices)))
                nbr = NeighborhoodResidueSelector(ResidueIndexSelector(idx_str), radius, True)
                tf = TaskFactory()
                tf.push_back(IncludeCurrent())
                ex = ExtraRotamersGeneric()
                ex.ex1(True)
                ex.ex2aro(True)
                tf.push_back(ex)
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
                        if nbr_vec[ri] and not pose.residue(ri).is_metal():
                            mm.set_bb(ri, True)
                            mm.set_chi(ri, True)
                    minm = MinMover(mm, sfxn, "lbfgs_armijo_nonmonotone", 0.01, True)
                    minm.cartesian(True)
                    minm.max_iter(60)
                    minm.apply(pose)

            total_e = float(sfxn(pose))
            out_m: dict[str, float] = {"total_score": total_e}
            if "_" in partners:
                g1_s, g2_s = partners.split("_", 1)
                g1_chs = list(dict.fromkeys(c for c in g1_s if c.strip()))
                g2_chs = list(dict.fromkeys(c for c in g2_s if c.strip()))
                # Compute frozen interaction, 6 weighted energy terms & intra-partner energies BEFORE IAM mutates pose!
                p_sep = pose.clone()
                _shift_chains_xyz(p_sep, {ch: (500.0, 0.0, 0.0) for ch in g2_chs})
                sep_e = float(sfxn(p_sep))
                out_m["dg_frozen"] = total_e - sep_e
                b_en = pose.energies().total_energies()
                s_en = p_sep.energies().total_energies()
                for nm, st in score_types.items():
                    wt_k = float(sfxn.get_weight(st))
                    out_m[f"e_{nm}"] = (float(b_en[st]) - float(s_en[st])) * wt_k

                m_chains = {str(p["chain"]) for p in active_pts if p.get("chain")}
                m_g1 = sorted(m_chains & set(g1_chs)) if len(g1_chs) >= 2 else []
                m_g2 = sorted(m_chains & set(g2_chs)) if len(g2_chs) >= 2 else []
                if m_g1 or m_g2:
                    p_intra = p_sep.clone()
                    intra_shifts: dict[str, tuple[float, float, float]] = {}
                    for k_i, ch in enumerate(m_g1, 1):
                        intra_shifts[ch] = (0.0, 500.0 * k_i, 0.0)
                    for m_i, ch in enumerate(m_g2, 1):
                        intra_shifts[ch] = (0.0, 0.0, 500.0 * m_i)
                    _shift_chains_xyz(p_intra, intra_shifts)
                    out_m["dg_intrapartner"] = sep_e - float(sfxn(p_intra))
                else:
                    out_m["dg_intrapartner"] = 0.0

                if bool(task.get("pack_separated", False)):
                    iam = InterfaceAnalyzerMover(partners)
                    iam.set_scorefunction(sfxn)
                    iam.set_pack_separated(True)
                    iam.set_compute_interface_sc(False)
                    iam.apply(pose)
                    out_m["dg_separated"] = float(iam.get_interface_dG())
                    out_m["dsasa"] = float(iam.get_interface_delta_sasa())
                    out_m["delta_unsat_hbonds"] = float(iam.get_interface_delta_hbond_unsat())
                else:
                    out_m["dg_separated"] = out_m["dg_frozen"]
            return out_m

        if "rep_idx" in task:
            one = _run_once(task["pts"], int(task["rep_idx"]))
            return {"variant_id": task["variant_id"], "rep_idx": int(task["rep_idx"]), "status": "SUCCEEDED", "n_mutations": len(task["pts"]), **one}
        reps = max(1, int(task.get("replicates") or 1))
        reps_out = [_run_once(task["pts"], r) for r in range(reps)]
        avg = {k: sum(x[k] for x in reps_out) / len(reps_out) for k in reps_out[0]}
        return {"variant_id": task["variant_id"], "status": "SUCCEEDED", "n_mutations": len(task["pts"]), **avg}
    except Exception as exc:
        return {
            "variant_id": task.get("variant_id", "unknown"),
            **({"rep_idx": int(task["rep_idx"])} if "rep_idx" in task else {}),
            "status": "FAILED",
            "n_mutations": len(task.get("pts") or ()),
            "error": f"{type(exc).__name__}: {exc}",
        }


def _sample_sd(vals: list[float]) -> float:
    n = len(vals)
    if n <= 1:
        return 0.0
    mu = sum(vals) / n
    return math.sqrt(sum((v - mu) ** 2 for v in vals) / (n - 1))


def _convert_cifs_to_pdbs(pairs: list[tuple[Path, Path]]) -> dict[Path, str]:
    """Convert one or more mmCIF files to PDB (direct gemmi if available, else one batched subprocess)."""
    if not pairs:
        return {}
    errs: dict[Path, str] = {}
    try:
        import gemmi
        for src, dst in pairs:
            try:
                gemmi.read_structure(str(src)).write_pdb(str(dst))
            except Exception as exc:
                errs[src] = f"{type(exc).__name__}: {exc}"
        return errs
    except Exception:
        pass
    cyc_py = _science_root() / "conda/envs/gx-cycpep-tools/bin/python"
    payload = json.dumps([[str(s), str(d)] for s, d in pairs])
    script = (
        "import json, sys, gemmi\n"
        "errs = {}\n"
        "for s, d in json.loads(sys.stdin.read()):\n"
        "    try:\n"
        "        gemmi.read_structure(s).write_pdb(d)\n"
        "    except Exception as exc:\n"
        "        errs[s] = f'{type(exc).__name__}: {exc}'\n"
        "print(json.dumps(errs))\n"
    )
    proc = subprocess.run([str(cyc_py), "-B", "-c", script], input=payload, capture_output=True, text=True)
    if proc.returncode != 0:
        msg = f"mmCIF->PDB batch conversion failed: {proc.stderr.strip()}"
        return {src: msg for src, _ in pairs}
    raw_errs = json.loads(proc.stdout.strip() or "{}")
    return {Path(k): str(v) for k, v in raw_errs.items()}


def _filter_partner_pdb(src_pdb: Path, dst_pdb: Path, partner_chains: str) -> Path:
    if "_" not in partner_chains:
        return src_pdb
    g1_raw, g2_raw = partner_chains.split("_", 1)
    g1_list = list(dict.fromkeys(c for c in g1_raw if c.strip()))
    g2_list = list(dict.fromkeys(c for c in g2_raw if c.strip()))
    if not g1_list or not g2_list:
        raise ValueError(f"partner_chains {partner_chains!r} requires non-empty chain groups on both sides of '_'")
    if set(g1_list) & set(g2_list):
        raise ValueError(f"partner_chains {partner_chains!r} has overlapping chain(s): {sorted(set(g1_list) & set(g2_list))}")
    src_lines = src_pdb.read_text(encoding="utf-8", errors="replace").splitlines()
    present_ch = {ln[21:22].strip() for ln in src_lines if ln.startswith(("ATOM  ", "HETATM")) and ln[21:22].strip()}
    if present_ch:
        missing_ch = [c for c in (*g1_list, *g2_list) if c not in present_ch]
        if missing_ch:
            raise ValueError(f"partner_chains {partner_chains!r} references chain(s) {missing_ch} absent from structure ({sorted(present_ch)})")
    keep = set(g1_list) | set(g2_list)
    lines = [
        ln for ln in src_lines
        if (not ln.startswith(("ATOM  ", "HETATM")))
        or (ln[21:22].strip() in keep and ln[17:20].strip() not in ("HOH", "WAT"))
    ]
    dst_pdb.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dst_pdb


def _run_pyrosetta_multi_structure_batch(
    args: argparse.Namespace,
    batch_items: list[dict[str, Any]],
    *,
    scorefxn: str,
    want_premin: bool,
    want_pack_sep: bool,
    n_reps: int,
    t0: float,
) -> dict[str, Any]:
    """Parallel multi-structure `pyrosetta_interface` batch evaluator (e.g. consuming `folded_batch.tar`)."""
    import shutil as _shutil

    if "_" not in str(args.partner_chains or ""):
        raise ValueError(f"pyrosetta_interface requires partner_chains in 'G1_G2' format (e.g. 'A_B' or 'E_I'), got {args.partner_chains!r}")
    work_dir = Path(tempfile.mkdtemp(prefix="gx_pe_multi_", dir="/tmp"))
    try:
        code_sha = code_fingerprint([Path(__file__), Path(gx_item_cache.__file__)])
        origin_lists: list[list[dict[str, Any]]] = []
        pending_ic_store: dict[str, dict[str, Any]] = {}
        item_states: list[dict[str, Any]] = []
        cif_pairs: list[tuple[Path, Path]] = []
        cif_state_map: dict[Path, list[dict[str, Any]]] = {}

        for it in batch_items:
            idx_b, iid = int(it["_index"]), str(it["item_id"])
            sp_raw = str(it.get("structure_path") or "").strip()
            st: dict[str, Any] = {
                "item_id": iid, "index": idx_b, "status": "PENDING", "error": None,
                "src_path": Path(sp_raw) if sp_raw else None, "pdb_path": None,
                "raw_pdb_sha": None, "eff_pdb_sha": None,
            }
            if not sp_raw or not Path(sp_raw).is_file():
                st["status"] = "FAILED"
                st["error"] = f"FileNotFoundError: missing structure_path {sp_raw!r}"
            elif Path(sp_raw).suffix.lower() in (".cif", ".mmcif"):
                dst_p = work_dir / f"conv_{idx_b:06d}.pdb"
                cif_pairs.append((Path(sp_raw), dst_p))
                cif_state_map.setdefault(Path(sp_raw), []).append(st)
                st["conv_pdb"] = dst_p
            else:
                st["conv_pdb"] = Path(sp_raw)
            item_states.append(st)

        cif_errs = _convert_cifs_to_pdbs(cif_pairs)
        for src_p, err_s in cif_errs.items():
            for st_e in cif_state_map.get(src_p, ()):
                st_e["status"] = "FAILED"
                st_e["error"] = err_s

        for st in item_states:
            if st["status"] != "PENDING":
                continue
            try:
                clean_p = work_dir / f"clean_{st['index']:06d}.pdb"
                st["pdb_path"] = _filter_partner_pdb(st["conv_pdb"], clean_p, args.partner_chains)
                st["raw_pdb_sha"] = hashlib.sha256(st["pdb_path"].read_bytes()).hexdigest()
            except Exception as exc:
                st["status"] = "FAILED"
                st["error"] = f"{type(exc).__name__}: {exc}"

        req_w = int(getattr(args, "workers", 0) or 0)
        auto_w = _effective_cpu_count()
        eff_workers = 1
        premin_cache_hits = 0

        keep_relaxed = bool(getattr(args, "keep_relaxed_pdb", False))
        valid_states = [s for s in item_states if s["status"] == "PENDING"]
        premin_by_item_rep: dict[tuple[int, int], Path] = {}
        if want_premin and valid_states:
            # Independent per-(item, replicate) premin seeds so n_reps >= 2 runs genuinely independent relaxation!
            pm_pairs = [(s, r_i, _norm_pose_seed(int(args.seed) + 1009 * r_i)) for s in valid_states for r_i in range(n_reps)]
            pm_keys = [
                compute_item_key("bio-physics-energy@1", {
                    "kind": "premin_wt", "prep_ver": 1, "code_sha": code_sha,
                    "pdb_sha256": s["raw_pdb_sha"], "scorefxn": scorefxn,
                    "cartesian": False, "pose_seed": p_seed,
                })
                for s, _r_i, p_seed in pm_pairs
            ]
            pm_hits, pm_origins = lookup_items("bio-physics-energy@1", pm_keys)
            if pm_origins:
                origin_lists.append(pm_origins)
            miss_pairs: list[tuple[dict[str, Any], int, int, str]] = []
            for (s, r_i, p_seed), pk in zip(pm_pairs, pm_keys):
                if pk in pm_hits and isinstance(pm_hits[pk].get("pdb_gz_b64"), str):
                    pm_text = gzip.decompress(base64.b64decode(pm_hits[pk]["pdb_gz_b64"].encode("ascii"))).decode("utf-8")
                    pm_p = work_dir / f"premin_{s['index']:06d}_rep{r_i}.pdb"
                    pm_p.write_text(pm_text, encoding="utf-8")
                    premin_by_item_rep[(int(s["index"]), r_i)] = pm_p
                    premin_cache_hits += 1
                else:
                    miss_pairs.append((s, r_i, p_seed, pk))
            if miss_pairs:
                uniq_pm_keys: list[str] = []
                uniq_pm_tasks: list[dict[str, Any]] = []
                seen_pk: set[str] = set()
                for s, _r_i, p_seed, pk in miss_pairs:
                    if pk not in seen_pk:
                        seen_pk.add(pk)
                        uniq_pm_keys.append(pk)
                        uniq_pm_tasks.append({"pdb_path": str(s["pdb_path"]), "scorefxn": scorefxn, "cartesian": False, "pose_seed": p_seed})
                pm_w = max(1, min(req_w if req_w > 0 else auto_w, auto_w, len(uniq_pm_tasks)))
                eff_workers = max(eff_workers, pm_w)
                with ProcessPoolExecutor(max_workers=pm_w, mp_context=multiprocessing.get_context("fork")) as ex:
                    pm_res_list = list(ex.map(_premin_wt_worker, uniq_pm_tasks))
                pm_by_key = dict(zip(uniq_pm_keys, pm_res_list))
                for s, r_i, _p_seed, pk in miss_pairs:
                    res = pm_by_key[pk]
                    if res.get("status") == "SUCCEEDED" and res.get("pdb_text"):
                        pm_text = str(res["pdb_text"])
                        pm_p = work_dir / f"premin_{s['index']:06d}_rep{r_i}.pdb"
                        pm_p.write_text(pm_text, encoding="utf-8")
                        premin_by_item_rep[(int(s["index"]), r_i)] = pm_p
                        pending_ic_store[pk] = {
                            "pdb_gz_b64": base64.b64encode(gzip.compress(pm_text.encode("utf-8"), mtime=0)).decode("ascii"),
                        }
                    else:
                        s["status"] = "FAILED"
                        s["error"] = f"WT pre-minimization failed: {res.get('error') or 'unknown error'}"

        unit_tasks: list[dict[str, Any]] = []
        unit_keys: list[str] = []
        for s in item_states:
            if s["status"] != "PENDING":
                continue
            for rep_i in range(n_reps):
                rep_pdb = premin_by_item_rep.get((int(s["index"]), rep_i), s["pdb_path"])
                rep_pdb_sha = hashlib.sha256(rep_pdb.read_bytes()).hexdigest()
                rep_pose_seed = _norm_pose_seed(int(args.seed) + 1009 * rep_i) if want_premin else _norm_pose_seed(int(args.seed))
                t_u = {
                    "pdb_path": str(rep_pdb), "partner_chains": args.partner_chains,
                    "scorefxn": scorefxn, "pack_separated": want_pack_sep,
                    "repack_radius": float(args.repack_radius),
                    "replicates": 1, "rep_idx": rep_i,
                    "seed": int(args.seed), "pose_seed": rep_pose_seed,
                    "variant_id": s["item_id"], "seed_key": "__GX_CANON_WT_BASE__",
                    "pts": [], "ref_repack_pts": [], "cartesian": False,
                    "_item_idx": s["index"],
                }
                k_u = compute_item_key("bio-physics-energy@1", {
                    "kind": "rep_eval", "code_sha": code_sha, "protocol": args.protocol,
                    "scorefxn": scorefxn, "premin_wt": want_premin, "pack_separated": want_pack_sep,
                    "pdb_sha256": rep_pdb_sha, "partner_chains": args.partner_chains,
                    "repack_radius": float(args.repack_radius), "rep_idx": rep_i,
                    "seed": int(args.seed), "pose_seed": rep_pose_seed,
                    "seed_key": "__GX_CANON_WT_BASE__", "cartesian": False,
                    "is_matched_wt": False, "pts": [], "ref_repack_pts": [],
                })
                unit_tasks.append(t_u)
                unit_keys.append(k_u)

        ic_hits, rep_origins = lookup_items("bio-physics-energy@1", unit_keys)
        if rep_origins:
            origin_lists.append(rep_origins)

        unique_missed_keys: list[str] = []
        unique_missed_tasks: list[dict[str, Any]] = []
        seen_miss: set[str] = set()
        for k_t, t in zip(unit_keys, unit_tasks):
            if k_t not in ic_hits and k_t not in seen_miss:
                seen_miss.add(k_t)
                unique_missed_keys.append(k_t)
                unique_missed_tasks.append(t)

        fresh_by_key: dict[str, dict[str, Any]] = {}
        if unique_missed_tasks:
            ev_w = max(1, min(req_w if req_w > 0 else auto_w, auto_w, len(unique_missed_tasks)))
            eff_workers = max(eff_workers, ev_w)
            if ev_w > 1:
                with ProcessPoolExecutor(max_workers=ev_w, mp_context=multiprocessing.get_context("fork")) as ex:
                    fresh_list = list(ex.map(_eval_pyrosetta_worker, unique_missed_tasks))
            else:
                fresh_list = [_eval_pyrosetta_worker(t) for t in unique_missed_tasks]
            for k_m, r_m in zip(unique_missed_keys, fresh_list):
                fresh_by_key[k_m] = r_m
                if r_m.get("status") == "SUCCEEDED":
                    pending_ic_store[k_m] = {rk: rv for rk, rv in r_m.items() if rk not in ("variant_id", "_item_idx", "rep_idx")}

        reps_by_idx: dict[int, dict[int, dict[str, Any]]] = {}
        all_unit_ok = True
        for k_t, t in zip(unit_keys, unit_tasks):
            src_row = ic_hits[k_t] if k_t in ic_hits else fresh_by_key[k_t]
            row_u = {**src_row, "variant_id": t["variant_id"], "rep_idx": int(t["rep_idx"])}
            if row_u.get("status") != "SUCCEEDED":
                all_unit_ok = False
            reps_by_idx.setdefault(int(t["_item_idx"]), {})[int(t["rep_idx"])] = row_u

        rows: list[dict[str, Any]] = []
        brecs: list[dict[str, Any]] = []
        n_failed = 0
        for s in item_states:
            idx_b, iid = int(s["index"]), str(s["item_id"])
            if s["status"] != "PENDING":
                n_failed += 1
                row_r = {"variant_id": iid, "status": "FAILED", "error": s["error"] or "failed"}
            else:
                rmap = reps_by_idx.get(idx_b, {})
                rep_rows = [rmap[r] for r in range(n_reps) if r in rmap]
                bad = next((r for r in rep_rows if r.get("status") != "SUCCEEDED"), None)
                if len(rep_rows) != n_reps or bad is not None:
                    n_failed += 1
                    row_r = {"variant_id": iid, "status": "FAILED", "error": (bad or {}).get("error") or "replicate failed"}
                else:
                    row_r = {"variant_id": iid, "status": "SUCCEEDED"}
                    num_keys = [k for k in rep_rows[0] if k not in ("variant_id", "status", "n_mutations", "rep_idx", "error") and isinstance(rep_rows[0].get(k), (int, float))]
                    for nk in num_keys:
                        if all(isinstance(r.get(nk), (int, float)) for r in rep_rows):
                            vals = [float(r[nk]) for r in rep_rows]
                            row_r[nk] = round(sum(vals) / len(vals), 4)
                            if n_reps >= 2 and nk in ("dg_separated", "dg_frozen"):
                                row_r[f"{nk}_sd"] = round(_sample_sd(vals), 4)
            rows.append(row_r)
            idir = item_out_dir(args.out, idx_b)
            if keep_relaxed and row_r["status"] == "SUCCEEDED":
                rel_pdbs: list[dict[str, Any]] = []
                for rep_i in range(n_reps):
                    src_rp = premin_by_item_rep.get((idx_b, rep_i))
                    if src_rp is not None and src_rp.is_file():
                        dst_rp = idir / f"relaxed_rep{rep_i}.pdb"
                        _shutil.copy2(src_rp, dst_rp)
                        r_dg = (reps_by_idx.get(idx_b, {}).get(rep_i) or {}).get("dg_separated")
                        rel_pdbs.append({"rep_idx": rep_i, "pdb": dst_rp.name, **({"dg_separated": round(float(r_dg), 4)} if isinstance(r_dg, (int, float)) else {})})
                if rel_pdbs:
                    row_r["relaxed_pdbs"] = rel_pdbs
            (idir / "energy.json").write_text(json.dumps(row_r, indent=2) + "\n", encoding="utf-8")
            rec_b: dict[str, Any] = {
                "item_id": iid, "index": idx_b, "status": row_r["status"],
                "seed": int(args.seed), "item_dir": f"items/{idx_b:06d}",
            }
            if row_r["status"] == "SUCCEEDED":
                m_keys = ("dg_separated", "dg_separated_sd", "dg_frozen", "dg_frozen_sd", "total_score", "dsasa", "delta_unsat_hbonds", "e_fa_atr", "e_fa_rep", "e_fa_sol", "e_fa_elec", "e_hbond_sc", "e_hbond_bb_sc")
                rec_b["metrics"] = {k: row_r[k] for k in m_keys if isinstance(row_r.get(k), (int, float))}
            else:
                rec_b["error"] = row_r.get("error") or "failed"
            brecs.append(rec_b)

        if pending_ic_store and n_failed == 0 and all_unit_ok:
            store_items("bio-physics-energy@1", pending_ic_store)

        cols = [
            "variant_id", "status", "dg_separated", "dg_separated_sd", "dg_frozen", "dg_frozen_sd",
            "total_score", "dsasa", "delta_unsat_hbonds",
            "e_fa_atr", "e_fa_rep", "e_fa_sol", "e_fa_elec", "e_hbond_sc", "e_hbond_bb_sc", "error",
        ]
        cols = [c for c in cols if any(c in r for r in rows)]
        with (args.out / "energies.csv").open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            for r in rows:
                w.writerow({c: r.get(c, "") for c in cols})

        item_cache_origins = merge_origins(origin_lists)
        item_cache_hits = sum(len(o.get("item_keys") or ()) for o in item_cache_origins)
        elapsed = round(time.monotonic() - t0, 2)
        succ_rows = [r for r in rows if r.get("status") == "SUCCEEDED" and isinstance(r.get("dg_separated"), (int, float))]
        best_row = min(succ_rows, key=lambda r: float(r["dg_separated"])) if succ_rows else None
        units_note = f"PyRosetta {scorefxn} scores are in Rosetta Energy Units (REU), not calibrated experimental kcal/mol."
        phys_warnings: list[str] = []
        up_metrics_by_id = {str(it.get("item_id")): (it.get("metrics") or {}) for it in batch_items if isinstance(it, dict)}
        for r in succ_rows:
            vid = str(r.get("variant_id") or "")
            upm = up_metrics_by_id.get(vid) or {}
            rmsd_v = upm.get("sc_rmsd_A")
            dg_v = r.get("dg_separated")
            if isinstance(rmsd_v, (int, float)) and isinstance(dg_v, (int, float)) and float(rmsd_v) > 2.5 and float(dg_v) < -25.0:
                phys_warnings.append(f"{vid}: strong dG_separated={dg_v:.2f} REU despite high upstream sc_rmsd_A={rmsd_v:.2f} A")
            sd_v = r.get("dg_separated_sd")
            if isinstance(sd_v, (int, float)) and float(sd_v) > 2.0:
                phys_warnings.append(f"{vid}: high replicate spread dg_separated_sd={sd_v:.2f} REU")
        return write_batch_outputs(
            args.out, method="bio-physics-energy@1", protocol="pyrosetta_interface_multi_structure",
            warm_state="warm_verified", records=brecs,
            extra_summary={
                "partner_chains": args.partner_chains,
                "scorefxn": scorefxn,
                "premin_wt": want_premin,
                "replication_mode": "independent_premin_and_iam" if want_premin else "iam_only",
                "premin_cache_hits": premin_cache_hits,
                "pack_separated": want_pack_sep,
                "keep_relaxed_pdb": keep_relaxed,
                "binding_mode": "repacked_separated" if want_pack_sep else "rigid_frozen_interface",
                "workers_used": eff_workers,
                "energies_csv_columns": cols,
                "units_note": units_note,
                **({"warnings": phys_warnings[:6]} if phys_warnings else {}),
                "item_cache_hits": item_cache_hits,
                **({"item_cache_origins": item_cache_origins} if item_cache_origins else {}),
                "gx_metrics": {
                    **({"best_dg_separated_reu": round(float(best_row["dg_separated"]), 3), "best_item_id": best_row["variant_id"]} if best_row else {}),
                    "elapsed_s": elapsed,
                    "item_cache_hits": item_cache_hits,
                },
            },
        )
    finally:
        _shutil.rmtree(work_dir, ignore_errors=True)


def _run_pyrosetta_protocol(args: argparse.Namespace) -> dict[str, Any]:
    import shutil as _shutil

    t0 = time.monotonic()
    scorefxn = str(getattr(args, "scorefxn", "ref2015") or "ref2015").strip().lower()
    if scorefxn not in ("ref2015", "beta_nov16"):
        raise ValueError(f"Unsupported scorefxn {scorefxn!r}; expected 'ref2015' or 'beta_nov16'")
    use_cart = args.protocol == "pyrosetta_cart"
    want_premin = bool(getattr(args, "premin_wt", False)) and args.protocol in ("pyrosetta_ddg", "pyrosetta_cart", "pyrosetta_interface")
    want_pack_sep = True if args.protocol == "pyrosetta_interface" else bool(getattr(args, "pack_separated", False))
    n_reps = max(1, int(getattr(args, "replicates", 1) or 1))

    batch_extract_dir: Path | None = None
    batch_items: list[dict[str, Any]] | None = None
    if args.batch and args.batch.is_file():
        batch_extract_dir = Path(tempfile.mkdtemp(prefix="gx_pe_batch_", dir="/tmp"))
        try:
            batch_items = parse_batch_manifest(args.batch, extract_dir=batch_extract_dir)
        except Exception:
            _shutil.rmtree(batch_extract_dir, ignore_errors=True)
            raise
    try:
        has_per_item_struct = bool(batch_items) and any(isinstance(it.get("structure_path"), str) and it["structure_path"].strip() for it in batch_items)
        if has_per_item_struct:
            if args.protocol != "pyrosetta_interface":
                raise ValueError("Multi-structure --batch (with per-item structure_path) requires --protocol pyrosetta_interface")
            return _run_pyrosetta_multi_structure_batch(
                args, batch_items, scorefxn=scorefxn, want_premin=want_premin, want_pack_sep=want_pack_sep, n_reps=n_reps, t0=t0,
            )
        if not args.structure or not args.structure.is_file():
            raise ValueError("--structure is required unless --batch provides per-item structure_path with --protocol pyrosetta_interface")
        return _run_pyrosetta_single_structure(
            args, batch_items=batch_items, scorefxn=scorefxn, use_cart=use_cart,
            want_premin=want_premin, want_pack_sep=want_pack_sep, n_reps=n_reps, t0=t0,
        )
    finally:
        if batch_extract_dir is not None:
            _shutil.rmtree(batch_extract_dir, ignore_errors=True)


def _run_pyrosetta_single_structure(
    args: argparse.Namespace,
    *,
    batch_items: list[dict[str, Any]] | None,
    scorefxn: str,
    use_cart: bool,
    want_premin: bool,
    want_pack_sep: bool,
    n_reps: int,
    t0: float,
) -> dict[str, Any]:

    # Convert mmCIF -> PDB (using gemmi in gx-cycpep-tools) and keep ONLY partner chains if partner_chains specified
    pdb_in = args.structure
    tmp_clean: Path | None = None
    tmp_premin: Path | None = None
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
        g1_raw, g2_raw = args.partner_chains.split("_", 1)
        g1_list = list(dict.fromkeys(c for c in g1_raw if c.strip()))
        g2_list = list(dict.fromkeys(c for c in g2_raw if c.strip()))
        if not g1_list or not g2_list:
            raise ValueError(f"partner_chains {args.partner_chains!r} requires non-empty chain groups on both sides of '_'")
        if set(g1_list) & set(g2_list):
            raise ValueError(f"partner_chains {args.partner_chains!r} has overlapping chain(s): {sorted(set(g1_list) & set(g2_list))}")
        src_lines = src_pdb.read_text(encoding="utf-8", errors="replace").splitlines()
        present_ch = {ln[21:22].strip() for ln in src_lines if ln.startswith(("ATOM  ", "HETATM")) and ln[21:22].strip()}
        if present_ch:
            missing_ch = [c for c in (*g1_list, *g2_list) if c not in present_ch]
            if missing_ch:
                raise ValueError(f"partner_chains {args.partner_chains!r} references chain(s) {missing_ch} absent from structure ({sorted(present_ch)})")
        keep = set(g1_list) | set(g2_list)
        lines = [
            ln for ln in src_lines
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
        code_sha = code_fingerprint([Path(__file__), Path(gx_item_cache.__file__)])
        raw_pdb_sha = hashlib.sha256(pdb_in.read_bytes()).hexdigest()
        origin_lists: list[list[dict[str, Any]]] = []
        pending_ic_store: dict[str, dict[str, Any]] = {}
        premin_used = False
        premin_cache_hit = False
        keep_relaxed = bool(getattr(args, "keep_relaxed_pdb", False))
        single_pose_seed = _norm_pose_seed(int(args.seed))

        if want_premin:
            pm_key = compute_item_key("bio-physics-energy@1", {
                "kind": "premin_wt",
                "prep_ver": 1,
                "code_sha": code_sha,
                "pdb_sha256": raw_pdb_sha,
                "scorefxn": scorefxn,
                "cartesian": use_cart,
                "pose_seed": single_pose_seed,
            })
            pm_hits, pm_origins = lookup_items("bio-physics-energy@1", [pm_key])
            if pm_key in pm_hits and isinstance(pm_hits[pm_key].get("pdb_gz_b64"), str):
                pm_text = gzip.decompress(base64.b64decode(pm_hits[pm_key]["pdb_gz_b64"].encode("ascii"))).decode("utf-8")
                premin_cache_hit = True
                if pm_origins:
                    origin_lists.append(pm_origins)
            else:
                # Run premin_wt inside isolated forked child so parent NEVER initializes PyRosetta!
                pm_task = {"pdb_path": str(pdb_in), "scorefxn": scorefxn, "cartesian": use_cart, "pose_seed": single_pose_seed}
                with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("fork")) as pm_ex:
                    pm_res = pm_ex.submit(_premin_wt_worker, pm_task).result()
                if pm_res.get("status") != "SUCCEEDED" or not pm_res.get("pdb_text"):
                    raise RuntimeError(f"WT pre-minimization failed: {pm_res.get('error') or 'unknown error'}")
                pm_text = str(pm_res["pdb_text"])
                pending_ic_store[pm_key] = {
                    "pdb_gz_b64": base64.b64encode(gzip.compress(pm_text.encode("utf-8"), mtime=0)).decode("ascii"),
                }
            tf_pm = tempfile.NamedTemporaryFile(suffix=".pdb", mode="w", delete=False)
            tf_pm.write(pm_text)
            tf_pm.close()
            tmp_premin = Path(tf_pm.name)
            pdb_in = tmp_premin
            premin_used = True
            if keep_relaxed:
                (args.out / "relaxed_wt.pdb").write_text(pm_text, encoding="utf-8")

        eff_pdb_sha = hashlib.sha256(pdb_in.read_bytes()).hexdigest()

        pre_failed: list[dict[str, Any]] = []
        variants: list[tuple[str, list[dict[str, Any]]]] = []
        item_meta_by_vid: dict[str, tuple[int, str, int]] = {}
        if batch_items is not None:
            for it in batch_items:
                idx_b, iid = int(it["_index"]), str(it["item_id"])
                mraw = it.get("mutations") if it.get("mutations") is not None else (it.get("variant") or it.get("variant_id") or iid)
                # CRN-consistent scientific seed: derive batch report metadata from job seed (never breaks subset reuse!)
                it_seed = int(args.seed)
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

        # Build per-replicate unit tasks with exact CRN seed_key = canonical sk_sites!
        unit_tasks: list[dict[str, Any]] = []
        for idx_v, (vid, pts) in enumerate(variants):
            sk = site_key_by_idx[idx_v]
            sk_sites = "+".join(f"{c}:{p}{i.strip()}" for c, p, i in sk) if sk else "__GX_CANON_WT_BASE__"
            for rep_i in range(n_reps):
                unit_tasks.append({
                    "pdb_path": str(pdb_in), "partner_chains": args.partner_chains,
                    "scorefxn": scorefxn, "pack_separated": want_pack_sep,
                    "repack_radius": float(args.repack_radius),
                    "replicates": 1, "rep_idx": rep_i,
                    "seed": int(args.seed), "pose_seed": int(args.seed),
                    "variant_id": vid, "seed_key": sk_sites,
                    "pts": pts, "ref_repack_pts": [],
                    "cartesian": use_cart, "_is_matched_wt": False, "_var_idx": idx_v,
                })
        for sk, rpts in sorted(wt_site_sets.items()):
            sk_sites = "+".join(f"{c}:{p}{i.strip()}" for c, p, i in sk)
            sk_label = wt_match_pref + sk_sites
            for rep_i in range(n_reps):
                unit_tasks.append({
                    "pdb_path": str(pdb_in), "partner_chains": args.partner_chains,
                    "scorefxn": scorefxn, "pack_separated": want_pack_sep,
                    "repack_radius": float(args.repack_radius),
                    "replicates": 1, "rep_idx": rep_i,
                    "seed": int(args.seed), "pose_seed": int(args.seed),
                    "variant_id": sk_label, "seed_key": sk_sites,
                    "pts": [], "ref_repack_pts": rpts,
                    "cartesian": use_cart, "_is_matched_wt": True,
                })

        unit_keys = [
            compute_item_key("bio-physics-energy@1", {
                "kind": "rep_eval", "code_sha": code_sha, "protocol": args.protocol,
                "scorefxn": scorefxn, "premin_wt": premin_used, "pack_separated": want_pack_sep,
                "pdb_sha256": eff_pdb_sha,
                "partner_chains": args.partner_chains, "repack_radius": float(args.repack_radius),
                "rep_idx": int(t["rep_idx"]), "seed": int(t["seed"]), "pose_seed": int(t["pose_seed"]),
                "seed_key": str(t["seed_key"]), "cartesian": bool(t["cartesian"]),
                "is_matched_wt": bool(t["_is_matched_wt"]),
                "pts": sorted([p["chain"], p["wt"], int(p["pos"]), p["ins"], p["mut"]] for p in t["pts"]),
                "ref_repack_pts": sorted([rp["chain"], int(rp["pos"]), rp["ins"]] for rp in t["ref_repack_pts"]),
            })
            for t in unit_tasks
        ]
        ic_hits, rep_origins = lookup_items("bio-physics-energy@1", unit_keys)
        if rep_origins:
            origin_lists.append(rep_origins)

        # Deduplicate identical missed keys BEFORE dispatch so identical duplicates compute once!
        unique_missed_keys: list[str] = []
        unique_missed_tasks: list[dict[str, Any]] = []
        seen_miss_k: set[str] = set()
        for k_t, t in zip(unit_keys, unit_tasks):
            if k_t not in ic_hits and k_t not in seen_miss_k:
                seen_miss_k.add(k_t)
                unique_missed_keys.append(k_t)
                unique_missed_tasks.append(t)

        fresh_by_key: dict[str, dict[str, Any]] = {}
        eff_workers = 1
        if unique_missed_tasks:
            req_w = int(getattr(args, "workers", 0) or 0)
            auto_w = _effective_cpu_count()
            eff_workers = min(req_w if req_w > 0 else auto_w, auto_w, len(unique_missed_tasks))
            eff_workers = max(1, eff_workers)
            if eff_workers > 1:
                with ProcessPoolExecutor(max_workers=eff_workers, mp_context=multiprocessing.get_context("fork")) as ex:
                    fresh_list = list(ex.map(_eval_pyrosetta_worker, unique_missed_tasks))
            else:
                fresh_list = [_eval_pyrosetta_worker(t) for t in unique_missed_tasks]
            for k_m, r_m in zip(unique_missed_keys, fresh_list):
                fresh_by_key[k_m] = r_m
                if r_m.get("status") == "SUCCEEDED":
                    pending_ic_store[k_m] = {rk: rv for rk, rv in r_m.items() if rk not in ("variant_id", "_var_idx", "rep_idx")}

        # Fan out unit results back to exact (_var_idx, rep_idx) and matched WT (sk_label, rep_idx)
        var_reps_by_idx: dict[int, dict[int, dict[str, Any]]] = {}
        wt_match_reps: dict[str, dict[int, dict[str, Any]]] = {}
        all_unit_ok = True
        for k_t, t in zip(unit_keys, unit_tasks):
            src_row = ic_hits[k_t] if k_t in ic_hits else fresh_by_key[k_t]
            row_u = {**src_row, "variant_id": t["variant_id"], "rep_idx": int(t["rep_idx"])}
            if row_u.get("status") != "SUCCEEDED":
                all_unit_ok = False
            if t["_is_matched_wt"]:
                wt_match_reps.setdefault(str(t["variant_id"]), {})[int(t["rep_idx"])] = row_u
            else:
                var_reps_by_idx.setdefault(int(t["_var_idx"]), {})[int(t["rep_idx"])] = row_u

        item_cache_origins = merge_origins(origin_lists)
        item_cache_hits = sum(len(o.get("item_keys") or ()) for o in item_cache_origins)
    finally:
        if tmp_premin is not None:
            tmp_premin.unlink(missing_ok=True)
        if tmp_clean is not None:
            tmp_clean.unlink(missing_ok=True)
        if tmp_cif is not None:
            tmp_cif.unlink(missing_ok=True)

    def _agg_raw_reps(vid_label: str, n_mut: int, rep_map: dict[int, dict[str, Any]]) -> dict[str, Any]:
        rep_rows = [rep_map[r] for r in range(n_reps) if r in rep_map]
        if len(rep_rows) != n_reps:
            return {"variant_id": vid_label, "status": "FAILED", "n_mutations": n_mut, "error": "missing replicate result"}
        bad = next((r for r in rep_rows if r.get("status") != "SUCCEEDED"), None)
        if bad is not None:
            return {"variant_id": vid_label, "status": "FAILED", "n_mutations": n_mut, "error": bad.get("error") or "replicate failed"}
        agg: dict[str, Any] = {"variant_id": vid_label, "status": "SUCCEEDED", "n_mutations": n_mut}
        num_keys = [k for k in rep_rows[0] if k not in ("variant_id", "status", "n_mutations", "rep_idx", "error") and isinstance(rep_rows[0].get(k), (int, float))]
        for nk in num_keys:
            if all(isinstance(r.get(nk), (int, float)) for r in rep_rows):
                agg[nk] = sum(float(r[nk]) for r in rep_rows) / len(rep_rows)
        return agg

    wt_base_idx = next((i for i, (vid, _) in enumerate(variants) if vid == wt_base_id), None)
    if wt_base_idx is None:
        wt_base_idx = next((i for i, (vid, pts) in enumerate(variants) if vid.upper() == "WT" and not pts), None)
    wt_base_reps = var_reps_by_idx.get(wt_base_idx, {}) if wt_base_idx is not None else {}
    wt_row = _agg_raw_reps("WT", 0, wt_base_reps)
    if wt_row.get("status") != "SUCCEEDED":
        raise RuntimeError(f"WT evaluation failed: {wt_row.get('error') or 'missing WT'}")

    rows: list[dict[str, Any]] = []
    n_failed = 0
    for idx_v, (vid, pts) in enumerate(variants):
        if vid == wt_base_id and batch_items is not None:
            continue
        disp_vid = "WT" if vid == wt_base_id else vid
        rep_map = var_reps_by_idx.get(idx_v, {})
        agg = _agg_raw_reps(disp_vid, len(pts), rep_map)
        if agg.get("status") != "SUCCEEDED":
            n_failed += 1
            rows.append(agg)
            continue
        sk = site_key_by_idx[idx_v]
        if sk:
            sk_label = wt_match_pref + "+".join(f"{c}:{p}{i.strip()}" for c, p, i in sk)
            ref_reps = wt_match_reps.get(sk_label, {})
        else:
            ref_reps = wt_base_reps
        if len(ref_reps) != n_reps or any(ref_reps[r].get("status") != "SUCCEEDED" for r in range(n_reps)):
            err_ref = next((ref_reps[r].get("error") for r in range(n_reps) if r in ref_reps and ref_reps[r].get("status") != "SUCCEEDED"), "matched WT failed or missing")
            agg["status"], agg["error"] = "FAILED", str(err_ref or "matched WT failed")
            n_failed += 1
            rows.append(agg)
            continue

        tot_deltas = [float(rep_map[r]["total_score"]) - float(ref_reps[r]["total_score"]) for r in range(n_reps)]
        agg["ddg_total_reu"] = round(sum(tot_deltas) / n_reps, 4)
        if all("dg_separated" in rep_map[r] and "dg_separated" in ref_reps[r] for r in range(n_reps)):
            b_deltas = [float(rep_map[r]["dg_separated"]) - float(ref_reps[r]["dg_separated"]) for r in range(n_reps)]
            agg["ddg_bind_reu"] = round(sum(b_deltas) / n_reps, 4)
            if n_reps >= 2:
                agg["ddg_bind_sd"] = round(_sample_sd(b_deltas), 4)
        if all("dg_frozen" in rep_map[r] and "dg_frozen" in ref_reps[r] for r in range(n_reps)):
            f_deltas = [float(rep_map[r]["dg_frozen"]) - float(ref_reps[r]["dg_frozen"]) for r in range(n_reps)]
            agg["ddg_bind_frozen_reu"] = round(sum(f_deltas) / n_reps, 4)
            if n_reps >= 2:
                agg["ddg_bind_frozen_sd"] = round(_sample_sd(f_deltas), 4)
        for nm in _ENERGY_TERM_NAMES:
            ek = f"e_{nm}"
            if all(ek in rep_map[r] and ek in ref_reps[r] for r in range(n_reps)):
                t_deltas = [float(rep_map[r][ek]) - float(ref_reps[r][ek]) for r in range(n_reps)]
                agg[f"ddg_{nm}"] = round(sum(t_deltas) / n_reps, 4)
        if all("dg_intrapartner" in rep_map[r] and "dg_intrapartner" in ref_reps[r] for r in range(n_reps)):
            ip_deltas = [float(rep_map[r]["dg_intrapartner"]) - float(ref_reps[r]["dg_intrapartner"]) for r in range(n_reps)]
            agg["ddg_intrapartner_reu"] = round(sum(ip_deltas) / n_reps, 4)
        rows.append(agg)

    for pf in pre_failed:
        n_failed += 1
        rows.append(pf)

    if pending_ic_store and n_failed == 0 and not pre_failed and all_unit_ok:
        store_items("bio-physics-energy@1", pending_ic_store)

    cols = [
        "variant_id", "status", "n_mutations",
        "ddg_bind_frozen_reu", "ddg_bind_frozen_sd",
        "ddg_bind_reu", "ddg_bind_sd", "dg_separated",
        "ddg_fa_atr", "ddg_fa_rep", "ddg_fa_sol", "ddg_fa_elec", "ddg_hbond_sc", "ddg_hbond_bb_sc",
        "ddg_intrapartner_reu",
        "ddg_total_reu", "total_score", "dsasa", "delta_unsat_hbonds", "error",
    ]
    cols = [c for c in cols if any(c in r for r in rows)]
    with (args.out / "energies.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: round(r[c], 4) if isinstance(r.get(c), float) else r.get(c, "") for c in cols})

    elapsed = round(time.monotonic() - t0, 2)
    units_note = f"PyRosetta {scorefxn} scores are in Rosetta Energy Units (REU), not calibrated experimental kcal/mol."
    tight_shell_warning = (
        f"pyrosetta_cart with repack_radius={float(args.repack_radius):g}A (<7.5A) can trap bulky interface substitutions "
        "in steric clash against frozen neighbors; check ddg_fa_rep or widen repack_radius (>=8A)."
        if (args.protocol == "pyrosetta_cart" and float(args.repack_radius) < 7.5)
        else None
    )
    single_warnings: list[str] = []
    if tight_shell_warning:
        single_warnings.append(str(tight_shell_warning))
    for r_w in rows:
        if r_w.get("status") != "SUCCEEDED":
            continue
        sd_v = r_w.get("ddg_bind_sd") if r_w.get("ddg_bind_sd") is not None else r_w.get("ddg_bind_frozen_sd")
        if isinstance(sd_v, (int, float)) and float(sd_v) > 2.0:
            single_warnings.append(f"{r_w['variant_id']}: high replicate spread ddg_sd={float(sd_v):.2f} REU")
    if batch_items is not None:
        by_vid = {str(r["variant_id"]): r for r in rows}
        brecs: list[dict[str, Any]] = []
        for it in batch_items:
            idx_b, iid = int(it["_index"]), str(it["item_id"])
            r_it = by_vid.get(iid, {"status": "FAILED", "error": "missing result"})
            idir = item_out_dir(args.out, idx_b)
            (idir / "energy.json").write_text(json.dumps(r_it, indent=2) + "\n", encoding="utf-8")
            rec_b: dict[str, Any] = {
                "item_id": iid,
                "index": idx_b,
                "status": r_it.get("status", "FAILED"),
                "seed": item_meta_by_vid[iid][2],
                "item_dir": f"items/{idx_b:06d}",
            }
            if r_it.get("status") == "SUCCEEDED":
                metric_keys = (
                    "ddg_bind_frozen_reu",
                    "ddg_bind_reu",
                    "dg_separated",
                    "ddg_fa_atr",
                    "ddg_fa_rep",
                    "ddg_total_reu",
                    "total_score",
                    "ddg_intrapartner_reu",
                )
                rec_b["metrics"] = {
                    k: round(r_it[k], 4)
                    for k in metric_keys
                    if isinstance(r_it.get(k), (int, float))
                }
            else:
                rec_b["error"] = r_it.get("error") or "failed"
            brecs.append(rec_b)
        return write_batch_outputs(
            args.out, method="bio-physics-energy@1", protocol=args.protocol,
            warm_state="warm_verified", records=brecs,
            extra_summary={
                "partner_chains": args.partner_chains,
                "scorefxn": scorefxn,
                "premin_wt": premin_used,
                "premin_cache_hit": premin_cache_hit,
                "replication_mode": "shared_premin_crn" if premin_used else "iam_crn",
                "keep_relaxed_pdb": keep_relaxed,
                **({"relaxed_wt_pdb": "relaxed_wt.pdb"} if (keep_relaxed and premin_used) else {}),
                "pack_separated": want_pack_sep,
                "binding_mode": "repacked_separated" if want_pack_sep else "rigid_frozen_interface",
                "workers_used": eff_workers,
                "energies_csv_columns": cols,
                "units_note": units_note,
                **({"tight_shell_warning": tight_shell_warning} if tight_shell_warning else {}),
                **({"warnings": single_warnings[:6]} if single_warnings else {}),
                "wt_metrics": {k: round(v, 4) if isinstance(v, float) else v for k, v in wt_row.items()},
                "item_cache_hits": item_cache_hits,
                **({"item_cache_origins": item_cache_origins} if item_cache_origins else {}),
                "gx_metrics": {
                    "wt_dg_separated_reu": round(float(wt_row.get("dg_separated", 0.0)), 3),
                    "wt_dg_frozen_reu": round(float(wt_row.get("dg_frozen", 0.0)), 3),
                    "elapsed_s": elapsed,
                    "item_cache_hits": item_cache_hits,
                },
            },
        )
    n_succeeded = len(rows) - n_failed
    status = "SUCCEEDED" if n_failed == 0 else ("PARTIAL" if n_succeeded > 0 else "FAILED")
    return {
        "schema": "bio.physics_summary/1",
        "method": "bio-physics-energy@1",
        "protocol": args.protocol,
        "scorefxn": scorefxn,
        "premin_wt": premin_used,
        "premin_cache_hit": premin_cache_hit,
        "replication_mode": "shared_premin_crn" if premin_used else "iam_crn",
        "keep_relaxed_pdb": keep_relaxed,
        **({"relaxed_wt_pdb": "relaxed_wt.pdb"} if (keep_relaxed and premin_used) else {}),
        "pack_separated": want_pack_sep,
        "binding_mode": "repacked_separated" if want_pack_sep else "rigid_frozen_interface",
        "workers_used": eff_workers,
        "status": status,
        "warm_state": "warm_verified",
        "partner_chains": args.partner_chains,
        "n_total": len(rows), "n_succeeded": n_succeeded, "n_failed": n_failed,
        "energies_csv_columns": cols,
        "units_note": units_note,
        **({"tight_shell_warning": tight_shell_warning} if tight_shell_warning else {}),
        **({"warnings": single_warnings[:6]} if single_warnings else {}),
        "wt_metrics": {k: round(v, 4) if isinstance(v, float) else v for k, v in wt_row.items()},
        "item_cache_hits": item_cache_hits,
        **({"item_cache_origins": item_cache_origins} if item_cache_origins else {}),
        "gx_metrics": {
            "n_variants": len(rows), "n_failed": n_failed,
            "wt_dg_separated_reu": round(float(wt_row.get("dg_separated", 0.0)), 3),
            "wt_dg_frozen_reu": round(float(wt_row.get("dg_frozen", 0.0)), 3),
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
        for it in parse_batch_manifest(args.batch, extract_dir=work / "batch_in"):
            fp_raw = str(it.get("file_path") or "").strip()
            lig_items.append((str(it["item_id"]), str(it.get("smiles") or it.get("ligand_smiles") or "").strip(), Path(fp_raw) if fp_raw else None))
    if not lig_items:
        raise ValueError("gnina_dock requires --ligand-smiles, --ligands, or --batch")

    if not args.structure or not args.structure.is_file():
        raise ValueError("gnina_dock requires --structure")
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


def _parse_bool_arg(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off"):
        return False
    raise argparse.ArgumentTypeError(f"Expected boolean value, got {v!r}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", type=Path, default=None)
    ap.add_argument("--variants", type=Path, default=None)
    ap.add_argument("--ligands", type=Path, default=None)
    ap.add_argument("--autobox-ligand", type=Path, default=None)
    ap.add_argument("--batch", type=Path, default=None)
    ap.add_argument("--protocol", default="pyrosetta_ddg", choices=("pyrosetta_ddg", "pyrosetta_cart", "pyrosetta_interface", "gnina_dock"))
    ap.add_argument("--scorefxn", default="ref2015", choices=("ref2015", "beta_nov16"))
    ap.add_argument("--premin-wt", default=True, type=_parse_bool_arg)
    ap.add_argument("--pack-separated", default=False, type=_parse_bool_arg)
    ap.add_argument("--keep-relaxed-pdb", default=False, type=_parse_bool_arg)
    ap.add_argument("--partner-chains", default="A_B")
    ap.add_argument("--variant-list", default="")
    ap.add_argument("--ligand-smiles", default="")
    ap.add_argument("--pocket-residues", default="")
    ap.add_argument("--repack-radius", type=float, default=8.0)
    ap.add_argument("--replicates", type=int, default=1)
    ap.add_argument("--workers", type=int, default=0)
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
