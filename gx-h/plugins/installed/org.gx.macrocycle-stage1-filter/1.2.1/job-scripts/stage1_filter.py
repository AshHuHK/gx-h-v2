#!/usr/bin/env python3
"""Deterministic Stage-1 macrocycle closure, steric clash, and forbidden-site clearance QC.

Stdlib-only Python 3.11.
1. Self-calibrates on 4DJS (head-to-tail amide), 7BOB (disulfide), and 6RLV (isopeptide)
   controls in --controls; refuses to emit a verdict if any control fails.
2. Parses mmCIF strictly by column name (never positional indices) and accepts polymer
   residues from both ATOM and backbone-bearing (N, CA, C) HETATM records (preserving
   D-amino acids such as DAR/DPR/DGN in 6BEN).
3. Verifies explicit _struct_conn covalent closure (fails if require_struct_conn and 0),
   closing bond length ([bond_min, bond_max] for amide/lactam, [1.93, 2.13] for disulfide),
   intra-ring non-adjacent heavy-atom clashes (< min_clash_angstrom), Duval least-rotation
   canonical sequence, physicochemical properties, and exact minimum heavy-atom distance to
   every residue in target_spec.forbidden_residues.
4. Copies passing-candidate.cif ONLY when all filters pass.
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
import shutil
import uuid
import sys
from pathlib import Path
from typing import Any

CAPABILITY = "macrocycle-stage1-filter@4"
ENV_ID = "control-plane-python"
DISULFIDE_RANGE = (1.93, 2.13)
GX_ANNOTATION_MARKER = "GX_DERIVED_CLOSURE_ANNOTATION"
GX_ANNOTATION_COMMENT = "# GX_ADDED_STRUCT_CONN_ANNOTATION"
_GX_SENTINEL = "__GX_ADDED_STRUCT_CONN_ANNOTATION_SENTINEL__"
CA_C_N_ANGLE_RANGE = (85.0, 155.0)
C_N_CA_ANGLE_RANGE = (85.0, 180.0)
O_C_N_ANGLE_RANGE = (85.0, 160.0)
MIN_CLOSING_CA_CA = 2.2

CONTROLS = (
    {
        "name": "4DJS",
        "chemistry": "head_to_tail_amide",
        "file": "cpsea_head_tail_4djs.cif.gz",
        "endpoints": (("THR", 183), ("ASN", 179)),
        "atoms": ("C", "N"),
    },
    {
        "name": "7BOB",
        "chemistry": "disulfide",
        "file": "cpsea_disulfide_7bob.cif.gz",
        "endpoints": (("CYS", 118), ("CYS", 123)),
        "atoms": ("SG", "SG"),
    },
    {
        "name": "6RLV",
        "chemistry": "sidechain_lactam",
        "file": "cpsea_isopeptide_6rlv.cif.gz",
        "endpoints": (("LYS", 899), ("ASP", 903)),
        "atoms": ("NZ", "CG"),
    },
)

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

# Free amino acid average molecular weights (Da); peptide bond formation removes H2O (18.01528 Da)
AA_MW = {
    "A": 89.094, "R": 174.203, "N": 132.119, "D": 133.104, "C": 121.154,
    "Q": 146.146, "E": 147.131, "G": 75.067, "H": 155.156, "I": 131.175,
    "L": 131.175, "K": 146.189, "M": 149.208, "F": 165.192, "P": 115.132,
    "S": 105.093, "T": 119.120, "W": 204.228, "Y": 181.191, "V": 117.148,
    "X": 128.0,
}
HYDROPHOBIC = frozenset({"A", "V", "I", "L", "M", "F", "W", "Y", "P"})
WATER_MW = 18.01528


class Refused(Exception):
    """Fail-closed calibration or input error."""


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
    return L_AA3.get(c) or D_AA3.get(c) or MOD_AA3.get(c) or "X"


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
        stripped = line.strip()
        if stripped.startswith(GX_ANNOTATION_COMMENT):
            tokens.append(_GX_SENTINEL)
            i += 1
            continue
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
    gx_marker_next = False
    while i < n:
        tok = tokens[i]
        if tok == _GX_SENTINEL:
            gx_marker_next = True
            i += 1
            continue
        if tok == "loop_":
            loop_gx_tagged = gx_marker_next
            gx_marker_next = False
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
                if (
                    nxt == "loop_"
                    or nxt == _GX_SENTINEL
                    or nxt.startswith("_")
                    or nxt.startswith("data_")
                    or nxt in ("stop_", "global_")
                ):
                    break
                if i + ncols > n:
                    break
                if keep:
                    row_dict = {cols[k]: tokens[i + k] for k in range(ncols)}
                    if cat == "_struct_conn" and loop_gx_tagged:
                        row_dict["_gx_comment_tagged"] = "1"
                    tables[cat].append(row_dict)
                i += ncols
            continue
        if tok.startswith("_") and "." in tok:
            cat, col = tok.split(".", 1)
            if i + 1 < n and not tokens[i + 1].startswith("_") and tokens[i + 1] not in ("loop_", _GX_SENTINEL):
                if cat in wanted:
                    singles[cat][col] = tokens[i + 1]
                    if cat == "_struct_conn" and gx_marker_next:
                        singles[cat]["_gx_comment_tagged"] = "1"
                gx_marker_next = False
                i += 2
                continue
        gx_marker_next = False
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


def parse_structure(path: Path) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, str]], str]:
    """Parse model 1 polymer chains (ATOM + backbone-bearing HETATM) and _struct_conn."""
    with open_text(path) as fh:
        text = fh.read()
    lower = path.name.lower()
    is_cif = lower.endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")) or "_atom_site." in text
    fmt = "mmcif_gz" if lower.endswith((".cif.gz", ".mmcif.gz")) else ("mmcif" if is_cif else ("pdb_gz" if lower.endswith(".pdb.gz") else "pdb"))
    struct_conns: list[dict[str, str]] = []
    raw_atoms: list[dict[str, Any]] = []

    if is_cif:
        cats = parse_mmcif_categories(text, {"_atom_site", "_struct_conn"})
        struct_conns = cats["_struct_conn"]
        rows = cats["_atom_site"]
        if not rows:
            raise Refused(f"{path.name}: no _atom_site loop found")
        sample = rows[0]
        for req in ("Cartn_x", "Cartn_y", "Cartn_z"):
            if req not in sample:
                raise Refused(f"{path.name}: _atom_site lacks required column {req!r}")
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
                "comp_id": comp_id, "atom_name": atom_name, "alt": alt, "element": element,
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
                "comp_id": comp_id, "atom_name": atom_name, "alt": alt, "element": element,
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
                "atoms": {}, "heavy_atoms": [],
            }
            groups[rkey] = b
        else:
            if b["label_seq_id"] is None and a["label_seq_id"] is not None:
                b["label_seq_id"] = a["label_seq_id"]
            if a["group_PDB"] == "ATOM":
                b["group_PDB"] = "ATOM"
        if a["atom_name"] not in b["atoms"]:
            b["atoms"][a["atom_name"]] = a["xyz"]
            # Skip unplaced (0,0,0) sidechain placeholder atoms emitted by backbone/inverse-folding tools
            ax, ay, az = a["xyz"]
            is_unplaced_sidechain = (
                a["atom_name"] not in ("N", "CA", "C", "O")
                and abs(ax) < 1e-6 and abs(ay) < 1e-6 and abs(az) < 1e-6
            )
            if a["is_heavy"] and not is_unplaced_sidechain:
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
        raise Refused(f"{path.name}: no polymer amino-acid chains parsed")

    for ch, rlist in chains.items():
        if all(r["label_seq_id"] is not None for r in rlist):
            rlist.sort(key=lambda r: (r["label_seq_id"], r["auth_seq_id"], r["ins_code"]))
        else:
            rlist.sort(key=lambda r: (r["auth_seq_id"], r["ins_code"]))
        for idx, r in enumerate(rlist, start=1):
            r["seq_idx"] = idx

    return dict(chains), struct_conns, fmt


# --------------------------------------------------------------------------- Self-calibration

def run_self_calibration(controls_dir: Path, amide_min: float, amide_max: float) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for ctrl in CONTROLS:
        path = controls_dir / ctrl["file"]
        if not path.is_file():
            alt = controls_dir / ctrl["file"].removesuffix(".gz")
            if alt.is_file():
                path = alt
        lo, hi = DISULFIDE_RANGE if ctrl["chemistry"] == "disulfide" else (amide_min, amide_max)
        if not path.is_file():
            results.append({
                "control": ctrl["name"], "chemistry": ctrl["chemistry"], "present": False,
                "passed": False, "measured_angstrom": None, "accepted_range": [lo, hi],
                "reason": f"Control structure absent at {path}",
            })
            continue
        chains, _conns, _fmt = parse_structure(path)
        all_res = [r for rlist in chains.values() for r in rlist]
        ep0, ep1 = ctrl["endpoints"]
        a0_name, a1_name = ctrl["atoms"]
        m0 = [r for r in all_res if (r["comp_id"], r["auth_seq_id"]) == ep0]
        m1 = [r for r in all_res if (r["comp_id"], r["auth_seq_id"]) == ep1]
        if len(m0) != 1 or len(m1) != 1:
            results.append({
                "control": ctrl["name"], "chemistry": ctrl["chemistry"], "present": True,
                "control_sha256": sha256_file(path), "passed": False, "measured_angstrom": None,
                "accepted_range": [lo, hi],
                "reason": f"Control endpoints not uniquely resolved ({len(m0)}, {len(m1)})",
            })
            continue
        p0 = m0[0]["atoms"].get(a0_name)
        p1 = m1[0]["atoms"].get(a1_name)
        if p0 is None or p1 is None:
            results.append({
                "control": ctrl["name"], "chemistry": ctrl["chemistry"], "present": True,
                "control_sha256": sha256_file(path), "passed": False, "measured_angstrom": None,
                "accepted_range": [lo, hi], "reason": "Missing closing endpoint atom",
            })
            continue
        raw_dist = math.dist(p0, p1)
        ok = math.isfinite(raw_dist) and (lo <= raw_dist <= hi)
        results.append({
            "control": ctrl["name"], "chemistry": ctrl["chemistry"], "present": True,
            "control_sha256": sha256_file(path), "passed": ok, "measured_angstrom": raw_dist,
            "accepted_range": [lo, hi],
            "reason": "within accepted range" if ok else f"{raw_dist} A outside [{lo}, {hi}] A",
        })
    return results


# --------------------------------------------------------------------------- _struct_conn & closure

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


def is_gx_annotated_conn_row(row: dict[str, str]) -> bool:
    """Return True if a _struct_conn row was appended by GX rather than emitted natively by the model."""
    if row.get("_gx_comment_tagged") == "1":
        return True
    if _clean(row.get("details")).strip() == GX_ANNOTATION_MARKER:
        return True
    if _clean(row.get("id")).strip().lower().startswith("covale_gx"):
        return True
    return False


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
    """Chemical bonding geometry sanity checks for head-to-tail amide macrocycle closure."""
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
            "issues": ["Binder chain has fewer than 2 residues for head-to-tail chemical geometry checks"],
        }

    first, last = binder_residues[0], binder_residues[-1]
    issues: list[str] = []

    oxt_absent = "OXT" not in last["atoms"]
    if not oxt_absent:
        issues.append(
            f"Residual free C-terminal carboxyl oxygen OXT present on closing residue "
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
                f"Closing angle CA(last)-C(last)-N(first)={ca_c_n:.2f} deg outside "
                f"[{CA_C_N_ANGLE_RANGE[0]}, {CA_C_N_ANGLE_RANGE[1]}] deg"
            )
    if c_n_ca is not None:
        angle_checks_run += 1
        if not (C_N_CA_ANGLE_RANGE[0] <= c_n_ca <= C_N_CA_ANGLE_RANGE[1]):
            angles_ok = False
            issues.append(
                f"Closing angle C(last)-N(first)-CA(first)={c_n_ca:.2f} deg outside "
                f"[{C_N_CA_ANGLE_RANGE[0]}, {C_N_CA_ANGLE_RANGE[1]}] deg"
            )
    if o_c_n is not None:
        angle_checks_run += 1
        if not (O_C_N_ANGLE_RANGE[0] <= o_c_n <= O_C_N_ANGLE_RANGE[1]):
            angles_ok = False
            issues.append(
                f"Closing angle O(last)-C(last)-N(first)={o_c_n:.2f} deg outside "
                f"[{O_C_N_ANGLE_RANGE[0]}, {O_C_N_ANGLE_RANGE[1]}] deg"
            )
    if angle_checks_run == 0:
        angles_ok = False
        issues.append("Missing backbone atoms (CA/C/N) required to compute closing peptide bond angles")

    if ca_ca is not None and ca_ca < MIN_CLOSING_CA_CA:
        issues.append(
            f"Closing CA(last)-CA(first) distance {ca_ca:.4f} A < {MIN_CLOSING_CA_CA} A (non-physical backbone collapse)"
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


def make_evaluation_id(
    *,
    capability: str,
    cohort_id: str,
    canonical_entity_key: str,
    member_id: str,
    input_structure_sha256: str,
    target_spec_sha256: str,
    parent_cohort_sha256: str | None = None,
    raw_structure_sha256: str | None = None,
    annotated_structure_sha256: str | None = None,
) -> str:
    payload = {
        "capability": capability,
        "cohort_id": cohort_id,
        "canonical_entity_key": canonical_entity_key,
        "member_id": member_id,
        "input_structure_sha256": input_structure_sha256,
        "target_spec_sha256": target_spec_sha256,
        "parent_cohort_sha256": parent_cohort_sha256,
        "raw_structure_sha256": raw_structure_sha256,
        "annotated_structure_sha256": annotated_structure_sha256,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"eval-{digest[:24]}"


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
        # 2-input Goal DAG fallback binds target_spec as parent_cohort; verify exact identity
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


def inspect_closure(
    binder_residues: list[dict[str, Any]],
    struct_conns: list[dict[str, str]],
    chemistry: str,
    amide_min: float,
    amide_max: float,
) -> dict[str, Any]:
    if len(binder_residues) < 2:
        return {
            "declared_connections": 0,
            "connection_ids": [],
            "native_connection_ids": [],
            "gx_annotated_connection_ids": [],
            "atom_pair": None,
            "bond_length_angstrom": None,
            "bond_length_in_range": False,
            "accepted_range": [amide_min, amide_max],
            "closing_pair_indices": None,
            "reason": "Binder chain has fewer than 2 residues",
        }

    if chemistry == "linear":
        return {
            "declared_connections": 0,
            "connection_ids": [],
            "native_connection_ids": [],
            "gx_annotated_connection_ids": [],
            "atom_pair": None,
            "bond_length_angstrom": None,
            "bond_length_in_range": True,
            "accepted_range": [amide_min, amide_max],
            "closing_pair_indices": None,
            "reason": "Linear chemistry declares no covalent ring closure",
        }

    if chemistry == "head_to_tail_amide":
        first, last = binder_residues[0], binder_residues[-1]
        native_ids: list[str] = []
        gx_ids: list[str] = []
        for row in struct_conns:
            if _clean(row.get("conn_type_id")).lower() != "covale":
                continue
            fwd = _row_matches_residue_atom(row, "ptnr1", last, "C") and _row_matches_residue_atom(row, "ptnr2", first, "N")
            rev = _row_matches_residue_atom(row, "ptnr1", first, "N") and _row_matches_residue_atom(row, "ptnr2", last, "C")
            if fwd or rev:
                cid = _clean(row.get("id")) or "covale"
                if is_gx_annotated_conn_row(row):
                    gx_ids.append(cid)
                else:
                    native_ids.append(cid)
        matched_ids = native_ids + gx_ids
        c_xyz = last["atoms"].get("C")
        n_xyz = first["atoms"].get("N")
        raw_dist = math.dist(c_xyz, n_xyz) if (c_xyz is not None and n_xyz is not None) else None
        if raw_dist is not None and not math.isfinite(raw_dist):
            raw_dist = None
        in_range = (raw_dist is not None and amide_min <= raw_dist <= amide_max)
        return {
            "declared_connections": len(matched_ids),
            "connection_ids": matched_ids,
            "native_connection_ids": native_ids,
            "gx_annotated_connection_ids": gx_ids,
            "atom_pair": f"C({last['comp_id']}{last['auth_seq_id']})-N({first['comp_id']}{first['auth_seq_id']})",
            "bond_length_angstrom": raw_dist,
            "bond_length_in_range": in_range,
            "accepted_range": [amide_min, amide_max],
            "closing_pair_indices": (0, len(binder_residues) - 1),
            "reason": (
                f"C({last['comp_id']}{last['auth_seq_id']})-N({first['comp_id']}{first['auth_seq_id']}) = {raw_dist} A"
                if raw_dist is not None else "Missing terminal C or N coordinate"
            ),
        }

    if chemistry == "disulfide":
        lo, hi = DISULFIDE_RANGE
        matched_pairs: list[tuple[int, int, str, bool]] = []
        for row in struct_conns:
            if _clean(row.get("conn_type_id")).lower() not in ("disulf", "covale"):
                continue
            p1_i = next((i for i, r in enumerate(binder_residues) if _row_matches_residue_atom(row, "ptnr1", r, "SG")), None)
            p2_i = next((i for i, r in enumerate(binder_residues) if _row_matches_residue_atom(row, "ptnr2", r, "SG")), None)
            if p1_i is not None and p2_i is not None and p1_i != p2_i:
                matched_pairs.append((
                    min(p1_i, p2_i), max(p1_i, p2_i),
                    _clean(row.get("id")) or "disulf",
                    is_gx_annotated_conn_row(row),
                ))
        if matched_pairs:
            i0, i1, _, _ = matched_pairs[0]
            p0, p1 = binder_residues[i0]["atoms"].get("SG"), binder_residues[i1]["atoms"].get("SG")
            raw_dist = math.dist(p0, p1) if (p0 and p1) else None
            if raw_dist is not None and not math.isfinite(raw_dist):
                raw_dist = None
            native_ids = [m[2] for m in matched_pairs if not m[3]]
            gx_ids = [m[2] for m in matched_pairs if m[3]]
            return {
                "declared_connections": len(matched_pairs),
                "connection_ids": native_ids + gx_ids,
                "native_connection_ids": native_ids,
                "gx_annotated_connection_ids": gx_ids,
                "atom_pair": "SG-SG",
                "bond_length_angstrom": raw_dist,
                "bond_length_in_range": raw_dist is not None and lo <= raw_dist <= hi,
                "accepted_range": [lo, hi],
                "closing_pair_indices": (i0, i1),
                "reason": f"SG-SG = {raw_dist} A" if raw_dist is not None else "Missing SG coordinate",
            }
        # Fallback: measure closest CYS/DCY SG pair even though declared_connections == 0
        cys_idx = [i for i, r in enumerate(binder_residues) if r["comp_id"] in ("CYS", "DCY") and "SG" in r["atoms"]]
        best = None
        for a in range(len(cys_idx)):
            for b in range(a + 1, len(cys_idx)):
                i0, i1 = cys_idx[a], cys_idx[b]
                d = math.dist(binder_residues[i0]["atoms"]["SG"], binder_residues[i1]["atoms"]["SG"])
                if math.isfinite(d) and (best is None or d < best[0]):
                    best = (d, i0, i1)
        raw_dist = best[0] if best else None
        pair = (best[1], best[2]) if best else None
        return {
            "declared_connections": 0,
            "connection_ids": [],
            "native_connection_ids": [],
            "gx_annotated_connection_ids": [],
            "atom_pair": "SG-SG",
            "bond_length_angstrom": raw_dist,
            "bond_length_in_range": raw_dist is not None and lo <= raw_dist <= hi,
            "accepted_range": [lo, hi],
            "closing_pair_indices": pair,
            "reason": f"No _struct_conn disulf record; closest SG-SG = {raw_dist} A" if raw_dist is not None else "No CYS SG pair found",
        }

    # sidechain_lactam
    matched_lactams: list[tuple[int, int, str, str, str, bool]] = []
    for row in struct_conns:
        if _clean(row.get("conn_type_id")).lower() != "covale":
            continue
        a1 = _clean(row.get("ptnr1_label_atom_id")) or _clean(row.get("ptnr1_auth_atom_id"))
        a2 = _clean(row.get("ptnr2_label_atom_id")) or _clean(row.get("ptnr2_auth_atom_id"))
        p1_i = next((i for i, r in enumerate(binder_residues) if _row_matches_residue_atom(row, "ptnr1", r)), None)
        p2_i = next((i for i, r in enumerate(binder_residues) if _row_matches_residue_atom(row, "ptnr2", r)), None)
        if p1_i is not None and p2_i is not None and abs(p1_i - p2_i) > 1:
            matched_lactams.append((
                p1_i, p2_i, a1, a2, _clean(row.get("id")) or "covale", is_gx_annotated_conn_row(row)
            ))
    if matched_lactams:
        i0, i1, a1, a2, _, _ = matched_lactams[0]
        p0, p1 = binder_residues[i0]["atoms"].get(a1), binder_residues[i1]["atoms"].get(a2)
        raw_dist = math.dist(p0, p1) if (p0 and p1) else None
        if raw_dist is not None and not math.isfinite(raw_dist):
            raw_dist = None
        native_ids = [m[4] for m in matched_lactams if not m[5]]
        gx_ids = [m[4] for m in matched_lactams if m[5]]
        return {
            "declared_connections": len(matched_lactams),
            "connection_ids": native_ids + gx_ids,
            "native_connection_ids": native_ids,
            "gx_annotated_connection_ids": gx_ids,
            "atom_pair": f"{a1}-{a2}",
            "bond_length_angstrom": raw_dist,
            "bond_length_in_range": raw_dist is not None and amide_min <= raw_dist <= amide_max,
            "accepted_range": [amide_min, amide_max],
            "closing_pair_indices": (min(i0, i1), max(i0, i1)),
            "reason": f"Sidechain lactam {a1}-{a2} = {raw_dist} A" if raw_dist is not None else "Missing lactam atom",
        }
    return {
        "declared_connections": 0,
        "connection_ids": [],
        "native_connection_ids": [],
        "gx_annotated_connection_ids": [],
        "atom_pair": None,
        "bond_length_angstrom": None,
        "bond_length_in_range": False,
        "accepted_range": [amide_min, amide_max],
        "closing_pair_indices": None,
        "reason": "No _struct_conn sidechain_lactam covale link found",
    }


def detect_binder_chain(
    chains: dict[str, list[dict[str, Any]]],
    struct_conns: list[dict[str, str]],
    spec: dict[str, Any],
    requested_binder: str,
) -> tuple[str, list[str]]:
    target_chains = [
        e["chain"] for e in spec.get("entities", [])
        if e.get("role") in ("target", "scaffold") and e.get("chain") in chains
    ]
    if requested_binder:
        if requested_binder not in chains:
            raise Refused(
                f"Requested binder_chain {requested_binder!r} not in structure chains {sorted(chains)}"
            )
        return requested_binder, [c for c in target_chains if c != requested_binder]

    explicit_binders = [
        e["chain"] for e in spec.get("entities", [])
        if e.get("role") == "binder" and e.get("chain") in chains
    ]
    if explicit_binders:
        b = explicit_binders[0]
        return b, [c for c in target_chains if c != b]

    if len(chains) == 1:
        only = next(iter(chains))
        return only, []

    non_target = [c for c in chains if c not in target_chains]
    if len(non_target) == 1:
        return non_target[0], target_chains
    if non_target:
        # Prefer chain carrying an explicit cyclic _struct_conn
        for ch in non_target:
            info = inspect_closure(chains[ch], struct_conns, "head_to_tail_amide", 1.28, 1.38)
            if info["declared_connections"] > 0:
                return ch, target_chains
        return min(non_target, key=lambda c: len(chains[c])), target_chains

    # Fallback: shortest chain
    b = min(chains, key=lambda c: len(chains[c]))
    return b, [c for c in chains if c != b]


# --------------------------------------------------------------------------- Clash, Physicochem, Forbidden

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
    cut_sq = cutoff * cutoff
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


def physicochemical_props(
    binder_residues: list[dict[str, Any]],
    chemistry: str,
    declared_disulfides: int,
) -> dict[str, Any]:
    seq = "".join(r["aa1"] for r in binder_residues)
    n = len(seq)
    raw_mw = sum(AA_MW.get(aa, 128.0) for aa in seq)
    if chemistry in ("head_to_tail_amide", "sidechain_lactam"):
        mw = raw_mw - n * WATER_MW
    elif chemistry == "disulfide":
        mw = raw_mw - max(0, n - 1) * WATER_MW - 2.01588 * max(1, declared_disulfides)
    else:
        mw = raw_mw - max(0, n - 1) * WATER_MW

    # Henderson-Hasselbalch net charge at pH 7.4
    ph = 7.4
    pos = 0.0
    neg = 0.0
    if chemistry not in ("head_to_tail_amide",):
        pos += 1.0 / (1.0 + 10.0 ** (ph - 8.0))   # N-terminus
        neg += 1.0 / (1.0 + 10.0 ** (3.1 - ph))   # C-terminus
    for aa in seq:
        if aa == "K":
            pos += 1.0 / (1.0 + 10.0 ** (ph - 10.5))
        elif aa == "R":
            pos += 1.0 / (1.0 + 10.0 ** (ph - 12.5))
        elif aa == "H":
            pos += 1.0 / (1.0 + 10.0 ** (ph - 6.0))
        elif aa == "D":
            neg += 1.0 / (1.0 + 10.0 ** (3.9 - ph))
        elif aa == "E":
            neg += 1.0 / (1.0 + 10.0 ** (4.1 - ph))
        elif aa == "Y":
            neg += 1.0 / (1.0 + 10.0 ** (10.1 - ph))
        elif aa == "C":
            neg += 1.0 / (1.0 + 10.0 ** (8.3 - ph))
    net_charge = round(pos - neg, 3)

    hydro_frac = round(sum(1 for aa in seq if aa in HYDROPHOBIC) / n, 4) if n > 0 else 0.0
    cys_total = sum(1 for r in binder_residues if r["comp_id"] in ("CYS", "DCY"))
    paired_cys = 2 * declared_disulfides if chemistry == "disulfide" else 0
    unpaired_cys = max(0, cys_total - paired_cys)

    return {
        "molecular_weight_da": round(max(0.0, mw), 2),
        "net_charge_ph74": net_charge,
        "hydrophobic_fraction": hydro_frac,
        "total_cysteines": cys_total,
        "unpaired_cysteine_count": unpaired_cys,
    }


def evaluate_forbidden_clearance(
    binder_residues: list[dict[str, Any]],
    chains: dict[str, list[dict[str, Any]]],
    binder_chain: str,
    target_chains: list[str],
    spec: dict[str, Any],
    threshold: float,
) -> tuple[float | None, list[dict[str, Any]], list[str], dict[str, Any]]:
    forbidden = spec.get("forbidden_residues") or []
    requested = len(forbidden)
    if not forbidden:
        return None, [], [], {
            "requested_count": 0,
            "mapped_count": 0,
            "evaluable_count": 0,
            "hit_count": 0,
            "unmapped_reasons": [],
        }

    binder_pts = [pt for r in binder_residues for _an, pt in r["heavy_atoms"]]
    per_res: list[dict[str, Any]] = []
    missing: list[str] = []
    mapped_count = 0
    evaluable_count = 0
    violated_count = 0

    numbering = spec.get("numbering") or []

    for ref in forbidden:
        ch = ref.get("chain")
        num = ref.get("number")
        scheme = ref.get("scheme", "author")
        icode = (ref.get("insertion_code") or "").strip()
        expected = (ref.get("expected_residue") or "").strip().upper()
        if ch not in chains or ch == binder_chain:
            missing.append(f"{ch}:{num} (chain absent or binder-only)")
            continue
        rlist = chains[ch]
        is_one_based = [r["auth_seq_id"] for r in rlist] == list(range(1, len(rlist) + 1))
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
                        if 1 <= lbl <= len(rlist):
                            return rlist[lbl - 1]
                    elif "explicit_map" in xw:
                        lbl = next((m["from"] for m in xw["explicit_map"] if m["to"] == num), None)
                        if lbl is not None and 1 <= lbl <= len(rlist):
                            return rlist[lbl - 1]
            return None

        match = None
        if scheme == "author":
            if is_one_based and has_nonzero_offset:
                cand = _from_crosswalk()
                if cand is not None and (not expected or cand["comp_id"].upper() == expected):
                    match = cand
            if match is None:
                cand = next((r for r in rlist if r["auth_seq_id"] == num and r["ins_code"] == icode), None)
                if cand is not None and (not expected or cand["comp_id"].upper() == expected):
                    match = cand
            if match is None:
                cand = _from_crosswalk()
                if cand is not None and (not expected or cand["comp_id"].upper() == expected):
                    match = cand
        elif scheme == "label":
            cand = next((r for r in rlist if (r["label_seq_id"] or r["seq_idx"]) == num), None)
            if cand is not None and (not expected or cand["comp_id"].upper() == expected):
                match = cand
        if match is None:
            missing.append(f"{ch}:{num}{icode}")
            continue

        mapped_count += 1
        f_pts = [pt for _an, pt in match["heavy_atoms"]]
        if not f_pts or not binder_pts:
            missing.append(f"{ch}:{num}{icode} (no heavy atoms)")
            continue
        best_sq = float("inf")
        for ax, ay, az in binder_pts:
            for bx, by, bz in f_pts:
                dx = ax - bx
                dy = ay - by
                dz = az - bz
                d2 = dx * dx + dy * dy + dz * dz
                if d2 < best_sq:
                    best_sq = d2
        raw_d = math.sqrt(best_sq)
        if not math.isfinite(raw_d):
            missing.append(f"{ch}:{num}{icode} (non-finite distance)")
            continue
        evaluable_count += 1
        if raw_d < threshold:
            violated_count += 1
        per_res.append({
            "chain": ch,
            "number": num,
            "comp_id": match["comp_id"],
            "min_heavy_distance_angstrom": raw_d,
            "cleared": raw_d >= threshold,
        })

    denom = {
        "requested_count": requested,
        "mapped_count": mapped_count,
        "evaluable_count": evaluable_count,
        "hit_count": violated_count,
        "unmapped_reasons": list(missing),
    }
    raw_min = min(row["min_heavy_distance_angstrom"] for row in per_res) if per_res else None
    return raw_min, per_res, missing, denom


# --------------------------------------------------------------------------- Main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--parent-cohort", default="")
    ap.add_argument("--parent-member-id", default="")
    ap.add_argument("--controls", required=True, type=Path)
    ap.add_argument("--binder-chain", required=True)
    ap.add_argument("--bond-min-angstrom", required=True, type=float)
    ap.add_argument("--bond-max-angstrom", required=True, type=float)
    ap.add_argument("--require-struct-conn", required=True)
    ap.add_argument("--min-clash-angstrom", required=True, type=float)
    ap.add_argument("--forbidden-clearance-angstrom", default=-1.0, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    cohort_id = f"stage1-{uuid.uuid4().hex}"
    require_conn = args.require_struct_conn.strip().lower() in ("true", "1", "yes")

    # 2. Load TargetSpec (v1 or v2), optional parent_cohort, and resolve frozen constraints (refuse bare conflicts!)
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    target_spec_sha = sha256_file(args.target_spec)
    if not args.structure.is_file():
        raise Refused("conformer_coordinates_missing: input coordinate file is unavailable")
    input_structure_sha256 = sha256_file(args.structure)
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(
            f"target_spec must declare schema 'gx.target_spec/1' or 'gx.target_spec/2', got {spec.get('schema')!r}"
        )
    parent_cohort, parent_cohort_path, parent_cohort_sha256 = load_optional_parent_cohort(
        args.parent_cohort, target_spec_sha
    )

    embedded_ec = spec.get("evaluation_criteria") if isinstance(spec.get("evaluation_criteria"), dict) else None
    ec_forb_thr = None
    if embedded_ec:
        ec_geom = (embedded_ec.get("dimensions") or {}).get("geometry") or {}
        if ec_geom.get("forbidden_clearance_angstrom") is not None:
            ec_forb_thr = float(ec_geom["forbidden_clearance_angstrom"])
    spec_forb_raw = spec.get("forbidden_clearance_angstrom")
    if (
        spec_forb_raw is not None
        and ec_forb_thr is not None
        and not math.isclose(float(spec_forb_raw), ec_forb_thr, rel_tol=0.0, abs_tol=1e-9)
    ):
        raise Refused(
            f"target_spec.forbidden_clearance_angstrom={spec_forb_raw} conflicts with "
            f"target_spec.evaluation_criteria.dimensions.geometry.forbidden_clearance_angstrom={ec_forb_thr}"
        )
    frozen_forb_thr = float(spec_forb_raw) if spec_forb_raw is not None else ec_forb_thr

    if not math.isfinite(args.forbidden_clearance_angstrom) or args.forbidden_clearance_angstrom == 0.0:
        raise Refused("forbidden_clearance_angstrom must be -1.0 (inherit) or a positive finite float")
    if args.forbidden_clearance_angstrom > 0.0:
        if frozen_forb_thr is not None and not math.isclose(
            args.forbidden_clearance_angstrom, frozen_forb_thr, rel_tol=0.0, abs_tol=1e-9
        ):
            raise Refused(
                f"Bare parameter forbidden_clearance_angstrom={args.forbidden_clearance_angstrom} conflicts with "
                f"frozen target_spec.forbidden_clearance_angstrom={frozen_forb_thr}"
            )
        effective_forb_thr = float(args.forbidden_clearance_angstrom)
    else:
        effective_forb_thr = float(frozen_forb_thr) if frozen_forb_thr is not None else 4.0

    chains, struct_conns, in_fmt = parse_structure(args.structure)
    binder_chain, target_chains = detect_binder_chain(chains, struct_conns, spec, args.binder_chain.strip())
    binder_residues = chains[binder_chain]
    chemistry = (spec.get("design_constraints") or {}).get("chemistry", "head_to_tail_amide")

    seq = "".join(r["aa1"] for r in binder_residues)
    canonical_seq = duval_least_rotation(seq) if chemistry == "head_to_tail_amide" else seq
    canonical_key = (
        f"head_tail:{canonical_seq}" if chemistry == "head_to_tail_amide" else f"{chemistry}:{canonical_seq}"
    )

    up_cand = match_upstream_candidate(parent_cohort, input_structure_sha256, canonical_key, args.parent_member_id)

    # 1. Self-calibrate on 4DJS, 7BOB, 6RLV first — refuse if ANY control fails!
    calibration = run_self_calibration(args.controls, args.bond_min_angstrom, args.bond_max_angstrom)
    controls_passed = sum(1 for row in calibration if row["passed"])
    if controls_passed != len(CONTROLS):
        raise Refused(
            f"Stage-1 self-calibration failed ({controls_passed}/{len(CONTROLS)} controls passed); "
            f"refusing to emit a verdict: {json.dumps(calibration)}"
        )

    # 3. Closure + _struct_conn check (raw finite float comparisons; zero laundering!)
    closure_info = inspect_closure(
        binder_residues, struct_conns, chemistry, args.bond_min_angstrom, args.bond_max_angstrom
    )
    declared_connections = int(closure_info["declared_connections"])
    native_conn_ids = list(closure_info.get("native_connection_ids") or [])
    gx_annotated_conn_ids = list(closure_info.get("gx_annotated_connection_ids") or [])
    bond_len = closure_info["bond_length_angstrom"]
    bond_ok = bool(closure_info["bond_length_in_range"])
    conn_ok = True if (chemistry == "linear" or not require_conn) else (declared_connections >= 1)

    # 3b. Chemical bonding geometry sanity checks (head-to-tail amide: OXT absent, angles, CA-CA collapse)
    chem_geom = evaluate_chemical_geometry(binder_residues, chemistry)
    chem_geom_ok = bool(chem_geom["passed"])

    # 4. Intra-ring heavy-atom steric clash check (raw finite float)
    clash_count, clash_examples = count_intra_ring_clashes(
        binder_residues, closure_info.get("closing_pair_indices"), args.min_clash_angstrom
    )
    clash_ok = (clash_count == 0)

    # 5. Physicochemical descriptors
    phys = physicochemical_props(binder_residues, chemistry, declared_connections)

    # 6. Forbidden-residue clearance check (raw finite float)
    min_forb_dist, per_forb, missing_forb, forb_denom = evaluate_forbidden_clearance(
        binder_residues, chains, binder_chain, target_chains, spec, effective_forb_thr
    )
    has_forbidden = bool(spec.get("forbidden_residues"))
    forb_violated = bool(has_forbidden and (forb_denom["hit_count"] > 0 or (min_forb_dist is not None and min_forb_dist < effective_forb_thr)))
    forb_unknown = bool(has_forbidden and not forb_violated and (missing_forb or forb_denom["evaluable_count"] < forb_denom["requested_count"] or min_forb_dist is None))
    if not has_forbidden:
        forb_ok = True
        forb_reason = "No forbidden residues declared on TargetSpec (N/A)"
    elif forb_violated:
        forb_ok = False
        forb_reason = (
            f"Raw min heavy-atom distance {min_forb_dist} A < {effective_forb_thr} A "
            f"({forb_denom['hit_count']}/{forb_denom['requested_count']} forbidden residue(s) violated)"
        )
    elif forb_unknown:
        forb_ok = False
        forb_reason = f"Declared forbidden residue(s) unmapped/unevaluable: {', '.join(missing_forb)}"
    else:
        forb_ok = True
        forb_reason = (
            f"Raw min heavy-atom distance {min_forb_dist} A >= {effective_forb_thr} A "
            f"across {forb_denom['evaluable_count']}/{forb_denom['requested_count']} forbidden residue(s)"
        )

    rejection_reasons: list[str] = []
    insufficient_evidence_reasons: list[str] = []
    if not conn_ok:
        rejection_reasons.append(
            f"0 matching _struct_conn links found for {chemistry}; endpoint proximity alone is not covalent closure"
        )
    if not bond_ok:
        rejection_reasons.append(
            f"Raw closure bond length {bond_len} A outside [{closure_info['accepted_range'][0]}, {closure_info['accepted_range'][1]}] A"
        )
    if not chem_geom_ok:
        rejection_reasons.extend(chem_geom["issues"])
    if not clash_ok:
        rejection_reasons.append(f"{clash_count} intra-ring non-adjacent heavy-atom clash(es) < {args.min_clash_angstrom} A")
    if forb_violated:
        rejection_reasons.append(forb_reason)
    if forb_unknown:
        insufficient_evidence_reasons.append(forb_reason)

    if rejection_reasons:
        geometry_verdict = "FAIL"
        overall_verdict = "REJECTED"
    elif insufficient_evidence_reasons:
        geometry_verdict = "UNKNOWN"
        overall_verdict = "INSUFFICIENT_EVIDENCE"
    else:
        geometry_verdict = "PASS"
        overall_verdict = "PROMOTABLE"

    passed_all = (overall_verdict == "PROMOTABLE")

    chem_geom_reason = (
        "Closing head-to-tail amide chemical geometry checks passed"
        if (chemistry == "head_to_tail_amide" and chem_geom_ok)
        else ("; ".join(chem_geom["issues"])[:600] if chem_geom["issues"] else f"Chemical geometry check N/A for {chemistry}")
    )
    filters = [
        {
            "filter": "struct_conn_declared",
            "passed": conn_ok,
            "capability": CAPABILITY,
            "measured": declared_connections,
            "threshold": 1 if (require_conn and chemistry != "linear") else 0,
            "reason": (
                f"{declared_connections} matching intra-asymmetric-unit _struct_conn link(s) found "
                f"(native={len(native_conn_ids)}, gx_annotated={len(gx_annotated_conn_ids)})"
                if conn_ok else
                f"0 matching _struct_conn links found for {chemistry}; endpoint proximity alone is not covalent closure"
            ),
        },
        {
            "filter": "closure_bond_length",
            "passed": bond_ok,
            "capability": CAPABILITY,
            "measured": bond_len,
            "threshold": f"[{closure_info['accepted_range'][0]}, {closure_info['accepted_range'][1]}] A",
            "reason": closure_info["reason"],
        },
        {
            "filter": "closing_chemical_geometry",
            "passed": chem_geom_ok,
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
            "filter": "intra_ring_steric_clash",
            "passed": clash_ok,
            "capability": CAPABILITY,
            "measured": clash_count,
            "threshold": 0,
            "reason": f"{clash_count} non-adjacent heavy-atom pair(s) < {args.min_clash_angstrom} A",
        },
        {
            "filter": "forbidden_region_clearance",
            "passed": forb_ok,
            "capability": CAPABILITY,
            "measured": min_forb_dist,
            "threshold": effective_forb_thr if has_forbidden else None,
            "reason": forb_reason,
        },
    ]

    # Copy passing-candidate.cif ONLY when overall_verdict == PROMOTABLE!
    # Preserve exact input bytes so SHA-256 & GX-annotation tags remain traceable to Stage 2.
    passing_path = out / "passing-candidate.cif"
    if passed_all:
        if args.structure.suffix.lower() == ".gz":
            with open_text(args.structure) as fh:
                passing_path.write_text(fh.read(), encoding="utf-8")
        else:
            shutil.copyfile(args.structure, passing_path)

    # Deterministic scores[] ordering so metric_specs JSON pointers are exact and schema-valid
    scores = [
        {
            "metric": "controls_passed",
            "value": int(controls_passed),
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {"controls_checked": len(CONTROLS)},
        },
        {
            "metric": "intra_ring_clash_count",
            "value": int(clash_count),
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": False,
            "scope": {"clash_cutoff_angstrom": float(args.min_clash_angstrom), "binder_chain": binder_chain},
        },
        {
            "metric": "min_forbidden_clearance_angstrom",
            "value": min_forb_dist,
            "unit": "angstrom",
            "capability": CAPABILITY,
            "higher_is_better": True,
            "scope": {
                "forbidden_count": len(spec.get("forbidden_residues") or []),
                "threshold_angstrom": float(effective_forb_thr),
            },
        },
        {
            "metric": "molecular_weight_da",
            "value": phys["molecular_weight_da"],
            "unit": "Da",
            "capability": CAPABILITY,
            "scope": {"chemistry": chemistry},
        },
        {
            "metric": "net_charge_ph74",
            "value": phys["net_charge_ph74"],
            "unit": "e",
            "capability": CAPABILITY,
            "scope": {"ph": 7.4, "chemistry": chemistry},
        },
        {
            "metric": "hydrophobic_fraction",
            "value": phys["hydrophobic_fraction"],
            "unit": "1",
            "capability": CAPABILITY,
            "scope": {"binder_chain": binder_chain},
        },
        {
            "metric": "unpaired_cysteine_count",
            "value": int(phys["unpaired_cysteine_count"]),
            "unit": "1",
            "capability": CAPABILITY,
            "higher_is_better": False,
            "scope": {"binder_chain": binder_chain},
        },
    ]

    closure_obj: dict[str, Any] = {
        "declared_connections": declared_connections,
        "bond_length_in_range": bond_ok,
        "accepted_range_angstrom": [float(closure_info["accepted_range"][0]), float(closure_info["accepted_range"][1])],
    }
    if bond_len is not None:
        closure_obj["bond_length_angstrom"] = float(bond_len)

    # Anti-laundering topology_evidence_v3: inherit from parent_cohort AND detect GX-tagged _struct_conn rows!
    inherited_from_upstream = up_cand is not None
    input_file_had_gx_annotation = len(gx_annotated_conn_ids) > 0

    if inherited_from_upstream:
        up_te = up_cand.get("topology_evidence") or {}
        up_rmc = up_te.get("raw_model_connectivity") or {}
        up_gx = up_te.get("gx_added_annotation") or {}
        up_lin = up_cand.get("evaluation_lineage") or {}
        up_raw_present = up_rmc.get("origin_raw_model_connectivity")
        if up_raw_present is None:
            up_raw_present = up_rmc.get("present")
        raw_conn_present = bool(up_raw_present) if up_raw_present is not None else (len(native_conn_ids) > 0)
        raw_conn_declared = int(up_rmc.get("declared_connections", 0 if not raw_conn_present else len(native_conn_ids)))
        raw_conn_ids = list(up_rmc.get("connection_ids") or [])
        origin_stage = up_rmc.get("origin_stage") or (parent_cohort.get("produced_by") or {}).get("capability")
        origin_raw_conn = raw_conn_present
        raw_struct_sha = up_rmc.get("raw_structure_sha256") or up_lin.get("raw_structure_sha256")
        annotated_struct_sha = (
            up_rmc.get("annotated_structure_sha256")
            or up_lin.get("annotated_structure_sha256")
            or (input_structure_sha256 if (input_file_had_gx_annotation or up_gx.get("appended")) else None)
        )
        upstream_gx_appended = bool(up_gx.get("appended"))
        gx_origin_stage = up_gx.get("origin_stage") or (
            (parent_cohort.get("produced_by") or {}).get("capability") if upstream_gx_appended else None
        )
        gx_marker = up_gx.get("annotation_marker")
        member_id = up_cand["member_id"]
        if not gx_annotated_conn_ids and up_rmc.get("gx_annotated_connection_ids"):
            gx_annotated_conn_ids = list(up_rmc.get("gx_annotated_connection_ids") or [])
    else:
        raw_conn_present = False if (input_file_had_gx_annotation and len(native_conn_ids) == 0) else (len(native_conn_ids) > 0)
        raw_conn_declared = len(native_conn_ids)
        raw_conn_ids = list(native_conn_ids)
        origin_stage = None
        origin_raw_conn = raw_conn_present
        raw_struct_sha = None if input_file_had_gx_annotation else input_structure_sha256
        annotated_struct_sha = input_structure_sha256 if input_file_had_gx_annotation else None
        upstream_gx_appended = False
        gx_origin_stage = "upstream_gx_annotated_cif" if input_file_had_gx_annotation else None
        gx_marker = GX_ANNOTATION_MARKER if input_file_had_gx_annotation else None
        member_id = "stage1-000"

    gx_annotation_appended = bool(upstream_gx_appended or input_file_had_gx_annotation)
    if gx_annotation_appended and not gx_marker:
        gx_marker = GX_ANNOTATION_MARKER
    if inherited_from_upstream and gx_annotation_appended:
        gx_reason = (
            f"Upstream GX-appended _struct_conn annotation (origin_stage={gx_origin_stage}) preserved without "
            "laundering into raw_model_connectivity; Stage-1 filter is read-only and never counts GX annotation "
            "as independent model evidence"
        )
    elif input_file_had_gx_annotation:
        gx_reason = (
            f"Input mmCIF carries GX-tagged _struct_conn annotation ({gx_annotated_conn_ids}, {GX_ANNOTATION_MARKER}); "
            "preserved as gx_added_annotation without laundering into raw_model_connectivity; never counts as "
            "independent model evidence"
        )
    else:
        gx_reason = "Stage-1 deterministic filter is read-only and never appends _struct_conn"

    eval_id = make_evaluation_id(
        capability=CAPABILITY,
        cohort_id=cohort_id,
        canonical_entity_key=canonical_key,
        member_id=member_id,
        input_structure_sha256=input_structure_sha256,
        target_spec_sha256=target_spec_sha,
        parent_cohort_sha256=parent_cohort_sha256,
        raw_structure_sha256=raw_struct_sha,
        annotated_structure_sha256=annotated_struct_sha,
    )
    evaluation_lineage = {
        "parent_match_type": "exact_structure_sha256" if up_cand is not None else "standalone",
        "parent_match_evidence": parent_match_evidence(up_cand, input_structure_sha256),
        "conformer_structure_sha256": input_structure_sha256,
        "evaluation_id": eval_id,
        "stage": "stage1_filter",
        "canonical_entity_key": canonical_key,
        "member_id": member_id,
        "input_structure_sha256": input_structure_sha256,
        "target_spec_sha256": target_spec_sha,
        "parent_cohort_artifact_ref": parent_cohort_path.name if parent_cohort_path is not None else None,
        "parent_cohort_sha256": parent_cohort_sha256,
        "evaluation_criteria_sha256": None,
        "raw_structure_sha256": raw_struct_sha,
        "annotated_structure_sha256": annotated_struct_sha,
    }

    topology_evidence = {
        "input_closure_requirement": {
            "chemistry": chemistry,
            "cyclic_requested": chemistry != "linear",
            "source": "target_spec.design_constraints.chemistry",
            "details": f"require_struct_conn={require_conn}",
        },
        "raw_model_connectivity": {
            "present": raw_conn_present,
            "declared_connections": raw_conn_declared,
            "connection_ids": raw_conn_ids,
            "inspected_before_gx_annotation": True,
            "source_artifact": args.structure.name,
            "origin_stage": origin_stage,
            "origin_raw_model_connectivity": origin_raw_conn,
            "raw_structure_sha256": raw_struct_sha,
            "annotated_structure_sha256": annotated_struct_sha,
            "inherited_from_upstream_cohort": inherited_from_upstream,
            "input_file_had_gx_annotation": input_file_had_gx_annotation,
            "gx_annotated_connection_ids": gx_annotated_conn_ids,
        },
        "gx_added_annotation": {
            "appended": gx_annotation_appended,
            "counts_as_independent_evidence": False,
            "origin_stage": gx_origin_stage,
            "annotation_marker": gx_marker,
            "reason": gx_reason,
        },
        "coordinate_measured_closure": {
            "atom_pair": closure_info.get("atom_pair"),
            "raw_bond_length_angstrom": bond_len,
            "accepted_range_angstrom": [float(closure_info["accepted_range"][0]), float(closure_info["accepted_range"][1])] if chemistry != "linear" else None,
            "in_range": bond_ok,
            "chemical_geometry_checks": chem_geom,
        },
    }

    mapping_denominators = {
        "site_contact": {
            "requested_count": len(spec.get("hotspot_residues") or []),
            "mapped_count": 0,
            "evaluable_count": 0,
            "hit_count": 0,
            "unmapped_reasons": ["Site contact is evaluated in Stage-3 orthogonal co-folding, not Stage-1 geometry"],
        },
        "forbidden_clearance": forb_denom,
        "pose_alignment": {
            "requested_count": 0,
            "mapped_count": 0,
            "evaluable_count": 0,
            "hit_count": 0,
            "unmapped_reasons": ["Pose alignment is evaluated in Stage-3 orthogonal co-folding, not Stage-1 geometry"],
        },
    }

    raw_measurements = {
        "closure_bond_length_angstrom": bond_len,
        "min_forbidden_clearance_angstrom": min_forb_dist,
        "hotspot_coverage_fraction": None,
        "complex_binder_pose_rmsd_angstrom": None,
        "binder_backbone_rmsd_angstrom": None,
    }

    verdicts = {
        "geometry_verdict": geometry_verdict,
        "site_contact_verdict": "N/A",
        "pose_preservation_verdict": "N/A",
        "confidence_gate_verdict": "N/A",
        "overall_verdict": overall_verdict,
        "passed_all": passed_all,
        "applicable_scope": "stage1_geometry",
        "required_dimensions": ["geometry"],
        "rejection_reasons": rejection_reasons,
        "insufficient_evidence_reasons": insufficient_evidence_reasons,
        "criteria_provenance": {
            "criteria_version": embedded_ec.get("criteria_version") if embedded_ec else None,
            "frozen_at_goal_version": embedded_ec.get("frozen_at_goal_version") if embedded_ec else None,
            "frozen_at_branch_revision": embedded_ec.get("frozen_at_branch_revision") if embedded_ec else None,
            "target_spec_sha256": target_spec_sha,
            "criteria_source": "target_spec.evaluation_criteria" if embedded_ec else "target_spec",
            "hotspot_origin": spec.get("hotspot_origin"),
            "confidence_gates_applied": False,
        },
    }

    struct_sha = sha256_file(passing_path) if passed_all else input_structure_sha256
    if passed_all and struct_sha != input_structure_sha256:
        # The published CIF is uncompressed. Record the identity of those output bytes
        # while topology_evidence retains the incoming artifact's original provenance.
        if input_file_had_gx_annotation:
            evaluation_lineage["annotated_structure_sha256"] = struct_sha
        else:
            evaluation_lineage["raw_structure_sha256"] = struct_sha
    struct_ref = "passing-candidate.cif" if passed_all else args.structure.name
    struct_fmt = "mmcif" if passed_all else in_fmt

    d_aa_residues = [
        {"auth_seq_id": r["auth_seq_id"], "comp_id": r["comp_id"], "aa1": r["aa1"]}
        for r in binder_residues if r["is_d_aa"]
    ]

    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": cohort_id,
        "target_id": str(spec.get("target_id") or args.structure.stem),
        "produced_by": {
            "capability": CAPABILITY,
            "env_id": ENV_ID,
            "model_identity": {
                "controls_checked": len(CONTROLS),
                "controls_passed": controls_passed,
                "require_struct_conn": require_conn,
                "bond_min_angstrom": float(args.bond_min_angstrom),
                "bond_max_angstrom": float(args.bond_max_angstrom),
                "min_clash_angstrom": float(args.min_clash_angstrom),
                "forbidden_clearance_angstrom": float(effective_forb_thr),
                "binder_chain": binder_chain,
                "d_amino_acid_count": len(d_aa_residues),
                "inherited_from_upstream_cohort": inherited_from_upstream,
            },
            "randomness": {"mode": "deterministic", "seed": None},
        },
        "candidates": [
            {
                "candidate_id": member_id,
                "member_id": member_id,
                "evaluation_id": eval_id,
                "chemistry": chemistry,
                "sequence": seq,
                "length": len(seq),
                "canonical_entity_key": canonical_key,
                "evaluation_lineage": evaluation_lineage,
                "closure": closure_obj,
                "topology_evidence": topology_evidence,
                "verdicts": verdicts,
                "mapping_denominators": mapping_denominators,
                "raw_measurements": raw_measurements,
                "structure": {
                    "artifact_ref": struct_ref,
                    "format": struct_fmt,
                    "sha256": struct_sha,
                },
                "provenance_routes": [
                    {
                        "stage": "biophysical_filter",
                        "capability": CAPABILITY,
                        "note": f"Self-calibrated ({controls_passed}/{len(CONTROLS)}); overall_verdict={overall_verdict}",
                    }
                ],
                "scores": scores,
                "filters": filters,
            }
        ],
        "denominators": {
            "generated": 1,
            "distinct_entities": 1,
            "evaluated": 1,
            "passed": 1 if passed_all else 0,
            "promotable": 1 if overall_verdict == "PROMOTABLE" else 0,
            "rejected": 1 if overall_verdict == "REJECTED" else 0,
            "insufficient_evidence": 1 if overall_verdict == "INSUFFICIENT_EVIDENCE" else 0,
            "interface_passed": 0,
            "stage_counts": [
                {"stage": "biophysical_filter", "entered": 1, "survived": 1 if passed_all else 0}
            ],
        },
        "limitations": (
            "Stage-1 deterministic QC validates explicit _struct_conn closure without laundering GX-appended "
            "annotations into raw_model_connectivity, closing bond separation, closing chemical geometry "
            "(OXT absence, peptide angles, CA-CA distance), intra-ring heavy-atom clashes, cyclic "
            "physicochemical properties, and forbidden-region clearance on static coordinates using raw "
            "unrounded finite floats. Passing Stage-1 does not establish site contact, pose preservation, "
            "conformational stability, binding affinity, membrane permeability, or wet-lab bioactivity."
        ),
    }

    qc_report = {
        "schema": "gx.macrocycle-stage1-qc/4",
        "capability": CAPABILITY,
        "evaluation_id": eval_id,
        "evaluation_lineage": evaluation_lineage,
        "target_id": cohort["target_id"],
        "input_structure": args.structure.name,
        "input_sha256": input_structure_sha256,
        "passed": passed_all,
        "overall_verdict": overall_verdict,
        "verdicts": verdicts,
        "topology_evidence": topology_evidence,
        "chemical_geometry_checks": chem_geom,
        "mapping_denominators": mapping_denominators,
        "raw_measurements": raw_measurements,
        "passing_candidate_written": passed_all,
        "binder_chain": binder_chain,
        "target_chains": target_chains,
        "chemistry": chemistry,
        "sequence": seq,
        "canonical_entity_key": canonical_key,
        "d_amino_acids": d_aa_residues,
        "self_calibration": calibration,
        "closure": closure_info,
        "intra_ring_clash_count": clash_count,
        "clash_examples": clash_examples,
        "physicochemical": phys,
        "forbidden_clearance": {
            "threshold_angstrom": float(effective_forb_thr),
            "min_distance_angstrom": min_forb_dist,
            "missing_forbidden_residues": missing_forb,
            "per_residue": per_forb,
        },
        "filters": filters,
    }

    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "stage1-qc.json").write_text(json.dumps(qc_report, indent=2) + "\n", encoding="utf-8")

    print(json.dumps({
        "controls_passed": controls_passed,
        "passed": passed_all,
        "overall_verdict": overall_verdict,
        "geometry_verdict": geometry_verdict,
        "declared_connections": declared_connections,
        "closure_bond_angstrom": bond_len,
        "intra_ring_clash_count": clash_count,
        "min_forbidden_clearance_angstrom": min_forb_dist,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
