#!/usr/bin/env python3
"""Orthogonal topology-preserving Boltz-2 co-folding and interface evaluation for macrocycles.

Runs inside the ``boltz2_latest`` conda environment (numpy + torch + boltz available).
1. Offline preflight verifies {boltz_cache}/mols, mols.tar, boltz2_conf.ckpt, boltz2_aff.ckpt.
2. Extracts polymer chains (ATOM + backbone-bearing HETATM for D-amino acids) and maps
   D-amino acids to L-1-letter proxies with explicit chirality limitation reporting.
3. Writes Boltz-2 YAML (version: 1, msa: empty, cyclic: true on the macrocycle chain) and
   invokes `[sys.executable, boltz_bin, "predict", ...]` under a short (<70 char) TMPDIR.
4. Measures post-refold C_last-N_first closure distance, appends `_struct_conn` ONLY when
   `post_refold_closed` is True, computes Kabsch binder CA & complex pose RMSD, reads
   confidence JSON / pLDDT / PAE arrays, computes 92-point Fibonacci Shrake-Rupley
   delta-SASA, hotspot contact coverage, and post-refold forbidden-residue clearance.
5. Emits strict gx.candidate_cohort/1, refolded-complex.cif, refolded/, interface-metrics.json,
   and upstream-run.log.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import gzip
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

CAPABILITY = "macrocycle-boltz2-cofold-eval@1"
ENV_ID = "boltz2_latest"
AMIDE_RANGE = (1.28, 1.38)
DISULFIDE_RANGE = (1.93, 2.13)

L_AA3 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
}
D_AA3 = {
    "DAL": "A", "DAR": "R", "DSG": "N", "DAS": "D", "DCY": "C",
    "DGN": "Q", "DGL": "E", "DHI": "H", "DIL": "I", "DLE": "L",
    "DLY": "K", "MED": "M", "DPN": "F", "DPR": "P", "DSN": "S",
    "DTH": "T", "DTR": "W", "DTY": "Y", "DVA": "V",
}
MOD_AA3 = {
    "MSE": "M", "SEP": "S", "TPO": "T", "PTR": "Y", "HYP": "P",
    "MLY": "K", "CSO": "C", "CSD": "C", "CME": "C", "SEC": "C",
    "PYL": "K", "NLE": "L", "PCA": "E",
}
WATER_RES = frozenset({"HOH", "DOD", "WAT", "H2O"})
BACKBONE_REQUIRED = frozenset({"N", "CA", "C"})
PRIMARY_ALTLOCS = frozenset({"", ".", "?", "A", "1"})

VDW_RADII = {
    "C": 1.70, "N": 1.55, "O": 1.52, "S": 1.80, "P": 1.80,
    "SE": 1.90, "F": 1.47, "CL": 1.75, "BR": 1.85, "I": 1.98,
}
DEFAULT_VDW = 1.70
PROBE_RADIUS = 1.40


class Refused(Exception):
    """Fail-closed preflight or runtime error."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def open_text(path: Path):
    if path.suffix.lower() == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("rt", encoding="utf-8", errors="replace")


def comp_to_aa1(comp_id: str) -> str:
    c = comp_id.upper()
    return L_AA3.get(c) or D_AA3.get(c) or MOD_AA3.get(c) or "A"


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


# --------------------------------------------------------------------------- mmCIF parser

def tokenize_mmcif(text: str) -> list[str]:
    tokens: list[str] = []
    lines = text.splitlines()
    n = len(lines)
    i = 0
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
        length = len(line)
        pos = 0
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


def parse_mmcif_categories(text: str, wanted: set[str]) -> dict[str, list[dict[str, str]]]:
    tokens = tokenize_mmcif(text)
    tables: dict[str, list[dict[str, str]]] = {cat: [] for cat in wanted}
    singles: dict[str, dict[str, str]] = {cat: {} for cat in wanted}
    n = len(tokens)
    i = 0
    while i < n:
        tok = tokens[i]
        if tok == "loop_":
            i += 1
            tags: list[str] = []
            while i < n and tokens[i].startswith("_"):
                tags.append(tokens[i])
                i += 1
            if not tags:
                continue
            cat = tags[0].split(".", 1)[0]
            cols = [t.split(".", 1)[1] if "." in t else t for t in tags]
            ncols = len(cols)
            keep = cat in wanted
            while i < n:
                nxt = tokens[i]
                if nxt == "loop_" or nxt.startswith("_") or nxt.startswith("data_") or nxt in ("stop_", "global_"):
                    break
                if i + ncols > n:
                    break
                if keep:
                    tables[cat].append({cols[k]: tokens[i + k] for k in range(ncols)})
                i += ncols
            continue
        if tok.startswith("_") and "." in tok:
            cat, col = tok.split(".", 1)
            if i + 1 < n and not tokens[i + 1].startswith("_") and tokens[i + 1] != "loop_":
                if cat in wanted:
                    singles[cat][col] = tokens[i + 1]
                i += 2
                continue
        i += 1
    for cat in wanted:
        if singles[cat] and not tables[cat]:
            tables[cat].append(singles[cat])
    return tables


def _clean(val: str | None, default: str = "") -> str:
    return default if val is None or val in (".", "?") else val


def _to_int(val: str | None) -> int | None:
    if val is None or val in ("", ".", "?"):
        return None
    try:
        return int(val)
    except ValueError:
        return None


def _to_float(val: str | None, default: float = 1.0) -> float:
    if val is None or val in ("", ".", "?"):
        return default
    try:
        return float(val)
    except ValueError:
        return default


def is_hydrogen(element: str, atom_name: str) -> bool:
    el = element.strip().upper()
    if el in ("H", "D"):
        return True
    if el:
        return False
    return atom_name.strip().upper().lstrip("0123456789").startswith("H")


