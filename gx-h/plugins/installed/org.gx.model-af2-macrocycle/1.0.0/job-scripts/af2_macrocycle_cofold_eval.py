#!/usr/bin/env python3
"""Primary AF2-cyclic macrocycle refolding & complex interface evaluator (af2-macrocycle-cofold-eval@1).

Runs strictly offline inside SSD GPU environment ``colabdesign`` using SHA-256-verified official
DeepMind AlphaFold 2.3.2 weights (all 10 parameters: model_1..5_ptm + model_1..5_multimer_v3)
via ColabDesign's native ``batch["offset"]`` hook in both ``modules.py`` and ``modules_multimer.py``.

Scientific & Governance Contract:
1. Cyclic relative-position offset is applied STRICTLY to the binder chain slice ``[T:, T:]``
   in complex mode (or ``[0:B, 0:B]`` in monomer mode) when ``cyclic=true`` and
   ``chemistry == "head_to_tail_amide"``. The target receptor stays strictly linear and uses full
   3D template coordinates (``rm_target=False, rm_target_seq=False, rm_target_sc=False``); the
   de novo cyclic peptide receives NO template coordinates (``rm_binder=True``) and NO MSA.
2. Three built-in weight profiles:
   - ``complex_multimer_default``: ``model_1_multimer_v3 + model_2_multimer_v3`` (default complex)
   - ``complex_ptm_template_holdout``: ``model_1_ptm + model_2_ptm`` (RFpeptides PMC12643943 &
     BindCraft cross-weight holdout)
   - ``monomer_ptm_5model``: ``model_1..5_ptm`` (AfCycDesign monomer foldability, 6 recycles)
3. Anti-circular-validation gate: when ``parent_cohort`` originates from an AF2-family generator
   (``colabdesign-*`` or ``bindcraft-*``), automatically enforces cross-weight holdout under
   ``weight_profile="auto"`` (or refuses same-weight reuse under ``strict_holdout="true"``) and
   flags ``orthogonality_status="same_architecture_heldout_weights"`` +
   ``raw_measurements.orthogonality_non_af2_required_flag=1.0`` so downstream adjudication requires
   at least one non-AF2 orthogonal refolder (Protenix-20250630 / Boltz-2 / AF3) before PROMOTABLE.
4. Chemical identity hard gate: AF2 natively models only canonical L-amino acids. If the input
   binder contains D-amino acids, N-methylated residues, or non-standard monomer substitutions,
   those proxies are explicitly counted and ``overall_verdict`` is forced to
   ``INSUFFICIENT_EVIDENCE`` (never ``PROMOTABLE``).
5. Honest topology provenance: AF2 predicts cyclic closure via relative-position offset rather
   than emitting ``_struct_conn``; ``topology_evidence.raw_model_connectivity.present`` is always
   ``False``. Emits strict Draft 2020-12 ``gx.candidate_cohort/4``, ``refolded-complex.cif``,
   ``interface-metrics.json``, and ``upstream-run.log``.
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

CAPABILITY = "af2-macrocycle-cofold-eval@1"
ENV_ID = "colabdesign"
GX_ANNOTATION_MARKER = "GX_DERIVED_CLOSURE_ANNOTATION"
GX_ANNOTATION_COMMENT = "# GX_ADDED_STRUCT_CONN_ANNOTATION"
GX_ANNOTATION_CONN_ID = "covale_gx1"

# Official DeepMind AlphaFold 2.3.2 weights verified on local SSD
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

# Unrelaxed AF2 cyclic-offset closure windows (AF2 uses cyclic offset rather than covalent bond term)
AMIDE_AF2_RANGE = (1.15, 1.80)
AMIDE_IDEAL_RANGE = (1.28, 1.38)
DISULFIDE_RANGE = (1.85, 2.30)
LACTAM_RANGE = (1.20, 1.80)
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
D_AA3 = {
    "DAL": "A", "DAR": "R", "DSG": "N", "DAS": "D", "DCY": "C",
    "DGN": "Q", "DGL": "E", "DHI": "H", "DIL": "I", "DLE": "L",
    "DLY": "K", "MED": "M", "DPN": "F", "DPR": "P", "DSN": "S",
    "DTH": "T", "DTR": "W", "DTY": "Y", "DVA": "V",
}
NME_AND_NONCANON = {
    "MLE": "L", "MVA": "V", "SAR": "G", "BMT": "T", "ABA": "A",
    "AIB": "A", "NLE": "L", "NVA": "V", "ORN": "K", "DAB": "K",
    "DAP": "K", "MEA": "F", "MGN": "Q", "MHS": "H", "PTR": "Y",
    "SEP": "S", "TPO": "T", "HYP": "P", "PCA": "E", "MLY": "K",
    "CSO": "C", "CSD": "C", "CME": "C",
}
# MSE/SEC/PYL on receptor are tolerated as standard protein proxies only on receptor, flagged on binder
RECEPTOR_TOLERATED_MOD = {"MSE": "M", "SEC": "C", "PYL": "K"}
WATER_RES = frozenset({"HOH", "DOD", "WAT", "H2O"})
BACKBONE_REQUIRED = frozenset({"N", "CA", "C"})
PRIMARY_ALTLOCS = frozenset({"", ".", "?", "A", "1"})
AF2_GENERATOR_PREFIXES = ("colabdesign-", "bindcraft-")


class Refused(Exception):
    """Fail-closed preflight or runtime error."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def open_text(path: Path):
    if path.suffix.lower() == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("rt", encoding="utf-8", errors="replace")


def _bool_str(val: str) -> bool:
    low = str(val).strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise Refused(f"Expected boolean string 'true' or 'false', got {val!r}")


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
    """Exact signed shortest-arc relative position offset matrix for a ring of length n.

    Matches Rettie/Bhagat/Ovchinnikov AfCycDesign (bug_fix=True):
    - offset[i, j] = (i - j) wrapped into [-floor(n/2), +floor(n/2)]
    - offset[0, n-1] = +1 (residue 0 immediately C-terminal to residue n-1)
    - offset[n-1, 0] = -1 (residue n-1 immediately N-terminal to residue 0)
    """
    idx = np.arange(n, dtype=np.int32)
    raw = idx[:, None] - idx[None, :]
    half = n // 2
    cyc = np.where(raw > half, raw - n, raw)
    cyc = np.where(cyc < -half, cyc + n, cyc)
    return cyc.astype(np.int32)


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


def _cl(v: str | None, d: str = "") -> str:
    return d if v is None or v in (".", "?") else v


def _to_int(v: str | None) -> int | None:
    if v is None or v in ("", ".", "?"):
        return None
    try:
        return int(v)
    except ValueError:
        return None


def _to_float(v: str | None, default: float = 0.0) -> float:
    if v is None or v in ("", ".", "?"):
        return default
    try:
        return float(v)
    except ValueError:
        return default


def is_hydrogen(element: str, atom_name: str) -> bool:
    el = element.strip().upper()
    if el in ("H", "D"):
        return True
    if el:
        return False
    return atom_name.strip().upper().lstrip("0123456789").startswith("H")


def classify_comp_id(comp_id: str) -> tuple[str, str]:
    """Return (aa1_proxy, class) where class in ('canonical_l', 'd_aa', 'noncanonical_mod', 'receptor_mod', 'unknown')."""
    c = comp_id.upper()
    if c in L_AA3:
        return L_AA3[c], "canonical_l"
    if c in D_AA3:
        return D_AA3[c], "d_aa"
    if c in NME_AND_NONCANON:
        return NME_AND_NONCANON[c], "noncanonical_mod"
    if c in RECEPTOR_TOLERATED_MOD:
        return RECEPTOR_TOLERATED_MOD[c], "receptor_mod"
    return "X", "unknown"


