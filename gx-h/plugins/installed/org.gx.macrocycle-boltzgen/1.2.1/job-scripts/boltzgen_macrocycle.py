#!/usr/bin/env python3
"""Universal cyclic macrocycle generation with BoltzGen (offline, zero target whitelist).

Reads a prepared target structure and gx.target_spec/1, verifies screening.decision == 'permitted',
generates a BoltzGen YAML placing the target file entity FIRST (with binding / not_binding
conditioning in author numbering) and the cyclic binder protein SECOND (cyclic: true), invokes
BoltzGen offline under a short (<70 char) TMPDIR, verifies/annotates _struct_conn ONLY on
geometrically closed rings, deduplicates cyclic shifts via Duval least rotation, and emits
strict gx.candidate_cohort/1, cohort-batch.json (gx.candidate-cohort-batch/1), structures/,
top-candidate.cif, and upstream-run.log.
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

CAPABILITY = "macrocycle-boltzgen-generate@4"
ENV_ID = "gx-boltzgen"
BOND_MIN = 1.28
BOND_MAX = 1.38
BOND_IDEAL = 1.33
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
    """Fail-closed error naming the violated precondition or runtime fault."""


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
    """O(n) lexicographically smallest cyclic rotation of a string."""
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
    """O(n) least rotation matching gx-h/adapters/scientific/cohort_identity.py."""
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
    """Produce exact (member_key, canonical_member) compatible with GX cohort_identity.py."""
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
    """Parse polymer chains (ATOM + backbone-bearing HETATM) and _struct_conn rows."""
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
                x = float(row["Cartn_x"])
                y = float(row["Cartn_y"])
                z = float(row["Cartn_z"])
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
                a["atom_name"] not in ("N", "CA", "C", "O")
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


# --------------------------------------------------------------------------- Closure & _struct_conn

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


def count_head_tail_struct_conn(
    struct_conns: list[dict[str, str]],
    binder_residues: list[dict[str, Any]],
) -> int:
    return len(find_head_tail_struct_conn_ids(struct_conns, binder_residues))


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
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"eval-{digest[:24]}"


def append_head_tail_struct_conn(
    cif_text: str,
    binder_residues: list[dict[str, Any]],
    bond_dist: float,
) -> str:
    """Append a GX-tagged _struct_conn head-to-tail covale record without overwriting native rows."""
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


def detect_binder_chain(
    chains: dict[str, list[dict[str, Any]]],
    struct_conns: list[dict[str, str]],
    target_chains: list[str],
    expected_binder_id: str,
) -> str:
    # 1. Any chain with an explicit head-to-tail _struct_conn covale link
    for ch, rlist in chains.items():
        if count_head_tail_struct_conn(struct_conns, rlist) > 0:
            return ch
    # 2. Expected binder chain ID if present and not a target chain
    if expected_binder_id in chains and expected_binder_id not in target_chains:
        return expected_binder_id
    # 3. Shortest non-target chain
    non_target = [ch for ch in chains if ch not in target_chains]
    if non_target:
        return min(non_target, key=lambda c: len(chains[c]))
    # 4. Shortest polymer chain overall
    return min(chains, key=lambda c: len(chains[c]))


def resolve_spec_residue(
    ref: dict[str, Any],
    input_chains: dict[str, list[dict[str, Any]]],
    numbering: list[dict[str, Any]],
) -> dict[str, Any]:
    """Map a TargetSpec residue reference to the exact observed residue dict in input_chains."""
    ch = ref.get("chain")
    num = ref.get("number")
    scheme = ref.get("scheme", "author")
    icode = (ref.get("insertion_code") or "").strip()
    expected = (ref.get("expected_residue") or "").strip().upper()
    if ch not in input_chains or not isinstance(num, int) or isinstance(num, bool):
        raise Refused(f"TargetSpec residue {ch}:{num} is missing from input structure")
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
        raise Refused(f"TargetSpec residue {ch}:{num}{icode} ({scheme}) could not be mapped in target structure")
    if expected and match["comp_id"].upper() != expected:
        raise Refused(
            f"TargetSpec residue {ch}:{num} expected {expected} but observed {match['comp_id']} "
            f"(seq_idx={match['seq_idx']}, auth_seq_id={match['auth_seq_id']})"
        )
    return match


def restore_target_auth_seq_ids(
    cif_text: str,
    target_chains: list[str],
    input_chains: dict[str, list[dict[str, Any]]],
    design_chains: dict[str, list[dict[str, Any]]],
) -> str:
    """Restore target chains' true auth_seq_id in _atom_site when BoltzGen renumbers target 1..N."""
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
            "requested_count": 0,
            "mapped_count": 0,
            "evaluable_count": 0,
            "hit_count": 0,
            "unmapped_reasons": [],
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
    denom = {
        "requested_count": requested,
        "mapped_count": mapped_count,
        "evaluable_count": evaluable_count,
        "hit_count": violated_count,
        "unmapped_reasons": unmapped_reasons,
    }
    return raw_min, denom