def parse_structure(path: Path) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, str]]]:
    with open_text(path) as fh:
        text = fh.read()
    is_cif = path.name.lower().endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")) or "_atom_site." in text
    struct_conns: list[dict[str, str]] = []
    raw_atoms: list[dict[str, Any]] = []

    if is_cif:
        cats = parse_mmcif_categories(text, {"_atom_site", "_struct_conn"})
        struct_conns = cats["_struct_conn"]
        rows = cats["_atom_site"]
        if not rows:
            raise Refused(f"{path.name}: no _atom_site loop found")
        models = sorted({_to_int(r.get("pdbx_PDB_model_num")) or 1 for r in rows})
        m_keep = 1 if 1 in models else models[0]
        for idx, row in enumerate(rows):
            if (_to_int(row.get("pdbx_PDB_model_num")) or 1) != m_keep:
                continue
            alt = _clean(row.get("label_alt_id"), "")
            if alt not in PRIMARY_ALTLOCS:
                continue
            if _to_float(row.get("occupancy"), 1.0) <= 0.0:
                continue
            try:
                x, y, z = float(row["Cartn_x"]), float(row["Cartn_y"]), float(row["Cartn_z"])
            except (ValueError, KeyError):
                continue
            if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
                continue
            group_pdb = (row.get("group_PDB") or "ATOM").strip().upper()
            chain = _clean(row.get("auth_asym_id")) or _clean(row.get("label_asym_id")) or "A"
            label_asym = _clean(row.get("label_asym_id")) or chain
            auth_seq = _to_int(row.get("auth_seq_id"))
            label_seq = _to_int(row.get("label_seq_id"))
            if auth_seq is None:
                auth_seq = label_seq
            if auth_seq is None:
                continue
            ins_code = _clean(row.get("pdbx_PDB_ins_code"), "")
            comp_id = (_clean(row.get("auth_comp_id")) or _clean(row.get("label_comp_id")) or "UNK").upper()
            atom_name = _clean(row.get("label_atom_id")) or _clean(row.get("auth_atom_id")) or ""
            if not atom_name:
                continue
            element = (_clean(row.get("type_symbol")) or re.sub(r"[^A-Za-z]", "", atom_name)[:1] or "C").upper()
            raw_atoms.append({
                "order": idx, "group_PDB": group_pdb, "chain": chain, "label_asym_id": label_asym,
                "auth_seq_id": auth_seq, "label_seq_id": label_seq, "ins_code": ins_code,
                "comp_id": comp_id, "atom_name": atom_name, "element": element,
                "xyz": (x, y, z), "is_heavy": not is_hydrogen(element, atom_name),
            })
    else:
        in_m1 = True
        for idx, line in enumerate(text.splitlines()):
            rec = line[:6].strip()
            if rec == "MODEL":
                m = _to_int(line[6:].strip()) or 1
                in_m1 = (m == 1)
                continue
            if rec == "ENDMDL":
                if in_m1:
                    break
                continue
            if not in_m1 or rec not in ("ATOM", "HETATM") or len(line) < 54:
                continue
            alt = line[16:17].strip()
            if alt not in PRIMARY_ALTLOCS:
                continue
            try:
                auth_seq = int(line[22:26])
                x, y, z = float(line[30:38]), float(line[38:46]), float(line[46:54])
            except ValueError:
                continue
            chain = line[21:22].strip() or "A"
            ins_code = line[26:27].strip()
            comp_id = line[17:20].strip().upper() or "UNK"
            atom_name = line[12:16].strip()
            element = (line[76:78].strip() if len(line) >= 78 else "").upper()
            if not element:
                element = re.sub(r"[^A-Za-z]", "", atom_name)[:1].upper() or "C"
            raw_atoms.append({
                "order": idx, "group_PDB": rec, "chain": chain, "label_asym_id": chain,
                "auth_seq_id": auth_seq, "label_seq_id": None, "ins_code": ins_code,
                "comp_id": comp_id, "atom_name": atom_name, "element": element,
                "xyz": (x, y, z), "is_heavy": not is_hydrogen(element, atom_name),
            })

    if not raw_atoms:
        raise Refused(f"{path.name}: no atoms parsed")

    groups: dict[tuple[str, int, str], dict[str, Any]] = {}
    for a in raw_atoms:
        rkey = (a["chain"], a["auth_seq_id"], a["ins_code"])
        b = groups.get(rkey)
        if b is None:
            b = {
                "order": a["order"], "chain": a["chain"], "label_asym_id": a["label_asym_id"],
                "auth_seq_id": a["auth_seq_id"], "label_seq_id": a["label_seq_id"],
                "ins_code": a["ins_code"], "comp_id": a["comp_id"], "group_PDB": a["group_PDB"],
                "atoms": {}, "heavy_coords": [], "heavy_elements": [],
            }
            groups[rkey] = b
        else:
            if b["label_seq_id"] is None and a["label_seq_id"] is not None:
                b["label_seq_id"] = a["label_seq_id"]
            if a["group_PDB"] == "ATOM":
                b["group_PDB"] = "ATOM"
        if a["atom_name"] not in b["atoms"]:
            b["atoms"][a["atom_name"]] = a["xyz"]
            if a["is_heavy"]:
                b["heavy_coords"].append(a["xyz"])
                b["heavy_elements"].append(a["element"])

    chains: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for b in sorted(groups.values(), key=lambda x: (x["chain"], x["order"])):
        comp = b["comp_id"]
        is_poly = (
            (b["group_PDB"] == "ATOM" and comp not in WATER_RES)
            or (b["group_PDB"] == "HETATM" and BACKBONE_REQUIRED <= set(b["atoms"]) and comp not in WATER_RES)
        )
        if not is_poly:
            continue
        b["aa1"] = comp_to_aa1(comp)
        b["is_d_aa"] = comp in D_AA3
        chains[b["chain"]].append(b)

    if not chains:
        raise Refused(f"{path.name}: no polymer chains parsed")

    for ch, rlist in chains.items():
        if all(r["label_seq_id"] is not None for r in rlist):
            rlist.sort(key=lambda r: (r["label_seq_id"], r["auth_seq_id"], r["ins_code"]))
        else:
            rlist.sort(key=lambda r: (r["auth_seq_id"], r["ins_code"]))
        for idx, r in enumerate(rlist, start=1):
            r["seq_idx"] = idx

    return dict(chains), struct_conns


# --------------------------------------------------------------------------- Geometry & SASA

