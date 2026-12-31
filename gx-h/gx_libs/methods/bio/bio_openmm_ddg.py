"""Transparent all-atom OpenMM AMBER14 + native C++ GBSA-OBC2 thermodynamic-cycle ddG engine.

Readable, forkable single-file scientific primitive (zero black-box wrappers):
  - Pre-relaxes crystal hydrogens/clashes ONCE on the WT complex with heavy-atom harmonic tethers,
    then builds WT + mutant sidechains from those identical clean coordinates.
  - Stage 1: Fast O(N) AMBER14 + Onsager Reaction-Field (dielectric 78.5) local minimization
    (distant atoms beyond `repack_radius` A frozen via `mass=0`; local backbone gently tethered).
  - Stage 2: Exact single-point AMBER14 + native C++ GBSA-OBC2 (`NoCutoff`) physical energy on
    the minimized coordinates, computing exact binding free energies and ddG:
      dG_bind(state) = E(complex) - E(partner_A) - E(partner_B)
      ddG_bind_kcal  = dG_bind(mutant) - dG_bind(matched_wt)
  - Runnable via `gx_run('bio-openmm-ddg@1', ...)` OR directly from native shell / Python import.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
import csv
import io
import json
import math
import multiprocessing
import os
from pathlib import Path
import random
import re
import time
from typing import Any

from _batch_utils import derive_item_seed, parse_batch_manifest, write_batch_outputs

GX_METHOD_SPEC = {
    "id": "bio-openmm-ddg@1",
    "tier": "general",
    "description": "OpenMM AMBER14 + native C++ GBSA-OBC2 parallel thermodynamic-cycle PPI binding ddG_bind (kcal/mol).",
    "inputs": [
        {"role": "structure", "required": True},
        {"role": "variants", "required": False},
        {"role": "batch", "required": False},
    ],
    "outputs": [
        {"name": "openmm_ddg.csv", "object_type": "table"},
        {"name": "summary.json", "object_type": "bio.openmm_ddg_summary/1"},
    ],
    "parameter_defaults": {
        "partner_chains": "A_B",
        "variant_list": "",
        "repack_radius": 8.0,
        "restraint_k": 5.0,
        "cutoff_nm": 1.2,
        "max_iter": 120,
        "workers": 8,
        "ph": 7.0,
        "device": "cpu",
        "seed": 42,
    },
    "resources": {"cpu_threads": 8, "memory_mib": 16384, "wall_seconds": 600},
    "gpu_resources": {
        "gpu": {"count": 1, "memory_mib": 4096, "scope": "physics_openmm"},
        "cpu_threads": 4,
        "memory_mib": 16384,
        "wall_seconds": 600,
    },
    "method_card": {
        "family": "physics_energy",
        "mechanism": "openmm_amber14_obc2_thermodynamic_cycle_ddg",
        "applicable_domain": {
            "inputs": ["pdb", "mmcif", "ppi", "interface", "binding", "ddg", "openmm", "amber", "obc2", "epistasis", "batch"],
        },
        "batch": {
            "input_role": "batch",
            "schema": "gx.batch/1",
            "warm_state": "warm_verified",
            "protocols": {"openmm_obc2_cycle": "warm_verified"},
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


def parse_variants(vpath: Path | None, inline: str, batch_path: Path | None = None) -> list[tuple[str, list[dict[str, Any]]]]:
    raw: list[tuple[str, str]] = []
    if batch_path and batch_path.is_file():
        for it in parse_batch_manifest(batch_path):
            iid = str(it["item_id"])
            mraw = it.get("mutations") if it.get("mutations") is not None else (it.get("variant") or it.get("variant_id") or iid)
            mstr = "+".join(str(x).strip() for x in mraw) if isinstance(mraw, list) else str(mraw).strip()
            raw.append((iid, mstr))
    elif vpath and vpath.is_file():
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
                    raw.append((vid or str(ms), "+".join(ms) if isinstance(ms, list) else str(ms)))
        else:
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
                    s = ln.strip()
                    if s and not s.startswith("#"):
                        raw.append((s, s))
    if inline.strip():
        for tok in re.split(r"[\s,;]+", inline.strip()):
            if tok:
                raw.append((tok, tok))

    parsed: list[tuple[str, list[dict[str, Any]]]] = []
    for vid, mstr in raw:
        pts: list[dict[str, Any]] = []
        for part in re.split(r"[+;,\s]+", mstr.strip()):
            if not part or part.upper() == "WT":
                continue
            m = _MUT_RE.match(part)
            if not m:
                raise ValueError(f"Unsupported mutation token {part!r} in variant {vid!r}")
            pts.append({
                "chain": m.group("ch") or "",
                "wt": m.group("wt"),
                "pos": int(m.group("pos")),
                "ins": m.group("ins") or "",
                "mut": m.group("mut"),
            })
        parsed.append((vid, pts))
    return parsed


def _filter_structure_to_pdb_text(src_path: Path, keep_chains: set[str]) -> str:
    from openmm.app import PDBFile, PDBxFile

    if src_path.suffix.lower() in (".cif", ".mmcif"):
        st = PDBxFile(str(src_path))
        buf = io.StringIO()
        PDBFile.writeFile(st.topology, st.positions, buf, keepIds=True)
        lines = buf.getvalue().splitlines()
    else:
        lines = src_path.read_text(encoding="utf-8", errors="replace").splitlines()
    kept = [
        ln for ln in lines
        if (not ln.startswith(("ATOM  ", "HETATM")))
        or (ln[21:22].strip() in keep_chains and ln[17:20].strip() not in ("HOH", "WAT"))
    ]
    return "\n".join(kept) + "\n"


def _build_fixed_pdb(base_pdb_text: str, pts: list[dict[str, Any]], *, ph: float) -> tuple[Any, Any]:
    from pdbfixer import PDBFixer

    fixer = PDBFixer(pdbfile=io.StringIO(base_pdb_text))
    fixer.removeHeterogens(keepWater=False)
    by_chain: dict[str, list[str]] = {}
    for pt in pts:
        ch = pt["chain"]
        if not ch:
            chains = [c.id for c in fixer.topology.chains()]
            if len(chains) == 1:
                ch = chains[0]
            else:
                raise ValueError(f"Mutation {pt} requires explicit chain prefix for multi-chain structure ({chains})")
        tok = f"{_AA1_TO_3[pt['wt']]}-{pt['pos']}{pt['ins']}-{_AA1_TO_3[pt['mut']]}"
        by_chain.setdefault(ch, []).append(tok)
    for ch, muts in by_chain.items():
        fixer.applyMutations(muts, ch)
    fixer.findMissingResidues()
    fixer.missingResidues = {}
    fixer.findNonstandardResidues()
    fixer.replaceNonstandardResidues()
    fixer.findMissingAtoms()
    fixer.addMissingAtoms()
    fixer.addMissingHydrogens(ph)
    return fixer.topology, fixer.positions


def _subset_topology_positions(topology: Any, positions: Any, keep_chains: set[str]) -> tuple[Any, Any]:
    from openmm.app import Modeller

    mod = Modeller(topology, positions)
    to_del = [ch for ch in mod.topology.chains() if ch.id not in keep_chains]
    if to_del:
        mod.delete(to_del)
    return mod.topology, mod.positions


def _minimize_energy_kcal(
    topology: Any, positions: Any, forcefield: Any, platform: Any, plat_props: dict[str, str], *,
    mobile_sites: set[tuple[str, str]], repack_radius_a: float, restraint_k_kcal: float,
    cutoff_nm: float, max_iter: int,
) -> float:
    import numpy as np
    import openmm as mm
    from openmm import app, unit
    from openmm.app.internal.customgbforces import GBSAOBC2Force

    # Stage 1: Fast O(N) local relaxation with AMBER14 + Onsager Reaction-Field implicit dielectric (78.5)
    eff_cut = float(cutoff_nm) if (cutoff_nm and cutoff_nm > 0) else 1.0
    sys_min = forcefield.createSystem(
        topology,
        nonbondedMethod=app.CutoffNonPeriodic,
        nonbondedCutoff=eff_cut * unit.nanometer,
        constraints=app.HBonds,
        removeCMMotion=False,
    )
    nb_min = next(f for f in sys_min.getForces() if isinstance(f, mm.NonbondedForce))
    nb_min.setReactionFieldDielectric(78.5)

    pos_nm = np.array([[p.x, p.y, p.z] for p in positions.value_in_unit(unit.nanometer)], dtype=float)
    radius_nm = float(repack_radius_a) / 10.0

    target_idx = [
        atom.index
        for atom in topology.atoms()
        if (atom.residue.chain.id, f"{atom.residue.id}{(atom.residue.insertionCode or '').strip()}") in mobile_sites
    ]
    mobile_res: set[int] = set()
    if target_idx:
        t_coords = pos_nm[target_idx]
        for res in topology.residues():
            r_atoms = [a.index for a in res.atoms() if a.element is not None and a.element.symbol != "H"]
            if not r_atoms:
                continue
            rc = pos_nm[r_atoms]
            if float(np.sqrt(np.min(np.sum((rc[:, None, :] - t_coords[None, :, :]) ** 2, axis=2)))) <= radius_nm:
                mobile_res.add(res.index)

    if restraint_k_kcal > 0.0:
        rest = mm.CustomExternalForce("0.5*k*((x-x0)^2+(y-y0)^2+(z-z0)^2)")
        rest.addPerParticleParameter("k")
        rest.addPerParticleParameter("x0")
        rest.addPerParticleParameter("y0")
        rest.addPerParticleParameter("z0")
        k_bb_inner = 0.25 * float(restraint_k_kcal) * 418.4  # kcal/(mol*A^2) -> kJ/(mol*nm^2)
        for atom in topology.atoms():
            in_sphere = atom.residue.index in mobile_res
            if not in_sphere:
                sys_min.setParticleMass(atom.index, 0.0)
                continue
            if atom.element is not None and atom.element.symbol != "H" and atom.name in ("N", "CA", "C", "O"):
                p = pos_nm[atom.index]
                rest.addParticle(atom.index, [k_bb_inner, float(p[0]), float(p[1]), float(p[2])])
        sys_min.addForce(rest)
    elif mobile_res:
        for atom in topology.atoms():
            if atom.residue.index not in mobile_res:
                sys_min.setParticleMass(atom.index, 0.0)

    integ1 = mm.VerletIntegrator(0.001 * unit.picosecond)
    ctx1 = mm.Context(sys_min, integ1, platform, plat_props) if plat_props else mm.Context(sys_min, integ1, platform)
    try:
        ctx1.setPositions(positions)
        mm.LocalEnergyMinimizer.minimize(ctx1, tolerance=10.0 * unit.kilojoule_per_mole / unit.nanometer, maxIterations=int(max_iter))
        min_pos = ctx1.getState(getPositions=True).getPositions()
    finally:
        del ctx1, integ1

    # Stage 2: Exact single-point AMBER14 + native C++ GBSA-OBC2 (NoCutoff) physical energy evaluation!
    sys_gb = forcefield.createSystem(
        topology,
        nonbondedMethod=app.NoCutoff,
        constraints=app.HBonds,
        removeCMMotion=False,
    )
    nb_gb = next(f for f in sys_gb.getForces() if isinstance(f, mm.NonbondedForce))
    gb = mm.GBSAOBCForce()
    gb.setSolventDielectric(78.5)
    gb.setSoluteDielectric(1.0)
    gb.setNonbondedMethod(mm.GBSAOBCForce.NoCutoff)
    for i, (radius, scale) in enumerate(GBSAOBC2Force.getStandardParameters(topology)):
        gb.addParticle(nb_gb.getParticleParameters(i)[0], radius, scale)
    sys_gb.addForce(gb)
    integ2 = mm.VerletIntegrator(0.001 * unit.picosecond)
    ctx2 = mm.Context(sys_gb, integ2, platform, plat_props) if plat_props else mm.Context(sys_gb, integ2, platform)
    try:
        ctx2.setPositions(min_pos)
        e_kcal = ctx2.getState(getEnergy=True).getPotentialEnergy().value_in_unit(unit.kilocalorie_per_mole)
        return float(e_kcal)
    finally:
        del ctx2, integ2


def _single_point_obc2_kcal(topology: Any, positions: Any, forcefield: Any, platform: Any, plat_props: dict[str, str]) -> float:
    import openmm as mm
    from openmm import app, unit
    from openmm.app.internal.customgbforces import GBSAOBC2Force

    sys_gb = forcefield.createSystem(
        topology,
        nonbondedMethod=app.NoCutoff,
        constraints=app.HBonds,
        removeCMMotion=False,
    )
    nb_gb = next(f for f in sys_gb.getForces() if isinstance(f, mm.NonbondedForce))
    gb = mm.GBSAOBCForce()
    gb.setSolventDielectric(78.5)
    gb.setSoluteDielectric(1.0)
    gb.setNonbondedMethod(mm.GBSAOBCForce.NoCutoff)
    for i, (radius, scale) in enumerate(GBSAOBC2Force.getStandardParameters(topology)):
        gb.addParticle(nb_gb.getParticleParameters(i)[0], radius, scale)
    sys_gb.addForce(gb)
    integ = mm.VerletIntegrator(0.001 * unit.picosecond)
    ctx = mm.Context(sys_gb, integ, platform, plat_props) if plat_props else mm.Context(sys_gb, integ, platform)
    try:
        ctx.setPositions(positions)
        return float(ctx.getState(getEnergy=True).getPotentialEnergy().value_in_unit(unit.kilocalorie_per_mole))
    finally:
        del ctx, integ


def _eval_state_dg_bind(
    topology: Any, positions: Any, forcefield: Any, platform: Any, plat_props: dict[str, str], *,
    chains_a: set[str], chains_b: set[str], mobile_sites: set[tuple[str, str]],
    repack_radius_a: float, restraint_k_kcal: float, cutoff_nm: float, max_iter: int,
    eval_a: bool = True, eval_b: bool = True,
    fixed_e_a: float | None = None, fixed_e_b: float | None = None,
) -> dict[str, float]:
    e_ab = _minimize_energy_kcal(
        topology, positions, forcefield, platform, plat_props,
        mobile_sites=mobile_sites, repack_radius_a=repack_radius_a, restraint_k_kcal=restraint_k_kcal,
        cutoff_nm=cutoff_nm, max_iter=max_iter,
    )
    if eval_a:
        top_a, pos_a = _subset_topology_positions(topology, positions, chains_a)
        e_a = _minimize_energy_kcal(
            top_a, pos_a, forcefield, platform, plat_props,
            mobile_sites=mobile_sites, repack_radius_a=repack_radius_a, restraint_k_kcal=restraint_k_kcal,
            cutoff_nm=cutoff_nm, max_iter=max_iter,
        )
    elif fixed_e_a is not None:
        e_a = float(fixed_e_a)
    else:
        top_a, pos_a = _subset_topology_positions(topology, positions, chains_a)
        e_a = _single_point_obc2_kcal(top_a, pos_a, forcefield, platform, plat_props)

    if eval_b:
        top_b, pos_b = _subset_topology_positions(topology, positions, chains_b)
        e_b = _minimize_energy_kcal(
            top_b, pos_b, forcefield, platform, plat_props,
            mobile_sites=mobile_sites, repack_radius_a=repack_radius_a, restraint_k_kcal=restraint_k_kcal,
            cutoff_nm=cutoff_nm, max_iter=max_iter,
        )
    elif fixed_e_b is not None:
        e_b = float(fixed_e_b)
    else:
        top_b, pos_b = _subset_topology_positions(topology, positions, chains_b)
        e_b = _single_point_obc2_kcal(top_b, pos_b, forcefield, platform, plat_props)
    return {"e_complex_kcal": e_ab, "e_a_kcal": e_a, "e_b_kcal": e_b, "dg_bind_kcal": e_ab - e_a - e_b}


def _select_platform(req_device: str, threads_per_worker: int) -> tuple[Any, dict[str, str], str]:
    import openmm as mm

    want = (req_device or "cpu").strip().lower()
    if want in ("cuda", "gpu"):
        try:
            return mm.Platform.getPlatformByName("CUDA"), {"Precision": "mixed"}, "CUDA"
        except Exception:
            pass
    try:
        return mm.Platform.getPlatformByName("CPU"), {"Threads": str(max(1, int(threads_per_worker)))}, "CPU"
    except Exception:
        return mm.Platform.getPlatformByName("Reference"), {}, "Reference"


def _preminimize_wt_pdb(base_pdb_text: str, *, ph: float, cutoff_nm: float, max_iter: int = 80, threads: int = 8) -> str:
    """Relax raw crystal hydrogens/clashes ONCE with heavy-atom tether so WT and all mutants share clean identical coords."""
    import numpy as np
    import openmm as mm
    from openmm import app, unit

    top, pos = _build_fixed_pdb(base_pdb_text, [], ph=ph)
    ff = app.ForceField("amber14/protein.ff14SB.xml")
    sys_w = ff.createSystem(
        top,
        nonbondedMethod=app.CutoffNonPeriodic,
        nonbondedCutoff=float(cutoff_nm or 1.0) * unit.nanometer,
        constraints=app.HBonds,
        removeCMMotion=False,
    )
    nb = next(f for f in sys_w.getForces() if isinstance(f, mm.NonbondedForce))
    nb.setReactionFieldDielectric(78.5)
    pos_nm = np.array([[p.x, p.y, p.z] for p in pos.value_in_unit(unit.nanometer)], dtype=float)
    rest = mm.CustomExternalForce("0.5*k*((x-x0)^2+(y-y0)^2+(z-z0)^2)")
    rest.addGlobalParameter("k", 10.0 * 418.4)
    for nm in ("x0", "y0", "z0"):
        rest.addPerParticleParameter(nm)
    for atom in top.atoms():
        if atom.element is not None and atom.element.symbol != "H":
            p = pos_nm[atom.index]
            rest.addParticle(atom.index, [float(p[0]), float(p[1]), float(p[2])])
    sys_w.addForce(rest)
    plat = mm.Platform.getPlatformByName("CPU")
    ctx = mm.Context(sys_w, mm.VerletIntegrator(0.001 * unit.picosecond), plat, {"Threads": str(max(1, int(threads)))})
    try:
        ctx.setPositions(pos)
        mm.LocalEnergyMinimizer.minimize(ctx, tolerance=10.0 * unit.kilojoule_per_mole / unit.nanometer, maxIterations=int(max_iter))
        clean_pos = ctx.getState(getPositions=True).getPositions()
    finally:
        del ctx
    buf = io.StringIO()
    app.PDBFile.writeFile(top, clean_pos, buf, keepIds=True)
    return buf.getvalue()


def _eval_site_group_worker(task: dict[str, Any]) -> list[dict[str, Any]]:
    os.environ["OPENMM_CPU_THREADS"] = str(task["threads_per_worker"])
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    from openmm.app import ForceField

    ff = ForceField("amber14/protein.ff14SB.xml")
    platform, plat_props, plat_name = _select_platform(task["device"], task["threads_per_worker"])
    chains_a, chains_b = set(task["chains_a"]), set(task["chains_b"])
    mobile_sites = {tuple(x) for x in task["site_key"]}
    base_pdb = task["base_pdb"]

    mut_chains = {ch for ch, _ in mobile_sites}
    # Only minimize unbound partner(s) actually carrying mutations (unchanged partner cancels identically in ddG!)
    eval_a = (not mut_chains) or bool(mut_chains & chains_a)
    eval_b = (not mut_chains) or bool(mut_chains & chains_b)

    out: list[dict[str, Any]] = []
    try:
        random.seed(int(task["base_seed"]))
        wt_top, wt_pos = _build_fixed_pdb(base_pdb, [], ph=task["ph"])
        wt_m = _eval_state_dg_bind(
            wt_top, wt_pos, ff, platform, plat_props,
            chains_a=chains_a, chains_b=chains_b, mobile_sites=mobile_sites,
            repack_radius_a=task["repack_radius"], restraint_k_kcal=task["restraint_k"],
            cutoff_nm=task["cutoff_nm"], max_iter=task["max_iter"],
            eval_a=eval_a, eval_b=eval_b,
        )
    except Exception as exc:
        err_s = f"{type(exc).__name__}: {exc}"
        for item in task["items"]:
            out.append({
                "index": item["index"], "variant_id": item["variant_id"], "status": "FAILED",
                "n_mutations": len(item["pts"]), "ddg_bind_kcal": None, "dg_bind_mut_kcal": None,
                "dg_bind_wt_kcal": None, "platform": plat_name, "error": err_s,
            })
        return out

    fixed_a = None if eval_a else wt_m["e_a_kcal"]
    fixed_b = None if eval_b else wt_m["e_b_kcal"]
    for item in task["items"]:
        try:
            random.seed(int(item["seed"]))
            mut_top, mut_pos = _build_fixed_pdb(base_pdb, item["pts"], ph=task["ph"])
            mut_m = _eval_state_dg_bind(
                mut_top, mut_pos, ff, platform, plat_props,
                chains_a=chains_a, chains_b=chains_b, mobile_sites=mobile_sites,
                repack_radius_a=task["repack_radius"], restraint_k_kcal=task["restraint_k"],
                cutoff_nm=task["cutoff_nm"], max_iter=task["max_iter"],
                eval_a=eval_a, eval_b=eval_b, fixed_e_a=fixed_a, fixed_e_b=fixed_b,
            )
            ddg = mut_m["dg_bind_kcal"] - wt_m["dg_bind_kcal"]
            out.append({
                "index": item["index"], "variant_id": item["variant_id"], "status": "SUCCEEDED",
                "n_mutations": len(item["pts"]), "ddg_bind_kcal": round(ddg, 4),
                "dg_bind_mut_kcal": round(mut_m["dg_bind_kcal"], 4),
                "dg_bind_wt_kcal": round(wt_m["dg_bind_kcal"], 4),
                "platform": plat_name, "error": "",
            })
        except Exception as exc:
            out.append({
                "index": item["index"], "variant_id": item["variant_id"], "status": "FAILED",
                "n_mutations": len(item["pts"]), "ddg_bind_kcal": None, "dg_bind_mut_kcal": None,
                "dg_bind_wt_kcal": round(wt_m["dg_bind_kcal"], 4), "platform": plat_name,
                "error": f"{type(exc).__name__}: {exc}",
            })
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--variants", type=Path, default=None)
    ap.add_argument("--batch", type=Path, default=None)
    ap.add_argument("--partner-chains", default="A_B")
    ap.add_argument("--variant-list", default="")
    ap.add_argument("--repack-radius", type=float, default=8.0)
    ap.add_argument("--restraint-k", type=float, default=5.0)
    ap.add_argument("--cutoff-nm", type=float, default=1.2)
    ap.add_argument("--max-iter", type=int, default=120)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--ph", type=float, default=7.0)
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    t0 = time.monotonic()
    args.out.mkdir(parents=True, exist_ok=True)
    if "_" not in args.partner_chains:
        raise ValueError(f"partner_chains must specify two partners separated by '_', got {args.partner_chains!r}")
    pa_s, pb_s = args.partner_chains.split("_", 1)
    chains_a, chains_b = sorted(set(pa_s)), sorted(set(pb_s))
    raw_pdb = _filter_structure_to_pdb_text(args.structure, set(chains_a) | set(chains_b))
    variants = parse_variants(args.variants, args.variant_list, args.batch)
    if not variants:
        raise ValueError("bio-openmm-ddg@1 requires at least one variant via --variants, --variant-list, or --batch")
    random.seed(int(args.seed))
    base_pdb = _preminimize_wt_pdb(raw_pdb, ph=args.ph, cutoff_nm=args.cutoff_nm, max_iter=80, threads=max(4, int(args.workers)))

    # Group variants by mutation site so each unique site runs matched WT once!
    by_site: dict[tuple[tuple[str, str], ...], list[dict[str, Any]]] = {}
    for idx, (vid, pts) in enumerate(variants):
        skey = tuple(sorted({(pt["chain"], f"{pt['pos']}{pt['ins']}") for pt in pts}))
        it_seed = derive_item_seed(args.seed, vid, {"partner_chains": args.partner_chains, "pts": pts})
        by_site.setdefault(skey, []).append({"index": idx, "variant_id": vid, "pts": pts, "seed": it_seed})

    n_workers = max(1, min(int(args.workers), len(by_site) or 1))
    threads_per_worker = 1 if n_workers > 1 else 4
    tasks = [
        {
            "site_key": list(skey), "items": items, "base_pdb": base_pdb,
            "chains_a": chains_a, "chains_b": chains_b, "ph": args.ph,
            "repack_radius": args.repack_radius, "restraint_k": args.restraint_k,
            "cutoff_nm": args.cutoff_nm, "max_iter": args.max_iter,
            "device": args.device, "threads_per_worker": threads_per_worker,
            "base_seed": int(args.seed),
        }
        for skey, items in by_site.items()
    ]
    if n_workers == 1:
        nested = [_eval_site_group_worker(t) for t in tasks]
    else:
        ctx = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(max_workers=n_workers, mp_context=ctx) as ex:
            nested = list(ex.map(_eval_site_group_worker, tasks))
    rows_raw = sorted([r for grp in nested for r in grp], key=lambda x: int(x["index"]))
    rows = [{k: v for k, v in r.items() if k != "index"} for r in rows_raw]

    fnames = ["variant_id", "status", "n_mutations", "ddg_bind_kcal", "dg_bind_mut_kcal", "dg_bind_wt_kcal", "platform", "error"]
    with (args.out / "openmm_ddg.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fnames)
        w.writeheader()
        w.writerows(rows)

    n_succ = sum(1 for r in rows if r["status"] == "SUCCEEDED")
    n_fail = len(rows) - n_succ
    elapsed = round(time.monotonic() - t0, 2)
    ddgs = [r["ddg_bind_kcal"] for r in rows if isinstance(r["ddg_bind_kcal"], (int, float)) and math.isfinite(r["ddg_bind_kcal"])]
    plat_used = rows[0]["platform"] if rows else args.device.upper()
    extra = {
        "schema": "bio.openmm_ddg_summary/1", "method": "bio-openmm-ddg@1", "protocol": "openmm_obc2_cycle",
        "platform": plat_used, "partner_chains": args.partner_chains,
        "repack_radius": args.repack_radius, "restraint_k": args.restraint_k,
        "cutoff_nm": args.cutoff_nm, "max_iter": args.max_iter,
        "n_total": len(rows), "n_succeeded": n_succ, "n_failed": n_fail,
        "gx_metrics": {
            "n_variants": len(rows), "n_failed": n_fail, "platform": plat_used,
            **({"min_ddg_bind_kcal": min(ddgs), "max_ddg_bind_kcal": max(ddgs)} if ddgs else {}),
            "elapsed_s": elapsed,
        },
    }
    if args.batch and args.batch.is_file():
        recs = [
            {
                "item_id": r["variant_id"], "index": i, "status": r["status"],
                "seed": derive_item_seed(args.seed, r["variant_id"], {"partner_chains": args.partner_chains}),
                "metrics": {"ddg_bind_kcal": r["ddg_bind_kcal"]} if r["ddg_bind_kcal"] is not None else {},
                "error": r.get("error", ""),
            }
            for i, r in enumerate(rows)
        ]
        summary = write_batch_outputs(args.out, method="bio-openmm-ddg@1", protocol="openmm_obc2_cycle", warm_state="warm_verified", records=recs, extra_summary=extra)
    else:
        summary = {"status": "SUCCEEDED" if n_fail == 0 else ("PARTIAL" if n_succ > 0 else "FAILED"), **extra}
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    if n_succ == 0 and rows:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
