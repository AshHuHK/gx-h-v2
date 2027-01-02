"""Zero-boilerplate universal all-atom complex & ligand co-folding (+ Boltz-2 binding affinity) on H800 GPU.

Accepts raw PDB/mmCIF, FASTA, inline ligand SMILES, mutation strings, a JSON spec, OR a `gx.batch/1` / JSONL
batch manifest (`--batch`) — ZERO `target_spec`!
Single-process Boltz-2 adapter:
  - Loads `boltz2_conf.ckpt` ONCE per batch (and `boltz2_aff.ckpt` ONCE if affinity items exist).
  - Overrides Boltz 2.2.1 `PredictionDataset.__getitem__` to eliminate upstream silent fallback to `self.__getitem__(0)`
    (no silent sample substitution on malformed inputs!).
  - Derives order-invariant deterministic per-item seeds (`gx.item_seed/2`) and isolates per-item failures into
    `results.jsonl` + `summary.json` (`status = SUCCEEDED | PARTIAL | FAILED`) + `items/000000/...`.
"""
from __future__ import annotations

import argparse
import contextlib
from dataclasses import asdict
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback
from typing import Any

_LIB_DIR = str(Path(__file__).resolve().parents[2] / "lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from gx_batch import derive_item_seed, extract_files_tar, item_out_dir, parse_batch_manifest, write_batch_outputs, write_batch_tar

GX_METHOD_SPEC = {
    "id": "bio-fold@1",
    "tier": "general",
    "description": "All-atom protein/complex/ligand GPU co-folding & affinity (Boltz-2 batch-warm, Protenix) from PDB/FASTA/SMILES.",
    "env_id": "boltz2_latest",
    "inputs": [
        {"role": "structure", "required": False},
        {"role": "fasta", "required": False},
        {"role": "spec", "required": False},
        {"role": "msa", "required": False},
        {"role": "batch", "required": False},
    ],
    "outputs": [
        {"name": "rank_0.cif", "object_type": "bio.structure/1"},
        {"name": "summary.json", "object_type": "bio.fold_summary/1"},
    ],
    "parameter_defaults": {
        "backend": "boltz2",
        "ligand_smiles": "",
        "mutations": "",
        "predict_affinity": 0,
        "seed": 42,
        "samples": 1,
        "recycling_steps": 3,
        "sampling_steps": 50,
        "max_msa_seqs": 0,
    },
    "resources": {
        "gpu": {"count": 1, "memory_mib": 24576, "scope": "structure_folding"},
        "cpu_threads": 4,
        "memory_mib": 32768,
        "wall_seconds": 1200,
    },
    "method_card": {
        "family": "structure_prediction",
        "mechanism": "general_all_atom_cofold_and_affinity",
        "applicable_domain": {"inputs": ["pdb", "mmcif", "fasta", "smiles", "protein", "ppi", "cofold", "boltz", "protenix"]},
        "batch": {
            "input_role": "batch",
            "schema": "gx.batch/1",
            "warm_state": "warm_verified",
            "reused_assets": ["boltz2_conf.ckpt", "boltz2_aff.ckpt"],
            "output_bundle": "folded_batch.tar",
        },
    },
    "input_slots": {
        "structure": {"object_type": "bio.structure/1"},
        "fasta": {"object_type": "bio.sequence_fasta/1"},
        "msa": {"object_type": "bio.msa_a3m/1"},
        "batch": {"object_type": "gx.batch/1"},
    },
    "reusable": True,
}

_AA3_TO_1 = {
    "ALA": "A", "CYS": "C", "ASP": "D", "GLU": "E", "PHE": "F", "GLY": "G", "HIS": "H", "ILE": "I",
    "LYS": "K", "LEU": "L", "MET": "M", "ASN": "N", "PRO": "P", "GLN": "Q", "ARG": "R", "SER": "S",
    "THR": "T", "VAL": "V", "TRP": "W", "TYR": "Y", "MSE": "M", "HID": "H", "HIE": "H", "HIP": "H",
}
_VALID_AA = set("ACDEFGHIKLMNPQRSTVWYX")


def _harness_root() -> Path:
    return Path(os.environ["GX_HARNESS_ROOT"]).resolve() if os.environ.get("GX_HARNESS_ROOT") else Path(__file__).resolve().parents[3]


def _science_root(hroot: Path) -> Path:
    if os.environ.get("GX_SCIENCE_ROOT"):
        return Path(os.environ["GX_SCIENCE_ROOT"]).resolve()
    for c in (hroot.parent / "science-root", hroot.parent.parent.parent / "gx" / "science-root"):
        if c.is_dir():
            return c.resolve()
    return hroot.parent / "science-root"


def _parse_fasta_text(raw_text: str) -> list[dict[str, Any]]:
    raw_records: list[tuple[str, str]] = []
    cur_id: str | None = None
    cur_lines: list[str] = []
    for raw in raw_text.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        if ln.startswith(">"):
            if cur_id is not None and cur_lines:
                raw_records.append((cur_id, "".join(cur_lines)))
            hdr_parts = ln[1:].strip().split()
            hdr = hdr_parts[0] if hdr_parts else ""
            cur_id = re.sub(r"[^A-Za-z0-9]", "", hdr)[:4] or (chr(65 + len(raw_records)) if len(raw_records) < 26 else f"C{len(raw_records)}")
            cur_lines = []
        else:
            if cur_id is None:
                cur_id = "A"
            cur_lines.append(ln)
    if cur_id is not None and cur_lines:
        raw_records.append((cur_id, "".join(cur_lines)))

    has_colon = any(":" in seq for _, seq in raw_records)
    if has_colon and len(raw_records) > 1:
        raise ValueError(
            "Multi-record FASTA cannot contain ':' chain separators; use either separate '>' headers "
            "or a single ':'-separated complex record."
        )

    chains: list[dict[str, Any]] = []
    if has_colon and len(raw_records) == 1:
        parts = raw_records[0][1].split(":")
        for idx, part in enumerate(parts):
            seq = re.sub(r"[^A-Za-z]", "", part).upper()
            if not seq:
                raise ValueError(f"Empty chain segment at position {idx} in ':'-separated FASTA sequence")
            chains.append({"id": chr(65 + idx) if idx < 26 else f"C{idx}", "seq": seq, "type": "protein"})
    else:
        for cid, raw_seq in raw_records:
            seq = re.sub(r"[^A-Za-z]", "", raw_seq).upper()
            if seq:
                chains.append({"id": cid, "seq": seq, "type": "protein"})

    used: set[str] = set()
    for idx, ch in enumerate(chains):
        cid = ch["id"] if len(ch["id"]) == 1 and ch["id"].isalpha() and ch["id"] not in used else (chr(65 + idx) if idx < 26 else f"C{idx}")
        while cid in used:
            cid = f"C{idx}"
        used.add(cid)
        ch["id"] = cid
    return chains


def _extract_ca_by_chain(path: Path) -> list[tuple[str, list[tuple[str, list[float] | None]]]]:
    """Extract polymer residues per chain as `(chain_id, [(res_key, ca_xyz_or_None), ...])` preserving exact indices."""
    import gemmi

    st = gemmi.read_structure(str(path))
    st.setup_entities()
    out: list[tuple[str, list[tuple[str, list[float] | None]]]] = []
    for ch in st[0]:
        poly = ch.get_polymer()
        if len(poly) == 0:
            continue
        res_entries: list[tuple[str, list[float] | None]] = []
        for res in poly:
            rkey = f"{res.seqid.num}{res.seqid.icode.strip()}"
            ca = res.find_atom("CA", "*")
            xyz = [float(ca.pos.x), float(ca.pos.y), float(ca.pos.z)] if ca is not None else None
            res_entries.append((rkey, xyz))
        if any(xyz is not None for _, xyz in res_entries):
            out.append((ch.name, res_entries))
    return out


def _pair_chain_ca(
    pred_res: list[tuple[str, list[float] | None]],
    ref_res: list[tuple[str, list[float] | None]],
) -> tuple[list[list[float]], list[list[float]]] | None:
    """Pair C-alpha atoms strictly by residue ID when keys intersect unambiguously, else by identical polymer length index."""
    pred_keys = {rk for rk, xyz in pred_res if xyz is not None}
    ref_keys = {rk for rk, xyz in ref_res if xyz is not None}
    # If numbering keys have >=1 mismatch in residue presence (e.g. missing CA on different PDB seqids), match strictly by seqid!
    if len(pred_res) == len(ref_res):
        # Check whether residue IDs are directly comparable (e.g. same PDB numbering scheme with missing residues)
        p_map = {rk: xyz for rk, xyz in pred_res if xyz is not None}
        r_map = {rk: xyz for rk, xyz in ref_res if xyz is not None}
        if pred_keys == ref_keys:
            # Same residue ID set: align strictly by residue ID in reference order
            p_pts = [p_map[rk] for rk, xyz in ref_res if xyz is not None]
            r_pts = [xyz for _, xyz in ref_res if xyz is not None]
            return p_pts, r_pts
        # Detect mismatched seqid numbering on same scheme (e.g. 1,3,4,5 vs 1,2,3,5) vs pure 1..N Boltz renumbering
        p_nums = [rk for rk, _ in pred_res]
        r_nums = [rk for rk, _ in ref_res]
        is_boltz_1n = (p_nums == [str(i + 1) for i in range(len(pred_res))]) and (r_nums != p_nums)
        if not is_boltz_1n and (pred_keys & ref_keys):
            common_keys = [rk for rk, xyz in ref_res if xyz is not None and rk in p_map]
            # Reject when structures have same length only because different residue positions were omitted!
            if len(common_keys) < min(len(pred_keys), len(ref_keys)):
                return None
            return [p_map[rk] for rk in common_keys], [r_map[rk] for rk in common_keys]
        # Pure 1..N predicted polymer matching exact-length reference polymer: pair strictly at identical polymer indices
        p_pts, r_pts = [], []
        for (_pk, pxyz), (_rk, rxyz) in zip(pred_res, ref_res):
            if pxyz is not None and rxyz is not None:
                p_pts.append(pxyz)
                r_pts.append(rxyz)
        return (p_pts, r_pts) if len(p_pts) == len(pred_res) else None
    return None


def _compute_ca_rmsd(pred_path: Path, ref_path: Path) -> float | None:
    """Compute reflection-safe Kabsch C-alpha RMSD (Angstroms) with strict chain & residue correspondence."""
    try:
        import numpy as np

        pred_ch = _extract_ca_by_chain(pred_path)
        ref_ch = _extract_ca_by_chain(ref_path)
        if not pred_ch or not ref_ch or len(pred_ch) != len(ref_ch):
            return None
        pred_map = {cid: entries for cid, entries in pred_ch}
        ref_map = {cid: entries for cid, entries in ref_ch}
        # Reject contradictory chain IDs whenever ID sets overlap (e.g. Ref A3,B4 vs Pred B3,A4)!
        if set(pred_map) & set(ref_map):
            if set(pred_map) != set(ref_map):
                return None
            chain_pairs = [(pred_map[cid], ref_map[cid]) for cid, _ in ref_ch]
        else:
            chain_pairs = [(a[1], b[1]) for a, b in zip(pred_ch, ref_ch)]
        all_p: list[list[float]] = []
        all_r: list[list[float]] = []
        for p_res, r_res in chain_pairs:
            paired = _pair_chain_ca(p_res, r_res)
            if paired is None:
                return None
            all_p.extend(paired[0])
            all_r.extend(paired[1])
        if len(all_p) < 3:
            return None
        p_arr = np.asarray(all_p, dtype=np.float64)
        q_arr = np.asarray(all_r, dtype=np.float64)
        p_c = p_arr - p_arr.mean(axis=0)
        q_c = q_arr - q_arr.mean(axis=0)
        u_m, _, vt_m = np.linalg.svd(p_c.T @ q_c)
        det = float(np.linalg.det(vt_m.T @ u_m.T))
        s_m = np.diag([1.0, 1.0, -1.0 if det < 0.0 else 1.0])
        rot = vt_m.T @ s_m @ u_m.T
        diff = (p_c @ rot.T) - q_c
        rmsd = float(np.sqrt(np.mean(np.sum(diff * diff, axis=1))))
        return round(rmsd, 4) if math.isfinite(rmsd) else None
    except Exception:
        return None


def _parse_fasta(path: Path) -> list[dict[str, Any]]:
    return _parse_fasta_text(path.read_text(encoding="utf-8", errors="replace"))


def _extract_chains_from_structure(path: Path) -> list[dict[str, Any]]:
    try:
        import gemmi
        st = gemmi.read_structure(str(path))
        chains: list[dict[str, Any]] = []
        for ch in st[0]:
            poly = ch.get_polymer()
            if len(poly) == 0:
                continue
            seq, num_to_idx = [], {}
            for idx, res in enumerate(poly):
                info = gemmi.find_tabulated_residue(res.name)
                aa = info.one_letter_code.upper() if info.one_letter_code else "X"
                if len(aa) != 1 or not aa.isalpha():
                    aa = _AA3_TO_1.get(res.name.upper(), "X")
                seq.append(aa)
                num_to_idx[f"{res.seqid.num}{res.seqid.icode.strip()}"] = idx
            chains.append({"id": ch.name, "seq": "".join(seq), "type": "protein", "_num_to_idx": num_to_idx})
        return chains
    except Exception:
        pass
    by_ch: dict[str, list[tuple[str, str]]] = {}
    seen: set[tuple[str, str]] = set()
    for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not ln.startswith("ATOM  "):
            continue
        cid = ln[21:22].strip() or "A"
        rkey = f"{ln[22:26].strip()}{ln[26:27].strip()}"
        if (cid, rkey) in seen:
            continue
        seen.add((cid, rkey))
        aa = _AA3_TO_1.get(ln[17:20].strip().upper(), "X")
        by_ch.setdefault(cid, []).append((rkey, aa))
    return [
        {"id": cid, "seq": "".join(aa for _, aa in items), "type": "protein", "_num_to_idx": {rk: i for i, (rk, _) in enumerate(items)}}
        for cid, items in by_ch.items() if items
    ]


def _apply_mutations(chains: list[dict[str, Any]], mut_str: str) -> list[str]:
    if not mut_str or mut_str.strip().upper() == "WT":
        return []
    by_id = {c["id"]: c for c in chains}
    applied: list[str] = []
    mut_re = re.compile(r"^(?:(?P<ch>[A-Za-z0-9]+):)?(?P<wt>[A-Z])(?P<pos>-?\d+[A-Za-z]?)(?P<mut>[A-Z])$")
    for tok in re.split(r"[+/,;\s]+", mut_str.strip()):
        if not tok:
            continue
        m = mut_re.match(tok)
        if not m:
            raise ValueError(f"Unrecognized mutation token {tok!r}")
        cid = m.group("ch") or chains[0]["id"]
        if cid not in by_id:
            raise ValueError(f"Chain {cid!r} not found in {[c['id'] for c in chains]}")
        ch = by_id[cid]
        seq = list(ch["seq"])
        nmap = ch.get("_num_to_idx") or {}
        pos_s = m.group("pos")
        idx = nmap[pos_s] if pos_s in nmap else (int(re.match(r"-?\d+", pos_s).group(0)) - 1)
        if not (0 <= idx < len(seq)):
            raise ValueError(f"Mutation {tok!r} out of range for chain {cid} (len={len(seq)})")
        if seq[idx] != m.group("wt"):
            raise ValueError(f"WT mismatch on {tok!r}: chain {cid} idx {idx + 1} has {seq[idx]!r}")
        seq[idx] = m.group("mut")
        ch["seq"] = "".join(seq)
        applied.append(f"{cid}:{m.group('wt')}{pos_s}{m.group('mut')}")
    return applied


def _validate_item_inputs(chains: list[dict[str, Any]], ligands: list[dict[str, Any]]) -> None:
    if not chains:
        raise ValueError("Item has no protein chains")
    for ch in chains:
        sq = str(ch.get("seq") or "").strip().upper()
        if not sq:
            raise ValueError(f"Empty sequence for chain {ch.get('id')!r}")
        bad = sorted(set(sq) - _VALID_AA)
        if bad:
            raise ValueError(f"Invalid amino-acid characters {bad} in chain {ch.get('id')!r}")
    if ligands:
        from rdkit import Chem
        for lig in ligands:
            if lig.get("smiles") is not None:
                smi = str(lig["smiles"]).strip()
                if not smi or Chem.MolFromSmiles(smi) is None:
                    raise ValueError(f"Invalid ligand SMILES: {smi!r}")
            elif not lig.get("ccd"):
                raise ValueError(f"Ligand missing both smiles and ccd: {lig!r}")


def _parse_a3m_records(src_a3m: Path) -> list[tuple[str, str]]:
    """Parse `.a3m` stripping MMseqs2 NUL bytes and ColabFold `#...` comment lines cleanly."""
    raw_lines = src_a3m.read_text(encoding="utf-8", errors="replace").splitlines()
    records: list[tuple[str, str]] = []
    cur_h: str | None = None
    cur_seq: list[str] = []
    for ln in raw_lines:
        s = ln.replace("\x00", "").strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith(">"):
            if cur_h is not None:
                records.append((cur_h, "".join(cur_seq)))
            cur_h, cur_seq = s, []
        else:
            cur_seq.append(s)
    if cur_h is not None:
        records.append((cur_h, "".join(cur_seq)))
    return records


def _a3m_query_seq(src_a3m: Path) -> str:
    recs = _parse_a3m_records(src_a3m)
    if not recs:
        return ""
    return re.sub(r"[a-z]", "", recs[0][1]).strip().upper()


def _prepare_chain_a3m(
    src_a3m: Path,
    dst_a3m: Path,
    *,
    chain_id: str,
    target_seq: str,
    max_msa_seqs: int = 0,
) -> tuple[Path, bool]:
    """Copy/align a chain `.a3m` for a mutant query (strict length check; never silently corrupt mismatched lengths)."""
    records = _parse_a3m_records(src_a3m)
    if not records:
        raise ValueError(f"Empty .a3m file for chain {chain_id!r}: {src_a3m}")
    q_seq = re.sub(r"[a-z]", "", records[0][1]).strip().upper()
    if "-" in q_seq:
        raise ValueError(f"MSA query row 0 contains gap '-' for chain {chain_id!r}: {src_a3m.name}")
    if len(q_seq) != len(target_seq):
        raise ValueError(
            f"MSA query length mismatch for chain {chain_id!r}: .a3m has {len(q_seq)} aa vs target {len(target_seq)} aa ({src_a3m.name})"
        )
    adapted = q_seq != target_seq
    limit = int(max_msa_seqs) if int(max_msa_seqs or 0) > 0 else len(records)
    raw_src = src_a3m.read_bytes()
    has_dirty = (b"\x00" in raw_src) or any(ln.lstrip().startswith(b"#") for ln in raw_src.splitlines())
    if not adapted and not has_dirty and limit >= len(records):
        return src_a3m.resolve(), False
    dst_a3m.parent.mkdir(parents=True, exist_ok=True)
    out_recs = [(f">{chain_id}", target_seq), *records[1:limit]]
    dst_a3m.write_text("".join(f"{h}\n{sq}\n" for h, sq in out_recs), encoding="utf-8")
    return dst_a3m.resolve(), adapted


def _write_boltz_yaml(
    yaml_p: Path,
    *,
    chains: list[dict[str, Any]],
    ligands: list[dict[str, Any]],
    msa_path: Path | None,
    predict_affinity: bool,
    max_msa_seqs: int = 0,
    msa_work_dir: Path | None = None,
    templates: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    msa_by_id: dict[str, Path] = {}
    msa_by_seq: dict[str, Path] = {}
    all_a3ms: list[Path] = []
    if msa_path is not None:
        if not msa_path.exists():
            raise FileNotFoundError(f"Explicitly provided MSA path does not exist: {msa_path}")
        eff_msa = msa_path
        if eff_msa.is_file() and (eff_msa.suffix.lower() == ".tar" or tarfile.is_tarfile(str(eff_msa))):
            ext_root = (msa_work_dir or yaml_p.parent) / "_msa_tar"
            eff_msa = extract_files_tar(eff_msa, ext_root)
        if eff_msa.is_dir():
            for mf in sorted(eff_msa.rglob("*.a3m")):
                mf_r = mf.resolve()
                all_a3ms.append(mf_r)
                msa_by_id.setdefault(mf.stem, mf_r)
                q_s = _a3m_query_seq(mf_r)
                if q_s:
                    msa_by_seq.setdefault(q_s, mf_r)
        elif eff_msa.is_file():
            mf_r = eff_msa.resolve()
            all_a3ms.append(mf_r)
            msa_by_id[chains[0]["id"]] = mf_r
            q_s = _a3m_query_seq(mf_r)
            if q_s:
                msa_by_seq.setdefault(q_s, mf_r)
    lines = ["version: 1", "sequences:"]
    adapted_chains: list[str] = []
    bound_msas: dict[str, str] = {}
    seq_to_prepared_msa: dict[str, Path] = {}
    for c_idx, ch in enumerate(chains):
        cid = str(ch["id"])
        cseq = str(ch["seq"])
        lines.extend(["  - protein:", f"      id: {cid}", f"      sequence: {cseq}"])
        m_raw = msa_by_id.get(cid) or msa_by_seq.get(cseq)
        if m_raw is None and len(all_a3ms) == 1 and len(chains) == 1:
            m_raw = all_a3ms[0]
        if m_raw is not None:
            if cseq in seq_to_prepared_msa:
                m_use = seq_to_prepared_msa[cseq]
                was_adapted = False
            else:
                m_use, was_adapted = _prepare_chain_a3m(
                    m_raw,
                    (msa_work_dir or yaml_p.parent) / "msa_aligned" / f"{cid}.a3m",
                    chain_id=cid,
                    target_seq=cseq,
                    max_msa_seqs=max_msa_seqs,
                )
                seq_to_prepared_msa[cseq] = m_use
            if was_adapted:
                adapted_chains.append(cid)
            bound_msas[cid] = m_raw.name
            lines.append(f"      msa: {m_use}")
        else:
            lines.append("      msa: empty")
    if msa_path is not None and not bound_msas:
        raise ValueError(
            f"Explicitly provided MSA ({msa_path.name}) matched 0 protein chains (chains={[c['id'] for c in chains]}, files={[p.name for p in all_a3ms]})"
        )
    aff_binder = None
    for idx, lig in enumerate(ligands):
        lid = lig.get("id") or f"L{idx + 1}"
        if aff_binder is None:
            aff_binder = lid
        lines.extend(["  - ligand:", f"      id: {lid}"])
        if lig.get("smiles"):
            lines.append(f"      smiles: {json.dumps(str(lig['smiles']))}")
        elif lig.get("ccd"):
            lines.append(f"      ccd: {lig['ccd']}")
    if templates:
        lines.append("templates:")
        for tpl in templates:
            if isinstance(tpl, dict):
                if tpl.get("cif"):
                    lines.append(f"  - cif: {Path(str(tpl['cif'])).resolve()}")
                elif tpl.get("pdb"):
                    lines.append(f"  - pdb: {Path(str(tpl['pdb'])).resolve()}")
                if tpl.get("chain_id"):
                    lines.append(f"    chain_id: {tpl['chain_id']}")
                if tpl.get("template_id"):
                    lines.append(f"    template_id: {tpl['template_id']}")
    if predict_affinity and aff_binder:
        lines.extend(["properties:", "  - affinity:", f"      binder: {aff_binder}"])
    yaml_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"bound_msas": bound_msas, "adapted_chains": adapted_chains}


def _build_strict_boltz_datamodule(
    *,
    manifest: Any,
    target_dir: Path,
    msa_dir: Path,
    mol_dir: Path,
    constraints_dir: Path | None,
    template_dir: Path | None,
    extra_mols_dir: Path | None,
    override_method: str | None = None,
    affinity: bool = False,
) -> Any:
    """Strict Boltz-2 DataModule closing upstream `inferencev2.py:236,247,259,299` silent `__getitem__(0)` fallback!"""
    import numpy as np
    from torch.utils.data import DataLoader
    from boltz.data import const
    from boltz.data.mol import load_molecules
    from boltz.data.module.inferencev2 import Boltz2InferenceDataModule, PredictionDataset, collate, load_input

    class _StrictPredictionDataset(PredictionDataset):
        def __getitem__(self, idx: int) -> dict[str, Any]:
            record = self.manifest.records[idx]
            input_data = load_input(
                record=record, target_dir=self.target_dir, msa_dir=self.msa_dir,
                constraints_dir=self.constraints_dir, template_dir=self.template_dir,
                extra_mols_dir=self.extra_mols_dir, affinity=self.affinity,
            )
            # Zero silent fallback to self.__getitem__(0): raise on ANY tokenization/cropping/mol/featurization error!
            tokenized = self.tokenizer.tokenize(input_data)
            if self.affinity:
                tokenized = self.cropper.crop(tokenized, max_tokens=256, max_atoms=2048)
            molecules = {}
            molecules.update(self.canonicals)
            molecules.update(input_data.extra_mols)
            mol_names = set(tokenized.tokens["res_name"].tolist()) - set(molecules.keys())
            molecules.update(load_molecules(self.mol_dir, mol_names))
            options = record.inference_options
            pocket_c = None if options is None else options.pocket_constraints
            contact_c = None if options is None else options.contact_constraints
            rng = np.random.default_rng(42)
            features = self.featurizer.process(
                tokenized, molecules=molecules, random=rng, training=False,
                max_atoms=None, max_tokens=None, max_seqs=const.max_msa_seqs,
                pad_to_max_seqs=False, single_sequence_prop=0.0, compute_frames=True,
                inference_pocket_constraints=pocket_c, inference_contact_constraints=contact_c,
                compute_constraint_features=True, override_method=self.override_method,
                compute_affinity=self.affinity,
            )
            features["record"] = record
            return features

    class _StrictBoltz2DataModule(Boltz2InferenceDataModule):
        def predict_dataloader(self) -> DataLoader:
            ds = _StrictPredictionDataset(
                manifest=self.manifest, target_dir=self.target_dir, msa_dir=self.msa_dir,
                mol_dir=self.mol_dir, constraints_dir=self.constraints_dir, template_dir=self.template_dir,
                extra_mols_dir=self.extra_mols_dir, override_method=self.override_method, affinity=self.affinity,
            )
            return DataLoader(ds, batch_size=1, num_workers=0, pin_memory=False, shuffle=False, collate_fn=collate)

    return _StrictBoltz2DataModule(
        manifest=manifest, target_dir=target_dir, msa_dir=msa_dir, mol_dir=mol_dir, num_workers=0,
        constraints_dir=constraints_dir, template_dir=template_dir, extra_mols_dir=extra_mols_dir,
        override_method=override_method, affinity=affinity,
    )


def _run_boltz2_inprocess_items(
    *,
    prepared_items: list[dict[str, Any]],
    samples: int,
    recycling_steps: int,
    sampling_steps: int,
    hroot: Path,
    sroot: Path,
    work_dir: Path,
    out_dir: Path,
    batch_mode: bool,
    ref_structure: Path | None = None,
    max_msa_seqs: int = 0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Single-process Boltz-2 batch/single runner: loads each checkpoint ONCE, strict per-item failure isolation."""
    import warnings
    import torch
    from pytorch_lightning import Trainer, seed_everything
    from rdkit import Chem
    from boltz.data.types import Manifest
    from boltz.data.write.writer import BoltzAffinityWriter, BoltzWriter
    from boltz.main import (
        Boltz2DiffusionParams,
        BoltzProcessedInput,
        BoltzSteeringParams,
        MSAModuleArgs,
        PairformerArgsV2,
        check_inputs,
        process_inputs,
    )
    from boltz.model.models.boltz2 import Boltz2

    warnings.filterwarnings("ignore", ".*that has Tensor Cores.*")
    torch.set_grad_enabled(False)
    torch.set_float32_matmul_precision("highest")
    Chem.SetDefaultPickleProperties(Chem.PropertyPickleOptions.AllProps)
    for k_env in ("CUEQ_DEFAULT_CONFIG", "CUEQ_DISABLE_AOT_TUNING"):
        os.environ.setdefault(k_env, "1")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["WANDB_MODE"] = "disabled"

    cache_dir = hroot / "var/science-data/boltz-cache"
    if not (cache_dir / "boltz2_conf.ckpt").is_file():
        cache_dir = sroot / "data/boltz-cache"
    ccd_path = cache_dir / "ccd.pkl"
    mol_dir = cache_dir / "mols"
    accel = "gpu" if torch.cuda.is_available() else "cpu"

    # Stage 1: Validate & preprocess EACH item independently so malformed item B can NEVER touch item A or C!
    item_states: list[dict[str, Any]] = []
    for it in prepared_items:
        idx, iid = int(it["index"]), str(it["item_id"])
        st_rec: dict[str, Any] = {
            "item_id": iid, "index": idx, "seed": int(it["seed"]),
            "predict_affinity": bool(it.get("predict_affinity")),
            "status": "PENDING", "error": None, "item_work": work_dir / f"item_{idx:06d}",
            "dest_dir": item_out_dir(out_dir, idx) if batch_mode else out_dir,
            "t_start": time.monotonic(), "meta": it,
        }
        if it.get("pre_error"):
            st_rec["status"] = "FAILED"
            st_rec["error"] = str(it["pre_error"])
            item_states.append(st_rec)
            continue
        try:
            _validate_item_inputs(it["chains"], it["ligands"])
            import random as _py_random
            import numpy as _np_pre
            _py_random.seed(int(st_rec["seed"]))
            _np_pre.random.seed(int(st_rec["seed"]) % (2**32 - 1))
            seed_everything(int(st_rec["seed"]), workers=False)
            iw = st_rec["item_work"]
            iw.mkdir(parents=True, exist_ok=True)
            yaml_p = iw / "target.yaml"
            msa_meta = _write_boltz_yaml(
                yaml_p, chains=it["chains"], ligands=it["ligands"],
                msa_path=it.get("msa_path"), predict_affinity=bool(it.get("predict_affinity")),
                max_msa_seqs=int(max_msa_seqs), msa_work_dir=iw, templates=it.get("templates"),
            )
            st_rec["msa_meta"] = msa_meta
            b_res_dir = iw / "boltz_results_target"
            b_res_dir.mkdir(parents=True, exist_ok=True)
            checked = check_inputs(yaml_p)
            # Bind per-item RDKit ETKDG conformer seed so ligand embedding is order-invariant (closes P0-19!)
            from rdkit.Chem import AllChem as _rd_allchem
            _orig_embed = _rd_allchem.EmbedMolecule
            _rd_seed = int(st_rec["seed"]) & 0x7FFFFFFF
            def _seeded_embed(mol: Any, *e_args: Any, **e_kw: Any) -> Any:
                if e_args and hasattr(e_args[0], "randomSeed"):
                    e_args[0].randomSeed = _rd_seed
                elif "params" in e_kw and hasattr(e_kw["params"], "randomSeed"):
                    e_kw["params"].randomSeed = _rd_seed
                return _orig_embed(mol, *e_args, **e_kw)
            _rd_allchem.EmbedMolecule = _seeded_embed
            try:
                eff_max_msa = int(max_msa_seqs) if int(max_msa_seqs or 0) > 0 else 8192
                process_inputs(
                    data=checked, out_dir=b_res_dir, ccd_path=ccd_path, mol_dir=mol_dir,
                    use_msa_server=False, msa_server_url="https://api.colabfold.com", msa_pairing_strategy="greedy",
                    boltz2=True, preprocessing_threads=1, max_msa_seqs=eff_max_msa,
                )
            finally:
                _rd_allchem.EmbedMolecule = _orig_embed
            manifest = Manifest.load(b_res_dir / "processed" / "manifest.json")
            if len(manifest.records) != 1:
                raise RuntimeError(f"Expected 1 processed record for {iid!r}, got {len(manifest.records)}")
            pdir = b_res_dir / "processed"
            processed = BoltzProcessedInput(
                manifest=manifest, targets_dir=pdir / "structures", msa_dir=pdir / "msa",
                constraints_dir=(pdir / "constraints") if (pdir / "constraints").exists() else None,
                template_dir=(pdir / "templates") if (pdir / "templates").exists() else None,
                extra_mols_dir=(pdir / "mols") if (pdir / "mols").exists() else None,
            )
            dm = _build_strict_boltz_datamodule(
                manifest=processed.manifest, target_dir=processed.targets_dir, msa_dir=processed.msa_dir,
                mol_dir=mol_dir, constraints_dir=processed.constraints_dir, template_dir=processed.template_dir,
                extra_mols_dir=processed.extra_mols_dir, override_method=None, affinity=False,
            )
            # Pre-flight strict featurization check AND keep batch for Stage 2 (zero redundant featurization!)
            st_rec["batch"] = next(iter(dm.predict_dataloader()))
            st_rec["b_res_dir"] = b_res_dir
            st_rec["processed"] = processed
        except Exception as exc:
            st_rec["status"] = "FAILED"
            st_rec["error"] = f"{type(exc).__name__}: {exc}"
        item_states.append(st_rec)

    valid_states = [s for s in item_states if s["status"] == "PENDING"]
    diffusion_params = Boltz2DiffusionParams()
    diffusion_params.step_scale = 1.5
    pairformer_args = PairformerArgsV2()
    msa_args = MSAModuleArgs(subsample_msa=True, num_subsampled_msa=1024, use_paired_feature=True)

    conf_ckpt_loads = 0
    aff_ckpt_loads = 0
    ckpt_load_s = 0.0
    t_inf_start = time.monotonic()

    def _move_to_dev(obj: Any, dev: Any) -> Any:
        if isinstance(obj, torch.Tensor):
            return obj.to(dev, non_blocking=(accel == "gpu"))
        if isinstance(obj, dict):
            return {k: _move_to_dev(v, dev) for k, v in obj.items()}
        if isinstance(obj, list):
            return [_move_to_dev(v, dev) for v in obj]
        if isinstance(obj, tuple):
            return tuple(_move_to_dev(v, dev) for v in obj)
        return obj

    # Stage 2: Load `boltz2_conf.ckpt` ONCE, keep resident on GPU, zero per-item Trainer rebuild!
    used_kernels = False
    if valid_states:
        t_ld = time.monotonic()
        predict_args = {
            "recycling_steps": int(recycling_steps), "sampling_steps": int(sampling_steps),
            "diffusion_samples": int(samples), "max_parallel_samples": None,
            "write_confidence_summary": True, "write_full_pae": False, "write_full_pde": False,
        }
        steering_args = BoltzSteeringParams()
        steering_args.fk_steering = False
        steering_args.physical_guidance_update = False
        device = torch.device("cuda" if accel == "gpu" else "cpu")
        sm_ok = (accel == "gpu") and (torch.cuda.get_device_properties(device).major >= 8)
        want_kernels = sm_ok and os.environ.get("GX_BOLTZ_NO_KERNELS") != "1"
        def _load_conf(use_k: bool) -> Any:
            m = Boltz2.load_from_checkpoint(
                cache_dir / "boltz2_conf.ckpt", strict=True, predict_args=predict_args, map_location="cpu",
                diffusion_process_args=asdict(diffusion_params), ema=False, use_kernels=use_k,
                pairformer_args=asdict(pairformer_args), msa_args=asdict(msa_args),
                steering_args=asdict(steering_args),
            )
            m.eval()
            return m.to(device)
        try:
            conf_model = _load_conf(want_kernels)
            used_kernels = want_kernels
        except Exception:
            conf_model = _load_conf(False)
            used_kernels = False
        conf_ckpt_loads = 1
        ckpt_load_s += time.monotonic() - t_ld

        for st_rec in valid_states:
            t_item = time.monotonic()
            gpu_batch: Any = None
            pred: Any = None
            try:
                seed_everything(int(st_rec["seed"]), workers=False)
                pred_dir_root = st_rec["b_res_dir"] / "predictions"
                writer = BoltzWriter(
                    data_dir=st_rec["processed"].targets_dir, output_dir=pred_dir_root,
                    output_format="mmcif", boltz2=True, write_embeddings=False,
                )
                gpu_batch = _move_to_dev(st_rec.pop("batch"), device)
                amp_ctx = torch.autocast("cuda", dtype=torch.bfloat16) if accel == "gpu" else contextlib.nullcontext()
                try:
                    with torch.inference_mode(), amp_ctx:
                        pred = conf_model.predict_step(gpu_batch, 0)
                    if used_kernels and (not isinstance(pred, dict) or pred.get("exception")):
                        conf_model.use_kernels = False
                        used_kernels = False
                        torch.cuda.empty_cache()
                        seed_everything(int(st_rec["seed"]), workers=False)
                        with torch.inference_mode(), amp_ctx:
                            pred = conf_model.predict_step(gpu_batch, 0)
                except Exception as k_exc:
                    is_oom = "out of memory" in str(k_exc).lower()
                    if used_kernels and not is_oom:
                        conf_model.use_kernels = False
                        used_kernels = False
                        if accel == "gpu":
                            torch.cuda.empty_cache()
                        seed_everything(int(st_rec["seed"]), workers=False)
                        with torch.inference_mode(), amp_ctx:
                            pred = conf_model.predict_step(gpu_batch, 0)
                    else:
                        raise
                if not isinstance(pred, dict) or pred.get("exception"):
                    raise RuntimeError("Boltz-2 predict_step failed (OOM or runtime exception)")
                writer.write_on_batch_end(None, conf_model, pred, [0], gpu_batch, 0, 0)
                pred_dir = pred_dir_root / "target"
                def _cif_rank(p: Path) -> tuple[int, str]:
                    m_r = re.search(r"(\d+)$", p.stem)
                    return (int(m_r.group(1)) if m_r else 10**9, p.name)
                cifs = sorted(pred_dir.glob("target_model_*.cif"), key=_cif_rank) or sorted(pred_dir_root.rglob("*.cif"), key=_cif_rank)
                if not cifs:
                    raise RuntimeError("Boltz-2 produced no mmCIF output")
                dest = st_rec["dest_dir"]
                shutil.copy2(cifs[0], dest / "rank_0.cif")
                for c_idx, cf in enumerate(cifs[1:], start=1):
                    shutil.copy2(cf, dest / f"rank_{c_idx}.cif")
                conf_doc: dict[str, Any] = {}
                conf_files = sorted(pred_dir.glob("confidence_*.json"))
                if conf_files:
                    conf_doc = json.loads(conf_files[0].read_text(encoding="utf-8"))
                    shutil.copy2(conf_files[0], dest / "confidence.json")
                st_rec["conf_doc"] = conf_doc
                st_rec["n_models"] = len(cifs)
                st_rec["status"] = "SUCCEEDED"
                st_rec["elapsed_s"] = round(time.monotonic() - t_item, 3)
            except Exception as exc:
                st_rec["status"] = "FAILED"
                st_rec["error"] = f"{type(exc).__name__}: {exc}"
                st_rec["elapsed_s"] = round(time.monotonic() - t_item, 3)
                if accel == "gpu":
                    torch.cuda.empty_cache()
            finally:
                pred = None
                gpu_batch = None
                st_rec.pop("batch", None)

        del conf_model
        if accel == "gpu":
            torch.cuda.empty_cache()

    # Stage 3: Load `boltz2_aff.ckpt` ONCE if >=1 succeeded items requested affinity!
    # Fail closed if predict_affinity=True was requested on an item with no eligible affinity manifest record (closes P0-18!)
    for st_rec in item_states:
        if st_rec["status"] == "SUCCEEDED" and st_rec.get("predict_affinity") and not any(r.affinity for r in st_rec["processed"].manifest.records):
            st_rec["status"] = "FAILED"
            st_rec["error"] = "AffinityError: predict_affinity=True requested but no eligible ligand affinity record was produced in manifest"
    aff_states = [s for s in item_states if s["status"] == "SUCCEEDED" and s.get("predict_affinity")]
    if aff_states:
        t_ld2 = time.monotonic()
        predict_aff_args = {
            "recycling_steps": 5, "sampling_steps": 200, "diffusion_samples": 3, "max_parallel_samples": 1,
            "write_confidence_summary": False, "write_full_pae": False, "write_full_pde": False,
        }
        steering_aff = BoltzSteeringParams()
        steering_aff.fk_steering = False
        steering_aff.physical_guidance_update = False
        steering_aff.contact_guidance_update = False
        aff_model = Boltz2.load_from_checkpoint(
            cache_dir / "boltz2_aff.ckpt", strict=True, predict_args=predict_aff_args, map_location="cpu",
            diffusion_process_args=asdict(diffusion_params), ema=False,
            pairformer_args=asdict(pairformer_args), msa_args=asdict(msa_args),
            steering_args=asdict(steering_aff), affinity_mw_correction=False,
        )
        aff_model.eval()
        aff_ckpt_loads = 1
        ckpt_load_s += time.monotonic() - t_ld2

        for st_rec in aff_states:
            t_aff = time.monotonic()
            try:
                seed_everything(int(st_rec["seed"]), workers=False)
                pred_dir_root = st_rec["b_res_dir"] / "predictions"
                awriter = BoltzAffinityWriter(data_dir=st_rec["processed"].targets_dir, output_dir=pred_dir_root)
                adm = _build_strict_boltz_datamodule(
                    manifest=st_rec["processed"].manifest, target_dir=pred_dir_root, msa_dir=st_rec["processed"].msa_dir,
                    mol_dir=mol_dir, constraints_dir=st_rec["processed"].constraints_dir,
                    template_dir=st_rec["processed"].template_dir, extra_mols_dir=st_rec["processed"].extra_mols_dir,
                    override_method="other", affinity=True,
                )
                atrainer = Trainer(
                    default_root_dir=st_rec["b_res_dir"], strategy="auto", callbacks=[awriter],
                    accelerator=accel, devices=1, precision="bf16-mixed" if accel == "gpu" else 32,
                    logger=False, enable_progress_bar=False, enable_model_summary=False,
                )
                atrainer.predict(aff_model, datamodule=adm, return_predictions=False)
                aff_files = sorted((pred_dir_root / "target").glob("affinity_*.json"))
                if not aff_files:
                    raise RuntimeError("Boltz-2 affinity head produced no affinity_*.json (possible OOM or internal Boltz skip)")
                aff_doc = json.loads(aff_files[0].read_text(encoding="utf-8"))
                av = aff_doc.get("affinity_pred_value")
                ap = aff_doc.get("affinity_probability_binary")
                if not isinstance(av, (int, float)) or isinstance(av, bool) or not math.isfinite(float(av)):
                    raise RuntimeError(f"Boltz-2 affinity output missing finite affinity_pred_value: {aff_doc!r}")
                if ap is not None and (not isinstance(ap, (int, float)) or isinstance(ap, bool) or not math.isfinite(float(ap))):
                    raise RuntimeError(f"Boltz-2 affinity output has non-finite affinity_probability_binary: {aff_doc!r}")
                shutil.copy2(aff_files[0], st_rec["dest_dir"] / "affinity.json")
                st_rec["aff_doc"] = aff_doc
                st_rec["elapsed_s"] = round(float(st_rec.get("elapsed_s") or 0.0) + (time.monotonic() - t_aff), 3)
            except Exception as exc:
                st_rec["status"] = "FAILED"
                st_rec["error"] = f"AffinityError({type(exc).__name__}): {exc}"
                if accel == "gpu":
                    torch.cuda.empty_cache()

        del aff_model
        if accel == "gpu":
            torch.cuda.empty_cache()

    inference_s = round(max(0.0, (time.monotonic() - t_inf_start) - ckpt_load_s), 2)
    records: list[dict[str, Any]] = []
    first_cif_item: str | None = None
    for st_rec in item_states:
        if st_rec["status"] == "SUCCEEDED":
            conf_doc = st_rec.get("conf_doc") or {}
            aff_doc = st_rec.get("aff_doc") or {}
            metrics: dict[str, Any] = {}
            for k in ("confidence_score", "ptm", "iptm", "complex_plddt", "complex_iplddt", "complex_pde"):
                v_c = conf_doc.get(k)
                if isinstance(v_c, (int, float)) and not isinstance(v_c, bool) and math.isfinite(float(v_c)):
                    metrics[k] = round(float(v_c), 4)
            v_av = aff_doc.get("affinity_pred_value")
            if isinstance(v_av, (int, float)) and not isinstance(v_av, bool) and math.isfinite(float(v_av)):
                metrics["affinity_log10_uM"] = round(float(v_av), 4)
            v_ap = aff_doc.get("affinity_probability_binary")
            if isinstance(v_ap, (int, float)) and not isinstance(v_ap, bool) and math.isfinite(float(v_ap)):
                metrics["affinity_prob"] = round(float(v_ap), 4)
            rank0_cif = st_rec["dest_dir"] / "rank_0.cif"
            if ref_structure is not None and rank0_cif.is_file():
                sc_rmsd = _compute_ca_rmsd(rank0_cif, ref_structure)
                if sc_rmsd is not None:
                    metrics["sc_rmsd_A"] = sc_rmsd
            if batch_mode and first_cif_item is None and rank0_cif.is_file():
                shutil.copy2(rank0_cif, out_dir / "rank_0.cif")
                first_cif_item = st_rec["item_id"]
            msa_meta = st_rec.get("msa_meta") or {}
            records.append({
                "item_id": st_rec["item_id"], "index": st_rec["index"], "status": "SUCCEEDED",
                "seed": st_rec["seed"], "item_dir": f"items/{st_rec['index']:06d}" if batch_mode else ".",
                "elapsed_s": st_rec.get("elapsed_s", 0.0), "n_models": st_rec.get("n_models", 1),
                **({"msa_bound_chains": sorted(msa_meta["bound_msas"])} if msa_meta.get("bound_msas") else {}),
                **({"msa_adapted_chains": list(msa_meta["adapted_chains"])} if msa_meta.get("adapted_chains") else {}),
                "metrics": metrics, "confidence": conf_doc, "affinity": aff_doc,
            })
        else:
            records.append({
                "item_id": st_rec["item_id"], "index": st_rec["index"], "status": "FAILED",
                "seed": st_rec["seed"], "item_dir": f"items/{st_rec['index']:06d}" if batch_mode else ".",
                "elapsed_s": st_rec.get("elapsed_s", 0.0), "error": st_rec.get("error") or "unknown error",
            })

    fold_warnings: list[str] = []
    rec_by_idx = {int(st["index"]): st for st in item_states}
    for r in records:
        if r.get("status") != "SUCCEEDED":
            continue
        rm = r.get("metrics") or {}
        it_meta = (rec_by_idx.get(int(r["index"])) or {}).get("meta") or {}
        is_multimer = (len(it_meta.get("chains") or ()) + len(it_meta.get("ligands") or ())) >= 2
        if is_multimer and isinstance(rm.get("iptm"), (int, float)) and float(rm["iptm"]) < 0.6:
            fold_warnings.append(f"{r['item_id']}: low interface confidence ipTM={float(rm['iptm']):.3f}")
        if isinstance(rm.get("sc_rmsd_A"), (int, float)) and float(rm["sc_rmsd_A"]) > 2.5:
            fold_warnings.append(f"{r['item_id']}: high backbone drift sc_rmsd_A={float(rm['sc_rmsd_A']):.2f} A")

    telemetry = {
        "backend": "boltz2",
        "warm_state": "warm_verified",
        "used_kernels": bool(used_kernels),
        "conf_ckpt_loads": conf_ckpt_loads,
        "aff_ckpt_loads": aff_ckpt_loads,
        "ckpt_load_s": round(ckpt_load_s, 2),
        "inference_s": inference_s,
        **({"warnings": fold_warnings[:6]} if fold_warnings else {}),
        **({"representative_rank0_item_id": first_cif_item} if first_cif_item else {}),
    }
    return records, telemetry


def _run_protenix(
    *,
    chains: list[dict[str, Any]],
    ligands: list[dict[str, Any]],
    seed: int,
    samples: int,
    recycling_steps: int,
    sampling_steps: int,
    sroot: Path,
    work_dir: Path,
    out_dir: Path,
) -> dict[str, Any]:
    px_bin = sroot / "conda/envs/gx-protenix/bin/protenix"
    px_root = sroot / "GX-harness/models/protenix"
    seqs: list[dict[str, Any]] = [{"proteinChain": {"sequence": ch["seq"], "count": 1}} for ch in chains]
    for lig in ligands:
        if lig.get("smiles"):
            seqs.append({"ligand": {"ligand": str(lig["smiles"]), "count": 1}})
        elif lig.get("ccd"):
            seqs.append({"ligand": {"ligand": f"CCD_{lig['ccd']}", "count": 1}})
    in_json = work_dir / "protenix_input.json"
    in_json.write_text(json.dumps([{"name": "target", "sequences": seqs}], indent=2), encoding="utf-8")
    px_out = work_dir / "protenix_out"
    env = {**os.environ, "PROTENIX_DATA_ROOT_DIR": str(px_root), "LAYERNORM_TYPE": "torch"}
    cmd = [
        str(px_bin), "pred", "-i", str(in_json), "-o", str(px_out),
        "-n", "protenix_base_20250630_v1.0.0", "-s", str(int(seed)), "-e", str(int(samples)),
        "-c", str(int(recycling_steps)), "-p", str(int(sampling_steps)), "--use_msa", "false",
    ]
    t0 = time.monotonic()
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
    elapsed = time.monotonic() - t0
    if proc.returncode != 0:
        raise RuntimeError(f"Protenix failed (rc={proc.returncode}):\n{proc.stderr[-2000:]}\n{proc.stdout[-1000:]}")
    cifs = sorted(px_out.rglob("*.cif"))
    if not cifs:
        raise RuntimeError(f"Protenix produced no mmCIF output under {px_out}")
    shutil.copy2(cifs[0], out_dir / "rank_0.cif")
    conf_doc: dict[str, Any] = {}
    sjs = sorted(px_out.rglob("*summary_confidence*.json"))
    if sjs:
        conf_doc = json.loads(sjs[0].read_text(encoding="utf-8"))
        shutil.copy2(sjs[0], out_dir / "confidence.json")
    gx_metrics: dict[str, Any] = {"elapsed_s": round(elapsed, 2)}
    for k in ("ranking_score", "ptm", "iptm", "plddt"):
        if isinstance(conf_doc.get(k), (int, float)):
            gx_metrics[k] = round(float(conf_doc[k]), 4)
    return {"backend": "protenix", "elapsed_s": round(elapsed, 2), "confidence": conf_doc, "gx_metrics": gx_metrics, "n_models": len(cifs)}


def _clone_chains(chains: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: (dict(v) if isinstance(v, dict) else v) for k, v in c.items()} for c in chains]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", type=Path, default=None)
    ap.add_argument("--fasta", type=Path, default=None)
    ap.add_argument("--spec", type=Path, default=None)
    ap.add_argument("--msa", type=Path, default=None)
    ap.add_argument("--batch", type=Path, default=None)
    ap.add_argument("--backend", default="boltz2", choices=("boltz2", "protenix"))
    ap.add_argument("--ligand-smiles", default="")
    ap.add_argument("--mutations", default="")
    ap.add_argument("--predict-affinity", type=int, default=0)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--samples", type=int, default=1)
    ap.add_argument("--recycling-steps", type=int, default=3)
    ap.add_argument("--sampling-steps", type=int, default=50)
    ap.add_argument("--max-msa-seqs", type=int, default=0)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    t0_all = time.monotonic()
    args.out.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix="gxfold_", dir="/tmp"))
    hroot = _harness_root()
    sroot = _science_root(hroot)

    try:
        base_chains: list[dict[str, Any]] = []
        base_ligands: list[dict[str, Any]] = []
        base_templates: list[dict[str, Any]] = []
        base_muts = str(args.mutations or "").strip()
        if args.spec and args.spec.is_file():
            sdoc = json.loads(args.spec.read_text(encoding="utf-8"))
            for c in sdoc.get("chains") or ():
                base_chains.append({"id": str(c.get("id") or chr(65 + len(base_chains))), "seq": str(c["seq"]).strip().upper(), "type": str(c.get("type") or "protein")})
            for l in sdoc.get("ligands") or ():
                base_ligands.append(dict(l))
            for t in sdoc.get("templates") or ():
                if isinstance(t, dict):
                    base_templates.append(dict(t))
            if not base_muts and sdoc.get("mutations"):
                mval = sdoc["mutations"]
                base_muts = "+".join(mval) if isinstance(mval, list) else str(mval)
        if not base_chains and args.fasta and args.fasta.is_file():
            base_chains = _parse_fasta(args.fasta)
        if not base_chains and args.structure and args.structure.is_file():
            base_chains = _extract_chains_from_structure(args.structure)
        if args.ligand_smiles.strip():
            base_ligands.append({"id": f"L{len(base_ligands) + 1}", "smiles": args.ligand_smiles.strip()})

        # Batch-warm mode (`--batch`)
        if args.batch and args.batch.is_file():
            if args.backend != "boltz2":
                raise ValueError("Batch-warm mode currently supports backend='boltz2'")
            raw_items = parse_batch_manifest(args.batch, extract_dir=work_dir / "batch_in")
            prepared: list[dict[str, Any]] = []
            msa_fp_cache: dict[str, str] = {}
            for it in raw_items:
                idx, iid = int(it["_index"]), str(it["item_id"])
                it_chains = _clone_chains(base_chains)
                it_ligs = [dict(l) for l in base_ligands]
                pre_err: str | None = None
                applied_m: list[str] = []
                raw_it_mut = it.get("mutations")
                it_mut_s = "+".join(str(x).strip() for x in raw_it_mut if str(x).strip()) if isinstance(raw_it_mut, list) else str(raw_it_mut or "").strip()
                has_explicit_seq = False
                try:
                    if isinstance(it.get("chains"), list) and it["chains"]:
                        it_chains = [{"id": str(c.get("id") or (chr(65 + i) if i < 26 else f"C{i}")), "seq": str(c["seq"]).strip().upper(), "type": str(c.get("type") or "protein")} for i, c in enumerate(it["chains"])]
                        has_explicit_seq = True
                    elif isinstance(it.get("fasta"), str) and it["fasta"].strip():
                        it_chains = _parse_fasta_text(it["fasta"])
                        has_explicit_seq = True
                    if isinstance(it.get("ligands"), list):
                        it_ligs = [dict(l) for l in it["ligands"]]
                    if it.get("ligand_smiles"):
                        it_ligs.append({"id": f"L{len(it_ligs) + 1}", "smiles": str(it["ligand_smiles"]).strip()})
                    # Authoritative upstream chains/FASTA (e.g. bio-design@1 designs_batch.json) already contain mutations!
                    # Never re-apply item['mutations'] onto explicit sequences; preserve it as descriptive provenance instead.
                    if has_explicit_seq:
                        if base_muts:
                            applied_m = _apply_mutations(it_chains, base_muts)
                        elif it_mut_s and it_mut_s.upper() != "WT":
                            applied_m = [t for t in re.split(r"[+/,;\s]+", it_mut_s) if t]
                    else:
                        mut_s = it_mut_s or base_muts
                        if mut_s:
                            applied_m = _apply_mutations(it_chains, mut_s)
                except Exception as exc:
                    pre_err = f"{type(exc).__name__}: {exc}"
                pred_aff = bool(it.get("predict_affinity") if it.get("predict_affinity") is not None else args.predict_affinity)
                it_msa = Path(str(it["msa_path"])) if it.get("msa_path") else args.msa
                msa_fp = ""
                if it_msa is not None:
                    msa_k = str(it_msa)
                    if msa_k in msa_fp_cache:
                        msa_fp = msa_fp_cache[msa_k]
                    elif it_msa.is_file():
                        msa_fp = hashlib.sha256(it_msa.read_bytes()).hexdigest()[:16]
                        msa_fp_cache[msa_k] = msa_fp
                    elif it_msa.is_dir():
                        a3m_list = sorted(it_msa.rglob("*.a3m"))
                        if a3m_list:
                            msa_fp = hashlib.sha256(
                                ",".join(f"{p.name}:{hashlib.sha256(p.read_bytes()).hexdigest()[:12]}" for p in a3m_list).encode("utf-8")
                            ).hexdigest()[:16]
                            msa_fp_cache[msa_k] = msa_fp
                it_templates = list(it["templates"]) if isinstance(it.get("templates"), list) else list(base_templates)
                canon_pay = {
                    "chains": [{"id": c["id"], "seq": c["seq"]} for c in it_chains],
                    "ligands": it_ligs, "predict_affinity": pred_aff,
                    "samples": int(args.samples), "recycling_steps": int(args.recycling_steps), "sampling_steps": int(args.sampling_steps),
                    **({"msa_fp": msa_fp} if msa_fp else {}),
                    **({"max_msa_seqs": int(args.max_msa_seqs)} if int(args.max_msa_seqs or 0) > 0 else {}),
                }
                it_seed = derive_item_seed(args.seed, iid, canon_pay)
                prepared.append({
                    "item_id": iid, "index": idx, "seed": it_seed, "chains": it_chains, "ligands": it_ligs,
                    "applied_mutations": applied_m, "msa_path": it_msa, "templates": it_templates, "predict_affinity": pred_aff, "pre_error": pre_err,
                })
            ref_struct = args.structure if (args.structure and args.structure.is_file()) else None
            recs, telem = _run_boltz2_inprocess_items(
                prepared_items=prepared, samples=args.samples, recycling_steps=args.recycling_steps,
                sampling_steps=args.sampling_steps, hroot=hroot, sroot=sroot, work_dir=work_dir,
                out_dir=args.out, batch_mode=True, ref_structure=ref_struct, max_msa_seqs=int(args.max_msa_seqs or 0),
            )
            prep_by_idx = {int(p["index"]): p for p in prepared}
            tar_items: list[dict[str, Any]] = []
            tar_files: dict[str, Path] = {}
            for r in recs:
                if r.get("status") != "SUCCEEDED":
                    continue
                r_idx = int(r["index"])
                rel_cif = f"items/{r_idx:06d}/rank_0.cif"
                cif_p = args.out / rel_cif
                if not cif_p.is_file():
                    continue
                tar_files[rel_cif] = cif_p
                p_meta = prep_by_idx.get(r_idx) or {}
                tar_items.append({
                    "item_id": r["item_id"],
                    "structure_path": rel_cif,
                    "chains": [{"id": c["id"], "seq": c["seq"], "type": c.get("type", "protein")} for c in (p_meta.get("chains") or ())],
                    **({"mutations": p_meta["applied_mutations"]} if p_meta.get("applied_mutations") else {}),
                    "metrics": dict(r.get("metrics") or {}),
                })
            folded_tar_name: str | None = None
            if tar_items:
                write_batch_tar(args.out / "folded_batch.tar", tar_items, files=tar_files, producer="bio-fold@1")
                folded_tar_name = "folded_batch.tar"
            compact_recs = [{k: v for k, v in r.items() if k not in ("confidence", "affinity")} for r in recs]
            summary = write_batch_outputs(
                args.out, method="bio-fold@1", protocol="boltz2_batch",
                warm_state=telem["warm_state"], records=compact_recs,
                extra_summary={
                    **telem,
                    **({"folded_batch_tar": folded_tar_name} if folded_tar_name else {}),
                    "elapsed_s": round(time.monotonic() - t0_all, 2),
                    "gx_metrics": {
                        "conf_ckpt_loads": telem["conf_ckpt_loads"],
                        "aff_ckpt_loads": telem["aff_ckpt_loads"],
                        "ckpt_load_s": telem["ckpt_load_s"],
                        "elapsed_s": round(time.monotonic() - t0_all, 2),
                    },
                },
            )
            if summary["n_succeeded"] == 0:
                raise SystemExit(1)
            return

        # Single-item mode (100% backward compatible!)
        if not base_chains:
            raise ValueError("Provide at least one protein via --fasta, --structure, or --spec")
        applied_muts = _apply_mutations(base_chains, base_muts)
        if args.backend == "boltz2":
            ref_struct = args.structure if (args.structure and args.structure.is_file()) else None
            recs, telem = _run_boltz2_inprocess_items(
                prepared_items=[{
                    "item_id": "target", "index": 0, "seed": int(args.seed),
                    "chains": base_chains, "ligands": base_ligands, "msa_path": args.msa, "templates": base_templates,
                    "predict_affinity": bool(args.predict_affinity), "pre_error": None,
                }],
                samples=args.samples, recycling_steps=args.recycling_steps, sampling_steps=args.sampling_steps,
                hroot=hroot, sroot=sroot, work_dir=work_dir, out_dir=args.out, batch_mode=False,
                ref_structure=ref_struct, max_msa_seqs=int(args.max_msa_seqs or 0),
            )
            r0 = recs[0]
            if r0["status"] != "SUCCEEDED":
                raise RuntimeError(f"Boltz-2 failed: {r0.get('error')}")
            res = {
                "backend": "boltz2", "elapsed_s": round(time.monotonic() - t0_all, 2),
                "used_kernels": telem.get("used_kernels", False),
                **({"msa_bound_chains": r0["msa_bound_chains"]} if r0.get("msa_bound_chains") else {}),
                **({"msa_adapted_chains": r0["msa_adapted_chains"]} if r0.get("msa_adapted_chains") else {}),
                **({"warnings": telem["warnings"]} if telem.get("warnings") else {}),
                "confidence": r0.get("confidence") or {}, "affinity": r0.get("affinity") or {},
                "gx_metrics": {**(r0.get("metrics") or {}), "elapsed_s": round(time.monotonic() - t0_all, 2)},
                "n_models": r0.get("n_models", 1), "conf_ckpt_loads": telem["conf_ckpt_loads"],
                "aff_ckpt_loads": telem["aff_ckpt_loads"],
            }
        else:
            res = _run_protenix(
                chains=base_chains, ligands=base_ligands, seed=args.seed, samples=args.samples,
                recycling_steps=args.recycling_steps, sampling_steps=args.sampling_steps,
                sroot=sroot, work_dir=work_dir, out_dir=args.out,
            )
        summary = {
            "schema": "bio.fold_summary/1", "method": "bio-fold@1",
            "chains": [{"id": c["id"], "length": len(c["seq"])} for c in base_chains],
            "ligands": base_ligands, "applied_mutations": applied_muts, "seed": args.seed, **res,
        }
        (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
