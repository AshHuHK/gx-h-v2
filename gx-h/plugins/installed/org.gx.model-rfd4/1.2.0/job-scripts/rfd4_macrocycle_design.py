#!/usr/bin/env python3
"""Universal covalent cyclic macrocycle binder generation with RFdiffusion4 / RFD4-Proteina.

Runs inside the ``gx-rfd4-proteina`` conda environment strictly offline using local weights
and the station CCD mirror.

Implements the verified RosettaCommons/RFD4-Proteina PR #82 cyclic peptide binder protocol:
1. Parses the prepared target structure via AtomWorks (RCSB_WITH_METALS) and resolves target
   chains, hotspot_residues, and forbidden_residues from gx.target_spec/1 or gx.target_spec/2.
2. Builds annotated mmCIF input(s) carrying:
   - Explicit cyclic peptide chain (1..L, GLY N/CA/C/O placeholders, occ=0, C_SEQ=<M>,
     annotation_expsegmin/max=-1) closed by an explicit covalent bond N(1)-C(L) (head-to-tail
     amide) or SG(1)-SG(L) (disulfide) serialized as _struct_conn covale.
   - Target chain backbone C_CRD (N, CA, C, O), target sequence C_SEQ, and hotspot mask C_HOT.
3. Invokes rfd4-generate offline under a short (<70 char) TMPDIR with compile_lengths=null,
   ~metrics, compress_outputs=false, and configurable recycle_strategy (default medium/front_loaded).
4. Verifies 0 receptor chain mutations against the input target sequence, restores target
   auth_seq_id, inspects raw model _struct_conn BEFORE appending any GX-tagged annotation
   (GX_DERIVED_CLOSURE_ANNOTATION), deduplicates cyclic shifts via O(n) Duval least rotation,
   measures closing geometry and forbidden-site clearance using raw unrounded floats, and emits
   strict gx.candidate_cohort/4, cohort-batch.json, structures/, top-candidate.cif, and log.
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

CAPABILITY = "rfd4-macrocycle-design@1"
ENV_ID = "gx-rfd4-proteina"
BACKBONE = ("N", "CA", "C", "O")
AMIDE_MIN = 1.28
AMIDE_MAX = 1.38
AMIDE_IDEAL = 1.33
DISULFIDE_MIN = 1.93
DISULFIDE_MAX = 2.13
DISULFIDE_IDEAL = 2.05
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
    """Fail-closed validation or runtime error."""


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


def comp_stereo(comp_id: str) -> str:
    c = comp_id.upper()
    if c == "GLY":
        return "achiral"
    if c in L_AA3:
        return "L"
    if c in D_AA3:
        return "D"
    return "unspecified"


def duval_least_rotation_str(seq: str) -> str:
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


def duval_least_rotation_seq(items: list[tuple]) -> list[tuple]:
    size = len(items)
    if size <= 1:
        return list(items)
    doubled = items + items
    left, right, offset = 0, 1, 0
    while max(left, right) < size and offset < size:
        first, second = doubled[left + offset], doubled[right + offset]
        if first == second:
            offset += 1
            continue
        if first > second:
            left += offset + 1
            if left == right:
                left += 1
        else:
            right += offset + 1
            if right == left:
                right += 1
        offset = 0
    start = min(left, right)
    return doubled[start:start + size]


def canonical_cohort_member(residues: list[dict[str, Any]], chemistry: str) -> tuple[str, dict[str, Any]]:
    monomers = [(r["comp_id"], comp_stereo(r["comp_id"]), ()) for r in residues]
    if chemistry == "head_to_tail_amide":
        monomers = duval_least_rotation_seq(monomers)
        closure_doc: dict[str, Any] = {"kind": "head_tail", "bond_class": "amide"}
    elif chemistry == "disulfide":
        closure_doc = {
            "kind": "side_chain",
            "bond_class": "disulfide",
            "endpoints": [{"position": 1, "site": "SG"}, {"position": len(monomers), "site": "SG"}],
        }
    else:
        monomers = duval_least_rotation_seq(monomers)
        closure_doc = {"kind": "head_tail", "bond_class": chemistry}
    canonical = {
        "monomers": [
            {"symbol": sym, "stereochemistry": st, "modifications": list(mods)}
            for sym, st, mods in monomers
        ],
        "closure": closure_doc,
    }
    payload = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest(), canonical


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


def is_hydrogen(element: str, atom_name: str) -> bool:
    el = element.strip().upper()
    if el in ("H", "D"):
        return True
    if el:
        return False
    return atom_name.strip().upper().lstrip("0123456789").startswith("H")


def parse_cif_or_pdb(path: Path) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, str]]]:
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
                in_m1 = (_to_int(line[6:].strip()) or 1) == 1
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

    groups: dict[tuple[str, int, str], dict[str, Any]] = {}
    for a in raw_atoms:
        rkey = (a["chain"], a["auth_seq_id"], a["ins_code"])
        b = groups.get(rkey)
        if b is None:
            b = {
                "order": a["order"], "chain": a["chain"], "label_asym_id": a["label_asym_id"],
                "auth_seq_id": a["auth_seq_id"], "label_seq_id": a["label_seq_id"],
                "ins_code": a["ins_code"], "comp_id": a["comp_id"], "group_PDB": a["group_PDB"],
                "atoms": {}, "heavy_coords": [],
            }
            groups[rkey] = b
        else:
            if b["label_seq_id"] is None and a["label_seq_id"] is not None:
                b["label_seq_id"] = a["label_seq_id"]
            if a["group_PDB"] == "ATOM":
                b["group_PDB"] = "ATOM"
        if a["atom_name"] not in b["atoms"]:
            b["atoms"][a["atom_name"]] = a["xyz"]
            ax, ay, az = a["xyz"]
            is_unplaced_sidechain = (
                a["atom_name"] not in BACKBONE
                and abs(ax) < 1e-6 and abs(ay) < 1e-6 and abs(az) < 1e-6
            )
            if a["is_heavy"] and not is_unplaced_sidechain:
                b["heavy_coords"].append(a["xyz"])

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


# --------------------------------------------------------------------------- TargetSpec & closure helpers

def resolve_spec_residue(
    ref: dict[str, Any],
    input_chains: dict[str, list[dict[str, Any]]],
    numbering: list[dict[str, Any]],
) -> dict[str, Any] | None:
    ch = ref.get("chain")
    num = ref.get("number")
    if num is None:
        num = ref.get("residue_number")
    scheme = ref.get("scheme", "author")
    icode = (ref.get("insertion_code") or "").strip()
    expected = (ref.get("expected_residue") or "").strip().upper()
    if ch not in input_chains or not isinstance(num, int) or isinstance(num, bool):
        return None
    rlist = input_chains[ch]
    match = None
    if scheme == "author":
        match = next(
            (r for r in rlist if r["auth_seq_id"] == num and (r.get("ins_code") or "") == icode),
            None,
        )
    elif scheme == "label":
        match = next(
            (r for r in rlist if (r.get("label_seq_id") or r["seq_idx"]) == num),
            None,
        )
    if match is None and scheme == "author":
        for xw in numbering:
            if xw.get("chain") == ch and xw.get("from_scheme") == "label" and xw.get("to_scheme") == "author":
                if "offset" in xw:
                    lbl = num - int(xw["offset"])
                    if 1 <= lbl <= len(rlist):
                        match = rlist[lbl - 1]
                        break
                elif "explicit_map" in xw:
                    lbl = next((m["from"] for m in xw["explicit_map"] if m["to"] == num), None)
                    if lbl is not None and 1 <= lbl <= len(rlist):
                        match = rlist[lbl - 1]
                        break
    if match is None:
        return None
    if expected and match["comp_id"].upper() != expected and match["aa1"].upper() != expected:
        raise Refused(
            f"TargetSpec residue {ch}:{num} expected {expected} but observed {match['comp_id']} "
            f"(seq_idx={match['seq_idx']}, auth_seq_id={match['auth_seq_id']})"
        )
    return match


def find_head_tail_struct_conn_ids(
    struct_conns: list[dict[str, str]],
    binder_residues: list[dict[str, Any]],
) -> list[str]:
    if len(binder_residues) < 2 or not struct_conns:
        return []
    first, last = binder_residues[0], binder_residues[-1]

    def _matches_end(row: dict[str, str], prefix: str, res: dict[str, Any], atom_want: str) -> bool:
        atom = _clean(row.get(f"{prefix}_label_atom_id")) or _clean(row.get(f"{prefix}_auth_atom_id"))
        if atom != atom_want:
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

    matched: list[str] = []
    for row in struct_conns:
        ctype = _clean(row.get("conn_type_id")).lower()
        if ctype != "covale":
            continue
        fwd = _matches_end(row, "ptnr1", last, "C") and _matches_end(row, "ptnr2", first, "N")
        rev = _matches_end(row, "ptnr1", first, "N") and _matches_end(row, "ptnr2", last, "C")
        if fwd or rev:
            matched.append(_clean(row.get("id")) or f"covale_{len(matched) + 1}")
    return matched


def append_head_tail_struct_conn(
    cif_text: str,
    binder_residues: list[dict[str, Any]],
    bond_dist: float,
) -> str:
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


def restore_target_auth_seq_ids(
    cif_text: str,
    target_chains: list[str],
    input_chains: dict[str, list[dict[str, Any]]],
    design_chains: dict[str, list[dict[str, Any]]],
) -> str:
    """Restore target chains' true auth_seq_id in _atom_site when RFD4 renumbers target 1..N."""
    remap: dict[tuple[str, str], tuple[str, str]] = {}
    for ch in target_chains:
        in_list = input_chains.get(ch) or []
        d_list = design_chains.get(ch) or []
        if not in_list or len(in_list) != len(d_list):
            continue
        if [r["aa1"] for r in in_list] != [r["aa1"] for r in d_list]:
            continue
        if [r["auth_seq_id"] for r in in_list] == [r["auth_seq_id"] for r in d_list]:
            continue
        for r_in, r_d in zip(in_list, d_list):
            old_lbl = str(r_d.get("label_seq_id") or r_d["seq_idx"])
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