def parse_structure(path: Path) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, str]], bool]:
    with open_text(path) as fh:
        text = fh.read()
    is_cif = path.name.lower().endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")) or "_atom_site." in text
    has_gx_marker = (GX_ANNOTATION_MARKER in text) or (GX_ANNOTATION_COMMENT in text)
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
            alt = _cl(row.get("label_alt_id"), "")
            if alt not in PRIMARY_ALTLOCS:
                continue
            try:
                x, y, z = float(row["Cartn_x"]), float(row["Cartn_y"]), float(row["Cartn_z"])
            except (ValueError, KeyError):
                continue
            if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
                continue
            grp = (row.get("group_PDB") or "ATOM").strip().upper()
            ch = _cl(row.get("auth_asym_id")) or _cl(row.get("label_asym_id")) or "A"
            lasym = _cl(row.get("label_asym_id")) or ch
            aseq = _to_int(row.get("auth_seq_id"))
            lseq = _to_int(row.get("label_seq_id"))
            if aseq is None:
                aseq = lseq
            if aseq is None:
                continue
            ins = _cl(row.get("pdbx_PDB_ins_code"), "")
            comp = (_cl(row.get("auth_comp_id")) or _cl(row.get("label_comp_id")) or "UNK").upper()
            aname = _cl(row.get("label_atom_id")) or _cl(row.get("auth_atom_id")) or ""
            el = (_cl(row.get("type_symbol")) or re.sub(r"[^A-Za-z]", "", aname)[:1] or "C").upper()
            bfac = _to_float(row.get("B_iso_or_equiv"), 0.0)
            if not aname:
                continue
            raw_atoms.append({
                "order": idx, "group_PDB": grp, "chain": ch, "label_asym_id": lasym,
                "auth_seq_id": aseq, "label_seq_id": lseq, "ins_code": ins, "comp_id": comp,
                "atom_name": aname, "element": el, "xyz": (x, y, z), "bfac": bfac,
                "is_heavy": not is_hydrogen(el, aname),
            })
    else:
        for idx, line in enumerate(text.splitlines()):
            rec = line[:6].strip()
            if rec == "ENDMDL":
                break
            if rec not in ("ATOM", "HETATM") or len(line) < 54:
                continue
            alt = line[16:17].strip()
            if alt not in PRIMARY_ALTLOCS:
                continue
            try:
                aseq = int(line[22:26])
                x, y, z = float(line[30:38]), float(line[38:46]), float(line[46:54])
            except ValueError:
                continue
            ch = line[21:22].strip() or "A"
            ins = line[26:27].strip()
            comp = line[17:20].strip().upper() or "UNK"
            aname = line[12:16].strip()
            el = (line[76:78].strip() if len(line) >= 78 else "").upper() or re.sub(r"[^A-Za-z]", "", aname)[:1].upper() or "C"
            bfac = _to_float(line[60:66].strip(), 0.0) if len(line) >= 66 else 0.0
            raw_atoms.append({
                "order": idx, "group_PDB": rec, "chain": ch, "label_asym_id": ch,
                "auth_seq_id": aseq, "label_seq_id": None, "ins_code": ins, "comp_id": comp,
                "atom_name": aname, "element": el, "xyz": (x, y, z), "bfac": bfac,
                "is_heavy": not is_hydrogen(el, aname),
            })

    groups: dict[tuple[str, int, str], dict[str, Any]] = {}
    for a in raw_atoms:
        rkey = (a["chain"], a["auth_seq_id"], a["ins_code"])
        b = groups.get(rkey)
        if b is None:
            b = {
                "order": a["order"], "chain": a["chain"], "label_asym_id": a["label_asym_id"],
                "auth_seq_id": a["auth_seq_id"], "label_seq_id": a["label_seq_id"],
                "ins_code": a["ins_code"], "comp_id": a["comp_id"], "group_PDB": a["group_PDB"],
                "atoms": {}, "elements": {}, "heavy_coords": [], "bfacs": [],
            }
            groups[rkey] = b
        else:
            if b["label_seq_id"] is None and a["label_seq_id"] is not None:
                b["label_seq_id"] = a["label_seq_id"]
            if a["group_PDB"] == "ATOM":
                b["group_PDB"] = "ATOM"
        if a["atom_name"] not in b["atoms"]:
            b["atoms"][a["atom_name"]] = a["xyz"]
            b["elements"][a["atom_name"]] = a["element"]
            if a["is_heavy"]:
                b["heavy_coords"].append(a["xyz"])
                b["bfacs"].append(a["bfac"])

    chains: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for b in sorted(groups.values(), key=lambda x: (x["chain"], x["order"])):
        comp = b["comp_id"]
        is_poly = (
            (b["group_PDB"] == "ATOM" and comp not in WATER_RES)
            or (b["group_PDB"] == "HETATM" and BACKBONE_REQUIRED <= set(b["atoms"]) and comp not in WATER_RES)
        )
        if not is_poly:
            continue
        aa1, cls = classify_comp_id(comp)
        b["aa1"] = aa1
        b["chem_class"] = cls
        b["is_d_aa"] = (cls == "d_aa")
        chains[b["chain"]].append(b)
    for ch, rlist in chains.items():
        if all(r["label_seq_id"] is not None for r in rlist):
            rlist.sort(key=lambda r: (r["label_seq_id"], r["auth_seq_id"], r["ins_code"]))
        else:
            rlist.sort(key=lambda r: (r["auth_seq_id"], r["ins_code"]))
        for idx, r in enumerate(rlist, start=1):
            r["seq_idx"] = idx
    return dict(chains), struct_conns, has_gx_marker


def write_target_pdb_for_colabdesign(
    target_chains: list[str],
    input_chains: dict[str, list[dict[str, Any]]],
    pdb_out: Path,
) -> tuple[dict[str, str], list[tuple[str, int]]]:
    """Write a clean 1-char-chain PDB of ONLY the receptor target chains for ColabDesign prep_binder.

    Preserves exact residue order & coordinates, safely remapping any multi-char chain IDs without
    collision, and returns (orig_to_pdb_chain_map, flat_index_to_(orig_chain, orig_idx)).
    """
    used_chars: set[str] = set()
    chain_map: dict[str, str] = {}
    pool = [c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcdefghijklmnopqrstuvwxyz"]
    for ch in target_chains:
        if len(ch) == 1 and ch not in used_chars:
            chain_map[ch] = ch
            used_chars.add(ch)
        else:
            chosen = next((p for p in pool if p not in used_chars), None)
            if chosen is None:
                raise Refused(f"Too many target chains to represent in single-char PDB format: {target_chains}")
            chain_map[ch] = chosen
            used_chars.add(chosen)

    lines: list[str] = []
    index_map: list[tuple[str, int]] = []
    serial = 1
    for ch in target_chains:
        pdb_ch = chain_map[ch]
        for r_idx, res in enumerate(input_chains[ch]):
            if "CA" not in res["atoms"]:
                continue
            index_map.append((ch, r_idx))
            comp = AA1_TO_3.get(res["aa1"], "ALA")
            resseq = r_idx + 1
            for aname, (x, y, z) in res["atoms"].items():
                el = res["elements"].get(aname, aname[:1])
                if is_hydrogen(el, aname):
                    continue
                atom_fmt = f"{aname:<4s}" if len(aname) == 4 else f" {aname:<3s}"
                lines.append(
                    f"ATOM  {serial:5d} {atom_fmt} {comp:>3s} {pdb_ch:1s}{resseq:4d}    "
                    f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00          {el:>2s}\n"
                )
                serial += 1
        lines.append("TER\n")
    if serial == 1:
        raise Refused("Target receptor chains have zero valid CA-containing residues")
    lines.append("END\n")
    pdb_out.write_text("".join(lines), encoding="utf-8")
    return chain_map, index_map


def kabsch_align(mobile: np.ndarray, target: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    c_m = mobile.mean(axis=0)
    c_t = target.mean(axis=0)
    m0 = mobile - c_m
    t0 = target - c_t
    u, _s, vt = np.linalg.svd(m0.T @ t0)
    d = np.linalg.det(vt.T @ u.T)
    corr = np.diag([1.0, 1.0, -1.0 if d < 0.0 else 1.0])
    r = u @ corr @ vt
    return m0 @ r + c_t, r, c_t - c_m @ r


def rmsd(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.sum((a - b) ** 2, axis=1))))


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


def atom37_to_mmcif(
    atom_positions: np.ndarray,
    atom_mask: np.ndarray,
    aatype: np.ndarray,
    plddt_01: np.ndarray,
    chain_specs: list[tuple[str, int, int, list[dict[str, Any]] | None]],
    entry_id: str,
) -> tuple[str, dict[str, list[dict[str, Any]]]]:
    """Convert AF2 atom37 coordinates directly to clean mmCIF text and structured chain records.

    chain_specs: list of (chain_id, start_idx, end_idx, optional_template_residue_list)
    """
    from colabdesign.af.alphafold.common import residue_constants as rc

    header = [
        f"data_{entry_id}",
        "#",
        "loop_",
        "_atom_site.group_PDB",
        "_atom_site.id",
        "_atom_site.type_symbol",
        "_atom_site.label_atom_id",
        "_atom_site.label_alt_id",
        "_atom_site.label_comp_id",
        "_atom_site.label_asym_id",
        "_atom_site.label_entity_id",
        "_atom_site.label_seq_id",
        "_atom_site.pdbx_PDB_ins_code",
        "_atom_site.Cartn_x",
        "_atom_site.Cartn_y",
        "_atom_site.Cartn_z",
        "_atom_site.occupancy",
        "_atom_site.B_iso_or_equiv",
        "_atom_site.auth_seq_id",
        "_atom_site.auth_comp_id",
        "_atom_site.auth_asym_id",
        "_atom_site.auth_atom_id",
        "_atom_site.pdbx_PDB_model_num",
    ]
    rows: list[str] = list(header)
    parsed_chains: dict[str, list[dict[str, Any]]] = {}
    serial = 1

    for ent_idx, (chain_id, start, end, ref_list) in enumerate(chain_specs, start=1):
        res_records: list[dict[str, Any]] = []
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
            bfacs: list[float] = []
            for atom_i, atom_name in enumerate(rc.atom_types):
                if float(atom_mask[global_i, atom_i]) <= 0.5:
                    continue
                x, y, z = (
                    float(atom_positions[global_i, atom_i, 0]),
                    float(atom_positions[global_i, atom_i, 1]),
                    float(atom_positions[global_i, atom_i, 2]),
                )
                el = atom_name[0]
                rows.append(
                    f"ATOM {serial} {el} {atom_name} . {comp} {chain_id} {ent_idx} {local_i} {ins_code} "
                    f"{x:.3f} {y:.3f} {z:.3f} 1.00 {bfac:.2f} {auth_seq} {comp} {chain_id} {atom_name} 1"
                )
                atoms_map[atom_name] = (x, y, z)
                heavy_pts.append((x, y, z))
                bfacs.append(bfac)
                serial += 1
            res_records.append({
                "chain": chain_id,
                "label_asym_id": chain_id,
                "auth_seq_id": auth_seq,
                "label_seq_id": local_i,
                "seq_idx": local_i,
                "ins_code": "" if ins_code == "?" else ins_code,
                "comp_id": comp,
                "aa1": aa1,
                "atoms": atoms_map,
                "heavy_coords": heavy_pts,
                "bfacs": bfacs,
            })
        parsed_chains[chain_id] = res_records
    rows.append("#")
    return "\n".join(rows) + "\n", parsed_chains


def build_numbering_lookup(
    spec: dict[str, Any],
    input_chains: dict[str, list[dict[str, Any]]],
    ref_chains: dict[str, list[dict[str, Any]]],
    ref_target_map: dict[str, str],
) -> tuple[dict[tuple[str, str], int], dict[str, list[dict[str, Any]]]]:
    """Build numbering offset table from TargetSpec.numbering for scheme-aware residue resolution."""
    offsets: dict[tuple[str, str], int] = {}
    for entry in spec.get("numbering") or []:
        if not isinstance(entry, dict):
            continue
        ch = str(entry.get("chain") or "").strip()
        if not ch:
            continue
        for k_scheme in ("uniprot_offset", "offset", "auth_minus_label", "uniprot_minus_auth"):
            if isinstance(entry.get(k_scheme), int):
                offsets[(ch, k_scheme)] = int(entry[k_scheme])
        if isinstance(entry.get("scheme"), str) and isinstance(entry.get("offset"), int):
            offsets[(ch, entry["scheme"].lower())] = int(entry["offset"])
    return offsets, ref_chains


