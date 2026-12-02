#!/usr/bin/env python3
"""Orthogonal AlphaFold 3 cyclic macrocycle co-folding with HighFold4 connectivity preparation.

Runs under ``control-plane-python`` (stdlib-only) and invokes verified ``archival-af3/source/run_alphafold.py``
(sha256 e429c22a...) with ``archival-af3/weights/af3.bin.zst`` (sha256 79c91d54...) inside
``archival-af3/env/bin/python`` with ``--run_data_pipeline=false``.

Why HighFold4-compatible multi-CCD connectivity translation is required for verified AF3:
- Verified stock AF3 silently drops polymer-to-polymer ``bondedAtomPairs`` on ``protein`` chains.
- Representing the cyclic peptide chain as a multi-CCD ``ligand`` entity (preserving exact L- and
  D-amino acid CCD codes, e.g. DAR/DPR/DGN in 6BEN) with explicit ``bondedAtomPairs`` for all
  peptide backbone ``C(i)-N(i+1)`` linkages PLUS the head-to-tail closing bond ``C(L)-N(1)``
  (when cyclic=true; omitted when cyclic=false) causes AF3 to actively featurize every covalent
  bond in ``tokens_to_ligand_ligand_bonds``, strip leaving ``OXT`` atoms, and keep the peptide
  at empty MSA and zero templates, while the target ``protein`` chain consumes the Run's single
  ``af3-msa-template-search@1`` ``data.json`` (full MSA + structural templates).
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

CAPABILITY = "af3-macrocycle-cofold-eval@2"
ENV_ID = "control-plane-python"
RUNNER_SHA256 = "e429c22a1d1f36306c644238c5dd0058b4d9b4d847da158a0a3d583917baa26a"
WEIGHTS_SHA256 = "79c91d5401fb89ecbd1692c40eb2351db2772654c597f557d674cbc0fff05616"
WEIGHTS_NAME = "af3.bin.zst"

AMIDE_RANGE = (1.28, 1.38)
CA_C_N_RANGE = (85.0, 155.0)
C_N_CA_RANGE = (85.0, 180.0)
O_C_N_RANGE = (85.0, 160.0)
MIN_CA_CA = 2.2
DEFAULT_CLASH_CUTOFF = 2.0
GX_ANNOTATION_MARKER = "GX_DERIVED_CLOSURE_ANNOTATION"
GX_ANNOTATION_COMMENT = "# GX_ADDED_STRUCT_CONN_ANNOTATION"
GX_ANNOTATION_CONN_ID = "covale_gx1"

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
AA1_TO_3 = {v: k for k, v in L_AA3.items()}
WATER_RES = frozenset({"HOH", "DOD", "WAT", "H2O"})
BACKBONE_REQUIRED = frozenset({"N", "CA", "C"})
PRIMARY_ALTLOCS = frozenset({"", ".", "?", "A", "1"})


class Refused(Exception):
    """Fail-closed error naming the violated precondition or runtime fault."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def a3m_depth(text: str) -> int:
    return sum(1 for ln in text.splitlines() if ln.startswith(">")) if text else 0


def open_text(path: Path):
    if path.suffix.lower() == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("rt", encoding="utf-8", errors="replace")


def comp_to_aa1(comp_id: str) -> str:
    c = comp_id.upper()
    if c.startswith("GX_"):
        c = c[3:]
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


# --------------------------------------------------------------------------- Pure-stdlib Horn Kabsch

def _jacobi_4x4_largest_eigvec(m: list[list[float]]) -> list[float]:
    a = [row[:] for row in m]
    v = [[1.0 if i == j else 0.0 for j in range(4)] for i in range(4)]
    for _ in range(50):
        p, q, max_val = 0, 1, 0.0
        for i in range(4):
            for j in range(i + 1, 4):
                if abs(a[i][j]) > max_val:
                    max_val = abs(a[i][j])
                    p, q = i, j
        if max_val < 1e-13:
            break
        diff = a[q][q] - a[p][p]
        if abs(a[p][q]) < 1e-30 * abs(diff):
            t = a[p][q] / diff
        else:
            phi = diff / (2.0 * a[p][q])
            t = 1.0 / (abs(phi) + math.sqrt(phi * phi + 1.0))
            if phi < 0.0:
                t = -t
        c = 1.0 / math.sqrt(1.0 + t * t)
        s = t * c
        tau = s / (1.0 + c)
        h = t * a[p][q]
        a[p][p] -= h
        a[q][q] += h
        a[p][q] = a[q][p] = 0.0
        for r in range(4):
            if r != p and r != q:
                arp, arq = a[r][p], a[r][q]
                a[r][p] = a[p][r] = arp - s * (arq + tau * arp)
                a[r][q] = a[q][r] = arq + s * (arp - tau * arq)
        for r in range(4):
            vrp, vrq = v[r][p], v[r][q]
            v[r][p] = vrp - s * (vrq + tau * vrp)
            v[r][q] = vrq + s * (vrp - tau * vrq)
    best = max(range(4), key=lambda k: a[k][k])
    vec = [v[r][best] for r in range(4)]
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec] if norm > 0 else [1.0, 0.0, 0.0, 0.0]


