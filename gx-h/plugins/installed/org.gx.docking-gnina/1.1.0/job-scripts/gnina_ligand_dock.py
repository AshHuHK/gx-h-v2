#!/usr/bin/env python3
"""Gnina v1.3.2 CNN-scored molecular docking plugin (`gnina-ligand-dock@2`, CPU-pool).

Single-source GX thin-compiled capability driving the SHA-256-verified `gnina v1.3.2`
binary with shared libraries resolved from `gx-cycpep-tools`:
  - Accepts PDB/mmCIF receptor (`bio.structure/1`) plus either a 3D ligand file
    (`.sdf`/`.mol2`/`.pdb`/`.cif`) OR a typed `bio.macrocycle_candidates/1` JSON
    (generating deterministic RDKit `ETKDGv3` macrocycle 3D conformers automatically).
  - Supports pocket box definition via optional `autobox_ligand?`, explicit coordinates
    (`use_explicit_box="true"`), or hotspot centroid from optional `target_spec?`.
  - Runs on the CPU pool by default (`no_gpu="true"`, `cpu_threads=6`, no exclusive GPU
    lease) while preserving full Vina + CrossDocked/Redocked CNN `rescore` parity and
    leaving GPUs free for structure-prediction / design workloads. Callers requiring
    exclusive GPU acceleration can explicitly pin `gnina-ligand-dock@1`.
  - Emits `docking-results.json` (Vina affinity kcal/mol, CNN pose score, CNN affinity pKd,
    CNN_VS, box provenance) and `docked-poses.sdf` with an explicit computational-score
    disclaimer.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping

import gemmi
from rdkit import Chem, RDLogger
from rdkit.Chem import AllChem

RDLogger.DisableLog("rdApp.*")

CAPABILITY = "gnina-ligand-dock@2"
ENV_ID = "gx-cycpep-tools"
GNINA_EXPECTED_SHA256 = "5d33538324b40050a03aa262d51832837e0ea6cc100945abbd2d7b732589690e"
GNINA_EXPECTED_BYTES = 1426790536

GX_METHOD_SPEC = {
    "id": "org.gx.docking-gnina",
    "version": "1.1.0",
    "description": "Gnina v1.3.2 CNN-scored receptor-ligand and cyclic-peptide docking with RDKit ETKDGv3 macrocycle 3D conformer generation, autobox/hotspot pocket resolution, and CPU-pool execution (no exclusive GPU lease; preserves full Vina + CNN rescore parity).",
    "api_version": "1.0",
    "gx_compat": ">=3.0,<4.0",
    "dependencies": [],
    "labels": {
        "gx_capability_collections": "protein_design,macrocycle_design",
        "gx_capability_tags": "molecular_docking,ligand_docking,docking,gnina,cnn_scoring,vina,cyclic_peptide,pose_scoring",
        "gx_capability_tags_zh": "分子对接,Gnina,CNN打分,配体对接,配体结合构象",
    },
    "capability_id": "gnina-ligand-dock",
    "capability_version": "2",
    "env_id": "gx-cycpep-tools",
    "entry_script": "job-scripts/gnina_ligand_dock.py",
    "argv_template": [
        "{env.python}",
        "-I",
        "-B",
        "{entry_script}",
        "--receptor",
        "{in.receptor}",
        "--ligand",
        "{in.ligand}",
        "--autobox-ligand={in.autobox_ligand?}",
        "--target-spec={in.target_spec?}",
        "--gnina-dir",
        "{data.0}",
        "--use-explicit-box",
        "{param.use_explicit_box}",
        "--center-x",
        "{param.center_x}",
        "--center-y",
        "{param.center_y}",
        "--center-z",
        "{param.center_z}",
        "--size-x",
        "{param.size_x}",
        "--size-y",
        "{param.size_y}",
        "--size-z",
        "{param.size_z}",
        "--autobox-add",
        "{param.autobox_add}",
        "--exhaustiveness",
        "{param.exhaustiveness}",
        "--num-modes",
        "{param.num_modes}",
        "--cnn-scoring",
        "{param.cnn_scoring}",
        "--seed",
        "{param.seed}",
        "--cpu-threads",
        "{param.cpu_threads}",
        "--no-gpu",
        "{param.no_gpu}",
        "--max-ligands",
        "{param.max_ligands}",
        "--out",
        "{out.dir}",
    ],
    "parameter_defaults": {
        "use_explicit_box": "false",
        "center_x": 0.0,
        "center_y": 0.0,
        "center_z": 0.0,
        "size_x": 24.0,
        "size_y": 24.0,
        "size_z": 24.0,
        "autobox_add": 4.0,
        "exhaustiveness": 8,
        "num_modes": 9,
        "cnn_scoring": "rescore",
        "seed": 42,
        "cpu_threads": 6,
        "no_gpu": "true",
        "max_ligands": 0,
    },
    "resources": {
        "cpu_threads": 6,
        "wall_seconds": 1800,
        "memory_mib": 16384,
    },
    "weights": [],
    "required_data": [
        "{harness}/var/science-code/gnina-bin",
    ],
    "outputs": [
        {
            "name": "docking-results.json",
            "kind": "file:json_report",
            "required": True,
            "nature": "model_prediction",
            "source_roles": ["receptor", "ligand"],
            "metric_specs": {
                "ligands_docked": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/counts/ligands_docked",
                    "unit": "1",
                    "places": 0,
                    "scope": {"capability": "/capability"},
                },
                "total_poses": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/counts/total_poses",
                    "unit": "1",
                    "places": 0,
                    "scope": {"capability": "/capability"},
                },
            },
        },
        {
            "name": "docked-poses.sdf",
            "kind": "file:sdf_structure",
            "required": True,
            "nature": "model_prediction",
            "source_roles": ["receptor", "ligand"],
        },
        {
            "name": "upstream-run.log",
            "kind": "file:upstream_log",
            "required": True,
            "nature": "observed",
            "source_roles": ["receptor"],
        },
    ],
    "method_card": {
        "family": "molecular_docking_cnn",
        "objective": "Dock small-molecule or cyclic-peptide ligands into a protein receptor binding site with gnina v1.3.2 and report Vina minimized affinity, CNN pose score, and CNN affinity pKd.",
        "mechanism": "Converts mmCIF receptors cleanly to PDB via Gemmi, prepares 3D ligand conformers via RDKit ETKDGv3 (macrocycle torsions enabled) when given bio.macrocycle_candidates/1 SMILES, resolves pocket coordinates from autobox_ligand, explicit box, or target_spec hotspot centroid, and runs gnina v1.3.2 on the CPU pool (--no_gpu, cpu_threads=6 default, zero exclusive GPU lease) preserving full Vina + CrossDocked/Redocked CNN rescore parity.",
        "estimator": "Per-pose Vina minimizedAffinity (kcal/mol, lower is better), CNNscore ([0,1], higher is better), CNNaffinity (pKd, higher is better), and CNN_VS (CNNscore * CNNaffinity). Computational docking scores only.",
        "training_data_lineage": "Official gnina v1.3.2 prebuilt binary (SHA-256 verified at runtime) with bundled CrossDocked/Redocked default CNN ensemble.",
        "applicable_domain": {
            "receptor": {
                "accepts": "Protein receptor in PDB or mmCIF format.",
                "randomness": {"mode": "seeded", "seed_parameter": "seed"},
            },
            "ligand": {
                "accepts": "3D SDF/MOL2/PDB/mmCIF ligand file or bio.macrocycle_candidates/1 JSON containing canonical_smiles.",
            },
        },
    },
    "applicable_domain": {
        "gx.science_handoff/1": {
            "port_purposes": {
                "receptor": "general_downstream",
                "ligand": "general_downstream",
                "autobox_ligand": "audit_readonly",
                "target_spec": "audit_readonly",
                "default": "general_downstream",
            },
        },
    },
    "contract": {
        "runtime_dependencies": {
            "requirements": {
                "rdkit": ">=2024.3.2",
                "gemmi": ">=0.7.0",
                "torch": "==2.5.1+cu124",
            },
        },
        "input_slots": {
            "receptor": {"object_type": "bio.structure/1"},
            "autobox_ligand": {"object_type": "bio.structure/1"},
            "target_spec": {"object_type": "bio.target_spec/1"},
        },
        "output_slots": {},
        "parameter_specs": {
            "use_explicit_box": {
                "type": "str",
                "choices": ["false", "true"],
                "description": "Use explicit center_x/center_y/center_z + size_x/size_y/size_z instead of autobox_ligand or hotspot centroid.",
            },
            "center_x": {"type": "float", "description": "Explicit docking box center X (Angstrom)."},
            "center_y": {"type": "float", "description": "Explicit docking box center Y (Angstrom)."},
            "center_z": {"type": "float", "description": "Explicit docking box center Z (Angstrom)."},
            "size_x": {"type": "float", "min": 4.0, "description": "Docking box X length (Angstrom, >= 4.0)."},
            "size_y": {"type": "float", "min": 4.0, "description": "Docking box Y length (Angstrom, >= 4.0)."},
            "size_z": {"type": "float", "min": 4.0, "description": "Docking box Z length (Angstrom, >= 4.0)."},
            "autobox_add": {"type": "float", "min": 0.0, "description": "Buffer added around autobox_ligand (Angstrom, >= 0.0)."},
            "exhaustiveness": {"type": "int", "min": 1, "description": "Gnina Monte Carlo search exhaustiveness (>= 1)."},
            "num_modes": {"type": "int", "min": 1, "description": "Maximum docked poses retained per ligand (>= 1)."},
            "cnn_scoring": {
                "type": "str",
                "choices": ["rescore", "refinement", "all", "none"],
                "description": "Gnina CNN scoring mode.",
            },
            "seed": {"type": "int", "min": 0, "description": "Non-negative deterministic random seed."},
            "cpu_threads": {"type": "int", "min": 1, "description": "CPU threads passed to gnina --cpu (>= 1, bounded by allocated CPU affinity)."},
            "no_gpu": {
                "type": "str",
                "choices": ["true", "false"],
                "description": "CPU-only docking ('true', default; gnina-ligand-dock@2 does not request an exclusive GPU lease). Explicitly pin gnina-ligand-dock@1 for GPU-leased execution.",
            },
            "max_ligands": {
                "type": "int",
                "min": 0,
                "description": "Optional limit on ligands docked from a multi-candidate input (0 = dock all candidates).",
            },
        },
        "summary_projection": {
            "match_schema_prefix": "gx.gnina_docking_results/",
            "copy_keys": [
                "schema",
                "capability",
                "gnina_version",
                "device_used",
                "box_source",
                "counts",
                "best_ligand_id",
                "best_minimized_affinity_kcal_mol",
                "best_cnn_pose_score",
                "best_cnn_affinity_pkd",
                "best_cnn_vs",
                "computational_score_disclaimer",
                "elapsed_seconds",
            ],
            "static_fields": {
                "summary_projected": True,
            },
        },
    },
    "licence": "GX release source driving gnina v1.3.2 (Apache-2.0 / GPL-2.0), RDKit (BSD-3-Clause), and Gemmi (MPL-2.0).",
    "licence_basis": "gnina v1.3.2 official prebuilt release binary verified by SHA-256.",
    "limitations": "Rigid-receptor docking with empirical Vina + CNN scoring on CPU pool (no exclusive GPU lease; pin gnina-ligand-dock@1 if an exclusive GPU lease is needed). Rigid-receptor docking is less accurate for large flexible macrocycles (>15 rotatable bonds) than co-folding engines (Boltz-2, AF3, Protenix); docking scores (minimizedAffinity kcal/mol, CNNscore, CNNaffinity pKd) are computational pose/ranking estimates, never experimental Kd/Ki/IC50.",
}


class Refused(Exception):
    pass


def _parse_bool(raw: str, name: str) -> bool:
    low = str(raw or "").strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise Refused(f"parameter '{name}' must be 'true' or 'false', got {raw!r}")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_gnina_env() -> dict[str, str]:
    env = dict(os.environ)
    nv_dirs: list[str] = []
    for base in (Path(sys.prefix), Path(sys.executable).resolve().parent.parent):
        for lib_dir in sorted(base.glob("lib/python*/site-packages/nvidia/*/lib")):
            if lib_dir.is_dir():
                s = str(lib_dir.resolve())
                if s not in nv_dirs:
                    nv_dirs.append(s)
    existing = env.get("LD_LIBRARY_PATH", "")
    if nv_dirs:
        env["LD_LIBRARY_PATH"] = ":".join(nv_dirs + ([existing] if existing else []))
    return env


def _effective_cpu_threads(requested: int) -> int:
    threads = max(1, int(requested))
    if hasattr(os, "sched_getaffinity"):
        try:
            aff_n = len(os.sched_getaffinity(0))
            if aff_n > 0:
                threads = min(threads, aff_n)
        except OSError:
            pass
    return threads


def _prepare_receptor_pdb(receptor_path: Path, work_dir: Path) -> tuple[Path, gemmi.Structure]:
    st = gemmi.read_structure(str(receptor_path))
    st.remove_waters()
    pdb_out = work_dir / "receptor_clean.pdb"
    st.write_pdb(str(pdb_out))
    return pdb_out, st


def _hotspot_centroid(st: gemmi.Structure, spec: Mapping[str, Any]) -> tuple[float, float, float] | None:
    raw_sites = spec.get("hotspot_residues") or spec.get("hotspots") or []
    wanted: set[tuple[str, int]] = set()
    wanted_any_chain: set[int] = set()
    if isinstance(raw_sites, str):
        raw_sites = [t.strip() for t in raw_sites.split(",") if t.strip()]
    for item in raw_sites:
        if isinstance(item, str):
            tok = item.strip()
            m_ch = re.match(r"^([A-Za-z]+):?(\d+)", tok)
            m_num = re.match(r"^(\d+)$", tok)
            if m_ch:
                wanted.add((m_ch.group(1), int(m_ch.group(2))))
            elif m_num:
                wanted_any_chain.add(int(m_num.group(1)))
        elif isinstance(item, Mapping):
            res = item.get("resseq") if item.get("resseq") is not None else item.get("residue")
            if res is not None:
                ch = str(item.get("chain") or "").strip()
                if ch:
                    wanted.add((ch, int(res)))
                else:
                    wanted_any_chain.add(int(res))

    coords: list[tuple[float, float, float]] = []
    if st and len(st) > 0:
        model = st[0]
        for ch in model:
            for res in ch:
                num = int(res.seqid.num)
                if (ch.name, num) in wanted or num in wanted_any_chain:
                    for atom in res:
                        if atom.element != gemmi.Element("H"):
                            coords.append((atom.pos.x, atom.pos.y, atom.pos.z))
    if not coords:
        return None
    n = float(len(coords))
    return (
        round(sum(c[0] for c in coords) / n, 3),
        round(sum(c[1] for c in coords) / n, 3),
        round(sum(c[2] for c in coords) / n, 3),
    )


def _receptor_centroid(st: gemmi.Structure) -> tuple[float, float, float]:
    coords: list[tuple[float, float, float]] = []
    if st and len(st) > 0:
        for ch in st[0]:
            for res in ch:
                for atom in res:
                    if atom.element != gemmi.Element("H"):
                        coords.append((atom.pos.x, atom.pos.y, atom.pos.z))
    if not coords:
        raise Refused("Receptor structure contains zero heavy atoms")
    n = float(len(coords))
    return (
        round(sum(c[0] for c in coords) / n, 3),
        round(sum(c[1] for c in coords) / n, 3),
        round(sum(c[2] for c in coords) / n, 3),
    )


def _smiles_to_3d_sdf(smiles: str, name: str, dst_sdf: Path, seed: int) -> None:
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        raise Refused(f"RDKit failed to parse SMILES for ligand {name!r}")
    mol_h = Chem.AddHs(mol)
    params = AllChem.ETKDGv3()
    params.randomSeed = int(seed)
    params.useSmallRingTorsions = True
    params.useMacrocycleTorsions = True
    params.maxIterations = 500
    rc = AllChem.EmbedMolecule(mol_h, params)
    if rc != 0:
        params.useRandomCoords = True
        rc = AllChem.EmbedMolecule(mol_h, params)
    if rc != 0:
        raise Refused(f"RDKit 3D conformer embedding failed for ligand {name!r}")
    try:
        if AllChem.MMFFHasAllMoleculeParams(mol_h):
            AllChem.MMFFOptimizeMolecule(mol_h, maxIters=200)
        else:
            AllChem.UFFOptimizeMolecule(mol_h, maxIters=200)
    except Exception:
        pass
    mol_h.SetProp("_Name", name)
    w = Chem.SDWriter(str(dst_sdf))
    w.write(mol_h)
    w.close()


def _prepare_ligands(
    ligand_path: Path,
    work_dir: Path,
    *,
    seed: int,
    max_ligands: int,
) -> list[tuple[str, Path, str | None]]:
    """Return list of `(ligand_id, ligand_3d_file, source_smiles_or_none)`."""
    suf = ligand_path.suffix.lower()
    if suf == ".json":
        doc = json.loads(ligand_path.read_text(encoding="utf-8"))
        items = doc.get("candidates") if isinstance(doc, dict) else doc
        if not isinstance(items, list) or not items:
            raise Refused("JSON ligand input must contain a non-empty 'candidates' list")
        if max_ligands > 0:
            items = items[:max_ligands]
        out: list[tuple[str, Path, str | None]] = []
        for idx, item in enumerate(items):
            if not isinstance(item, Mapping):
                continue
            cid = str(item.get("candidate_id") or item.get("id") or f"lig_{idx + 1:04d}")
            smi = str(item.get("canonical_smiles") or item.get("smiles") or "").strip()
            if not smi:
                continue
            sdf_p = work_dir / f"lig_{idx:04d}.sdf"
            _smiles_to_3d_sdf(smi, cid, sdf_p, seed + idx)
            out.append((cid, sdf_p, smi))
        if not out:
            raise Refused("No valid SMILES found in JSON ligand input")
        return out

    if suf in (".cif", ".mmcif"):
        st = gemmi.read_structure(str(ligand_path))
        pdb_p = work_dir / "ligand_input.pdb"
        st.write_pdb(str(pdb_p))
        return [(ligand_path.stem, pdb_p, None)]

    if suf in (".sdf", ".mol2", ".pdb", ".pdbqt"):
        return [(ligand_path.stem, ligand_path, None)]

    # Fallback: try reading as single SMILES text file
    txt = ligand_path.read_text(encoding="utf-8").strip().splitlines()
    first = next((ln.strip().split()[0] for ln in txt if ln.strip() and not ln.strip().startswith("#")), "")
    if first and Chem.MolFromSmiles(first) is not None:
        sdf_p = work_dir / "lig_0000.sdf"
        _smiles_to_3d_sdf(first, ligand_path.stem, sdf_p, seed)
        return [(ligand_path.stem, sdf_p, first)]

    raise Refused(f"Unsupported ligand format: {ligand_path.name}")


def _float_prop(mol: Chem.Mol, key: str) -> float | None:
    if not mol.HasProp(key):
        return None
    try:
        return round(float(mol.GetProp(key)), 5)
    except ValueError:
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--receptor", required=True, type=Path)
    ap.add_argument("--ligand", required=True, type=Path)
    ap.add_argument("--autobox-ligand", default="")
    ap.add_argument("--target-spec", default="")
    ap.add_argument("--gnina-dir", required=True, type=Path)
    ap.add_argument("--use-explicit-box", default="false")
    ap.add_argument("--center-x", type=float, default=0.0)
    ap.add_argument("--center-y", type=float, default=0.0)
    ap.add_argument("--center-z", type=float, default=0.0)
    ap.add_argument("--size-x", type=float, default=24.0)
    ap.add_argument("--size-y", type=float, default=24.0)
    ap.add_argument("--size-z", type=float, default=24.0)
    ap.add_argument("--autobox-add", type=float, default=4.0)
    ap.add_argument("--exhaustiveness", type=int, default=8)
    ap.add_argument("--num-modes", type=int, default=9)
    ap.add_argument("--cnn-scoring", default="rescore", choices=("rescore", "refinement", "all", "none"))
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--cpu-threads", type=int, default=6)
    ap.add_argument("--no-gpu", default="true")
    ap.add_argument("--max-ligands", type=int, default=0)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    t0 = time.monotonic()
    use_explicit_box = _parse_bool(args.use_explicit_box, "use_explicit_box")
    no_gpu = _parse_bool(args.no_gpu, "no_gpu")
    effective_cpu = _effective_cpu_threads(args.cpu_threads)
    if not args.receptor.is_file():
        raise Refused(f"Receptor file not found: {args.receptor}")
    if not args.ligand.is_file():
        raise Refused(f"Ligand file not found: {args.ligand}")

    gnina_bin = (args.gnina_dir.resolve() / "gnina")
    if not gnina_bin.is_file() or gnina_bin.stat().st_size != GNINA_EXPECTED_BYTES:
        raise Refused(f"gnina binary missing or wrong size at {gnina_bin}")
    gnina_sha = _sha256_file(gnina_bin)
    if gnina_sha != GNINA_EXPECTED_SHA256:
        raise Refused(f"gnina SHA-256 mismatch ({gnina_sha} != {GNINA_EXPECTED_SHA256})")

    gnina_env = _resolve_gnina_env()
    ver_proc = subprocess.run(
        [str(gnina_bin), "--version"],
        env=gnina_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if ver_proc.returncode != 0:
        raise Refused(f"gnina --version failed (rc={ver_proc.returncode}): {ver_proc.stderr.strip()}")
    gnina_version = (ver_proc.stdout.strip() or ver_proc.stderr.strip()).splitlines()[0]

    use_cuda = False
    if not no_gpu:
        cvd = str(gnina_env.get("CUDA_VISIBLE_DEVICES", "")).strip().lower()
        if cvd not in ("", "none", "-1"):
            import torch  # noqa: PLC0415

            use_cuda = bool(torch.cuda.is_available())
    device_used = f"cuda:0 (CUDA_VISIBLE_DEVICES={gnina_env.get('CUDA_VISIBLE_DEVICES')})" if use_cuda else "cpu"

    out_dir = args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    log_chunks: list[str] = [
        f"gnina_version: {gnina_version}",
        f"device_used: {device_used}",
        f"cpu_threads_requested: {args.cpu_threads}",
        f"cpu_threads_used: {effective_cpu}",
    ]

    autobox_path = Path(args.autobox_ligand) if args.autobox_ligand.strip() else None
    target_spec_path = Path(args.target_spec) if args.target_spec.strip() else None
    spec_doc: dict[str, Any] | None = None
    if target_spec_path is not None:
        if not target_spec_path.is_file():
            raise Refused(f"target_spec not found: {target_spec_path}")
        spec_doc = json.loads(target_spec_path.read_text(encoding="utf-8"))

    results: list[dict[str, Any]] = []
    all_docked_mols: list[Chem.Mol] = []
    box_source = ""
    box_center: list[float] | None = None
    box_size: list[float] | None = None

    with tempfile.TemporaryDirectory(prefix="gx-gnina-") as tmp:
        work = Path(tmp)
        rec_pdb, rec_st = _prepare_receptor_pdb(args.receptor, work)
        ligands = _prepare_ligands(args.ligand, work, seed=args.seed, max_ligands=args.max_ligands)

        autobox_file: Path | None = None
        if use_explicit_box:
            box_source = "explicit_coordinates"
            box_center = [float(args.center_x), float(args.center_y), float(args.center_z)]
            box_size = [float(args.size_x), float(args.size_y), float(args.size_z)]
        elif autobox_path is not None:
            if not autobox_path.is_file():
                raise Refused(f"autobox_ligand not found: {autobox_path}")
            if autobox_path.suffix.lower() in (".cif", ".mmcif"):
                ab_st = gemmi.read_structure(str(autobox_path))
                autobox_file = work / "autobox.pdb"
                ab_st.write_pdb(str(autobox_file))
            else:
                autobox_file = autobox_path
            box_source = "autobox_ligand"
        else:
            hc = _hotspot_centroid(rec_st, spec_doc) if spec_doc is not None else None
            if hc is not None:
                box_source = "target_spec_hotspot_centroid"
                box_center = list(hc)
            else:
                box_source = "receptor_heavy_atom_centroid"
                box_center = list(_receptor_centroid(rec_st))
            box_size = [float(args.size_x), float(args.size_y), float(args.size_z)]

        for idx, (lig_id, lig_file, src_smiles) in enumerate(ligands):
            out_sdf = work / f"docked_{idx:04d}.sdf"
            cmd = [
                str(gnina_bin),
                "-r", str(rec_pdb),
                "-l", str(lig_file),
                "-o", str(out_sdf),
                "--exhaustiveness", str(args.exhaustiveness),
                "--num_modes", str(args.num_modes),
                "--cnn_scoring", str(args.cnn_scoring),
                "--seed", str(args.seed),
                "--cpu", str(effective_cpu),
            ]
            if autobox_file is not None:
                cmd += ["--autobox_ligand", str(autobox_file), "--autobox_add", str(args.autobox_add)]
            else:
                assert box_center is not None and box_size is not None
                cmd += [
                    "--center_x", str(box_center[0]),
                    "--center_y", str(box_center[1]),
                    "--center_z", str(box_center[2]),
                    "--size_x", str(box_size[0]),
                    "--size_y", str(box_size[1]),
                    "--size_z", str(box_size[2]),
                ]
            if use_cuda:
                cmd += ["--device", "0"]
            else:
                cmd += ["--no_gpu"]

            proc = subprocess.run(cmd, env=gnina_env, capture_output=True, text=True, check=False)
            log_chunks.append(
                f"\n=== Ligand {lig_id} ===\ncmd: {' '.join(cmd)}\nrc: {proc.returncode}\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
            if proc.returncode != 0:
                raise Refused(
                    f"gnina failed for ligand {lig_id!r} (rc={proc.returncode}): "
                    f"{(proc.stderr.strip() or proc.stdout.strip())[-1000:]}"
                )

            poses: list[dict[str, Any]] = []
            if out_sdf.is_file():
                suppl = Chem.SDMolSupplier(str(out_sdf), removeHs=False)
                for p_idx, mol in enumerate(suppl):
                    if mol is None:
                        continue
                    mol.SetProp("_Name", f"{lig_id}_pose{p_idx + 1}")
                    mol.SetProp("gx_ligand_id", lig_id)
                    mol.SetProp("gx_pose_rank", str(p_idx + 1))
                    all_docked_mols.append(mol)
                    aff = _float_prop(mol, "minimizedAffinity")
                    cnn_score = _float_prop(mol, "CNNscore")
                    cnn_aff = _float_prop(mol, "CNNaffinity")
                    cnn_vs = _float_prop(mol, "CNN_VS")
                    if cnn_vs is None and cnn_score is not None and cnn_aff is not None:
                        cnn_vs = round(cnn_score * cnn_aff, 5)
                    poses.append({
                        "pose_rank": p_idx + 1,
                        "minimized_affinity_kcal_mol": aff,
                        "cnn_pose_score": cnn_score,
                        "cnn_affinity_pkd": cnn_aff,
                        "cnn_vs": cnn_vs,
                    })

            best_pose = poses[0] if poses else {}
            results.append({
                "ligand_id": lig_id,
                "canonical_smiles": src_smiles,
                "pose_count": len(poses),
                "top_minimized_affinity_kcal_mol": best_pose.get("minimized_affinity_kcal_mol"),
                "top_cnn_pose_score": best_pose.get("cnn_pose_score"),
                "top_cnn_affinity_pkd": best_pose.get("cnn_affinity_pkd"),
                "top_cnn_vs": best_pose.get("cnn_vs"),
                "poses": poses,
            })

    (out_dir / "upstream-run.log").write_text("\n".join(log_chunks) + "\n", encoding="utf-8")
    combined_sdf = out_dir / "docked-poses.sdf"
    writer = Chem.SDWriter(str(combined_sdf))
    for mol in all_docked_mols:
        writer.write(mol)
    writer.close()

    # Rank across docked ligands by top_cnn_vs (falling back to lowest Vina affinity)
    def _rank_key(r: dict[str, Any]) -> tuple[int, float]:
        if r.get("top_cnn_vs") is not None:
            return (0, -float(r["top_cnn_vs"]))
        if r.get("top_minimized_affinity_kcal_mol") is not None:
            return (1, float(r["top_minimized_affinity_kcal_mol"]))
        return (2, 0.0)

    ranked = sorted(results, key=_rank_key)
    best = ranked[0] if ranked else {}
    elapsed = round(time.monotonic() - t0, 3)
    counts = {
        "ligands_docked": len(results),
        "total_poses": len(all_docked_mols),
    }
    disclaimer = (
        "Computational rigid-receptor docking scores (Vina minimizedAffinity kcal/mol, CNN pose score, "
        "CNN affinity pKd). Does not establish experimental binding affinity (Kd/Ki/IC50) or conformational stability."
    )
    summary_doc = {
        "schema": "gx.gnina_docking_results/1",
        "capability": CAPABILITY,
        "env_id": ENV_ID,
        "created_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "gnina_version": gnina_version,
        "gnina_sha256": gnina_sha,
        "device_used": device_used,
        "cpu_threads_requested": args.cpu_threads,
        "cpu_threads_used": effective_cpu,
        "cnn_scoring": args.cnn_scoring,
        "exhaustiveness": args.exhaustiveness,
        "num_modes": args.num_modes,
        "seed": args.seed,
        "box_source": box_source,
        "box_center": box_center,
        "box_size": box_size,
        "counts": counts,
        "best_ligand_id": best.get("ligand_id"),
        "best_minimized_affinity_kcal_mol": best.get("top_minimized_affinity_kcal_mol"),
        "best_cnn_pose_score": best.get("top_cnn_pose_score"),
        "best_cnn_affinity_pkd": best.get("top_cnn_affinity_pkd"),
        "best_cnn_vs": best.get("top_cnn_vs"),
        "computational_score_disclaimer": disclaimer,
        "ligands": ranked,
        "elapsed_seconds": elapsed,
    }
    (out_dir / "docking-results.json").write_text(json.dumps(summary_doc, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "capability": CAPABILITY,
        "gnina_version": gnina_version,
        "device_used": device_used,
        "cpu_threads_used": effective_cpu,
        "box_source": box_source,
        "counts": counts,
        "best_ligand_id": best.get("ligand_id"),
        "best_minimized_affinity_kcal_mol": best.get("top_minimized_affinity_kcal_mol"),
        "best_cnn_pose_score": best.get("top_cnn_pose_score"),
        "best_cnn_affinity_pkd": best.get("top_cnn_affinity_pkd"),
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