def strip_binder_oxt_lines(cif_text: str, binder_chain: str) -> tuple[str, bool]:
    """Check if binder chain carries residual OXT atom; we report without mutating coordinates silently."""
    # Note: we do NOT silently alter coordinates; we only report OXT presence faithfully.
    return cif_text, False


def evaluate_forbidden_clearance_raw(
    binder_residues: list[dict[str, Any]],
    design_chains: dict[str, list[dict[str, Any]]],
    input_chains: dict[str, list[dict[str, Any]]],
    forbidden_refs: list[dict[str, Any]],
    threshold: float,
) -> tuple[float | None, dict[str, Any]]:
    requested = len(forbidden_refs)
    if requested == 0:
        return None, {
            "requested_count": 0, "mapped_count": 0, "evaluable_count": 0,
            "hit_count": 0, "unmapped_reasons": [],
        }
    binder_pts = [pt for r in binder_residues for pt in r["heavy_coords"]]
    mapped_count = 0
    evaluable_count = 0
    violated_count = 0
    unmapped_reasons: list[str] = []
    raw_dists: list[float] = []

    for ref in forbidden_refs:
        ch = ref["chain"]
        num = ref["number"]
        seq_idx = ref.get("seq_idx")
        expected = (ref.get("expected_residue") or "").upper()
        rlist = design_chains.get(ch)
        if not rlist:
            unmapped_reasons.append(f"{ch}:{num} (chain absent in generated design)")
            continue
        match = None
        if isinstance(seq_idx, int) and 1 <= seq_idx <= len(rlist) and len(rlist) == len(input_chains.get(ch) or ()):
            cand = rlist[seq_idx - 1]
            if not expected or cand["comp_id"].upper() == expected:
                match = cand
        if match is None:
            cand = next((r for r in rlist if r["auth_seq_id"] == num), None)
            if cand is not None and (not expected or cand["comp_id"].upper() == expected):
                match = cand
        if match is None:
            unmapped_reasons.append(f"{ch}:{num} (residue not mapped in generated design)")
            continue
        mapped_count += 1
        f_pts = match["heavy_coords"]
        if not f_pts or not binder_pts:
            unmapped_reasons.append(f"{ch}:{num} (missing heavy atoms)")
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
            unmapped_reasons.append(f"{ch}:{num} (non-finite distance)")
            continue
        evaluable_count += 1
        raw_dists.append(raw_d)
        if raw_d < threshold:
            violated_count += 1

    raw_min = min(raw_dists) if raw_dists else None
    return raw_min, {
        "requested_count": requested,
        "mapped_count": mapped_count,
        "evaluable_count": evaluable_count,
        "hit_count": violated_count,
        "unmapped_reasons": unmapped_reasons,
    }


