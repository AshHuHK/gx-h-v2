#!/usr/bin/env python3
"""Orthogonal topology-preserving Protenix base 20250630 v1.0.0 macrocycle co-folding evaluator (@2).

Fixes all P0/P1 audit findings from @1:
- A:P0-1 & B:P0-06: full chemical_identity verification + hard gate forcing INSUFFICIENT_EVIDENCE on
  D-amino acid / N-methylated / unknown residue proxy substitutions; proper disulfide SG-SG
  (DISULFIDE_RANGE) & lactam bond submission/evaluation; chemistry-aware canonical_entity_key.
- B:P0-07: closes mode='auto' missing-receptor loophole; evaluates evaluation_criteria.confidence_gates;
  fails closed (UNKNOWN -> INSUFFICIENT_EVIDENCE) on unmapped forbidden residues.
- B:P0-08: resolves TargetSpec numbering/scheme/ins_code/expected_residue crosswalk and verifies
  target aa1 identity before Kabsch pose alignment.
- B:P1-10: 100% strict Draft 2020-12 CandidateCohortV4 compliance (zero extra keys on cohort/candidate,
  exact stage/provenance enums, mapping_denominators, evaluation_lineage_v4, topology_evidence_v3).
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
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

os.environ.setdefault("NUMPY_MADVISE_HUGEPAGE", "0")

import numpy as np

CAPABILITY = "protenix-20250630-macrocycle-cofold-eval@2"
ENV_ID = "gx-protenix"
MODEL_NAME = "protenix_base_20250630_v1.0.0"
WEIGHTS_SHA256 = "e850a6b16b3d254ba9a7f67cefd9b59e111fb2036ae036d2703d050aff6ab611"
WEIGHTS_BYTES = 1475945945
CACHES = (
    "components.cif",
    "components.cif.rdkit_mol.pkl",
    "clusters-by-entity-40.txt",
    "obsolete_release_date.csv",
    "obsolete_to_successor.json",
    "release_date_cache.json",
)
AMIDE_RANGE = (1.28, 1.38)
DISULFIDE_RANGE = (1.93, 2.13)
LACTAM_RANGE = (1.26, 1.42)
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
NME_AND_NONCANON = {
    "MLE": "L", "MVA": "V", "SAR": "G", "BMT": "T", "ABA": "A",
    "AIB": "A", "NLE": "L", "NVA": "V", "ORN": "K", "DAB": "K",
    "DAP": "K", "MEA": "F", "MGN": "Q", "MHS": "H", "PTR": "Y",
    "SEP": "S", "TPO": "T", "HYP": "P", "PCA": "E", "MLY": "K",
    "CSO": "C", "CSD": "C", "CME": "C",
}
RECEPTOR_TOLERATED_MOD = {"MSE": "M", "SEC": "C", "PYL": "K"}
WATER_RES = frozenset({"HOH", "DOD", "WAT", "H2O"})
BACKBONE_REQUIRED = frozenset({"N", "CA", "C"})
PRIMARY_ALTLOCS = frozenset({"", ".", "?", "A", "1"})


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


def classify_comp_id(comp_id: str) -> tuple[str, str]:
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


def parse_a3m_query(text: str) -> tuple[str | None, str | None]:
    header = None
    seq_parts: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#") and header is None:
            continue
        if line.startswith(">"):
            if header is not None:
                break
            header = line[1:].strip() or "query"
            continue
        if header is None:
            return None, None
        seq_parts.append("".join(ch for ch in line if ch.isupper()))
    query = "".join(seq_parts)
    if header is None or not query:
        return None, None
    return header, query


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


def find_closure_struct_conn_ids(
    struct_conns: list[dict[str, str]],
    binder_residues: list[dict[str, Any]],
    res1_idx: int,
    atom1: str,
    res2_idx: int,
    atom2: str,
    conn_types: tuple[str, ...],
) -> list[str]:
    if not struct_conns or res1_idx >= len(binder_residues) or res2_idx >= len(binder_residues):
        return []
    r1, r2 = binder_residues[res1_idx], binder_residues[res2_idx]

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
        ct = _cl(row.get("conn_type_id")).lower()
        if ct not in conn_types:
            continue
        if GX_ANNOTATION_MARKER in _cl(row.get("details")):
            continue
        if (_m(row, "ptnr1", r1, atom1) and _m(row, "ptnr2", r2, atom2)) or (_m(row, "ptnr1", r2, atom2) and _m(row, "ptnr2", r1, atom1)):
            out.append(_cl(row.get("id")) or f"{ct}_{len(out) + 1}")
    return out


def append_closure_struct_conn(
    cif_text: str,
    r1: dict[str, Any],
    atom1: str,
    r2: dict[str, Any],
    atom2: str,
    conn_type: str,
    bond_dist: float,
) -> str:
    l_asym_1 = r1["label_asym_id"] or r1["chain"]
    l_asym_2 = r2["label_asym_id"] or r2["chain"]
    l_seq_1 = r1["label_seq_id"] if r1["label_seq_id"] is not None else r1["seq_idx"]
    l_seq_2 = r2["label_seq_id"] if r2["label_seq_id"] is not None else r2["seq_idx"]
    block = "\n".join([
        "#", GX_ANNOTATION_COMMENT, "loop_",
        "_struct_conn.id", "_struct_conn.conn_type_id",
        "_struct_conn.ptnr1_label_asym_id", "_struct_conn.ptnr1_label_comp_id",
        "_struct_conn.ptnr1_label_seq_id", "_struct_conn.ptnr1_label_atom_id",
        "_struct_conn.ptnr1_auth_asym_id", "_struct_conn.ptnr1_auth_comp_id",
        "_struct_conn.ptnr1_auth_seq_id", "_struct_conn.ptnr1_symmetry",
        "_struct_conn.ptnr2_label_asym_id", "_struct_conn.ptnr2_label_comp_id",
        "_struct_conn.ptnr2_label_seq_id", "_struct_conn.ptnr2_label_atom_id",
        "_struct_conn.ptnr2_auth_asym_id", "_struct_conn.ptnr2_auth_comp_id",
        "_struct_conn.ptnr2_auth_seq_id", "_struct_conn.ptnr2_symmetry",
        "_struct_conn.details", "_struct_conn.pdbx_dist_value",
        (
            f"{GX_ANNOTATION_CONN_ID} {conn_type} {l_asym_1} {r1['comp_id']} {l_seq_1} {atom1} "
            f"{r1['chain']} {r1['comp_id']} {r1['auth_seq_id']} 1_555 "
            f"{l_asym_2} {r2['comp_id']} {l_seq_2} {atom2} "
            f"{r2['chain']} {r2['comp_id']} {r2['auth_seq_id']} 1_555 "
            f"{GX_ANNOTATION_MARKER} {bond_dist:.3f}"
        ),
        "#",
    ])
    return cif_text.rstrip() + "\n" + block + "\n"


def extract_target_msa_a3m(target_msa_path: Path, target_spec_sha: str, target_seq: str, work_dir: Path) -> tuple[Path | None, dict[str, Any]]:
    if not target_msa_path.is_file() or sha256_file(target_msa_path) == target_spec_sha:
        return None, {"used": False, "source": None, "depth": 0, "peptide_msa": "empty"}
    raw_text = target_msa_path.read_text(encoding="utf-8", errors="replace")
    source_sha = sha256_file(target_msa_path)
    a3m_text = ""
    source_kind = "a3m"
    if raw_text.lstrip().startswith("{"):
        doc = json.loads(raw_text)
        if str(doc.get("schema") or "").startswith(("gx.target_spec/", "gx.evaluation_criteria/", "gx.candidate_cohort/")):
            return None, {"used": False, "source": None, "depth": 0, "peptide_msa": "empty"}
        source_kind = "af3_data_json"
        for entry in doc.get("sequences") or []:
            if "protein" in entry:
                body = entry["protein"]
                seq = (body.get("sequence") or "").strip().upper()
                unpaired = body.get("unpairedMsa") or ""
                if seq == target_seq and unpaired.strip():
                    a3m_text = unpaired
                    break
        if not a3m_text:
            raise Refused(
                f"target_msa JSON {target_msa_path.name} contains no protein chain matching target sequence "
                f"(len={len(target_seq)}, sha256={sha256_text(target_seq)[:12]})"
            )
    else:
        a3m_text = raw_text

    norm = a3m_text.replace("\x00", "").replace("\r\n", "\n")
    hdr, query = parse_a3m_query(norm)
    if hdr is None or query is None:
        raise Refused(f"target_msa {target_msa_path.name} is malformed or empty A3M")
    if query != target_seq:
        raise Refused(
            f"target_msa query sequence mismatch: a3m len={len(query)} sha={sha256_text(query)[:12]} != "
            f"target len={len(target_seq)} sha={sha256_text(target_seq)[:12]}"
        )
    depth = sum(1 for ln in norm.splitlines() if ln.startswith(">"))
    staged = work_dir / "target_unpaired.a3m"
    staged.write_text(norm, encoding="utf-8")
    return staged, {
        "used": True,
        "source_kind": source_kind,
        "source_file": target_msa_path.name,
        "source_sha256": source_sha,
        "a3m_sha256": sha256_text(norm),
        "target_query_length": len(query),
        "target_msa_depth": depth,
        "peptide_msa": "empty",
    }


def resolve_target_residue(
    ref_entry: Any,
    default_chain: str,
    input_chains: dict[str, list[dict[str, Any]]],
    ref_chains: dict[str, list[dict[str, Any]]],
    ref_target_map: dict[str, str],
    numbering_offsets: dict[tuple[str, str], int],
) -> tuple[np.ndarray | None, str | None]:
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
) -> dict[str, Any]:
    default_lineage = {
        "parent_cohort_artifact_ref": None,
        "parent_cohort_sha256": None,
        "parent_match_type": "standalone",
        "parent_match_evidence": None,
        "member_id": parent_member_id or "protenix-mc-000",
    }
    if not parent_cohort_path.is_file():
        return default_lineage
    p_sha = sha256_file(parent_cohort_path)
    if p_sha == target_spec_sha:
        return default_lineage
    try:
        doc = json.loads(parent_cohort_path.read_text(encoding="utf-8"))
    except ValueError:
        return default_lineage
    if not isinstance(doc, dict) or not str(doc.get("schema") or "").startswith("gx.candidate_cohort/"):
        return default_lineage
    matched_evidence = None
    matched_member_id = parent_member_id or None
    for cand in doc.get("candidates") or []:
        if not isinstance(cand, dict):
            continue
        for m in cand.get("conformer_members") or [cand]:
            if not isinstance(m, dict):
                continue
            mid = m.get("member_id") or (m.get("evaluation_lineage") or {}).get("member_id") or m.get("candidate_id")
            mkey = m.get("canonical_entity_key") or cand.get("canonical_entity_key")
            m_line = m.get("evaluation_lineage") or {}
            m_topo = (m.get("topology_evidence") or {}).get("raw_model_connectivity") or {}
            m_struct = m.get("structure") or {}
            hashes = {
                m.get("raw_structure_sha256"), m.get("annotated_structure_sha256"),
                m.get("conformer_structure_sha256"), m_line.get("raw_structure_sha256"),
                m_line.get("annotated_structure_sha256"), m_topo.get("raw_structure_sha256"),
                m_topo.get("annotated_structure_sha256"), m_struct.get("sha256"),
            }
            if input_structure_sha in hashes and mkey == canonical_key:
                if not parent_member_id or mid == parent_member_id:
                    matched_member_id = str(mid or "protenix-mc-000")
                    matched_evidence = {
                        "matched_sha256": input_structure_sha,
                        "canonical_entity_key": canonical_key,
                        "member_id": matched_member_id,
                        "parent_evaluation_id": m.get("evaluation_id") or m_line.get("evaluation_id"),
                    }
                    break
        if matched_evidence is not None:
            break
    return {
        "parent_cohort_artifact_ref": parent_cohort_path.name,
        "parent_cohort_sha256": p_sha,
        "parent_match_type": "exact_structure_sha256" if matched_evidence else "standalone",
        "parent_match_evidence": matched_evidence,
        "member_id": matched_member_id or parent_member_id or "protenix-mc-000",
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--evaluation-criteria", required=True, type=Path)
    ap.add_argument("--target-msa", required=True, type=Path)
    ap.add_argument("--parent-cohort", required=True, type=Path)
    ap.add_argument("--weights", required=True, type=Path)
    ap.add_argument("--common", required=True, type=Path)
    ap.add_argument("--mode", required=True, choices=("auto", "monomer", "complex"))
    ap.add_argument("--cyclic", required=True, choices=("inherit", "true", "false"))
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--parent-member-id", default="")
    ap.add_argument("--seeds", required=True)
    ap.add_argument("--cycle", required=True, type=int)
    ap.add_argument("--step", required=True, type=int)
    ap.add_argument("--samples", required=True, type=int)
    ap.add_argument("--hotspot-contact-cutoff", required=True, type=float)
    ap.add_argument("--forbidden-clearance-angstrom", required=True, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    t0 = time.monotonic()

    if not args.weights.is_file() or args.weights.stat().st_size != WEIGHTS_BYTES:
        raise Refused(f"{MODEL_NAME} weights absent or wrong size at {args.weights}")
    if sha256_file(args.weights) != WEIGHTS_SHA256:
        raise Refused(f"{MODEL_NAME} weights SHA-256 mismatch")
    missing_caches = [c for c in CACHES if not (args.common / c).is_file()]
    if missing_caches:
        raise Refused(f"Protenix offline caches absent: {missing_caches}")
    cli = Path(sys.executable).parent / "protenix"
    if not cli.is_file():
        raise Refused(f"protenix CLI absent at {cli}")

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise Refused("Target screening decision is not 'permitted'")

    target_spec_sha = sha256_file(args.target_spec)
    input_structure_sha = sha256_file(args.structure)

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
        effective_mode = "complex"
        if len(input_chains) < 2:
            raise Refused(
                f"Complex mode requires target + binder chains (target_spec expects receptor={spec_requires_receptor}); "
                f"structure only has {sorted(input_chains)}"
            )
        target_chains = spec_target_chains or [max(input_chains, key=lambda c: len(input_chains[c]))]
        non_target = [c for c in input_chains if c not in target_chains]
        if args.binder_chain.strip() and args.binder_chain.strip() in input_chains:
            binder_chain = args.binder_chain.strip()
            target_chains = [c for c in target_chains if c != binder_chain]
        elif non_target:
            binder_chain = min(non_target, key=lambda c: len(input_chains[c]))
        else:
            raise Refused(f"Cannot identify binder chain distinct from target chains {target_chains}")
        if not target_chains:
            raise Refused("No target chain left after assigning binder chain")

    binder_in = input_chains[binder_chain]
    binder_len = len(binder_in)
    if binder_len < 3:
        raise Refused(f"Binder chain {binder_chain} too short ({binder_len} aa)")

    # A:P0-1 & B:P0-06: Chemical identity inspection & proxy hard gate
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
                    "chain": tch, "auth_seq_id": r["auth_seq_id"],
                    "comp_id": r["comp_id"], "chem_class": r["chem_class"],
                })

    proxy_substitution_count = len(binder_proxies) + len(receptor_proxies)
    required_endpoints_present = True
    chem_issues: list[str] = []

    # Determine covalent bond endpoints by chemistry
    bond_spec: tuple[int, str, int, str, tuple[float, float], str, str] | None = None
    if cyclic_enforced:
        if chemistry == "disulfide":
            cys_pos = [i for i, aa in enumerate(binder_seq) if aa == "C"]
            if len(cys_pos) < 2:
                required_endpoints_present = False
                chem_issues.append(f"disulfide chemistry requires >=2 Cys on binder, found {len(cys_pos)}")
            else:
                bond_spec = (cys_pos[0], "SG", cys_pos[-1], "SG", DISULFIDE_RANGE, "disulf", "SG_first-SG_last")
        elif chemistry == "lactam":
            acid_pos = [(i, "CG" if aa == "D" else "CD") for i, aa in enumerate(binder_seq) if aa in ("D", "E")]
            base_pos = [i for i, aa in enumerate(binder_seq) if aa == "K"]
            if acid_pos and base_pos:
                a_idx, a_atom = acid_pos[-1]
                b_idx = base_pos[0]
                bond_spec = (b_idx, "NZ", a_idx, a_atom, LACTAM_RANGE, "covale", f"NZ_{b_idx+1}-{a_atom}_{a_idx+1}")
            elif acid_pos:
                a_idx, a_atom = acid_pos[-1]
                bond_spec = (0, "N", a_idx, a_atom, LACTAM_RANGE, "covale", f"N_1-{a_atom}_{a_idx+1}")
            else:
                required_endpoints_present = False
                chem_issues.append("lactam chemistry requires Asp/Glu sidechain endpoint on binder")
        else:
            bond_spec = (binder_len - 1, "C", 0, "N", AMIDE_RANGE, "covale", "C_last-N_first")

    if binder_proxies:
        d_cnt = sum(1 for p in binder_proxies if p["chem_class"] == "d_aa")
        chem_issues.append(
            f"Binder has {len(binder_proxies)} non-canonical/D-AA residue(s) (D-AA={d_cnt}) proxied to L-AA; "
            f"overall_verdict capped at INSUFFICIENT_EVIDENCE"
        )
    if receptor_proxies:
        chem_issues.append(f"Receptor has {len(receptor_proxies)} non-canonical residue(s) proxied")
    if receptor_missing:
        chem_issues.append("TargetSpec/criteria requires receptor complex, but monomer mode ran without receptor")

    chemical_identity_confirmed = (proxy_substitution_count == 0 and required_endpoints_present and not receptor_missing)

    eff_chemistry = chemistry if cyclic_enforced else "linear"
    canon_seq = duval_least_rotation(binder_seq) if eff_chemistry == "head_to_tail_amide" else binder_seq
    canon_key = f"head_tail:{canon_seq}" if eff_chemistry == "head_to_tail_amide" else f"{eff_chemistry}:{binder_seq}"

    lineage_info = inspect_parent_cohort(
        args.parent_cohort, target_spec_sha, input_structure_sha, canon_key, args.parent_member_id.strip(),
    )

    seeds = [s.strip() for s in args.seeds.split(",") if s.strip()]
    first_seed_int = int(seeds[0]) if seeds and seeds[0].isdigit() else 101
    entry_name = f"ptx_mc_{'cyc' if cyclic_enforced else 'open'}"

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        root = work / "protenix-root"
        (root / "checkpoint").mkdir(parents=True)
        (root / "checkpoint" / f"{MODEL_NAME}.pt").symlink_to(args.weights.resolve())
        (root / "common").symlink_to(args.common.resolve())

        sequences_payload: list[dict[str, Any]] = []
        msa_reuse_info: dict[str, Any] = {"used": False, "source": None, "depth": 0, "peptide_msa": "empty"}
        use_msa = False

        if effective_mode == "complex":
            for t_idx, tch in enumerate(target_chains):
                tseq = "".join(r["aa1"] if r["aa1"] in L_AA3.values() else "A" for r in input_chains[tch])
                pc_entry: dict[str, Any] = {"sequence": tseq, "count": 1}
                if t_idx == 0:
                    staged_a3m, msa_reuse_info = extract_target_msa_a3m(args.target_msa, target_spec_sha, tseq, work)
                    if staged_a3m is not None:
                        pc_entry["unpairedMsaPath"] = str(staged_a3m.resolve())
                        use_msa = True
                sequences_payload.append({"proteinChain": pc_entry})

        binder_entity_id = len(sequences_payload) + 1
        binder_entry: dict[str, Any] = {"sequence": binder_seq, "count": 1}
        if use_msa:
            pep_a3m = work / "peptide_empty.a3m"
            pep_a3m.write_text(f">query\n{binder_seq}\n", encoding="utf-8")
            binder_entry["unpairedMsaPath"] = str(pep_a3m.resolve())
        sequences_payload.append({"proteinChain": binder_entry})

        req_obj: dict[str, Any] = {"name": entry_name, "sequences": sequences_payload}
        covalent_bonds: list[dict[str, Any]] = []
        if cyclic_enforced and bond_spec is not None:
            idx1, at1, idx2, at2, _rng, _ctype, _pair = bond_spec
            covalent_bonds.append({
                "entity1": binder_entity_id, "copy1": 1, "position1": idx1 + 1, "atom1": at1,
                "entity2": binder_entity_id, "copy2": 1, "position2": idx2 + 1, "atom2": at2,
            })
            req_obj["covalent_bonds"] = covalent_bonds

        req_path = work / "request.json"
        req_path.write_text(json.dumps([req_obj], indent=2) + "\n", encoding="utf-8")

        pred_dir = work / "predictions"
        cmd = [
            str(cli), "pred",
            "-i", str(req_path),
            "-o", str(pred_dir),
            "-s", ",".join(seeds),
            "-c", str(args.cycle),
            "-p", str(args.step),
            "-e", str(args.samples),
            "-n", MODEL_NAME,
            "--use_msa", "true" if use_msa else "false",
            "--use_rna_msa", "false",
            "--use_template", "false",
        ]
        env = dict(os.environ, PROTENIX_ROOT_DIR=str(root), NUMPY_MADVISE_HUGEPAGE="0")
        log_path = out / "upstream-run.log"
        with log_path.open("w", encoding="utf-8") as sink:
            run = subprocess.run(cmd, stdout=sink, stderr=subprocess.STDOUT, env=env, check=False)

        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        downloads = [ln for ln in log_text.splitlines() if "Downloading" in ln]
        if run.returncode != 0 or downloads:
            raise Refused(f"Protenix exited {run.returncode} (downloads={len(downloads)}); log tail: {log_text[-1000:]}")

        cifs = sorted(pred_dir.rglob(f"{entry_name}_sample_*.cif"))
        if not cifs:
            raise Refused(f"Protenix produced no *_sample_*.cif for {entry_name}")

        top_cif = cifs[0]
        raw_structure_sha256 = sha256_file(top_cif)
        conf_path = top_cif.with_name(top_cif.name.replace("_sample_", "_summary_confidence_sample_").replace(".cif", ".json"))
        if not conf_path.is_file():
            raise Refused(f"Protenix summary confidence JSON absent beside {top_cif.name}")
        conf = json.loads(conf_path.read_text(encoding="utf-8"))

        ref_chains, ref_conns, _ref_gx = parse_structure(top_cif)
        ref_chain_keys = list(ref_chains.keys())
        if effective_mode == "monomer":
            ref_binder_chain = ref_chain_keys[0]
            ref_target_map: dict[str, str] = {}
        else:
            if len(ref_chain_keys) < len(target_chains) + 1:
                raise Refused(f"Refolded complex missing chains: got {ref_chain_keys}")
            ref_target_map = {tch: ref_chain_keys[i] for i, tch in enumerate(target_chains)}
            ref_binder_chain = ref_chain_keys[len(target_chains)]

        ref_binder = ref_chains[ref_binder_chain]
        if len(ref_binder) != binder_len:
            raise Refused(f"Refolded binder length {len(ref_binder)} != input {binder_len}")

        # Chemistry-specific closure geometry check
        if bond_spec is not None:
            idx1, at1, idx2, at2, accepted_range, conn_type, atom_pair = bond_spec
            r1, r2 = ref_binder[idx1], ref_binder[idx2]
            p1, p2 = r1["atoms"].get(at1), r2["atoms"].get(at2)
            bond_dist = math.dist(p1, p2) if (p1 is not None and p2 is not None) else None
            in_range = bool(bond_dist is not None and accepted_range[0] <= bond_dist <= accepted_range[1])
            if eff_chemistry == "head_to_tail_amide":
                oxt_absent = "OXT" not in ref_binder[-1]["atoms"]
                ca_l, o_l, ca_f = ref_binder[-1]["atoms"].get("CA"), ref_binder[-1]["atoms"].get("O"), ref_binder[0]["atoms"].get("CA")
                ca_c_n = _angle_deg(ca_l, p1, p2)
                c_n_ca = _angle_deg(p1, p2, ca_f)
                o_c_n = _angle_deg(o_l, p1, p2)
                ca_ca = math.dist(ca_l, ca_f) if (ca_l is not None and ca_f is not None) else None
                angles_ok = bool(
                    (ca_c_n is not None and CA_C_N_RANGE[0] <= ca_c_n <= CA_C_N_RANGE[1])
                    and (c_n_ca is not None and C_N_CA_RANGE[0] <= c_n_ca <= C_N_CA_RANGE[1])
                    and (o_c_n is not None and O_C_N_RANGE[0] <= o_c_n <= O_C_N_RANGE[1])
                    and (ca_ca is None or ca_ca >= MIN_CA_CA)
                )
                post_refold_closed = bool(in_range and oxt_absent and angles_ok)
            else:
                oxt_absent = True
                ca_c_n = c_n_ca = o_c_n = ca_ca = None
                angles_ok = True
                post_refold_closed = in_range
            raw_conn_ids = find_closure_struct_conn_ids(
                ref_conns, ref_binder, idx1, at1, idx2, at2,
                ("disulf", "covale") if conn_type == "disulf" else ("covale",),
            )
        else:
            accepted_range = list(AMIDE_RANGE)
            atom_pair = "C_last-N_first"
            c_l, n_f = ref_binder[-1]["atoms"].get("C"), ref_binder[0]["atoms"].get("N")
            bond_dist = math.dist(c_l, n_f) if (c_l is not None and n_f is not None) else None
            in_range = bool(bond_dist is not None and AMIDE_RANGE[0] <= bond_dist <= AMIDE_RANGE[1])
            oxt_absent = "OXT" not in ref_binder[-1]["atoms"]
            ca_c_n = c_n_ca = o_c_n = ca_ca = None
            angles_ok = True
            post_refold_closed = False
            raw_conn_ids = []
            conn_type = "covale"

        clashes = count_intra_ring_clashes(ref_binder)
        cif_text = top_cif.read_text(encoding="utf-8", errors="replace")
        gx_appended = False
        if cyclic_enforced and post_refold_closed and not raw_conn_ids and bond_dist is not None and bond_spec is not None:
            idx1, at1, idx2, at2, _rng, conn_type, _pair = bond_spec
            cif_text = append_closure_struct_conn(cif_text, ref_binder[idx1], at1, ref_binder[idx2], at2, conn_type, bond_dist)
            gx_appended = True
        dest_cif = out / "refolded-complex.cif"
        dest_cif.write_text(cif_text, encoding="utf-8")
        annotated_structure_sha256 = sha256_file(dest_cif)

    # Kabsch RMSD with target aa1 verification & crosswalk residue resolution (B:P0-08)
    in_b_ca = np.asarray([r["atoms"]["CA"] for r in binder_in if "CA" in r["atoms"]], dtype=np.float64)
    ref_b_ca = np.asarray([r["atoms"]["CA"] for r in ref_binder if "CA" in r["atoms"]], dtype=np.float64)
    binder_rmsd = None
    if in_b_ca.shape == ref_b_ca.shape and in_b_ca.shape[0] >= 3:
        aligned_b, _rot, _tr = kabsch_align(ref_b_ca, in_b_ca)
        binder_rmsd = rmsd(aligned_b, in_b_ca)

    pose_rmsd = None
    pose_req_cnt = 0
    pose_map_cnt = 0
    pose_unmapped: list[str] = []
    hot_refs = spec.get("hotspot_residues") or []
    forb_refs = spec.get("forbidden_residues") or []
    hot_map_cnt = hot_eval_cnt = hotspot_hits = 0
    hotspot_cov = None
    hot_unmapped: list[str] = []
    forb_map_cnt = forb_eval_cnt = forb_viol_cnt = 0
    min_forb_dist = None
    forb_unmapped: list[str] = []

    geom_dims = criteria_dims.get("geometry") or {}
    site_dims = criteria_dims.get("site_contact") or {}
    pose_dims = criteria_dims.get("pose_preservation") or {}
    forb_thr = float(
        args.forbidden_clearance_angstrom if args.forbidden_clearance_angstrom != -1.0
        else (geom_dims.get("forbidden_clearance_angstrom") or spec.get("forbidden_clearance_angstrom") or 5.0)
    )

    if effective_mode == "complex":
        in_t_ca_list, ref_t_ca_list = [], []
        for tch in target_chains:
            r_in_list = input_chains[tch]
            r_ref_list = ref_chains[ref_target_map[tch]]
            pose_req_cnt += len(r_in_list)
            if len(r_in_list) != len(r_ref_list):
                pose_unmapped.append(f"target chain {tch} length mismatch {len(r_in_list)} != {len(r_ref_list)}")
                continue
            for ri, rr in zip(r_in_list, r_ref_list):
                if ri["aa1"] != rr["aa1"] and ri["chem_class"] == "canonical_l":
                    pose_unmapped.append(f"target {tch}:{ri['auth_seq_id']} aa1 mismatch {ri['aa1']} != {rr['aa1']}")
                    continue
                if "CA" in ri["atoms"] and "CA" in rr["atoms"]:
                    in_t_ca_list.append(ri["atoms"]["CA"])
                    ref_t_ca_list.append(rr["atoms"]["CA"])
                    pose_map_cnt += 1
        if len(in_t_ca_list) >= 3 and in_b_ca.shape == ref_b_ca.shape and in_b_ca.shape[0] >= 3:
            _al_t, rot_t, tr_t = kabsch_align(np.asarray(ref_t_ca_list), np.asarray(in_t_ca_list))
            pose_rmsd = rmsd(ref_b_ca @ rot_t + tr_t, in_b_ca)

        binder_pts = np.asarray([pt for r in ref_binder for pt in r["heavy_coords"]], dtype=np.float64)
        numbering_offsets: dict[tuple[str, str], int] = {}
        for entry in spec.get("numbering") or []:
            if isinstance(entry, dict) and entry.get("chain") and isinstance(entry.get("scheme"), str) and isinstance(entry.get("offset"), int):
                numbering_offsets[(str(entry["chain"]).strip(), entry["scheme"].lower())] = int(entry["offset"])

        for hr in hot_refs:
            pts, err = resolve_target_residue(hr, target_chains[0], input_chains, ref_chains, ref_target_map, numbering_offsets)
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
            pts, err = resolve_target_residue(fr, target_chains[0], input_chains, ref_chains, ref_target_map, numbering_offsets)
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

    # Confidence metrics
    binder_bfacs = [bf for r in ref_binder for bf in r["bfacs"]]
    binder_mean_plddt = float(np.mean(binder_bfacs)) if binder_bfacs else None
    if binder_mean_plddt is not None and binder_mean_plddt <= 1.0:
        binder_mean_plddt *= 100.0
    complex_plddt = conf.get("plddt")
    if isinstance(complex_plddt, (int, float)):
        complex_plddt = float(complex_plddt) * (100.0 if float(complex_plddt) <= 1.0 else 1.0)
    else:
        complex_plddt = None
    iptm = float(conf["iptm"]) if isinstance(conf.get("iptm"), (int, float)) else None
    ptm = float(conf["ptm"]) if isinstance(conf.get("ptm"), (int, float)) else None
    gpde = float(conf["gpde"]) if isinstance(conf.get("gpde"), (int, float)) else None

    # Orthogonal verdicts + confidence gates (B:P0-07)
    rej_reasons: list[str] = []
    insuff_reasons: list[str] = []
    chem_geom_issues: list[str] = []
    if cyclic_enforced and not post_refold_closed:
        msg = f"Post-refold closure failed ({atom_pair}={bond_dist} A, range={accepted_range}, oxt_absent={oxt_absent}, angles_ok={angles_ok})"
        rej_reasons.append(msg)
        chem_geom_issues.append(msg)
    if clashes > 0:
        rej_reasons.append(f"Intra-ring heavy-atom clashes={clashes}")
    if effective_mode == "complex" and forb_refs:
        if forb_unmapped:
            insuff_reasons.append(f"Unmapped forbidden residues ({len(forb_unmapped)}/{len(forb_refs)}): {forb_unmapped[:3]}")
        if min_forb_dist is not None and min_forb_dist < forb_thr:
            rej_reasons.append(f"Post-refold forbidden clearance {min_forb_dist:.3f} A < {forb_thr} A")

    geom_verdict = "FAIL" if rej_reasons else ("UNKNOWN" if forb_unmapped else "PASS")

    site_req = bool(site_dims.get("required")) and effective_mode == "complex"
    if not site_req:
        site_verdict = "N/A"
    elif not hot_refs or hot_eval_cnt == 0:
        site_verdict = "UNKNOWN"
        insuff_reasons.append(f"Site contact required but 0/{len(hot_refs)} hotspots evaluable")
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
        insuff_reasons.append(f"Pose preservation required but alignment failed ({pose_unmapped[:3]})")
    else:
        max_prmsd = float(pose_dims.get("max_pose_rmsd_angstrom", 5.0))
        if pose_rmsd <= max_prmsd:
            pose_verdict = "PASS"
        else:
            pose_verdict = "FAIL"
            rej_reasons.append(f"Complex binder pose L-RMSD {pose_rmsd:.3f} A > {max_prmsd} A")

    conf_applied = False
    conf_failed: list[str] = []
    metric_lookup = {
        "binder_mean_plddt": binder_mean_plddt,
        "complex_plddt": complex_plddt,
        "iptm": iptm,
        "ptm": ptm,
        "gpde": gpde,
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
            conf_applied = True
            thr = float(gate["threshold"])
            op = str(gate.get("operator") or "ge")
            ok = (
                (measured >= thr) if op == "ge"
                else (measured > thr) if op == "gt"
                else (measured <= thr) if op == "le"
                else (measured < thr)
            )
            if not ok:
                conf_failed.append(f"{mname}: {measured:.4f} fails {op} {thr}")
    elif isinstance(conf_gates, dict) and conf_gates:
        for gkey, measured, op in (
            ("min_binder_plddt", binder_mean_plddt, ">="),
            ("min_complex_plddt", complex_plddt, ">="),
            ("min_iptm", iptm, ">="),
            ("min_ptm", ptm, ">="),
            ("max_gpde_angstrom", gpde, "<="),
            ("max_binder_rmsd_angstrom", binder_rmsd, "<="),
        ):
            if gkey not in conf_gates or conf_gates[gkey] is None or measured is None:
                continue
            conf_applied = True
            thr = float(conf_gates[gkey])
            ok = (measured >= thr) if op == ">=" else (measured <= thr)
            if not ok:
                conf_failed.append(f"{gkey}: {measured:.4f} fails {op} {thr}")
    conf_verdict = "N/A" if not conf_applied else ("FAIL" if conf_failed else "PASS")
    rej_reasons.extend(conf_failed)

    if not chemical_identity_confirmed:
        insuff_reasons.extend(chem_issues)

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

    cohort_id = f"ptx-mc-{started:%Y%m%dT%H%M%SZ}"
    member_id = lineage_info["member_id"]
    eval_id = "eval-" + hashlib.sha256(
        f"{CAPABILITY}|{cohort_id}|{canon_key}|{member_id}|{input_structure_sha}|{annotated_structure_sha256}".encode("utf-8")
    ).hexdigest()[:24]

    raw_measurements: dict[str, float | None] = {
        "closure_bond_length_angstrom": bond_dist,
        "binder_backbone_rmsd_angstrom": binder_rmsd,
        "complex_binder_pose_rmsd_angstrom": pose_rmsd,
        "binder_mean_plddt": binder_mean_plddt,
        "complex_plddt": complex_plddt,
        "iptm": iptm,
        "ptm": ptm,
        "gpde": gpde,
        "hotspot_contacts_count": float(hotspot_hits),
        "hotspot_coverage_fraction": hotspot_cov,
        "min_forbidden_clearance_angstrom": min_forb_dist,
        "intra_ring_clash_count": float(clashes),
        "chemical_identity_confirmed_flag": 1.0 if chemical_identity_confirmed else 0.0,
        "proxy_substitution_count": float(proxy_substitution_count),
        "required_endpoints_present_flag": 1.0 if required_endpoints_present else 0.0,
        "receptor_present_flag": 0.0 if receptor_missing else 1.0,
        "same_sequence_entity_collision_flag": 0.0,
    }

    scores = [
        {"metric": "post_refold_closed", "value": 1 if post_refold_closed else 0, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "binder_backbone_rmsd_angstrom", "value": binder_rmsd, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "binder_mean_plddt", "value": binder_mean_plddt, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "iptm", "value": iptm, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "gpde", "value": gpde, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "hotspot_coverage_fraction", "value": hotspot_cov, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "post_refold_min_forbidden_clearance_angstrom", "value": min_forb_dist, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "complex_binder_pose_rmsd_angstrom", "value": pose_rmsd, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "complex_plddt", "value": complex_plddt, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "ptm", "value": ptm, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "hotspot_contacts_count", "value": hotspot_hits, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "intra_ring_clash_count", "value": clashes, "unit": "1", "capability": CAPABILITY, "higher_is_better": False},
    ]

    filters = [
        {
            "filter": "chemical_identity_verified",
            "passed": chemical_identity_confirmed,
            "capability": CAPABILITY,
            "measured": proxy_substitution_count,
            "threshold": 0,
            "reason": "; ".join(chem_issues)[:600] if chem_issues else "All binder/receptor residues verified canonical L-AA",
        },
        {
            "filter": "protenix_covalent_closure",
            "passed": (not cyclic_enforced) or post_refold_closed,
            "capability": CAPABILITY,
            "measured": round(bond_dist, 4) if bond_dist is not None else None,
            "threshold": f"{accepted_range[0]}-{accepted_range[1]} A",
            "reason": "; ".join(chem_geom_issues)[:600] if chem_geom_issues else f"{atom_pair} within accepted window",
        },
    ]

    closure_obj: dict[str, Any] = {
        "declared_connections": len(raw_conn_ids) + (1 if gx_appended else 0),
        "bond_length_in_range": in_range,
        "accepted_range_angstrom": list(accepted_range),
    }
    if bond_dist is not None:
        closure_obj["bond_length_angstrom"] = bond_dist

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
            "details": f"protenix covalent_bonds submitted ({len(covalent_bonds)} bond(s), {atom_pair})",
        },
        "raw_model_connectivity": {
            "present": len(raw_conn_ids) > 0,
            "declared_connections": len(raw_conn_ids),
            "connection_ids": raw_conn_ids,
            "inspected_before_gx_annotation": True,
            "source_artifact": "refolded-complex.cif",
            "origin_stage": "stage2_cofold",
            "origin_raw_model_connectivity": len(raw_conn_ids) > 0,
            "raw_structure_sha256": raw_structure_sha256,
            "annotated_structure_sha256": annotated_structure_sha256,
            "inherited_from_upstream_cohort": False,
            "input_file_had_gx_annotation": in_had_gx,
            "gx_annotated_connection_ids": [GX_ANNOTATION_CONN_ID] if gx_appended else [],
        },
        "gx_added_annotation": {
            "appended": gx_appended,
            "counts_as_independent_evidence": False,
            "reason": (
                "Appended GX_DERIVED_CLOSURE_ANNOTATION for downstream mmCIF compatibility after verifying raw coordinates."
                if gx_appended else "No GX _struct_conn annotation appended."
            ),
            "origin_stage": "stage2_cofold",
            "annotation_marker": GX_ANNOTATION_MARKER if gx_appended else None,
        },
        "coordinate_measured_closure": {
            "atom_pair": atom_pair,
            "raw_bond_length_angstrom": bond_dist,
            "accepted_range_angstrom": list(accepted_range),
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
            "criteria_version": str(ec_doc.get("criteria_version") or "protenix-20250630-default"),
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
                "note": f"Protenix 20250630 cyclic={cyclic_enforced} chem={eff_chemistry} mode={effective_mode} use_msa={use_msa} seeds={args.seeds}"[:600],
            },
            {
                "stage": "interface_evaluation",
                "capability": CAPABILITY,
                "note": f"verdicts: geom={geom_verdict}, site={site_verdict}, pose={pose_verdict}, conf={conf_verdict} -> {overall_verdict}"[:600],
            },
        ],
        "scores": scores,
        "filters": filters,
    }

    # Strict Draft 2020-12 CandidateCohortV4 (zero extra root or candidate properties!)
    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": cohort_id,
        "target_id": str(spec.get("target_id") or args.structure.stem),
        "produced_by": {
            "capability": CAPABILITY,
            "env_id": ENV_ID,
            "model_identity": {
                "model_name": MODEL_NAME,
                "weights_sha256": WEIGHTS_SHA256,
                "training_cutoff": "2025-06-30",
                "mode": effective_mode,
                "cyclic_enforced": cyclic_enforced,
                "covalent_bonds_count": len(covalent_bonds),
                "cycle": args.cycle,
                "step": args.step,
                "samples": args.samples,
                "seeds": args.seeds,
                "target_msa_used": use_msa,
                "target_msa_depth": int(msa_reuse_info.get("target_msa_depth") or 0),
                "orthogonality_status": "cross_architecture_orthogonal",
            },
            "randomness": {"mode": "seeded", "seed": first_seed_int},
        },
        "candidates": [candidate],
        "denominators": {
            "generated": len(seeds) * args.samples,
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
            "Independent Protenix base 20250630 v1.0.0 orthogonal refolding (training cutoff 2025-06-30) with explicit "
            "covalent_bonds closure and optional shared target MSA (empty peptide MSA). Standard proteinChain models "
            "canonical L-AA only; D-AA/non-canonical inputs are hard-gated to INSUFFICIENT_EVIDENCE. "
            "Computational refolding does not establish wet-lab affinity."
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

    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "interface-metrics.json").write_text(
        json.dumps({
            "schema": "gx.protenix_macrocycle_metrics/2",
            "capability": CAPABILITY,
            "mode": effective_mode,
            "cyclic_enforced": cyclic_enforced,
            "covalent_bonds_submitted": covalent_bonds,
            "msa_reuse": msa_reuse_info,
            "chemical_identity": chemical_identity_obj,
            "raw_measurements": raw_measurements,
            "closure": closure_obj,
            "topology_evidence": topology_evidence,
            "verdicts": verdicts,
            "mapping_denominators": mapping_denominators,
            "upstream_confidence": conf,
            "elapsed_seconds": round(time.monotonic() - t0, 2),
        }, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        "capability": CAPABILITY,
        "cyclic_enforced": cyclic_enforced,
        "post_refold_closed": post_refold_closed,
        "closure_bond_angstrom": bond_dist,
        "binder_backbone_rmsd_angstrom": binder_rmsd,
        "complex_binder_pose_rmsd_angstrom": pose_rmsd,
        "binder_mean_plddt": binder_mean_plddt,
        "iptm": iptm,
        "chemical_identity_confirmed": chemical_identity_confirmed,
        "overall_verdict": overall_verdict,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
