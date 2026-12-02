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
5. Emits gx.candidate_cohort/4, refolded-complex.cif, refolded/, interface-metrics.json,
   and upstream-run.log.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import gzip
import hashlib
import inspect
import json
import math
import os
import re
import shutil
import uuid
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

CAPABILITY = "macrocycle-boltz2-cofold-eval@5"
ENV_ID = "boltz2_latest"
EXPECTED_BOLTZ_SCHEMA_SHA256 = "c0dae4c89c4c4a22175a433b5a0c68860329d2a292c76224328bdde19b73b743"
AMIDE_RANGE = (1.28, 1.38)
DISULFIDE_RANGE = (1.93, 2.13)
SIDECHAIN_LACTAM_RANGE = (1.28, 1.38)
THIOETHER_RANGE = (1.72, 1.92)
CHIRALITY_VOLUME_THRESHOLD = 0.5
DEFAULT_CLASH_CUTOFF = 2.0
HOTSPOT_ORIGINS = ("pi_specified", "researcher_explicit", "auto_surface_heuristic")
GX_ANNOTATION_MARKER = "GX_DERIVED_CLOSURE_ANNOTATION"
GX_ANNOTATION_COMMENT = "# GX_ADDED_STRUCT_CONN_ANNOTATION"
GX_ANNOTATION_CONN_ID = "covale_gx1"
CA_C_N_ANGLE_RANGE = (85.0, 155.0)
C_N_CA_ANGLE_RANGE = (85.0, 180.0)
O_C_N_ANGLE_RANGE = (85.0, 160.0)
MIN_CLOSING_CA_CA = 2.2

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
                "atoms": {}, "heavy_coords": [], "heavy_elements": [], "heavy_atoms": [],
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
                b["heavy_atoms"].append((a["atom_name"], a["xyz"]))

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
        GX_ANNOTATION_COMMENT,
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
        "_struct_conn.details",
        "_struct_conn.pdbx_dist_value",
        (
            f"{GX_ANNOTATION_CONN_ID} covale {l_asym_last} {last['comp_id']} {l_seq_last} C "
            f"{last['chain']} {last['comp_id']} {last['auth_seq_id']} 1_555 "
            f"{l_asym_first} {first['comp_id']} {l_seq_first} N "
            f"{first['chain']} {first['comp_id']} {first['auth_seq_id']} 1_555 "
            f"{GX_ANNOTATION_MARKER} {bond_dist:.3f}"
        ),
        "#",
    ])
    return cif_text.rstrip() + "\n" + block + "\n"


def _angle_deg(
    a: tuple[float, float, float] | None,
    b: tuple[float, float, float] | None,
    c: tuple[float, float, float] | None,
) -> float | None:
    if a is None or b is None or c is None:
        return None
    v1 = (a[0] - b[0], a[1] - b[1], a[2] - b[2])
    v2 = (c[0] - b[0], c[1] - b[1], c[2] - b[2])
    n1 = math.sqrt(v1[0] * v1[0] + v1[1] * v1[1] + v1[2] * v1[2])
    n2 = math.sqrt(v2[0] * v2[0] + v2[1] * v2[1] + v2[2] * v2[2])
    if n1 <= 1e-12 or n2 <= 1e-12 or not (math.isfinite(n1) and math.isfinite(n2)):
        return None
    cos_val = (v1[0] * v2[0] + v1[1] * v2[1] + v1[2] * v2[2]) / (n1 * n2)
    cos_val = max(-1.0, min(1.0, cos_val))
    ang = math.degrees(math.acos(cos_val))
    return ang if math.isfinite(ang) else None


def evaluate_chemical_geometry(
    binder_residues: list[dict[str, Any]],
    chemistry: str,
) -> dict[str, Any]:
    """Chemical bonding geometry sanity checks for post-refold head-to-tail amide closure."""
    if chemistry != "head_to_tail_amide":
        return {
            "oxt_absent_at_c_terminus": None,
            "ca_c_n_angle_deg": None,
            "c_n_ca_angle_deg": None,
            "o_c_n_angle_deg": None,
            "closing_ca_distance_angstrom": None,
            "angles_valid": None,
            "passed": True,
            "issues": [],
        }

    if len(binder_residues) < 2:
        return {
            "oxt_absent_at_c_terminus": None,
            "ca_c_n_angle_deg": None,
            "c_n_ca_angle_deg": None,
            "o_c_n_angle_deg": None,
            "closing_ca_distance_angstrom": None,
            "angles_valid": False,
            "passed": False,
            "issues": ["Refolded binder chain has fewer than 2 residues for closing chemical geometry checks"],
        }

    first, last = binder_residues[0], binder_residues[-1]
    issues: list[str] = []

    oxt_absent = "OXT" not in last["atoms"]
    if not oxt_absent:
        issues.append(
            f"Post-refold residual free C-terminal carboxyl oxygen OXT present on closing residue "
            f"{last['comp_id']}{last['auth_seq_id']} (incompatible with cyclized head-to-tail amide)"
        )

    ca_l = last["atoms"].get("CA")
    c_l = last["atoms"].get("C")
    o_l = last["atoms"].get("O")
    n_f = first["atoms"].get("N")
    ca_f = first["atoms"].get("CA")

    ca_c_n = _angle_deg(ca_l, c_l, n_f)
    c_n_ca = _angle_deg(c_l, n_f, ca_f)
    o_c_n = _angle_deg(o_l, c_l, n_f)
    ca_ca = math.dist(ca_l, ca_f) if (ca_l is not None and ca_f is not None) else None
    if ca_ca is not None and not math.isfinite(ca_ca):
        ca_ca = None

    angle_checks_run = 0
    angles_ok = True
    if ca_c_n is not None:
        angle_checks_run += 1
        if not (CA_C_N_ANGLE_RANGE[0] <= ca_c_n <= CA_C_N_ANGLE_RANGE[1]):
            angles_ok = False
            issues.append(
                f"Post-refold closing angle CA(last)-C(last)-N(first)={ca_c_n:.2f} deg outside "
                f"[{CA_C_N_ANGLE_RANGE[0]}, {CA_C_N_ANGLE_RANGE[1]}] deg"
            )
    if c_n_ca is not None:
        angle_checks_run += 1
        if not (C_N_CA_ANGLE_RANGE[0] <= c_n_ca <= C_N_CA_ANGLE_RANGE[1]):
            angles_ok = False
            issues.append(
                f"Post-refold closing angle C(last)-N(first)-CA(first)={c_n_ca:.2f} deg outside "
                f"[{C_N_CA_ANGLE_RANGE[0]}, {C_N_CA_ANGLE_RANGE[1]}] deg"
            )
    if o_c_n is not None:
        angle_checks_run += 1
        if not (O_C_N_ANGLE_RANGE[0] <= o_c_n <= O_C_N_ANGLE_RANGE[1]):
            angles_ok = False
            issues.append(
                f"Post-refold closing angle O(last)-C(last)-N(first)={o_c_n:.2f} deg outside "
                f"[{O_C_N_ANGLE_RANGE[0]}, {O_C_N_ANGLE_RANGE[1]}] deg"
            )
    if angle_checks_run == 0:
        angles_ok = False
        issues.append("Missing backbone atoms (CA/C/N) required to compute post-refold closing peptide angles")

    if ca_ca is not None and ca_ca < MIN_CLOSING_CA_CA:
        issues.append(
            f"Post-refold closing CA(last)-CA(first) distance {ca_ca:.4f} A < {MIN_CLOSING_CA_CA} A (non-physical collapse)"
        )

    passed = bool(oxt_absent and angles_ok and (ca_ca is None or ca_ca >= MIN_CLOSING_CA_CA) and not issues)
    return {
        "oxt_absent_at_c_terminus": oxt_absent,
        "ca_c_n_angle_deg": ca_c_n,
        "c_n_ca_angle_deg": c_n_ca,
        "o_c_n_angle_deg": o_c_n,
        "closing_ca_distance_angstrom": ca_ca,
        "angles_valid": angles_ok,
        "passed": passed,
        "issues": issues,
    }


def load_optional_parent_cohort(
    parent_cohort_arg: str,
    target_spec_sha: str,
) -> tuple[dict[str, Any] | None, Path | None, str | None]:
    raw = (parent_cohort_arg or "").strip()
    if not raw:
        return None, None, None
    pc_path = Path(raw)
    if not pc_path.is_file():
        raise Refused(f"parent_cohort file not found at {pc_path}")
    pc_doc = json.loads(pc_path.read_text(encoding="utf-8"))
    if not isinstance(pc_doc, dict):
        raise Refused("parent_cohort JSON must be an object")
    pc_schema = pc_doc.get("schema")
    if isinstance(pc_schema, str) and pc_schema.startswith("gx.candidate_cohort/"):
        return pc_doc, pc_path, sha256_file(pc_path)
    if pc_schema in ("gx.target_spec/1", "gx.target_spec/2"):
        if sha256_file(pc_path) != target_spec_sha:
            raise Refused(
                "parent_cohort input carries a gx.target_spec document whose SHA-256 differs from target_spec"
            )
        return None, None, None
    raise Refused(
        f"parent_cohort must declare schema 'gx.candidate_cohort/*' (or target_spec fallback), got {pc_schema!r}"
    )