def kabsch_transform(mobile: list[tuple[float, float, float]], target: list[tuple[float, float, float]]) -> tuple[list[list[float]], tuple[float, float, float]]:
    """Return proper rotation matrix R (3x3) and translation t such that aligned = R @ p + t."""
    n = len(mobile)
    cm = tuple(sum(p[k] for p in mobile) / n for k in range(3))
    ct = tuple(sum(p[k] for p in target) / n for k in range(3))
    s = [[0.0] * 3 for _ in range(3)]
    for pm, pt in zip(mobile, target):
        xm, ym, zm = pm[0] - cm[0], pm[1] - cm[1], pm[2] - cm[2]
        xt, yt, zt = pt[0] - ct[0], pt[1] - ct[1], pt[2] - ct[2]
        s[0][0] += xm * xt; s[0][1] += xm * yt; s[0][2] += xm * zt
        s[1][0] += ym * xt; s[1][1] += ym * yt; s[1][2] += ym * zt
        s[2][0] += zm * xt; s[2][1] += zm * yt; s[2][2] += zm * zt
    sxx, sxy, sxz = s[0]
    syx, syy, syz = s[1]
    szx, szy, szz = s[2]
    n_mat = [
        [sxx + syy + szz, syz - szy, szx - sxz, sxy - syx],
        [syz - szy, sxx - syy - szz, sxy + syx, szx + sxz],
        [szx - sxz, sxy + syx, -sxx + syy - szz, syz + szy],
        [sxy - syx, szx + sxz, syz + szy, -sxx - syy + szz],
    ]
    w, x, y, z = _jacobi_4x4_largest_eigvec(n_mat)
    rot = [
        [1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
        [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
        [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)],
    ]
    rcm = [sum(rot[r][c] * cm[c] for c in range(3)) for r in range(3)]
    tr = (ct[0] - rcm[0], ct[1] - rcm[1], ct[2] - rcm[2])
    return rot, tr


def apply_transform(pts: list[tuple[float, float, float]], rot: list[list[float]], tr: tuple[float, float, float]) -> list[tuple[float, float, float]]:
    return [
        (
            rot[0][0] * p[0] + rot[0][1] * p[1] + rot[0][2] * p[2] + tr[0],
            rot[1][0] * p[0] + rot[1][1] * p[1] + rot[1][2] * p[2] + tr[1],
            rot[2][0] * p[0] + rot[2][1] * p[1] + rot[2][2] * p[2] + tr[2],
        )
        for p in pts
    ]


def rmsd_pts(a: list[tuple[float, float, float]], b: list[tuple[float, float, float]]) -> float:
    return math.sqrt(sum((p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 + (p[2] - q[2]) ** 2 for p, q in zip(a, b)) / len(a))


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
                "atoms": {}, "heavy_coords": [], "bfacs": [],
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
        b["aa1"] = comp_to_aa1(comp)
        chains[b["chain"]].append(b)
    for ch, rlist in chains.items():
        if all(r["label_seq_id"] is not None for r in rlist):
            rlist.sort(key=lambda r: (r["label_seq_id"], r["auth_seq_id"], r["ins_code"]))
        else:
            rlist.sort(key=lambda r: (r["auth_seq_id"], r["ins_code"]))
        for idx, r in enumerate(rlist, start=1):
            r["seq_idx"] = idx
    return dict(chains), struct_conns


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
    c2 = cutoff * cutoff
    clashes = 0
    for i in range(n):
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            for ax, ay, az in residues[i]["heavy_coords"]:
                for bx, by, bz in residues[j]["heavy_coords"]:
                    if (ax - bx) ** 2 + (ay - by) ** 2 + (az - bz) ** 2 < c2:
                        clashes += 1
    return clashes


def find_head_tail_struct_conn_ids(struct_conns: list[dict[str, str]], binder_residues: list[dict[str, Any]]) -> list[str]:
    if len(binder_residues) < 2 or not struct_conns:
        return []
    first, last = binder_residues[0], binder_residues[-1]

    def _m(row: dict[str, str], prefix: str, res: dict[str, Any], atom_want: str) -> bool:
        atom = _cl(row.get(f"{prefix}_label_atom_id")) or _cl(row.get(f"{prefix}_auth_atom_id"))
        if atom != atom_want:
            return False
        ach = _cl(row.get(f"{prefix}_auth_asym_id"))
        aseq = _to_int(row.get(f"{prefix}_auth_seq_id"))
        if ach == res["chain"] and aseq == res["auth_seq_id"]:
            return True
        lch = _cl(row.get(f"{prefix}_label_asym_id"))
        lseq = _to_int(row.get(f"{prefix}_label_seq_id"))
        res_lseq = res["label_seq_id"] if res["label_seq_id"] is not None else res["seq_idx"]
        return lch in (res["label_asym_id"], res["chain"]) and lseq in (res_lseq, res["auth_seq_id"])

    out = []
    for row in struct_conns:
        if _cl(row.get("conn_type_id")).lower() != "covale":
            continue
        if (_m(row, "ptnr1", last, "C") and _m(row, "ptnr2", first, "N")) or (_m(row, "ptnr1", first, "N") and _m(row, "ptnr2", last, "C")):
            out.append(_cl(row.get("id")) or f"covale_{len(out) + 1}")
    return out


def load_target_msa_templates(target_msa_path: Path, target_spec_sha: str, target_seq: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Extract target unpairedMsa, pairedMsa, and templates from af3-msa-template-search@1 data.json."""
    if not target_msa_path.is_file() or sha256_file(target_msa_path) == target_spec_sha:
        return None, {"used": False, "source": None, "target_unpaired_msa_depth": 0, "target_templates": 0, "peptide_msa": "empty"}

    raw_text = target_msa_path.read_text(encoding="utf-8", errors="replace")
    src_sha = sha256_file(target_msa_path)
    if not raw_text.lstrip().startswith("{"):
        # Direct A3M fallback
        norm = raw_text.replace("\r\n", "\n")
        depth = a3m_depth(norm)
        return {"unpairedMsa": norm, "pairedMsa": "", "templates": []}, {
            "used": True, "source_kind": "a3m", "source_file": target_msa_path.name,
            "source_sha256": src_sha, "target_unpaired_msa_depth": depth, "target_templates": 0, "peptide_msa": "empty",
        }
    doc = json.loads(raw_text)
    if doc.get("schema") in ("gx.target_spec/1", "gx.target_spec/2", "gx.evaluation_criteria/1", "gx.evaluation_criteria/2"):
        return None, {"used": False, "source": None, "target_unpaired_msa_depth": 0, "target_templates": 0, "peptide_msa": "empty"}

    for entry in doc.get("sequences") or []:
        if "protein" in entry:
            body = entry["protein"]
            seq = (body.get("sequence") or "").strip().upper()
            if seq == target_seq:
                unpaired = body.get("unpairedMsa") or ""
                paired = body.get("pairedMsa") or ""
                templates = body.get("templates") or []
                return {"unpairedMsa": unpaired, "pairedMsa": paired, "templates": templates}, {
                    "used": True,
                    "source_kind": "af3_data_json",
                    "source_file": target_msa_path.name,
                    "source_sha256": src_sha,
                    "target_unpaired_msa_depth": a3m_depth(unpaired),
                    "target_paired_msa_depth": a3m_depth(paired),
                    "target_templates": len(templates),
                    "peptide_msa": "empty",
                    "peptide_templates": 0,
                }
    raise Refused(
        f"target_msa_data {target_msa_path.name} has no protein chain matching target sequence "
        f"(len={len(target_seq)}, sha256={sha256_text(target_seq)[:12]})"
    )


def build_dehydrated_ccd_block(ccd_mirror: Path, comp: str) -> tuple[str, str]:
    """Create an OXT/HXT-stripped userCCD block GX_<COMP> from the local wwPDB CCD mirror."""
    c = comp.upper()
    new_id = f"GX_{c}"
    src = ccd_mirror / c[0] / c / f"{c}.cif"
    if not src.is_file():
        raise Refused(f"CCD definition for {c} missing from local ccd-mirror at {src}")
    lines = src.read_text(encoding="utf-8", errors="replace").splitlines()
    out: list[str] = []
    drop_atoms = {"OXT", "HXT"}
    in_atom = False
    in_bond = False
    in_desc = False
    atom_ord = 0
    bond_ord = 0
    for line in lines:
        s = line.strip()
        if s == f"data_{c}":
            out.append(f"data_{new_id}")
            continue
        if s.startswith("_chem_comp.id "):
            out.append(f"_chem_comp.id {new_id}")
            continue
        if s.startswith("_chem_comp.mon_nstd_parent_comp_id "):
            out.append(f"_chem_comp.mon_nstd_parent_comp_id {c}")
            continue
        if s.startswith("_chem_comp.three_letter_code "):
            out.append(f"_chem_comp.three_letter_code {new_id}")
            continue
        if s.startswith("_chem_comp_atom."):
            in_atom, in_bond, in_desc = True, False, False
            out.append(line)
            continue
        if s.startswith("_chem_comp_bond."):
            in_atom, in_bond, in_desc = False, True, False
            out.append(line)
            continue
        if s.startswith(("_pdbx_chem_comp_descriptor.", "_pdbx_chem_comp_identifier.", "_pdbx_chem_comp_audit.")):
            in_atom, in_bond, in_desc = False, False, True
            continue
        if s in ("#", "loop_"):
            if in_desc:
                if s == "#":
                    in_desc = False
                continue
            in_atom = in_bond = False
            out.append(line)
            continue
        if in_desc:
            continue
        if in_atom and s.startswith(c + " "):
            parts = s.split()
            if len(parts) >= 2 and parts[1] in drop_atoms:
                continue
            atom_ord += 1
            parts[0] = new_id
            if len(parts) >= 20:
                parts[-2] = new_id
                parts[-1] = str(atom_ord)
            out.append(" ".join(parts))
            continue
        if in_bond and s.startswith(c + " "):
            parts = s.split()
            if len(parts) >= 3 and (parts[1] in drop_atoms or parts[2] in drop_atoms):
                continue
            bond_ord += 1
            parts[0] = new_id
            parts[-1] = str(bond_ord)
            out.append(" ".join(parts))
            continue
        out.append(line)
    while out and out[-1].strip() in ("loop_", "#", ""):
        out.pop()
    return new_id, "\n".join(out) + "\n"


def prepare_highfold4_af3_request(
    *,
    name: str,
    seed: int,
    effective_mode: str,
    target_chains: list[str],
    input_chains: dict[str, list[dict[str, Any]]],
    target_msa_payload: dict[str, Any] | None,
    binder_residues: list[dict[str, Any]],
    cyclic_enforced: bool,
    chemistry: str,
    ccd_mirror: Path,
) -> tuple[dict[str, Any], dict[str, Any], str, dict[str, str]]:
    """Build HighFold4-compatible AF3 request JSON using dehydrated userCCD + multi-CCD bondedAtomPairs."""
    sequences: list[dict[str, Any]] = []
    af3_target_id_map: dict[str, str] = {}
    used_ids: set[str] = set()

    if effective_mode == "complex":
        for idx, tch in enumerate(target_chains):
            af3_id = tch if len(tch) == 1 and tch.isalpha() else chr(ord("A") + idx)
            used_ids.add(af3_id)
            af3_target_id_map[tch] = af3_id
            tseq = "".join(r["aa1"] for r in input_chains[tch])
            prot_body: dict[str, Any] = {"id": af3_id, "sequence": tseq}
            if idx == 0 and target_msa_payload is not None:
                prot_body["unpairedMsa"] = target_msa_payload["unpairedMsa"]
                prot_body["pairedMsa"] = target_msa_payload["pairedMsa"]
                prot_body["templates"] = target_msa_payload["templates"]
            else:
                prot_body["unpairedMsa"] = ""
                prot_body["pairedMsa"] = ""
                prot_body["templates"] = []
            sequences.append({"protein": prot_body})

    af3_binder_id = next(c for c in ("P", "B", "Z", "Y", "X", "A") if c not in used_ids)
    base_ccd_codes = [
        r["comp_id"] if (r["comp_id"] in L_AA3 or r["comp_id"] in D_AA3) else AA1_TO_3.get(r["aa1"], "ALA")
        for r in binder_residues
    ]
    L = len(base_ccd_codes)

    # Stock AF3 does not strip OXT on ligand chains; build OXT-free userCCD entries for all amide-bonded residues.
    head_tail_closed = cyclic_enforced and chemistry != "disulfide"
    dehydrated_blocks: dict[str, tuple[str, str]] = {}
    ccd_codes: list[str] = []
    for idx, comp in enumerate(base_ccd_codes, start=1):
        needs_dehydration = head_tail_closed or (idx < L)
        if needs_dehydration:
            if comp not in dehydrated_blocks:
                dehydrated_blocks[comp] = build_dehydrated_ccd_block(ccd_mirror, comp)
            ccd_codes.append(dehydrated_blocks[comp][0])
        else:
            ccd_codes.append(comp)

    # HighFold4 canonical 1-based bond endpoint specification
    highfold4_bonds: list[list[Any]] = []
    bonded_atom_pairs: list[list[list[Any]]] = []

    # Backbone peptide bonds C(i) - N(i+1) across multi-CCD residues
    for i in range(1, L):
        bonded_atom_pairs.append([[af3_binder_id, i, "C"], [af3_binder_id, i + 1, "N"]])

    if cyclic_enforced:
        if chemistry == "disulfide":
            cys_idxs = [i + 1 for i, c in enumerate(base_ccd_codes) if c in ("CYS", "DCY")]
            if len(cys_idxs) >= 2:
                highfold4_bonds.append([cys_idxs[0], "SG", cys_idxs[-1], "SG"])
                bonded_atom_pairs.append([[af3_binder_id, cys_idxs[0], "SG"], [af3_binder_id, cys_idxs[-1], "SG"]])
        else:
            highfold4_bonds.append([1, "N", L, "C"])
            bonded_atom_pairs.append([[af3_binder_id, L, "C"], [af3_binder_id, 1, "N"]])

    sequences.append({"ligand": {"id": af3_binder_id, "ccdCodes": ccd_codes}})

    req: dict[str, Any] = {
        "name": name,
        "dialect": "alphafold3",
        "version": 1,
        "modelSeeds": [int(seed)],
        "sequences": sequences,
        "bondedAtomPairs": bonded_atom_pairs,
    }
    if dehydrated_blocks:
        req["userCCD"] = "\n".join(blk for _, blk in dehydrated_blocks.values())
    hf4_manifest = {
        "preparer": "highfold4_compatible_af3_dehydrated_userccd_graph",
        "binder_chain_id": af3_binder_id,
        "base_ccd_codes": base_ccd_codes,
        "ccd_codes": ccd_codes,
        "user_ccd_dehydrated_components": sorted(nid for nid, _ in dehydrated_blocks.values()),
        "highfold4_closure_bonds_1based": highfold4_bonds,
        "af3_bonded_atom_pairs_count": len(bonded_atom_pairs),
        "cyclic_enforced": cyclic_enforced,
        "peptide_msa": "empty",
        "peptide_templates": 0,
    }
    return req, hf4_manifest, af3_binder_id, af3_target_id_map


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--evaluation-criteria", required=True, type=Path)
    ap.add_argument("--target-msa-data", required=True, type=Path)
    ap.add_argument("--af3-source", required=True, type=Path)
    ap.add_argument("--af3-python", required=True, type=Path)
    ap.add_argument("--weights", required=True, type=Path)
    ap.add_argument("--ccd-mirror", required=True, type=Path)
    ap.add_argument("--mode", required=True, choices=("auto", "monomer", "complex"))
    ap.add_argument("--cyclic", required=True, choices=("inherit", "true", "false"))
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--diffusion-samples", required=True, type=int)
    ap.add_argument("--recycles", required=True, type=int)
    ap.add_argument("--buckets", required=True)
    ap.add_argument("--hotspot-contact-cutoff", required=True, type=float)
    ap.add_argument("--forbidden-clearance-angstrom", required=True, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)

    runner = args.af3_source / "run_alphafold.py"
    for path, expect, what in ((runner, RUNNER_SHA256, "run_alphafold.py"), (args.weights, WEIGHTS_SHA256, WEIGHTS_NAME)):
        if not path.is_file() or sha256_file(path) != expect:
            raise Refused(f"{what} missing or digest mismatch at {path}")
    if not args.af3_python.is_file():
        raise Refused(f"AF3 interpreter absent at {args.af3_python}")

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise Refused("Target screening decision is not 'permitted'")

    target_spec_sha = sha256_file(args.target_spec)
    input_structure_sha = sha256_file(args.structure)
    ec_doc = json.loads(args.evaluation_criteria.read_text(encoding="utf-8")) if args.evaluation_criteria.is_file() else {}
    if ec_doc.get("schema") in ("gx.evaluation_criteria/1", "gx.evaluation_criteria/2"):
        criteria_dims = ec_doc.get("dimensions") or {}
        eval_criteria_sha = sha256_file(args.evaluation_criteria)
    else:
        criteria_dims = ((spec.get("evaluation_criteria") or {}).get("dimensions") or {})
        eval_criteria_sha = None

    dc = spec.get("design_constraints") or {}
    chemistry = str(dc.get("chemistry") or "head_to_tail_amide")
    cyclic_enforced = (chemistry != "linear") if args.cyclic == "inherit" else (args.cyclic == "true")

    input_chains, _ = parse_structure(args.structure)
    spec_target_chains = [
        e["chain"] for e in (spec.get("entities") or [])
        if e.get("role") in ("target", "receptor") and e.get("chain") in input_chains
    ]
    if args.mode == "monomer" or (args.mode == "auto" and len(input_chains) == 1):
        effective_mode = "monomer"
        binder_chain = args.binder_chain.strip() if args.binder_chain.strip() in input_chains else next(iter(input_chains))
        target_chains: list[str] = []
    else:
        effective_mode = "complex"
        target_chains = spec_target_chains or [max(input_chains, key=lambda c: len(input_chains[c]))]
        non_target = [c for c in input_chains if c not in target_chains]
        if args.binder_chain.strip() and args.binder_chain.strip() in input_chains:
            binder_chain = args.binder_chain.strip()
        elif non_target:
            binder_chain = min(non_target, key=lambda c: len(input_chains[c]))
        else:
            raise Refused(f"Complex mode requires target + binder chains; structure only has {sorted(input_chains)}")

    binder_in = input_chains[binder_chain]
    binder_seq = "".join(r["aa1"] for r in binder_in)
    if len(binder_seq) < 3:
        raise Refused(f"Binder chain {binder_chain} too short ({len(binder_seq)} aa)")

    target_msa_payload = None
    msa_reuse_info: dict[str, Any] = {"used": False, "source": None, "target_unpaired_msa_depth": 0, "target_templates": 0, "peptide_msa": "empty"}
    if effective_mode == "complex":
        t0_seq = "".join(r["aa1"] for r in input_chains[target_chains[0]])
        target_msa_payload, msa_reuse_info = load_target_msa_templates(args.target_msa_data, target_spec_sha, t0_seq)

    entry_name = f"af3_mc_{'cyc' if cyclic_enforced else 'open'}"
    req_doc, hf4_manifest, af3_binder_id, af3_target_id_map = prepare_highfold4_af3_request(
        name=entry_name,
        seed=args.seed,
        effective_mode=effective_mode,
        target_chains=target_chains,
        input_chains=input_chains,
        target_msa_payload=target_msa_payload,
        binder_residues=binder_in,
        cyclic_enforced=cyclic_enforced,
        chemistry=chemistry,
        ccd_mirror=args.ccd_mirror,
    )

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        req_path = work / f"{entry_name}.json"
        req_path.write_text(json.dumps(req_doc, indent=2) + "\n", encoding="utf-8")
        params = work / "params"
        params.mkdir()
        (params / WEIGHTS_NAME).symlink_to(args.weights.resolve())
        result = work / "folds"

        cmd = [
            str(args.af3_python), "-I", "-B", str(runner),
            f"--json_path={req_path}",
            f"--model_dir={params}",
            f"--output_dir={result}",
            "--run_data_pipeline=false",
            "--run_inference=true",
            f"--num_diffusion_samples={args.diffusion_samples}",
            f"--num_recycles={args.recycles}",
            f"--buckets={args.buckets}",
        ]
        env = dict(os.environ, XLA_PYTHON_CLIENT_PREALLOCATE="false", NUMPY_MADVISE_HUGEPAGE="0")
        log_path = out / "upstream-run.log"
        with log_path.open("w", encoding="utf-8") as sink:
            run = subprocess.run(cmd, stdout=sink, stderr=subprocess.STDOUT, env=env, check=False)

        if run.returncode != 0:
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-1500:]
            raise Refused(f"AF3 exited {run.returncode}: {tail}")

        # Prefer top-level <name>_model.cif (top ranked prediction)
        top_cifs = sorted(result.rglob(f"{entry_name}_model.cif"))
        if not top_cifs:
            top_cifs = sorted(result.rglob("*_model.cif"))
        if not top_cifs:
            raise Refused("AF3 produced no *_model.cif")
        top_cif = top_cifs[0]

        terms_file = None
        for cand_terms in result.rglob("TERMS_OF_USE.md"):
            shutil.copyfile(cand_terms, out / "TERMS_OF_USE.md")
            terms_file = "TERMS_OF_USE.md"
            break
        if terms_file is None:
            raise Refused("AF3 wrote no TERMS_OF_USE.md beside prediction")

        summary_path = top_cif.with_name(top_cif.name.replace("_model.cif", "_summary_confidences.json"))
        full_conf_path = top_cif.with_name(top_cif.name.replace("_model.cif", "_confidences.json"))
        summary_conf = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {}
        full_conf = json.loads(full_conf_path.read_text(encoding="utf-8")) if full_conf_path.is_file() else {}

        dest_cif = out / "refolded-complex.cif"
        shutil.copyfile(top_cif, dest_cif)
        raw_structure_sha256 = sha256_file(dest_cif)
        annotated_structure_sha256 = raw_structure_sha256

    ref_chains, ref_conns = parse_structure(dest_cif)
    if af3_binder_id not in ref_chains:
        raise Refused(f"AF3 output missing binder chain {af3_binder_id!r}; present: {sorted(ref_chains)}")
    ref_binder = ref_chains[af3_binder_id]
    if len(ref_binder) != len(binder_in):
        raise Refused(f"AF3 refolded binder length {len(ref_binder)} != input {len(binder_in)}")

    # Post-refold closure & chemical geometry
    first_r, last_r = ref_binder[0], ref_binder[-1]
    c_l, n_f = last_r["atoms"].get("C"), first_r["atoms"].get("N")
    ca_l, o_l, ca_f = last_r["atoms"].get("CA"), last_r["atoms"].get("O"), first_r["atoms"].get("CA")
    bond_dist = math.dist(c_l, n_f) if (c_l is not None and n_f is not None) else None
    oxt_absent = "OXT" not in last_r["atoms"]
    ca_c_n = _angle_deg(ca_l, c_l, n_f)
    c_n_ca = _angle_deg(c_l, n_f, ca_f)
    o_c_n = _angle_deg(o_l, c_l, n_f)
    ca_ca = math.dist(ca_l, ca_f) if (ca_l is not None and ca_f is not None) else None
    in_range = bool(bond_dist is not None and AMIDE_RANGE[0] <= bond_dist <= AMIDE_RANGE[1])
    angles_ok = (
        (ca_c_n is not None and CA_C_N_RANGE[0] <= ca_c_n <= CA_C_N_RANGE[1])
        and (c_n_ca is not None and C_N_CA_RANGE[0] <= c_n_ca <= C_N_CA_RANGE[1])
        and (o_c_n is not None and O_C_N_RANGE[0] <= o_c_n <= O_C_N_RANGE[1])
        and (ca_ca is None or ca_ca >= MIN_CA_CA)
    )
    post_refold_closed = bool(in_range and oxt_absent and angles_ok)
    clashes = count_intra_ring_clashes(ref_binder)
    raw_conn_ids = find_head_tail_struct_conn_ids(ref_conns, ref_binder)

    # Kabsch binder backbone RMSD & complex pose RMSD
    in_b_ca = [r["atoms"]["CA"] for r in binder_in if "CA" in r["atoms"]]
    ref_b_ca = [r["atoms"]["CA"] for r in ref_binder if "CA" in r["atoms"]]
    binder_rmsd = None
    if len(in_b_ca) == len(ref_b_ca) and len(in_b_ca) >= 3:
        rot_b, tr_b = kabsch_transform(ref_b_ca, in_b_ca)
        binder_rmsd = rmsd_pts(apply_transform(ref_b_ca, rot_b, tr_b), in_b_ca)

    pose_rmsd = None
    hotspot_hits = 0
    hotspot_cov = None
    min_forb_dist = None
    hot_refs = spec.get("hotspot_residues") or []
    forb_refs = spec.get("forbidden_residues") or []

    if effective_mode == "complex":
        in_t_ca, ref_t_ca = [], []
        for tch in target_chains:
            af3_tid = af3_target_id_map[tch]
            r_in_l = input_chains[tch]
            r_ref_l = ref_chains.get(af3_tid, [])
            if len(r_in_l) == len(r_ref_l):
                for ri, rr in zip(r_in_l, r_ref_l):
                    if "CA" in ri["atoms"] and "CA" in rr["atoms"]:
                        in_t_ca.append(ri["atoms"]["CA"])
                        ref_t_ca.append(rr["atoms"]["CA"])
        if len(in_t_ca) >= 3 and len(in_b_ca) == len(ref_b_ca) and len(in_b_ca) >= 3:
            rot_t, tr_t = kabsch_transform(ref_t_ca, in_t_ca)
            pose_rmsd = rmsd_pts(apply_transform(ref_b_ca, rot_t, tr_t), in_b_ca)

        binder_pts = [pt for r in ref_binder for pt in r["heavy_coords"]]

        def _ref_res_pts(ref_entry: Any) -> list[tuple[float, float, float]] | None:
            ch = ref_entry.get("chain") if isinstance(ref_entry, dict) else target_chains[0]
            num = (ref_entry.get("number") if ref_entry.get("number") is not None else ref_entry.get("residue_number")) if isinstance(ref_entry, dict) else ref_entry
            if ch not in input_chains or ch not in af3_target_id_map:
                return None
            in_l = input_chains[ch]
            ref_l = ref_chains.get(af3_target_id_map[ch], [])
            if len(in_l) != len(ref_l):
                return None
            idx_m = next((i for i, r in enumerate(in_l) if r["auth_seq_id"] == num), None)
            if idx_m is None:
                return None
            return ref_l[idx_m]["heavy_coords"] or None

        if hot_refs and binder_pts:
            eval_hot = 0
            for hr in hot_refs:
                pts = _ref_res_pts(hr)
                if not pts:
                    continue
                eval_hot += 1
                dmin = min(math.dist(p, q) for p in binder_pts for q in pts)
                if dmin <= args.hotspot_contact_cutoff:
                    hotspot_hits += 1
            if eval_hot > 0:
                hotspot_cov = hotspot_hits / float(eval_hot)

        if forb_refs and binder_pts:
            fdists = []
            for fr in forb_refs:
                pts = _ref_res_pts(fr)
                if not pts:
                    continue
                fdists.append(min(math.dist(p, q) for p in binder_pts for q in pts))
            if fdists:
                min_forb_dist = min(fdists)

    # Confidence metrics from AF3 output
    binder_bfacs = [bf for r in ref_binder for bf in r["bfacs"]]
    binder_mean_plddt = (sum(binder_bfacs) / len(binder_bfacs)) if binder_bfacs else None
    all_bfacs = [bf for ch_l in ref_chains.values() for r in ch_l for bf in r["bfacs"]]
    complex_plddt = (sum(all_bfacs) / len(all_bfacs)) if all_bfacs else None
    iptm = summary_conf.get("iptm")
    ptm = summary_conf.get("ptm")
    ranking_score = summary_conf.get("ranking_score")

    # Compute exact cross-chain mean iPAE from _confidences.json when available
    mean_ipae = None
    if effective_mode == "complex" and isinstance(full_conf.get("pae"), list) and isinstance(full_conf.get("token_chain_ids"), list):
        tok_chains = full_conf["token_chain_ids"]
        pae_mat = full_conf["pae"]
        b_idxs = [i for i, cid in enumerate(tok_chains) if cid == af3_binder_id]
        t_idxs = [i for i, cid in enumerate(tok_chains) if cid != af3_binder_id]
        if b_idxs and t_idxs:
            vals = []
            for bi in b_idxs:
                row = pae_mat[bi]
                for ti in t_idxs:
                    vals.append(float(row[ti]))
            for ti in t_idxs:
                row = pae_mat[ti]
                for bi in b_idxs:
                    vals.append(float(row[bi]))
            if vals:
                mean_ipae = sum(vals) / len(vals)

    # Orthogonal verdicts aligned with gx.evaluation_criteria/2
    geom_dims = criteria_dims.get("geometry") or {}
    site_dims = criteria_dims.get("site_contact") or {}
    pose_dims = criteria_dims.get("pose_preservation") or {}
    forb_thr = float(
        args.forbidden_clearance_angstrom if args.forbidden_clearance_angstrom != -1.0
        else (geom_dims.get("forbidden_clearance_angstrom") or spec.get("forbidden_clearance_angstrom") or 5.0)
    )
    rej_reasons: list[str] = []
    if cyclic_enforced and not post_refold_closed:
        rej_reasons.append(f"Post-refold closing C-N={bond_dist} A (oxt_absent={oxt_absent}, angles_ok={angles_ok})")
    if clashes > 0:
        rej_reasons.append(f"Intra-ring heavy-atom clashes={clashes}")
    if effective_mode == "complex" and forb_refs and min_forb_dist is not None and min_forb_dist < forb_thr:
        rej_reasons.append(f"Post-refold forbidden clearance {min_forb_dist:.3f} A < {forb_thr} A")
    geom_verdict = "PASS" if not rej_reasons else "FAIL"

    site_req = bool(site_dims.get("required")) and effective_mode == "complex"
    if not site_req:
        site_verdict = "N/A"
    else:
        min_hits = int(site_dims.get("min_hotspot_hits", 1))
        min_cov = float(site_dims.get("min_hotspot_coverage", 0.0))
        site_verdict = "PASS" if (hotspot_hits >= min_hits and (hotspot_cov or 0.0) >= min_cov) else "FAIL"

    pose_req = bool(pose_dims.get("required")) and effective_mode == "complex"
    if not pose_req:
        pose_verdict = "N/A"
    else:
        max_prmsd = float(pose_dims.get("max_pose_rmsd_angstrom", 5.0))
        pose_verdict = "PASS" if (pose_rmsd is not None and pose_rmsd <= max_prmsd) else "FAIL"

    overall_verdict = "PROMOTABLE" if (
        geom_verdict == "PASS" and site_verdict in ("PASS", "N/A") and pose_verdict in ("PASS", "N/A")
    ) else "REJECTED"

    cohort_id = f"af3-mc-{started:%Y%m%dT%H%M%SZ}"
    canon_seq = duval_least_rotation(binder_seq) if cyclic_enforced else binder_seq
    canon_key = f"head_tail:{canon_seq}" if cyclic_enforced else f"linear:{canon_seq}"
    eval_id = "eval-" + hashlib.sha256(
        f"{CAPABILITY}|{cohort_id}|{canon_key}|{input_structure_sha}|{raw_structure_sha256}".encode("utf-8")
    ).hexdigest()[:24]

    scores = [
        {"metric": "post_refold_closed", "value": 1 if post_refold_closed else 0, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "binder_backbone_rmsd_angstrom", "value": binder_rmsd, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "binder_mean_plddt", "value": binder_mean_plddt, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "iptm", "value": iptm, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "mean_ipae_angstrom", "value": mean_ipae, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "hotspot_coverage_fraction", "value": hotspot_cov, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "post_refold_min_forbidden_clearance_angstrom", "value": min_forb_dist, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "complex_binder_pose_rmsd_angstrom", "value": pose_rmsd, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "complex_plddt", "value": complex_plddt, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "ptm", "value": ptm, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "hotspot_contacts_count", "value": hotspot_hits, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "intra_ring_clash_count", "value": clashes, "unit": "1", "capability": CAPABILITY, "higher_is_better": False},
    ]

    candidate = {
        "candidate_id": "af3-mc-000",
        "member_id": "af3-mc-000",
        "evaluation_id": eval_id,
        "chemistry": chemistry if cyclic_enforced else "linear",
        "sequence": binder_seq,
        "length": len(binder_seq),
        "canonical_entity_key": canon_key,
        "evaluation_lineage": {
            "evaluation_id": eval_id,
            "stage": "orthogonal_refold",
            "input_structure_sha256": input_structure_sha,
            "target_spec_sha256": target_spec_sha,
            "evaluation_criteria_sha256": eval_criteria_sha,
            "raw_structure_sha256": raw_structure_sha256,
            "annotated_structure_sha256": annotated_structure_sha256,
        },
        "closure": {
            "declared_connections": len(raw_conn_ids),
            "bond_length_angstrom": bond_dist,
            "bond_length_in_range": in_range,
            "accepted_range_angstrom": list(AMIDE_RANGE),
            "oxt_absent_at_c_terminus": oxt_absent,
        },
        "topology_evidence": {
            "cyclic_enforced": cyclic_enforced,
            "highfold4_connectivity": hf4_manifest,
            "raw_model_connectivity": {
                "present": len(raw_conn_ids) > 0,
                "declared_connections": len(raw_conn_ids),
                "connection_ids": raw_conn_ids,
                "raw_structure_sha256": raw_structure_sha256,
                "annotated_structure_sha256": annotated_structure_sha256,
            },
            "gx_added_annotation": {
                "appended": False,
                "counts_as_independent_evidence": False,
                "annotation_marker": None,
            },
            "coordinate_measured_closure": {
                "atom_pair": "C_last-N_first",
                "raw_bond_length_angstrom": bond_dist,
                "in_range": in_range,
                "oxt_absent_at_c_terminus": oxt_absent,
                "ca_c_n_angle_deg": ca_c_n,
                "c_n_ca_angle_deg": c_n_ca,
                "o_c_n_angle_deg": o_c_n,
                "closing_ca_distance_angstrom": ca_ca,
            },
        },
        "verdicts": {
            "geometry_verdict": geom_verdict,
            "site_contact_verdict": site_verdict,
            "pose_preservation_verdict": pose_verdict,
            "overall_verdict": overall_verdict,
            "passed_all": overall_verdict == "PROMOTABLE",
            "rejection_reasons": rej_reasons,
        },
        "raw_measurements": {
            "closure_bond_length_angstrom": bond_dist,
            "binder_backbone_rmsd_angstrom": binder_rmsd,
            "complex_binder_pose_rmsd_angstrom": pose_rmsd,
            "binder_mean_plddt": binder_mean_plddt,
            "complex_plddt": complex_plddt,
            "iptm": iptm,
            "ptm": ptm,
            "ranking_score": ranking_score,
            "mean_ipae_angstrom": mean_ipae,
            "hotspot_contacts_count": hotspot_hits,
            "hotspot_coverage_fraction": hotspot_cov,
            "min_forbidden_clearance_angstrom": min_forb_dist,
            "intra_ring_clash_count": clashes,
        },
        "structure": {
            "artifact_ref": "refolded-complex.cif",
            "format": "mmcif",
            "sha256": raw_structure_sha256,
        },
        "scores": scores,
        "provenance_routes": [{
            "stage": "orthogonal_refold",
            "capability": CAPABILITY,
            "note": f"AF3 + HighFold4-compatible multi-CCD bondedAtomPairs cyclic={cyclic_enforced} mode={effective_mode} seed={args.seed}",
        }],
    }

    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": cohort_id,
        "target_id": str(spec.get("target_id") or args.structure.stem),
        "produced_by": {
            "capability": CAPABILITY,
            "env_id": ENV_ID,
            "model_identity": {
                "runner_sha256": RUNNER_SHA256,
                "weights_sha256": WEIGHTS_SHA256,
                "mode": effective_mode,
                "cyclic_enforced": cyclic_enforced,
                "diffusion_samples": args.diffusion_samples,
                "recycles": args.recycles,
                "buckets": args.buckets,
            },
            "randomness": {"mode": "seeded", "seed": args.seed},
        },
        "msa_reuse": msa_reuse_info,
        "highfold4_connectivity": hf4_manifest,
        "output_terms": terms_file,
        "candidates": [candidate],
        "denominators": {
            "generated": 1,
            "distinct_entities": 1,
            "evaluated": 1,
            "passed": 1 if overall_verdict == "PROMOTABLE" else 0,
            "promotable": 1 if overall_verdict == "PROMOTABLE" else 0,
            "rejected": 1 if overall_verdict == "REJECTED" else 0,
            "insufficient_evidence": 0,
            "interface_passed": 1 if (effective_mode == "complex" and overall_verdict == "PROMOTABLE") else 0,
            "stage_counts": [{"stage": "orthogonal_refold", "entered": 1, "survived": 1 if overall_verdict == "PROMOTABLE" else 0}],
        },
        "limitations": (
            "Independent AlphaFold 3 prediction with HighFold4-compatible multi-CCD bondedAtomPairs "
            "covalent closure (preserving native L- and D-amino acids) and empty peptide MSA. "
            "AlphaFold 3 output terms forbid using predictions to train AF3-like models; TERMS_OF_USE.md "
            "is published beside the prediction."
        ),
    }

    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "interface-metrics.json").write_text(
        json.dumps({
            "schema": "gx.af3_macrocycle_metrics/1",
            "capability": CAPABILITY,
            "mode": effective_mode,
            "cyclic_enforced": cyclic_enforced,
            "msa_reuse": msa_reuse_info,
            "highfold4_connectivity": hf4_manifest,
            "raw_measurements": candidate["raw_measurements"],
            "closure": candidate["closure"],
            "verdicts": candidate["verdicts"],
            "upstream_summary_confidences": summary_conf,
        }, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        "cyclic_enforced": cyclic_enforced,
        "post_refold_closed": post_refold_closed,
        "closure_bond_angstrom": bond_dist,
        "binder_backbone_rmsd_angstrom": binder_rmsd,
        "binder_mean_plddt": binder_mean_plddt,
        "iptm": iptm,
        "mean_ipae_angstrom": mean_ipae,
        "overall_verdict": overall_verdict,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