# --------------------------------------------------------------------------- BoltzGen YAML + CLI

def build_boltzgen_yaml(
    structure_path: Path,
    target_chains: list[str],
    hotspots_by_chain: dict[str, list[int]],
    forbidden_by_chain: dict[str, list[int]],
    binder_chain_id: str,
    length_min: int,
    length_max: int,
    is_cyclic: bool,
) -> str:
    """Emit BoltzGen YAML with target file FIRST and cyclic protein SECOND."""
    lines: list[str] = [
        "entities:",
        "  - file:",
        f"      path: {structure_path.resolve()}",
        "      include:",
    ]
    for ch in target_chains:
        lines.append("        - chain:")
        lines.append(f"            id: {ch}")

    binding_entries = []
    for ch in target_chains:
        hots = sorted(set(hotspots_by_chain.get(ch, [])))
        forbs = sorted(set(forbidden_by_chain.get(ch, [])))
        if hots or forbs:
            binding_entries.append((ch, hots, forbs))

    if binding_entries:
        lines.append("      binding_types:")
        for ch, hots, forbs in binding_entries:
            lines.append("        - chain:")
            lines.append(f"            id: {ch}")
            if hots:
                hot_csv = ",".join(str(x) for x in hots)
                lines.append(f'            binding: "{hot_csv}"')
            if forbs:
                forb_csv = ",".join(str(x) for x in forbs)
                lines.append(f'            not_binding: "{forb_csv}"')

    seq_spec = f"{length_min}" if length_min == length_max else f"{length_min}..{length_max}"
    lines.extend([
        "  - protein:",
        f"      id: {binder_chain_id}",
        f"      sequence: {seq_spec}",
        f"      cyclic: {'true' if is_cyclic else 'false'}",
    ])
    return "\n".join(lines) + "\n"