def match_upstream_candidate(
    parent_cohort: dict[str, Any] | None,
    input_structure_sha256: str,
    canonical_key: str,
    parent_member_id: str | None = None,
) -> dict[str, Any] | None:
    """Resolve the parent of these exact coordinate bytes. Sequence identity alone is insufficient."""
    if parent_cohort is None:
        if parent_member_id:
            raise Refused("conformer_structure_hash_mismatch: conformer_member_id_mismatch: a requested member requires a parent cohort")
        return None
    if not isinstance(input_structure_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", input_structure_sha256):
        raise Refused("conformer_structure_hash_mismatch: missing SHA-256 of the coordinate input")
    if not canonical_key:
        raise Refused("conformer_structure_hash_mismatch: conformer_canonical_key_mismatch: missing coordinate-derived canonical key")

    matches = []
    matched_hash = False
    matched_molecule = False
    candidates = parent_cohort.get("candidates")
    if not isinstance(candidates, list):
        raise Refused("conformer_structure_hash_mismatch: parent must supply candidate records")
    for candidate in candidates:
        if not isinstance(candidate, dict):
            raise Refused("conformer_structure_hash_mismatch: malformed parent candidate record")
        # Grouped cohorts may carry several physical conformers for one molecule.
        # Only the molecule key belongs to the group. All conformer evidence is member-local.
        group_key = candidate.get("canonical_entity_key")
        members = candidate.get("conformer_members", [candidate])
        if not isinstance(members, list) or not all(isinstance(member, dict) for member in members):
            raise Refused("conformer_structure_hash_mismatch: malformed parent conformer members")
        for member in members:
            lineage = member.get("evaluation_lineage") or {}
            evidence = member.get("topology_evidence") or {}
            if not all(isinstance(record, dict) for record in (lineage, evidence)):
                raise Refused("conformer_structure_hash_mismatch: malformed parent coordinate evidence")
            topology = evidence.get("raw_model_connectivity") or {}
            if not isinstance(topology, dict):
                raise Refused("conformer_structure_hash_mismatch: malformed parent topology evidence")
            # Input hashes and generic artifact hashes do not identify a raw or annotated conformer.
            hashes = []
            for source in (member, lineage, topology):
                hashes.extend((source.get("raw_structure_sha256"), source.get("annotated_structure_sha256")))
            if input_structure_sha256 not in hashes:
                continue
            matched_hash = True
            key = member.get("canonical_entity_key", group_key)
            if (key != canonical_key or (group_key is not None and group_key != key)
                    or lineage.get("canonical_entity_key", key) != key):
                continue
            matched_molecule = True
            identity = member.get("member_id") or lineage.get("member_id") or member.get("candidate_id")
            if not isinstance(identity, str) or not identity:
                raise Refused("conformer_structure_hash_mismatch: conformer_member_id_mismatch: parent has no conformer identity")
            if lineage.get("member_id") not in (None, identity):
                raise Refused("conformer_structure_hash_mismatch: conformer_member_id_mismatch: parent has conflicting member identities")
            if parent_member_id and parent_member_id != identity:
                continue
            matches.append({**member, "member_id": identity, "canonical_entity_key": key})
    if len(matches) > 1:
        raise Refused("conformer_structure_hash_mismatch: ambiguous_parent_conformer: multiple parent members match these coordinate bytes")
    if not matches:
        if not matched_hash:
            raise Refused("conformer_structure_hash_mismatch: parent has no member with this structure SHA-256")
        if not matched_molecule:
            raise Refused("conformer_structure_hash_mismatch: conformer_canonical_key_mismatch: parent disagrees with the coordinate-derived molecule")
        raise Refused("conformer_structure_hash_mismatch: conformer_member_id_mismatch: selected identity does not match this structure and molecule")
    return matches[0]


def parent_match_evidence(parent: dict[str, Any] | None, input_sha: str) -> dict[str, Any] | None:
    if parent is None:
        return None
    return {
        "matched_sha256": input_sha,
        "canonical_entity_key": parent["canonical_entity_key"],
        "member_id": parent["member_id"],
        "parent_evaluation_id": parent.get("evaluation_id") or
                                (parent.get("evaluation_lineage") or {}).get("evaluation_id"),
    }


def make_evaluation_id(
    *,
    capability: str,
    cohort_id: str,
    canonical_entity_key: str,
    member_id: str,
    input_structure_sha256: str,
    target_spec_sha256: str,
    evaluation_criteria_sha256: str | None,
    parent_cohort_sha256: str | None,
    raw_structure_sha256: str | None,
    annotated_structure_sha256: str | None,
    criteria_digest: str,
    seed: int,
    mode: str,
) -> str:
    payload = {
        "capability": capability,
        "cohort_id": cohort_id,
        "canonical_entity_key": canonical_entity_key,
        "member_id": member_id,
        "input_structure_sha256": input_structure_sha256,
        "target_spec_sha256": target_spec_sha256,
        "evaluation_criteria_sha256": evaluation_criteria_sha256,
        "parent_cohort_sha256": parent_cohort_sha256,
        "raw_structure_sha256": raw_structure_sha256,
        "annotated_structure_sha256": annotated_structure_sha256,
        "criteria_digest": criteria_digest,
        "seed": seed,
        "mode": mode,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"eval-{digest[:24]}"


def _row_matches_residue_atom(
    row: dict[str, str],
    prefix: str,
    res: dict[str, Any],
    atom_want: str | None = None,
) -> bool:
    atom = _clean(row.get(f"{prefix}_label_atom_id")) or _clean(row.get(f"{prefix}_auth_atom_id"))
    if atom_want is not None and atom != atom_want:
        return False
    sym = _clean(row.get(f"{prefix}_symmetry"), "1_555")
    if sym not in ("1_555", "", ".", "?"):
        return False
    ach = _clean(row.get(f"{prefix}_auth_asym_id"))
    aseq = _to_int(row.get(f"{prefix}_auth_seq_id"))
    if ach == res["chain"] and aseq == res["auth_seq_id"]:
        return True
    lch = _clean(row.get(f"{prefix}_label_asym_id"))
    lseq = _to_int(row.get(f"{prefix}_label_seq_id"))
    res_lseq = res["label_seq_id"] if res["label_seq_id"] is not None else res["seq_idx"]
    if lch in (res["label_asym_id"], res["chain"]) and lseq in (res_lseq, res["auth_seq_id"]):
        return True
    return False


def find_closure_struct_conn_ids(
    struct_conns: list[dict[str, str]],
    binder_residues: list[dict[str, Any]],
    chemistry: str,
) -> list[str]:
    """Inspect raw model _struct_conn BEFORE any GX post-processing annotation."""
    if len(binder_residues) < 2 or not struct_conns or chemistry == "linear":
        return []
    matched: list[str] = []
    if chemistry == "head_to_tail_amide":
        first, last = binder_residues[0], binder_residues[-1]
        for row in struct_conns:
            if _clean(row.get("conn_type_id")).lower() != "covale":
                continue
            fwd = _row_matches_residue_atom(row, "ptnr1", last, "C") and _row_matches_residue_atom(row, "ptnr2", first, "N")
            rev = _row_matches_residue_atom(row, "ptnr1", first, "N") and _row_matches_residue_atom(row, "ptnr2", last, "C")
            if fwd or rev:
                matched.append(_clean(row.get("id")) or f"covale_{len(matched) + 1}")
    elif chemistry == "disulfide":
        for row in struct_conns:
            if _clean(row.get("conn_type_id")).lower() not in ("disulf", "covale"):
                continue
            p1_i = next((i for i, r in enumerate(binder_residues) if _row_matches_residue_atom(row, "ptnr1", r, "SG")), None)
            p2_i = next((i for i, r in enumerate(binder_residues) if _row_matches_residue_atom(row, "ptnr2", r, "SG")), None)
            if p1_i is not None and p2_i is not None and p1_i != p2_i:
                matched.append(_clean(row.get("id")) or f"disulf_{len(matched) + 1}")
    else:
        for row in struct_conns:
            if _clean(row.get("conn_type_id")).lower() != "covale":
                continue
            p1_i = next((i for i, r in enumerate(binder_residues) if _row_matches_residue_atom(row, "ptnr1", r)), None)
            p2_i = next((i for i, r in enumerate(binder_residues) if _row_matches_residue_atom(row, "ptnr2", r)), None)
            if p1_i is not None and p2_i is not None and abs(p1_i - p2_i) > 1:
                matched.append(_clean(row.get("id")) or f"covale_{len(matched) + 1}")
    return matched


def count_intra_ring_clashes(
    binder_residues: list[dict[str, Any]],
    closing_pair: tuple[int, int] | None,
    cutoff: float,
) -> tuple[int, list[dict[str, Any]]]:
    n = len(binder_residues)
    excluded: set[tuple[int, int]] = set()
    for i in range(n - 1):
        excluded.add((i, i + 1))
    if closing_pair is not None:
        excluded.add((min(closing_pair), max(closing_pair)))

    clash_count = 0
    examples: list[dict[str, Any]] = []
    for i in range(n):
        hi = binder_residues[i]["heavy_atoms"]
        for j in range(i + 1, n):
            if (i, j) in excluded:
                continue
            hj = binder_residues[j]["heavy_atoms"]
            for an1, p1 in hi:
                for an2, p2 in hj:
                    d = math.dist(p1, p2)
                    if math.isfinite(d) and d < cutoff:
                        clash_count += 1
                        if len(examples) < 50:
                            examples.append({
                                "res1": f"{binder_residues[i]['comp_id']}{binder_residues[i]['auth_seq_id']}:{an1}",
                                "res2": f"{binder_residues[j]['comp_id']}{binder_residues[j]['auth_seq_id']}:{an2}",
                                "distance_angstrom": d,
                            })
    return clash_count, examples


def detect_chains(
    chains: dict[str, list[dict[str, Any]]],
    spec: dict[str, Any],
    mode_arg: str,
    requested_binder: str,
) -> tuple[str, str, list[str]]:
    """Return (fold_mode, binder_chain, target_chains).

    Does not silently treat a single-chain missing-receptor input as valid complex coverage;
    callers check target_chains and receptor_missing against required evaluation dimensions.
    """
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

    if mode_arg == "monomer" or len(chains) == 1:
        return "monomer", binder, []

    targets = [c for c in spec_targets if c != binder]
    if not targets:
        targets = [c for c in sorted(chains) if c != binder]
    return "complex", binder, list(dict.fromkeys(targets))


def resolve_explicit_closure_endpoints(
    spec: dict[str, Any],
    binder_chain: str,
    binder_residues: list[dict[str, Any]],
    in_conns: list[dict[str, str]],
    chemistry: str,
) -> tuple[list[dict[str, Any]], bool, list[str]]:
    """Resolve explicit specified covalent closure endpoints without guessing closest decoy pairs."""
    n_res = len(binder_residues)
    if chemistry == "linear":
        return [], True, []
    if chemistry == "head_to_tail_amide":
        if n_res < 2:
            return [], False, ["Head-to-tail macrocycle requires >= 2 residues"]
        return [{
            "kind": "head_to_tail_amide",
            "atom1": [binder_chain, n_res, "C"],
            "atom2": [binder_chain, 1, "N"],
            "source": "head_to_tail_cyclic_definition",
        }], True, []

    dc = spec.get("design_constraints") or {}
    raw_eps = dc.get("closure_endpoints") or dc.get("bond_endpoints") or dc.get("covalent_bonds")
    bonds: list[dict[str, Any]] = []
    missing: list[str] = []

    def _norm_endpoint(ep: Any) -> list[Any] | None:
        if isinstance(ep, (list, tuple)) and len(ep) == 3:
            ch = str(ep[0]).strip() or binder_chain
            try:
                pos = int(ep[1])
            except (TypeError, ValueError):
                return None
            atom = str(ep[2]).strip().upper()
            return [ch, pos, atom] if atom else None
        if isinstance(ep, dict):
            ch = str(ep.get("chain") or binder_chain).strip()
            raw_pos = ep.get("position") or ep.get("seq_idx") or ep.get("residue_number") or ep.get("res_idx")
            atom = str(ep.get("atom") or ep.get("atom_name") or "").strip().upper()
            try:
                pos = int(raw_pos)
            except (TypeError, ValueError):
                return None
            return [ch, pos, atom] if atom else None
        return None

    if isinstance(raw_eps, dict) and ("atom1" in raw_eps or "atom2" in raw_eps):
        raw_eps = [raw_eps]
    if isinstance(raw_eps, list) and raw_eps:
        for idx, item in enumerate(raw_eps):
            if not isinstance(item, dict):
                missing.append(f"closure_endpoints[{idx}] is not an object")
                continue
            a1 = _norm_endpoint(item.get("atom1") or item.get("endpoint1"))
            a2 = _norm_endpoint(item.get("atom2") or item.get("endpoint2"))
            if not a1 or not a2:
                missing.append(f"closure_endpoints[{idx}] missing complete atom1/atom2 [chain, 1_based_pos, atom_name]")
                continue
            if a1[0] != binder_chain or a2[0] != binder_chain:
                missing.append(f"closure_endpoints[{idx}] chain ({a1[0]}, {a2[0]}) != binder chain {binder_chain}")
                continue
            if not (1 <= a1[1] <= n_res and 1 <= a2[1] <= n_res) or a1[1] == a2[1]:
                missing.append(f"closure_endpoints[{idx}] residue indices ({a1[1]}, {a2[1]}) out of range 1..{n_res}")
                continue
            bonds.append({"kind": chemistry, "atom1": a1, "atom2": a2, "source": "target_spec.design_constraints"})
        return bonds, (len(bonds) > 0 and len(missing) == 0), missing

    # Fallback ONLY to unambiguous native non-GX _struct_conn on the binder chain matching this chemistry
    auth_to_pos = {(r["chain"], r["auth_seq_id"]): r["seq_idx"] for r in binder_residues}
    label_to_pos = {(r["label_asym_id"], r["label_seq_id"]): r["seq_idx"] for r in binder_residues if r.get("label_seq_id") is not None}
    native_matches: list[dict[str, Any]] = []
    for c in in_conns or ():
        ctype = _clean(c.get("conn_type_id")).lower()
        det = _clean(c.get("details")).strip()
        cid = _clean(c.get("id")).strip().lower()
        if det == GX_ANNOTATION_MARKER or cid.startswith("covale_gx"):
            continue
        if chemistry == "disulfide" and ctype not in ("disulf", "covale"):
            continue
        if chemistry != "disulfide" and ctype != "covale":
            continue
        a1_name = (_clean(c.get("ptnr1_label_atom_id")) or _clean(c.get("ptnr1_auth_atom_id"))).upper()
        a2_name = (_clean(c.get("ptnr2_label_atom_id")) or _clean(c.get("ptnr2_auth_atom_id"))).upper()
        if chemistry == "disulfide" and (a1_name != "SG" or a2_name != "SG"):
            continue
        ch1 = _clean(c.get("ptnr1_auth_asym_id")) or _clean(c.get("ptnr1_label_asym_id"))
        ch2 = _clean(c.get("ptnr2_auth_asym_id")) or _clean(c.get("ptnr2_label_asym_id"))
        if ch1 != binder_chain or ch2 != binder_chain:
            continue
        s1 = _to_int(c.get("ptnr1_auth_seq_id"))
        s2 = _to_int(c.get("ptnr2_auth_seq_id"))
        p1 = auth_to_pos.get((ch1, s1)) if s1 is not None else label_to_pos.get((ch1, _to_int(c.get("ptnr1_label_seq_id"))))
        p2 = auth_to_pos.get((ch2, s2)) if s2 is not None else label_to_pos.get((ch2, _to_int(c.get("ptnr2_label_seq_id"))))
        if p1 and p2 and p1 != p2 and a1_name and a2_name:
            native_matches.append({
                "kind": chemistry,
                "atom1": [binder_chain, int(p1), a1_name],
                "atom2": [binder_chain, int(p2), a2_name],
                "source": "input_native_struct_conn",
            })
    if len(native_matches) == 1:
        return native_matches, True, []
    if len(native_matches) > 1:
        return [], False, [
            f"Multiple ({len(native_matches)}) native covalent bonds on chain {binder_chain}; "
            f"explicit target_spec.design_constraints.closure_endpoints is required for {chemistry}."
        ]
    return [], False, [
        f"Missing required explicit closure_endpoints for chemistry={chemistry!r} (refusing closest-pair decoy heuristic)."
    ]


def plan_boltz2_request_and_modifications(
    *,
    fold_mode: str,
    target_chains: list[str],
    input_chains: dict[str, list[dict[str, Any]]],
    binder_chain: str,
    chemistry: str,
    explicit_bonds: list[dict[str, Any]],
    mols_dir: Path,
) -> tuple[dict[str, Any], str, dict[str, Any], list[dict[str, Any]]]:
    """Construct Boltz-2 YAML dict + text using native CCD modifications when available in mols_dir.

    Returns (yaml_doc, yaml_text, expected_chains, proxy_substitutions).
    """
    is_cyclic = (chemistry == "head_to_tail_amide")
    ordered = ([*target_chains, binder_chain] if fold_mode == "complex" else [binder_chain])
    sequences_list: list[dict[str, Any]] = []
    expected_chains: dict[str, Any] = {}
    proxy_substitutions: list[dict[str, Any]] = []

    for ch in ordered:
        rlist = input_chains[ch]
        seq1 = "".join(r["aa1"] for r in rlist)
        mods: list[dict[str, Any]] = []
        expected_res: list[str] = []
        for idx, r in enumerate(rlist, start=1):
            comp = r["comp_id"].upper()
            if comp in L_AA3:
                expected_res.append(comp)
            elif (mols_dir / f"{comp}.pkl").is_file():
                mods.append({"position": idx, "ccd": comp})
                expected_res.append(comp)
            else:
                # Unsupported CCD absent from local boltz-cache/mols -> proxy recorded, blocks promotion!
                fallback_comp = next((k for k, v in L_AA3.items() if v == r["aa1"]), "ALA")
                proxy_substitutions.append({
                    "chain": ch,
                    "position": idx,
                    "auth_seq_id": r["auth_seq_id"],
                    "comp_id": comp,
                    "mapped_l_aa": r["aa1"],
                    "reason": f"CCD {comp}.pkl absent from {mols_dir}",
                })
                expected_res.append(fallback_comp)
        ch_cyclic = bool(is_cyclic and ch == binder_chain)
        prot_entry: dict[str, Any] = {
            "id": ch,
            "sequence": seq1,
            "msa": "empty",
        }
        if ch_cyclic:
            prot_entry["cyclic"] = True
        if mods:
            prot_entry["modifications"] = mods
        sequences_list.append({"protein": prot_entry})
        expected_chains[ch] = {
            "sequence": seq1,
            "cyclic": ch_cyclic,
            "cyclic_period": len(seq1) if ch_cyclic else 0,
            "modifications": mods,
            "expected_residues": expected_res,
        }

    yaml_doc: dict[str, Any] = {"version": 1, "sequences": sequences_list}
    bond_constraints: list[dict[str, Any]] = []
    if chemistry not in ("linear", "head_to_tail_amide"):
        for b in explicit_bonds:
            bond_constraints.append({"bond": {"atom1": list(b["atom1"]), "atom2": list(b["atom2"])}})
    if bond_constraints:
        yaml_doc["constraints"] = bond_constraints

    # Render clean deterministic YAML matching yaml_doc identically
    lines = ["version: 1", "sequences:"]
    for item in sequences_list:
        p = item["protein"]
        lines.extend([
            "  - protein:",
            f"      id: {p['id']}",
            f"      sequence: {p['sequence']}",
            "      msa: empty",
        ])
        if p.get("cyclic"):
            lines.append("      cyclic: true")
        if p.get("modifications"):
            lines.append("      modifications:")
            for m in p["modifications"]:
                lines.append(f"        - position: {m['position']}")
                lines.append(f"          ccd: {m['ccd']}")
    if bond_constraints:
        lines.append("constraints:")
        for bc in bond_constraints:
            b = bc["bond"]
            a1, a2 = b["atom1"], b["atom2"]
            lines.extend([
                "  - bond:",
                f"      atom1: [{a1[0]}, {a1[1]}, {a1[2]}]",
                f"      atom2: [{a2[0]}, {a2[1]}, {a2[2]}]",
            ])
    yaml_text = "\n".join(lines) + "\n"
    return yaml_doc, yaml_text, expected_chains, proxy_substitutions


def verify_boltz_input_parse_graph(
    yaml_doc: dict[str, Any],
    expected_chains: dict[str, Any],
    explicit_bonds: list[dict[str, Any]],
    mols_dir: Path,
    *,
    chemistry: str = "head_to_tail_amide",
    expected_schema_sha: str = EXPECTED_BOLTZ_SCHEMA_SHA256,
) -> dict[str, Any]:
    """Run Boltz-2's ACTUAL local parse_boltz_schema and verify parsed chains, CCDs, cyclic flags,
    explicit bond constraints, and upstream same-sequence entity-merge collisions."""
    issues: list[str] = []
    same_seq_collision = False

    # Pre-check whether two chains in the same complex share 1-letter seq with differing mods/cyclic
    seq_sigs: dict[str, list[tuple[str, tuple, bool]]] = collections.defaultdict(list)
    for ch, exp in expected_chains.items():
        mod_sig = tuple((m["position"], m["ccd"]) for m in exp.get("modifications", ()))
        seq_sigs[exp["sequence"]].append((ch, mod_sig, bool(exp["cyclic"])))
    for seq_k, entries in seq_sigs.items():
        if len(entries) > 1 and len({(e[1], e[2]) for e in entries}) > 1:
            same_seq_collision = True
            issues.append(
                f"Same-sequence multi-entity chemical collision across chains {[e[0] for e in entries]}: "
                f"upstream boltz/data/parse/schema.py groups by (entity_type, sequence) ignoring modifications/cyclic."
            )

    try:
        from boltz.data.parse import schema as bschema
        from boltz.data.mol import load_canonicals
    except Exception as exc:
        return {
            "schema": "gx.boltz_parse_verification/1",
            "parser_module_path": None,
            "parser_module_sha256": None,
            "expected_parser_sha256": expected_schema_sha,
            "parser_pin_matched": False,
            "same_sequence_entity_collision": same_seq_collision,
            "parse_graph_confirmed": False,
            "parsed_chains": [],
            "parsed_bonds": [],
            "issues": [*issues, f"Failed to import boltz.data.parse.schema: {exc}"],
        }

    schema_path = Path(inspect.getfile(bschema)).resolve()
    actual_schema_sha = sha256_file(schema_path)
    parser_pin_matched = (actual_schema_sha == expected_schema_sha)
    if not parser_pin_matched:
        issues.append(
            f"Local boltz/data/parse/schema.py SHA-256 mismatch: observed {actual_schema_sha} != pinned {expected_schema_sha}"
        )

    parsed_chains: list[dict[str, Any]] = []
    parsed_bonds: list[list[Any]] = []
    try:
        ccd = load_canonicals(mols_dir)
        target = bschema.parse_boltz_schema("gx_parse_verify", yaml_doc, ccd, mol_dir=mols_dir, boltz_2=True)
        for ch in target.structure.chains:
            r0 = int(ch["res_idx"])
            rn = int(ch["res_num"])
            res_names = [str(target.structure.residues[i]["name"]) for i in range(r0, r0 + rn)]
            parsed_chains.append({
                "name": str(ch["name"]),
                "entity_id": int(ch["entity_id"]),
                "cyclic_period": int(ch["cyclic_period"]),
                "residues": res_names,
            })
        for b in target.structure.bonds:
            c1, r1, a1 = int(b["chain_1"]), int(b["res_1"]), int(b["atom_1"])
            c2, r2, a2 = int(b["chain_2"]), int(b["res_2"]), int(b["atom_2"])
            ch1 = target.structure.chains[c1]
            ch2 = target.structure.chains[c2]
            res1 = target.structure.residues[r1]
            res2 = target.structure.residues[r2]
            at1 = target.structure.atoms[a1]
            at2 = target.structure.atoms[a2]
            parsed_bonds.append([
                [str(ch1["name"]), int(res1["res_idx"]) + 1, str(res1["name"]), str(at1["name"])],
                [str(ch2["name"]), int(res2["res_idx"]) + 1, str(res2["name"]), str(at2["name"])],
            ])
    except Exception as exc:
        issues.append(f"parse_boltz_schema failed: {exc}")

    parsed_by_name = {c["name"]: c for c in parsed_chains}
    for ch, exp in expected_chains.items():
        pc = parsed_by_name.get(ch)
        if pc is None:
            issues.append(f"Parsed Boltz-2 graph missing expected chain {ch}")
            continue
        if pc["residues"] != exp["expected_residues"]:
            first_i = next(
                (i for i, (e, o) in enumerate(zip(exp["expected_residues"], pc["residues"]), start=1) if e != o),
                1,
            )
            issues.append(
                f"Chain {ch} parsed residue mismatch at pos {first_i}: expected {exp['expected_residues'][first_i-1:first_i]} "
                f"vs parsed {pc['residues'][first_i-1:first_i]}"
            )
            same_seq_collision = same_seq_collision or any(
                other["entity_id"] == pc["entity_id"] and other["name"] != ch for other in parsed_chains
            )
        if int(pc["cyclic_period"]) != int(exp["cyclic_period"]):
            issues.append(
                f"Chain {ch} parsed cyclic_period={pc['cyclic_period']} != expected {exp['cyclic_period']}"
            )
            same_seq_collision = same_seq_collision or any(
                other["entity_id"] == pc["entity_id"] and other["name"] != ch for other in parsed_chains
            )

    if chemistry not in ("linear", "head_to_tail_amide"):
        parsed_bond_pairs = {
            frozenset(((b[0][0], int(b[0][1]), b[0][3]), (b[1][0], int(b[1][1]), b[1][3])))
            for b in parsed_bonds
        }
        for exp_b in explicit_bonds:
            a1, a2 = exp_b["atom1"], exp_b["atom2"]
            key = frozenset(((str(a1[0]), int(a1[1]), str(a1[2])), (str(a2[0]), int(a2[1]), str(a2[2]))))
            if key not in parsed_bond_pairs:
                issues.append(
                    f"Expected explicit bond constraint {a1} <-> {a2} absent from parsed Boltz-2 bond graph"
                )

    return {
        "schema": "gx.boltz_parse_verification/1",
        "parser_module_path": str(schema_path),
        "parser_module_sha256": actual_schema_sha,
        "expected_parser_sha256": expected_schema_sha,
        "parser_pin_matched": parser_pin_matched,
        "same_sequence_entity_collision": same_seq_collision,
        "parse_graph_confirmed": bool(parser_pin_matched and not same_seq_collision and not issues),
        "expected_chains": expected_chains,
        "parsed_chains": parsed_chains,
        "expected_bonds": explicit_bonds,
        "parsed_bonds": parsed_bonds,
        "issues": issues,
    }


def measure_specified_closure_bond(
    binder_residues: list[dict[str, Any]],
    chemistry: str,
    explicit_bonds: list[dict[str, Any]],
    bond_range_override: list[float] | None = None,
) -> tuple[float | None, tuple[float, float], tuple[int, int] | None, str | None]:
    """Measure closure distance strictly at the specified covalent endpoints (NEVER closest decoy pair)."""
    if chemistry == "linear":
        return None, AMIDE_RANGE, None, None
    if chemistry == "head_to_tail_amide":
        lo, hi = (float(bond_range_override[0]), float(bond_range_override[1])) if (
            isinstance(bond_range_override, list) and len(bond_range_override) == 2
        ) else AMIDE_RANGE
        if len(binder_residues) < 2:
            return None, (lo, hi), None, "C_last-N_first"
        c_xyz = binder_residues[-1]["atoms"].get("C")
        n_xyz = binder_residues[0]["atoms"].get("N")
        dist = math.dist(c_xyz, n_xyz) if (c_xyz is not None and n_xyz is not None) else None
        if dist is not None and not math.isfinite(dist):
            dist = None
        return dist, (lo, hi), (0, len(binder_residues) - 1), "C_last-N_first"

    default_ranges = {
        "disulfide": DISULFIDE_RANGE,
        "sidechain_lactam": SIDECHAIN_LACTAM_RANGE,
        "isopeptide": SIDECHAIN_LACTAM_RANGE,
        "thioether": THIOETHER_RANGE,
    }
    lo, hi = (float(bond_range_override[0]), float(bond_range_override[1])) if (
        isinstance(bond_range_override, list) and len(bond_range_override) == 2
    ) else default_ranges.get(chemistry, AMIDE_RANGE)

    if not explicit_bonds:
        return None, (lo, hi), None, f"unspecified_{chemistry}_endpoints"

    # Evaluate the exact specified endpoint pair(s) (taking worst deviation if multiple specified bonds)
    worst_dist: float | None = None
    worst_pair: tuple[int, int] | None = None
    labels: list[str] = []
    for eb in explicit_bonds:
        a1, a2 = eb["atom1"], eb["atom2"]
        i1, atom1 = int(a1[1]) - 1, str(a1[2]).upper()
        i2, atom2 = int(a2[1]) - 1, str(a2[2]).upper()
        labels.append(f"{a1[0]}:{a1[1]}:{atom1}-{a2[0]}:{a2[1]}:{atom2}")
        if not (0 <= i1 < len(binder_residues) and 0 <= i2 < len(binder_residues)):
            return None, (lo, hi), None, ";".join(labels)
        p1 = binder_residues[i1]["atoms"].get(atom1)
        p2 = binder_residues[i2]["atoms"].get(atom2)
        if p1 is None or p2 is None:
            return None, (lo, hi), (min(i1, i2), max(i1, i2)), ";".join(labels)
        d = math.dist(p1, p2)
        if not math.isfinite(d):
            return None, (lo, hi), (min(i1, i2), max(i1, i2)), ";".join(labels)
        mid = 0.5 * (lo + hi)
        if worst_dist is None or abs(d - mid) > abs(worst_dist - mid):
            worst_dist = d
            worst_pair = (min(i1, i2), max(i1, i2))
    return worst_dist, (lo, hi), worst_pair, ";".join(labels)


def verify_output_3d_chirality(
    binder_residues: list[dict[str, Any]],
    expected_comp_ids: list[str],
) -> dict[str, Any]:
    """Verify L vs D alpha-carbon chirality directly from output 3D (N, CA, C, CB) coordinates.

    Calibrated on experimental 6BEN.cif: signed volume dot(cross(N-CA, C-CA), CB-CA) is
    > +0.5 A^3 for L-amino acids and < -0.5 A^3 for D-amino acids.
    """
    inverted: list[dict[str, Any]] = []
    undecidable: list[dict[str, Any]] = []
    checked = 0
    for idx, (res, exp_comp) in enumerate(zip(binder_residues, expected_comp_ids), start=1):
        ec = exp_comp.upper()
        if ec == "GLY":
            continue
        if ec in D_AA3:
            expected_hand = "D"
        elif ec in L_AA3:
            expected_hand = "L"
        else:
            continue
        checked += 1
        atoms = res.get("atoms") or {}
        if not all(k in atoms for k in ("N", "CA", "C", "CB")):
            undecidable.append({
                "position": idx,
                "expected_comp_id": ec,
                "expected_hand": expected_hand,
                "reason": "missing_N_CA_C_or_CB_atom",
            })
            continue
        ca = np.asarray(atoms["CA"], dtype=np.float64)
        v1 = np.asarray(atoms["N"], dtype=np.float64) - ca
        v2 = np.asarray(atoms["C"], dtype=np.float64) - ca
        v3 = np.asarray(atoms["CB"], dtype=np.float64) - ca
        vol = float(np.dot(np.cross(v1, v2), v3))
        if not math.isfinite(vol) or abs(vol) < CHIRALITY_VOLUME_THRESHOLD:
            undecidable.append({
                "position": idx,
                "expected_comp_id": ec,
                "expected_hand": expected_hand,
                "signed_volume": vol if math.isfinite(vol) else None,
                "reason": "indeterminate_planar_alpha_carbon",
            })
            continue
        obs_hand = "L" if vol > 0.0 else "D"
        if obs_hand != expected_hand:
            inverted.append({
                "position": idx,
                "expected_comp_id": ec,
                "observed_comp_id": res.get("comp_id"),
                "expected_hand": expected_hand,
                "observed_hand": obs_hand,
                "signed_volume": vol,
            })
    return {
        "checked_chiral_residues": checked,
        "decidable": len(undecidable) == 0,
        "matches_expected": len(inverted) == 0 and len(undecidable) == 0,
        "inverted_residues": inverted,
        "undecidable_residues": undecidable,
    }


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
) -> tuple[dict[str, Any] | None, str | None]:
    ch = ref.get("chain")
    num = ref.get("number")
    scheme = ref.get("scheme", "author")
    icode = (ref.get("insertion_code") or "").strip()
    expected = (ref.get("expected_residue") or "").strip().upper()
    if ch not in input_chains:
        return None, f"{ch}:{num}{icode} (target chain {ch!r} absent from input structure)"
    if ch not in refolded_chains:
        return None, f"{ch}:{num}{icode} (target chain {ch!r} absent from refolded model)"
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

    if idx is None:
        return None, f"{ch}:{num}{icode} (unmapped in input chain {ch!r}, scheme={scheme})"
    if not (0 <= idx < len(ref_list)):
        return None, f"{ch}:{num}{icode} (mapped index {idx} out of range for refolded chain {ch!r} len={len(ref_list)})"
    ref_res = ref_list[idx]
    if expected and ref_res["comp_id"].upper() != expected and comp_to_aa1(ref_res["comp_id"]) != comp_to_aa1(expected):
        return None, f"{ch}:{num}{icode} (refolded residue {ref_res['comp_id']} disagrees with expected {expected})"
    return ref_res, None


def resolve_criteria_and_constraints(
    args: argparse.Namespace,
    spec: dict[str, Any],
    target_spec_sha: str,
) -> dict[str, Any]:
    """Load optional frozen EvaluationCriteria, enforce strict hotspot_origin rules, and refuse bare conflicts."""
    schema_name = spec.get("schema")
    embedded_ec = spec.get("evaluation_criteria") if isinstance(spec.get("evaluation_criteria"), dict) else None
    criteria: dict[str, Any] | None = embedded_ec
    criteria_source = "target_spec.evaluation_criteria" if embedded_ec else "target_spec"
    evaluation_criteria_sha256: str | None = None

    ec_arg = (args.evaluation_criteria or "").strip()
    if ec_arg:
        ec_path = Path(ec_arg)
        if not ec_path.is_file():
            raise Refused(f"evaluation_criteria file not found at {ec_path}")
        ec_doc = json.loads(ec_path.read_text(encoding="utf-8"))
        ec_schema = ec_doc.get("schema")
        if ec_schema in ("gx.target_spec/1", "gx.target_spec/2"):
            # 2-input Goal DAG fallback binds target_spec as evaluation_criteria; verify exact identity
            if sha256_file(ec_path) != target_spec_sha:
                raise Refused(
                    "evaluation_criteria input carries a gx.target_spec document whose SHA-256 differs from target_spec"
                )
        elif ec_schema in ("gx.evaluation_criteria/1", "gx.evaluation_criteria/2"):
            declared_sha = ec_doc.get("target_spec_sha256")
            if declared_sha != target_spec_sha:
                raise Refused(
                    f"evaluation_criteria.target_spec_sha256 ({declared_sha!r}) does not match "
                    f"target_spec SHA-256 ({target_spec_sha!r})"
                )
            if embedded_ec is not None:
                # Verify standalone criteria agrees with embedded criteria on required dimensions & thresholds
                for dim in ("geometry", "site_contact", "pose_preservation"):
                    emb_d = (embedded_ec.get("dimensions") or {}).get(dim) or {}
                    ext_d = (ec_doc.get("dimensions") or {}).get(dim) or {}
                    if "required" in emb_d and "required" in ext_d and bool(emb_d["required"]) != bool(ext_d["required"]):
                        raise Refused(
                            f"Standalone evaluation_criteria conflicts with embedded target_spec.evaluation_criteria on dimensions.{dim}.required"
                        )
            criteria = ec_doc
            criteria_source = "evaluation_criteria_artifact"
            evaluation_criteria_sha256 = sha256_file(ec_path)
        else:
            raise Refused(
                f"evaluation_criteria must declare schema gx.evaluation_criteria/1 or /2, got {ec_schema!r}"
            )

    # Validate hotspot_origin
    spec_origin = spec.get("hotspot_origin")
    if schema_name == "gx.target_spec/2" and spec_origin not in HOTSPOT_ORIGINS:
        raise Refused(f"gx.target_spec/2 requires hotspot_origin in {list(HOTSPOT_ORIGINS)}, got {spec_origin!r}")

    crit_dims = (criteria or {}).get("dimensions") or {}
    crit_geom = crit_dims.get("geometry") or {}
    crit_sc = crit_dims.get("site_contact") or {}
    crit_pose = crit_dims.get("pose_preservation") or {}

    crit_origin = (criteria or {}).get("hotspot_origin") or crit_sc.get("hotspot_origin")
    if spec_origin is not None and crit_origin is not None and spec_origin != crit_origin:
        raise Refused(
            f"target_spec.hotspot_origin={spec_origin!r} conflicts with evaluation_criteria hotspot_origin={crit_origin!r}"
        )
    hotspot_origin = spec_origin if spec_origin is not None else crit_origin

    # Validate & resolve forbidden_clearance_angstrom
    spec_forb = float(spec["forbidden_clearance_angstrom"]) if spec.get("forbidden_clearance_angstrom") is not None else None
    crit_forb = float(crit_geom["forbidden_clearance_angstrom"]) if crit_geom.get("forbidden_clearance_angstrom") is not None else None
    if spec_forb is not None and crit_forb is not None and not math.isclose(spec_forb, crit_forb, rel_tol=0.0, abs_tol=1e-9):
        raise Refused(
            f"target_spec.forbidden_clearance_angstrom={spec_forb} conflicts with "
            f"evaluation_criteria.dimensions.geometry.forbidden_clearance_angstrom={crit_forb}"
        )
    frozen_forb_thr = spec_forb if spec_forb is not None else crit_forb
    if not math.isfinite(args.forbidden_clearance_angstrom) or args.forbidden_clearance_angstrom == 0.0:
        raise Refused("forbidden_clearance_angstrom must be -1.0 (inherit) or a positive finite number")
    if args.forbidden_clearance_angstrom > 0.0:
        if frozen_forb_thr is not None and not math.isclose(
            args.forbidden_clearance_angstrom, frozen_forb_thr, rel_tol=0.0, abs_tol=1e-9
        ):
            raise Refused(
                f"Bare parameter forbidden_clearance_angstrom={args.forbidden_clearance_angstrom} conflicts with "
                f"frozen TargetSpec/criteria forbidden_clearance_angstrom={frozen_forb_thr}"
            )
        effective_forb_thr = float(args.forbidden_clearance_angstrom)
    else:
        effective_forb_thr = float(frozen_forb_thr) if frozen_forb_thr is not None else 4.0

    # Strict hotspot_origin & require_site_contact resolution
    hotspots = spec.get("hotspot_residues") or []
    frozen_site_req = bool(crit_sc["required"]) if "required" in crit_sc else None
    if hotspot_origin == "auto_surface_heuristic" and frozen_site_req is True:
        raise Refused(
            "Refused: hotspot_origin='auto_surface_heuristic' cannot be promoted to a required site_contact gate"
        )

    req_site_arg = args.require_site_contact.strip().lower()
    if req_site_arg != "inherit":
        bare_site_req = (req_site_arg == "true")
        if bare_site_req and hotspot_origin == "auto_surface_heuristic":
            raise Refused(
                "Refused: require_site_contact='true' is forbidden when hotspot_origin='auto_surface_heuristic'"
            )
        if frozen_site_req is not None and bare_site_req != frozen_site_req:
            raise Refused(
                f"Bare parameter require_site_contact={req_site_arg!r} conflicts with frozen "
                f"evaluation_criteria.dimensions.site_contact.required={frozen_site_req}"
            )
        if frozen_site_req is None and schema_name == "gx.target_spec/2" and hotspot_origin == "pi_specified" and not bare_site_req:
            raise Refused(
                "Bare parameter require_site_contact='false' conflicts with pi_specified hotspots in TargetSpec"
            )
        if bare_site_req and not hotspots:
            raise Refused("Refused: require_site_contact='true' requires non-empty hotspot_residues on TargetSpec")
        site_contact_required = bare_site_req
    else:
        if frozen_site_req is not None:
            site_contact_required = frozen_site_req
        elif schema_name == "gx.target_spec/2":
            # Strictly respect hotspot_origin: auto_surface_heuristic is NEVER required
            site_contact_required = bool(
                hotspot_origin in ("pi_specified", "researcher_explicit") and bool(hotspots)
            )
        else:
            # gx.target_spec/1 without hotspot_origin and without frozen evaluation_criteria:
            # NEVER infer PI-specified just because hotspot_residues is non-empty!
            site_contact_required = False

    min_hotspot_hits = int(crit_sc.get("min_hotspot_hits", 1))
    min_hotspot_coverage = float(crit_sc.get("min_hotspot_coverage", 0.0))
    crit_cutoff = crit_sc.get("contact_cutoff_angstrom")
    if not math.isfinite(args.hotspot_contact_cutoff) or args.hotspot_contact_cutoff <= 0.0:
        raise Refused("hotspot_contact_cutoff must be a positive finite float")
    if crit_cutoff is not None:
        crit_cutoff_f = float(crit_cutoff)
        if (
            not math.isclose(args.hotspot_contact_cutoff, crit_cutoff_f, rel_tol=0.0, abs_tol=1e-9)
            and not math.isclose(args.hotspot_contact_cutoff, 4.0, rel_tol=0.0, abs_tol=1e-9)
        ):
            raise Refused(
                f"Bare parameter hotspot_contact_cutoff={args.hotspot_contact_cutoff} conflicts with "
                f"frozen evaluation_criteria.dimensions.site_contact.contact_cutoff_angstrom={crit_cutoff_f}"
            )
        effective_hotspot_cutoff = crit_cutoff_f
    else:
        effective_hotspot_cutoff = float(args.hotspot_contact_cutoff)

    # Pose preservation requirement & max_pose_rmsd_angstrom
    frozen_pose_req = bool(crit_pose["required"]) if "required" in crit_pose else None
    frozen_max_rmsd = float(crit_pose["max_pose_rmsd_angstrom"]) if crit_pose.get("max_pose_rmsd_angstrom") is not None else None
    req_pose_arg = args.require_pose_preservation.strip().lower()
    if req_pose_arg != "inherit":
        bare_pose_req = (req_pose_arg == "true")
        if frozen_pose_req is not None and bare_pose_req != frozen_pose_req:
            raise Refused(
                f"Bare parameter require_pose_preservation={req_pose_arg!r} conflicts with frozen "
                f"evaluation_criteria.dimensions.pose_preservation.required={frozen_pose_req}"
            )
        pose_preservation_required = bare_pose_req
    else:
        pose_preservation_required = bool(frozen_pose_req) if frozen_pose_req is not None else False

    if not math.isfinite(args.max_pose_rmsd_angstrom) or args.max_pose_rmsd_angstrom == 0.0:
        raise Refused("max_pose_rmsd_angstrom must be -1.0 (inherit) or a positive finite number")
    if args.max_pose_rmsd_angstrom > 0.0:
        if frozen_max_rmsd is not None and not math.isclose(
            args.max_pose_rmsd_angstrom, frozen_max_rmsd, rel_tol=0.0, abs_tol=1e-9
        ):
            raise Refused(
                f"Bare parameter max_pose_rmsd_angstrom={args.max_pose_rmsd_angstrom} conflicts with "
                f"frozen evaluation_criteria.dimensions.pose_preservation.max_pose_rmsd_angstrom={frozen_max_rmsd}"
            )
        effective_max_pose_rmsd = float(args.max_pose_rmsd_angstrom)
    else:
        effective_max_pose_rmsd = float(frozen_max_rmsd) if frozen_max_rmsd is not None else 5.0

    min_clash_cutoff = float(crit_geom.get("min_clash_angstrom", DEFAULT_CLASH_CUTOFF))
    confidence_gates = list((criteria or {}).get("confidence_gates") or [])
    for gate in confidence_gates:
        if (
            not isinstance(gate, dict)
            or gate.get("origin") not in ("pi_specified", "researcher_explicit")
            or gate.get("scope") not in ("all", "complex", "monomer")
            or gate.get("operator") not in ("ge", "gt", "le", "lt")
            or isinstance(gate.get("threshold"), bool)
            or not isinstance(gate.get("threshold"), (int, float))
            or not math.isfinite(float(gate["threshold"]))
        ):
            raise Refused(f"Invalid pre-observation confidence_gate entry: {gate!r}")

    criteria_provenance = {
        "criteria_version": (criteria or {}).get("criteria_version"),
        "frozen_at_goal_version": (criteria or {}).get("frozen_at_goal_version"),
        "frozen_at_branch_revision": (criteria or {}).get("frozen_at_branch_revision"),
        "target_spec_sha256": target_spec_sha,
        "criteria_source": criteria_source,
        "hotspot_origin": hotspot_origin,
        "confidence_gates_applied": bool(confidence_gates),
    }

    criteria_digest = hashlib.sha256(
        json.dumps(
            {
                "criteria": criteria,
                "effective_forb_thr": effective_forb_thr,
                "site_contact_required": site_contact_required,
                "min_hotspot_hits": min_hotspot_hits,
                "min_hotspot_coverage": min_hotspot_coverage,
                "effective_hotspot_cutoff": effective_hotspot_cutoff,
                "pose_preservation_required": pose_preservation_required,
                "effective_max_pose_rmsd": effective_max_pose_rmsd,
                "min_clash_cutoff": min_clash_cutoff,
                "confidence_gates": confidence_gates,
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    return {
        "criteria": criteria,
        "criteria_source": criteria_source,
        "evaluation_criteria_sha256": evaluation_criteria_sha256,
        "criteria_digest": criteria_digest,
        "hotspot_origin": hotspot_origin,
        "effective_forb_thr": effective_forb_thr,
        "site_contact_required": site_contact_required,
        "min_hotspot_hits": min_hotspot_hits,
        "min_hotspot_coverage": min_hotspot_coverage,
        "effective_hotspot_cutoff": effective_hotspot_cutoff,
        "pose_preservation_required": pose_preservation_required,
        "effective_max_pose_rmsd": effective_max_pose_rmsd,
        "min_clash_cutoff": min_clash_cutoff,
        "bond_range_override": crit_geom.get("bond_range_angstrom"),
        "confidence_gates": confidence_gates,
        "criteria_provenance": criteria_provenance,
    }


def evaluate_confidence_gates(
    confidence_gates: list[dict[str, Any]],
    fold_mode: str,
    raw_metrics: dict[str, float | None],
) -> tuple[str, bool, list[str], list[str], list[dict[str, Any]]]:
    """Evaluate optional frozen confidence gates (diagnostic-only when empty)."""
    applicable_req = [
        g for g in confidence_gates
        if g.get("required") and g.get("scope") in ("all", fold_mode)
    ]
    if not applicable_req:
        return "N/A", False, [], [], []

    rej: list[str] = []
    insuff: list[str] = []
    details: list[dict[str, Any]] = []
    for g in applicable_req:
        metric = g["metric"]
        op = g["operator"]
        thr = float(g["threshold"])
        val = raw_metrics.get(metric)
        if val is None or not math.isfinite(val):
            insuff.append(f"Required confidence gate {metric} ({op} {thr}) has no finite measurement")
            details.append({"metric": metric, "operator": op, "threshold": thr, "measured": None, "verdict": "UNKNOWN"})
            continue
        ok = (
            (val >= thr) if op == "ge" else
            (val > thr) if op == "gt" else
            (val <= thr) if op == "le" else
            (val < thr)
        )
        if not ok:
            rej.append(f"Required confidence gate failed: {metric}={val} fails {op} {thr}")
        details.append({"metric": metric, "operator": op, "threshold": thr, "measured": val, "verdict": "PASS" if ok else "FAIL"})

    if rej:
        return "FAIL", True, rej, insuff, details
    if insuff:
        return "UNKNOWN", True, rej, insuff, details
    return "PASS", True, rej, insuff, details


# --------------------------------------------------------------------------- Main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--evaluation-criteria", default="")
    ap.add_argument("--parent-cohort", default="")
    ap.add_argument("--parent-member-id", default="")
    ap.add_argument("--boltz-cache", required=True, type=Path)
    ap.add_argument("--boltz-bin", required=True, type=Path)
    ap.add_argument("--mode", required=True, choices=("auto", "monomer", "complex"))
    ap.add_argument("--binder-chain", required=True)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--recycling-steps", required=True, type=int)
    ap.add_argument("--sampling-steps", required=True, type=int)
    ap.add_argument("--diffusion-samples", required=True, type=int)
    ap.add_argument("--hotspot-contact-cutoff", default=4.0, type=float)
    ap.add_argument("--forbidden-clearance-angstrom", default=-1.0, type=float)
    ap.add_argument("--require-site-contact", default="inherit", choices=("inherit", "true", "false"))
    ap.add_argument("--require-pose-preservation", default="inherit", choices=("inherit", "true", "false"))
    ap.add_argument("--max-pose-rmsd-angstrom", default=-1.0, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    cohort_id = f"boltz2-{uuid.uuid4().hex}-s{args.seed}"

    # 2. Load TargetSpec (v1 or v2), optional frozen EvaluationCriteria, optional parent_cohort, and refuse bare conflicts!
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    target_spec_sha = sha256_file(args.target_spec)
    if not args.structure.is_file():
        raise Refused("conformer_coordinates_missing: input coordinate file is unavailable")
    input_structure_sha256 = sha256_file(args.structure)
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(
            f"target_spec must declare schema 'gx.target_spec/1' or 'gx.target_spec/2', got {spec.get('schema')!r}"
        )

    cfg = resolve_criteria_and_constraints(args, spec, target_spec_sha)
    parent_cohort, parent_cohort_path, parent_cohort_sha256 = load_optional_parent_cohort(
        args.parent_cohort, target_spec_sha
    )
    evaluation_criteria_sha256 = cfg["evaluation_criteria_sha256"]
    criteria_digest = cfg["criteria_digest"]
    effective_forb_thr = cfg["effective_forb_thr"]
    site_contact_required = cfg["site_contact_required"]
    min_hotspot_hits = cfg["min_hotspot_hits"]
    min_hotspot_coverage = cfg["min_hotspot_coverage"]
    effective_hotspot_cutoff = cfg["effective_hotspot_cutoff"]
    pose_preservation_required = cfg["pose_preservation_required"]
    effective_max_pose_rmsd = cfg["effective_max_pose_rmsd"]
    min_clash_cutoff = cfg["min_clash_cutoff"]
    confidence_gates = cfg["confidence_gates"]
    criteria_provenance = cfg["criteria_provenance"]

    input_chains, in_conns = parse_structure(args.structure)
    fold_mode, binder_chain, target_chains = detect_chains(
        input_chains, spec, args.mode, args.binder_chain.strip()
    )
    chemistry = (spec.get("design_constraints") or {}).get("chemistry", "head_to_tail_amide")
    is_cyclic = (chemistry == "head_to_tail_amide")
    has_forbidden = bool(spec.get("forbidden_residues"))
    complex_required = bool(site_contact_required or pose_preservation_required or has_forbidden or args.mode == "complex")
    receptor_missing = (fold_mode == "monomer" or len(target_chains) == 0)

    binder_in = input_chains[binder_chain]
    binder_seq = "".join(r["aa1"] for r in binder_in)
    canonical_seq = duval_least_rotation(binder_seq) if chemistry == "head_to_tail_amide" else binder_seq
    canonical_key = f"head_tail:{canonical_seq}" if chemistry == "head_to_tail_amide" else f"{chemistry}:{canonical_seq}"

    up_cand = match_upstream_candidate(parent_cohort, input_structure_sha256, canonical_key, args.parent_member_id)
    member_id = up_cand["member_id"] if up_cand is not None else "boltz2-000"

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

    # 2b. Resolve explicit covalent closure endpoints, native CCD modifications, and Boltz-2 parse graph!
    explicit_bonds, required_endpoints_present, missing_bond_endpoints = resolve_explicit_closure_endpoints(
        spec, binder_chain, binder_in, in_conns, chemistry
    )
    yaml_doc, yaml_text, expected_chains, proxy_substitutions = plan_boltz2_request_and_modifications(
        fold_mode=fold_mode,
        target_chains=target_chains,
        input_chains=input_chains,
        binder_chain=binder_chain,
        chemistry=chemistry,
        explicit_bonds=explicit_bonds,
        mols_dir=cache_dir / "mols",
    )
    parse_verification = verify_boltz_input_parse_graph(
        yaml_doc,
        expected_chains,
        explicit_bonds,
        cache_dir / "mols",
        chemistry=chemistry,
    )
    parse_verification["proxy_substitutions"] = proxy_substitutions
    parse_verification["required_endpoints_present"] = required_endpoints_present
    parse_verification["missing_bond_endpoints"] = missing_bond_endpoints
    parse_verification["chemistry"] = chemistry
    parse_verification["binder_chain"] = binder_chain
    parse_verification["target_chains"] = target_chains
    parse_verification_path = out / "boltz-parse-verification.json"
    parse_verification_path.write_text(json.dumps(parse_verification, indent=2) + "\n", encoding="utf-8")
    parse_verification_sha256 = sha256_file(parse_verification_path)

    # Legacy compatibility list for D-AA proxy substitutions (empty when native CCD mods succeed!)
    d_aa_mapped = [p for p in proxy_substitutions if p["comp_id"] in D_AA3]

    # 3. Write Boltz-2 YAML and invoke Boltz-2 offline with short TMPDIR
    work_dir = out / "boltz2_work"
    work_dir.mkdir(parents=True, exist_ok=True)
    yaml_stem = "cofold_input"
    yaml_path = work_dir / f"{yaml_stem}.yaml"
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

    # 5. Parse RAW refolded model 0 BEFORE any GX _struct_conn annotation!
    raw_structure_sha256 = sha256_file(model0_cif)
    ref_chains, raw_ref_conns = parse_structure(model0_cif)
    if binder_chain not in ref_chains:
        raise Refused(f"Refolded model lacks binder chain {binder_chain!r}; present: {sorted(ref_chains)}")
    binder_ref = ref_chains[binder_chain]
    if len(binder_ref) != len(binder_in):
        raise Refused(f"Refolded binder length {len(binder_ref)} differs from input length {len(binder_in)}")

    # Check if any target chain was lost during refolding
    if fold_mode == "complex" and not all(ch in ref_chains for ch in target_chains):
        receptor_missing = True

    # Inspect raw model _struct_conn BEFORE GX appends anything
    raw_conn_ids = find_closure_struct_conn_ids(raw_ref_conns, binder_ref, chemistry)
    raw_declared_conns = len(raw_conn_ids)

    # Measure raw unrounded finite float closing bond length strictly at SPECIFIED endpoints (NO decoy heuristic!)
    post_bond_raw, (lo, hi), closing_pair, atom_pair_label = measure_specified_closure_bond(
        binder_ref,
        chemistry,
        explicit_bonds,
        bond_range_override=cfg.get("bond_range_override"),
    )
    post_closed = bool(post_bond_raw is not None and math.isfinite(post_bond_raw) and lo <= post_bond_raw <= hi) if chemistry != "linear" else True

    # Verify output 3D chirality (N-CA-C-CB tetrahedral orientation) against expected binder residues
    expected_binder_comps = [r["comp_id"].upper() for r in binder_in]
    output_chirality = verify_output_3d_chirality(binder_ref, expected_binder_comps)
    # Persist output_chirality summary back into boltz-parse-verification.json? Keep parse verification pure input-parse,
    # and attach output_chirality under chemical_identity on candidate-cohort.json & interface-metrics.json.

    # Write refolded-complex.cif, restoring target author numbering and appending GX-tagged _struct_conn ONLY when closed!
    raw_cif_text = model0_cif.read_text(encoding="utf-8", errors="replace")
    if fold_mode == "complex":
        raw_cif_text = restore_target_auth_seq_ids(raw_cif_text, target_chains, input_chains, ref_chains)
    gx_appended_conn = False
    if is_cyclic and post_closed and post_bond_raw is not None and raw_declared_conns == 0:
        final_cif_text = append_head_tail_struct_conn(raw_cif_text, binder_ref, post_bond_raw)
        declared_connections = 1
        gx_appended_conn = True
    else:
        final_cif_text = raw_cif_text
        declared_connections = raw_declared_conns
    refolded_out_cif = out / "refolded-complex.cif"
    refolded_out_cif.write_text(final_cif_text, encoding="utf-8")
    annotated_structure_sha256 = sha256_file(refolded_out_cif)
    refolded_sha = annotated_structure_sha256

    # Post-refold chemical bonding geometry sanity checks (head-to-tail amide: OXT absent, angles, CA-CA collapse)
    chem_geom = evaluate_chemical_geometry(binder_ref, chemistry)
    chem_geom_ok = bool(chem_geom["passed"])

    # Post-refold intra-ring steric clash check (raw finite floats)
    intra_ring_clash_count, clash_examples = count_intra_ring_clashes(
        binder_ref, closing_pair, min_clash_cutoff
    )
    clash_ok = (intra_ring_clash_count == 0)

    # 6. Kabsch RMSD (binder CA and, in complex mode, target-aligned binder pose CA with strict mapping denominator)
    in_b_ca = np.asarray([r["atoms"]["CA"] for r in binder_in if "CA" in r["atoms"]], dtype=np.float64)
    ref_b_ca = np.asarray([r["atoms"]["CA"] for r in binder_ref if "CA" in r["atoms"]], dtype=np.float64)
    if in_b_ca.shape == ref_b_ca.shape and in_b_ca.shape[0] >= 3:
        aligned_b_ca, _, _ = kabsch_align(ref_b_ca, in_b_ca)
        raw_binder_ca_rmsd: float | None = rmsd(aligned_b_ca, in_b_ca)
        if not math.isfinite(raw_binder_ca_rmsd):
            raw_binder_ca_rmsd = None
    else:
        raw_binder_ca_rmsd = None

    raw_complex_pose_rmsd: float | None = None
    pose_requested = 0
    pose_mapped = 0
    pose_evaluable = 0
    pose_hit = 0
    pose_unmapped_reasons: list[str] = []

    if fold_mode == "complex":
        in_t_pts: list[tuple[float, float, float]] = []
        ref_t_pts: list[tuple[float, float, float]] = []
        for ch in target_chains:
            in_list = input_chains.get(ch, [])
            rf_list = ref_chains.get(ch, [])
            pose_requested += len(in_list)
            if ch not in ref_chains:
                pose_unmapped_reasons.append(f"target chain {ch!r} absent from refolded model")
                continue
            if len(in_list) != len(rf_list):
                pose_unmapped_reasons.append(
                    f"target chain {ch!r} length mismatch (input={len(in_list)}, refolded={len(rf_list)})"
                )
                continue
            if [r["aa1"] for r in in_list] != [r["aa1"] for r in rf_list]:
                pose_unmapped_reasons.append(f"target chain {ch!r} sequence mismatch between input and refolded model")
                continue
            pose_mapped += len(in_list)
            for r_in, r_rf in zip(in_list, rf_list):
                if "CA" in r_in["atoms"] and "CA" in r_rf["atoms"]:
                    in_t_pts.append(r_in["atoms"]["CA"])
                    ref_t_pts.append(r_rf["atoms"]["CA"])
                    pose_evaluable += 1
                else:
                    pose_unmapped_reasons.append(f"target {ch}:{r_in['auth_seq_id']} missing CA atom")

        binder_ca_complete = (
            in_b_ca.shape == ref_b_ca.shape
            and in_b_ca.shape[0] == len(binder_in)
            and in_b_ca.shape[0] >= 1
        )
        if not binder_ca_complete:
            pose_unmapped_reasons.append(
                f"binder CA coordinates incomplete or mismatched (input={in_b_ca.shape[0]}, refolded={ref_b_ca.shape[0]}, len={len(binder_in)})"
            )
        if len(in_t_pts) < 3:
            pose_unmapped_reasons.append(f"fewer than 3 aligned target CA atoms ({len(in_t_pts)})")

        if not pose_unmapped_reasons and len(in_t_pts) >= 3 and binder_ca_complete:
            in_t_arr = np.asarray(in_t_pts, dtype=np.float64)
            ref_t_arr = np.asarray(ref_t_pts, dtype=np.float64)
            _, r_mat, t_vec = kabsch_align(ref_t_arr, in_t_arr)
            posed_b_ca = ref_b_ca @ r_mat + t_vec
            val_pose = rmsd(posed_b_ca, in_b_ca)
            if math.isfinite(val_pose):
                raw_complex_pose_rmsd = val_pose
                pose_hit = len(in_t_pts)
            else:
                pose_unmapped_reasons.append("non-finite pose RMSD")
    else:
        if pose_preservation_required:
            pose_requested = sum(
                len(e.get("sequence") or "")
                for e in spec.get("entities", [])
                if e.get("role") in ("target", "scaffold")
            ) or len([e for e in spec.get("entities", []) if e.get("role") in ("target", "scaffold")])
            pose_unmapped_reasons.append("receptor chain missing in single-chain/monomer input; complex pose alignment impossible")

    pose_denom = {
        "requested_count": pose_requested,
        "mapped_count": pose_mapped,
        "evaluable_count": pose_evaluable,
        "hit_count": pose_hit,
        "unmapped_reasons": pose_unmapped_reasons,
    }

    # 7. Read confidence JSON, pLDDT npz, and PAE npz (diagnostic-only unless explicit confidence_gates!)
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
    iptm_val = raw_iptm if (fold_mode == "complex" and not receptor_missing and raw_iptm is not None) else None
    raw_ptm = _opt_float(conf_data.get("ptm"))
    ptm_val = raw_ptm if raw_ptm is not None else None
    raw_cplddt = _opt_float(conf_data.get("complex_plddt"))
    complex_plddt_val = (
        (raw_cplddt * 100.0 if raw_cplddt <= 1.05 else raw_cplddt)
        if raw_cplddt is not None else None
    )

    target_total_len = sum(len(input_chains[ch]) for ch in target_chains) if fold_mode == "complex" else 0
    binder_len = len(binder_ref)

    plddt_files = sorted(pred_dir.glob("plddt_*_model_0.npz"))
    binder_mean_plddt_val: float | None = None
    if plddt_files:
        plddt_npz = np.load(plddt_files[0])
        plddt_key = "plddt" if "plddt" in plddt_npz else plddt_npz.files[0]
        plddt_arr = np.asarray(plddt_npz[plddt_key], dtype=np.float64).reshape(-1)
        scale = 100.0 if (plddt_arr.size > 0 and float(np.nanmax(plddt_arr)) <= 1.05) else 1.0
        b_slice = plddt_arr[target_total_len:target_total_len + binder_len]
        if b_slice.size > 0:
            v_plddt = float(np.nanmean(b_slice) * scale)
            if math.isfinite(v_plddt):
                binder_mean_plddt_val = v_plddt

    pae_files = sorted(pred_dir.glob("pae_*_model_0.npz"))
    mean_ipae_val: float | None = None
    if fold_mode == "complex" and not receptor_missing and pae_files and target_total_len > 0:
        pae_npz = np.load(pae_files[0])
        pae_key = "pae" if "pae" in pae_npz else pae_npz.files[0]
        pae_mat = np.asarray(pae_npz[pae_key], dtype=np.float64)
        total_n = target_total_len + binder_len
        if pae_mat.ndim == 2 and pae_mat.shape[0] >= total_n and pae_mat.shape[1] >= total_n:
            tb = pae_mat[:target_total_len, target_total_len:total_n]
            bt = pae_mat[target_total_len:total_n, :target_total_len]
            v_ipae = float(0.5 * (np.nanmean(tb) + np.nanmean(bt)))
            if math.isfinite(v_ipae):
                mean_ipae_val = v_ipae

    # 8. Shrake-Rupley delta-SASA, hotspot contact coverage, and post-refold forbidden clearance (RAW finite floats!)
    delta_sasa_val: float | None = None
    sasa_detail: dict[str, Any] = {}
    hotspot_contacts_count: int | None = None
    raw_hotspot_coverage: float | None = None
    hotspot_details: list[dict[str, Any]] = []
    raw_min_forb_clearance: float | None = None
    forb_details: list[dict[str, Any]] = []
    missing_forb: list[str] = []

    numbering = spec.get("numbering") or []
    hotspots = spec.get("hotspot_residues") or []
    forbs = spec.get("forbidden_residues") or []

    site_requested = len(hotspots)
    site_mapped = 0
    site_evaluable = 0
    site_hit = 0
    site_unmapped_reasons: list[str] = []

    forb_requested = len(forbs)
    forb_mapped = 0
    forb_evaluable = 0
    forb_violated = 0
    forb_unmapped_reasons: list[str] = []

    if fold_mode == "complex" and not receptor_missing:
        target_res_ref = [r for ch in target_chains for r in ref_chains.get(ch, [])]
        t_xyz, t_rad = _chain_heavy_arrays(target_res_ref)
        b_xyz, b_rad = _chain_heavy_arrays(binder_ref)
        if t_xyz.shape[0] > 0 and b_xyz.shape[0] > 0:
            sasa_t = shrake_rupley_sasa(t_xyz, t_rad)
            sasa_b = shrake_rupley_sasa(b_xyz, b_rad)
            sasa_c = shrake_rupley_sasa(np.vstack([t_xyz, b_xyz]), np.concatenate([t_rad, b_rad]))
            dsasa = max(0.0, sasa_t + sasa_b - sasa_c)
            delta_sasa_val = dsasa
            sasa_detail = {
                "sasa_target_angstrom2": round(sasa_t, 2),
                "sasa_binder_angstrom2": round(sasa_b, 2),
                "sasa_complex_angstrom2": round(sasa_c, 2),
                "delta_sasa_angstrom2": round(dsasa, 2),
                "buried_sasa_per_side_angstrom2": round(0.5 * dsasa, 2),
                "probe_radius_angstrom": PROBE_RADIUS,
                "sphere_points": 92,
            }

        # Evaluate hotspots (exploratory even if site_contact_required is False!)
        if hotspots:
            for ref in hotspots:
                r_match, err = map_spec_residue_to_refolded(ref, input_chains, ref_chains, numbering)
                if r_match is None:
                    site_unmapped_reasons.append(err or f"{ref.get('chain')}:{ref.get('number')} unmapped")
                    hotspot_details.append({
                        "chain": ref.get("chain"), "number": ref.get("number"),
                        "min_distance_angstrom": None, "contacted": False, "unmapped_reason": err,
                    })
                    continue
                site_mapped += 1
                r_xyz = np.asarray(r_match["heavy_coords"], dtype=np.float64)
                d = _min_dist_np(b_xyz, r_xyz) if b_xyz.shape[0] > 0 else None
                if d is None or not math.isfinite(d):
                    site_unmapped_reasons.append(f"{ref.get('chain')}:{ref.get('number')} (no heavy atoms)")
                    hotspot_details.append({
                        "chain": ref.get("chain"), "number": ref.get("number"), "comp_id": r_match["comp_id"],
                        "min_distance_angstrom": None, "contacted": False,
                    })
                    continue
                site_evaluable += 1
                is_hit = (d <= effective_hotspot_cutoff)
                if is_hit:
                    site_hit += 1
                hotspot_details.append({
                    "chain": ref.get("chain"), "number": ref.get("number"), "comp_id": r_match["comp_id"],
                    "min_distance_angstrom": d, "contacted": is_hit,
                })
            hotspot_contacts_count = site_hit
            raw_hotspot_coverage = float(site_hit) / float(site_requested) if site_requested > 0 else None

        # Evaluate forbidden residues (raw finite floats!)
        if forbs:
            raw_forb_dists: list[float] = []
            for ref in forbs:
                r_match, err = map_spec_residue_to_refolded(ref, input_chains, ref_chains, numbering)
                if r_match is None:
                    reason_s = err or f"{ref.get('chain')}:{ref.get('number')}"
                    missing_forb.append(reason_s)
                    forb_unmapped_reasons.append(reason_s)
                    continue
                forb_mapped += 1
                r_xyz = np.asarray(r_match["heavy_coords"], dtype=np.float64)
                d = _min_dist_np(b_xyz, r_xyz) if b_xyz.shape[0] > 0 else None
                if d is None or not math.isfinite(d):
                    reason_s = f"{ref.get('chain')}:{ref.get('number')} (no heavy atoms)"
                    missing_forb.append(reason_s)
                    forb_unmapped_reasons.append(reason_s)
                    continue
                forb_evaluable += 1
                raw_forb_dists.append(d)
                if d < effective_forb_thr:
                    forb_violated += 1
                forb_details.append({
                    "chain": ref.get("chain"), "number": ref.get("number"), "comp_id": r_match["comp_id"],
                    "min_distance_angstrom": d, "cleared": d >= effective_forb_thr,
                })
            if raw_forb_dists:
                raw_min_forb_clearance = min(raw_forb_dists)
    else:
        if hotspots and site_contact_required:
            for ref in hotspots:
                site_unmapped_reasons.append(
                    f"{ref.get('chain')}:{ref.get('number')} (receptor chain missing in monomer/single-chain input)"
                )
        if forbs:
            for ref in forbs:
                reason_s = f"{ref.get('chain')}:{ref.get('number')} (receptor chain missing)"
                missing_forb.append(reason_s)
                forb_unmapped_reasons.append(reason_s)

    site_denom = {
        "requested_count": site_requested,
        "mapped_count": site_mapped,
        "evaluable_count": site_evaluable,
        "hit_count": site_hit,
        "unmapped_reasons": site_unmapped_reasons,
    }
    forb_denom = {
        "requested_count": forb_requested,
        "mapped_count": forb_mapped,
        "evaluable_count": forb_evaluable,
        "hit_count": forb_violated,
        "unmapped_reasons": forb_unmapped_reasons,
    }

    # 9. Compute 3 orthogonal verdicts + optional confidence gates + overall_verdict!
    rejection_reasons: list[str] = []
    insufficient_evidence_reasons: list[str] = []

    # (A) geometry_verdict: closure + intra-ring clash + forbidden clearance (raw finite floats!)
    forb_is_fail = bool(has_forbidden and (forb_violated > 0 or (raw_min_forb_clearance is not None and raw_min_forb_clearance < effective_forb_thr)))
    forb_is_unknown = bool(
        has_forbidden and not forb_is_fail
        and (receptor_missing or forb_mapped < forb_requested or forb_evaluable < forb_requested or raw_min_forb_clearance is None)
    )
    if not has_forbidden:
        forb_ok = True
        forb_reason = "No forbidden residues declared on TargetSpec (N/A)"
    elif forb_is_fail:
        forb_ok = False
        forb_reason = (
            f"Post-refold raw min forbidden heavy-atom distance {raw_min_forb_clearance} A < {effective_forb_thr} A "
            f"({forb_violated}/{forb_requested} forbidden residue(s) violated)"
        )
    elif forb_is_unknown:
        forb_ok = False
        forb_reason = f"Forbidden residue(s) unmapped or receptor missing: {', '.join(forb_unmapped_reasons)}"
    else:
        forb_ok = True
        forb_reason = (
            f"Post-refold raw min forbidden heavy-atom distance {raw_min_forb_clearance} A >= {effective_forb_thr} A "
            f"across {forb_evaluable}/{forb_requested} forbidden residue(s)"
        )

    geom_fail_reasons: list[str] = []
    geom_unknown_reasons: list[str] = []
    if not post_closed:
        geom_fail_reasons.append(
            f"Post-refold raw closure bond {post_bond_raw} A outside [{lo}, {hi}] A"
            if post_bond_raw is not None else "Missing terminal C or N atom in refolded model"
        )
    if not chem_geom_ok:
        geom_fail_reasons.extend(chem_geom["issues"])
    if not clash_ok:
        geom_fail_reasons.append(
            f"Post-refold binder has {intra_ring_clash_count} intra-ring heavy-atom clash(es) < {min_clash_cutoff} A"
        )
    if forb_is_fail:
        geom_fail_reasons.append(forb_reason)
    if forb_is_unknown:
        geom_unknown_reasons.append(forb_reason)

    if geom_fail_reasons:
        geometry_verdict = "FAIL"
        rejection_reasons.extend(geom_fail_reasons)
    elif geom_unknown_reasons:
        geometry_verdict = "UNKNOWN"
        insufficient_evidence_reasons.extend(geom_unknown_reasons)
    else:
        geometry_verdict = "PASS"

    # (B) site_contact_verdict
    if not site_contact_required:
        site_contact_verdict = "N/A"
        site_filter_passed = True
        site_reason = (
            f"Site contact not required (hotspot_origin={cfg['hotspot_origin']!r}); exploratory contacts: "
            f"{site_hit}/{site_requested}"
            if (fold_mode == "complex" and not receptor_missing and site_requested > 0)
            else f"Site contact not required in this scope (hotspot_origin={cfg['hotspot_origin']!r})"
        )
    else:
        if (
            receptor_missing
            or fold_mode == "monomer"
            or site_requested == 0
            or site_evaluable == 0
            or site_mapped < site_requested
            or site_evaluable < site_requested
        ):
            site_contact_verdict = "UNKNOWN"
            site_filter_passed = False
            site_reason = (
                f"Required site_contact unevaluable: mapped={site_mapped}/{site_requested}, "
                f"evaluable={site_evaluable}/{site_requested}, reasons={site_unmapped_reasons}"
            )
            insufficient_evidence_reasons.append(site_reason)
        else:
            hits_ok = (site_hit >= min_hotspot_hits)
            cov_ok = (raw_hotspot_coverage is not None and math.isfinite(raw_hotspot_coverage) and raw_hotspot_coverage >= min_hotspot_coverage)
            if hits_ok and cov_ok:
                site_contact_verdict = "PASS"
                site_filter_passed = True
                site_reason = (
                    f"Required site_contact PASS: {site_hit}/{site_requested} hotspots contacted "
                    f"(coverage={raw_hotspot_coverage} >= {min_hotspot_coverage}, hits >= {min_hotspot_hits})"
                )
            else:
                site_contact_verdict = "FAIL"
                site_filter_passed = False
                site_reason = (
                    f"Required site_contact FAIL (mis-site): {site_hit}/{site_requested} hotspots contacted "
                    f"(coverage={raw_hotspot_coverage}, required hits >= {min_hotspot_hits} and coverage >= {min_hotspot_coverage})"
                )
                rejection_reasons.append(site_reason)

    # (C) pose_preservation_verdict
    if fold_mode == "monomer" and not pose_preservation_required:
        pose_preservation_verdict = "N/A"
        pose_reason = "Monomer mode: complex pose preservation N/A"
    elif pose_unmapped_reasons or raw_complex_pose_rmsd is None or not math.isfinite(raw_complex_pose_rmsd):
        pose_preservation_verdict = "UNKNOWN"
        pose_reason = f"Complex pose alignment incomplete/unevaluable: {', '.join(pose_unmapped_reasons)}"
        if pose_preservation_required:
            insufficient_evidence_reasons.append(pose_reason)
    elif raw_complex_pose_rmsd <= effective_max_pose_rmsd:
        pose_preservation_verdict = "PASS"
        pose_reason = f"Raw complex binder pose RMSD {raw_complex_pose_rmsd} A <= {effective_max_pose_rmsd} A"
    else:
        pose_preservation_verdict = "FAIL"
        pose_reason = f"Raw complex binder pose RMSD {raw_complex_pose_rmsd} A > {effective_max_pose_rmsd} A"
        if pose_preservation_required:
            rejection_reasons.append(pose_reason)

    # (D) Optional pre-observation confidence gates (diagnostic-only when empty!)
    raw_measurements: dict[str, float | None] = {
        "closure_bond_length_angstrom": post_bond_raw,
        "min_forbidden_clearance_angstrom": raw_min_forb_clearance,
        "hotspot_coverage_fraction": raw_hotspot_coverage,
        "complex_binder_pose_rmsd_angstrom": raw_complex_pose_rmsd,
        "binder_backbone_rmsd_angstrom": raw_binder_ca_rmsd,
        "delta_sasa_angstrom2": delta_sasa_val,
        "binder_mean_plddt": binder_mean_plddt_val,
        "complex_plddt": complex_plddt_val,
        "iptm": iptm_val,
        "ptm": ptm_val,
        "mean_ipae_angstrom": mean_ipae_val,
    }
    conf_verdict, conf_req_applied, conf_rej, conf_insuff, conf_gate_details = evaluate_confidence_gates(
        confidence_gates, fold_mode, raw_measurements
    )
    rejection_reasons.extend(conf_rej)
    insufficient_evidence_reasons.extend(conf_insuff)

    # (E) Chemical Identity & Complex Receptor Closure (blocks false promotion!)
    chem_identity_issues: list[str] = []
    if proxy_substitutions:
        chem_identity_issues.append(
            f"Proxy substitution(s) occurred ({len(proxy_substitutions)} residue(s) lack CCD in mol_dir)"
        )
    if not required_endpoints_present:
        chem_identity_issues.extend(missing_bond_endpoints or ["Missing required covalent bond endpoints"])
    if not parse_verification.get("parse_graph_confirmed"):
        chem_identity_issues.extend(parse_verification.get("issues") or ["Boltz-2 input parse graph unconfirmed"])
    if not output_chirality.get("decidable"):
        chem_identity_issues.append(
            f"Output 3D chirality undecidable for {len(output_chirality.get('undecidable_residues', []))} residue(s)"
        )
    if not output_chirality.get("matches_expected"):
        chem_identity_issues.append(
            f"Output 3D chirality mismatch/inversion on {len(output_chirality.get('inverted_residues', []))} residue(s)"
        )
    chemical_identity_confirmed = (len(chem_identity_issues) == 0)
    receptor_present = (not receptor_missing) if complex_required else True
    if complex_required and receptor_missing:
        insufficient_evidence_reasons.append(
            f"Explicit complex evaluation required (mode={args.mode!r}) but receptor chain is missing"
        )
    if not chemical_identity_confirmed:
        insufficient_evidence_reasons.extend(chem_identity_issues)

    chemical_identity_obj = {
        "confirmed": chemical_identity_confirmed,
        "confirmed_flag": 1 if chemical_identity_confirmed else 0,
        "proxy_substitution_count": len(proxy_substitutions),
        "proxy_substitutions": proxy_substitutions,
        "required_endpoints_present": bool(required_endpoints_present),
        "required_endpoints_present_flag": 1 if required_endpoints_present else 0,
        "missing_bond_endpoints": missing_bond_endpoints,
        "explicit_bonds": explicit_bonds,
        "receptor_present": bool(receptor_present),
        "receptor_present_flag": 1 if receptor_present else 0,
        "parse_verification_artifact": "boltz-parse-verification.json",
        "parse_verification_sha256": parse_verification_sha256,
        "parser_module_sha256": parse_verification.get("parser_module_sha256"),
        "parser_pin_matched": bool(parse_verification.get("parser_pin_matched")),
        "same_sequence_entity_collision": bool(parse_verification.get("same_sequence_entity_collision")),
        "parse_graph_confirmed": bool(parse_verification.get("parse_graph_confirmed")),
        "output_chirality": output_chirality,
        "issues": chem_identity_issues,
    }
    chemical_identity_verdict = "PASS" if chemical_identity_confirmed else "UNKNOWN"

    # (F) Applicable scope (NEVER downgrade a complex-required run to monomer_geometry!)
    if not complex_required and fold_mode == "monomer":
        applicable_scope = "monomer_geometry"
    elif site_contact_required and pose_preservation_required:
        applicable_scope = "complex_site_and_pose"
    elif site_contact_required:
        applicable_scope = "complex_site_targeted"
    elif pose_preservation_required:
        applicable_scope = "complex_pose_targeted"
    else:
        applicable_scope = "complex_geometry_only"

    required_dimensions = ["geometry"]
    if site_contact_required:
        required_dimensions.append("site_contact")
    if pose_preservation_required:
        required_dimensions.append("pose_preservation")
    if conf_req_applied:
        required_dimensions.append("confidence_gates")

    dim_map = {
        "geometry": geometry_verdict,
        "site_contact": site_contact_verdict,
        "pose_preservation": pose_preservation_verdict,
        "confidence_gates": conf_verdict,
    }
    req_states = [dim_map[d] for d in required_dimensions]
    # Unconfirmed chemical identity or missing receptor in explicit complex mode ALWAYS blocks promotion -> INSUFFICIENT_EVIDENCE!
    if not chemical_identity_confirmed or (complex_required and receptor_missing):
        overall_verdict = "INSUFFICIENT_EVIDENCE"
    elif any(s == "FAIL" for s in req_states):
        overall_verdict = "REJECTED"
    elif any(s in ("UNKNOWN", "N/A") for s in req_states):
        overall_verdict = "INSUFFICIENT_EVIDENCE"
    else:
        overall_verdict = "PROMOTABLE"

    passed_all = (overall_verdict == "PROMOTABLE")
    interface_passed = 1 if (
        fold_mode == "complex"
        and not receptor_missing
        and site_contact_verdict == "PASS"
        and overall_verdict == "PROMOTABLE"
    ) else 0

    chem_geom_reason = (
        "Post-refold head-to-tail amide chemical geometry checks passed"
        if (chemistry == "head_to_tail_amide" and chem_geom_ok)
        else ("; ".join(chem_geom["issues"])[:600] if chem_geom["issues"] else f"Chemical geometry check N/A for {chemistry}")
    )
    filters = [
        {
            "filter": "post_refold_closure",
            "passed": bool(post_closed),
            "capability": CAPABILITY,
            "measured": post_bond_raw,
            "threshold": f"[{lo}, {hi}] A",
            "reason": (
                f"Post-refold raw bond = {post_bond_raw} A (raw model _struct_conn={raw_declared_conns}, gx_appended={gx_appended_conn})"
                if post_bond_raw is not None else "Missing terminal C or N atom in refolded model"
            ),
        },
        {
            "filter": "post_refold_closing_chemical_geometry",
            "passed": bool(chem_geom_ok),
            "capability": CAPABILITY,
            "measured": (
                f"OXT_absent={chem_geom['oxt_absent_at_c_terminus']}, "
                f"CA-C-N={chem_geom['ca_c_n_angle_deg']}, "
                f"C-N-CA={chem_geom['c_n_ca_angle_deg']}, "
                f"O-C-N={chem_geom['o_c_n_angle_deg']}, "
                f"CA-CA={chem_geom['closing_ca_distance_angstrom']}"
                if chemistry == "head_to_tail_amide" else "N/A"
            ),
            "threshold": (
                f"OXT absent; CA-C-N in {list(CA_C_N_ANGLE_RANGE)} deg; C-N-CA in {list(C_N_CA_ANGLE_RANGE)} deg; "
                f"O-C-N in {list(O_C_N_ANGLE_RANGE)} deg; CA-CA >= {MIN_CLOSING_CA_CA} A"
                if chemistry == "head_to_tail_amide" else None
            ),
            "reason": chem_geom_reason,
        },
        {
            "filter": "post_refold_intra_ring_clash",
            "passed": bool(clash_ok),
            "capability": CAPABILITY,
            "measured": intra_ring_clash_count,
            "threshold": 0,
            "reason": f"{intra_ring_clash_count} non-adjacent heavy-atom pair(s) < {min_clash_cutoff} A",
        },
        {
            "filter": "post_refold_forbidden_clearance",
            "passed": bool(forb_ok),
            "capability": CAPABILITY,
            "measured": raw_min_forb_clearance,
            "threshold": effective_forb_thr if has_forbidden else None,
            "reason": forb_reason,
        },
        {
            "filter": "site_contact_gate",
            "passed": bool(site_filter_passed),
            "capability": CAPABILITY,
            "measured": raw_hotspot_coverage,
            "threshold": (
                f"hits >= {min_hotspot_hits}, coverage >= {min_hotspot_coverage} @ <= {effective_hotspot_cutoff} A"
                if site_contact_required else None
            ),
            "reason": site_reason,
        },
        {
            "filter": "pose_preservation_gate",
            "passed": bool(pose_preservation_verdict == "PASS") if pose_preservation_required else True,
            "capability": CAPABILITY,
            "measured": raw_complex_pose_rmsd,
            "threshold": effective_max_pose_rmsd if pose_preservation_required else None,
            "reason": pose_reason + ("" if pose_preservation_required else " (diagnostic only; not pre-required)"),
        },
    ]

    # Deterministic scores[] indices matching methods/macrocycle-boltz2-cofold-eval.json metric_specs
    scores = [
        {
            "metric": "post_refold_closed",
            "value": 1 if post_closed else 0,
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"mode": fold_mode, "chemistry": chemistry},
        },
        {
            "metric": "binder_backbone_rmsd_angstrom",
            "value": raw_binder_ca_rmsd,
            "unit": "angstrom",
            "capability": CAPABILITY,
            "higher_is_better": False,
            "scope": {"alignment": "binder_CA", "binder_chain": binder_chain},
        },
        {
            "metric": "binder_mean_plddt",
            "value": binder_mean_plddt_val,
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"scale": "0_to_100", "binder_chain": binder_chain},
        },
        {
            "metric": "iptm",
            "value": iptm_val,
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"mode": fold_mode},
        },
        {
            "metric": "mean_ipae_angstrom",
            "value": mean_ipae_val,
            "unit": "angstrom",
            "capability": CAPABILITY,
            "higher_is_better": False,
            "scope": {"mode": fold_mode},
        },
        {
            "metric": "delta_sasa_angstrom2",
            "value": delta_sasa_val,
            "unit": "angstrom2",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"mode": fold_mode, "probe_angstrom": PROBE_RADIUS},
        },
        {
            "metric": "hotspot_coverage_fraction",
            "value": raw_hotspot_coverage,
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"cutoff_angstrom": float(effective_hotspot_cutoff), "hotspot_count": site_requested},
        },
        {
            "metric": "post_refold_min_forbidden_clearance_angstrom",
            "value": raw_min_forb_clearance,
            "unit": "angstrom",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"threshold_angstrom": float(effective_forb_thr), "forbidden_count": forb_requested},
        },
        {
            "metric": "complex_binder_pose_rmsd_angstrom",
            "value": raw_complex_pose_rmsd,
            "unit": "angstrom",
            "capability": CAPABILITY,
            "higher_is_better": False,
            "scope": {"alignment": "target_CA", "mode": fold_mode},
        },
        {
            "metric": "complex_plddt",
            "value": complex_plddt_val,
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"scale": "0_to_100"},
        },
        {
            "metric": "ptm",
            "value": ptm_val,
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"mode": fold_mode},
        },
        {
            "metric": "hotspot_contacts_count",
            "value": hotspot_contacts_count,
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"cutoff_angstrom": float(effective_hotspot_cutoff)},
        },
        {
            "metric": "intra_ring_clash_count",
            "value": int(intra_ring_clash_count),
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": False,
            "scope": {"clash_cutoff_angstrom": float(min_clash_cutoff), "binder_chain": binder_chain},
        },
    ]

    eval_id = make_evaluation_id(
        capability=CAPABILITY,
        cohort_id=cohort_id,
        canonical_entity_key=canonical_key,
        member_id=member_id,
        input_structure_sha256=input_structure_sha256,
        target_spec_sha256=target_spec_sha,
        evaluation_criteria_sha256=evaluation_criteria_sha256,
        parent_cohort_sha256=parent_cohort_sha256,
        raw_structure_sha256=raw_structure_sha256,
        annotated_structure_sha256=annotated_structure_sha256,
        criteria_digest=criteria_digest,
        seed=int(args.seed),
        mode=fold_mode,
    )
    evaluation_lineage = {
        "parent_match_type": "exact_structure_sha256" if up_cand is not None else "standalone",
        "parent_match_evidence": parent_match_evidence(up_cand, input_structure_sha256),
        "conformer_structure_sha256": input_structure_sha256,
        "evaluation_id": eval_id,
        "stage": "stage2_cofold",
        "canonical_entity_key": canonical_key,
        "member_id": member_id,
        "input_structure_sha256": input_structure_sha256,
        "target_spec_sha256": target_spec_sha,
        "parent_cohort_artifact_ref": parent_cohort_path.name if parent_cohort_path is not None else None,
        "parent_cohort_sha256": parent_cohort_sha256,
        "evaluation_criteria_sha256": evaluation_criteria_sha256,
        "raw_structure_sha256": raw_structure_sha256,
        "annotated_structure_sha256": annotated_structure_sha256,
    }

    closure_obj: dict[str, Any] = {
        "declared_connections": declared_connections,
        "bond_length_in_range": bool(post_closed),
        "accepted_range_angstrom": [float(lo), float(hi)],
    }
    if post_bond_raw is not None:
        closure_obj["bond_length_angstrom"] = float(post_bond_raw)

    topology_evidence = {
        "input_closure_requirement": {
            "chemistry": chemistry,
            "cyclic_requested": is_cyclic,
            "source": "target_spec.design_constraints.chemistry",
            "details": f"Boltz-2 YAML cyclic={'true' if is_cyclic else 'false'}, --use_potentials",
        },
        "raw_model_connectivity": {
            "present": raw_declared_conns > 0,
            "declared_connections": raw_declared_conns,
            "connection_ids": raw_conn_ids,
            "inspected_before_gx_annotation": True,
            "source_artifact": model0_cif.name,
            "origin_stage": CAPABILITY,
            "origin_raw_model_connectivity": raw_declared_conns > 0,
            "raw_structure_sha256": raw_structure_sha256,
            "annotated_structure_sha256": annotated_structure_sha256,
            "inherited_from_upstream_cohort": False,
            "input_file_had_gx_annotation": False,
            "gx_annotated_connection_ids": [GX_ANNOTATION_CONN_ID] if gx_appended_conn else [],
        },
        "gx_added_annotation": {
            "appended": gx_appended_conn,
            "counts_as_independent_evidence": False,
            "origin_stage": CAPABILITY if gx_appended_conn else None,
            "annotation_marker": GX_ANNOTATION_MARKER if gx_appended_conn else None,
            "reason": (
                f"GX appended GX-tagged head-to-tail _struct_conn ({GX_ANNOTATION_CONN_ID}, {GX_ANNOTATION_MARKER}) "
                "after raw coordinate closure check passed; GX annotation is convenience metadata only and never "
                "counts as independent model connectivity evidence"
                if gx_appended_conn
                else (
                    "Raw Boltz-2 model already contained matching _struct_conn"
                    if raw_declared_conns > 0
                    else "No GX _struct_conn appended (structure not closed or non-cyclic)"
                )
            ),
        },
        "coordinate_measured_closure": {
            "atom_pair": atom_pair_label,
            "raw_bond_length_angstrom": post_bond_raw,
            "accepted_range_angstrom": [float(lo), float(hi)] if chemistry != "linear" else None,
            "in_range": bool(post_closed),
            "chemical_geometry_checks": chem_geom,
        },
    }

    mapping_denominators = {
        "site_contact": site_denom,
        "forbidden_clearance": forb_denom,
        "pose_alignment": pose_denom,
    }

    verdicts = {
        "geometry_verdict": geometry_verdict,
        "site_contact_verdict": site_contact_verdict,
        "pose_preservation_verdict": pose_preservation_verdict,
        "confidence_gate_verdict": conf_verdict,
        "chemical_identity_verdict": chemical_identity_verdict,
        "overall_verdict": overall_verdict,
        "passed_all": passed_all,
        "applicable_scope": applicable_scope,
        "required_dimensions": required_dimensions,
        "rejection_reasons": rejection_reasons,
        "insufficient_evidence_reasons": insufficient_evidence_reasons,
        "criteria_provenance": criteria_provenance,
    }

    limitation_parts = [
        "Boltz-2 orthogonal refolding ran in single-sequence mode (msa: empty) with explicit cyclic: true "
        "on the macrocycle chain.",
        "Threshold comparisons used raw unrounded finite floats. GX-appended _struct_conn annotations "
        "(tagged GX_DERIVED_CLOSURE_ANNOTATION) never count as independent model connectivity evidence.",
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
        "schema": "gx.candidate_cohort/4",
        "cohort_id": cohort_id,
        "target_id": str(spec.get("target_id") or args.structure.stem),
        "produced_by": {
            "capability": CAPABILITY,
            "env_id": ENV_ID,
            "model_identity": {
                "model": "boltz2",
                "mode": fold_mode,
                "applicable_scope": applicable_scope,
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
                "forbidden_clearance_angstrom": float(effective_forb_thr),
                "site_contact_required": bool(site_contact_required),
                "pose_preservation_required": bool(pose_preservation_required),
            },
            "randomness": {"mode": "seeded", "seed": int(args.seed)},
        },
        "candidates": [
            {
                "candidate_id": member_id,
                "member_id": member_id,
                "evaluation_id": eval_id,
                "chemistry": chemistry,
                "sequence": binder_seq,
                "length": binder_len,
                "canonical_entity_key": canonical_key,
                "evaluation_lineage": evaluation_lineage,
                "closure": closure_obj,
                "topology_evidence": topology_evidence,
                "chemical_identity": chemical_identity_obj,
                "verdicts": verdicts,
                "mapping_denominators": mapping_denominators,
                "raw_measurements": raw_measurements,
                "structure": {
                    "artifact_ref": "refolded-complex.cif",
                    "format": "mmcif",
                    "sha256": refolded_sha,
                },
                "provenance_routes": [
                    {
                        "stage": "fold_evaluation",
                        "capability": CAPABILITY,
                        "note": f"Boltz-2 {fold_mode} refold (cyclic={is_cyclic}, seed={args.seed}, post_closed={post_closed})",
                    },
                    {
                        "stage": "interface_evaluation",
                        "capability": CAPABILITY,
                        "note": f"3-column verdict: geom={geometry_verdict}, site={site_contact_verdict}, pose={pose_preservation_verdict} -> {overall_verdict}",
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
            "promotable": 1 if overall_verdict == "PROMOTABLE" else 0,
            "rejected": 1 if overall_verdict == "REJECTED" else 0,
            "insufficient_evidence": 1 if overall_verdict == "INSUFFICIENT_EVIDENCE" else 0,
            "interface_passed": interface_passed,
            "stage_counts": [
                {"stage": "fold_evaluation", "entered": 1, "survived": 1 if geometry_verdict == "PASS" else 0},
                {"stage": "interface_evaluation", "entered": 1 if geometry_verdict == "PASS" else 0, "survived": 1 if passed_all else 0},
            ],
        },
        "limitations": " ".join(limitation_parts),
    }

    metrics_report = {
        "schema": "gx.macrocycle-cofold-eval/4",
        "capability": CAPABILITY,
        "evaluation_id": eval_id,
        "evaluation_lineage": evaluation_lineage,
        "target_id": cohort["target_id"],
        "mode": fold_mode,
        "applicable_scope": applicable_scope,
        "receptor_missing": receptor_missing,
        "binder_chain": binder_chain,
        "target_chains": target_chains,
        "chemistry": chemistry,
        "binder_sequence": binder_seq,
        "canonical_entity_key": canonical_key,
        "d_amino_acids_mapped_to_l": d_aa_mapped,
        "post_refold_closure_bond_angstrom": post_bond_raw,
        "post_refold_closed": post_closed,
        "chemical_geometry_checks": chem_geom,
        "intra_ring_clash_count": intra_ring_clash_count,
        "clash_examples": clash_examples,
        "struct_conn_appended": gx_appended_conn,
        "topology_evidence": topology_evidence,
        "chemical_identity": chemical_identity_obj,
        "verdicts": verdicts,
        "mapping_denominators": mapping_denominators,
        "raw_measurements": raw_measurements,
        "confidence_gate_details": conf_gate_details,
        "binder_backbone_rmsd_angstrom": raw_binder_ca_rmsd,
        "complex_binder_pose_rmsd_angstrom": raw_complex_pose_rmsd,
        "binder_mean_plddt": binder_mean_plddt_val,
        "complex_plddt": complex_plddt_val,
        "iptm": iptm_val,
        "ptm": ptm_val,
        "mean_ipae_angstrom": mean_ipae_val,
        "delta_sasa_angstrom2": delta_sasa_val,
        "sasa_detail": sasa_detail,
        "hotspot_contacts_count": hotspot_contacts_count,
        "hotspot_coverage_fraction": raw_hotspot_coverage,
        "hotspot_details": hotspot_details,
        "post_refold_min_forbidden_clearance_angstrom": raw_min_forb_clearance,
        "forbidden_details": forb_details,
        "missing_forbidden_residues": missing_forb,
        "boltz2_confidence_raw": conf_data,
        "raw_structure_sha256": raw_structure_sha256,
        "refolded_complex_sha256": refolded_sha,
    }

    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "interface-metrics.json").write_text(json.dumps(metrics_report, indent=2) + "\n", encoding="utf-8")
    shutil.rmtree(work_dir, ignore_errors=True)

    print(json.dumps({
        "mode": fold_mode,
        "applicable_scope": applicable_scope,
        "geometry_verdict": geometry_verdict,
        "site_contact_verdict": site_contact_verdict,
        "pose_preservation_verdict": pose_preservation_verdict,
        "overall_verdict": overall_verdict,
        "passed_all": passed_all,
        "interface_passed": interface_passed,
        "post_refold_closure_bond_angstrom": post_bond_raw,
        "post_refold_closed": post_closed,
        "intra_ring_clash_count": intra_ring_clash_count,
        "binder_backbone_rmsd_angstrom": raw_binder_ca_rmsd,
        "complex_binder_pose_rmsd_angstrom": raw_complex_pose_rmsd,
        "binder_mean_plddt": binder_mean_plddt_val,
        "iptm": iptm_val,
        "mean_ipae_angstrom": mean_ipae_val,
        "delta_sasa_angstrom2": delta_sasa_val,
        "hotspot_coverage_fraction": raw_hotspot_coverage,
        "post_refold_min_forbidden_clearance_angstrom": raw_min_forb_clearance,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