def kabsch_align(mobile: np.ndarray, target: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Optimal proper rotation (R, t) aligning mobile onto target: aligned = mobile @ R + t."""
    c_m = mobile.mean(axis=0)
    c_t = target.mean(axis=0)
    m0 = mobile - c_m
    t0 = target - c_t
    h = m0.T @ t0
    u, _s, vt = np.linalg.svd(h)
    d = np.linalg.det(vt.T @ u.T)
    corr = np.diag([1.0, 1.0, -1.0 if d < 0.0 else 1.0])
    r = u @ corr @ vt
    aligned = m0 @ r + c_t
    t = c_t - c_m @ r
    return aligned, r, t


def rmsd(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.sum((a - b) ** 2, axis=1))))


def _fibonacci_sphere(n_points: int = 92) -> np.ndarray:
    idx = np.arange(n_points, dtype=np.float64) + 0.5
    phi = np.arccos(1.0 - 2.0 * idx / n_points)
    theta = np.pi * (1.0 + math.sqrt(5.0)) * idx
    return np.stack([np.sin(phi) * np.cos(theta), np.sin(phi) * np.sin(theta), np.cos(phi)], axis=1)


def shrake_rupley_sasa(coords: np.ndarray, radii: np.ndarray, probe: float = PROBE_RADIUS, n_points: int = 92) -> float:
    """Vectorized Shrake-Rupley SASA in pure numpy (92-point Fibonacci sphere)."""
    n_atoms = coords.shape[0]
    if n_atoms == 0:
        return 0.0
    sphere = _fibonacci_sphere(n_points)
    eff_r = radii + probe
    eff_r2 = eff_r * eff_r
    total_sasa = 0.0
    four_pi = 4.0 * math.pi

    # Chunked pairwise distance check to stay low-memory even on large targets
    for i in range(n_atoms):
        diff = coords - coords[i]
        d2 = np.sum(diff * diff, axis=1)
        max_d = eff_r[i] + eff_r
        nbr_mask = (d2 > 1e-12) & (d2 < max_d * max_d)
        if not np.any(nbr_mask):
            total_sasa += four_pi * eff_r2[i]
            continue
        nbr_xyz = coords[nbr_mask]
        nbr_r2 = eff_r2[nbr_mask]
        pts = coords[i] + eff_r[i] * sphere  # (92, 3)
        delta = pts[:, None, :] - nbr_xyz[None, :, :]  # (92, M, 3)
        pt_d2 = np.sum(delta * delta, axis=2)  # (92, M)
        exposed = ~np.any(pt_d2 < nbr_r2[None, :], axis=1)
        total_sasa += four_pi * eff_r2[i] * (float(np.count_nonzero(exposed)) / float(n_points))
    return total_sasa


def _chain_heavy_arrays(residues_list: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray]:
    pts: list[tuple[float, float, float]] = []
    rads: list[float] = []
    for r in residues_list:
        for xyz, el in zip(r["heavy_coords"], r["heavy_elements"]):
            pts.append(xyz)
            rads.append(VDW_RADII.get(el, DEFAULT_VDW))
    if not pts:
        return np.zeros((0, 3), dtype=np.float64), np.zeros((0,), dtype=np.float64)
    return np.asarray(pts, dtype=np.float64), np.asarray(rads, dtype=np.float64)


def _min_dist_np(pts_a: np.ndarray, pts_b: np.ndarray) -> float | None:
    if pts_a.shape[0] == 0 or pts_b.shape[0] == 0:
        return None
    diff = pts_a[:, None, :] - pts_b[None, :, :]
    d2 = np.sum(diff * diff, axis=2)
    return float(np.sqrt(np.min(d2)))


def append_head_tail_struct_conn(cif_text: str, binder_residues: list[dict[str, Any]], bond_dist: float) -> str:
    first, last = binder_residues[0], binder_residues[-1]
    l_asym_last = last["label_asym_id"] or last["chain"]
    l_asym_first = first["label_asym_id"] or first["chain"]
    l_seq_last = last["label_seq_id"] if last["label_seq_id"] is not None else last["seq_idx"]
    l_seq_first = first["label_seq_id"] if first["label_seq_id"] is not None else first["seq_idx"]
    block = "\n".join([
        "#",
        "loop_",
        "_struct_conn.id",
        "_struct_conn.conn_type_id",
        "_struct_conn.ptnr1_label_asym_id",
        "_struct_conn.ptnr1_label_comp_id",
        "_struct_conn.ptnr1_label_seq_id",
        "_struct_conn.ptnr1_label_atom_id",
        "_struct_conn.ptnr1_auth_asym_id",
        "_struct_conn.ptnr1_auth_comp_id",
        "_struct_conn.ptnr1_auth_seq_id",
        "_struct_conn.ptnr1_symmetry",
        "_struct_conn.ptnr2_label_asym_id",
        "_struct_conn.ptnr2_label_comp_id",
        "_struct_conn.ptnr2_label_seq_id",
        "_struct_conn.ptnr2_label_atom_id",
        "_struct_conn.ptnr2_auth_asym_id",
        "_struct_conn.ptnr2_auth_comp_id",
        "_struct_conn.ptnr2_auth_seq_id",
        "_struct_conn.ptnr2_symmetry",
        "_struct_conn.pdbx_dist_value",
        (
            f"covale1 covale {l_asym_last} {last['comp_id']} {l_seq_last} C "
            f"{last['chain']} {last['comp_id']} {last['auth_seq_id']} 1_555 "
            f"{l_asym_first} {first['comp_id']} {l_seq_first} N "
            f"{first['chain']} {first['comp_id']} {first['auth_seq_id']} 1_555 "
            f"{bond_dist:.3f}"
        ),
        "#",
    ])
    return cif_text.rstrip() + "\n" + block + "\n"


def detect_chains(
    chains: dict[str, list[dict[str, Any]]],
    spec: dict[str, Any],
    mode_arg: str,
    requested_binder: str,
) -> tuple[str, str, list[str]]:
    """Return (effective_mode, binder_chain, target_chains)."""
    effective_mode = ("monomer" if len(chains) == 1 else "complex") if mode_arg == "auto" else mode_arg
    if effective_mode == "complex" and len(chains) < 2:
        raise Refused(f"mode='complex' requires at least 2 polymer chains; structure has {sorted(chains)}")

    spec_targets = [
        e["chain"] for e in spec.get("entities", [])
        if e.get("role") in ("target", "scaffold") and e.get("chain") in chains
    ]
    spec_binders = [
        e["chain"] for e in spec.get("entities", [])
        if e.get("role") == "binder" and e.get("chain") in chains
    ]

    if requested_binder:
        if requested_binder not in chains:
            raise Refused(f"Requested binder_chain {requested_binder!r} not in structure chains {sorted(chains)}")
        binder = requested_binder
    elif spec_binders:
        binder = spec_binders[0]
    elif len(chains) == 1:
        binder = next(iter(chains))
    else:
        non_target = [c for c in chains if c not in spec_targets]
        binder = min(non_target, key=lambda c: len(chains[c])) if non_target else min(chains, key=lambda c: len(chains[c]))

    if effective_mode == "monomer":
        return "monomer", binder, []

    targets = [c for c in spec_targets if c != binder]
    if not targets:
        targets = [c for c in sorted(chains) if c != binder]
    return "complex", binder, list(dict.fromkeys(targets))


def build_boltz2_yaml(
    effective_mode: str,
    target_entries: list[tuple[str, str]],
    binder_id: str,
    binder_seq: str,
    is_cyclic: bool,
) -> str:
    lines = ["version: 1", "sequences:"]
    if effective_mode == "complex":
        for ch, seq in target_entries:
            lines.extend([
                "  - protein:",
                f"      id: {ch}",
                f"      sequence: {seq}",
                "      msa: empty",
            ])
    lines.extend([
        "  - protein:",
        f"      id: {binder_id}",
        f"      sequence: {binder_seq}",
        "      msa: empty",
    ])
    if is_cyclic:
        lines.append("      cyclic: true")
    return "\n".join(lines) + "\n"


def restore_target_auth_seq_ids(
    cif_text: str,
    target_chains: list[str],
    input_chains: dict[str, list[dict[str, Any]]],
    refolded_chains: dict[str, list[dict[str, Any]]],
) -> str:
    """Restore target chains' true auth_seq_id in _atom_site when Boltz-2 outputs 1..N."""
    remap: dict[tuple[str, str], tuple[str, str]] = {}
    for ch in target_chains:
        in_list = input_chains.get(ch) or []
        rf_list = refolded_chains.get(ch) or []
        if not in_list or len(in_list) != len(rf_list):
            continue
        if [r["aa1"] for r in in_list] != [r["aa1"] for r in rf_list]:
            continue
        if [r["auth_seq_id"] for r in in_list] == [r["auth_seq_id"] for r in rf_list]:
            continue
        for r_in, r_rf in zip(in_list, rf_list):
            old_lbl = str(r_rf.get("label_seq_id") or r_rf["seq_idx"])
            remap[(ch, old_lbl)] = (str(r_in["auth_seq_id"]), (r_in.get("ins_code") or "") or "?")
    if not remap:
        return cif_text

    lines = cif_text.splitlines()
    out_lines: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if line.strip() == "loop_":
            j = i + 1
            cols: list[str] = []
            while j < n and lines[j].strip().startswith("_"):
                cols.append(lines[j].strip())
                j += 1
            if cols and cols[0].startswith("_atom_site."):
                col_names = [c.split(".", 1)[1] for c in cols]
                idx_chain = col_names.index("auth_asym_id") if "auth_asym_id" in col_names else (
                    col_names.index("label_asym_id") if "label_asym_id" in col_names else -1
                )
                idx_lseq = col_names.index("label_seq_id") if "label_seq_id" in col_names else -1
                idx_aseq = col_names.index("auth_seq_id") if "auth_seq_id" in col_names else -1
                idx_ins = col_names.index("pdbx_PDB_ins_code") if "pdbx_PDB_ins_code" in col_names else -1
                out_lines.extend(lines[i:j])
                k = j
                while k < n:
                    s = lines[k].strip()
                    if not s or s.startswith("#") or s.startswith("_") or s == "loop_" or s.startswith("data_"):
                        break
                    if idx_chain >= 0 and idx_lseq >= 0 and idx_aseq >= 0:
                        toks = s.split()
                        if len(toks) == len(col_names):
                            key = (toks[idx_chain], toks[idx_lseq])
                            if key in remap:
                                new_auth, new_ins = remap[key]
                                toks[idx_aseq] = new_auth
                                if idx_ins >= 0:
                                    toks[idx_ins] = new_ins
                                out_lines.append(" ".join(toks))
                                k += 1
                                continue
                    out_lines.append(lines[k])
                    k += 1
                i = k
                continue
        out_lines.append(line)
        i += 1
    return "\n".join(out_lines) + ("\n" if cif_text.endswith("\n") else "")


def map_spec_residue_to_refolded(
    ref: dict[str, Any],
    input_chains: dict[str, list[dict[str, Any]]],
    refolded_chains: dict[str, list[dict[str, Any]]],
    numbering: list[dict[str, Any]],
) -> dict[str, Any] | None:
    ch = ref.get("chain")
    num = ref.get("number")
    scheme = ref.get("scheme", "author")
    icode = (ref.get("insertion_code") or "").strip()
    expected = (ref.get("expected_residue") or "").strip().upper()
    if ch not in input_chains or ch not in refolded_chains:
        return None
    in_list = input_chains[ch]
    ref_list = refolded_chains[ch]
    is_one_based = [r["auth_seq_id"] for r in in_list] == list(range(1, len(in_list) + 1))
    has_nonzero_offset = any(
        xw.get("chain") == ch and xw.get("from_scheme") == "label" and xw.get("to_scheme") == "author"
        and int(xw.get("offset") or 0) != 0
        for xw in numbering
    )

    def _from_crosswalk():
        for xw in numbering:
            if xw.get("chain") == ch and xw.get("from_scheme") == "label" and xw.get("to_scheme") == "author":
                if "offset" in xw:
                    lbl = num - int(xw["offset"])
                    if 1 <= lbl <= len(in_list):
                        return lbl - 1
                elif "explicit_map" in xw:
                    lbl = next((m["from"] for m in xw["explicit_map"] if m["to"] == num), None)
                    if lbl is not None and 1 <= lbl <= len(in_list):
                        return lbl - 1
        return None

    idx = None
    if scheme == "author":
        if is_one_based and has_nonzero_offset:
            cand = _from_crosswalk()
            if cand is not None and (not expected or in_list[cand]["comp_id"].upper() == expected):
                idx = cand
        if idx is None:
            cand = next((i for i, r in enumerate(in_list) if r["auth_seq_id"] == num and r["ins_code"] == icode), None)
            if cand is not None and (not expected or in_list[cand]["comp_id"].upper() == expected):
                idx = cand
        if idx is None:
            cand = _from_crosswalk()
            if cand is not None and (not expected or in_list[cand]["comp_id"].upper() == expected):
                idx = cand
    elif scheme == "label":
        cand = next((i for i, r in enumerate(in_list) if (r["label_seq_id"] or r["seq_idx"]) == num), None)
        if cand is not None and (not expected or in_list[cand]["comp_id"].upper() == expected):
            idx = cand

    if idx is None or not (0 <= idx < len(ref_list)):
        return None
    return ref_list[idx]


# --------------------------------------------------------------------------- Main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--boltz-cache", required=True, type=Path)
    ap.add_argument("--boltz-bin", required=True, type=Path)
    ap.add_argument("--mode", required=True, choices=("auto", "monomer", "complex"))
    ap.add_argument("--binder-chain", required=True)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--recycling-steps", required=True, type=int)
    ap.add_argument("--sampling-steps", required=True, type=int)
    ap.add_argument("--diffusion-samples", required=True, type=int)
    ap.add_argument("--hotspot-contact-cutoff", required=True, type=float)
    ap.add_argument("--forbidden-clearance-angstrom", required=True, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)

    # 1. Offline preflight: refuse before running if any Boltz-2 cache artifact is absent
    cache_dir = args.boltz_cache.resolve()
    required_cache = (
        ("mols directory", cache_dir / "mols", "dir"),
        ("mols.tar", cache_dir / "mols.tar", "file"),
        ("boltz2_conf.ckpt", cache_dir / "boltz2_conf.ckpt", "file"),
        ("boltz2_aff.ckpt", cache_dir / "boltz2_aff.ckpt", "file"),
        ("boltz entrypoint", args.boltz_bin, "file"),
    )
    missing_assets = [
        f"{label} ({p})" for label, p, kind in required_cache
        if (not p.is_dir() if kind == "dir" else not p.is_file())
    ]
    if missing_assets:
        raise Refused("Offline Boltz-2 preflight failed; missing: " + "; ".join(missing_assets))

    # 2. Load TargetSpec and input structure
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") != "gx.target_spec/1":
        raise Refused(f"target_spec must declare schema 'gx.target_spec/1', got {spec.get('schema')!r}")

    input_chains, _in_conns = parse_structure(args.structure)
    effective_mode, binder_chain, target_chains = detect_chains(
        input_chains, spec, args.mode, args.binder_chain.strip()
    )
    chemistry = (spec.get("design_constraints") or {}).get("chemistry", "head_to_tail_amide")
    is_cyclic = (chemistry == "head_to_tail_amide")

    binder_in = input_chains[binder_chain]
    binder_seq = "".join(r["aa1"] for r in binder_in)
    target_entries = [(ch, "".join(r["aa1"] for r in input_chains[ch])) for ch in target_chains]

    d_aa_mapped = [
        {"chain": ch, "auth_seq_id": r["auth_seq_id"], "comp_id": r["comp_id"], "mapped_l_aa": r["aa1"]}
        for ch in ([*target_chains, binder_chain] if effective_mode == "complex" else [binder_chain])
        for r in input_chains[ch]
        if r["is_d_aa"]
    ]

    # 3. Write Boltz-2 YAML and invoke Boltz-2 offline with short TMPDIR
    work_dir = out / "boltz2_work"
    work_dir.mkdir(parents=True, exist_ok=True)
    yaml_stem = "cofold_input"
    yaml_path = work_dir / f"{yaml_stem}.yaml"
    yaml_text = build_boltz2_yaml(effective_mode, target_entries, binder_chain, binder_seq, is_cyclic)
    yaml_path.write_text(yaml_text, encoding="utf-8")

    ipc = Path(tempfile.mkdtemp(prefix="gxbtz-", dir=os.environ.get("GX_SHORT_TMPDIR", "/tmp")))
    if len(str(ipc)) > 70:
        shutil.rmtree(ipc, ignore_errors=True)
        raise Refused(f"IPC TMPDIR {ipc} exceeds 70 chars ({len(str(ipc))}); set GX_SHORT_TMPDIR")

    env = {
        **os.environ,
        "TMPDIR": str(ipc),
        "BOLTZ_CACHE": str(cache_dir),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "WANDB_MODE": "disabled",
        "PYTHONHASHSEED": str(args.seed),
    }

    argv = [
        sys.executable,
        str(args.boltz_bin),
        "predict",
        str(yaml_path),
        "--out_dir", str(work_dir),
        "--cache", str(cache_dir),
        "--model", "boltz2",
        "--accelerator", "gpu",
        "--devices", "1",
        "--no_kernels",
        "--recycling_steps", str(args.recycling_steps),
        "--sampling_steps", str(args.sampling_steps),
        "--diffusion_samples", str(args.diffusion_samples),
        "--seed", str(args.seed),
        "--use_potentials",
        "--write_full_pae",
        "--output_format", "mmcif",
        "--num_workers", "0",
        "--preprocessing-threads", "1",
        "--override",
    ]

    log_path = out / "upstream-run.log"
    try:
        with log_path.open("w", encoding="utf-8") as log_fh:
            log_fh.write("# Boltz-2 YAML:\n")
            log_fh.write(yaml_text)
            log_fh.write("\n# Command:\n" + " ".join(argv) + "\n\n")
            log_fh.flush()
            code = subprocess.call(argv, stdout=log_fh, stderr=subprocess.STDOUT, env=env, cwd=out)
    finally:
        shutil.rmtree(ipc, ignore_errors=True)

    # 4. Locate predicted *_model_0.cif and confidence/plddt/pae outputs
    pred_dir = work_dir / f"boltz_results_{yaml_stem}" / "predictions" / yaml_stem
    model0_cif = pred_dir / f"{yaml_stem}_model_0.cif"
    if not model0_cif.is_file():
        found_cifs = sorted(work_dir.rglob("*_model_0.cif"))
        if found_cifs:
            model0_cif = found_cifs[0]
            pred_dir = model0_cif.parent

    if code != 0 or not model0_cif.is_file():
        raise Refused(f"Boltz-2 predict exited {code} without producing *_model_0.cif; see {log_path.name}")

    # Copy all refolded models to refolded/
    refolded_dir = out / "refolded"
    refolded_dir.mkdir(parents=True, exist_ok=True)
    for m_cif in sorted(pred_dir.glob("*_model_*.cif")):
        shutil.copyfile(m_cif, refolded_dir / m_cif.name)

    # 5. Parse refolded model 0 and measure closure
    ref_chains, _ref_conns = parse_structure(model0_cif)
    if binder_chain not in ref_chains:
        raise Refused(f"Refolded model lacks binder chain {binder_chain!r}; present: {sorted(ref_chains)}")
    binder_ref = ref_chains[binder_chain]
    if len(binder_ref) != len(binder_in):
        raise Refused(f"Refolded binder length {len(binder_ref)} differs from input length {len(binder_in)}")

    c_xyz = binder_ref[-1]["atoms"].get("C")
    n_xyz = binder_ref[0]["atoms"].get("N")
    post_bond = round(math.dist(c_xyz, n_xyz), 4) if (c_xyz is not None and n_xyz is not None) else None
    lo, hi = AMIDE_RANGE if chemistry != "disulfide" else DISULFIDE_RANGE
    post_closed = bool(post_bond is not None and lo <= post_bond <= hi) if chemistry != "linear" else True

    # Write refolded-complex.cif, restoring target author numbering and appending _struct_conn ONLY when closed!
    raw_cif_text = model0_cif.read_text(encoding="utf-8", errors="replace")
    if effective_mode == "complex":
        raw_cif_text = restore_target_auth_seq_ids(raw_cif_text, target_chains, input_chains, ref_chains)
    if is_cyclic and post_closed and post_bond is not None:
        final_cif_text = append_head_tail_struct_conn(raw_cif_text, binder_ref, post_bond)
        declared_connections = 1
    else:
        final_cif_text = raw_cif_text
        declared_connections = 0
    refolded_out_cif = out / "refolded-complex.cif"
    refolded_out_cif.write_text(final_cif_text, encoding="utf-8")
    refolded_sha = sha256_file(refolded_out_cif)

    # 6. Kabsch RMSD (binder CA and, in complex mode, target-aligned binder pose CA)
    in_b_ca = np.asarray([r["atoms"]["CA"] for r in binder_in if "CA" in r["atoms"]], dtype=np.float64)
    ref_b_ca = np.asarray([r["atoms"]["CA"] for r in binder_ref if "CA" in r["atoms"]], dtype=np.float64)
    if in_b_ca.shape == ref_b_ca.shape and in_b_ca.shape[0] >= 3:
        aligned_b_ca, _, _ = kabsch_align(ref_b_ca, in_b_ca)
        binder_ca_rmsd = round(rmsd(aligned_b_ca, in_b_ca), 4)
    else:
        binder_ca_rmsd = None

    complex_pose_rmsd: float | None = None
    if effective_mode == "complex":
        in_t_pts, ref_t_pts = [], []
        for ch in target_chains:
            for r_in, r_rf in zip(input_chains[ch], ref_chains.get(ch, [])):
                if "CA" in r_in["atoms"] and "CA" in r_rf["atoms"]:
                    in_t_pts.append(r_in["atoms"]["CA"])
                    ref_t_pts.append(r_rf["atoms"]["CA"])
        if len(in_t_pts) >= 3 and in_b_ca.shape == ref_b_ca.shape and in_b_ca.shape[0] >= 1:
            in_t_arr = np.asarray(in_t_pts, dtype=np.float64)
            ref_t_arr = np.asarray(ref_t_pts, dtype=np.float64)
            _, r_mat, t_vec = kabsch_align(ref_t_arr, in_t_arr)
            posed_b_ca = ref_b_ca @ r_mat + t_vec
            complex_pose_rmsd = round(rmsd(posed_b_ca, in_b_ca), 4)

    # 7. Read confidence JSON, pLDDT npz, and PAE npz
    conf_files = sorted(pred_dir.glob("confidence_*_model_0.json"))
    conf_data = json.loads(conf_files[0].read_text(encoding="utf-8")) if conf_files else {}

    def _opt_float(val: Any) -> float | None:
        if val is None or isinstance(val, bool):
            return None
        try:
            f = float(val)
            return f if math.isfinite(f) else None
        except (TypeError, ValueError):
            return None

    raw_iptm = _opt_float(conf_data.get("iptm"))
    iptm = round(raw_iptm, 4) if (effective_mode == "complex" and raw_iptm is not None) else None
    raw_ptm = _opt_float(conf_data.get("ptm"))
    ptm = round(raw_ptm, 4) if raw_ptm is not None else None
    raw_cplddt = _opt_float(conf_data.get("complex_plddt"))
    complex_plddt = (
        round(raw_cplddt * 100.0 if raw_cplddt <= 1.05 else raw_cplddt, 2)
        if raw_cplddt is not None else None
    )

    target_total_len = sum(len(input_chains[ch]) for ch in target_chains) if effective_mode == "complex" else 0
    binder_len = len(binder_ref)

    plddt_files = sorted(pred_dir.glob("plddt_*_model_0.npz"))
    binder_mean_plddt: float | None = None
    if plddt_files:
        plddt_npz = np.load(plddt_files[0])
        plddt_key = "plddt" if "plddt" in plddt_npz else plddt_npz.files[0]
        plddt_arr = np.asarray(plddt_npz[plddt_key], dtype=np.float64).reshape(-1)
        scale = 100.0 if (plddt_arr.size > 0 and float(np.nanmax(plddt_arr)) <= 1.05) else 1.0
        b_slice = plddt_arr[target_total_len:target_total_len + binder_len]
        if b_slice.size > 0:
            binder_mean_plddt = round(float(np.nanmean(b_slice) * scale), 2)

    pae_files = sorted(pred_dir.glob("pae_*_model_0.npz"))
    mean_ipae: float | None = None
    if effective_mode == "complex" and pae_files and target_total_len > 0:
        pae_npz = np.load(pae_files[0])
        pae_key = "pae" if "pae" in pae_npz else pae_npz.files[0]
        pae_mat = np.asarray(pae_npz[pae_key], dtype=np.float64)
        total_n = target_total_len + binder_len
        if pae_mat.ndim == 2 and pae_mat.shape[0] >= total_n and pae_mat.shape[1] >= total_n:
            tb = pae_mat[:target_total_len, target_total_len:total_n]
            bt = pae_mat[target_total_len:total_n, :target_total_len]
            mean_ipae = round(float(0.5 * (np.nanmean(tb) + np.nanmean(bt))), 4)

    # 8. Shrake-Rupley delta-SASA, hotspot coverage, and post-refold forbidden clearance (complex mode)
    delta_sasa: float | None = None
    sasa_detail: dict[str, Any] = {}
    hotspot_contacts_count: int | None = None
    hotspot_coverage: float | None = None
    hotspot_details: list[dict[str, Any]] = []
    min_forb_clearance: float | None = None
    forb_details: list[dict[str, Any]] = []
    missing_forb: list[str] = []

    if effective_mode == "complex":
        target_res_ref = [r for ch in target_chains for r in ref_chains.get(ch, [])]
        t_xyz, t_rad = _chain_heavy_arrays(target_res_ref)
        b_xyz, b_rad = _chain_heavy_arrays(binder_ref)
        if t_xyz.shape[0] > 0 and b_xyz.shape[0] > 0:
            sasa_t = shrake_rupley_sasa(t_xyz, t_rad)
            sasa_b = shrake_rupley_sasa(b_xyz, b_rad)
            sasa_c = shrake_rupley_sasa(np.vstack([t_xyz, b_xyz]), np.concatenate([t_rad, b_rad]))
            dsasa = max(0.0, sasa_t + sasa_b - sasa_c)
            delta_sasa = round(dsasa, 2)
            sasa_detail = {
                "sasa_target_angstrom2": round(sasa_t, 2),
                "sasa_binder_angstrom2": round(sasa_b, 2),
                "sasa_complex_angstrom2": round(sasa_c, 2),
                "delta_sasa_angstrom2": delta_sasa,
                "buried_sasa_per_side_angstrom2": round(0.5 * dsasa, 2),
                "probe_radius_angstrom": PROBE_RADIUS,
                "sphere_points": 92,
            }

        numbering = spec.get("numbering") or []
        hotspots = spec.get("hotspot_residues") or []
        if hotspots and b_xyz.shape[0] > 0:
            contacted = 0
            for ref in hotspots:
                r_match = map_spec_residue_to_refolded(ref, input_chains, ref_chains, numbering)
                if r_match is None:
                    hotspot_details.append({"chain": ref.get("chain"), "number": ref.get("number"), "min_distance_angstrom": None, "contacted": False})
                    continue
                r_xyz = np.asarray(r_match["heavy_coords"], dtype=np.float64)
                d = _min_dist_np(b_xyz, r_xyz)
                is_hit = (d is not None and d <= args.hotspot_contact_cutoff)
                if is_hit:
                    contacted += 1
                hotspot_details.append({
                    "chain": ref.get("chain"), "number": ref.get("number"), "comp_id": r_match["comp_id"],
                    "min_distance_angstrom": round(d, 4) if d is not None else None, "contacted": is_hit,
                })
            hotspot_contacts_count = contacted
            hotspot_coverage = round(contacted / len(hotspots), 4)

        forbs = spec.get("forbidden_residues") or []
        if forbs and b_xyz.shape[0] > 0:
            for ref in forbs:
                r_match = map_spec_residue_to_refolded(ref, input_chains, ref_chains, numbering)
                if r_match is None:
                    missing_forb.append(f"{ref.get('chain')}:{ref.get('number')}")
                    continue
                r_xyz = np.asarray(r_match["heavy_coords"], dtype=np.float64)
                d = _min_dist_np(b_xyz, r_xyz)
                if d is not None:
                    forb_details.append({
                        "chain": ref.get("chain"), "number": ref.get("number"), "comp_id": r_match["comp_id"],
                        "min_distance_angstrom": round(d, 4),
                    })
            if not missing_forb and forb_details:
                min_forb_clearance = min(row["min_distance_angstrom"] for row in forb_details)

    # 9. Build filters & strict gx.candidate_cohort/1
    has_forbidden = bool(effective_mode == "complex" and (spec.get("forbidden_residues") or []))
    if not has_forbidden:
        forb_ok = True
        forb_reason = "No forbidden residues evaluated in this mode (N/A)"
    elif missing_forb:
        forb_ok = False
        forb_reason = f"Forbidden residue(s) could not be mapped in refolded model: {', '.join(missing_forb)}"
    else:
        forb_ok = (min_forb_clearance is not None and min_forb_clearance >= args.forbidden_clearance_angstrom)
        forb_reason = (
            f"Post-refold min forbidden heavy-atom distance {min_forb_clearance} A "
            f"{'>=' if forb_ok else '<'} {args.forbidden_clearance_angstrom} A"
        )

    filters = [
        {
            "filter": "post_refold_closure",
            "passed": bool(post_closed),
            "capability": CAPABILITY,
            "measured": post_bond,
            "threshold": f"[{lo}, {hi}] A",
            "reason": (
                f"Post-refold C_last-N_first = {post_bond} A ({'closed; _struct_conn appended' if post_closed else 'outside range; _struct_conn omitted'})"
                if post_bond is not None else "Missing terminal C or N atom in refolded model"
            ),
        },
        {
            "filter": "post_refold_forbidden_clearance",
            "passed": bool(forb_ok),
            "capability": CAPABILITY,
            "measured": min_forb_clearance,
            "threshold": args.forbidden_clearance_angstrom if has_forbidden else None,
            "reason": forb_reason,
        },
    ]
    passed_all = all(f["passed"] for f in filters)

    # Deterministic scores[] indices matching methods/macrocycle-boltz2-cofold-eval.json metric_specs
    scores = [
        {
            "metric": "post_refold_closed",
            "value": 1 if post_closed else 0,
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"mode": effective_mode, "chemistry": chemistry},
        },
        {
            "metric": "binder_backbone_rmsd_angstrom",
            "value": binder_ca_rmsd,
            "unit": "angstrom",
            "capability": CAPABILITY,
            "higher_is_better": False,
            "scope": {"alignment": "binder_CA", "binder_chain": binder_chain},
        },
        {
            "metric": "binder_mean_plddt",
            "value": binder_mean_plddt,
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"scale": "0_to_100", "binder_chain": binder_chain},
        },
        {
            "metric": "iptm",
            "value": iptm,
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"mode": effective_mode},
        },
        {
            "metric": "mean_ipae_angstrom",
            "value": mean_ipae,
            "unit": "angstrom",
            "capability": CAPABILITY,
            "higher_is_better": False,
            "scope": {"mode": effective_mode},
        },
        {
            "metric": "delta_sasa_angstrom2",
            "value": delta_sasa,
            "unit": "angstrom2",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"mode": effective_mode, "probe_angstrom": PROBE_RADIUS},
        },
        {
            "metric": "hotspot_coverage_fraction",
            "value": hotspot_coverage,
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"cutoff_angstrom": float(args.hotspot_contact_cutoff), "hotspot_count": len(spec.get("hotspot_residues") or [])},
        },
        {
            "metric": "post_refold_min_forbidden_clearance_angstrom",
            "value": min_forb_clearance,
            "unit": "angstrom",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"threshold_angstrom": float(args.forbidden_clearance_angstrom), "forbidden_count": len(spec.get("forbidden_residues") or [])},
        },
        {
            "metric": "complex_binder_pose_rmsd_angstrom",
            "value": complex_pose_rmsd,
            "unit": "angstrom",
            "capability": CAPABILITY,
            "higher_is_better": False,
            "scope": {"alignment": "target_CA", "mode": effective_mode},
        },
        {
            "metric": "complex_plddt",
            "value": complex_plddt,
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"scale": "0_to_100"},
        },
        {
            "metric": "ptm",
            "value": ptm,
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"mode": effective_mode},
        },
        {
            "metric": "hotspot_contacts_count",
            "value": hotspot_contacts_count,
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"cutoff_angstrom": float(args.hotspot_contact_cutoff)},
        },
    ]

    canonical_seq = duval_least_rotation(binder_seq) if chemistry == "head_to_tail_amide" else binder_seq
    canonical_key = f"head_tail:{canonical_seq}" if chemistry == "head_to_tail_amide" else f"{chemistry}:{canonical_seq}"

    closure_obj: dict[str, Any] = {
        "declared_connections": declared_connections,
        "bond_length_in_range": bool(post_closed),
        "accepted_range_angstrom": [float(lo), float(hi)],
    }
    if post_bond is not None:
        closure_obj["bond_length_angstrom"] = float(post_bond)

    limitation_parts = [
        "Boltz-2 orthogonal refolding ran in single-sequence mode (msa: empty) with explicit cyclic: true "
        "on the macrocycle chain.",
        "Computational co-folding confidence (pLDDT, ipTM, iPAE, RMSD, delta-SASA) evaluates structural "
        "compatibility only and never demonstrates experimental binding affinity, permeability, stability, "
        "or biological activity.",
    ]
    if d_aa_mapped:
        d_summary = ", ".join(
            f"{item['comp_id']}{item['auth_seq_id']}->{item['mapped_l_aa']}"
            for item in d_aa_mapped
        )
        limitation_parts.append(
            f"D-CHIRALITY PROXY LIMITATION: {len(d_aa_mapped)} D-amino acid residue(s) in the input "
            f"({d_summary}) "
            "were mapped to L-enantiomer 1-letter codes for Boltz-2 protein-chain refolding; RMSD against "
            "a mixed-chirality experimental structure reflects L-proxy geometry rather than native D-chirality."
        )

    cohort = {
        "schema": "gx.candidate_cohort/1",
        "cohort_id": f"boltz2-{started:%Y%m%dT%H%M%SZ}-s{args.seed}",
        "target_id": str(spec.get("target_id") or args.structure.stem),
        "produced_by": {
            "capability": CAPABILITY,
            "env_id": ENV_ID,
            "model_identity": {
                "model": "boltz2",
                "mode": effective_mode,
                "cyclic": is_cyclic,
                "msa": "empty",
                "use_potentials": True,
                "no_kernels": True,
                "recycling_steps": int(args.recycling_steps),
                "sampling_steps": int(args.sampling_steps),
                "diffusion_samples": int(args.diffusion_samples),
                "binder_chain": binder_chain,
                "target_chains": ",".join(target_chains),
                "d_amino_acids_mapped_to_l": len(d_aa_mapped),
            },
            "randomness": {"mode": "seeded", "seed": int(args.seed)},
        },
        "candidates": [
            {
                "candidate_id": "boltz2-000",
                "chemistry": chemistry,
                "sequence": binder_seq,
                "length": binder_len,
                "canonical_entity_key": canonical_key,
                "closure": closure_obj,
                "structure": {
                    "artifact_ref": "refolded-complex.cif",
                    "format": "mmcif",
                    "sha256": refolded_sha,
                },
                "provenance_routes": [
                    {
                        "stage": "fold_evaluation",
                        "capability": CAPABILITY,
                        "note": f"Boltz-2 {effective_mode} refold (cyclic={is_cyclic}, seed={args.seed}, post_closed={post_closed})",
                    },
                    {
                        "stage": "interface_evaluation",
                        "capability": CAPABILITY,
                        "note": f"Kabsch RMSD, pLDDT, ipTM, iPAE, Shrake-Rupley dSASA, hotspot & forbidden clearance",
                    },
                ],
                "scores": scores,
                "filters": filters,
            }
        ],
        "denominators": {
            "generated": int(args.diffusion_samples),
            "distinct_entities": 1,
            "evaluated": 1,
            "passed": 1 if passed_all else 0,
            "stage_counts": [
                {"stage": "fold_evaluation", "entered": 1, "survived": 1 if post_closed else 0},
                {"stage": "interface_evaluation", "entered": 1 if post_closed else 0, "survived": 1 if passed_all else 0},
            ],
        },
        "limitations": " ".join(limitation_parts),
    }

    metrics_report = {
        "schema": "gx.macrocycle-cofold-eval/1",
        "capability": CAPABILITY,
        "target_id": cohort["target_id"],
        "mode": effective_mode,
        "binder_chain": binder_chain,
        "target_chains": target_chains,
        "chemistry": chemistry,
        "binder_sequence": binder_seq,
        "canonical_entity_key": canonical_key,
        "d_amino_acids_mapped_to_l": d_aa_mapped,
        "post_refold_closure_bond_angstrom": post_bond,
        "post_refold_closed": post_closed,
        "struct_conn_appended": bool(declared_connections > 0),
        "binder_backbone_rmsd_angstrom": binder_ca_rmsd,
        "complex_binder_pose_rmsd_angstrom": complex_pose_rmsd,
        "binder_mean_plddt": binder_mean_plddt,
        "complex_plddt": complex_plddt,
        "iptm": iptm,
        "ptm": ptm,
        "mean_ipae_angstrom": mean_ipae,
        "delta_sasa_angstrom2": delta_sasa,
        "sasa_detail": sasa_detail,
        "hotspot_contacts_count": hotspot_contacts_count,
        "hotspot_coverage_fraction": hotspot_coverage,
        "hotspot_details": hotspot_details,
        "post_refold_min_forbidden_clearance_angstrom": min_forb_clearance,
        "forbidden_details": forb_details,
        "missing_forbidden_residues": missing_forb,
        "boltz2_confidence_raw": conf_data,
        "refolded_complex_sha256": refolded_sha,
    }

    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "interface-metrics.json").write_text(json.dumps(metrics_report, indent=2) + "\n", encoding="utf-8")
    shutil.rmtree(work_dir, ignore_errors=True)

    print(json.dumps({
        "mode": effective_mode,
        "post_refold_closure_bond_angstrom": post_bond,
        "post_refold_closed": post_closed,
        "binder_backbone_rmsd_angstrom": binder_ca_rmsd,
        "complex_binder_pose_rmsd_angstrom": complex_pose_rmsd,
        "binder_mean_plddt": binder_mean_plddt,
        "iptm": iptm,
        "mean_ipae_angstrom": mean_ipae,
        "delta_sasa_angstrom2": delta_sasa,
        "hotspot_coverage_fraction": hotspot_coverage,
        "post_refold_min_forbidden_clearance_angstrom": min_forb_clearance,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
