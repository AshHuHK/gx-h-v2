#!/usr/bin/env python3
"""ColabDesign / AfCycDesign cyclic macrocycle generator (colabdesign-macrocycle-design@1).

Implements AfCycDesign (Rettie/Bhagat/Ovchinnikov, PMC12095755) & ColabDesign cyclic-binder
backpropagation strictly offline inside ``colabdesign`` using all 10 SHA-256-verified AF2 weights:
1. ``cyclic_binder_hallucination``: de novo cyclic peptide binder hallucination (6-24 aa) against a
   fixed receptor 3D template + optional TargetSpec hotspots, injecting cyclic relative-position
   offset ONLY on the binder slice ``[T:, T:]`` while holding the receptor strictly linear & immutable
   (0 receptor mutations verified!). Anti-collapse defaults: ``design_mode='pssm_semigreedy'``,
   ``soft_iters <= 75`` (configurable), ``rm_aa='C'``.
2. ``cyclic_monomer_hallucination``: AfCycDesign de novo cyclic monomer hallucination with optional
   ``linear_priming_iters`` linear warm-up before activating cyclic offset (prevents early poly-Ala /
   collapsed-ring traps!).
3. ``cyclic_fixbb_redesign``: fixed-backbone cyclic sequence redesign (locks receptor chain if complex!).

Emits strict Draft 2020-12 ``gx.candidate_cohort/4`` (``stage: 'generation'``), ``best-design.cif``,
``best-design.pdb`` (ready for ``rosetta-macrocycle-bridge@1``), ``design-report.json``,
``sequences.fasta``, and ``upstream-run.log``.
Records ``produced_by.model_identity.weight_family`` so downstream ``af2-macrocycle-cofold-eval@1``
automatically enforces cross-weight holdout & flags anti-circular-validation!
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import datetime as dt
import functools
import gzip
import hashlib
import io
import json
import math
import os
import re
import sys
import tempfile
import time
import types
from pathlib import Path
from typing import Any

os.environ.setdefault("XLA_PYTHON_CLIENT_PREALLOCATE", "false")
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")
os.environ.setdefault("MPLBACKEND", "Agg")
os.environ.setdefault("NUMPY_MADVISE_HUGEPAGE", "0")

import numpy as np

CAPABILITY = "colabdesign-macrocycle-design@1"
ENV_ID = "colabdesign"

AF2_WEIGHTS: dict[str, tuple[str, int]] = {
    "params_model_1_ptm.npz": ("5e564f79af5bcd54ccef6e2a6bb0ff01015d01650ebc41d4575e35f0de9ecc84", 373103340),
    "params_model_2_ptm.npz": ("23645d9a82c4af2ed54cd48a7b3c1c2575dc6aa9fe931adb4d7203ca5f0dc398", 373103340),
    "params_model_3_ptm.npz": ("b53a724294cdd46a45d530b306bced8e429ffee74a4f9a2a897551b30966c415", 371746284),
    "params_model_4_ptm.npz": ("07d0e285ad1406ce3d91a2f6633a8ce9ee99155a53d24ee7783f8fd1e89f5d3a", 371746284),
    "params_model_5_ptm.npz": ("2f8d0bd193e7d6e837958ba92acdc3f02b23b61bf841fa043fc076ee0e1996a5", 371746284),
    "params_model_1_multimer_v3.npz": ("611da8fc7478928f68de12e8b226260ef1f4ce62bcc29b008572e52f4f212959", 373043148),
    "params_model_2_multimer_v3.npz": ("51362b0844382ae0f5720c59b81dd13a43eea40fbf9995dd2573bdab88865378", 373043148),
    "params_model_3_multimer_v3.npz": ("46d9bcad288edc7ad5a6362ee8e5f84307a69712e00e6c36b1ef9daf96ebc9ce", 373043148),
    "params_model_4_multimer_v3.npz": ("59bdabd2d69c07fe26b37882d544acbd1b9f89f196828f4220da49e0610b572c", 373043148),
    "params_model_5_multimer_v3.npz": ("917742be5a105d6b80f13f1f13f20459f27ec3fdcd34ea088b359f4502d6177f", 373043148),
}

AMIDE_AF2_RANGE = (1.15, 1.80)
CA_C_N_RANGE = (80.0, 165.0)
C_N_CA_RANGE = (80.0, 180.0)
O_C_N_RANGE = (80.0, 165.0)
MIN_CA_CA = 2.2
DEFAULT_CLASH_CUTOFF = 2.0

L_AA3 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
}
AA1_TO_3 = {v: k for k, v in L_AA3.items()}
TOLERATED_MOD = {"MSE": "M", "SEC": "C", "PYL": "K"}
WATER_RES = frozenset({"HOH", "DOD", "WAT", "H2O"})
PRIMARY_ALTLOCS = frozenset({"", ".", "?", "A", "1"})


class Refused(Exception):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _bool(val: str) -> bool:
    low = str(val).strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise Refused(f"Expected boolean string 'true' or 'false', got {val!r}")


def open_text(path: Path):
    if path.suffix.lower() == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("rt", encoding="utf-8", errors="replace")


def duval_least_rotation(seq: str) -> str:
    if not seq:
        return seq
    n = len(seq)
    doubled = seq + seq
    i, j, k = 0, 1, 0
    while i < n and j < n and k < n:
        a, b = doubled[i + k], doubled[j + k]
        if a == b:
            k += 1
        elif a > b:
            i += k + 1
            if i == j:
                i += 1
            k = 0
        else:
            j += k + 1
            if j == i:
                j += 1
            k = 0
    start = min(i, j)
    return doubled[start:start + n]


def make_cyclic_offset_matrix(n: int) -> np.ndarray:
    idx = np.arange(n, dtype=np.int32)
    raw = idx[:, None] - idx[None, :]
    half = n // 2
    cyc = np.where(raw > half, raw - n, raw)
    cyc = np.where(cyc < -half, cyc + n, cyc)
    return cyc.astype(np.int32)


def _to_int(v: str | None) -> int | None:
    if v is None or v in ("", ".", "?"):
        return None
    try:
        return int(v)
    except ValueError:
        return None


def _cl(v: str | None, d: str = "") -> str:
    return d if v is None or v in (".", "?") else v


def is_hydrogen(element: str, atom_name: str) -> bool:
    el = element.strip().upper()
    if el in ("H", "D"):
        return True
    if el:
        return False
    return atom_name.strip().upper().lstrip("0123456789").startswith("H")


def tokenize_mmcif(text: str) -> list[str]:
    tokens: list[str] = []
    lines = text.splitlines()
    n, i = len(lines), 0
    while i < n:
        line = lines[i]
        if line.startswith(";"):
            buf = [line[1:]]
            i += 1
            while i < n and not lines[i].startswith(";"):
                buf.append(lines[i])
                i += 1
            tokens.append("\n".join(buf))
            i += 1
            continue
        length, pos = len(line), 0
        while pos < length:
            while pos < length and line[pos] in " \t\r":
                pos += 1
            if pos >= length or line[pos] == "#":
                break
            ch = line[pos]
            if ch in ("'", '"'):
                quote = ch
                pos += 1
                start = pos
                while pos < length:
                    if line[pos] == quote and (pos + 1 == length or line[pos + 1] in " \t\r"):
                        break
                    pos += 1
                tokens.append(line[start:pos])
                pos += 1
            else:
                start = pos
                while pos < length and line[pos] not in " \t\r":
                    pos += 1
                tokens.append(line[start:pos])
        i += 1
    return tokens


def parse_structure_chains(path: Path) -> dict[str, list[dict[str, Any]]]:
    with open_text(path) as fh:
        text = fh.read()
    is_cif = path.name.lower().endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")) or "_atom_site." in text
    raw_atoms: list[dict[str, Any]] = []
    if is_cif:
        tokens = tokenize_mmcif(text)
        n, i = len(tokens), 0
        atom_rows: list[dict[str, str]] = []
        while i < n:
            if tokens[i] == "loop_":
                i += 1
                tags = []
                while i < n and tokens[i].startswith("_"):
                    tags.append(tokens[i])
                    i += 1
                if tags and tags[0].startswith("_atom_site."):
                    cols = [t.split(".", 1)[1] for t in tags]
                    ncols = len(cols)
                    while i < n:
                        nxt = tokens[i]
                        if nxt == "loop_" or nxt.startswith("_") or nxt.startswith("data_") or nxt in ("stop_", "global_"):
                            break
                        if i + ncols > n:
                            break
                        atom_rows.append({cols[k]: tokens[i + k] for k in range(ncols)})
                        i += ncols
                continue
            i += 1
        models = sorted({_to_int(r.get("pdbx_PDB_model_num")) or 1 for r in atom_rows}) if atom_rows else [1]
        m_keep = 1 if 1 in models else models[0]
        for idx, row in enumerate(atom_rows):
            if (_to_int(row.get("pdbx_PDB_model_num")) or 1) != m_keep:
                continue
            if _cl(row.get("label_alt_id"), "") not in PRIMARY_ALTLOCS:
                continue
            grp = (row.get("group_PDB") or "ATOM").strip().upper()
            if grp not in ("ATOM", "HETATM"):
                continue
            comp = (_cl(row.get("auth_comp_id")) or _cl(row.get("label_comp_id")) or "UNK").upper()
            if comp in WATER_RES or (grp == "HETATM" and comp not in TOLERATED_MOD):
                continue
            ch = _cl(row.get("auth_asym_id")) or _cl(row.get("label_asym_id")) or "A"
            aseq = _to_int(row.get("auth_seq_id"))
            lseq = _to_int(row.get("label_seq_id"))
            if aseq is None:
                aseq = lseq
            if aseq is None:
                continue
            ins = _cl(row.get("pdbx_PDB_ins_code"), "")
            aname = _cl(row.get("label_atom_id")) or _cl(row.get("auth_atom_id")) or ""
            el = (_cl(row.get("type_symbol")) or re.sub(r"[^A-Za-z]", "", aname)[:1] or "C").upper()
            if is_hydrogen(el, aname):
                continue
            try:
                x, y, z = float(row["Cartn_x"]), float(row["Cartn_y"]), float(row["Cartn_z"])
            except (KeyError, ValueError):
                continue
            raw_atoms.append({
                "order": idx, "chain": ch, "auth_seq_id": aseq, "label_seq_id": lseq,
                "ins_code": ins, "comp_id": comp, "atom_name": aname, "element": el, "xyz": (x, y, z),
            })
    else:
        for idx, line in enumerate(text.splitlines()):
            rec = line[:6].strip()
            if rec == "ENDMDL":
                break
            if rec not in ("ATOM", "HETATM") or len(line) < 54:
                continue
            if line[16:17].strip() not in PRIMARY_ALTLOCS:
                continue
            comp = line[17:20].strip().upper()
            if comp in WATER_RES or (rec == "HETATM" and comp not in TOLERATED_MOD):
                continue
            ch = line[21:22].strip() or "A"
            try:
                aseq = int(line[22:26])
                x, y, z = float(line[30:38]), float(line[38:46]), float(line[46:54])
            except ValueError:
                continue
            ins = line[26:27].strip()
            aname = line[12:16].strip()
            el = (line[76:78].strip() if len(line) >= 78 else "").upper() or re.sub(r"[^A-Za-z]", "", aname)[:1].upper() or "C"
            if is_hydrogen(el, aname):
                continue
            raw_atoms.append({
                "order": idx, "chain": ch, "auth_seq_id": aseq, "label_seq_id": None,
                "ins_code": ins, "comp_id": comp, "atom_name": aname, "element": el, "xyz": (x, y, z),
            })

    groups: dict[tuple[str, int, str], dict[str, Any]] = {}
    for a in raw_atoms:
        rkey = (a["chain"], a["auth_seq_id"], a["ins_code"])
        b = groups.get(rkey)
        if b is None:
            b = {
                "order": a["order"], "chain": a["chain"], "auth_seq_id": a["auth_seq_id"],
                "label_seq_id": a["label_seq_id"], "ins_code": a["ins_code"], "comp_id": a["comp_id"],
                "atoms": {}, "elements": {},
            }
            groups[rkey] = b
        if a["atom_name"] not in b["atoms"]:
            b["atoms"][a["atom_name"]] = a["xyz"]
            b["elements"][a["atom_name"]] = a["element"]

    chains: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for b in sorted(groups.values(), key=lambda x: (x["chain"], x["order"])):
        aa1 = L_AA3.get(b["comp_id"]) or TOLERATED_MOD.get(b["comp_id"])
        if not aa1 or "CA" not in b["atoms"]:
            continue
        b["aa1"] = aa1
        chains[b["chain"]].append(b)
    for ch, rlist in chains.items():
        if all(r["label_seq_id"] is not None for r in rlist):
            rlist.sort(key=lambda r: (r["label_seq_id"], r["auth_seq_id"], r["ins_code"]))
        else:
            rlist.sort(key=lambda r: (r["auth_seq_id"], r["ins_code"]))
        for idx, r in enumerate(rlist, start=1):
            r["seq_idx"] = idx
    return dict(chains)


def write_clean_pdb(
    chains: dict[str, list[dict[str, Any]]],
    selected_chains: list[str],
    pdb_out: Path,
) -> tuple[dict[str, str], dict[tuple[str, int, str], tuple[str, int]]]:
    used: set[str] = set()
    chain_map: dict[str, str] = {}
    pool = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcdefghijklmnopqrstuvwxyz"
    for ch in selected_chains:
        if len(ch) == 1 and ch not in used:
            chain_map[ch] = ch
            used.add(ch)
        else:
            pick = next((c for c in pool if c not in used), None)
            if pick is None:
                raise Refused(f"Too many chains for PDB export: {selected_chains}")
            chain_map[ch] = pick
            used.add(pick)
    res_crosswalk: dict[tuple[str, int, str], tuple[str, int]] = {}
    lines: list[str] = []
    serial = 1
    for ch in selected_chains:
        pch = chain_map[ch]
        for idx, res in enumerate(chains[ch], start=1):
            res_crosswalk[(ch, res["auth_seq_id"], res["ins_code"])] = (pch, idx)
            comp = AA1_TO_3.get(res["aa1"], "ALA")
            for aname, (x, y, z) in res["atoms"].items():
                el = res["elements"].get(aname, aname[:1])
                atom_fmt = f"{aname:<4s}" if len(aname) == 4 else f" {aname:<3s}"
                lines.append(
                    f"ATOM  {serial:5d} {atom_fmt} {comp:>3s} {pch:1s}{idx:4d}    "
                    f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00          {el:>2s}\n"
                )
                serial += 1
        lines.append("TER\n")
    lines.append("END\n")
    pdb_out.write_text("".join(lines), encoding="utf-8")
    return chain_map, res_crosswalk


def resolve_hotspots_crosswalk(
    spec: dict[str, Any],
    raw_hotspots: str,
    chains: dict[str, list[dict[str, Any]]],
    res_crosswalk: dict[tuple[str, int, str], tuple[str, int]],
    default_chain: str,
) -> str | None:
    tokens: list[str] = []
    if raw_hotspots.strip():
        for tok in raw_hotspots.split(","):
            t = tok.strip()
            if not t:
                continue
            m = re.match(r"^([A-Za-z0-9]+):?(-?\d+)([A-Za-z]?)$", t)
            if m and m.group(1) in chains:
                ch, num, ins = m.group(1), int(m.group(2)), m.group(3)
                mapped = res_crosswalk.get((ch, num, ins))
                if mapped is None:
                    raise Refused(f"Hotspot {t!r} absent from chain {ch}")
                tokens.append(f"{mapped[0]}{mapped[1]}")
            else:
                tokens.append(t)
        return ",".join(tokens) if tokens else None

    if not spec.get("hotspot_residues"):
        return None
    offsets: dict[tuple[str, str], int] = {}
    for entry in spec.get("numbering") or []:
        if isinstance(entry, dict) and entry.get("chain") and isinstance(entry.get("scheme"), str) and isinstance(entry.get("offset"), int):
            offsets[(str(entry["chain"]).strip(), entry["scheme"].lower())] = int(entry["offset"])
    for hr in spec.get("hotspot_residues") or []:
        if not isinstance(hr, dict):
            continue
        ch = str(hr.get("chain") or default_chain).strip()
        num = hr.get("number") if hr.get("number") is not None else hr.get("residue_number")
        scheme = str(hr.get("scheme") or "auth").strip().lower()
        ins = str(hr.get("ins_code") or "").strip()
        exp_res = str(hr.get("expected_residue") or hr.get("residue_name") or "").strip().upper()
        if ch not in chains or num is None:
            continue
        num = int(num)
        rlist = chains[ch]
        if scheme in ("label", "label_seq_id", "seq_idx"):
            matched = next((r for r in rlist if (r.get("label_seq_id") or r["seq_idx"]) == num and (not ins or r["ins_code"] == ins)), None)
        elif scheme in ("uniprot", "canonical") and (ch, "uniprot") in offsets:
            auth_num = num - offsets[(ch, "uniprot")]
            matched = next((r for r in rlist if r["auth_seq_id"] == auth_num and (not ins or r["ins_code"] == ins)), None)
        else:
            matched = next((r for r in rlist if r["auth_seq_id"] == num and r["ins_code"] == ins), None)
        if matched is None:
            raise Refused(f"TargetSpec hotspot {ch}:{num}{ins} ({scheme}) absent from structure")
        if exp_res:
            exp_aa1 = L_AA3.get(exp_res, exp_res[:1])
            if matched["aa1"] != exp_aa1 and matched["comp_id"] != exp_res:
                raise Refused(f"TargetSpec hotspot {ch}:{num}{ins} expected {exp_res} but found {matched['comp_id']}({matched['aa1']})")
        pch, pidx = res_crosswalk[(ch, matched["auth_seq_id"], matched["ins_code"])]
        tokens.append(f"{pch}{pidx}")
    return ",".join(tokens) if tokens else None


def atom37_to_mmcif_and_pdb(
    atom_positions: np.ndarray,
    atom_mask: np.ndarray,
    aatype: np.ndarray,
    plddt_01: np.ndarray,
    chain_specs: list[tuple[str, int, int, list[dict[str, Any]] | None]],
    entry_id: str,
) -> tuple[str, str, dict[str, list[dict[str, Any]]]]:
    from colabdesign.af.alphafold.common import residue_constants as rc

    cif_rows = [
        f"data_{entry_id}", "#", "loop_",
        "_atom_site.group_PDB", "_atom_site.id", "_atom_site.type_symbol",
        "_atom_site.label_atom_id", "_atom_site.label_alt_id", "_atom_site.label_comp_id",
        "_atom_site.label_asym_id", "_atom_site.label_entity_id", "_atom_site.label_seq_id",
        "_atom_site.pdbx_PDB_ins_code", "_atom_site.Cartn_x", "_atom_site.Cartn_y",
        "_atom_site.Cartn_z", "_atom_site.occupancy", "_atom_site.B_iso_or_equiv",
        "_atom_site.auth_seq_id", "_atom_site.auth_comp_id", "_atom_site.auth_asym_id",
        "_atom_site.auth_atom_id", "_atom_site.pdbx_PDB_model_num",
    ]
    pdb_rows: list[str] = []
    parsed: dict[str, list[dict[str, Any]]] = {}
    serial = 1

    for ent_idx, (chain_id, start, end, ref_list) in enumerate(chain_specs, start=1):
        res_records: list[dict[str, Any]] = []
        pdb_ch = chain_id[0]
        for local_i, global_i in enumerate(range(start, end), start=1):
            aa_idx = int(aatype[global_i])
            aa1 = rc.restypes[aa_idx] if 0 <= aa_idx < len(rc.restypes) else "A"
            comp = rc.restype_1to3.get(aa1, "ALA")
            bfac = float(plddt_01[global_i]) * 100.0
            if ref_list is not None and (local_i - 1) < len(ref_list):
                auth_seq = int(ref_list[local_i - 1]["auth_seq_id"])
                ins_code = ref_list[local_i - 1].get("ins_code") or "?"
            else:
                auth_seq = local_i
                ins_code = "?"
            atoms_map: dict[str, tuple[float, float, float]] = {}
            heavy_pts: list[tuple[float, float, float]] = []
            for atom_i, atom_name in enumerate(rc.atom_types):
                if float(atom_mask[global_i, atom_i]) <= 0.5:
                    continue
                x, y, z = (
                    float(atom_positions[global_i, atom_i, 0]),
                    float(atom_positions[global_i, atom_i, 1]),
                    float(atom_positions[global_i, atom_i, 2]),
                )
                el = atom_name[0]
                cif_rows.append(
                    f"ATOM {serial} {el} {atom_name} . {comp} {chain_id} {ent_idx} {local_i} {ins_code} "
                    f"{x:.3f} {y:.3f} {z:.3f} 1.00 {bfac:.2f} {auth_seq} {comp} {chain_id} {atom_name} 1"
                )
                atom_fmt = f"{atom_name:<4s}" if len(atom_name) == 4 else f" {atom_name:<3s}"
                pdb_ins = " " if ins_code == "?" else ins_code[:1]
                pdb_rows.append(
                    f"ATOM  {serial:5d} {atom_fmt} {comp:>3s} {pdb_ch:1s}{auth_seq:4d}{pdb_ins:1s}   "
                    f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00{bfac:6.2f}          {el:>2s}\n"
                )
                atoms_map[atom_name] = (x, y, z)
                heavy_pts.append((x, y, z))
                serial += 1
            res_records.append({
                "chain": chain_id, "auth_seq_id": auth_seq, "label_seq_id": local_i,
                "seq_idx": local_i, "ins_code": "" if ins_code == "?" else ins_code,
                "comp_id": comp, "aa1": aa1, "atoms": atoms_map, "heavy_coords": heavy_pts,
            })
        pdb_rows.append("TER\n")
        parsed[chain_id] = res_records
    cif_rows.append("#")
    pdb_rows.append("END\n")
    return "\n".join(cif_rows) + "\n", "".join(pdb_rows), parsed


def _angle_deg(a: tuple[float, float, float] | None, b: tuple[float, float, float] | None, c: tuple[float, float, float] | None) -> float | None:
    if a is None or b is None or c is None:
        return None
    v1 = (a[0] - b[0], a[1] - b[1], a[2] - b[2])
    v2 = (c[0] - b[0], c[1] - b[1], c[2] - b[2])
    n1 = math.sqrt(sum(t * t for t in v1))
    n2 = math.sqrt(sum(t * t for t in v2))
    if n1 <= 1e-12 or n2 <= 1e-12:
        return None
    cos_v = max(-1.0, min(1.0, sum(x * y for x, y in zip(v1, v2)) / (n1 * n2)))
    return math.degrees(math.acos(cos_v))


def count_intra_ring_clashes(residues: list[dict[str, Any]], cutoff: float = DEFAULT_CLASH_CUTOFF) -> int:
    n = len(residues)
    clashes = 0
    for i in range(n):
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            pts_i = np.asarray(residues[i]["heavy_coords"], dtype=np.float64)
            pts_j = np.asarray(residues[j]["heavy_coords"], dtype=np.float64)
            if pts_i.size == 0 or pts_j.size == 0:
                continue
            d2 = np.sum((pts_i[:, None, :] - pts_j[None, :, :]) ** 2, axis=2)
            clashes += int(np.count_nonzero(d2 < cutoff * cutoff))
    return clashes


def verify_all_af2_weights(params_dir: Path) -> list[dict[str, Any]]:
    verified = []
    for fname, (exp_sha, exp_bytes) in AF2_WEIGHTS.items():
        fpath = (params_dir / fname).resolve()
        if not fpath.is_file() or fpath.stat().st_size != exp_bytes:
            raise Refused(f"{fname} absent or wrong size at {params_dir / fname}")
        got = sha256_file(fpath)
        if got != exp_sha:
            raise Refused(f"{fname} SHA-256 mismatch ({got} != {exp_sha})")
        verified.append({"file": fname, "sha256": got, "bytes": exp_bytes})
    return verified


def install_jax_wraps_shim() -> None:
    import jax
    import jax._src.util as _jax_src_util
    if not hasattr(jax, "util"):
        jax.util = types.SimpleNamespace(wraps=_jax_src_util.wraps)
    elif not hasattr(jax.util, "wraps"):
        try:
            setattr(jax.util, "wraps", _jax_src_util.wraps)
        except (AttributeError, TypeError):
            def _fallback(wrapped, namestr="{fun}", docstr="{doc}", **kwargs):
                return functools.wraps(wrapped)
            jax.util = types.SimpleNamespace(wraps=_fallback)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--data-dir", required=True, type=Path)
    ap.add_argument("--protocol", required=True, choices=(
        "cyclic_binder_hallucination", "cyclic_monomer_hallucination", "cyclic_fixbb_redesign",
    ))
    ap.add_argument("--design-mode", required=True, choices=("pssm_semigreedy", "3stage"))
    ap.add_argument("--use-multimer", required=True)
    ap.add_argument("--target-chain", default="")
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--ring-length", required=True, type=int)
    ap.add_argument("--hotspots", default="")
    ap.add_argument("--linear-priming-iters", required=True, type=int)
    ap.add_argument("--soft-iters", required=True, type=int)
    ap.add_argument("--temp-iters", required=True, type=int)
    ap.add_argument("--hard-iters", required=True, type=int)
    ap.add_argument("--num-recycles", required=True, type=int)
    ap.add_argument("--num-models", required=True, type=int)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--rm-aa", default="C")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    use_multimer = _bool(args.use_multimer)
    if not (6 <= args.ring_length <= 24):
        raise Refused(f"ring_length must be in [6, 24], got {args.ring_length}")

    verified_weights = verify_all_af2_weights(args.data_dir / "params")

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise Refused("Target screening decision is not 'permitted'")

    target_spec_sha = sha256_file(args.target_spec)
    input_structure_sha = sha256_file(args.structure) if args.structure.is_file() else target_spec_sha
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    t0 = time.monotonic()

    install_jax_wraps_shim()
    import jax
    from colabdesign import mk_af_model

    log_buf = io.StringIO()
    receptor_mutation_count = 0
    is_complex = (args.protocol == "cyclic_binder_hallucination")
    target_chains: list[str] = []
    out_binder_chain = "B"
    resolved_hotspots: str | None = None
    weight_family = "multimer_v3" if (use_multimer and is_complex) else "ptm"

    with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(log_buf), contextlib.redirect_stderr(log_buf):
        work = Path(tmp)
        chains: dict[str, list[dict[str, Any]]] = {}
        orig_receptor_seq = ""
        target_len = 0
        binder_len = args.ring_length

        if args.protocol in ("cyclic_binder_hallucination", "cyclic_fixbb_redesign"):
            chains = parse_structure_chains(args.structure)
            if not chains:
                raise Refused(f"Input structure {args.structure.name} contains no canonical protein chains")

        spec_target_chains = [
            str(e["chain"]).strip() for e in (spec.get("entities") or [])
            if isinstance(e, dict) and e.get("role") in ("target", "receptor") and e.get("chain") in chains
        ]

        if args.protocol == "cyclic_binder_hallucination":
            target_chains = (
                [c.strip() for c in args.target_chain.split(",") if c.strip()]
                if args.target_chain.strip()
                else (spec_target_chains or [max(chains, key=lambda c: len(chains[c]))])
            )
            for tc in target_chains:
                if tc not in chains:
                    raise Refused(f"target_chain {tc!r} absent from structure chains {sorted(chains)}")
            pdb_in = work / "target_in.pdb"
            chain_map, res_crosswalk = write_clean_pdb(chains, target_chains, pdb_in)
            orig_receptor_seq = "".join(r["aa1"] for tc in target_chains for r in chains[tc])
            resolved_hotspots = resolve_hotspots_crosswalk(spec, args.hotspots, chains, res_crosswalk, target_chains[0])
            out_binder_chain = next(c for c in "BCDEFGHIJKLMNOPQRSTUVWXYZA" if c not in target_chains)

            if use_multimer:
                model_names = [f"model_{k}_multimer_v3" for k in range(1, min(args.num_models, 5) + 1)]
                weight_family = "multimer_v3"
            else:
                model_names = [f"model_{k}_ptm" for k in range(1, min(args.num_models, 2) + 1)]
                weight_family = "ptm"

            af = mk_af_model(
                protocol="binder",
                use_multimer=use_multimer,
                use_templates=True,
                initial_guess=False,
                data_dir=str(args.data_dir),
                model_names=model_names,
            )
            prep_kw: dict[str, Any] = {
                "pdb_filename": str(pdb_in),
                "chain": ",".join(chain_map[c] for c in target_chains),
                "binder_len": binder_len,
                "rm_target": False,
                "rm_target_seq": False,
                "rm_target_sc": False,
            }
            if resolved_hotspots:
                prep_kw["hotspot"] = resolved_hotspots
            af.prep_inputs(**prep_kw)
            target_len = int(af._target_len)

        elif args.protocol == "cyclic_fixbb_redesign":
            if len(chains) >= 2:
                is_complex = True
                target_chains = (
                    [c.strip() for c in args.target_chain.split(",") if c.strip()]
                    if args.target_chain.strip()
                    else (spec_target_chains or [max(chains, key=lambda c: len(chains[c]))])
                )
                non_t = [c for c in chains if c not in target_chains]
                b_ch = args.binder_chain.strip() or (min(non_t, key=lambda c: len(chains[c])) if non_t else "")
                if not b_ch or b_ch not in chains or b_ch in target_chains:
                    raise Refused("cyclic_fixbb_redesign in complex requires a binder_chain distinct from target_chains")
                out_binder_chain = b_ch
                binder_len = len(chains[b_ch])
                pdb_in = work / "complex_in.pdb"
                chain_map, res_crosswalk = write_clean_pdb(chains, target_chains + [b_ch], pdb_in)
                orig_receptor_seq = "".join(r["aa1"] for tc in target_chains for r in chains[tc])
                if use_multimer:
                    model_names = [f"model_{k}_multimer_v3" for k in range(1, min(args.num_models, 5) + 1)]
                    weight_family = "multimer_v3"
                else:
                    model_names = [f"model_{k}_ptm" for k in range(1, min(args.num_models, 2) + 1)]
                    weight_family = "ptm"
                af = mk_af_model(
                    protocol="binder",
                    use_multimer=use_multimer,
                    use_templates=True,
                    data_dir=str(args.data_dir),
                    model_names=model_names,
                )
                af.prep_inputs(
                    pdb_filename=str(pdb_in),
                    chain=",".join(chain_map[c] for c in target_chains),
                    binder_chain=chain_map[b_ch],
                    rm_target=False, rm_target_seq=False, rm_target_sc=False,
                    use_binder_template=True, rm_binder_seq=True, rm_binder_sc=True,
                )
                target_len = int(af._target_len)
            else:
                is_complex = False
                b_ch = args.binder_chain.strip() if args.binder_chain.strip() in chains else next(iter(chains))
                out_binder_chain = b_ch
                binder_len = len(chains[b_ch])
                pdb_in = work / "monomer_in.pdb"
                chain_map, _ = write_clean_pdb(chains, [b_ch], pdb_in)
                model_names = [f"model_{k}_ptm" for k in range(1, min(args.num_models, 5) + 1)]
                weight_family = "ptm"
                af = mk_af_model(
                    protocol="fixbb",
                    use_multimer=False,
                    use_templates=False,
                    data_dir=str(args.data_dir),
                    model_names=model_names,
                )
                af.prep_inputs(pdb_filename=str(pdb_in), chain=chain_map[b_ch])
                target_len = 0

        else:  # cyclic_monomer_hallucination (AfCycDesign)
            is_complex = False
            out_binder_chain = "A"
            model_names = [f"model_{k}_ptm" for k in range(1, min(args.num_models, 5) + 1)]
            weight_family = "ptm"
            af = mk_af_model(
                protocol="hallucination",
                use_multimer=False,
                use_templates=False,
                data_dir=str(args.data_dir),
                model_names=model_names,
            )
            af.prep_inputs(length=binder_len)
            target_len = 0

        res_idx = np.asarray(af._inputs["residue_index"], dtype=np.int32)
        linear_offset = (res_idx[:, None] - res_idx[None, :]).astype(np.int32)
        cyclic_offset = linear_offset.copy()
        cyclic_offset[target_len:, target_len:] = make_cyclic_offset_matrix(binder_len)

        rm_aa = args.rm_aa.strip() or None
        restart_kw: dict[str, Any] = {"seed": args.seed}
        if rm_aa:
            restart_kw["rm_aa"] = rm_aa
        af.restart(**restart_kw)

        eff_models = len(af._model_names)

        # AfCycDesign linear priming warm-up (prevents early ring collapse on hallucination)
        if args.linear_priming_iters > 0 and args.protocol in ("cyclic_monomer_hallucination", "cyclic_binder_hallucination"):
            af._inputs["offset"] = linear_offset
            af.design_logits(
                iters=args.linear_priming_iters,
                num_recycles=args.num_recycles,
                num_models=eff_models,
                ramp_recycles=False,
                verbose=1,
            )
            af.clear_best()

        # Activate cyclic relative-position offset strictly on binder slice!
        af._inputs["offset"] = cyclic_offset

        if args.design_mode == "pssm_semigreedy":
            af.design_pssm_semigreedy(
                soft_iters=args.soft_iters,
                hard_iters=max(args.hard_iters, 1),
                tries=8,
                num_recycles=args.num_recycles,
                num_models=eff_models,
                ramp_recycles=False,
                ramp_models=False,
                verbose=1,
            )
        else:
            if args.soft_iters + args.temp_iters + args.hard_iters <= 0:
                raise Refused("3stage requires soft_iters + temp_iters + hard_iters > 0")
            af.design_3stage(
                soft_iters=args.soft_iters,
                temp_iters=args.temp_iters,
                hard_iters=args.hard_iters,
                num_recycles=args.num_recycles,
                num_models=eff_models,
                ramp_recycles=False,
                verbose=1,
            )

        best_aux = af._tmp["best"]["aux"] if ("aux" in af._tmp.get("best", {})) else af.aux
        log_row = dict(best_aux.get("log") or {})
        traj_steps = len(af._tmp.get("log") or [])
        seqs = af.get_seqs(get_best=True)

        # Extract exact best single-model atom37 coordinates and verify 0 receptor mutations
        all_aux = best_aux["all"]
        atom_pos = np.asarray(all_aux["atom_positions"][0])
        atom_msk = np.asarray(all_aux["atom_mask"][0])
        aatype_arr = np.asarray(all_aux["aatype"][0])
        plddt_arr = np.asarray(all_aux["plddt"][0], dtype=np.float64)
        pae_mat = np.asarray(best_aux["pae"], dtype=np.float64)

        from colabdesign.af.alphafold.common import residue_constants as rc
        if is_complex:
            out_t_aa = "".join(rc.restypes[int(a)] for a in aatype_arr[:target_len])
            receptor_mutation_count = sum(1 for a, b in zip(orig_receptor_seq, out_t_aa) if a != b) + abs(len(orig_receptor_seq) - len(out_t_aa))
            if receptor_mutation_count != 0:
                raise Refused(f"Receptor immutability violation: {receptor_mutation_count} mutation(s) on target chain")
        binder_seq = "".join(rc.restypes[int(a)] for a in aatype_arr[target_len:target_len + binder_len])

        chain_specs: list[tuple[str, int, int, list[dict[str, Any]] | None]] = []
        cursor = 0
        if is_complex:
            for tc in target_chains:
                t_res = chains[tc]
                chain_specs.append((tc, cursor, cursor + len(t_res), t_res))
                cursor += len(t_res)
        chain_specs.append((out_binder_chain, cursor, cursor + binder_len, None))

        cif_text, pdb_text, parsed_out = atom37_to_mmcif_and_pdb(
            atom_pos, atom_msk, aatype_arr, plddt_arr, chain_specs, f"cd_mc_{args.seed}",
        )
        best_cif = out / "best-design.cif"
        best_pdb = out / "best-design.pdb"
        best_cif.write_text(cif_text, encoding="utf-8")
        best_pdb.write_text(pdb_text, encoding="utf-8")
        cif_sha = sha256_file(best_cif)
        pdb_sha = sha256_file(best_pdb)

    log_text = log_buf.getvalue()
    (out / "upstream-run.log").write_text(log_text, encoding="utf-8")
    (out / "sequences.fasta").write_text(
        f">colabdesign_{args.protocol}_seed{args.seed}\n{binder_seq}\n", encoding="utf-8",
    )

    # Measure generated cyclic geometry
    out_binder = parsed_out[out_binder_chain]
    first_r, last_r = out_binder[0], out_binder[-1]
    c_l, n_f = last_r["atoms"].get("C"), first_r["atoms"].get("N")
    ca_l, o_l, ca_f = last_r["atoms"].get("CA"), last_r["atoms"].get("O"), first_r["atoms"].get("CA")
    bond_dist = math.dist(c_l, n_f) if (c_l is not None and n_f is not None) else None
    oxt_absent = "OXT" not in last_r["atoms"]
    ca_c_n = _angle_deg(ca_l, c_l, n_f)
    c_n_ca = _angle_deg(c_l, n_f, ca_f)
    o_c_n = _angle_deg(o_l, c_l, n_f)
    ca_ca = math.dist(ca_l, ca_f) if (ca_l is not None and ca_f is not None) else None
    in_range = bool(bond_dist is not None and AMIDE_AF2_RANGE[0] <= bond_dist <= AMIDE_AF2_RANGE[1])
    angles_ok = bool(
        (ca_c_n is not None and CA_C_N_RANGE[0] <= ca_c_n <= CA_C_N_RANGE[1])
        and (c_n_ca is not None and C_N_CA_RANGE[0] <= c_n_ca <= C_N_CA_RANGE[1])
        and (o_c_n is not None and O_C_N_RANGE[0] <= o_c_n <= O_C_N_RANGE[1])
        and (ca_ca is None or ca_ca >= MIN_CA_CA)
    )
    clashes = count_intra_ring_clashes(out_binder)
    closed_ok = bool(in_range and oxt_absent and angles_ok and clashes == 0)

    binder_mean_plddt = float(np.mean(plddt_arr[target_len:])) * 100.0
    complex_plddt = float(np.mean(plddt_arr)) * 100.0
    ptm_val = float(best_aux["ptm"])
    iptm_val = float(best_aux["i_ptm"]) if is_complex else None
    mean_ipae_a = (
        float(0.5 * (np.mean(pae_mat[:target_len, target_len:]) + np.mean(pae_mat[target_len:, :target_len])))
        if is_complex else None
    )
    mean_ipae_norm = (mean_ipae_a / 31.0) if mean_ipae_a is not None else None

    canon_seq = duval_least_rotation(binder_seq)
    canon_key = f"head_tail:{canon_seq}"
    cohort_id = f"cd-mc-{started:%Y%m%dT%H%M%SZ}"
    member_id = f"cd-mc-seed{args.seed}-000"
    eval_id = "eval-" + hashlib.sha256(f"{CAPABILITY}|{cohort_id}|{canon_key}|{cif_sha}".encode("utf-8")).hexdigest()[:24]

    rej_reasons: list[str] = []
    if not in_range:
        rej_reasons.append(f"Generated closing C-N={bond_dist} A outside AF2 window {AMIDE_AF2_RANGE}")
    if clashes > 0:
        rej_reasons.append(f"Intra-ring heavy-atom clashes={clashes}")
    geom_verdict = "PASS" if not rej_reasons else "FAIL"
    # Generation stage NEVER directly promotes without Stage-1 + held-out AF2 + non-AF2 orthogonal refold!
    overall_verdict = "REJECTED" if rej_reasons else "INSUFFICIENT_EVIDENCE"

    raw_measurements: dict[str, float | None] = {
        "closure_bond_length_angstrom": bond_dist,
        "binder_mean_plddt": binder_mean_plddt,
        "complex_plddt": complex_plddt,
        "iptm": iptm_val,
        "ptm": ptm_val,
        "mean_ipae_angstrom": mean_ipae_a,
        "mean_ipae_normalized": mean_ipae_norm,
        "intra_ring_clash_count": float(clashes),
        "receptor_mutation_count": float(receptor_mutation_count),
    }

    scores = [
        {"metric": "binder_mean_plddt", "value": binder_mean_plddt, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "iptm", "value": iptm_val, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "mean_ipae_angstrom", "value": mean_ipae_a, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "closure_bond_length_angstrom", "value": bond_dist, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "ptm", "value": ptm_val, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "intra_ring_clash_count", "value": clashes, "unit": "1", "capability": CAPABILITY, "higher_is_better": False},
    ]

    closure_obj: dict[str, Any] = {
        "declared_connections": 0,
        "bond_length_in_range": in_range,
        "accepted_range_angstrom": list(AMIDE_AF2_RANGE),
    }
    if bond_dist is not None:
        closure_obj["bond_length_angstrom"] = bond_dist

    candidate = {
        "candidate_id": member_id,
        "member_id": member_id,
        "evaluation_id": eval_id,
        "chemistry": "head_to_tail_amide",
        "sequence": binder_seq,
        "length": binder_len,
        "canonical_entity_key": canon_key,
        "evaluation_lineage": {
            "evaluation_id": eval_id,
            "stage": "generation",
            "canonical_entity_key": canon_key,
            "member_id": member_id,
            "input_structure_sha256": input_structure_sha,
            "target_spec_sha256": target_spec_sha,
            "parent_cohort_artifact_ref": None,
            "parent_cohort_sha256": None,
            "evaluation_criteria_sha256": None,
            "raw_structure_sha256": cif_sha,
            "annotated_structure_sha256": cif_sha,
            "parent_match_type": "standalone",
            "parent_match_evidence": None,
            "conformer_structure_sha256": cif_sha,
        },
        "closure": closure_obj,
        "topology_evidence": {
            "input_closure_requirement": {
                "chemistry": "head_to_tail_amide",
                "cyclic_requested": True,
                "source": "colabdesign_cyclic_offset_protocol",
                "details": f"protocol={args.protocol}, linear_priming_iters={args.linear_priming_iters}, design_mode={args.design_mode}",
            },
            "raw_model_connectivity": {
                "present": False,
                "declared_connections": 0,
                "connection_ids": [],
                "inspected_before_gx_annotation": True,
                "source_artifact": "best-design.cif",
                "origin_stage": "generation",
                "origin_raw_model_connectivity": False,
                "raw_structure_sha256": cif_sha,
                "annotated_structure_sha256": cif_sha,
                "inherited_from_upstream_cohort": False,
                "input_file_had_gx_annotation": False,
                "gx_annotated_connection_ids": [],
            },
            "gx_added_annotation": {
                "appended": False,
                "counts_as_independent_evidence": False,
                "reason": "Raw AF2-cyclic generated coordinates; run rosetta-macrocycle-bridge@1 for covalent head-to-tail relaxation.",
                "origin_stage": "generation",
                "annotation_marker": None,
            },
            "coordinate_measured_closure": {
                "atom_pair": "C_last-N_first",
                "raw_bond_length_angstrom": bond_dist,
                "accepted_range_angstrom": list(AMIDE_AF2_RANGE),
                "in_range": in_range,
                "chemical_geometry_checks": {
                    "oxt_absent_at_c_terminus": oxt_absent,
                    "ca_c_n_angle_deg": ca_c_n,
                    "c_n_ca_angle_deg": c_n_ca,
                    "o_c_n_angle_deg": o_c_n,
                    "closing_ca_distance_angstrom": ca_ca,
                    "angles_valid": angles_ok,
                    "passed": closed_ok,
                    "issues": rej_reasons,
                },
            },
        },
        "verdicts": {
            "geometry_verdict": geom_verdict,
            "site_contact_verdict": "N/A",
            "pose_preservation_verdict": "N/A",
            "overall_verdict": overall_verdict,
            "passed_all": False,
            "applicable_scope": "complex_geometry_only" if is_complex else "monomer_geometry",
            "required_dimensions": ["geometry"],
            "rejection_reasons": rej_reasons,
            "insufficient_evidence_reasons": (
                [] if rej_reasons else [
                    "Generation output only: requires rosetta-macrocycle-bridge@1 + Stage-1 filter + "
                    "held-out AF2-cyclic refold + >=1 non-AF2 orthogonal refolder (Protenix-20250630/Boltz-2/AF3)"
                ]
            ),
            "criteria_provenance": {
                "criteria_version": "generation-prefilter",
                "frozen_at_goal_version": None,
                "frozen_at_branch_revision": None,
                "target_spec_sha256": target_spec_sha,
                "criteria_source": "generator_builtin_sanity",
                "hotspot_origin": spec.get("hotspot_origin"),
                "confidence_gates_applied": False,
            },
        },
        "mapping_denominators": {
            "site_contact": {"requested_count": 0, "mapped_count": 0, "evaluable_count": 0, "hit_count": 0, "unmapped_reasons": []},
            "forbidden_clearance": {"requested_count": 0, "mapped_count": 0, "evaluable_count": 0, "hit_count": 0, "unmapped_reasons": []},
            "pose_alignment": {"requested_count": 0, "mapped_count": 0, "evaluable_count": 0, "hit_count": 0, "unmapped_reasons": []},
        },
        "raw_measurements": raw_measurements,
        "structure": {"artifact_ref": "best-design.cif", "format": "mmcif", "sha256": cif_sha},
        "provenance_routes": [
            {
                "stage": "generation",
                "capability": CAPABILITY,
                "note": (
                    f"ColabDesign {args.protocol} mode={args.design_mode} weight_family={weight_family} "
                    f"ring_len={binder_len} linear_prime={args.linear_priming_iters} soft={args.soft_iters} "
                    f"hard={args.hard_iters} seed={args.seed} receptor_muts=0"
                )[:600],
            }
        ],
        "scores": scores,
        "filters": [
            {
                "filter": "receptor_immutability",
                "passed": receptor_mutation_count == 0,
                "capability": CAPABILITY,
                "measured": receptor_mutation_count,
                "threshold": 0,
                "reason": "Verified 0 mutations on target receptor chain",
            },
            {
                "filter": "generated_cyclic_closure",
                "passed": closed_ok,
                "capability": CAPABILITY,
                "measured": round(bond_dist, 4) if bond_dist is not None else None,
                "threshold": f"{AMIDE_AF2_RANGE[0]}-{AMIDE_AF2_RANGE[1]} A",
                "reason": "Within AF2 cyclic offset closure window" if closed_ok else "; ".join(rej_reasons)[:600],
            },
        ],
    }

    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": cohort_id,
        "target_id": str(spec.get("target_id") or "macrocycle_target"),
        "produced_by": {
            "capability": CAPABILITY,
            "env_id": ENV_ID,
            "model_identity": {
                "model_family": "colabdesign_af2_cyclic",
                "protocol": args.protocol,
                "design_mode": args.design_mode,
                "use_multimer": use_multimer and is_complex,
                "weight_family": weight_family,
                "models_used": ",".join(af._model_names),
                "linear_priming_iters": args.linear_priming_iters,
                "soft_iters": args.soft_iters,
                "temp_iters": args.temp_iters,
                "hard_iters": args.hard_iters,
                "receptor_mutation_count": receptor_mutation_count,
            },
            "randomness": {"mode": "seeded", "seed": int(args.seed)},
        },
        "candidates": [candidate],
        "denominators": {
            "generated": 1,
            "distinct_entities": 1,
            "evaluated": 1,
            "passed": 0,
            "promotable": 0,
            "rejected": 1 if rej_reasons else 0,
            "insufficient_evidence": 0 if rej_reasons else 1,
            "interface_passed": 0,
            "stage_counts": [
                {"stage": "generation", "entered": 1, "survived": 0 if rej_reasons else 1},
            ],
        },
        "limitations": (
            f"ColabDesign / AfCycDesign cyclic macrocycle generation ({args.protocol}, weight_family={weight_family}). "
            "Because sequences are optimized directly through AF2 gradients, downstream validation MUST pass "
            "rosetta-macrocycle-bridge@1 + macrocycle-stage1-filter@5 + held-out AF2 weights (ptm vs multimer_v3) + "
            "at least one non-AF2 orthogonal refolder (Protenix-20250630 / Boltz-2 / AF3) before PROMOTABLE."
        ),
    }

    report = {
        "schema": "gx.colabdesign_macrocycle_design/1",
        "capability": CAPABILITY,
        "protocol": args.protocol,
        "design_mode": args.design_mode,
        "weight_family": weight_family,
        "models_used": af._model_names,
        "verified_weights": verified_weights,
        "target_chains": target_chains,
        "binder_chain": out_binder_chain,
        "binder_sequence": binder_seq,
        "canonical_entity_key": canon_key,
        "receptor_mutation_count": receptor_mutation_count,
        "hotspots_resolved": resolved_hotspots,
        "best_design_cif": {"file": "best-design.cif", "sha256": cif_sha},
        "best_design_pdb": {"file": "best-design.pdb", "sha256": pdb_sha},
        "raw_measurements": raw_measurements,
        "trajectory_steps": traj_steps,
        "recommended_next_steps": [
            "rosetta-macrocycle-bridge@1 (covalent head-to-tail peptide_cyclize + FastRelax)",
            "macrocycle-stage1-filter@5 (eval-macrocycle-topology-chem@1)",
            f"af2-macrocycle-cofold-eval@1 with held-out weight_profile ({'complex_ptm_template_holdout' if weight_family == 'multimer_v3' else 'complex_multimer_default'})",
            "protenix-20250630-macrocycle-cofold-eval@2 OR macrocycle-boltz2-cofold-eval@5 (mandatory non-AF2 orthogonal refold!)",
            "eval-macrocycle-orthogonal-consensus@1 + eval-macrocycle-interface-developability@1",
        ],
        "elapsed_seconds": round(time.monotonic() - t0, 2),
    }

    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "design-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "capability": CAPABILITY,
        "protocol": args.protocol,
        "weight_family": weight_family,
        "binder_sequence": binder_seq,
        "canonical_entity_key": canon_key,
        "closure_bond_angstrom": bond_dist,
        "binder_mean_plddt": binder_mean_plddt,
        "iptm": iptm_val,
        "mean_ipae_angstrom": mean_ipae_a,
        "receptor_mutation_count": receptor_mutation_count,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
