"""Ligand & metal-cofactor-aware enzyme inverse folding with strict catalytic residue conservation (@3).

Wraps upstream LigandMPNN (`science-code/ligandmpnn/run.py`) on CPU with:
- Bio.PDB (`MMCIFParser`/`MMCIF2Dict`, `PDBParser`, `PDBIO`) structure parsing & holo PDB serialization
  (standalone; no cross-edition helper dependency);
- Full HETATM ligand, organic cofactor, and metal ion atomic context (`--model_type ligand_mpnn`);
- Automatic catalytic-core locking from `gx.catalytic_motif/1` or `gx.target_spec/1|2`;
- Optional second-shell pocket restriction (`second_shell_cutoff_angstrom > 0`);
- Mandatory exit-side residue-by-residue audit guaranteeing `catalytic_mutations == 0`
  (unless `allow_catalytic_knockout_control == "true"` is explicitly requested).
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from uuid import uuid4
from typing import Any

import numpy as np
from Bio.PDB import MMCIFParser, PDBIO, PDBParser
from Bio.PDB.Atom import Atom
from Bio.PDB.Chain import Chain
from Bio.PDB.MMCIF2Dict import MMCIF2Dict
from Bio.PDB.Model import Model
from Bio.PDB.Residue import Residue
from Bio.PDB.Structure import Structure

AMINO_3TO1: dict[str, str] = {
    "ALA": "A", "CYS": "C", "ASP": "D", "GLU": "E", "PHE": "F",
    "GLY": "G", "HIS": "H", "ILE": "I", "LYS": "K", "LEU": "L",
    "MET": "M", "ASN": "N", "PRO": "P", "GLN": "Q", "ARG": "R",
    "SER": "S", "THR": "T", "VAL": "V", "TRP": "W", "TYR": "Y",
    "MSE": "M", "HID": "H", "HIE": "H", "HIP": "H", "CYX": "C",
}
WATER_RESNAMES: frozenset[str] = frozenset({"HOH", "WAT", "DOD", "H2O"})
METAL_ELEMENTS: frozenset[str] = frozenset({
    "MG", "ZN", "CA", "MN", "FE", "CU", "CO", "NI", "NA", "K", "MO", "W", "V", "CD", "HG",
})


def _pick_primary_atom(atom) -> Any | None:
    if not atom.is_disordered():
        alt = atom.get_altloc().strip()
        return atom if alt in ("", ".", "?", "A") else None
    chosen = None
    for child in atom.disordered_get_list():
        alt = child.get_altloc().strip()
        if alt in ("", ".", "?"):
            return child
        if alt == "A" and chosen is None:
            chosen = child
    return chosen


def _parse_mmcif_via_dict(text: str) -> dict[str, Any]:
    """Fallback using Bio.PDB.MMCIF2Dict when MMCIFParser hits missing '?' coordinates."""
    mm = MMCIF2Dict(io.StringIO(text))
    def _col(*keys: str) -> list[str] | None:
        for k in keys:
            if k in mm:
                v = mm[k]
                return v if isinstance(v, list) else [v]
        return None

    def _cell(col: list[str] | None, idx: int, default: str = "") -> str:
        if col is None or idx >= len(col):
            return default
        val = col[idx]
        return default if val in (".", "?") else val

    xs = _col("_atom_site.Cartn_x") or []
    ys = _col("_atom_site.Cartn_y")
    zs = _col("_atom_site.Cartn_z")
    bfs = _col("_atom_site.B_iso_or_equiv")
    mods = _col("_atom_site.pdbx_PDB_model_num")
    alts = _col("_atom_site.label_alt_id")
    grps = _col("_atom_site.group_PDB")
    asyms = _col("_atom_site.auth_asym_id", "_atom_site.label_asym_id")
    comps = _col("_atom_site.auth_comp_id", "_atom_site.label_comp_id")
    atoms = _col("_atom_site.auth_atom_id", "_atom_site.label_atom_id")
    elems = _col("_atom_site.type_symbol")
    seqs = _col("_atom_site.auth_seq_id", "_atom_site.label_seq_id")
    inss = _col("_atom_site.pdbx_PDB_ins_code")

    chains: dict[str, dict[tuple[int, str], dict[str, Any]]] = {}
    hetatms: list[dict[str, Any]] = []
    for idx in range(len(xs)):
        if _cell(mods, idx, "1") not in ("1", ""):
            continue
        alt = _cell(alts, idx, "")
        if alt not in ("", ".", "?", "A"):
            continue
        try:
            x = float(_cell(xs, idx))
            y = float(_cell(ys, idx))
            z = float(_cell(zs, idx))
            bf = float(_cell(bfs, idx, "0.0") or 0.0)
        except ValueError:
            continue
        if not all(math.isfinite(v) for v in (x, y, z)):
            continue
        grp = _cell(grps, idx, "ATOM")
        cid = _cell(asyms, idx, "A")
        resname = _cell(comps, idx, "UNK").upper()
        aname = _cell(atoms, idx, "").upper()
        elem = _cell(elems, idx, "").upper()
        seq_raw = _cell(seqs, idx, "")
        ins = _cell(inss, idx, "")
        if grp == "ATOM" and resname in AMINO_3TO1:
            try:
                seq_num = int(seq_raw)
            except ValueError:
                continue
            rec = chains.setdefault(cid, {}).setdefault(
                (seq_num, ins),
                {"auth_seq_id": seq_num, "ins_code": ins, "resname": resname,
                 "aa": AMINO_3TO1[resname], "atoms": {}, "bfactors": {}},
            )
            if aname not in rec["atoms"] or alt in ("", ".", "?"):
                rec["atoms"][aname] = (x, y, z)
                rec["bfactors"][aname] = bf
        elif grp == "HETATM" and resname not in WATER_RESNAMES:
            try:
                seq_num = int(seq_raw) if seq_raw else 1
            except ValueError:
                seq_num = 1
            if not elem:
                elem = re.sub(r"[^A-Za-z]", "", aname)[:2].upper() or "C"
            hetatms.append({
                "chain": cid, "auth_seq_id": seq_num, "resname": resname,
                "atom_name": aname, "element": elem, "xyz": (x, y, z),
                "is_metal": elem in METAL_ELEMENTS or resname in METAL_ELEMENTS,
            })
    return {
        "format": "mmcif",
        "chains": {ch: [rmap[k] for k in sorted(rmap)] for ch, rmap in chains.items()},
        "hetatms": hetatms,
    }


def parse_structure_coords(structure_bytes: bytes, *, filename: str = "") -> dict[str, Any]:
    """Parse PDB or mmCIF protein residues (ATOM) and non-water HETATMs via Bio.PDB."""
    text = structure_bytes.decode("utf-8", errors="replace")
    is_cif = filename.lower().endswith(".cif") or filename.lower().endswith(".mmcif") or (
        "loop_" in text and "_atom_site." in text and not text.lstrip().startswith(("ATOM  ", "HEADER", "TITLE "))
    )
    if is_cif:
        try:
            structure = MMCIFParser(QUIET=True).get_structure("in", io.StringIO(text))
        except ValueError:
            return _parse_mmcif_via_dict(text)
    else:
        structure = PDBParser(QUIET=True, PERMISSIVE=True).get_structure("in", io.StringIO(text))

    models = list(structure.get_models())
    chains: dict[str, dict[tuple[int, str], dict[str, Any]]] = {}
    hetatms: list[dict[str, Any]] = []
    if models:
        for chain in models[0]:
            raw_cid = chain.id.strip()
            for raw_res in chain:
                confs = raw_res.disordered_get_list() if raw_res.is_disordered() == 2 else [raw_res]
                for res in confs:
                    hetflag, seq_num, icode = res.id
                    resname = res.get_resname().strip().upper()
                    ins = icode.strip()
                    if hetflag == " " and resname in AMINO_3TO1:
                        cid = raw_cid or "A"
                        atoms_out: dict[str, tuple[float, float, float]] = {}
                        bfs_out: dict[str, float] = {}
                        for atom in res:
                            picked = _pick_primary_atom(atom)
                            if picked is None:
                                continue
                            xyz = tuple(float(v) for v in picked.get_coord())
                            if not all(math.isfinite(v) for v in xyz):
                                continue
                            aname = picked.get_name().strip().upper()
                            atoms_out[aname] = xyz
                            bfs_out[aname] = float(picked.get_bfactor())
                        if atoms_out:
                            chains.setdefault(cid, {})[(int(seq_num), ins)] = {
                                "auth_seq_id": int(seq_num), "ins_code": ins, "resname": resname,
                                "aa": AMINO_3TO1[resname], "atoms": atoms_out, "bfactors": bfs_out,
                            }
                    elif hetflag != " " and resname not in WATER_RESNAMES and hetflag != "W":
                        cid = raw_cid or ("A" if is_cif else "Z")
                        for atom in res:
                            picked = _pick_primary_atom(atom)
                            if picked is None:
                                continue
                            xyz = tuple(float(v) for v in picked.get_coord())
                            if not all(math.isfinite(v) for v in xyz):
                                continue
                            aname = picked.get_name().strip().upper()
                            elem = (getattr(picked, "element", "") or "").strip().upper() or (
                                re.sub(r"[^A-Za-z]", "", aname)[:2].upper() or "C"
                            )
                            hetatms.append({
                                "chain": cid, "auth_seq_id": int(seq_num), "resname": resname,
                                "atom_name": aname, "element": elem, "xyz": xyz,
                                "is_metal": elem in METAL_ELEMENTS or resname in METAL_ELEMENTS,
                            })
    return {
        "format": "mmcif" if is_cif else "pdb",
        "chains": {ch: [rmap[k] for k in sorted(rmap)] for ch, rmap in chains.items()},
        "hetatms": hetatms,
    }


def _write_author_numbered_holo_pdb(parsed: dict[str, Any], out_path: Path) -> None:
    """Write clean author-numbered holo PDB preserving sidechains & HETATMs via Bio.PDB.PDBIO."""
    struct = Structure("holo")
    model = Model(0)
    struct.add(model)
    serial = 1
    for ch_id in sorted(parsed["chains"]):
        ch = Chain(ch_id[:1] if ch_id else "A")
        model.add(ch)
        for res in parsed["chains"][ch_id]:
            if res["ins_code"]:
                continue
            r = Residue((" ", int(res["auth_seq_id"]), " "), res["resname"], "")
            ch.add(r)
            atoms = res["atoms"]
            bfs = res.get("bfactors", {})
            ordered_atoms = [a for a in ("N", "CA", "C", "O") if a in atoms] + [
                a for a in sorted(atoms) if a not in ("N", "CA", "C", "O")
            ]
            for aname in ordered_atoms:
                fullname = f" {aname:<3s}" if len(aname) < 4 else aname[:4]
                elem = (re.sub(r"[^A-Za-z]", "", aname)[:1] or "C").upper()
                r.add(Atom(aname, np.array(atoms[aname], dtype=float), float(bfs.get(aname, 0.0)), 1.0, " ", fullname, serial, element=elem))
                serial += 1

    het_chains: dict[str, Chain] = {}
    for h in parsed["hetatms"]:
        hch = "Z" if h["chain"] in parsed["chains"] else h["chain"]
        hch1 = hch[:1] if hch else "Z"
        if hch1 not in het_chains:
            het_chains[hch1] = model[hch1] if hch1 in model else Chain(hch1)
            if hch1 not in model:
                model.add(het_chains[hch1])
        cobj = het_chains[hch1]
        base_id = (f"H_{h['resname']}", int(h["auth_seq_id"]), " ")
        if base_id in cobj:
            r = cobj[base_id]
        else:
            r = Residue(base_id, h["resname"], "")
            cobj.add(r)
        aname = h["atom_name"]
        if aname not in r:
            fullname = f" {aname:<3s}" if len(aname) < 4 else aname[:4]
            elem = (str(h.get("element") or "") or re.sub(r"[^A-Za-z]", "", aname)[:1] or "C").upper()[:2]
            r.add(Atom(aname, np.array(h["xyz"], dtype=float), 0.0, 1.0, " ", fullname, serial, element=elem))
            serial += 1

    io_w = PDBIO()
    io_w.set_structure(struct)
    io_w.save(str(out_path))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _extract_catalytic_locks(motif_doc: dict[str, Any], default_chain: str) -> list[dict[str, Any]]:
    schema = motif_doc.get("schema")
    locks: list[dict[str, Any]] = []
    if schema == "gx.catalytic_motif/1":
        for r in motif_doc.get("catalytic_residues") or ():
            locks.append({
                "chain": str(r.get("chain") or default_chain),
                "auth_seq_id": int(r["auth_seq_id"]),
                "expected_aa": str(r.get("aa") or "").upper() or None,
                "role": str(r.get("role") or "catalytic_residue"),
            })
    else:
        # Support gx.target_spec/1|2 with catalytic_site or fixed_residues
        for key in ("catalytic_site", "catalytic_residues", "fixed_residues"):
            for item in motif_doc.get(key) or ():
                if isinstance(item, dict):
                    rref = item.get("residue_ref") if isinstance(item.get("residue_ref"), dict) else item
                    pos = rref.get("number", rref.get("auth_seq_id", rref.get("pos")))
                    if pos is None:
                        continue
                    locks.append({
                        "chain": str(rref.get("chain") or item.get("chain") or default_chain),
                        "auth_seq_id": int(pos),
                        "expected_aa": str(rref.get("aa") or item.get("aa") or item.get("wt") or "").upper() or None,
                        "role": str(item.get("role") or key),
                    })
                elif isinstance(item, str):
                    m = re.match(r"^([A-Za-z0-9]):?([A-Z])?([0-9]+)$", item.strip())
                    if m:
                        locks.append({
                            "chain": m.group(1),
                            "auth_seq_id": int(m.group(3)),
                            "expected_aa": m.group(2) or None,
                            "role": key,
                        })
    # Deduplicate by (chain, auth_seq_id)
    dedup: dict[tuple[str, int], dict[str, Any]] = {}
    for lk in locks:
        dedup[(lk["chain"], lk["auth_seq_id"])] = lk
    return list(dedup.values())



def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--structure", required=True, type=Path)
    parser.add_argument("--catalytic-motif", required=True, type=Path)
    parser.add_argument("--ligandmpnn-run", required=True, type=Path)
    parser.add_argument("--checkpoint-ligand", required=True, type=Path)
    parser.add_argument("--checkpoint-protein", required=True, type=Path)
    parser.add_argument("--design-chain", default="A")
    parser.add_argument("--num-sequences", type=int, default=8)
    parser.add_argument("--temperature", type=float, default=0.15)
    parser.add_argument("--seed", type=int, default=37)
    parser.add_argument("--second-shell-cutoff-angstrom", type=float, default=0.0)
    parser.add_argument("--omit-aas", default="C")
    parser.add_argument("--allow-catalytic-knockout-control", default="false")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()

    struct_bytes = args.structure.read_bytes()
    struct_sha = _sha256(struct_bytes)
    parsed = parse_structure_coords(struct_bytes, filename=args.structure.name)

    design_chain = str(args.design_chain or "").strip()
    if not design_chain:
        design_chain = sorted(parsed["chains"])[0] if parsed["chains"] else "A"
    if design_chain not in parsed["chains"]:
        raise ValueError(f"design_chain {design_chain!r} not found in structure (available: {sorted(parsed['chains'])}).")

    motif_bytes = args.catalytic_motif.read_bytes()
    motif_doc = json.loads(motif_bytes)
    motif_sha = _sha256(motif_bytes)
    catalytic_locks = _extract_catalytic_locks(motif_doc, design_chain)
    allow_ko = str(args.allow_catalytic_knockout_control).strip().lower() in ("1", "true", "yes")

    if not catalytic_locks and not allow_ko:
        raise ValueError(
            "No catalytic residues found in catalytic_motif / target_spec. "
            "Supply at least one catalytic residue to conserve, or set allow_catalytic_knockout_control=true."
        )

    # Verify every catalytic lock exists on structure & matches expected WT amino acid
    chain_residues = [r for r in parsed["chains"][design_chain] if not r["ins_code"]]
    auth_to_idx = {int(r["auth_seq_id"]): idx for idx, r in enumerate(chain_residues)}
    locked_on_design: list[dict[str, Any]] = []
    for lk in catalytic_locks:
        ch = lk["chain"]
        if ch not in parsed["chains"]:
            raise ValueError(f"Catalytic lock chain {ch!r} not present in input structure.")
        ch_map = {int(r["auth_seq_id"]): r for r in parsed["chains"][ch] if not r["ins_code"]}
        if lk["auth_seq_id"] not in ch_map:
            raise ValueError(f"Catalytic residue {ch}:{lk['auth_seq_id']} not found in input structure.")
        obs_aa = ch_map[lk["auth_seq_id"]]["aa"]
        if lk["expected_aa"] and obs_aa != lk["expected_aa"]:
            raise ValueError(
                f"Catalytic residue identity mismatch at {ch}:{lk['auth_seq_id']}: "
                f"motif declares {lk['expected_aa']!r}, structure has {obs_aa!r}."
            )
        lk_rec = {**lk, "observed_aa": obs_aa}
        if ch == design_chain:
            lk_rec["chain_index"] = auth_to_idx[lk["auth_seq_id"]]
            locked_on_design.append(lk_rec)

    # Compute fixed_residues set:
    # 1. All catalytic residues (unless allow_catalytic_knockout_control=true)
    # 2. If second_shell_cutoff_angstrom > 0, lock outer-shell residues beyond cutoff from ligand/catalytic atoms
    fixed_tokens: set[str] = set()
    if not allow_ko:
        for lk in catalytic_locks:
            fixed_tokens.add(f"{lk['chain']}{lk['auth_seq_id']}")

    cutoff = float(args.second_shell_cutoff_angstrom)
    second_shell_redesigned: list[str] = []
    if cutoff > 0.0:
        anchor_pts: list[tuple[float, float, float]] = [tuple(h["xyz"]) for h in parsed["hetatms"]]
        for lk in locked_on_design:
            res = chain_residues[lk["chain_index"]]
            anchor_pts.extend(res["atoms"].values())
        if not anchor_pts:
            raise ValueError("second_shell_cutoff_angstrom > 0 requires ligand/metal atoms or catalytic residues.")
        c2 = cutoff * cutoff
        for res in chain_residues:
            tok = f"{design_chain}{res['auth_seq_id']}"
            if tok in fixed_tokens:
                continue
            near = False
            for p in res["atoms"].values():
                for q in anchor_pts:
                    dx, dy, dz = p[0] - q[0], p[1] - q[1], p[2] - q[2]
                    if dx * dx + dy * dy + dz * dz <= c2:
                        near = True
                        break
                if near:
                    break
            if near:
                second_shell_redesigned.append(tok)
            else:
                fixed_tokens.add(tok)

    args.out.mkdir(parents=True, exist_ok=True)
    input_pdb = args.out / "holo_input.pdb"
    _write_author_numbered_holo_pdb(parsed, input_pdb)

    hetatms = parsed["hetatms"]
    has_het = len(hetatms) > 0
    model_type = "ligand_mpnn" if has_het else "protein_mpnn"

    mpnn_out = args.out / "ligandmpnn_raw"
    mpnn_out.mkdir(parents=True, exist_ok=True)

    cmd = [
        sys.executable,
        "-B",
        str(args.ligandmpnn_run),
        "--model_type", model_type,
        "--checkpoint_ligand_mpnn", str(args.checkpoint_ligand),
        "--checkpoint_protein_mpnn", str(args.checkpoint_protein),
        "--pdb_path", str(input_pdb),
        "--out_folder", str(mpnn_out),
        "--chains_to_design", design_chain,
        "--batch_size", str(max(1, int(args.num_sequences))),
        "--number_of_batches", "1",
        "--temperature", str(float(args.temperature)),
        "--seed", str(int(args.seed)),
        "--ligand_mpnn_use_atom_context", "1",
        "--parse_atoms_with_zero_occupancy", "1",
        "--verbose", "1",
    ]
    if fixed_tokens:
        cmd.extend(["--fixed_residues", " ".join(sorted(fixed_tokens))])
    if str(args.omit_aas or "").strip():
        cmd.extend(["--omit_AA", str(args.omit_aas).strip()])

    env = dict(os.environ)
    env["CUDA_VISIBLE_DEVICES"] = ""
    env["OMP_NUM_THREADS"] = "2"
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    proc = subprocess.run(cmd, cwd=str(args.ligandmpnn_run.parent), env=env, capture_output=True, text=True, check=False)
    (args.out / "upstream-run.log").write_text(
        f"CMD: {' '.join(cmd)}\nRC: {proc.returncode}\n---STDOUT---\n{proc.stdout}\n---STDERR---\n{proc.stderr}\n",
        encoding="utf-8",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"LigandMPNN exited with code {proc.returncode}: {proc.stderr[-800:]}")

    fasta_files = sorted((mpnn_out / "seqs").glob("*.fa"))
    if not fasta_files:
        raise RuntimeError("LigandMPNN produced no FASTA output under seqs/.")
    from Bio.SeqIO.FastaIO import SimpleFastaParser
    with fasta_files[0].open(encoding="utf-8") as fasta:
        records = list(SimpleFastaParser(fasta))
    if len(records) < 2:
        raise RuntimeError(f"Expected native + designed sequences in {fasta_files[0].name}, got {len(records)}.")

    _, native_full = records[0]
    native_parts = native_full.split(":")
    # LigandMPNN sorts the serialized chain masks; older design-only returns contain one chain.
    emitted_chains = [design_chain] if len(native_parts) == 1 else sorted(parsed["chains"])
    native = {ch: "".join(r["aa"] for r in parsed["chains"][ch] if not r["ins_code"])
              for ch in emitted_chains}
    if native_parts != [native[ch] for ch in emitted_chains]:
        raise RuntimeError("LigandMPNN native output differs from its input structure or chain mapping.")
    design_seg_idx = emitted_chains.index(design_chain)
    expected_native_seq = native[design_chain]
    fixed_indices = [i for i, residue in enumerate(chain_residues)
                     if f"{design_chain}{residue['auth_seq_id']}" in fixed_tokens]

    designed_rows: list[dict[str, Any]] = []
    total_catalytic_mutations = 0
    seen_seqs: set[str] = set()
    for idx, (hdr, seq_full) in enumerate(records[1:], start=1):
        parts = seq_full.split(":")
        if len(parts) != len(emitted_chains):
            raise RuntimeError(f"Sample #{idx} differs from the native output chain layout.")
        for ch, seq in zip(emitted_chains, parts):
            if ch != design_chain and seq != native[ch]:
                raise RuntimeError(f"Sample #{idx} changed protected chain {ch}.")
        dseq = parts[design_seg_idx]
        if len(dseq) != len(expected_native_seq):
            raise RuntimeError(f"Designed sequence #{idx} length mismatch ({len(dseq)} vs {len(expected_native_seq)}).")

        cat_muts: list[dict[str, Any]] = []
        for lk in locked_on_design:
            cidx = lk["chain_index"]
            if dseq[cidx] != lk["observed_aa"]:
                cat_muts.append({
                    "chain": lk["chain"],
                    "auth_seq_id": lk["auth_seq_id"],
                    "expected": lk["observed_aa"],
                    "observed": dseq[cidx],
                    "role": lk["role"],
                })
        total_catalytic_mutations += len(cat_muts)
        if cat_muts and not allow_ko:
            raise RuntimeError(
                f"HARD CONSERVATION VIOLATION: designed sequence #{idx} mutated locked catalytic residue(s): {cat_muts}."
            )

        for i in fixed_indices:
            if dseq[i] != expected_native_seq[i]:
                raise RuntimeError(f"Sample #{idx} changed fixed position {design_chain}:{chain_residues[i]['auth_seq_id']}.")

        # Parse confidence metrics from LigandMPNN header
        m_ov = re.search(r"overall_confidence=([0-9.]+)", hdr)
        m_lg = re.search(r"ligand_confidence=([0-9.]+)", hdr)
        m_sr = re.search(r"seq_rec=([0-9.]+)", hdr)
        mutations_from_native = [
            f"{expected_native_seq[i]}{chain_residues[i]['auth_seq_id']}{dseq[i]}"
            for i in range(len(dseq))
            if dseq[i] != expected_native_seq[i]
        ]
        seen_seqs.add(dseq)
        designed_rows.append({
            "member_id": f"lmpnn_{idx:03d}",
            "header": hdr,
            "design_chain": design_chain,
            "sequence": dseq,
            "sequence_sha256": _sha256(dseq.encode("ascii")),
            "input_structure_sha256": struct_sha,
            "n_mutations_from_input": len(mutations_from_native),
            "mutations_from_input": mutations_from_native[:50],
            "catalytic_mutations": len(cat_muts),
            "catalytic_violations": cat_muts,
            "overall_confidence": float(m_ov.group(1)) if m_ov else None,
            "ligand_confidence": float(m_lg.group(1)) if m_lg else None,
            "sequence_recovery": float(m_sr.group(1)) if m_sr else None,
        })

    audit = {
        "schema": "gx.catalytic_conservation_audit/1",
        "model_type": model_type,
        "atom_context_enabled": model_type == "ligand_mpnn",
        "ligand_atoms_parsed": len(hetatms),
        "ligand_resnames": sorted({h["resname"] for h in hetatms if not h["is_metal"]}),
        "metal_ions": sorted({h["resname"] for h in hetatms if h["is_metal"]}),
        "allow_catalytic_knockout_control": allow_ko,
        "locked_catalytic_residues": [
            {"chain": lk["chain"], "auth_seq_id": lk["auth_seq_id"], "aa": lk["observed_aa"], "role": lk["role"]}
            for lk in locked_on_design
        ],
        "n_sequences_checked": len(designed_rows),
        "total_catalytic_mutations": total_catalytic_mutations,
        "conservation_passed": (total_catalytic_mutations == 0) or allow_ko,
    }
    (args.out / "catalytic-conservation-audit.json").write_text(
        json.dumps(audit, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )

    designed_out = {
        "schema": "gx.enzyme_designed_sequences/1",
        "method": "ligandmpnn-enzyme-design@3",
        "model_type": model_type,
        "structure_sha256": struct_sha,
        "catalytic_motif_sha256": motif_sha,
        "design_chain": design_chain,
        "native_sequence": expected_native_seq,
        "native_sequence_sha256": _sha256(expected_native_seq.encode("ascii")),
        "second_shell_cutoff_angstrom": cutoff if cutoff > 0 else None,
        "n_second_shell_designable": len(second_shell_redesigned) if cutoff > 0 else (len(chain_residues) - len(locked_on_design)),
        "ligand_atoms_parsed": len(hetatms),
        "metal_ions": audit["metal_ions"],
        "ligand_resnames": audit["ligand_resnames"],
        "denominators": {
            "generated": len(designed_rows),
            "distinct_sequences": len(seen_seqs),
            "catalytic_mutations": total_catalytic_mutations,
            "ligand_atoms_parsed": len(hetatms),
        },
        "sequences": designed_rows,
    }
    (args.out / "designed-sequences.json").write_text(
        json.dumps(designed_out, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )

    cohort_out = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": f"lmpnn_{struct_sha[:10]}_s{args.seed}",
        "target_id": str(motif_doc.get("motif_id") or motif_doc.get("target_id") or f"enzyme_{struct_sha[:8]}"),
        "produced_by": {
            "capability": "ligandmpnn-enzyme-design@3",
            "env_id": "ligandmpnn",
            "model_type": model_type,
            "seed": int(args.seed),
            "temperature": float(args.temperature),
        },
        "denominators": {
            "generated": len(designed_rows),
            "distinct_entities": len(seen_seqs),
            "catalytic_mutations": total_catalytic_mutations,
        },
        "candidates": [],
    }
    for row in designed_rows:
        evaluation = "eval-" + uuid4().hex
        cohort_out["candidates"].append({
            "candidate_id": row["member_id"],
            "member_id": row["member_id"],
            "evaluation_id": evaluation,
            "sequence": row["sequence"],
            "canonical_entity_key": "linear:" + row["sequence"],
            "chemistry": "linear",
            "designed_chains": [design_chain],
            "eval_role": "sequence_design",
            "raw_measurements": {key: row[key] for key in (
                "catalytic_mutations", "overall_confidence", "ligand_confidence", "sequence_recovery"
            )},
            "evaluation_lineage": {
                "evaluation_id": evaluation, "stage": "sequence_design",
                "parent_match_type": "backbone_input", "input_structure_sha256": struct_sha,
                "catalytic_motif_sha256": motif_sha,
            },
        })
    (args.out / "candidate-cohort.json").write_text(
        json.dumps(cohort_out, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