def probe_boltzgen_flags(boltzgen_bin: Path, env: dict[str, str]) -> set[str]:
    """Query `boltzgen run --help` via sys.executable to detect supported optional flags."""
    try:
        proc = subprocess.run(
            [sys.executable, str(boltzgen_bin), "run", "--help"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        text = (proc.stdout or "") + "\n" + (proc.stderr or "")
        return set(re.findall(r"--[a-zA-Z0-9_-]+", text))
    except Exception:
        return set()


# --------------------------------------------------------------------------- Main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--moldir", required=True, type=Path)
    ap.add_argument("--design-ckpt", required=True, type=Path)
    ap.add_argument("--ifold-ckpt", required=True, type=Path)
    ap.add_argument("--folding-ckpt", required=True, type=Path)
    ap.add_argument("--affinity-ckpt", required=True, type=Path)
    ap.add_argument("--boltzgen-bin", required=True, type=Path)
    ap.add_argument("--num-designs", required=True, type=int)
    ap.add_argument("--length-min", required=True, type=int)
    ap.add_argument("--length-max", required=True, type=int)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--inverse-fold-avoid", required=True)
    ap.add_argument("--step-scale", required=True, type=float)
    ap.add_argument("--noise-scale", required=True, type=float)
    ap.add_argument("--forbidden-clearance-angstrom", default=-1.0, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)

    # 1. Validate TargetSpec (v1 or v2) and screening receipt
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    target_spec_sha = sha256_file(args.target_spec)
    input_structure_sha256 = sha256_file(args.structure)
    cohort_id = f"boltzgen-{started:%Y%m%dT%H%M%SZ}-s{args.seed}"
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(
            f"target_spec must declare schema 'gx.target_spec/1' or 'gx.target_spec/2', got {spec.get('schema')!r}"
        )
    screening = spec.get("screening")
    if not isinstance(screening, dict) or screening.get("decision") != "permitted":
        raise Refused(
            f"target_spec.screening.decision must be 'permitted', got "
            f"{screening.get('decision') if isinstance(screening, dict) else None!r}"
        )

    # 2. Verify all required local data/checkpoints exist before GPU launch
    for label, p in (
        ("moldir", args.moldir),
        ("design_ckpt", args.design_ckpt),
        ("ifold_ckpt", args.ifold_ckpt),
        ("folding_ckpt", args.folding_ckpt),
        ("affinity_ckpt", args.affinity_ckpt),
        ("boltzgen_bin", args.boltzgen_bin),
    ):
        if not p.exists():
            raise Refused(f"Required offline asset {label} is missing at {p}")

    # 3. Parse input target structure
    input_chains, _ = parse_cif_or_pdb(args.structure)
    target_chains = [
        e["chain"] for e in spec.get("entities", [])
        if e.get("role") in ("target", "scaffold") and e.get("chain") in input_chains
    ]
    if not target_chains:
        target_chains = sorted(input_chains)
    target_chains = list(dict.fromkeys(target_chains))

    # Resolve length range and refuse bare parameter conflicts with frozen TargetSpec
    dc = spec.get("design_constraints") or {}
    lr = dc.get("length_range") or {}
    spec_lmin = int(lr["min"]) if "min" in lr and lr["min"] is not None else None
    spec_lmax = int(lr["max"]) if "max" in lr and lr["max"] is not None else None
    if args.length_min > 0 and spec_lmin is not None and args.length_min != spec_lmin:
        raise Refused(
            f"Bare parameter length_min={args.length_min} conflicts with frozen "
            f"target_spec.design_constraints.length_range.min={spec_lmin}"
        )
    if args.length_max > 0 and spec_lmax is not None and args.length_max != spec_lmax:
        raise Refused(
            f"Bare parameter length_max={args.length_max} conflicts with frozen "
            f"target_spec.design_constraints.length_range.max={spec_lmax}"
        )
    length_min = args.length_min if args.length_min > 0 else (spec_lmin if spec_lmin is not None else 8)
    length_max = args.length_max if args.length_max > 0 else (spec_lmax if spec_lmax is not None else 14)
    if not (3 <= length_min <= length_max <= 128):
        raise Refused(f"Invalid resolved macrocycle length range {length_min}..{length_max}")
    chemistry = dc.get("chemistry", "head_to_tail_amide")
    is_cyclic = (chemistry != "linear")

    # Resolve forbidden clearance threshold and refuse bare conflict with frozen TargetSpec
    embedded_ec = spec.get("evaluation_criteria") if isinstance(spec.get("evaluation_criteria"), dict) else None
    ec_forb_thr = None
    if embedded_ec:
        ec_geom = (embedded_ec.get("dimensions") or {}).get("geometry") or {}
        if ec_geom.get("forbidden_clearance_angstrom") is not None:
            ec_forb_thr = float(ec_geom["forbidden_clearance_angstrom"])
    spec_forb_thr = (
        float(spec["forbidden_clearance_angstrom"])
        if spec.get("forbidden_clearance_angstrom") is not None
        else ec_forb_thr
    )
    if (
        spec.get("forbidden_clearance_angstrom") is not None
        and ec_forb_thr is not None
        and not math.isclose(float(spec["forbidden_clearance_angstrom"]), ec_forb_thr, rel_tol=0.0, abs_tol=1e-9)
    ):
        raise Refused(
            f"target_spec.forbidden_clearance_angstrom={spec['forbidden_clearance_angstrom']} conflicts with "
            f"target_spec.evaluation_criteria.dimensions.geometry.forbidden_clearance_angstrom={ec_forb_thr}"
        )
    if not math.isfinite(args.forbidden_clearance_angstrom) or args.forbidden_clearance_angstrom == 0.0:
        raise Refused("forbidden_clearance_angstrom must be -1.0 (inherit) or a positive finite float")
    if args.forbidden_clearance_angstrom > 0.0:
        if spec_forb_thr is not None and not math.isclose(
            args.forbidden_clearance_angstrom, spec_forb_thr, rel_tol=0.0, abs_tol=1e-9
        ):
            raise Refused(
                f"Bare parameter forbidden_clearance_angstrom={args.forbidden_clearance_angstrom} conflicts with "
                f"frozen target_spec.forbidden_clearance_angstrom={spec_forb_thr}"
            )
        forbidden_clearance_thr = float(args.forbidden_clearance_angstrom)
    else:
        forbidden_clearance_thr = float(spec_forb_thr) if spec_forb_thr is not None else 4.0

    # Map hotspots and forbidden residues to BoltzGen's 1-based observed chain seq_idx
    numbering = spec.get("numbering") or []
    hotspots_by_chain: dict[str, list[int]] = collections.defaultdict(list)
    for ref in spec.get("hotspot_residues") or []:
        ch = ref.get("chain")
        if ch in target_chains:
            matched = resolve_spec_residue(ref, input_chains, numbering)
            hotspots_by_chain[ch].append(matched["seq_idx"])

    forbidden_refs: list[dict[str, Any]] = []
    forbidden_by_chain: dict[str, list[int]] = collections.defaultdict(list)
    for ref in spec.get("forbidden_residues") or []:
        ch = ref.get("chain")
        if ch in target_chains:
            matched = resolve_spec_residue(ref, input_chains, numbering)
            forbidden_by_chain[ch].append(matched["seq_idx"])
            forbidden_refs.append({
                "chain": ch,
                "number": int(ref["number"]),
                "seq_idx": matched["seq_idx"],
                "expected_residue": matched["comp_id"],
            })

    # Choose an unused binder chain ID
    binder_chain_id = next(
        (c for c in "BCDEFGHIJKLMNOPQRSTUVWXYZA" if c not in target_chains),
        "Z",
    )

    # 4. Create short TMPDIR (<70 chars) for PyTorch DataLoader AF_UNIX IPC safety
    ipc = Path(tempfile.mkdtemp(prefix="gxbg-", dir=os.environ.get("GX_SHORT_TMPDIR", "/tmp")))
    if len(str(ipc)) > 70:
        shutil.rmtree(ipc, ignore_errors=True)
        raise Refused(
            f"IPC TMPDIR {ipc} is {len(str(ipc))} chars (>70), risking AF_UNIX sun_path overflow. "
            "Set GX_SHORT_TMPDIR to a shorter directory."
        )

    work_dir = out / ".boltzgen_work"
    work_dir.mkdir(parents=True, exist_ok=True)
    # Stage input structure with an explicit uncompressed .cif/.pdb extension for BoltzGen
    with open_text(args.structure) as src_fh:
        raw_struct_text = src_fh.read()
    is_cif_in = args.structure.name.lower().endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")) or "_atom_site." in raw_struct_text
    staged_target = work_dir / ("target.cif" if is_cif_in else "target.pdb")
    staged_target.write_text(raw_struct_text, encoding="utf-8")

    spec_yaml = work_dir / "boltzgen_spec.yaml"
    yaml_text = build_boltzgen_yaml(
        staged_target, target_chains, hotspots_by_chain, forbidden_by_chain,
        binder_chain_id, length_min, length_max, is_cyclic,
    )
    spec_yaml.write_text(yaml_text, encoding="utf-8")

    env = {
        **os.environ,
        "TMPDIR": str(ipc),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "WANDB_MODE": "disabled",
        "PYTHONHASHSEED": str(args.seed),
        "PL_GLOBAL_SEED": str(args.seed),
    }

    log_path = out / "upstream-run.log"
    supported_flags = probe_boltzgen_flags(args.boltzgen_bin, env)
    argv = [
        sys.executable,
        str(args.boltzgen_bin),
        "run",
        str(spec_yaml),
        "--protocol", "peptide-anything",
        "--output", str(work_dir),
        "--num_designs", str(args.num_designs),
        "--diffusion_batch_size", str(min(args.num_designs, 4)),
        "--devices", "1",
        "--num_workers", "0",
        "--moldir", str(args.moldir.resolve()),
        "--design_checkpoints", str(args.design_ckpt.resolve()),
        "--inverse_fold_model", "boltzif",
        "--inverse_fold_checkpoint", str(args.ifold_ckpt.resolve()),
        "--folding_checkpoint", str(args.folding_ckpt.resolve()),
        "--affinity_checkpoint", str(args.affinity_ckpt.resolve()),
        "--steps", "design", "inverse_folding",
    ]
    applied_optional: list[str] = []
    if args.inverse_fold_avoid.strip() and "--inverse_fold_avoid" in supported_flags:
        argv += ["--inverse_fold_avoid", args.inverse_fold_avoid.strip()]
        applied_optional.append("inverse_fold_avoid")
    if "--seed" in supported_flags:
        argv += ["--seed", str(args.seed)]
        applied_optional.append("seed")
    if "--step_scale" in supported_flags:
        argv += ["--step_scale", str(args.step_scale)]
        applied_optional.append("step_scale")
    if "--noise_scale" in supported_flags:
        argv += ["--noise_scale", str(args.noise_scale)]
        applied_optional.append("noise_scale")

    try:
        with log_path.open("w", encoding="utf-8") as log_fh:
            log_fh.write("# BoltzGen YAML spec:\n")
            log_fh.write(yaml_text)
            log_fh.write("\n# Command:\n" + " ".join(argv) + "\n\n")
            log_fh.flush()
            code = subprocess.call(argv, stdout=log_fh, stderr=subprocess.STDOUT, env=env, cwd=out)
    finally:
        shutil.rmtree(ipc, ignore_errors=True)

    # 5. Collect generated inverse-folded mmCIF files
    ifold_dir = work_dir / "intermediate_designs_inverse_folded"
    generated_cifs = sorted(
        p for p in ifold_dir.glob("*.cif") if not p.name.startswith(".")
    ) if ifold_dir.is_dir() else []
    if not generated_cifs and ifold_dir.is_dir():
        generated_cifs = sorted(
            p for p in ifold_dir.rglob("*.cif") if not p.name.startswith(".")
        )

    if code != 0 or not generated_cifs:
        raise Refused(
            f"boltzgen exited {code} with {len(generated_cifs)} inverse-folded mmCIF(s) in "
            f"{ifold_dir}; inspect {log_path.name}"
        )

    # 6. Inspect every generated design, ensure _struct_conn on closed rings, copy to structures/
    structures_dir = out / "structures"
    structures_dir.mkdir(parents=True, exist_ok=True)

    raw_designs: list[dict[str, Any]] = []
    batch_records: list[dict[str, Any]] = []

    for idx, src_cif in enumerate(generated_cifs):
        raw_id = f"boltzgen-{idx:03d}"
        raw_structure_sha256 = sha256_file(src_cif)
        d_chains, d_conns = parse_cif_or_pdb(src_cif)
        b_chain = detect_binder_chain(d_chains, d_conns, target_chains, binder_chain_id)
        b_res = d_chains[b_chain]
        seq = "".join(r["aa1"] for r in b_res)
        if not seq:
            continue

        first_res, last_res = b_res[0], b_res[-1]
        c_xyz = last_res["atoms"].get("C")
        n_xyz = first_res["atoms"].get("N")
        raw_bond_dist = math.dist(c_xyz, n_xyz) if (c_xyz is not None and n_xyz is not None) else None
        if raw_bond_dist is not None and not math.isfinite(raw_bond_dist):
            raw_bond_dist = None
        in_range = (raw_bond_dist is not None and BOND_MIN <= raw_bond_dist <= BOND_MAX)

        # Inspect raw BoltzGen CIF connectivity BEFORE GX appends _struct_conn!
        raw_conn_ids = find_head_tail_struct_conn_ids(d_conns, b_res)
        raw_declared_conns = len(raw_conn_ids)
        gx_appended_conn = False
        declared_conns = raw_declared_conns

        cif_text = src_cif.read_text(encoding="utf-8", errors="replace")
        # Restore target chains' true auth_seq_id when BoltzGen renumbers target 1..N
        cif_text = restore_target_auth_seq_ids(cif_text, target_chains, input_chains, d_chains)
        pre_annotation_sha256 = hashlib.sha256(cif_text.encode("utf-8")).hexdigest()
        # Append explicit GX-tagged _struct_conn ONLY when geometrically closed in [1.28, 1.38] A (raw float)
        if chemistry == "head_to_tail_amide" and raw_declared_conns == 0 and in_range and raw_bond_dist is not None:
            cif_text = append_head_tail_struct_conn(cif_text, b_res, raw_bond_dist)
            declared_conns = 1
            gx_appended_conn = True

        dest_cif = structures_dir / f"{raw_id}.cif"
        dest_cif.write_text(cif_text, encoding="utf-8")
        annotated_structure_sha256 = sha256_file(dest_cif)
        dest_sha = annotated_structure_sha256

        raw_forb_dist, forb_denom = evaluate_forbidden_clearance_raw(
            b_res, d_chains, input_chains, forbidden_refs, forbidden_clearance_thr
        )
        canonical_seq = duval_least_rotation_str(seq) if chemistry == "head_to_tail_amide" else seq
        canonical_key = (
            f"head_tail:{canonical_seq}" if chemistry == "head_to_tail_amide" else f"{chemistry}:{canonical_seq}"
        )
        closed_ok = bool(in_range and (declared_conns >= 1 if is_cyclic else True)) if is_cyclic else True

        # Geometry verdict for generation stage using raw finite float comparisons
        rej_reasons: list[str] = []
        insuff_reasons: list[str] = []
        if is_cyclic and not closed_ok:
            rej_reasons.append(
                f"Closing C_last-N_first distance {raw_bond_dist} A outside [{BOND_MIN}, {BOND_MAX}] A or missing closure"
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
                "details": f"BoltzGen peptide-anything YAML cyclic={'true' if is_cyclic else 'false'}",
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
                    f"GX appended GX-tagged head-to-tail _struct_conn ({GX_ANNOTATION_CONN_ID}, {GX_ANNOTATION_MARKER}) after raw coordinate closure check passed (pre_annotation_sha256={pre_annotation_sha256[:12]}); annotation is convenience metadata only, not independent model evidence"
                    if gx_appended_conn
                    else (
                        "Raw model already contained head-to-tail _struct_conn"
                        if raw_declared_conns > 0
                        else "No GX _struct_conn appended (structure not closed or non-amide)"
                    )
                ),
            },
            "coordinate_measured_closure": {
                "atom_pair": "C_last-N_first" if chemistry == "head_to_tail_amide" else None,
                "raw_bond_length_angstrom": raw_bond_dist,
                "accepted_range_angstrom": [BOND_MIN, BOND_MAX] if is_cyclic else None,
                "in_range": bool(in_range) if is_cyclic else True,
            },
        }

        mapping_denominators = {
            "site_contact": {
                "requested_count": len(spec.get("hotspot_residues") or []),
                "mapped_count": 0,
                "evaluable_count": 0,
                "hit_count": 0,
                "unmapped_reasons": ["Site contact is evaluated after orthogonal co-folding, not during generation"],
            },
            "forbidden_clearance": forb_denom,
            "pose_alignment": {
                "requested_count": 0,
                "mapped_count": 0,
                "evaluable_count": 0,
                "hit_count": 0,
                "unmapped_reasons": ["Pose alignment is evaluated after orthogonal co-folding, not during generation"],
            },
        }

        raw_measurements = {
            "closure_bond_length_angstrom": raw_bond_dist,
            "min_forbidden_clearance_angstrom": raw_forb_dist,
            "hotspot_coverage_fraction": None,
            "complex_binder_pose_rmsd_angstrom": None,
            "binder_backbone_rmsd_angstrom": None,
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
                "frozen_at_goal_version": embedded_ec.get("frozen_at_goal_version") if embedded_ec else None,
                "frozen_at_branch_revision": embedded_ec.get("frozen_at_branch_revision") if embedded_ec else None,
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
            "sha256": dest_sha,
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
            "raw_measurements": raw_measurements,
            "verdicts": verdicts,
        })

        # Build GX cohort-batch record (exact gx.candidate-cohort-batch/1 schema)
        member_key, canonical_member = canonical_cohort_member(b_res, chemistry)
        batch_records.append({
            "record_id": raw_id,
            "member": canonical_member,
            "member_key": member_key,
            "technical_status": "succeeded",
            "scientific_status": "unassessed",
        })

    if not raw_designs:
        raise Refused("BoltzGen produced mmCIF files but no valid binder polymer chain was parsed")

    # 7. Deduplicate cyclic shifts by canonical_entity_key while merging provenance_routes[]
    def _rank_key(item: dict[str, Any]) -> tuple:
        forb_ok = (item["verdicts"]["geometry_verdict"] == "PASS")
        dist_err = abs(item["bond_dist"] - BOND_IDEAL) if item["bond_dist"] is not None else 999.0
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

    # Copy best closed/passing candidate to top-candidate.cif
    best_closed = next((rep for rep, _ in dedup_items if rep["verdicts"]["passed_all"]), None)
    if best_closed is None:
        best_closed = next((rep for rep, _ in dedup_items if rep["closed_ok"]), None)
    if best_closed is not None:
        shutil.copyfile(best_closed["dest_cif"], out / "top-candidate.cif")

    # 8. Publish the representative and every distinct generated member for each molecule.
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
            "note": f"BoltzGen peptide-anything ({rep['src_name']}), binder chain {rep['binder_chain']}, seed {args.seed}",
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
            "accepted_range_angstrom": [BOND_MIN, BOND_MAX],
        }
        if rep["bond_dist"] is not None:
            closure_obj["bond_length_angstrom"] = float(rep["bond_dist"])

        scores: list[dict[str, Any]] = [
            {
                "metric": "closure_bond_length_angstrom",
                "value": rep["bond_dist"],
                "unit": "angstrom",
                "capability": CAPABILITY,
                "higher_is_better": False,
                "scope": {"binder_chain": rep["binder_chain"], "ideal_angstrom": BOND_IDEAL},
            },
            {
                "metric": "min_forbidden_clearance_angstrom",
                "value": rep["min_forbidden_dist"],
                "unit": "angstrom",
                "capability": CAPABILITY,
                "higher_is_better": True,
                "scope": {"forbidden_count": len(forbidden_refs), "threshold_angstrom": forbidden_clearance_thr},
            },
        ]

        filters: list[dict[str, Any]] = [
            {
                "filter": "head_to_tail_closure_bond",
                "passed": bool(rep["closed_ok"]),
                "capability": CAPABILITY,
                "measured": rep["bond_dist"],
                "threshold": f"[{BOND_MIN}, {BOND_MAX}] A",
                "reason": (
                    f"C_last-N_first = {rep['bond_dist']} A (raw model _struct_conn={rep['topology_evidence']['raw_model_connectivity']['declared_connections']}, gx_appended={rep['topology_evidence']['gx_added_annotation']['appended']})"
                    if rep["bond_dist"] is not None else "Missing terminal C or N atom"
                ),
            }
        ]

        conformer_members = []
        for member in (rep, *dups):
            conformer_members.append({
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
            })
        candidates.append({
            "candidate_id": rep["raw_id"],
            "member_id": rep["raw_id"],
            "conformer_members": conformer_members,
            "evaluation_id": rep["evaluation_id"],
            "chemistry": chemistry,
            "sequence": rep["sequence"],
            "length": int(rep["length"]),
            "canonical_entity_key": rep["canonical_entity_key"],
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
            "scores": scores,
            "filters": filters,
        })

    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": cohort_id,
        "target_id": str(spec.get("target_id") or args.structure.stem),
        "produced_by": {
            "capability": CAPABILITY,
            "env_id": ENV_ID,
            "model_identity": {
                "protocol": "peptide-anything",
                "design_checkpoint": args.design_ckpt.name,
                "inverse_fold_checkpoint": args.ifold_ckpt.name,
                "folding_checkpoint": args.folding_ckpt.name,
                "affinity_checkpoint": args.affinity_ckpt.name,
                "num_designs_requested": int(args.num_designs),
                "length_range": f"{length_min}..{length_max}",
                "forbidden_clearance_angstrom": float(forbidden_clearance_thr),
                "inverse_fold_avoid": args.inverse_fold_avoid,
                "step_scale": float(args.step_scale),
                "noise_scale": float(args.noise_scale),
                "optional_cli_flags_applied": ",".join(applied_optional),
                "target_chains": ",".join(target_chains),
                "binder_chain_requested": binder_chain_id,
            },
            "randomness": {"mode": "seeded", "seed": int(args.seed)},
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
            "interface_passed": 0,
            "stage_counts": [
                {"stage": "generation", "entered": int(args.num_designs), "survived": len(raw_designs)},
                {"stage": "dedup", "entered": len(raw_designs), "survived": len(candidates)},
                {"stage": "biophysical_filter", "entered": len(candidates), "survived": promotable_count},
            ],
        },
        "limitations": (
            "BoltzGen-generated cyclic backbones and BoltzIF inverse-folded sequences have not yet "
            "passed deterministic Stage-1 QC (macrocycle-stage1-filter@4) or orthogonal topology-preserving "
            "co-folding (macrocycle-boltz2-cofold-eval@4). GX-appended _struct_conn records (tagged with "
            "GX_DERIVED_CLOSURE_ANNOTATION) on closed rings do not count as independent model connectivity "
            "evidence. Computational design output never establishes wet-lab binding, membrane permeability, "
            "stability, or biological activity."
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
    shutil.rmtree(work_dir, ignore_errors=True)

    print(json.dumps({
        "designs_generated": len(raw_designs),
        "distinct_entities": len(candidates),
        "closed_count": promotable_count,
        "promotable": promotable_count,
        "rejected": rejected_count,
        "insufficient_evidence": insuff_count,
        "top_candidate_written": best_closed is not None,
        "best_closure_bond_angstrom": candidates[0]["closure"].get("bond_length_angstrom") if candidates else None,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