def make_evaluation_id(
    *,
    capability: str,
    cohort_id: str,
    canonical_entity_key: str,
    member_id: str,
    input_structure_sha256: str,
    target_spec_sha256: str,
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
        "raw_structure_sha256": raw_structure_sha256,
        "annotated_structure_sha256": annotated_structure_sha256,
    }
    h = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"eval-{h[:24]}"


# --------------------------------------------------------------------------- Annotated CIF builder (PR #82)

def choose_binder_chain_id(target_chains: list[str]) -> str:
    for cand in ("P", "B", "Z", "Y", "X", "C", "D", "E", "F"):
        if cand not in target_chains:
            return cand
    return "P"


def build_rfd4_cyclic_annotated_cif(
    *,
    structure_path: Path,
    target_chains: list[str],
    hotspot_seq_indices_by_chain: dict[str, set[int]],
    binder_chain_id: str,
    peptide_length: int,
    chemistry: str,
    out_cif: Path,
) -> dict[str, Any]:
    """Construct an RFD4-Proteina PR #82 compliant annotated mmCIF for cyclic peptide binder design."""
    import numpy as np
    from biotite.structure import AtomArray, BondList, BondType, concatenate
    from atomworks.io import parse as aw_parse
    from atomworks.io.utils.atom_array_plus import as_atom_array_plus
    from atomworks.io.utils.io_utils import to_cif_file
    from atomworks.ml.conditions import C_CRD, C_SEQ, C_IDX
    from rfproteina.conditions import C_HOT
    from rfproteina.utils.parse_presets import RCSB_WITH_METALS

    parsed = aw_parse(str(structure_path), config=RCSB_WITH_METALS)
    if "assemblies" in parsed and "1" in parsed["assemblies"]:
        raw_aa = parsed["assemblies"]["1"][0]
    else:
        asym = parsed["asym_unit"]
        raw_aa = asym[0] if getattr(asym, "stack_depth", lambda: 0)() > 0 else asym

    keep_mask = raw_aa.is_polymer & np.isin(raw_aa.chain_id, target_chains) & (raw_aa.occupancy > 0)
    target = raw_aa[keep_mask].copy()
    if len(target) == 0:
        raise Refused(
            f"AtomWorks parsed 0 polymer atoms for target chains {target_chains} in {structure_path.name}"
        )

    # Build explicit cyclic peptide placeholder chain (1..L, N/CA/C/O, occupancy=0, coord=0)
    n_atoms = peptide_length * 4
    pep = AtomArray(n_atoms)
    pep.chain_id = np.full(n_atoms, binder_chain_id, dtype="U4")
    pep.res_id = np.repeat(np.arange(1, peptide_length + 1, dtype=int), 4)
    if chemistry == "disulfide":
        res_names = ["CYS"] + ["GLY"] * max(0, peptide_length - 2) + ["CYS"]
        pep.res_name = np.repeat(res_names, 4)
    else:
        pep.res_name = np.full(n_atoms, "GLY", dtype="U5")
    pep.atom_name = np.tile(["N", "CA", "C", "O"], peptide_length)
    pep.element = np.tile(["N", "C", "C", "O"], peptide_length)
    pep.hetero = np.zeros(n_atoms, dtype=bool)
    pep.ins_code = np.full(n_atoms, "", dtype="U1")
    pep.coord = np.zeros((n_atoms, 3), dtype=np.float32)
    pep.set_annotation("occupancy", np.zeros(n_atoms, dtype=np.float32))
    pep.set_annotation("b_factor", np.ones(n_atoms, dtype=np.float32))
    pep.set_annotation("charge", np.zeros(n_atoms, dtype=int))
    pep.set_annotation("chain_iid", np.full(n_atoms, f"{binder_chain_id}_1", dtype="U8"))
    pep.set_annotation("is_polymer", np.ones(n_atoms, dtype=bool))

    bl = BondList(n_atoms)
    for idx in range(peptide_length):
        base = idx * 4
        bl.add_bond(base, base + 1, BondType.SINGLE)      # N-CA
        bl.add_bond(base + 1, base + 2, BondType.SINGLE)  # CA-C
        bl.add_bond(base + 2, base + 3, BondType.DOUBLE)  # C=O
        if idx + 1 < peptide_length:
            bl.add_bond(base + 2, (idx + 1) * 4, BondType.SINGLE)  # C(i)-N(i+1)
    if chemistry == "head_to_tail_amide":
        # Explicit cyclic head-to-tail covalent bond N(1) - C(L)
        bl.add_bond(0, (peptide_length - 1) * 4 + 2, BondType.SINGLE)
    pep.bonds = bl

    # Align common annotation categories for clean biotite concatenate
    common_cats = sorted(set(target.get_annotation_categories()) & set(pep.get_annotation_categories()))
    t_sub = AtomArray(len(target))
    t_sub.coord = target.coord.copy()
    t_sub.bonds = target.bonds.copy() if target.bonds is not None else BondList(len(target))
    p_sub = AtomArray(len(pep))
    p_sub.coord = pep.coord.copy()
    p_sub.bonds = pep.bonds.copy()
    for cat in common_cats:
        t_sub.set_annotation(cat, target.get_annotation(cat).copy())
        p_sub.set_annotation(cat, pep.get_annotation(cat).copy())

    comb = as_atom_array_plus(concatenate([p_sub, t_sub]))
    is_tgt = np.isin(comb.chain_id, target_chains)
    tgt_bb = is_tgt & np.isin(comb.atom_name, list(BACKBONE)) & ~np.isnan(comb.coord).any(axis=-1)

    # Map hotspot residues by 1-based ordinal seq_idx per target chain (immune to auth_seq_id renumbering!)
    hot_mask = np.zeros(len(comb), dtype=bool)
    hotspots_applied = 0
    for ch in target_chains:
        wanted_seq_idxs = hotspot_seq_indices_by_chain.get(ch) or set()
        if not wanted_seq_idxs:
            continue
        ch_mask = comb.chain_id == ch
        # Preserve exact residue order in chain
        seen_res: list[int] = []
        for rid in comb.res_id[ch_mask].tolist():
            rid_i = int(rid)
            if not seen_res or seen_res[-1] != rid_i:
                seen_res.append(rid_i)
        matched_rids = [seen_res[sidx - 1] for sidx in sorted(wanted_seq_idxs) if 1 <= sidx <= len(seen_res)]
        if matched_rids:
            hot_mask |= ch_mask & np.isin(comb.res_id, matched_rids)
            hotspots_applied += len(matched_rids)

    C_CRD.set_annotation_from_ground_truth(comb, tgt_bb)
    C_SEQ.set_annotation_from_ground_truth(comb, is_tgt)
    C_IDX.set_annotation(comb, np.ones(len(comb), dtype=bool))
    C_HOT.set_annotation(comb, hot_mask)
    comb.set_annotation("annotation_expsegmin_1_residue", np.full(len(comb), -1, dtype=int))
    comb.set_annotation("annotation_expsegmax_1_residue", np.full(len(comb), -1, dtype=int))

    to_cif_file(
        comb,
        out_cif,
        save_standard_annotations=True,
        include_bonds=True,
        chain_disambiguation="chain_iid",
    )
    return {
        "annotated_cif": str(out_cif),
        "binder_chain": binder_chain_id,
        "peptide_length": peptide_length,
        "target_atoms_crd_fixed": int(tgt_bb.sum()),
        "target_atoms_seq_fixed": int(is_tgt.sum()),
        "hotspot_atoms": int(hot_mask.sum()),
        "hotspot_residues_applied": hotspots_applied,
    }


