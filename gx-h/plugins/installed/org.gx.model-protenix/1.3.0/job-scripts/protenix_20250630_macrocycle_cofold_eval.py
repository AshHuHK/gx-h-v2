#!/usr/bin/env python3
"""Orthogonal topology-preserving Protenix base 20250630 v1.0.0 cyclic macrocycle co-folding and evaluation.

Runs inside ``gx-protenix`` strictly offline using staged protenix_base_20250630_v1.0.0.pt (verified SHA-256)
and science-data/protenix-common caches.

Key features:
1. Enforces cyclic head-to-tail covalent closure via Protenix ``covalent_bonds``
   ``[{entity1, copy1: 1, position1: 1, atom1: 'N', entity2, copy2: 1, position2: L, atom2: 'C'}]``
   (or omits ``covalent_bonds`` when cyclic='false' for open-chain negative control validation).
2. Supports consuming a single Run-level target MSA from ``af3-msa-template-search@1``
   (accepting either ``msa/A.a3m`` directly or ``data.json``) and injects ``unpairedMsaPath``
   STRICTLY on the target protein chain after verifying 100% query sequence match, while
   keeping the cyclic peptide chain strictly at ``unpairedMsa: ""`` (empty MSA).
3. Evaluates post-refold closure geometry (C_last-N_first bond length, OXT absence, amide angles,
   intra-ring steric clashes), Kabsch binder CA & complex pose RMSD, Protenix pLDDT/pTM/ipTM/gPDE,
   hotspot contact coverage, and post-refold forbidden-residue heavy-atom clearance aligned
   with ``gx.evaluation_criteria/2`` and ``macrocycle-boltz2-cofold-eval@4``.
4. Emits ``candidate-cohort.json`` (gx.candidate_cohort/4), ``refolded-complex.cif``,
   ``interface-metrics.json``, and ``upstream-run.log``.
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

CAPABILITY = "protenix-20250630-macrocycle-cofold-eval@1"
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
        b["is_d_aa"] = comp in D_AA3
        chains[b["chain"]].append(b)
    for ch, rlist in chains.items():
        if all(r["label_seq_id"] is not None for r in rlist):
            rlist.sort(key=lambda r: (r["label_seq_id"], r["auth_seq_id"], r["ins_code"]))
        else:
            rlist.sort(key=lambda r: (r["auth_seq_id"], r["ins_code"]))
        for idx, r in enumerate(rlist, start=1):
            r["seq_idx"] = idx
    return dict(chains), struct_conns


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
                continue  # cyclization bond neighbors
            pts_i = np.asarray(residues[i]["heavy_coords"], dtype=np.float64)
            pts_j = np.asarray(residues[j]["heavy_coords"], dtype=np.float64)
            if pts_i.size == 0 or pts_j.size == 0:
                continue
            d2 = np.sum((pts_i[:, None, :] - pts_j[None, :, :]) ** 2, axis=2)
            clashes += int(np.count_nonzero(d2 < cutoff * cutoff))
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


def append_head_tail_struct_conn(cif_text: str, binder_residues: list[dict[str, Any]], bond_dist: float) -> str:
    first, last = binder_residues[0], binder_residues[-1]
    l_asym_l = last["label_asym_id"] or last["chain"]
    l_asym_f = first["label_asym_id"] or first["chain"]
    l_seq_l = last["label_seq_id"] if last["label_seq_id"] is not None else last["seq_idx"]
    l_seq_f = first["label_seq_id"] if first["label_seq_id"] is not None else first["seq_idx"]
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
            f"{GX_ANNOTATION_CONN_ID} covale {l_asym_l} {last['comp_id']} {l_seq_l} C "
            f"{last['chain']} {last['comp_id']} {last['auth_seq_id']} 1_555 "
            f"{l_asym_f} {first['comp_id']} {l_seq_f} N "
            f"{first['chain']} {first['comp_id']} {first['auth_seq_id']} 1_555 "
            f"{GX_ANNOTATION_MARKER} {bond_dist:.3f}"
        ),
        "#",
    ])
    return cif_text.rstrip() + "\n" + block + "\n"


def extract_target_msa_a3m(target_msa_path: Path, target_spec_sha: str, target_seq: str, work_dir: Path) -> tuple[Path | None, dict[str, Any]]:
    """Resolve optional target MSA from either A3M file or AF3 data.json, verifying exact query sequence match."""
    if not target_msa_path.is_file() or sha256_file(target_msa_path) == target_spec_sha:
        return None, {"used": False, "source": None, "depth": 0, "peptide_msa": "empty"}

    raw_text = target_msa_path.read_text(encoding="utf-8", errors="replace")
    source_sha = sha256_file(target_msa_path)
    a3m_text = ""
    source_kind = "a3m"
    if raw_text.lstrip().startswith("{"):
        doc = json.loads(raw_text)
        if doc.get("schema") in ("gx.target_spec/1", "gx.target_spec/2", "gx.evaluation_criteria/1", "gx.evaluation_criteria/2"):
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--evaluation-criteria", required=True, type=Path)
    ap.add_argument("--target-msa", required=True, type=Path)
    ap.add_argument("--weights", required=True, type=Path)
    ap.add_argument("--common", required=True, type=Path)
    ap.add_argument("--mode", required=True, choices=("auto", "monomer", "complex"))
    ap.add_argument("--cyclic", required=True, choices=("inherit", "true", "false"))
    ap.add_argument("--binder-chain", default="")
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

    # Verify checkpoint bytes & caches strictly offline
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
    ec_doc = json.loads(args.evaluation_criteria.read_text(encoding="utf-8")) if args.evaluation_criteria.is_file() else {}
    if ec_doc.get("schema") in ("gx.evaluation_criteria/1", "gx.evaluation_criteria/2"):
        criteria_dims = ec_doc.get("dimensions") or {}
        eval_criteria_sha = sha256_file(args.evaluation_criteria)
    else:
        criteria_dims = ((spec.get("evaluation_criteria") or {}).get("dimensions") or {})
        eval_criteria_sha = None

    dc = spec.get("design_constraints") or {}
    chemistry = str(dc.get("chemistry") or "head_to_tail_amide")
    if args.cyclic == "inherit":
        cyclic_enforced = chemistry != "linear"
    else:
        cyclic_enforced = (args.cyclic == "true")

    input_chains, _in_conns = parse_structure(args.structure)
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
    has_d_aa = any(r.get("is_d_aa") for r in binder_in)
    if len(binder_seq) < 3:
        raise Refused(f"Binder chain {binder_chain} too short ({len(binder_seq)} aa)")

    seeds = [s.strip() for s in args.seeds.split(",") if s.strip()]
    entry_name = f"ptx_mc_{'cyc' if cyclic_enforced else 'open'}"

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        root = work / "protenix-root"
        (root / "checkpoint").mkdir(parents=True)
        (root / "checkpoint" / f"{MODEL_NAME}.pt").symlink_to(args.weights.resolve())
        (root / "common").symlink_to(args.common.resolve())

        sequences_payload: list[dict[str, Any]] = []
        target_seqs: list[str] = []
        msa_reuse_info: dict[str, Any] = {"used": False, "source": None, "depth": 0, "peptide_msa": "empty"}
        use_msa = False

        if effective_mode == "complex":
            for t_idx, tch in enumerate(target_chains):
                tseq = "".join(r["aa1"] for r in input_chains[tch])
                target_seqs.append(tseq)
                pc_entry: dict[str, Any] = {"sequence": tseq, "count": 1}
                if t_idx == 0:
                    staged_a3m, msa_reuse_info = extract_target_msa_a3m(args.target_msa, target_spec_sha, tseq, work)
                    if staged_a3m is not None:
                        pc_entry["unpairedMsaPath"] = str(staged_a3m.resolve())
                        use_msa = True
                sequences_payload.append({"proteinChain": pc_entry})

        # Cyclic peptide chain ALWAYS has empty MSA (single sequence)
        binder_entity_id = len(sequences_payload) + 1
        binder_entry: dict[str, Any] = {"sequence": binder_seq, "count": 1}
        if use_msa:
            # Explicit single-sequence A3M for the peptide chain when target uses MSA
            pep_a3m = work / "peptide_empty.a3m"
            pep_a3m.write_text(f">query\n{binder_seq}\n", encoding="utf-8")
            binder_entry["unpairedMsaPath"] = str(pep_a3m.resolve())
        sequences_payload.append({"proteinChain": binder_entry})

        req_obj: dict[str, Any] = {"name": entry_name, "sequences": sequences_payload}
        covalent_bonds: list[dict[str, Any]] = []
        if cyclic_enforced:
            if chemistry == "disulfide":
                cys_pos = [i + 1 for i, aa in enumerate(binder_seq) if aa == "C"]
                if len(cys_pos) >= 2:
                    covalent_bonds.append({
                        "entity1": binder_entity_id, "copy1": 1, "position1": cys_pos[0], "atom1": "SG",
                        "entity2": binder_entity_id, "copy2": 1, "position2": cys_pos[-1], "atom2": "SG",
                    })
            else:
                covalent_bonds.append({
                    "entity1": binder_entity_id, "copy1": 1, "position1": 1, "atom1": "N",
                    "entity2": binder_entity_id, "copy2": 1, "position2": len(binder_seq), "atom2": "C",
                })
        if covalent_bonds:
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
            raise Refused(
                f"Protenix exited {run.returncode} (downloads={len(downloads)}); log tail: {log_text[-1000:]}"
            )

        cifs = sorted(pred_dir.rglob(f"{entry_name}_sample_*.cif"))
        if not cifs:
            raise Refused(f"Protenix produced no *_sample_*.cif for {entry_name}")

        # Pick rank 0 (top ranked by Protenix)
        top_cif = cifs[0]
        raw_structure_sha256 = sha256_file(top_cif)
        conf_path = top_cif.with_name(top_cif.name.replace("_sample_", "_summary_confidence_sample_").replace(".cif", ".json"))
        conf = json.loads(conf_path.read_text(encoding="utf-8")) if conf_path.is_file() else {}

        ref_chains, ref_conns = parse_structure(top_cif)
        ref_chain_keys = list(ref_chains.keys())
        # Protenix outputs chains in entity order: target chains first, binder chain last
        if effective_mode == "monomer":
            ref_binder_chain = ref_chain_keys[0]
            ref_target_map: dict[str, str] = {}
        else:
            if len(ref_chain_keys) < len(target_chains) + 1:
                raise Refused(f"Refolded complex missing chains: got {ref_chain_keys}")
            ref_target_map = {tch: ref_chain_keys[i] for i, tch in enumerate(target_chains)}
            ref_binder_chain = ref_chain_keys[len(target_chains)]

        ref_binder = ref_chains[ref_binder_chain]
        if len(ref_binder) != len(binder_in):
            raise Refused(f"Refolded binder length {len(ref_binder)} != input {len(binder_in)}")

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

        # Raw model connectivity BEFORE GX annotation
        raw_conn_ids = find_head_tail_struct_conn_ids(ref_conns, ref_binder)
        cif_text = top_cif.read_text(encoding="utf-8", errors="replace")
        gx_appended = False
        if cyclic_enforced and post_refold_closed and not raw_conn_ids and bond_dist is not None:
            cif_text = append_head_tail_struct_conn(cif_text, ref_binder, bond_dist)
            gx_appended = True
        dest_cif = out / "refolded-complex.cif"
        dest_cif.write_text(cif_text, encoding="utf-8")
        annotated_structure_sha256 = sha256_file(dest_cif)

    # Kabsch RMSD (binder backbone + complex pose)
    in_b_ca = np.asarray([r["atoms"]["CA"] for r in binder_in if "CA" in r["atoms"]], dtype=np.float64)
    ref_b_ca = np.asarray([r["atoms"]["CA"] for r in ref_binder if "CA" in r["atoms"]], dtype=np.float64)
    binder_rmsd = None
    if in_b_ca.shape == ref_b_ca.shape and in_b_ca.shape[0] >= 3:
        aligned_b, _rot, _tr = kabsch_align(ref_b_ca, in_b_ca)
        binder_rmsd = rmsd(aligned_b, in_b_ca)

    pose_rmsd = None
    hotspot_hits = 0
    hotspot_cov = None
    min_forb_dist = None
    hot_refs = spec.get("hotspot_residues") or []
    forb_refs = spec.get("forbidden_residues") or []

    if effective_mode == "complex":
        in_t_ca_list = []
        ref_t_ca_list = []
        for tch in target_chains:
            r_in_list = input_chains[tch]
            r_ref_list = ref_chains[ref_target_map[tch]]
            if len(r_in_list) == len(r_ref_list):
                for ri, rr in zip(r_in_list, r_ref_list):
                    if "CA" in ri["atoms"] and "CA" in rr["atoms"]:
                        in_t_ca_list.append(ri["atoms"]["CA"])
                        ref_t_ca_list.append(rr["atoms"]["CA"])
        if len(in_t_ca_list) >= 3 and in_b_ca.shape == ref_b_ca.shape and in_b_ca.shape[0] >= 3:
            _al_t, rot_t, tr_t = kabsch_align(np.asarray(ref_t_ca_list), np.asarray(in_t_ca_list))
            pose_rmsd = rmsd(ref_b_ca @ rot_t + tr_t, in_b_ca)

        binder_pts = np.asarray([pt for r in ref_binder for pt in r["heavy_coords"]], dtype=np.float64)

        def _ref_res_pts(ref_entry: Any) -> np.ndarray | None:
            ch = ref_entry.get("chain") if isinstance(ref_entry, dict) else target_chains[0]
            num = (ref_entry.get("number") if ref_entry.get("number") is not None else ref_entry.get("residue_number")) if isinstance(ref_entry, dict) else ref_entry
            if ch not in input_chains or ch not in ref_target_map:
                return None
            in_list = input_chains[ch]
            ref_list = ref_chains[ref_target_map[ch]]
            if len(in_list) != len(ref_list):
                return None
            idx_m = next((i for i, r in enumerate(in_list) if r["auth_seq_id"] == num), None)
            if idx_m is None:
                return None
            pts = ref_list[idx_m]["heavy_coords"]
            return np.asarray(pts, dtype=np.float64) if pts else None

        if hot_refs and binder_pts.size > 0:
            eval_hot = 0
            for hr in hot_refs:
                pts = _ref_res_pts(hr)
                if pts is None:
                    continue
                eval_hot += 1
                dmin = float(np.sqrt(np.min(np.sum((binder_pts[:, None, :] - pts[None, :, :]) ** 2, axis=2))))
                if dmin <= args.hotspot_contact_cutoff:
                    hotspot_hits += 1
            if eval_hot > 0:
                hotspot_cov = hotspot_hits / float(eval_hot)

        if forb_refs and binder_pts.size > 0:
            fdists = []
            for fr in forb_refs:
                pts = _ref_res_pts(fr)
                if pts is None:
                    continue
                fdists.append(float(np.sqrt(np.min(np.sum((binder_pts[:, None, :] - pts[None, :, :]) ** 2, axis=2)))))
            if fdists:
                min_forb_dist = min(fdists)

    # Confidence metrics from Protenix JSON + binder B-factors (pLDDT on 0-100 scale)
    binder_bfacs = [bf for r in ref_binder for bf in r["bfacs"]]
    binder_mean_plddt = float(np.mean(binder_bfacs)) if binder_bfacs else None
    if binder_mean_plddt is not None and binder_mean_plddt <= 1.0:
        binder_mean_plddt *= 100.0
    complex_plddt = conf.get("plddt")
    if isinstance(complex_plddt, (int, float)) and complex_plddt <= 1.0:
        complex_plddt = float(complex_plddt) * 100.0
    iptm = conf.get("iptm")
    ptm = conf.get("ptm")
    gpde = conf.get("gpde")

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

    cohort_id = f"ptx-mc-{started:%Y%m%dT%H%M%SZ}"
    canon_seq = duval_least_rotation(binder_seq) if cyclic_enforced else binder_seq
    canon_key = f"head_tail:{canon_seq}" if cyclic_enforced else f"linear:{canon_seq}"
    eval_id = "eval-" + hashlib.sha256(
        f"{CAPABILITY}|{cohort_id}|{canon_key}|{input_structure_sha}|{annotated_structure_sha256}".encode("utf-8")
    ).hexdigest()[:24]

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

    candidate = {
        "candidate_id": "protenix-mc-000",
        "member_id": "protenix-mc-000",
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
            "declared_connections": len(raw_conn_ids) + (1 if gx_appended else 0),
            "bond_length_angstrom": bond_dist,
            "bond_length_in_range": in_range,
            "accepted_range_angstrom": list(AMIDE_RANGE),
            "oxt_absent_at_c_terminus": oxt_absent,
        },
        "topology_evidence": {
            "cyclic_enforced": cyclic_enforced,
            "covalent_bonds_submitted": covalent_bonds,
            "raw_model_connectivity": {
                "present": len(raw_conn_ids) > 0,
                "declared_connections": len(raw_conn_ids),
                "connection_ids": raw_conn_ids,
                "raw_structure_sha256": raw_structure_sha256,
                "annotated_structure_sha256": annotated_structure_sha256,
            },
            "gx_added_annotation": {
                "appended": gx_appended,
                "counts_as_independent_evidence": False,
                "annotation_marker": GX_ANNOTATION_MARKER if gx_appended else None,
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
            "gpde": gpde,
            "hotspot_contacts_count": hotspot_hits,
            "hotspot_coverage_fraction": hotspot_cov,
            "min_forbidden_clearance_angstrom": min_forb_dist,
            "intra_ring_clash_count": clashes,
        },
        "structure": {
            "artifact_ref": "refolded-complex.cif",
            "format": "mmcif",
            "sha256": annotated_structure_sha256,
        },
        "scores": scores,
        "provenance_routes": [{
            "stage": "orthogonal_refold",
            "capability": CAPABILITY,
            "note": f"Protenix 20250630 cyclic={cyclic_enforced} mode={effective_mode} use_msa={use_msa} seeds={args.seeds}",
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
                "model_name": MODEL_NAME,
                "weights_sha256": WEIGHTS_SHA256,
                "training_cutoff": "2025-06-30",
                "mode": effective_mode,
                "cyclic_enforced": cyclic_enforced,
                "covalent_bonds_count": len(covalent_bonds),
                "cycle": args.cycle,
                "step": args.step,
                "samples": args.samples,
                "d_amino_acid_proxy_note": "D-amino acids mapped to L-1-letter proxies" if has_d_aa else None,
            },
            "randomness": {"mode": "seeded", "seeds": seeds},
        },
        "msa_reuse": msa_reuse_info,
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
            "Independent Protenix base 20250630 v1.0.0 prediction (training cutoff 2025-06-30) using covalent_bonds closure (when cyclic=true) and "
            "shared target MSA with empty peptide MSA. Computational refolding does not establish wet-lab binding."
            + (" Note: input D-amino acids mapped to L-1-letter proxies." if has_d_aa else "")
        ),
    }

    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "interface-metrics.json").write_text(
        json.dumps({
            "schema": "gx.protenix_macrocycle_metrics/1",
            "capability": CAPABILITY,
            "mode": effective_mode,
            "cyclic_enforced": cyclic_enforced,
            "msa_reuse": msa_reuse_info,
            "raw_measurements": candidate["raw_measurements"],
            "closure": candidate["closure"],
            "verdicts": candidate["verdicts"],
            "upstream_confidence": conf,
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
        "overall_verdict": overall_verdict,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