def resolve_target_residue(
    ref_entry: Any,
    default_chain: str,
    input_chains: dict[str, list[dict[str, Any]]],
    ref_chains: dict[str, list[dict[str, Any]]],
    ref_target_map: dict[str, str],
    numbering_offsets: dict[tuple[str, str], int],
) -> tuple[np.ndarray | None, str | None]:
    """Resolve hotspot/forbidden residue ref obeying scheme, ins_code, numbering crosswalk, and expected_residue."""
    if isinstance(ref_entry, dict):
        ch = str(ref_entry.get("chain") or default_chain).strip()
        num = ref_entry.get("number") if ref_entry.get("number") is not None else ref_entry.get("residue_number")
        scheme = str(ref_entry.get("scheme") or "auth").strip().lower()
        ins = str(ref_entry.get("ins_code") or "").strip()
        exp_res = str(ref_entry.get("expected_residue") or ref_entry.get("residue_name") or "").strip().upper()
    else:
        ch = default_chain
        num = ref_entry
        scheme = "auth"
        ins = ""
        exp_res = ""

    if not isinstance(num, int):
        try:
            num = int(num)
        except (TypeError, ValueError):
            return None, f"non-integer residue number {ref_entry!r}"
    if ch not in input_chains or ch not in ref_target_map:
        return None, f"chain {ch!r} absent from structure"

    in_list = input_chains[ch]
    ref_list = ref_chains[ref_target_map[ch]]
    if len(in_list) != len(ref_list):
        return None, f"chain {ch} length mismatch ({len(in_list)} vs {len(ref_list)})"

    matched_idx = None
    if scheme in ("label", "label_seq_id", "seq_idx"):
        matched_idx = next(
            (i for i, r in enumerate(in_list) if (r.get("label_seq_id") or r["seq_idx"]) == num and (not ins or r["ins_code"] == ins)),
            None,
        )
    elif scheme in ("uniprot", "canonical") and (ch, "uniprot") in numbering_offsets:
        auth_num = num - numbering_offsets[(ch, "uniprot")]
        matched_idx = next(
            (i for i, r in enumerate(in_list) if r["auth_seq_id"] == auth_num and (not ins or r["ins_code"] == ins)),
            None,
        )
    else:
        matched_idx = next(
            (i for i, r in enumerate(in_list) if r["auth_seq_id"] == num and r["ins_code"] == ins),
            None,
        )
        if matched_idx is None and not ins:
            matched_idx = next((i for i, r in enumerate(in_list) if r["auth_seq_id"] == num), None)

    if matched_idx is None:
        return None, f"{ch}:{num}{ins} ({scheme}) not found in chain {ch}"

    in_res = in_list[matched_idx]
    if exp_res:
        exp_aa1 = L_AA3.get(exp_res, exp_res[:1])
        if in_res["aa1"] != exp_aa1 and in_res["comp_id"] != exp_res:
            return None, f"{ch}:{num}{ins} expected {exp_res} but found {in_res['comp_id']}({in_res['aa1']})"

    pts = ref_list[matched_idx]["heavy_coords"]
    if not pts:
        return None, f"{ch}:{num}{ins} has no heavy atoms in refolded model"
    return np.asarray(pts, dtype=np.float64), None