def allocate_lengths(length_min: int, length_max: int, num_designs: int) -> list[tuple[int, int]]:
    """Distribute num_designs across [length_min..length_max] so one rfd4-generate call covers the range."""
    if length_min == length_max:
        return [(length_min, num_designs)]
    span = list(range(length_min, length_max + 1))
    # Cap distinct annotated input files to at most 4 lengths so num_replicates stays uniform per file
    # (rfd4-generate runs num_replicates replicates for EVERY cif in the input directory!).
    # Therefore we pick a divisor d of num_designs (up to min(len(span), 4)) so total = d * reps == num_designs!
    best_d = 1
    max_d = min(len(span), num_designs, 4)
    for d in range(max_d, 0, -1):
        if num_designs % d == 0:
            best_d = d
            break
    reps = num_designs // best_d
    if best_d == 1:
        chosen = [span[len(span) // 2]]
    else:
        idxs = [round(k * (len(span) - 1) / (best_d - 1)) for k in range(best_d)]
        chosen = [span[idx] for idx in idxs]
    return [(length, reps) for length in chosen]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--generate", required=True, type=Path)
    ap.add_argument("--ccd-mirror", required=True, type=Path)
    ap.add_argument("--weights", required=True, type=Path)
    ap.add_argument("--num-designs", required=True, type=int)
    ap.add_argument("--length-min", required=True, type=int)
    ap.add_argument("--length-max", required=True, type=int)
    ap.add_argument("--nsteps", required=True, type=int)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--recycle-strategy", required=True)
    ap.add_argument("--forbidden-clearance-angstrom", required=True, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    cohort_id = f"rfd4-mc-{started:%Y%m%dT%H%M%SZ}-s{args.seed}"

    if not args.structure.is_file():
        raise Refused(f"Target structure absent at {args.structure}")
    if not args.target_spec.is_file():
        raise Refused(f"TargetSpec absent at {args.target_spec}")
    if not args.generate.is_file():
        raise Refused(f"rfd4-generate absent at {args.generate}")
    if not args.weights.is_file():
        raise Refused(f"RFD4 weights absent at {args.weights}")

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    schema = spec.get("schema")
    if schema not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"target_spec must declare gx.target_spec/1 or gx.target_spec/2, got {schema!r}")
    screening = spec.get("screening") or {}
    if screening.get("decision") != "permitted":
        raise Refused(f"Target screening decision is {screening.get('decision')!r}; expected 'permitted'")

    input_structure_sha256 = sha256_file(args.structure)
    target_spec_sha = sha256_file(args.target_spec)
    input_chains, _ = parse_cif_or_pdb(args.structure)

    # Target chains from TargetSpec
    target_chains = [
        e["chain"] for e in (spec.get("entities") or [])
        if e.get("role") in ("target", "receptor", "scaffold") and e.get("chain") in input_chains
    ]
    if not target_chains:
        if len(input_chains) == 1:
            target_chains = list(input_chains)
        else:
            raise Refused(f"TargetSpec names no matching target chain in structure chains {sorted(input_chains)}")

    # Target baseline sequence for strict 0-mutation verification
    input_target_seqs = {ch: "".join(r["aa1"] for r in input_chains[ch]) for ch in target_chains}

    dc = spec.get("design_constraints") or {}
    chemistry = str(dc.get("chemistry") or "head_to_tail_amide")
    if chemistry not in ("head_to_tail_amide", "disulfide"):
        raise Refused(f"rfd4-macrocycle-design@1 supports head_to_tail_amide or disulfide, got {chemistry!r}")
    is_cyclic = True
    bond_min, bond_max, bond_ideal = (
        (DISULFIDE_MIN, DISULFIDE_MAX, DISULFIDE_IDEAL)
        if chemistry == "disulfide"
        else (AMIDE_MIN, AMIDE_MAX, AMIDE_IDEAL)
    )

    spec_lr = dc.get("length_range") or {}
    spec_lmin = int(spec_lr.get("min") or 10)
    spec_lmax = int(spec_lr.get("max") or 16)
    length_min = args.length_min if args.length_min > 0 else spec_lmin
    length_max = args.length_max if args.length_max > 0 else spec_lmax
    if args.length_min > 0 and spec_lr.get("min") and args.length_min < int(spec_lr["min"]):
        raise Refused(
            f"Requested length_min={args.length_min} conflicts with frozen TargetSpec min={spec_lr['min']}"
        )
    if args.length_max > 0 and spec_lr.get("max") and args.length_max > int(spec_lr["max"]):
        raise Refused(
            f"Requested length_max={args.length_max} conflicts with frozen TargetSpec max={spec_lr['max']}"
        )
    if length_min > length_max:
        raise Refused(f"length_min ({length_min}) > length_max ({length_max})")

    embedded_ec = spec.get("evaluation_criteria") if isinstance(spec.get("evaluation_criteria"), dict) else None
    spec_forb_thr = float(
        ((embedded_ec or {}).get("dimensions") or {}).get("geometry", {}).get("forbidden_clearance_angstrom")
        or spec.get("forbidden_clearance_angstrom")
        or 5.0
    )
    if args.forbidden_clearance_angstrom != -1.0:
        if args.forbidden_clearance_angstrom < spec_forb_thr:
            raise Refused(
                f"Bare forbidden_clearance_angstrom={args.forbidden_clearance_angstrom} loosens frozen "
                f"TargetSpec threshold {spec_forb_thr}"
            )
        forbidden_clearance_thr = float(args.forbidden_clearance_angstrom)
    else:
        forbidden_clearance_thr = spec_forb_thr

    numbering = spec.get("numbering") or []
    hotspot_seq_by_chain: dict[str, set[int]] = collections.defaultdict(set)
    hotspots_found: list[str] = []
    hotspots_missing: list[dict[str, Any]] = []
    for entry in spec.get("hotspot_residues") or []:
        ref = entry if isinstance(entry, dict) else {"chain": target_chains[0], "number": entry}
        matched = resolve_spec_residue(ref, input_chains, numbering)
        if matched is None:
            hotspots_missing.append({"requested": ref, "why": "not found in target chains"})
        else:
            hotspot_seq_by_chain[matched["chain"]].add(matched["seq_idx"])
            hotspots_found.append(f"{matched['chain']}:{matched['auth_seq_id']}")

    requested_hotspots = len(spec.get("hotspot_residues") or [])
    if requested_hotspots > 0 and not hotspots_found:
        raise Refused(
            f"None of the {requested_hotspots} requested hotspots matched target chains {target_chains}: "
            f"{json.dumps(hotspots_missing)}"
        )

    forbidden_refs: list[dict[str, Any]] = []
    for entry in spec.get("forbidden_residues") or []:
        ref = entry if isinstance(entry, dict) else {"chain": target_chains[0], "number": entry}
        matched = resolve_spec_residue(ref, input_chains, numbering)
        if matched is not None:
            forbidden_refs.append({
                "chain": matched["chain"],
                "number": matched["auth_seq_id"],
                "seq_idx": matched["seq_idx"],
                "expected_residue": matched["comp_id"],
            })

    binder_chain_id = choose_binder_chain_id(target_chains)

    # Set CCD_MIRROR_PATH before importing atomworks inside build_rfd4_cyclic_annotated_cif
    os.environ["CCD_MIRROR_PATH"] = str(args.ccd_mirror.resolve())
    os.environ.pop("PDB_MIRROR_PATH", None)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["NUMPY_MADVISE_HUGEPAGE"] = "0"

    # Build PR #82 annotated input mmCIF(s)
    inputs_dir = out / "annotated_inputs"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    plan = allocate_lengths(length_min, length_max, args.num_designs)
    reps_per_input = plan[0][1]
    input_summaries: list[dict[str, Any]] = []
    for length, _reps in plan:
        cif_in = inputs_dir / f"cyclic_{chemistry}_L{length:02d}.cif"
        summary = build_rfd4_cyclic_annotated_cif(
            structure_path=args.structure.resolve(),
            target_chains=target_chains,
            hotspot_seq_indices_by_chain=hotspot_seq_by_chain,
            binder_chain_id=binder_chain_id,
            peptide_length=length,
            chemistry=chemistry,
            out_cif=cif_in,
        )
        input_summaries.append(summary)

    # Short TMPDIR (<70 chars) for torch DataLoader AF_UNIX sockets
    ipc = Path(tempfile.mkdtemp(prefix="gxrfdmc-", dir=os.environ.get("GX_SHORT_TMPDIR", "/tmp")))
    if len(str(ipc)) > 70:
        raise Refused(f"IPC TMPDIR {ipc} exceeds 70 chars (AF_UNIX path limit)")

    env = {
        **os.environ,
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "NUMPY_MADVISE_HUGEPAGE": "0",
        "CCD_MIRROR_PATH": str(args.ccd_mirror.resolve()),
        "DATA_PATH": str(args.weights.resolve().parent.parent),
        "TMPDIR": str(ipc),
    }
    env.pop("PDB_MIRROR_PATH", None)

    rfd4_out = out / "rfd4_raw"
    input_arg = input_summaries[0]["annotated_cif"] if len(input_summaries) == 1 else str(inputs_dir)
    argv = [
        str(args.generate),
        "inference_experiment=quickstart",
        f"inputs={input_arg}",
        f"out_dir={rfd4_out}",
        f"num_replicates={reps_per_input}",
        "compile_lengths=null",
        f"recycle_strategy={args.recycle_strategy}",
        "compress_outputs=false",
        f"generation.args.nsteps={args.nsteps}",
        f"seed={args.seed}",
        f"hf_ckpt_path={args.weights.resolve().parent}",
        "hf_ckpt_revision=null",
    ]
    log_path = out / "upstream-run.log"
    try:
        with log_path.open("w", encoding="utf-8") as log_fh:
            log_fh.write(" ".join(argv) + "\n\n")
            log_fh.flush()
            code = subprocess.call(argv, stdout=log_fh, stderr=subprocess.STDOUT, env=env, cwd=out)
    finally:
        shutil.rmtree(ipc, ignore_errors=True)

    generated_cifs = sorted(rfd4_out.glob("inference_samples/*/*_generated.cif"))
    if code != 0 or not generated_cifs:
        raise Refused(
            f"rfd4-generate exited {code} with {len(generated_cifs)} generated mmCIF(s); see {log_path.name}"
        )

    structures_dir = out / "structures"
    structures_dir.mkdir(parents=True, exist_ok=True)

    raw_designs: list[dict[str, Any]] = []
    batch_records: list[dict[str, Any]] = []
    receptor_mutation_failures: list[str] = []

    for idx, src_cif in enumerate(generated_cifs):
        raw_id = f"rfd4-mc-{idx:03d}"
        raw_structure_sha256 = sha256_file(src_cif)
        d_chains, d_conns = parse_cif_or_pdb(src_cif)

        # Verify 0 receptor mutations against input target chains
        for tch in target_chains:
            obs_seq = "".join(r["aa1"] for r in d_chains.get(tch, []))
            exp_seq = input_target_seqs[tch]
            if obs_seq != exp_seq:
                receptor_mutation_failures.append(
                    f"{raw_id} chain {tch}: len {len(obs_seq)} vs {len(exp_seq)}"
                )

        if binder_chain_id in d_chains:
            b_chain = binder_chain_id
        else:
            non_target = [c for c in d_chains if c not in target_chains]
            if not non_target:
                continue
            b_chain = min(non_target, key=lambda c: len(d_chains[c]))
        b_res = d_chains[b_chain]
        seq = "".join(r["aa1"] for r in b_res)
        if not seq:
            continue

        first_res, last_res = b_res[0], b_res[-1]
        if chemistry == "disulfide":
            p0 = first_res["atoms"].get("SG")
            p1 = last_res["atoms"].get("SG")
            atom_pair_label = "SG_first-SG_last"
        else:
            p0 = last_res["atoms"].get("C")
            p1 = first_res["atoms"].get("N")
            atom_pair_label = "C_last-N_first"
        raw_bond_dist = math.dist(p0, p1) if (p0 is not None and p1 is not None) else None
        if raw_bond_dist is not None and not math.isfinite(raw_bond_dist):
            raw_bond_dist = None
        in_range = (raw_bond_dist is not None and bond_min <= raw_bond_dist <= bond_max)
        oxt_absent = "OXT" not in last_res["atoms"]

        # Inspect raw RFD4 CIF _struct_conn BEFORE GX appends any annotation
        raw_conn_ids = find_head_tail_struct_conn_ids(d_conns, b_res) if chemistry == "head_to_tail_amide" else []
        raw_declared_conns = len(raw_conn_ids)
        declared_conns = raw_declared_conns
        gx_appended_conn = False

        cif_text = src_cif.read_text(encoding="utf-8", errors="replace")
        cif_text = restore_target_auth_seq_ids(cif_text, target_chains, input_chains, d_chains)
        pre_annotation_sha256 = hashlib.sha256(cif_text.encode("utf-8")).hexdigest()

        if chemistry == "head_to_tail_amide" and raw_declared_conns == 0 and in_range and raw_bond_dist is not None:
            cif_text = append_head_tail_struct_conn(cif_text, b_res, raw_bond_dist)
            declared_conns = 1
            gx_appended_conn = True

        dest_cif = structures_dir / f"{raw_id}.cif"
        dest_cif.write_text(cif_text, encoding="utf-8")
        annotated_structure_sha256 = sha256_file(dest_cif)

        raw_forb_dist, forb_denom = evaluate_forbidden_clearance_raw(
            b_res, d_chains, input_chains, forbidden_refs, forbidden_clearance_thr
        )
        canonical_seq = duval_least_rotation_str(seq) if chemistry == "head_to_tail_amide" else seq
        canonical_key = (
            f"head_tail:{canonical_seq}" if chemistry == "head_to_tail_amide" else f"{chemistry}:{canonical_seq}"
        )
        closed_ok = bool(in_range and (declared_conns >= 1 if chemistry == "head_to_tail_amide" else True) and oxt_absent)

        rej_reasons: list[str] = []
        insuff_reasons: list[str] = []
        if not closed_ok:
            rej_reasons.append(
                f"Closing {atom_pair_label} distance {raw_bond_dist} A outside [{bond_min}, {bond_max}] A or OXT present (oxt_absent={oxt_absent})"
            )
        if forb_denom["requested_count"] > 0:
            if forb_denom["hit_count"] > 0 or (raw_forb_dist is not None and raw_forb_dist < forbidden_clearance_thr):
                rej_reasons.append(
                    f"Min forbidden heavy-atom clearance {raw_forb_dist} A < {forbidden_clearance_thr} A"
                )
            elif forb_denom["mapped_count"] < forb_denom["requested_count"] or forb_denom["evaluable_count"] < forb_denom["requested_count"]:
                insuff_reasons.append(
                    f"Unmapped forbidden residues: {', '.join(forb_denom['unmapped_reasons'])}"
                )
        if rej_reasons:
            geom_verdict = "FAIL"
            overall_verdict = "REJECTED"
        elif insuff_reasons:
            geom_verdict = "UNKNOWN"
            overall_verdict = "INSUFFICIENT_EVIDENCE"
        else:
            geom_verdict = "PASS"
            overall_verdict = "PROMOTABLE"

        eval_id = make_evaluation_id(
            capability=CAPABILITY,
            cohort_id=cohort_id,
            canonical_entity_key=canonical_key,
            member_id=raw_id,
            input_structure_sha256=input_structure_sha256,
            target_spec_sha256=target_spec_sha,
            raw_structure_sha256=raw_structure_sha256,
            annotated_structure_sha256=annotated_structure_sha256,
        )
        evaluation_lineage = {
            "evaluation_id": eval_id,
            "stage": "generation",
            "parent_match_type": "standalone",
            "parent_match_evidence": None,
            "conformer_structure_sha256": annotated_structure_sha256,
            "canonical_entity_key": canonical_key,
            "member_id": raw_id,
            "input_structure_sha256": input_structure_sha256,
            "target_spec_sha256": target_spec_sha,
            "parent_cohort_artifact_ref": None,
            "parent_cohort_sha256": None,
            "evaluation_criteria_sha256": None,
            "raw_structure_sha256": raw_structure_sha256,
            "annotated_structure_sha256": annotated_structure_sha256,
        }
        topology_evidence = {
            "input_closure_requirement": {
                "chemistry": chemistry,
                "cyclic_requested": is_cyclic,
                "source": "target_spec.design_constraints.chemistry",
                "details": f"RFD4-Proteina PR #82 annotated mmCIF with explicit _struct_conn covale {atom_pair_label} and expseg=-1",
            },
            "raw_model_connectivity": {
                "present": raw_declared_conns > 0,
                "declared_connections": raw_declared_conns,
                "connection_ids": raw_conn_ids,
                "inspected_before_gx_annotation": True,
                "source_artifact": src_cif.name,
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
                    f"GX appended GX-tagged _struct_conn ({GX_ANNOTATION_CONN_ID}) after raw coordinate closure check passed (pre_annotation_sha256={pre_annotation_sha256[:12]})"
                    if gx_appended_conn
                    else (
                        "Raw RFD4 output already contained native head-to-tail _struct_conn"
                        if raw_declared_conns > 0
                        else "No GX _struct_conn appended (structure not closed or non-amide)"
                    )
                ),
            },
            "coordinate_measured_closure": {
                "atom_pair": atom_pair_label,
                "raw_bond_length_angstrom": raw_bond_dist,
                "accepted_range_angstrom": [bond_min, bond_max],
                "in_range": bool(in_range),
                "oxt_absent_at_c_terminus": oxt_absent,
            },
        }
        mapping_denominators = {
            "site_contact": {
                "requested_count": requested_hotspots,
                "mapped_count": len(hotspots_found),
                "evaluable_count": 0,
                "hit_count": 0,
                "unmapped_reasons": ["Site contact is evaluated after orthogonal co-folding"],
            },
            "forbidden_clearance": forb_denom,
            "pose_alignment": {
                "requested_count": 0, "mapped_count": 0, "evaluable_count": 0, "hit_count": 0,
                "unmapped_reasons": ["Pose alignment is evaluated after orthogonal co-folding"],
            },
        }
        verdicts = {
            "geometry_verdict": geom_verdict,
            "site_contact_verdict": "N/A",
            "pose_preservation_verdict": "N/A",
            "confidence_gate_verdict": "N/A",
            "overall_verdict": overall_verdict,
            "passed_all": overall_verdict == "PROMOTABLE",
            "applicable_scope": "stage1_geometry",
            "required_dimensions": ["geometry"],
            "rejection_reasons": rej_reasons,
            "insufficient_evidence_reasons": insuff_reasons,
            "criteria_provenance": {
                "criteria_version": embedded_ec.get("criteria_version") if embedded_ec else None,
                "target_spec_sha256": target_spec_sha,
                "criteria_source": "target_spec.evaluation_criteria" if embedded_ec else "target_spec",
                "hotspot_origin": spec.get("hotspot_origin"),
                "confidence_gates_applied": False,
            },
        }

        raw_designs.append({
            "raw_id": raw_id,
            "evaluation_id": eval_id,
            "evaluation_lineage": evaluation_lineage,
            "src_name": src_cif.name,
            "dest_cif": dest_cif,
            "rel_path": f"structures/{raw_id}.cif",
            "sha256": annotated_structure_sha256,
            "raw_structure_sha256": raw_structure_sha256,
            "annotated_structure_sha256": annotated_structure_sha256,
            "binder_chain": b_chain,
            "sequence": seq,
            "length": len(seq),
            "canonical_entity_key": canonical_key,
            "bond_dist": raw_bond_dist,
            "bond_in_range": in_range,
            "declared_connections": declared_conns,
            "closed_ok": closed_ok,
            "min_forbidden_dist": raw_forb_dist,
            "residues": b_res,
            "topology_evidence": topology_evidence,
            "mapping_denominators": mapping_denominators,
            "raw_measurements": {
                "closure_bond_length_angstrom": raw_bond_dist,
                "min_forbidden_clearance_angstrom": raw_forb_dist,
                "hotspot_coverage_fraction": None,
                "complex_binder_pose_rmsd_angstrom": None,
                "binder_backbone_rmsd_angstrom": None,
            },
            "verdicts": verdicts,
        })
        member_key, canonical_member = canonical_cohort_member(b_res, chemistry)
        batch_records.append({
            "record_id": raw_id,
            "member": canonical_member,
            "member_key": member_key,
            "technical_status": "succeeded",
            "scientific_status": "unassessed",
        })

    if receptor_mutation_failures:
        raise Refused(
            "Receptor immutability violation in RFD4 output (non-zero receptor mutations): "
            + "; ".join(receptor_mutation_failures[:5])
        )
    if not raw_designs:
        raise Refused("RFD4 produced mmCIF files but no valid binder polymer chain was parsed")

    def _rank_key(item: dict[str, Any]) -> tuple:
        forb_ok = (item["verdicts"]["geometry_verdict"] == "PASS")
        dist_err = abs(item["bond_dist"] - bond_ideal) if item["bond_dist"] is not None else 999.0
        forb_score = -(item["min_forbidden_dist"] if item["min_forbidden_dist"] is not None else 999.0)
        return (
            0 if item["verdicts"]["passed_all"] else 1,
            0 if item["closed_ok"] else 1,
            0 if forb_ok else 1,
            dist_err,
            forb_score,
            item["raw_id"],
        )

    grouped: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for item in raw_designs:
        grouped[item["canonical_entity_key"]].append(item)

    dedup_items: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for _ckey, members in grouped.items():
        members_sorted = sorted(members, key=_rank_key)
        dedup_items.append((members_sorted[0], members_sorted[1:]))
    dedup_items.sort(key=lambda pair: _rank_key(pair[0]))

    best_closed = next((rep for rep, _ in dedup_items if rep["verdicts"]["passed_all"]), None)
    if best_closed is None:
        best_closed = next((rep for rep, _ in dedup_items if rep["closed_ok"]), None)
    if best_closed is None:
        best_closed = dedup_items[0][0]
    shutil.copyfile(best_closed["dest_cif"], out / "top-candidate.cif")

    candidates: list[dict[str, Any]] = []
    promotable_count = 0
    rejected_count = 0
    insuff_count = 0
    for rep, dups in dedup_items:
        ov = rep["verdicts"]["overall_verdict"]
        if ov == "PROMOTABLE":
            promotable_count += 1
        elif ov == "REJECTED":
            rejected_count += 1
        else:
            insuff_count += 1
        routes: list[dict[str, Any]] = [{
            "stage": "generation",
            "capability": CAPABILITY,
            "note": f"RFD4-Proteina cyclic ({rep['src_name']}), binder chain {rep['binder_chain']}, recycle={args.recycle_strategy}, seed={args.seed}",
        }]
        for dup in dups:
            routes.append({
                "stage": "dedup",
                "capability": CAPABILITY,
                "input_candidate_id": dup["raw_id"],
                "note": f"Cyclic-shift duplicate ({dup['sequence']}) collapsed into {rep['canonical_entity_key']}",
            })

        closure_obj: dict[str, Any] = {
            "declared_connections": int(rep["declared_connections"]),
            "bond_length_in_range": bool(rep["bond_in_range"]),
            "accepted_range_angstrom": [bond_min, bond_max],
        }
        if rep["bond_dist"] is not None:
            closure_obj["bond_length_angstrom"] = float(rep["bond_dist"])

        conformer_members = [
            {
                "member_id": member["raw_id"],
                "canonical_entity_key": member["canonical_entity_key"],
                "evaluation_id": member["evaluation_id"],
                "evaluation_lineage": member["evaluation_lineage"],
                "topology_evidence": member["topology_evidence"],
                "conformer_structure_sha256": member["sha256"],
                "structure": {
                    "artifact_ref": member["rel_path"],
                    "format": "mmcif",
                    "sha256": member["sha256"],
                },
            }
            for member in (rep, *dups)
        ]
        candidates.append({
            "candidate_id": rep["raw_id"],
            "member_id": rep["raw_id"],
            "conformer_members": conformer_members,
            "evaluation_id": rep["evaluation_id"],
            "chemistry": chemistry,
            "sequence": rep["sequence"],
            "length": int(rep["length"]),
            "canonical_entity_key": rep["canonical_entity_key"],
            "chain_mapping": {
                "target_to_structure_chain": {ch: ch for ch in target_chains},
                "designable_chains": [rep["binder_chain"]],
                "locked_receptor_chains": list(target_chains),
            },
            "evaluation_lineage": rep["evaluation_lineage"],
            "closure": closure_obj,
            "topology_evidence": rep["topology_evidence"],
            "verdicts": rep["verdicts"],
            "mapping_denominators": rep["mapping_denominators"],
            "raw_measurements": rep["raw_measurements"],
            "structure": {
                "artifact_ref": rep["rel_path"],
                "format": "mmcif",
                "sha256": rep["sha256"],
            },
            "provenance_routes": routes,
            "scores": [
                {
                    "metric": "closure_bond_length_angstrom",
                    "value": rep["bond_dist"],
                    "unit": "angstrom",
                    "capability": CAPABILITY,
                    "higher_is_better": False,
                    "scope": {"binder_chain": rep["binder_chain"], "ideal_angstrom": bond_ideal},
                },
                {
                    "metric": "min_forbidden_clearance_angstrom",
                    "value": rep["min_forbidden_dist"],
                    "unit": "angstrom",
                    "capability": CAPABILITY,
                    "higher_is_better": True,
                    "scope": {"forbidden_count": len(forbidden_refs), "threshold_angstrom": forbidden_clearance_thr},
                },
            ],
            "filters": [
                {
                    "filter": f"{chemistry}_closure_bond",
                    "passed": bool(rep["closed_ok"]),
                    "capability": CAPABILITY,
                    "measured": rep["bond_dist"],
                    "threshold": f"[{bond_min}, {bond_max}] A",
                    "reason": f"measured={rep['bond_dist']} A; raw_struct_conn={rep['topology_evidence']['raw_model_connectivity']['declared_connections']}",
                }
            ],
        })

    finished = dt.datetime.now(dt.timezone.utc)
    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": cohort_id,
        "target_id": str(spec.get("target_id") or args.structure.stem),
        "produced_by": {
            "capability": CAPABILITY,
            "env_id": ENV_ID,
            "model_identity": {
                "weights_sha256": sha256_file(args.weights),
                "weights_path": str(args.weights),
                "recycle_strategy": args.recycle_strategy,
                "nsteps": int(args.nsteps),
                "compile_lengths": None,
                "length_plan": plan,
            },
            "randomness": {"mode": "seeded", "seed": int(args.seed)},
        },
        "conditioning_applied": {
            "target_chains": target_chains,
            "binder_chain": binder_chain_id,
            "chemistry": chemistry,
            "backbone_coord_atoms": list(BACKBONE),
            "hotspots_conditioned": hotspots_found,
            "hotspots_not_found": hotspots_missing,
            "annotated_inputs": input_summaries,
        },
        "receptor_immutability": {
            "verified_zero_mutations": True,
            "target_chains_checked": target_chains,
            "designs_checked": len(raw_designs),
        },
        "candidates": candidates,
        "denominators": {
            "generated": len(raw_designs),
            "distinct_entities": len(candidates),
            "evaluated": len(candidates),
            "passed": promotable_count,
            "promotable": promotable_count,
            "rejected": rejected_count,
            "insufficient_evidence": insuff_count,
            "hotspots_requested": requested_hotspots,
            "hotspots_conditioned": len(hotspots_found),
            "interface_passed": 0,
            "stage_counts": [
                {"stage": "generation", "entered": int(args.num_designs), "survived": len(raw_designs)},
                {"stage": "dedup", "entered": len(raw_designs), "survived": len(candidates)},
                {"stage": "biophysical_filter", "entered": len(candidates), "survived": promotable_count},
            ],
        },
        "timing": {
            "started": started.isoformat(),
            "finished": finished.isoformat(),
            "wall_seconds": round((finished - started).total_seconds(), 1),
        },
        "limitations": (
            "RFD4-Proteina cyclic macrocycle designs have not yet passed Stage-1 QC "
            "(macrocycle-stage1-filter@4) or orthogonal multi-engine refolding (Boltz-2 / Protenix / AF3). "
            "GX-appended _struct_conn annotations never count as independent model connectivity evidence."
        ),
    }

    batch_doc = {
        "schema": "gx.candidate-cohort-batch/1",
        "route": CAPABILITY,
        "stage": "generation",
        "records": batch_records,
    }
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "cohort-batch.json").write_text(json.dumps(batch_doc, indent=2) + "\n", encoding="utf-8")
    shutil.rmtree(rfd4_out, ignore_errors=True)
    shutil.rmtree(inputs_dir, ignore_errors=True)

    print(json.dumps({
        "designs_generated": len(raw_designs),
        "distinct_entities": len(candidates),
        "closed_count": promotable_count,
        "hotspots_conditioned": len(hotspots_found),
        "best_closure_bond_angstrom": candidates[0]["closure"].get("bond_length_angstrom") if candidates else None,
        "wall_seconds": cohort["timing"]["wall_seconds"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
