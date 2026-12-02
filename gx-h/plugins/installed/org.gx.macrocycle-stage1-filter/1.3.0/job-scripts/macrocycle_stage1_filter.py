#!/usr/bin/env python3
"""Deterministic Stage-1 macrocycle topology, chemical identity, geometry, steric & SPPS QC (macrocycle-stage1-filter@5).

Serves as executable Eval Card #1 (eval-macrocycle-topology-chem@1).
Fixes all audit findings from @4:
- B:P1-09: parses PDB LINK/SSBOND records natively AND always converts PDB input into valid mmCIF
  for passing-candidate.cif (never mislabels raw PDB bytes as .cif).
- A:P2-1: per-chemistry closure bond length tolerances (head_to_tail_amide [1.28,1.38],
  disulfide [1.93,2.13], lactam [1.26,1.42], thioether [1.72,1.92]) when bond_min/max == -1.0.
- A:P0-1: full stereochemistry & non-canonical residue audit (flags D-AA / N-Me / unknown monomers
  and records canonical L-AA compatibility for AF2 routing).
- B:P0-08: resolves TargetSpec numbering/scheme/ins_code/expected_residue crosswalk for forbidden
  residues and fails closed (UNKNOWN -> INSUFFICIENT_EVIDENCE) on unmapped forbidden sites.
- Emits strict Draft 2020-12 gx.candidate_cohort/4 + passing-candidate.cif + stage1-qc.json.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import gzip
import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

CAPABILITY = "macrocycle-stage1-filter@5"
EVAL_CARD_ID = "eval-macrocycle-topology-chem@1"
ENV_ID = "control-plane-python"

GX_ANNOTATION_MARKER = "GX_DERIVED_CLOSURE_ANNOTATION"
GX_ANNOTATION_COMMENT = "# GX_ADDED_STRUCT_CONN_ANNOTATION"

CHEMISTRY_RANGES: dict[str, tuple[float, float]] = {
    "head_to_tail_amide": (1.28, 1.38),
    "disulfide": (1.93, 2.13),
    "lactam": (1.26, 1.42),
    "thioether": (1.72, 1.92),
    "stapled": (1.30, 1.65),
}
CA_C_N_RANGE = (85.0, 155.0)
C_N_CA_RANGE = (85.0, 180.0)
O_C_N_RANGE = (85.0, 160.0)
MIN_CA_CA = 2.2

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
NME_NONCANON = {
    "MLE": "L", "MVA": "V", "SAR": "G", "BMT": "T", "ABA": "A",
    "AIB": "A", "NLE": "L", "NVA": "V", "ORN": "K", "DAB": "K",
    "DAP": "K", "MEA": "F", "MGN": "Q", "MHS": "H", "PTR": "Y",
    "SEP": "S", "TPO": "T", "HYP": "P", "PCA": "E", "MLY": "K",
    "CSO": "C", "CSD": "C", "CME": "C",
}
RECEPTOR_MOD = {"MSE": "M", "SEC": "C", "PYL": "K"}
WATER_RES = frozenset({"HOH", "DOD", "WAT", "H2O"})
BACKBONE_REQUIRED = frozenset({"N", "CA", "C"})
PRIMARY_ALTLOCS = frozenset({"", ".", "?", "A", "1"})
BETA_BRANCHED = frozenset({"V", "I", "T"})


class Refused(Exception):
    pass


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


def _bool_str(val: str) -> bool:
    low = str(val).strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise Refused(f"Expected boolean string, got {val!r}")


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


def classify_comp(comp_id: str) -> tuple[str, str]:
    c = comp_id.upper()
    if c in L_AA3:
        return L_AA3[c], "canonical_l"
    if c in D_AA3:
        return D_AA3[c], "d_aa"
    if c in NME_NONCANON:
        return NME_NONCANON[c], "noncanonical_mod"
    if c in RECEPTOR_MOD:
        return RECEPTOR_MOD[c], "receptor_mod"
    return "X", "unknown"


def _cl(v: str | None, d: str = "") -> str:
    return d if v is None or v in (".", "?") else v


def _to_int(v: str | None) -> int | None:
    if v is None or v in ("", ".", "?"):
        return None
    try:
        return int(v)
    except ValueError:
        return None


def _to_float(v: str | None, d: float = 0.0) -> float:
    if v is None or v in ("", ".", "?"):
        return d
    try:
        return float(v)
    except ValueError:
        return d


def is_hydrogen(el: str, atom_name: str) -> bool:
    e = el.strip().upper()
    if e in ("H", "D"):
        return True
    if e:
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


def parse_mmcif_categories(text: str, wanted: set[str]) -> dict[str, list[dict[str, str]]]:
    tokens = tokenize_mmcif(text)
    tables: dict[str, list[dict[str, str]]] = {cat: [] for cat in wanted}
    singles: dict[str, dict[str, str]] = {cat: {} for cat in wanted}
    n, i = len(tokens), 0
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


def parse_pdb_connectivity(text: str) -> list[dict[str, str]]:
    """Parse PDB LINK and SSBOND records into mmCIF _struct_conn-compatible dicts (B:P1-09 fix)."""
    conns: list[dict[str, str]] = []
    for idx, line in enumerate(text.splitlines(), start=1):
        rec = line[:6].strip()
        if rec == "SSBOND" and len(line) >= 35:
            ch1 = line[15:16].strip() or "A"
            seq1 = line[17:21].strip()
            ins1 = line[21:22].strip()
            ch2 = line[29:30].strip() or "A"
            seq2 = line[31:35].strip()
            ins2 = line[35:36].strip() if len(line) >= 36 else ""
            conns.append({
                "id": f"ssbond_{idx}",
                "conn_type_id": "disulf",
                "ptnr1_auth_asym_id": ch1, "ptnr1_auth_seq_id": seq1, "ptnr1_pdbx_PDB_ins_code": ins1, "ptnr1_auth_atom_id": "SG",
                "ptnr2_auth_asym_id": ch2, "ptnr2_auth_seq_id": seq2, "ptnr2_pdbx_PDB_ins_code": ins2, "ptnr2_auth_atom_id": "SG",
                "details": "pdb_ssbond",
            })
        elif rec == "LINK" and len(line) >= 56:
            at1 = line[12:16].strip()
            ch1 = line[21:22].strip() or "A"
            seq1 = line[22:26].strip()
            ins1 = line[26:27].strip()
            at2 = line[42:46].strip()
            ch2 = line[51:52].strip() or "A"
            seq2 = line[52:56].strip()
            ins2 = line[56:57].strip() if len(line) >= 57 else ""
            conns.append({
                "id": f"link_{idx}",
                "conn_type_id": "covale",
                "ptnr1_auth_asym_id": ch1, "ptnr1_auth_seq_id": seq1, "ptnr1_pdbx_PDB_ins_code": ins1, "ptnr1_auth_atom_id": at1,
                "ptnr2_auth_asym_id": ch2, "ptnr2_auth_seq_id": seq2, "ptnr2_pdbx_PDB_ins_code": ins2, "ptnr2_auth_atom_id": at2,
                "details": "pdb_link",
            })
    return conns


def parse_structure(path: Path) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, str]], bool, bool, str]:
    with open_text(path) as fh:
        text = fh.read()
    is_cif = path.name.lower().endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")) or "_atom_site." in text
    has_gx_marker = (GX_ANNOTATION_MARKER in text) or (GX_ANNOTATION_COMMENT in text)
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
            if _cl(row.get("label_alt_id"), "") not in PRIMARY_ALTLOCS:
                continue
            try:
                x, y, z = float(row["Cartn_x"]), float(row["Cartn_y"]), float(row["Cartn_z"])
            except (KeyError, ValueError):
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
        struct_conns = parse_pdb_connectivity(text)
        for idx, line in enumerate(text.splitlines()):
            rec = line[:6].strip()
            if rec == "ENDMDL":
                break
            if rec not in ("ATOM", "HETATM") or len(line) < 54:
                continue
            if line[16:17].strip() not in PRIMARY_ALTLOCS:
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
                "atoms": {}, "elements": {}, "atom_list": [], "heavy_coords": [], "bfacs": [],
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
            b["atom_list"].append((a["atom_name"], a["element"], a["xyz"], a["bfac"], a["group_PDB"]))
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
        aa1, cls = classify_comp(comp)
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
    return dict(chains), struct_conns, has_gx_marker, is_cif, text


def convert_chains_to_mmcif(chains: dict[str, list[dict[str, Any]]], struct_conns: list[dict[str, str]], entry_id: str) -> str:
    """True PDB -> mmCIF conversion preserving coordinates, B-factors, ins_codes, and native LINK/SSBOND."""
    rows = [
        f"data_{entry_id}", "#", "loop_",
        "_atom_site.group_PDB", "_atom_site.id", "_atom_site.type_symbol",
        "_atom_site.label_atom_id", "_atom_site.label_alt_id", "_atom_site.label_comp_id",
        "_atom_site.label_asym_id", "_atom_site.label_entity_id", "_atom_site.label_seq_id",
        "_atom_site.pdbx_PDB_ins_code", "_atom_site.Cartn_x", "_atom_site.Cartn_y",
        "_atom_site.Cartn_z", "_atom_site.occupancy", "_atom_site.B_iso_or_equiv",
        "_atom_site.auth_seq_id", "_atom_site.auth_comp_id", "_atom_site.auth_asym_id",
        "_atom_site.auth_atom_id", "_atom_site.pdbx_PDB_model_num",
    ]
    serial = 1
    for ent_idx, (ch, rlist) in enumerate(chains.items(), start=1):
        for r in rlist:
            ins = r["ins_code"] if r["ins_code"] else "?"
            for aname, el, (x, y, z), bfac, grp in r["atom_list"]:
                rows.append(
                    f"{grp} {serial} {el} {aname} . {r['comp_id']} {ch} {ent_idx} {r['seq_idx']} {ins} "
                    f"{x:.3f} {y:.3f} {z:.3f} 1.00 {bfac:.2f} {r['auth_seq_id']} {r['comp_id']} {ch} {aname} 1"
                )
                serial += 1
    rows.append("#")
    if struct_conns:
        rows.extend([
            "loop_",
            "_struct_conn.id", "_struct_conn.conn_type_id",
            "_struct_conn.ptnr1_auth_asym_id", "_struct_conn.ptnr1_auth_seq_id", "_struct_conn.ptnr1_auth_atom_id",
            "_struct_conn.ptnr2_auth_asym_id", "_struct_conn.ptnr2_auth_seq_id", "_struct_conn.ptnr2_auth_atom_id",
            "_struct_conn.details",
        ])
        for c in struct_conns:
            rows.append(
                f"{c.get('id','c1')} {c.get('conn_type_id','covale')} "
                f"{c.get('ptnr1_auth_asym_id','A')} {c.get('ptnr1_auth_seq_id','1')} {c.get('ptnr1_auth_atom_id','C')} "
                f"{c.get('ptnr2_auth_asym_id','A')} {c.get('ptnr2_auth_seq_id','1')} {c.get('ptnr2_auth_atom_id','N')} "
                f"{c.get('details','pdb_conn')}"
            )
        rows.append("#")
    return "\n".join(rows) + "\n"


def _dist(p1: tuple[float, float, float], p2: tuple[float, float, float]) -> float:
    return math.sqrt((p1[0] - p2[0]) ** 2 + (p1[1] - p2[1]) ** 2 + (p1[2] - p2[2]) ** 2)


def _angle_deg(a, b, c) -> float | None:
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


def count_clashes(residues: list[dict[str, Any]], cutoff: float) -> int:
    n = len(residues)
    c2 = cutoff * cutoff
    clashes = 0
    for i in range(n):
        pts_i = residues[i]["heavy_coords"]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            pts_j = residues[j]["heavy_coords"]
            for x1, y1, z1 in pts_i:
                for x2, y2, z2 in pts_j:
                    if (x1 - x2) ** 2 + (y1 - y2) ** 2 + (z1 - z2) ** 2 < c2:
                        clashes += 1
    return clashes


def find_native_vs_gx_conns(
    struct_conns: list[dict[str, str]],
    binder_residues: list[dict[str, Any]],
    idx1: int,
    atom1: str,
    idx2: int,
    atom2: str,
    conn_types: tuple[str, ...],
) -> tuple[list[str], list[str]]:
    if not struct_conns or idx1 >= len(binder_residues) or idx2 >= len(binder_residues):
        return [], []
    r1, r2 = binder_residues[idx1], binder_residues[idx2]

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

    native_ids: list[str] = []
    gx_ids: list[str] = []
    for row in struct_conns:
        ct = _cl(row.get("conn_type_id")).lower()
        if ct not in conn_types:
            continue
        if not ((_m(row, "ptnr1", r1, atom1) and _m(row, "ptnr2", r2, atom2)) or (_m(row, "ptnr1", r2, atom2) and _m(row, "ptnr2", r1, atom1))):
            continue
        cid = _cl(row.get("id")) or f"{ct}_{len(native_ids) + len(gx_ids) + 1}"
        details = _cl(row.get("details"))
        if GX_ANNOTATION_MARKER in details or cid.startswith("covale_gx"):
            gx_ids.append(cid)
        else:
            native_ids.append(cid)
    return native_ids, gx_ids


def resolve_forbidden_residue(
    ref_entry: Any,
    default_chain: str,
    chains: dict[str, list[dict[str, Any]]],
    offsets: dict[tuple[str, str], int],
) -> tuple[list[tuple[float, float, float]] | None, str | None]:
    if isinstance(ref_entry, dict):
        ch = str(ref_entry.get("chain") or default_chain).strip()
        num = ref_entry.get("number") if ref_entry.get("number") is not None else ref_entry.get("residue_number")
        scheme = str(ref_entry.get("scheme") or "auth").strip().lower()
        ins = str(ref_entry.get("ins_code") or "").strip()
        exp_res = str(ref_entry.get("expected_residue") or ref_entry.get("residue_name") or "").strip().upper()
    else:
        ch, num, scheme, ins, exp_res = default_chain, ref_entry, "auth", "", ""
    try:
        num = int(num)
    except (TypeError, ValueError):
        return None, f"non-integer forbidden residue {ref_entry!r}"
    if ch not in chains:
        return None, f"chain {ch!r} absent from structure"
    rlist = chains[ch]
    if scheme in ("label", "label_seq_id", "seq_idx"):
        matched = next((r for r in rlist if (r.get("label_seq_id") or r["seq_idx"]) == num and (not ins or r["ins_code"] == ins)), None)
    elif scheme in ("uniprot", "canonical") and (ch, "uniprot") in offsets:
        matched = next((r for r in rlist if r["auth_seq_id"] == (num - offsets[(ch, "uniprot")]) and (not ins or r["ins_code"] == ins)), None)
    else:
        matched = next((r for r in rlist if r["auth_seq_id"] == num and r["ins_code"] == ins), None)
        if matched is None and not ins:
            matched = next((r for r in rlist if r["auth_seq_id"] == num), None)
    if matched is None:
        return None, f"{ch}:{num}{ins} ({scheme}) not found"
    if exp_res:
        exp_aa1 = L_AA3.get(exp_res, exp_res[:1])
        if matched["aa1"] != exp_aa1 and matched["comp_id"] != exp_res:
            return None, f"{ch}:{num}{ins} expected {exp_res} found {matched['comp_id']}({matched['aa1']})"
    return matched["heavy_coords"], None


def inspect_parent_cohort(
    parent_path: Path,
    target_spec_sha: str,
    input_sha: str,
    canon_key: str,
    parent_member_id: str,
) -> dict[str, Any]:
    default = {
        "parent_cohort_artifact_ref": None,
        "parent_cohort_sha256": None,
        "parent_match_type": "standalone",
        "parent_match_evidence": None,
        "member_id": parent_member_id or "stage1-000",
        "inherited_origin_raw_conn": None,
        "inherited_origin_stage": None,
        "inherited_raw_sha": None,
    }
    if not parent_path.is_file() or sha256_file(parent_path) == target_spec_sha:
        return default
    try:
        doc = json.loads(parent_path.read_text(encoding="utf-8"))
    except ValueError:
        return default
    if not isinstance(doc, dict) or not str(doc.get("schema") or "").startswith("gx.candidate_cohort/"):
        return default
    p_sha = sha256_file(parent_path)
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
            if input_sha in hashes and mkey == canon_key and (not parent_member_id or mid == parent_member_id):
                return {
                    "parent_cohort_artifact_ref": parent_path.name,
                    "parent_cohort_sha256": p_sha,
                    "parent_match_type": "exact_structure_sha256",
                    "parent_match_evidence": {
                        "matched_sha256": input_sha,
                        "canonical_entity_key": canon_key,
                        "member_id": str(mid or "stage1-000"),
                        "parent_evaluation_id": m.get("evaluation_id") or m_line.get("evaluation_id"),
                    },
                    "member_id": str(mid or "stage1-000"),
                    "inherited_origin_raw_conn": m_topo.get("present"),
                    "inherited_origin_stage": m_topo.get("origin_stage") or m_line.get("stage"),
                    "inherited_raw_sha": m_topo.get("raw_structure_sha256") or m_line.get("raw_structure_sha256"),
                }
    default["parent_cohort_artifact_ref"] = parent_path.name
    default["parent_cohort_sha256"] = p_sha
    return default


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--parent-cohort", required=True, type=Path)
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--parent-member-id", default="")
    ap.add_argument("--bond-min-angstrom", required=True, type=float)
    ap.add_argument("--bond-max-angstrom", required=True, type=float)
    ap.add_argument("--require-struct-conn", required=True)
    ap.add_argument("--min-clash-angstrom", required=True, type=float)
    ap.add_argument("--forbidden-clearance-angstrom", required=True, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    require_conn = _bool_str(args.require_struct_conn)
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise Refused("Target screening decision is not 'permitted'")

    target_spec_sha = sha256_file(args.target_spec)
    input_sha = sha256_file(args.structure)
    dc = spec.get("design_constraints") or {}
    chemistry = str(dc.get("chemistry") or "head_to_tail_amide")

    chains, struct_conns, in_had_gx, is_cif, orig_text = parse_structure(args.structure)
    if not chains:
        raise Refused(f"Structure {args.structure.name} contains no polymer chains")

    spec_target_chains = [
        str(e["chain"]) for e in (spec.get("entities") or [])
        if isinstance(e, dict) and e.get("role") in ("target", "receptor") and e.get("chain") in chains
    ]
    if len(chains) == 1:
        binder_chain = next(iter(chains))
        target_chains: list[str] = []
    else:
        target_chains = spec_target_chains or [max(chains, key=lambda c: len(chains[c]))]
        non_t = [c for c in chains if c not in target_chains]
        if args.binder_chain.strip() and args.binder_chain.strip() in chains:
            binder_chain = args.binder_chain.strip()
            target_chains = [c for c in target_chains if c != binder_chain]
        elif non_t:
            binder_chain = min(non_t, key=lambda c: len(chains[c]))
        else:
            raise Refused(f"Could not separate binder chain from target chains {target_chains}")

    binder_res = chains[binder_chain]
    binder_len = len(binder_res)
    if binder_len < 3:
        raise Refused(f"Binder chain {binder_chain} too short ({binder_len} aa)")

    # Stereochemistry & non-canonical audit (A:P0-1)
    binder_noncanon = [
        {"seq_idx": r["seq_idx"], "auth_seq_id": r["auth_seq_id"], "comp_id": r["comp_id"], "chem_class": r["chem_class"]}
        for r in binder_res if r["chem_class"] != "canonical_l"
    ]
    d_aa_count = sum(1 for x in binder_noncanon if x["chem_class"] == "d_aa")
    l_aa_only = (len(binder_noncanon) == 0)
    binder_seq = "".join(r["aa1"] if r["aa1"] in L_AA3.values() else "A" for r in binder_res)

    canon_seq = duval_least_rotation(binder_seq) if chemistry == "head_to_tail_amide" else binder_seq
    canon_key = f"head_tail:{canon_seq}" if chemistry == "head_to_tail_amide" else f"{chemistry}:{binder_seq}"

    lineage_info = inspect_parent_cohort(
        args.parent_cohort, target_spec_sha, input_sha, canon_key, args.parent_member_id.strip(),
    )

    # Per-chemistry closure window (A:P2-1)
    default_lo, default_hi = CHEMISTRY_RANGES.get(chemistry, (1.28, 1.38))
    bmin = default_lo if args.bond_min_angstrom < 0 else float(args.bond_min_angstrom)
    bmax = default_hi if args.bond_max_angstrom < 0 else float(args.bond_max_angstrom)
    if bmin >= bmax:
        raise Refused(f"bond_min_angstrom ({bmin}) must be < bond_max_angstrom ({bmax})")

    # Closure measurement by chemistry
    chem_geom_issues: list[str] = []
    if chemistry == "linear":
        atom_pair = None
        bond_dist = None
        in_range = True
        oxt_absent = None
        ca_c_n = c_n_ca = o_c_n = ca_ca = None
        angles_ok = True
        native_conn_ids: list[str] = []
        gx_conn_ids: list[str] = []
        closure_ok = True
    elif chemistry == "disulfide":
        cys_idx = [i for i, r in enumerate(binder_res) if r["aa1"] == "C"]
        atom_pair = "SG_first-SG_last"
        if len(cys_idx) >= 2 and "SG" in binder_res[cys_idx[0]]["atoms"] and "SG" in binder_res[cys_idx[-1]]["atoms"]:
            bond_dist = _dist(binder_res[cys_idx[0]]["atoms"]["SG"], binder_res[cys_idx[-1]]["atoms"]["SG"])
            native_conn_ids, gx_conn_ids = find_native_vs_gx_conns(
                struct_conns, binder_res, cys_idx[0], "SG", cys_idx[-1], "SG", ("disulf", "covale"),
            )
        else:
            bond_dist = None
            native_conn_ids, gx_conn_ids = [], []
            chem_geom_issues.append("disulfide chemistry requires >=2 Cys residues with SG atoms")
        in_range = bool(bond_dist is not None and bmin <= bond_dist <= bmax)
        oxt_absent = True
        ca_c_n = c_n_ca = o_c_n = ca_ca = None
        angles_ok = True
        if not in_range:
            chem_geom_issues.append(f"Disulfide SG-SG={bond_dist} A outside [{bmin}, {bmax}]")
        closure_ok = in_range
    elif chemistry == "lactam":
        acid_pos = [(i, "CG" if r["aa1"] == "D" else "CD") for i, r in enumerate(binder_res) if r["aa1"] in ("D", "E")]
        base_pos = [i for i, r in enumerate(binder_res) if r["aa1"] == "K"]
        if acid_pos and base_pos:
            i1, a1 = base_pos[0], "NZ"
            i2, a2 = acid_pos[-1]
        elif acid_pos:
            i1, a1 = 0, "N"
            i2, a2 = acid_pos[-1]
        else:
            i1 = i2 = 0
            a1 = a2 = ""
        atom_pair = f"{a1}_{i1+1}-{a2}_{i2+1}" if a1 else "lactam_missing_endpoints"
        if a1 and a1 in binder_res[i1]["atoms"] and a2 in binder_res[i2]["atoms"]:
            bond_dist = _dist(binder_res[i1]["atoms"][a1], binder_res[i2]["atoms"][a2])
            native_conn_ids, gx_conn_ids = find_native_vs_gx_conns(struct_conns, binder_res, i1, a1, i2, a2, ("covale",))
        else:
            bond_dist = None
            native_conn_ids, gx_conn_ids = [], []
            chem_geom_issues.append("lactam closure endpoints missing")
        in_range = bool(bond_dist is not None and bmin <= bond_dist <= bmax)
        oxt_absent = True
        ca_c_n = c_n_ca = o_c_n = ca_ca = None
        angles_ok = True
        if not in_range:
            chem_geom_issues.append(f"Lactam {atom_pair}={bond_dist} A outside [{bmin}, {bmax}]")
        closure_ok = in_range
    else:  # head_to_tail_amide (default)
        first_r, last_r = binder_res[0], binder_res[-1]
        c_l, n_f = last_r["atoms"].get("C"), first_r["atoms"].get("N")
        ca_l, o_l, ca_f = last_r["atoms"].get("CA"), last_r["atoms"].get("O"), first_r["atoms"].get("CA")
        atom_pair = "C_last-N_first"
        bond_dist = _dist(c_l, n_f) if (c_l is not None and n_f is not None) else None
        oxt_absent = "OXT" not in last_r["atoms"]
        ca_c_n = _angle_deg(ca_l, c_l, n_f)
        c_n_ca = _angle_deg(c_l, n_f, ca_f)
        o_c_n = _angle_deg(o_l, c_l, n_f)
        ca_ca = _dist(ca_l, ca_f) if (ca_l is not None and ca_f is not None) else None
        in_range = bool(bond_dist is not None and bmin <= bond_dist <= bmax)
        angles_ok = bool(
            (ca_c_n is not None and CA_C_N_RANGE[0] <= ca_c_n <= CA_C_N_RANGE[1])
            and (c_n_ca is not None and C_N_CA_RANGE[0] <= c_n_ca <= C_N_CA_RANGE[1])
            and (o_c_n is not None and O_C_N_RANGE[0] <= o_c_n <= O_C_N_RANGE[1])
            and (ca_ca is None or ca_ca >= MIN_CA_CA)
        )
        if not in_range:
            chem_geom_issues.append(f"Closing C-N={bond_dist} A outside [{bmin}, {bmax}]")
        if not oxt_absent:
            chem_geom_issues.append("Residual C-terminal OXT atom present on closed ring")
        if not angles_ok:
            chem_geom_issues.append(f"Closing amide angles/CA-CA invalid (CA-C-N={ca_c_n}, C-N-CA={c_n_ca}, O-C-N={o_c_n}, CA-CA={ca_ca})")
        native_conn_ids, gx_conn_ids = find_native_vs_gx_conns(struct_conns, binder_res, binder_len - 1, "C", 0, "N", ("covale",))
        closure_ok = bool(in_range and oxt_absent and angles_ok)

    clashes = count_clashes(binder_res, args.min_clash_angstrom)

    # Forbidden-site clearance with crosswalk (B:P0-08)
    forb_refs = spec.get("forbidden_residues") or []
    forb_thr = float(
        args.forbidden_clearance_angstrom if args.forbidden_clearance_angstrom != -1.0
        else (spec.get("forbidden_clearance_angstrom") or 5.0)
    )
    forb_map = forb_eval = forb_viol = 0
    forb_unmapped: list[str] = []
    min_forb_dist: float | None = None
    if target_chains and forb_refs:
        offsets: dict[tuple[str, str], int] = {}
        for entry in spec.get("numbering") or []:
            if isinstance(entry, dict) and entry.get("chain") and isinstance(entry.get("scheme"), str) and isinstance(entry.get("offset"), int):
                offsets[(str(entry["chain"]).strip(), entry["scheme"].lower())] = int(entry["offset"])
        binder_pts = [pt for r in binder_res for pt in r["heavy_coords"]]
        fdists: list[float] = []
        for fr in forb_refs:
            pts, err = resolve_forbidden_residue(fr, target_chains[0], chains, offsets)
            if err is not None or not pts:
                forb_unmapped.append(err or str(fr))
                continue
            forb_map += 1
            forb_eval += 1
            dmin = min(_dist(bp, fp) for bp in binder_pts for fp in pts)
            fdists.append(dmin)
            if dmin < forb_thr:
                forb_viol += 1
        if fdists:
            min_forb_dist = min(fdists)

    # SPPS cyclization quick diagnostics (advisory, never silently rejects valid research scaffolds)
    spps_warnings: list[str] = []
    if chemistry == "head_to_tail_amide":
        if binder_seq[0] in BETA_BRANCHED or binder_seq[-1] in BETA_BRANCHED:
            spps_warnings.append(f"Beta-branched residue at closure junction ({binder_seq[-1]}-{binder_seq[0]}) may reduce SPPS head-to-tail yield")
        if binder_seq[-1] not in ("G", "P"):
            spps_warnings.append(f"C-terminal {binder_seq[-1]} (non-Gly/Pro) carries epimerization risk during solution cyclization unless ring-disconnected at Gly/Pro")
        if sum(1 for aa in binder_seq if aa in ("G", "P")) == 0 and binder_len <= 10:
            spps_warnings.append("Short ring (<=10 aa) with 0 Gly/Pro turn inducers may resist head-to-tail ring closure")

    # Stage-1 verdict
    rej_reasons: list[str] = []
    insuff_reasons: list[str] = []
    if chemistry != "linear" and not closure_ok:
        rej_reasons.extend(chem_geom_issues)
    if require_conn and chemistry != "linear" and len(native_conn_ids) == 0:
        rej_reasons.append(f"require_struct_conn=true but 0 native (non-GX) closure connections found (gx_ids={gx_conn_ids})")
    if clashes > 0:
        rej_reasons.append(f"Intra-ring heavy-atom clashes={clashes} (< {args.min_clash_angstrom} A)")
    if target_chains and forb_refs:
        if forb_unmapped:
            insuff_reasons.append(f"Unmapped forbidden residues ({len(forb_unmapped)}/{len(forb_refs)}): {forb_unmapped[:3]}")
        if min_forb_dist is not None and min_forb_dist < forb_thr:
            rej_reasons.append(f"Forbidden clearance {min_forb_dist:.3f} A < {forb_thr} A")

    if rej_reasons:
        geom_verdict = "FAIL"
        overall_verdict = "REJECTED"
    elif insuff_reasons:
        geom_verdict = "UNKNOWN"
        overall_verdict = "INSUFFICIENT_EVIDENCE"
    else:
        geom_verdict = "PASS"
        overall_verdict = "PROMOTABLE"

    # B:P1-09 FIX: passing-candidate.cif is ALWAYS valid mmCIF (preserved verbatim if CIF, truly converted if PDB!)
    dest_cif = out / "passing-candidate.cif"
    if is_cif:
        dest_cif.write_text(orig_text, encoding="utf-8")
    else:
        dest_cif.write_text(convert_chains_to_mmcif(chains, struct_conns, args.structure.stem or "stage1"), encoding="utf-8")
    out_cif_sha = sha256_file(dest_cif)

    cohort_id = f"stage1-{started:%Y%m%dT%H%M%SZ}"
    member_id = lineage_info["member_id"]
    eval_id = "eval-" + hashlib.sha256(f"{CAPABILITY}|{cohort_id}|{canon_key}|{member_id}|{input_sha}".encode("utf-8")).hexdigest()[:24]

    raw_measurements: dict[str, float | None] = {
        "closure_bond_length_angstrom": bond_dist,
        "intra_ring_clash_count": float(clashes),
        "min_forbidden_clearance_angstrom": min_forb_dist,
        "native_declared_connections": float(len(native_conn_ids)),
        "gx_annotated_connections": float(len(gx_conn_ids)),
        "d_aa_residue_count": float(d_aa_count),
        "noncanonical_residue_count": float(len(binder_noncanon)),
        "l_aa_only_af2_compatible_flag": 1.0 if l_aa_only else 0.0,
        "spps_warning_count": float(len(spps_warnings)),
    }

    scores = [
        {"metric": "closure_bond_length_angstrom", "value": bond_dist, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "intra_ring_clash_count", "value": clashes, "unit": "1", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "min_forbidden_clearance_angstrom", "value": min_forb_dist, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "l_aa_only_af2_compatible", "value": 1 if l_aa_only else 0, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
    ]

    filters = [
        {
            "filter": "closure_geometry_and_chemistry",
            "passed": closure_ok,
            "capability": CAPABILITY,
            "measured": round(bond_dist, 4) if bond_dist is not None else None,
            "threshold": f"{bmin}-{bmax} A ({chemistry})",
            "reason": "; ".join(chem_geom_issues)[:600] if chem_geom_issues else f"{chemistry} closure within tolerance",
        },
        {
            "filter": "intra_ring_steric_clashes",
            "passed": clashes == 0,
            "capability": CAPABILITY,
            "measured": clashes,
            "threshold": 0,
            "reason": f"{clashes} clashes < {args.min_clash_angstrom} A",
        },
        {
            "filter": "canonical_l_aa_af2_compatibility",
            "passed": l_aa_only,
            "capability": CAPABILITY,
            "measured": len(binder_noncanon),
            "threshold": 0,
            "reason": (
                "All canonical L-AA; eligible for AF2-cyclic primary refolding"
                if l_aa_only else f"{len(binder_noncanon)} non-canonical/D-AA residue(s); route to non-canonical branch"
            ),
        },
    ]

    closure_obj: dict[str, Any] = {
        "declared_connections": len(native_conn_ids),
        "bond_length_in_range": in_range,
        "accepted_range_angstrom": [bmin, bmax],
    }
    if bond_dist is not None:
        closure_obj["bond_length_angstrom"] = bond_dist

    candidate = {
        "candidate_id": member_id,
        "member_id": member_id,
        "evaluation_id": eval_id,
        "chemistry": chemistry,
        "sequence": binder_seq,
        "length": binder_len,
        "canonical_entity_key": canon_key,
        "evaluation_lineage": {
            "evaluation_id": eval_id,
            "stage": "stage1_filter",
            "canonical_entity_key": canon_key,
            "member_id": member_id,
            "input_structure_sha256": input_sha,
            "target_spec_sha256": target_spec_sha,
            "parent_cohort_artifact_ref": lineage_info["parent_cohort_artifact_ref"],
            "parent_cohort_sha256": lineage_info["parent_cohort_sha256"],
            "evaluation_criteria_sha256": None,
            "raw_structure_sha256": lineage_info["inherited_raw_sha"] or input_sha,
            "annotated_structure_sha256": out_cif_sha,
            "parent_match_type": lineage_info["parent_match_type"],
            "parent_match_evidence": lineage_info["parent_match_evidence"],
            "conformer_structure_sha256": input_sha,
        },
        "closure": closure_obj,
        "topology_evidence": {
            "input_closure_requirement": {
                "chemistry": chemistry,
                "cyclic_requested": chemistry != "linear",
                "source": "target_spec.design_constraints.chemistry",
                "details": f"eval_card={EVAL_CARD_ID}, range=[{bmin},{bmax}] A",
            },
            "raw_model_connectivity": {
                "present": len(native_conn_ids) > 0,
                "declared_connections": len(native_conn_ids),
                "connection_ids": native_conn_ids,
                "inspected_before_gx_annotation": True,
                "source_artifact": args.structure.name,
                "origin_stage": lineage_info["inherited_origin_stage"] or "stage1_filter",
                "origin_raw_model_connectivity": (
                    lineage_info["inherited_origin_raw_conn"]
                    if lineage_info["inherited_origin_raw_conn"] is not None else (len(native_conn_ids) > 0)
                ),
                "raw_structure_sha256": lineage_info["inherited_raw_sha"] or input_sha,
                "annotated_structure_sha256": out_cif_sha,
                "inherited_from_upstream_cohort": lineage_info["inherited_origin_raw_conn"] is not None,
                "input_file_had_gx_annotation": in_had_gx or bool(gx_conn_ids),
                "gx_annotated_connection_ids": gx_conn_ids,
            },
            "gx_added_annotation": {
                "appended": False,
                "counts_as_independent_evidence": False,
                "reason": "Stage-1 filter never appends synthetic _struct_conn; preserves native connectivity and converts PDB->mmCIF cleanly.",
                "origin_stage": "stage1_filter",
                "annotation_marker": None,
            },
            "coordinate_measured_closure": {
                "atom_pair": atom_pair,
                "raw_bond_length_angstrom": bond_dist,
                "accepted_range_angstrom": [bmin, bmax],
                "in_range": in_range,
                "chemical_geometry_checks": {
                    "oxt_absent_at_c_terminus": oxt_absent,
                    "ca_c_n_angle_deg": ca_c_n,
                    "c_n_ca_angle_deg": c_n_ca,
                    "o_c_n_angle_deg": o_c_n,
                    "closing_ca_distance_angstrom": ca_ca,
                    "angles_valid": angles_ok,
                    "passed": closure_ok,
                    "issues": chem_geom_issues,
                },
            },
        },
        "verdicts": {
            "geometry_verdict": geom_verdict,
            "site_contact_verdict": "N/A",
            "pose_preservation_verdict": "N/A",
            "overall_verdict": overall_verdict,
            "passed_all": overall_verdict == "PROMOTABLE",
            "applicable_scope": "stage1_geometry" if target_chains else "monomer_geometry",
            "required_dimensions": ["geometry"],
            "rejection_reasons": rej_reasons,
            "insufficient_evidence_reasons": insuff_reasons,
            "criteria_provenance": {
                "criteria_version": EVAL_CARD_ID,
                "frozen_at_goal_version": None,
                "frozen_at_branch_revision": None,
                "target_spec_sha256": target_spec_sha,
                "criteria_source": "stage1_eval_card_topology_chem",
                "hotspot_origin": spec.get("hotspot_origin"),
                "confidence_gates_applied": False,
            },
        },
        "mapping_denominators": {
            "site_contact": {"requested_count": 0, "mapped_count": 0, "evaluable_count": 0, "hit_count": 0, "unmapped_reasons": []},
            "forbidden_clearance": {
                "requested_count": len(forb_refs),
                "mapped_count": forb_map,
                "evaluable_count": forb_eval,
                "hit_count": forb_viol,
                "unmapped_reasons": forb_unmapped,
            },
            "pose_alignment": {"requested_count": 0, "mapped_count": 0, "evaluable_count": 0, "hit_count": 0, "unmapped_reasons": []},
        },
        "raw_measurements": raw_measurements,
        "structure": {"artifact_ref": "passing-candidate.cif", "format": "mmcif", "sha256": out_cif_sha},
        "provenance_routes": [
            {
                "stage": "biophysical_filter",
                "capability": CAPABILITY,
                "note": f"EvalCard={EVAL_CARD_ID} chem={chemistry} closed={closure_ok} clashes={clashes} l_aa_only={l_aa_only} -> {overall_verdict}"[:600],
            }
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
                "eval_card": EVAL_CARD_ID,
                "chemistry": chemistry,
                "input_format": "mmcif" if is_cif else "pdb_converted_to_mmcif",
                "l_aa_only_af2_compatible": l_aa_only,
            },
            "randomness": {"mode": "deterministic", "seed": None},
        },
        "candidates": [candidate],
        "denominators": {
            "generated": 1,
            "distinct_entities": 1,
            "evaluated": 1,
            "passed": 1 if overall_verdict == "PROMOTABLE" else 0,
            "promotable": 1 if overall_verdict == "PROMOTABLE" else 0,
            "rejected": 1 if overall_verdict == "REJECTED" else 0,
            "insufficient_evidence": 1 if overall_verdict == "INSUFFICIENT_EVIDENCE" else 0,
            "interface_passed": 0,
            "stage_counts": [
                {"stage": "biophysical_filter", "entered": 1, "survived": 1 if overall_verdict == "PROMOTABLE" else 0},
            ],
        },
        "limitations": (
            f"Deterministic Stage-1 topology, chemistry, stereochemistry & clearance QC ({EVAL_CARD_ID}). "
            "Passing Stage-1 establishes geometric closure and steric sanity only; orthogonal refolding "
            "(AF2-cyclic + Protenix-20250630/Boltz-2/AF3) and interface physics are required before promotion."
        ),
    }

    qc_report = {
        "schema": "gx.stage1_qc/2",
        "eval_card": EVAL_CARD_ID,
        "capability": CAPABILITY,
        "chemistry": chemistry,
        "binder_chain": binder_chain,
        "target_chains": target_chains,
        "binder_sequence": binder_seq,
        "canonical_entity_key": canon_key,
        "input_was_mmcif": is_cif,
        "passing_candidate_cif_sha256": out_cif_sha,
        "stereochemistry": {
            "l_aa_only_af2_compatible": l_aa_only,
            "d_aa_count": d_aa_count,
            "noncanonical_residues": binder_noncanon,
            "recommended_refold_route": (
                "af2-macrocycle-cofold-eval@1 + protenix-20250630-macrocycle-cofold-eval@2"
                if l_aa_only else "noncanonical_branch (Boltz-2 / Protenix / AF3 covalent bond validation; AF2 ineligible for promotion)"
            ),
        },
        "spps_cyclization_diagnostics": {
            "warning_count": len(spps_warnings),
            "warnings": spps_warnings,
        },
        "closure": closure_obj,
        "topology_evidence": candidate["topology_evidence"],
        "verdicts": candidate["verdicts"],
        "raw_measurements": raw_measurements,
    }

    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "stage1-qc.json").write_text(json.dumps(qc_report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "eval_card": EVAL_CARD_ID,
        "chemistry": chemistry,
        "closure_bond_angstrom": bond_dist,
        "clashes": clashes,
        "l_aa_only_af2_compatible": l_aa_only,
        "overall_verdict": overall_verdict,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