def inspect_parent_cohort(
    parent_cohort_path: Path,
    target_spec_sha: str,
    input_structure_sha: str,
    canonical_key: str,
    parent_member_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Inspect optional parent_cohort for lineage matching AND AF2 generator anti-circularity detection."""
    default_lineage = {
        "parent_cohort_artifact_ref": None,
        "parent_cohort_sha256": None,
        "parent_match_type": "standalone",
        "parent_match_evidence": None,
        "member_id": parent_member_id or "af2-mc-000",
    }
    default_ortho = {
        "upstream_capability": None,
        "upstream_is_af2_family": False,
        "upstream_weight_family": None,
    }
    if not parent_cohort_path.is_file():
        return default_lineage, default_ortho
    p_sha = sha256_file(parent_cohort_path)
    if p_sha == target_spec_sha:
        return default_lineage, default_ortho
    try:
        doc = json.loads(parent_cohort_path.read_text(encoding="utf-8"))
    except ValueError:
        return default_lineage, default_ortho
    if not isinstance(doc, dict) or not str(doc.get("schema") or "").startswith("gx.candidate_cohort/"):
        return default_lineage, default_ortho

    produced_by = doc.get("produced_by") or {}
    up_cap = str(produced_by.get("capability") or "")
    up_model_id = produced_by.get("model_identity") or {}
    up_is_af2 = any(up_cap.startswith(pref) for pref in AF2_GENERATOR_PREFIXES)
    up_wf = None
    if up_is_af2:
        if up_model_id.get("use_multimer") is True or "multimer" in str(up_model_id.get("weight_family") or "").lower():
            up_wf = "multimer_v3"
        elif up_model_id.get("use_multimer") is False or "ptm" in str(up_model_id.get("weight_family") or "").lower():
            up_wf = "ptm"
        else:
            up_wf = "multimer_v3"

    # Also check provenance_routes inside candidates for upstream AF2 generation (e.g. via Stage-1 or bridge!)
    matched_evidence = None
    matched_member_id = parent_member_id or None
    for cand in doc.get("candidates") or []:
        if not isinstance(cand, dict):
            continue
        for pr in cand.get("provenance_routes") or []:
            pcap = str((pr or {}).get("capability") or "")
            if any(pcap.startswith(pref) for pref in AF2_GENERATOR_PREFIXES):
                up_is_af2 = True
                if not up_cap or not any(up_cap.startswith(pref) for pref in AF2_GENERATOR_PREFIXES):
                    up_cap = pcap
                if up_wf is None:
                    note = str((pr or {}).get("note") or "").lower()
                    up_wf = "ptm" if ("ptm" in note and "multimer" not in note) else "multimer_v3"

        members = cand.get("conformer_members") or [cand]
        for m in members:
            if not isinstance(m, dict):
                continue
            mid = m.get("member_id") or (m.get("evaluation_lineage") or {}).get("member_id") or m.get("candidate_id")
            mkey = m.get("canonical_entity_key") or cand.get("canonical_entity_key")
            m_line = m.get("evaluation_lineage") or {}
            m_topo = (m.get("topology_evidence") or {}).get("raw_model_connectivity") or {}
            m_struct = m.get("structure") or {}
            hashes = {
                m.get("raw_structure_sha256"),
                m.get("annotated_structure_sha256"),
                m.get("conformer_structure_sha256"),
                m_line.get("raw_structure_sha256"),
                m_line.get("annotated_structure_sha256"),
                m_topo.get("raw_structure_sha256"),
                m_topo.get("annotated_structure_sha256"),
                m_struct.get("sha256"),
            }
            if input_structure_sha in hashes and mkey == canonical_key:
                if not parent_member_id or mid == parent_member_id:
                    matched_member_id = str(mid or "af2-mc-000")
                    matched_evidence = {
                        "matched_sha256": input_structure_sha,
                        "canonical_entity_key": canonical_key,
                        "member_id": matched_member_id,
                        "parent_evaluation_id": m.get("evaluation_id") or m_line.get("evaluation_id"),
                    }
                    break
        if matched_evidence is not None:
            break

    lineage = {
        "parent_cohort_artifact_ref": parent_cohort_path.name,
        "parent_cohort_sha256": p_sha,
        "parent_match_type": "exact_structure_sha256" if matched_evidence else "standalone",
        "parent_match_evidence": matched_evidence,
        "member_id": matched_member_id or parent_member_id or "af2-mc-000",
    }
    ortho = {
        "upstream_capability": up_cap or None,
        "upstream_is_af2_family": up_is_af2,
        "upstream_weight_family": up_wf,
    }
    return lineage, ortho


def verify_af2_weights(params_dir: Path, model_names: list[str]) -> list[dict[str, Any]]:
    verified: list[dict[str, Any]] = []
    for mname in model_names:
        fname = f"params_{mname}.npz"
        if fname not in AF2_WEIGHTS:
            raise Refused(f"Unsupported AF2 weight model {mname!r}")
        exp_sha, exp_bytes = AF2_WEIGHTS[fname]
        fpath = (params_dir / fname).resolve()
        if not fpath.is_file():
            raise Refused(f"AF2 weight file absent: {params_dir / fname}")
        sz = fpath.stat().st_size
        if sz != exp_bytes:
            raise Refused(f"{fname} byte size mismatch ({sz} != {exp_bytes})")
        got = sha256_file(fpath)
        if got != exp_sha:
            raise Refused(f"{fname} SHA-256 mismatch ({got} != {exp_sha})")
        verified.append({"model": mname, "file": fname, "sha256": got, "bytes": sz})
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
    ap.add_argument("--evaluation-criteria", required=True, type=Path)
    ap.add_argument("--parent-cohort", required=True, type=Path)
    ap.add_argument("--data-dir", required=True, type=Path)
    ap.add_argument("--mode", required=True, choices=("auto", "monomer", "complex"))
    ap.add_argument("--weight-profile", required=True, choices=(
        "auto", "complex_multimer_default", "complex_ptm_template_holdout", "monomer_ptm_5model",
    ))
    ap.add_argument("--cyclic", required=True, choices=("inherit", "true", "false"))
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--parent-member-id", default="")
    ap.add_argument("--num-models", required=True, type=int)
    ap.add_argument("--num-recycles", required=True, type=int)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--strict-holdout", required=True)
    ap.add_argument("--circular-shift-check", required=True)
    ap.add_argument("--hotspot-contact-cutoff", required=True, type=float)
    ap.add_argument("--forbidden-clearance-angstrom", required=True, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    strict_holdout = _bool_str(args.strict_holdout)
    circular_shift_check = _bool_str(args.circular_shift_check)
    if not (1 <= args.num_models <= 5):
        raise Refused(f"num_models must be in [1, 5], got {args.num_models}")
    if not (1 <= args.num_recycles <= 20):
        raise Refused(f"num_recycles must be in [1, 20], got {args.num_recycles}")

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    t0 = time.monotonic()

    params_dir = args.data_dir / "params"
    if not params_dir.is_dir():
        raise Refused(f"AF2 params directory absent: {params_dir}")

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise Refused("Target screening decision is not 'permitted'")

    target_spec_sha = sha256_file(args.target_spec)
    input_structure_sha = sha256_file(args.structure)

    # Load evaluation criteria (standalone or embedded)
    ec_doc: dict[str, Any] = {}
    eval_criteria_sha: str | None = None
    criteria_source = "embedded_target_spec"
    if args.evaluation_criteria.is_file() and sha256_file(args.evaluation_criteria) != target_spec_sha:
        cand_ec = json.loads(args.evaluation_criteria.read_text(encoding="utf-8"))
        if cand_ec.get("schema") in ("gx.evaluation_criteria/1", "gx.evaluation_criteria/2"):
            ec_doc = cand_ec
            eval_criteria_sha = sha256_file(args.evaluation_criteria)
            criteria_source = "standalone_evaluation_criteria"
    if not ec_doc and isinstance(spec.get("evaluation_criteria"), dict):
        ec_doc = spec["evaluation_criteria"]

    criteria_dims = ec_doc.get("dimensions") or {}
    conf_gates = ec_doc.get("confidence_gates") or {}
    declared_scope = str(ec_doc.get("applicable_scope") or "").strip()

    dc = spec.get("design_constraints") or {}
    chemistry = str(dc.get("chemistry") or "head_to_tail_amide")
    if args.cyclic == "inherit":
        cyclic_enforced = chemistry != "linear"
    else:
        cyclic_enforced = (args.cyclic == "true")

    input_chains, _in_conns, in_had_gx = parse_structure(args.structure)
    if not input_chains:
        raise Refused(f"Input structure {args.structure.name} contains no polymer chains")

    spec_target_chains = [
        str(e["chain"]) for e in (spec.get("entities") or [])
        if isinstance(e, dict) and e.get("role") in ("target", "receptor") and e.get("chain") in input_chains
    ]
    spec_requires_receptor = bool(
        any(isinstance(e, dict) and e.get("role") in ("target", "receptor") for e in (spec.get("entities") or []))
        or declared_scope in ("complex_binder", "target_complex")
        or bool(spec.get("hotspot_residues"))
        or bool(spec.get("forbidden_residues"))
    )

    receptor_missing = False
    if args.mode == "monomer":
        effective_mode = "monomer"
        binder_chain = args.binder_chain.strip() if args.binder_chain.strip() in input_chains else next(iter(input_chains))
        target_chains: list[str] = []
        if spec_requires_receptor and declared_scope == "complex_binder":
            receptor_missing = True
    elif args.mode == "auto" and len(input_chains) == 1 and not spec_requires_receptor:
        effective_mode = "monomer"
        binder_chain = args.binder_chain.strip() if args.binder_chain.strip() in input_chains else next(iter(input_chains))
        target_chains = []
    else:
        # Complex mode (or auto when receptor is expected!)
        effective_mode = "complex"
        if len(input_chains) < 2:
            raise Refused(
                f"Complex refolding requires target + binder chains (target_spec expects receptor={spec_requires_receptor}), "
                f"but structure only has chains {sorted(input_chains)}"
            )
        target_chains = spec_target_chains or [max(input_chains, key=lambda c: len(input_chains[c]))]
        non_target = [c for c in input_chains if c not in target_chains]
        if args.binder_chain.strip() and args.binder_chain.strip() in input_chains:
            binder_chain = args.binder_chain.strip()
            target_chains = [c for c in target_chains if c != binder_chain]
        elif non_target:
            binder_chain = min(non_target, key=lambda c: len(input_chains[c]))
        else:
            raise Refused(f"Could not separate binder chain from target chains {target_chains}")
        if not target_chains:
            raise Refused("No receptor target chain remaining after assigning binder chain")

    binder_in = input_chains[binder_chain]
    binder_len = len(binder_in)
    if binder_len < 3:
        raise Refused(f"Binder chain {binder_chain} too short ({binder_len} aa)")

    # Chemical identity & stereochemistry inspection (hard gate for D-AA / N-Me / unknown!)
    binder_proxies: list[dict[str, Any]] = []
    binder_aa_chars: list[str] = []
    for r in binder_in:
        cls = r["chem_class"]
        if cls != "canonical_l":
            binder_proxies.append({
                "chain": binder_chain,
                "seq_idx": r["seq_idx"],
                "auth_seq_id": r["auth_seq_id"],
                "comp_id": r["comp_id"],
                "chem_class": cls,
                "mapped_l_proxy": r["aa1"] if r["aa1"] != "X" else "A",
            })
        binder_aa_chars.append(r["aa1"] if r["aa1"] in L_AA3.values() else "A")
    binder_seq = "".join(binder_aa_chars)

    receptor_proxies: list[dict[str, Any]] = []
    for tch in target_chains:
        for r in input_chains[tch]:
            if r["chem_class"] not in ("canonical_l", "receptor_mod"):
                receptor_proxies.append({
                    "chain": tch,
                    "auth_seq_id": r["auth_seq_id"],
                    "comp_id": r["comp_id"],
                    "chem_class": r["chem_class"],
                })

    proxy_substitution_count = len(binder_proxies) + len(receptor_proxies)
    required_endpoints_present = True
    chem_issues: list[str] = []
    if chemistry == "disulfide":
        cys_pos = [i + 1 for i, aa in enumerate(binder_seq) if aa == "C"]
        if len(cys_pos) < 2:
            required_endpoints_present = False
            chem_issues.append(f"disulfide chemistry requires >=2 Cys on binder, found {len(cys_pos)}")
    elif chemistry in ("lactam", "thioether", "stapled"):
        chem_issues.append(
            f"AF2-cyclic cannot enforce explicit non-backbone covalent topology {chemistry!r}; "
            f"use Protenix-20250630/Boltz-2/AF3 covalent bond validation"
        )
    if binder_proxies:
        d_cnt = sum(1 for p in binder_proxies if p["chem_class"] == "d_aa")
        nc_cnt = len(binder_proxies) - d_cnt
        chem_issues.append(
            f"Binder contains {len(binder_proxies)} non-canonical/D-AA residues (D-AA={d_cnt}, other={nc_cnt}) "
            f"proxied to canonical L-amino acids for AF2; verdict capped at INSUFFICIENT_EVIDENCE"
        )
    if receptor_proxies:
        chem_issues.append(f"Receptor contains {len(receptor_proxies)} non-canonical residues proxied for AF2")
    if receptor_missing:
        chem_issues.append("TargetSpec/criteria requires receptor complex, but monomer mode ran without receptor")

    chemical_identity_confirmed = (
        proxy_substitution_count == 0
        and required_endpoints_present
        and not receptor_missing
        and chemistry not in ("lactam", "thioether", "stapled")
    )

    eff_chemistry = chemistry if cyclic_enforced else "linear"
    canon_seq = duval_least_rotation(binder_seq) if eff_chemistry == "head_to_tail_amide" else binder_seq
    canon_key = (
        f"head_tail:{canon_seq}" if eff_chemistry == "head_to_tail_amide"
        else f"{eff_chemistry}:{binder_seq}"
    )

    lineage_info, ortho_info = inspect_parent_cohort(
        args.parent_cohort, target_spec_sha, input_structure_sha, canon_key, args.parent_member_id.strip(),
    )

    # Resolve weight profile + anti-circular-validation holdout
    chosen_profile = args.weight_profile
    if chosen_profile == "auto":
        if effective_mode == "monomer":
            chosen_profile = "monomer_ptm_5model"
        elif ortho_info["upstream_is_af2_family"] and ortho_info["upstream_weight_family"] == "multimer_v3":
            chosen_profile = "complex_ptm_template_holdout"
        else:
            chosen_profile = "complex_multimer_default"

    if chosen_profile == "complex_multimer_default":
        if effective_mode != "complex":
            raise Refused("weight_profile='complex_multimer_default' requires complex mode")
        use_multimer = True
        use_templates = True
        weight_family = "multimer_v3"
        n_mod = min(args.num_models, 5)
        model_names = [f"model_{k}_multimer_v3" for k in range(1, n_mod + 1)]
    elif chosen_profile == "complex_ptm_template_holdout":
        if effective_mode != "complex":
            raise Refused("weight_profile='complex_ptm_template_holdout' requires complex mode")
        use_multimer = False
        use_templates = True
        weight_family = "ptm"
        n_mod = min(args.num_models, 2)  # Only model_1_ptm & model_2_ptm have template weights
        model_names = [f"model_{k}_ptm" for k in range(1, n_mod + 1)]
    else:  # monomer_ptm_5model
        if effective_mode != "monomer":
            raise Refused("weight_profile='monomer_ptm_5model' requires monomer mode")
        use_multimer = False
        use_templates = False
        weight_family = "ptm"
        n_mod = min(args.num_models, 5)
        model_names = [f"model_{k}_ptm" for k in range(1, n_mod + 1)]

    # Anti-circular-validation check against AF2-family parent generators
    orthogonality_status = "cross_architecture_orthogonal"
    orthogonality_non_af2_required = False
    if ortho_info["upstream_is_af2_family"]:
        orthogonality_non_af2_required = True
        if ortho_info["upstream_weight_family"] == weight_family:
            if strict_holdout:
                raise Refused(
                    f"Anti-circular-validation holdout violation: parent_cohort came from AF2-family generator "
                    f"{ortho_info['upstream_capability']!r} using {weight_family!r} weights; switch weight_profile "
                    f"to cross-weight holdout (e.g. 'complex_ptm_template_holdout' vs 'complex_multimer_default') "
                    f"or use weight_profile='auto'."
                )
            orthogonality_status = "same_architecture_same_weights"
        else:
            orthogonality_status = "same_architecture_heldout_weights"

    verified_weights = verify_af2_weights(params_dir, model_names)
    apply_cyclic_offset = bool(cyclic_enforced and chemistry == "head_to_tail_amide")

    install_jax_wraps_shim()
    import jax
    from colabdesign import mk_af_model

    log_buf = io.StringIO()
    per_model_records: list[dict[str, Any]] = []
    shift_rmsd_angstrom: float | None = None

    with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(log_buf), contextlib.redirect_stderr(log_buf):
        work = Path(tmp)
        target_len = 0
        target_chain_map: dict[str, str] = {}
        target_index_map: list[tuple[str, int]] = []

        if effective_mode == "complex":
            target_pdb = work / "target_only.pdb"
            target_chain_map, target_index_map = write_target_pdb_for_colabdesign(target_chains, input_chains, target_pdb)
            pdb_chain_csv = ",".join(target_chain_map[c] for c in target_chains)
            af = mk_af_model(
                protocol="binder",
                use_multimer=use_multimer,
                use_templates=True,
                initial_guess=False,
                data_dir=str(args.data_dir),
                model_names=model_names,
            )
            af.prep_inputs(
                pdb_filename=str(target_pdb),
                chain=pdb_chain_csv,
                binder_len=binder_len,
                rm_target=False,
                rm_target_seq=False,
                rm_target_sc=False,
                rm_binder=True,
                rm_binder_seq=True,
                rm_binder_sc=True,
            )
            target_len = int(af._target_len)
            expected_t_len = len(target_index_map)
            if target_len != expected_t_len:
                raise Refused(f"ColabDesign parsed target_len={target_len} != expected {expected_t_len}")
        else:
            af = mk_af_model(
                protocol="hallucination",
                use_multimer=False,
                use_templates=False,
                data_dir=str(args.data_dir),
                model_names=model_names,
            )
            af.prep_inputs(length=binder_len)
            target_len = 0

        # Apply cyclic relative-position offset STRICTLY on the binder chain slice
        res_idx = np.asarray(af._inputs["residue_index"], dtype=np.int32)
        offset_mat = (res_idx[:, None] - res_idx[None, :]).astype(np.int32)
        if apply_cyclic_offset:
            offset_mat[target_len:, target_len:] = make_cyclic_offset_matrix(binder_len)
        af._inputs["offset"] = offset_mat

        # Blind structure prediction (dropout=False, hard=True, zero binder template, empty peptide MSA)
        aux = af.predict(
            seq=binder_seq,
            num_models=len(af._model_names),
            num_recycles=args.num_recycles,
            sample_models=False,
            dropout=False,
            hard=True,
            soft=False,
            seed=args.seed,
            return_aux=True,
            verbose=True,
        )
        all_aux = aux["all"]
        n_out = int(all_aux["atom_positions"].shape[0])
        if n_out != len(af._model_names):
            raise Refused(f"AF2 returned {n_out} models, expected {len(af._model_names)}")

        # Score every model and pick best rank-0 model
        best_idx = 0
        best_rank_score = -1e9
        for m_idx, m_name in enumerate(af._model_names):
            plddt_arr = np.asarray(all_aux["plddt"][m_idx], dtype=np.float64)
            pae_mat = np.asarray(all_aux["pae"][m_idx], dtype=np.float64)
            ptm_v = float(all_aux["ptm"][m_idx])
            iptm_v = float(all_aux["i_ptm"][m_idx]) if effective_mode == "complex" else None
            b_plddt = float(np.mean(plddt_arr[target_len:])) * 100.0
            c_plddt = float(np.mean(plddt_arr)) * 100.0
            if effective_mode == "complex":
                ipae_a = float(0.5 * (np.mean(pae_mat[:target_len, target_len:]) + np.mean(pae_mat[target_len:, :target_len])))
                ipae_norm = ipae_a / 31.0
                rank_score = 0.8 * (iptm_v or 0.0) + 0.2 * ptm_v
            else:
                ipae_a = None
                ipae_norm = None
                rank_score = b_plddt / 100.0
            per_model_records.append({
                "model_idx": m_idx,
                "model_name": m_name,
                "binder_mean_plddt": b_plddt,
                "complex_plddt": c_plddt,
                "ptm": ptm_v,
                "iptm": iptm_v,
                "mean_ipae_angstrom": ipae_a,
                "mean_ipae_normalized": ipae_norm,
                "ranking_score": rank_score,
            })
            if rank_score > best_rank_score:
                best_rank_score = rank_score
                best_idx = m_idx

        # Optional circular-shift invariance check on monomer/binder
        if circular_shift_check and apply_cyclic_offset and binder_len >= 4:
            shift = binder_len // 2
            shifted_seq = binder_seq[shift:] + binder_seq[:shift]
            aux_s = af.predict(
                seq=shifted_seq,
                num_models=1,
                models=[best_idx],
                num_recycles=args.num_recycles,
                sample_models=False,
                dropout=False,
                hard=True,
                soft=False,
                seed=args.seed,
                return_aux=True,
                verbose=False,
            )
            ca_orig = np.asarray(all_aux["atom_positions"][best_idx, target_len:, 1, :], dtype=np.float64)
            ca_sh_raw = np.asarray(aux_s["all"]["atom_positions"][0, target_len:, 1, :], dtype=np.float64)
            # Un-shift residue order back to original indexing
            ca_sh = np.concatenate([ca_sh_raw[binder_len - shift:], ca_sh_raw[:binder_len - shift]], axis=0)
            if ca_orig.shape == ca_sh.shape and ca_orig.shape[0] >= 3:
                al_s, _r, _t = kabsch_align(ca_sh, ca_orig)
                shift_rmsd_angstrom = rmsd(al_s, ca_orig)

        # Build chain specs to emit clean mmCIF preserving target + binder chain IDs
        chain_specs: list[tuple[str, int, int, list[dict[str, Any]] | None]] = []
        cursor = 0
        if effective_mode == "complex":
            for tch in target_chains:
                ca_res = [r for r in input_chains[tch] if "CA" in r["atoms"]]
                chain_specs.append((tch, cursor, cursor + len(ca_res), ca_res))
                cursor += len(ca_res)
        # Ensure binder chain ID does not collide with target chain IDs
        out_binder_chain = binder_chain
        if out_binder_chain in target_chains:
            out_binder_chain = next(c for c in "BCDEFGHIJKLMNOPQRSTUVWXYZA" if c not in target_chains)
        chain_specs.append((out_binder_chain, cursor, cursor + binder_len, binder_in))

        struct_dir = out / "structures"
        struct_dir.mkdir(parents=True, exist_ok=True)
        for m_idx, rec in enumerate(per_model_records):
            mcif, _ = atom37_to_mmcif(
                np.asarray(all_aux["atom_positions"][m_idx]),
                np.asarray(all_aux["atom_mask"][m_idx]),
                np.asarray(all_aux["aatype"][m_idx]),
                np.asarray(all_aux["plddt"][m_idx]),
                chain_specs,
                f"af2_{rec['model_name']}",
            )
            mpath = struct_dir / f"{rec['model_name']}.cif"
            mpath.write_text(mcif, encoding="utf-8")
            rec["cif"] = f"structures/{mpath.name}"
            rec["cif_sha256"] = sha256_file(mpath)

        best_cif_text, ref_chains = atom37_to_mmcif(
            np.asarray(all_aux["atom_positions"][best_idx]),
            np.asarray(all_aux["atom_mask"][best_idx]),
            np.asarray(all_aux["aatype"][best_idx]),
            np.asarray(all_aux["plddt"][best_idx]),
            chain_specs,
            f"af2_mc_{'cyc' if cyclic_enforced else 'open'}",
        )
        dest_cif = out / "refolded-complex.cif"
        dest_cif.write_text(best_cif_text, encoding="utf-8")
        raw_structure_sha256 = sha256_file(dest_cif)
        annotated_structure_sha256 = raw_structure_sha256

    log_text = log_buf.getvalue()
    (out / "upstream-run.log").write_text(log_text, encoding="utf-8")

    # Geometry & closure measurements on best rank-0 model
    best_m = per_model_records[best_idx]
    ref_binder = ref_chains[out_binder_chain]
    ref_target_map = {tch: tch for tch in target_chains}

    first_r, last_r = ref_binder[0], ref_binder[-1]
    if chemistry == "disulfide":
        cys_idx = [i for i, r in enumerate(ref_binder) if r["aa1"] == "C"]
        if len(cys_idx) >= 2 and "SG" in ref_binder[cys_idx[0]]["atoms"] and "SG" in ref_binder[cys_idx[-1]]["atoms"]:
            bond_dist = math.dist(ref_binder[cys_idx[0]]["atoms"]["SG"], ref_binder[cys_idx[-1]]["atoms"]["SG"])
        else:
            bond_dist = None
        accepted_range = list(DISULFIDE_RANGE)
        atom_pair = "SG_first-SG_last"
        oxt_absent = True
        ca_c_n = c_n_ca = o_c_n = ca_ca = None
        in_range = bool(bond_dist is not None and DISULFIDE_RANGE[0] <= bond_dist <= DISULFIDE_RANGE[1])
        angles_ok = True
        chem_geom_issues = [] if in_range else [f"Disulfide SG-SG={bond_dist} outside {DISULFIDE_RANGE}"]
        post_refold_closed = in_range
    else:
        c_l, n_f = last_r["atoms"].get("C"), first_r["atoms"].get("N")
        ca_l, o_l, ca_f = last_r["atoms"].get("CA"), last_r["atoms"].get("O"), first_r["atoms"].get("CA")
        bond_dist = math.dist(c_l, n_f) if (c_l is not None and n_f is not None) else None
        oxt_absent = "OXT" not in last_r["atoms"]
        ca_c_n = _angle_deg(ca_l, c_l, n_f)
        c_n_ca = _angle_deg(c_l, n_f, ca_f)
        o_c_n = _angle_deg(o_l, c_l, n_f)
        ca_ca = math.dist(ca_l, ca_f) if (ca_l is not None and ca_f is not None) else None
        accepted_range = list(AMIDE_AF2_RANGE)
        atom_pair = "C_last-N_first"
        in_range = bool(bond_dist is not None and AMIDE_AF2_RANGE[0] <= bond_dist <= AMIDE_AF2_RANGE[1])
        chem_geom_issues = []
        if not in_range:
            chem_geom_issues.append(f"AF2 unrelaxed closing C-N={bond_dist} A outside {AMIDE_AF2_RANGE}")
        elif bond_dist is not None and not (AMIDE_IDEAL_RANGE[0] <= bond_dist <= AMIDE_IDEAL_RANGE[1]):
            chem_geom_issues.append(
                f"AF2 unrelaxed C-N={bond_dist:.3f} A within AF2 offset tolerance {AMIDE_AF2_RANGE} "
                f"but outside ideal peptide window {AMIDE_IDEAL_RANGE}; run rosetta-macrocycle-bridge relaxation"
            )
        angles_ok = bool(
            (ca_c_n is not None and CA_C_N_RANGE[0] <= ca_c_n <= CA_C_N_RANGE[1])
            and (c_n_ca is not None and C_N_CA_RANGE[0] <= c_n_ca <= C_N_CA_RANGE[1])
            and (o_c_n is not None and O_C_N_RANGE[0] <= o_c_n <= O_C_N_RANGE[1])
            and (ca_ca is None or ca_ca >= MIN_CA_CA)
        )
        if not angles_ok:
            chem_geom_issues.append(
                f"Closing amide angles/CA-CA outside tolerance (CA-C-N={ca_c_n}, C-N-CA={c_n_ca}, O-C-N={o_c_n}, CA-CA={ca_ca})"
            )
        post_refold_closed = bool(in_range and oxt_absent and angles_ok)

    clashes = count_intra_ring_clashes(ref_binder)

    # Kabsch RMSDs (binder scRMSD + target-aligned complex L-RMSD with aa1 verification!)
    in_b_ca = np.asarray([r["atoms"]["CA"] for r in binder_in if "CA" in r["atoms"]], dtype=np.float64)
    ref_b_ca = np.asarray([r["atoms"]["CA"] for r in ref_binder if "CA" in r["atoms"]], dtype=np.float64)
    binder_rmsd: float | None = None
    if in_b_ca.shape == ref_b_ca.shape and in_b_ca.shape[0] >= 3:
        aligned_b, _rot, _tr = kabsch_align(ref_b_ca, in_b_ca)
        binder_rmsd = rmsd(aligned_b, in_b_ca)

    pose_rmsd: float | None = None
    pose_req_cnt = 0
    pose_map_cnt = 0
    pose_unmapped: list[str] = []

    hot_refs = spec.get("hotspot_residues") or []
    forb_refs = spec.get("forbidden_residues") or []
    hot_map_cnt = 0
    hot_eval_cnt = 0
    hotspot_hits = 0
    hotspot_cov: float | None = None
    hot_unmapped: list[str] = []
    forb_map_cnt = 0
    forb_eval_cnt = 0
    forb_viol_cnt = 0
    min_forb_dist: float | None = None
    forb_unmapped: list[str] = []

    geom_dims = criteria_dims.get("geometry") or {}
    site_dims = criteria_dims.get("site_contact") or {}
    pose_dims = criteria_dims.get("pose_preservation") or {}
    forb_thr = float(
        args.forbidden_clearance_angstrom if args.forbidden_clearance_angstrom != -1.0
        else (geom_dims.get("forbidden_clearance_angstrom") or spec.get("forbidden_clearance_angstrom") or 5.0)
    )

    if effective_mode == "complex":
        in_t_ca_list = []
        ref_t_ca_list = []
        for tch in target_chains:
            r_in_ca = [r for r in input_chains[tch] if "CA" in r["atoms"]]
            r_ref_list = ref_chains[ref_target_map[tch]]
            pose_req_cnt += len(r_in_ca)
            if len(r_in_ca) != len(r_ref_list):
                pose_unmapped.append(f"target chain {tch} length mismatch {len(r_in_ca)} != {len(r_ref_list)}")
                continue
            for ri, rr in zip(r_in_ca, r_ref_list):
                if ri["aa1"] != rr["aa1"] and ri["chem_class"] == "canonical_l":
                    pose_unmapped.append(f"target {tch}:{ri['auth_seq_id']} aa1 mismatch {ri['aa1']} != {rr['aa1']}")
                    continue
                if "CA" in rr["atoms"]:
                    in_t_ca_list.append(ri["atoms"]["CA"])
                    ref_t_ca_list.append(rr["atoms"]["CA"])
                    pose_map_cnt += 1
        if len(in_t_ca_list) >= 3 and in_b_ca.shape == ref_b_ca.shape and in_b_ca.shape[0] >= 3:
            _al_t, rot_t, tr_t = kabsch_align(np.asarray(ref_t_ca_list), np.asarray(in_t_ca_list))
            pose_rmsd = rmsd(ref_b_ca @ rot_t + tr_t, in_b_ca)

        binder_pts = np.asarray([pt for r in ref_binder for pt in r["heavy_coords"]], dtype=np.float64)
        numbering_offsets, _ = build_numbering_lookup(spec, input_chains, ref_chains, ref_target_map)
        ca_input_chains = {tch: [r for r in input_chains[tch] if "CA" in r["atoms"]] for tch in target_chains}

        for hr in hot_refs:
            pts, err = resolve_target_residue(hr, target_chains[0], ca_input_chains, ref_chains, ref_target_map, numbering_offsets)
            if err is not None or pts is None:
                hot_unmapped.append(err or str(hr))
                continue
            hot_map_cnt += 1
            if binder_pts.size > 0:
                hot_eval_cnt += 1
                dmin = float(np.sqrt(np.min(np.sum((binder_pts[:, None, :] - pts[None, :, :]) ** 2, axis=2))))
                if dmin <= args.hotspot_contact_cutoff:
                    hotspot_hits += 1
        if hot_eval_cnt > 0:
            hotspot_cov = hotspot_hits / float(hot_eval_cnt)

        fdists = []
        for fr in forb_refs:
            pts, err = resolve_target_residue(fr, target_chains[0], ca_input_chains, ref_chains, ref_target_map, numbering_offsets)
            if err is not None or pts is None:
                forb_unmapped.append(err or str(fr))
                continue
            forb_map_cnt += 1
            if binder_pts.size > 0:
                forb_eval_cnt += 1
                dmin = float(np.sqrt(np.min(np.sum((binder_pts[:, None, :] - pts[None, :, :]) ** 2, axis=2))))
                fdists.append(dmin)
                if dmin < forb_thr:
                    forb_viol_cnt += 1
        if fdists:
            min_forb_dist = min(fdists)

    # Multi-model ensemble averages + rank-0 best metrics
    binder_mean_plddt = float(best_m["binder_mean_plddt"])
    complex_plddt = float(best_m["complex_plddt"])
    ptm_val = float(best_m["ptm"])
    iptm_val = best_m["iptm"]
    mean_ipae_a = best_m["mean_ipae_angstrom"]
    mean_ipae_norm = best_m["mean_ipae_normalized"]
    mean_models_iptm = (
        float(np.mean([m["iptm"] for m in per_model_records if m["iptm"] is not None]))
        if effective_mode == "complex" else None
    )
    mean_models_ipae_a = (
        float(np.mean([m["mean_ipae_angstrom"] for m in per_model_records if m["mean_ipae_angstrom"] is not None]))
        if effective_mode == "complex" else None
    )

    # Orthogonal Verdicts + Confidence Gates
    rej_reasons: list[str] = []
    insuff_reasons: list[str] = []

    if cyclic_enforced and not post_refold_closed:
        rej_reasons.append(f"Post-refold closure failed ({atom_pair}={bond_dist} A, oxt_absent={oxt_absent}, angles_ok={angles_ok})")
    if clashes > 0:
        rej_reasons.append(f"Intra-ring heavy-atom clashes={clashes}")
    if effective_mode == "complex" and forb_refs:
        if forb_unmapped:
            insuff_reasons.append(f"Unmapped forbidden residues ({len(forb_unmapped)}/{len(forb_refs)}): {forb_unmapped[:3]}")
        if min_forb_dist is not None and min_forb_dist < forb_thr:
            rej_reasons.append(f"Post-refold forbidden clearance {min_forb_dist:.3f} A < {forb_thr} A")

    if rej_reasons:
        geom_verdict = "FAIL"
    elif forb_unmapped:
        geom_verdict = "UNKNOWN"
    else:
        geom_verdict = "PASS"

    site_req = bool(site_dims.get("required")) and effective_mode == "complex"
    if not site_req:
        site_verdict = "N/A"
    elif not hot_refs or hot_eval_cnt == 0:
        site_verdict = "UNKNOWN"
        insuff_reasons.append(f"Site contact required but 0/{len(hot_refs)} hotspots evaluable ({hot_unmapped[:3]})")
    else:
        min_hits = int(site_dims.get("min_hotspot_hits", 1))
        min_cov = float(site_dims.get("min_hotspot_coverage", 0.0))
        if hotspot_hits >= min_hits and (hotspot_cov or 0.0) >= min_cov:
            site_verdict = "PASS"
        else:
            site_verdict = "FAIL"
            rej_reasons.append(f"Hotspot hits={hotspot_hits} (<{min_hits}) or coverage={hotspot_cov} (<{min_cov})")

    pose_req = bool(pose_dims.get("required")) and effective_mode == "complex"
    if not pose_req:
        pose_verdict = "N/A"
    elif pose_rmsd is None:
        pose_verdict = "UNKNOWN"
        insuff_reasons.append(f"Pose preservation required but target alignment failed ({pose_unmapped[:3]})")
    else:
        max_prmsd = float(pose_dims.get("max_pose_rmsd_angstrom", 5.0))
        if pose_rmsd <= max_prmsd:
            pose_verdict = "PASS"
        else:
            pose_verdict = "FAIL"
            rej_reasons.append(f"Complex binder pose L-RMSD {pose_rmsd:.3f} A > {max_prmsd} A")

    # Confidence gates evaluation (B:P0-07 fix! Supports canonical EvaluationCriteriaV2 list AND legacy dict)
    conf_applied = False
    conf_failed: list[str] = []
    metric_lookup = {
        "binder_mean_plddt": binder_mean_plddt,
        "complex_plddt": complex_plddt,
        "iptm": iptm_val,
        "ptm": ptm_val,
        "mean_ipae_angstrom": mean_ipae_a,
        "mean_ipae_normalized": mean_ipae_norm,
        "binder_backbone_rmsd_angstrom": binder_rmsd,
    }
    if isinstance(conf_gates, list) and conf_gates:
        for gate in conf_gates:
            if not isinstance(gate, dict) or not gate.get("required", True):
                continue
            gscope = str(gate.get("scope") or "all")
            if gscope != "all" and gscope != effective_mode:
                continue
            mname = str(gate.get("metric") or "")
            measured = metric_lookup.get(mname)
            if measured is None or gate.get("threshold") is None:
                continue
            thr = float(gate["threshold"])
            op = str(gate.get("operator") or "ge")
            conf_applied = True
            ok = (
                (measured >= thr) if op == "ge"
                else (measured > thr) if op == "gt"
                else (measured <= thr) if op == "le"
                else (measured < thr)
            )
            if not ok:
                conf_failed.append(f"{mname}: {measured:.4f} fails {op} {thr}")
    elif isinstance(conf_gates, dict) and conf_gates:
        gate_checks = [
            ("min_binder_plddt", binder_mean_plddt, ">="),
            ("min_complex_plddt", complex_plddt, ">="),
            ("min_iptm", iptm_val, ">="),
            ("min_ptm", ptm_val, ">="),
            ("max_ipae_angstrom", mean_ipae_a, "<="),
            ("max_ipae_normalized", mean_ipae_norm, "<="),
            ("max_binder_rmsd_angstrom", binder_rmsd, "<="),
        ]
        for gkey, measured, op in gate_checks:
            if gkey not in conf_gates or conf_gates[gkey] is None:
                continue
            thr = float(conf_gates[gkey])
            if measured is None:
                continue
            conf_applied = True
            ok = (measured >= thr) if op == ">=" else (measured <= thr)
            if not ok:
                conf_failed.append(f"{gkey}: {measured:.4f} fails {op} {thr}")
    if not conf_applied:
        conf_verdict = "N/A"
    elif conf_failed:
        conf_verdict = "FAIL"
        rej_reasons.extend(conf_failed)
    else:
        conf_verdict = "PASS"

    if not chemical_identity_confirmed:
        insuff_reasons.extend(chem_issues)
    if orthogonality_non_af2_required:
        insuff_reasons.append(
            f"Anti-circular-validation: upstream generator {ortho_info['upstream_capability']!r} is AF2-family "
            f"(orthogonality_status={orthogonality_status}); non-AF2 refolder (Protenix-20250630/Boltz-2/AF3) "
            f"required before run-level PROMOTABLE"
        )

    if not chemical_identity_confirmed:
        # Evaluating an L-AA proxy cannot legitimately PROMOTE or REJECT a D-AA/non-canonical molecule.
        overall_verdict = "INSUFFICIENT_EVIDENCE"
    elif any(v == "FAIL" for v in (geom_verdict, site_verdict, pose_verdict, conf_verdict)):
        overall_verdict = "REJECTED"
    elif any(v == "UNKNOWN" for v in (geom_verdict, site_verdict, pose_verdict, conf_verdict)):
        overall_verdict = "INSUFFICIENT_EVIDENCE"
    else:
        overall_verdict = "PROMOTABLE"

    req_dims = ["geometry"]
    if site_req:
        req_dims.append("site_contact")
    if pose_req:
        req_dims.append("pose_preservation")
    if conf_applied:
        req_dims.append("confidence_gates")

    valid_scopes = (
        "monomer_geometry", "stage1_geometry", "complex_geometry_only",
        "complex_site_targeted", "complex_pose_targeted", "complex_site_and_pose",
    )
    if declared_scope in valid_scopes:
        applicable_scope = declared_scope
    elif effective_mode != "complex":
        applicable_scope = "monomer_geometry"
    elif site_req and pose_req:
        applicable_scope = "complex_site_and_pose"
    elif site_req:
        applicable_scope = "complex_site_targeted"
    elif pose_req:
        applicable_scope = "complex_pose_targeted"
    else:
        applicable_scope = "complex_geometry_only"

    cohort_id = f"af2-mc-{started:%Y%m%dT%H%M%SZ}"
    member_id = lineage_info["member_id"]
    eval_id = "eval-" + hashlib.sha256(
        f"{CAPABILITY}|{cohort_id}|{canon_key}|{member_id}|{input_structure_sha}|{raw_structure_sha256}|{chosen_profile}".encode("utf-8")
    ).hexdigest()[:24]

    raw_measurements: dict[str, float | None] = {
        "closure_bond_length_angstrom": bond_dist,
        "binder_backbone_rmsd_angstrom": binder_rmsd,
        "complex_binder_pose_rmsd_angstrom": pose_rmsd,
        "binder_mean_plddt": binder_mean_plddt,
        "complex_plddt": complex_plddt,
        "iptm": iptm_val,
        "ptm": ptm_val,
        "mean_ipae_angstrom": mean_ipae_a,
        "mean_ipae_normalized": mean_ipae_norm,
        "ensemble_mean_iptm": mean_models_iptm,
        "ensemble_mean_ipae_angstrom": mean_models_ipae_a,
        "circular_shift_rmsd_angstrom": shift_rmsd_angstrom,
        "hotspot_contacts_count": float(hotspot_hits),
        "hotspot_coverage_fraction": hotspot_cov,
        "min_forbidden_clearance_angstrom": min_forb_dist,
        "intra_ring_clash_count": float(clashes),
        "chemical_identity_confirmed_flag": 1.0 if chemical_identity_confirmed else 0.0,
        "proxy_substitution_count": float(proxy_substitution_count),
        "required_endpoints_present_flag": 1.0 if required_endpoints_present else 0.0,
        "receptor_present_flag": 0.0 if receptor_missing else 1.0,
        "same_sequence_entity_collision_flag": 0.0,
        "orthogonality_non_af2_required_flag": 1.0 if orthogonality_non_af2_required else 0.0,
    }

    scores = [
        {"metric": "post_refold_closed", "value": 1 if post_refold_closed else 0, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "binder_backbone_rmsd_angstrom", "value": binder_rmsd, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "binder_mean_plddt", "value": binder_mean_plddt, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "iptm", "value": iptm_val, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "mean_ipae_angstrom", "value": mean_ipae_a, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "hotspot_coverage_fraction", "value": hotspot_cov, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "post_refold_min_forbidden_clearance_angstrom", "value": min_forb_dist, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "complex_binder_pose_rmsd_angstrom", "value": pose_rmsd, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "complex_plddt", "value": complex_plddt, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "ptm", "value": ptm_val, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "hotspot_contacts_count", "value": hotspot_hits, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "intra_ring_clash_count", "value": clashes, "unit": "1", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "mean_ipae_normalized", "value": mean_ipae_norm, "unit": "1", "capability": CAPABILITY, "higher_is_better": False},
    ]

    filters = [
        {
            "filter": "chemical_identity_verified",
            "passed": chemical_identity_confirmed,
            "capability": CAPABILITY,
            "measured": proxy_substitution_count,
            "threshold": 0,
            "reason": "; ".join(chem_issues)[:600] if chem_issues else "All binder/receptor residues canonical L-amino acids",
        },
        {
            "filter": "af2_cyclic_closure_geometry",
            "passed": (not cyclic_enforced) or post_refold_closed,
            "capability": CAPABILITY,
            "measured": round(bond_dist, 4) if bond_dist is not None else None,
            "threshold": f"{accepted_range[0]}-{accepted_range[1]} A",
            "reason": "; ".join(chem_geom_issues)[:600] if chem_geom_issues else "Within ideal closing geometry",
        },
        {
            "filter": "anti_circular_orthogonality",
            "passed": not orthogonality_non_af2_required,
            "capability": CAPABILITY,
            "measured": orthogonality_status,
            "threshold": "cross_architecture_orthogonal",
            "reason": (
                "AF2-family parent detected; cross-weight holdout applied, non-AF2 orthogonal refolder still required"
                if orthogonality_non_af2_required else "Independent cross-architecture AF2-cyclic refold"
            ),
        },
    ]

    evaluation_lineage = {
        "evaluation_id": eval_id,
        "stage": "stage2_cofold",
        "canonical_entity_key": canon_key,
        "member_id": member_id,
        "input_structure_sha256": input_structure_sha,
        "target_spec_sha256": target_spec_sha,
        "parent_cohort_artifact_ref": lineage_info["parent_cohort_artifact_ref"],
        "parent_cohort_sha256": lineage_info["parent_cohort_sha256"],
        "evaluation_criteria_sha256": eval_criteria_sha,
        "raw_structure_sha256": raw_structure_sha256,
        "annotated_structure_sha256": annotated_structure_sha256,
        "parent_match_type": lineage_info["parent_match_type"],
        "parent_match_evidence": lineage_info["parent_match_evidence"],
        "conformer_structure_sha256": input_structure_sha,
    }

    topology_evidence = {
        "input_closure_requirement": {
            "chemistry": eff_chemistry,
            "cyclic_requested": cyclic_enforced,
            "source": "target_spec.design_constraints.chemistry" if args.cyclic == "inherit" else "parameter.cyclic",
            "details": (
                f"af2_cyclic_relative_position_offset applied on binder slice [{target_len}:{target_len + binder_len}]"
                if apply_cyclic_offset else f"linear offset (cyclic_enforced={cyclic_enforced}, chemistry={chemistry})"
            ),
        },
        "raw_model_connectivity": {
            "present": False,
            "declared_connections": 0,
            "connection_ids": [],
            "inspected_before_gx_annotation": True,
            "source_artifact": "refolded-complex.cif",
            "origin_stage": "stage2_cofold",
            "origin_raw_model_connectivity": False,
            "raw_structure_sha256": raw_structure_sha256,
            "annotated_structure_sha256": annotated_structure_sha256,
            "inherited_from_upstream_cohort": False,
            "input_file_had_gx_annotation": in_had_gx,
            "gx_annotated_connection_ids": [],
        },
        "gx_added_annotation": {
            "appended": False,
            "counts_as_independent_evidence": False,
            "reason": "AF2-cyclic uses relative-position offset and never writes covalent _struct_conn; raw coordinates preserved.",
            "origin_stage": "stage2_cofold",
            "annotation_marker": None,
        },
        "coordinate_measured_closure": {
            "atom_pair": atom_pair,
            "raw_bond_length_angstrom": bond_dist,
            "accepted_range_angstrom": accepted_range,
            "in_range": in_range,
            "chemical_geometry_checks": {
                "oxt_absent_at_c_terminus": oxt_absent,
                "ca_c_n_angle_deg": ca_c_n,
                "c_n_ca_angle_deg": c_n_ca,
                "o_c_n_angle_deg": o_c_n,
                "closing_ca_distance_angstrom": ca_ca,
                "angles_valid": angles_ok,
                "passed": post_refold_closed,
                "issues": chem_geom_issues,
            },
        },
    }

    verdicts = {
        "geometry_verdict": geom_verdict,
        "site_contact_verdict": site_verdict,
        "pose_preservation_verdict": pose_verdict,
        "confidence_gate_verdict": conf_verdict,
        "overall_verdict": overall_verdict,
        "passed_all": overall_verdict == "PROMOTABLE",
        "applicable_scope": applicable_scope,
        "required_dimensions": req_dims,
        "rejection_reasons": rej_reasons,
        "insufficient_evidence_reasons": insuff_reasons,
        "criteria_provenance": {
            "criteria_version": str(ec_doc.get("criteria_version") or "af2-cyclic-default"),
            "frozen_at_goal_version": ec_doc.get("frozen_at_goal_version"),
            "frozen_at_branch_revision": ec_doc.get("frozen_at_branch_revision"),
            "target_spec_sha256": target_spec_sha,
            "criteria_source": criteria_source,
            "hotspot_origin": ec_doc.get("hotspot_origin") or spec.get("hotspot_origin"),
            "confidence_gates_applied": conf_applied,
        },
    }

    mapping_denominators = {
        "site_contact": {
            "requested_count": len(hot_refs),
            "mapped_count": hot_map_cnt,
            "evaluable_count": hot_eval_cnt,
            "hit_count": hotspot_hits,
            "unmapped_reasons": hot_unmapped,
        },
        "forbidden_clearance": {
            "requested_count": len(forb_refs),
            "mapped_count": forb_map_cnt,
            "evaluable_count": forb_eval_cnt,
            "hit_count": forb_viol_cnt,
            "unmapped_reasons": forb_unmapped,
        },
        "pose_alignment": {
            "requested_count": pose_req_cnt,
            "mapped_count": pose_map_cnt,
            "evaluable_count": pose_map_cnt,
            "hit_count": pose_map_cnt,
            "unmapped_reasons": pose_unmapped,
        },
    }

    closure_obj: dict[str, Any] = {
        "declared_connections": 0,
        "bond_length_in_range": in_range,
        "accepted_range_angstrom": accepted_range,
    }
    if bond_dist is not None:
        closure_obj["bond_length_angstrom"] = bond_dist

    candidate = {
        "candidate_id": member_id,
        "member_id": member_id,
        "evaluation_id": eval_id,
        "chemistry": eff_chemistry,
        "sequence": binder_seq,
        "length": binder_len,
        "canonical_entity_key": canon_key,
        "evaluation_lineage": evaluation_lineage,
        "closure": closure_obj,
        "topology_evidence": topology_evidence,
        "verdicts": verdicts,
        "mapping_denominators": mapping_denominators,
        "raw_measurements": raw_measurements,
        "structure": {
            "artifact_ref": "refolded-complex.cif",
            "format": "mmcif",
            "sha256": annotated_structure_sha256,
        },
        "provenance_routes": [
            {
                "stage": "fold_evaluation",
                "capability": CAPABILITY,
                "note": (
                    f"AF2-cyclic {chosen_profile} ({','.join(af._model_names)}) mode={effective_mode} "
                    f"cyclic_offset={apply_cyclic_offset} recycles={args.num_recycles} seed={args.seed} "
                    f"ortho={orthogonality_status}"
                )[:600],
            },
            {
                "stage": "interface_evaluation",
                "capability": CAPABILITY,
                "note": (
                    f"verdicts: geom={geom_verdict}, site={site_verdict}, pose={pose_verdict}, "
                    f"conf={conf_verdict} -> {overall_verdict}"
                )[:600],
            },
        ],
        "scores": scores,
        "filters": filters,
    }

    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": cohort_id,
        "target_id": str(spec.get("target_id") or args.structure.stem),
        "produced_by": {
            "capability": CAPABILITY,
            "env_id": ENV_ID,
            "model_identity": {
                "model_family": "alphafold2_cyclic_offset",
                "weight_profile": chosen_profile,
                "weight_family": weight_family,
                "models_used": ",".join(af._model_names),
                "best_model": best_m["model_name"],
                "cyclization_mechanism": "af2_cyclic_relative_position_offset" if apply_cyclic_offset else "linear",
                "mode": effective_mode,
                "target_template_used": effective_mode == "complex",
                "binder_template_used": False,
                "peptide_msa": "empty",
                "num_recycles": args.num_recycles,
                "orthogonality_status": orthogonality_status,
                "upstream_generator": ortho_info["upstream_capability"],
            },
            "randomness": {"mode": "seeded", "seed": int(args.seed)},
        },
        "candidates": [candidate],
        "denominators": {
            "generated": len(per_model_records),
            "distinct_entities": 1,
            "evaluated": 1,
            "passed": 1 if overall_verdict == "PROMOTABLE" else 0,
            "promotable": 1 if overall_verdict == "PROMOTABLE" else 0,
            "rejected": 1 if overall_verdict == "REJECTED" else 0,
            "insufficient_evidence": 1 if overall_verdict == "INSUFFICIENT_EVIDENCE" else 0,
            "interface_passed": 1 if (effective_mode == "complex" and overall_verdict == "PROMOTABLE") else 0,
            "stage_counts": [
                {"stage": "fold_evaluation", "entered": 1, "survived": 1 if geom_verdict == "PASS" else 0},
                {"stage": "interface_evaluation", "entered": 1 if geom_verdict == "PASS" else 0, "survived": 1 if overall_verdict == "PROMOTABLE" else 0},
            ],
        },
        "limitations": (
            f"Primary AF2-cyclic refolding via ColabDesign native batch['offset'] ({chosen_profile}, "
            f"{','.join(af._model_names)}, recycles={args.num_recycles}, peptide_msa=empty). "
            "AF2 enforces ring closure through cyclic relative-position encoding rather than an explicit covalent "
            "bond energy term; pair with rosetta-macrocycle-bridge@1 for bonded closure relaxation and an "
            "orthogonal non-AF2 refolder (Protenix-20250630 / Boltz-2 / AF3) for cross-architecture confirmation. "
            "Only canonical L-amino acids are natively modeled (D-AA/N-Me inputs are capped at INSUFFICIENT_EVIDENCE)."
        ),
    }

    chemical_identity_obj = {
        "confirmed": chemical_identity_confirmed,
        "confirmed_flag": 1 if chemical_identity_confirmed else 0,
        "proxy_substitution_count": proxy_substitution_count,
        "binder_proxies": binder_proxies,
        "receptor_proxies": receptor_proxies,
        "required_endpoints_present": required_endpoints_present,
        "receptor_present": not receptor_missing,
        "issues": chem_issues,
    }

    metrics_report = {
        "schema": "gx.af2_macrocycle_metrics/1",
        "capability": CAPABILITY,
        "evaluation_id": eval_id,
        "weight_profile": chosen_profile,
        "weight_family": weight_family,
        "models_used": af._model_names,
        "best_model": best_m["model_name"],
        "verified_weights": verified_weights,
        "mode": effective_mode,
        "cyclic_offset_applied": apply_cyclic_offset,
        "orthogonality": {
            "status": orthogonality_status,
            "non_af2_orthogonal_required": orthogonality_non_af2_required,
            **ortho_info,
        },
        "chemical_identity": chemical_identity_obj,
        "per_model_results": per_model_records,
        "circular_shift_rmsd_angstrom": shift_rmsd_angstrom,
        "raw_measurements": raw_measurements,
        "closure": closure_obj,
        "topology_evidence": topology_evidence,
        "verdicts": verdicts,
        "mapping_denominators": mapping_denominators,
        "environment": {
            "python": sys.version.split()[0],
            "jax": jax.__version__,
            "devices": [str(d) for d in jax.devices()],
        },
        "elapsed_seconds": round(time.monotonic() - t0, 2),
    }

    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "interface-metrics.json").write_text(json.dumps(metrics_report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "capability": CAPABILITY,
        "weight_profile": chosen_profile,
        "best_model": best_m["model_name"],
        "cyclic_offset_applied": apply_cyclic_offset,
        "post_refold_closed": post_refold_closed,
        "closure_bond_angstrom": bond_dist,
        "binder_backbone_rmsd_angstrom": binder_rmsd,
        "complex_binder_pose_rmsd_angstrom": pose_rmsd,
        "binder_mean_plddt": binder_mean_plddt,
        "iptm": iptm_val,
        "mean_ipae_angstrom": mean_ipae_a,
        "chemical_identity_confirmed": chemical_identity_confirmed,
        "orthogonality_status": orthogonality_status,
        "overall_verdict": overall_verdict,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
