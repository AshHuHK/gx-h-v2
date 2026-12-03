#!/usr/bin/env python3
"""Universal cyclic macrocycle backbone generation with RosettaCommons/RFdiffusion@rfpeptides (@2).

Runs inside the station's existing SE(3) environment (gx-rfpeptides -> conda/envs/gx-rfdiffusion1-se3)
reusing the read-only RFdiffusion-rfpeptides code mount and Complex_base_ckpt.pt / Base_ckpt.pt.

Key improvements in @2 (INC-05):
1. Reuses GX's unified target residue resolver (`gx_libs.gx_struct_math.residue_resolver`) so
   hotspot / forbidden residue resolution preserves chain ID, author number, insertion code, and
   chemical identity consistently with runtime scientific verification and closeout audit.
2. Whenever the target contains negative/zero author numbers (e.g., 9HGD A-1..117), insertion
   codes (e.g., 52A/52B), non-monotonic/duplicate author numbers, or physical chain breaks across
   consecutive author indices, builds a temporary strictly positive-integer PDB copy while
   preserving true physical/sequence chain breaks (never collapsing a missing loop into adjacent
   consecutive residue numbers!). Emits intra-chain break contigs (`A1-22/A28-119/0`) matching
   upstream `rfdiffusion/contigs.py` so `receptor_rf` receives the exact `idx_jump`.
3. Synchronously maps `ppi.hotspot_res` to the temporary positive-integer numbering, runs
   `scripts/run_inference.py --config-name base` (`inference.cyclic=True`, `inference.cyc_chains='a'`),
   and parses each design's `.trb` (`complex_con_ref_pdb_idx -> complex_con_hal_pdb_idx`) to
   restore exact original residue identities, author numbers, insertion codes, and residue order
   in every output mmCIF and `candidate-cohort.json` with verified zero receptor mutations.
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
import pickle
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

# Support isolated Python invocation (`python -I -B`) while reusing pure-stdlib gx_struct_math.
for _ancestor in Path(__file__).resolve().parents:
    if (_ancestor / "gx_libs" / "gx_struct_math").is_dir():
        if str(_ancestor) not in sys.path:
            sys.path.insert(0, str(_ancestor))
        break

from gx_libs.gx_struct_math import parse_structure_file
from gx_libs.gx_struct_math.residue_resolver import (
    build_target_chain_map,
    comp_to_one_letter,
    normalize_ins_code,
)

CAPABILITY = "rfpeptides-macrocycle-design@2"
ENV_ID = "gx-rfpeptides"
AMIDE_MIN = 1.28
AMIDE_MAX = 1.38
AMIDE_IDEAL = 1.33
PEPTIDE_BREAK_CN_CUTOFF = 2.5
PEPTIDE_BREAK_CA_CUTOFF = 4.5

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
    return L_AA3.get(c) or D_AA3.get(c) or MOD_AA3.get(c) or comp_to_one_letter(c) or "X"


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


def parse_mmcif_atom_site(text: str) -> list[dict[str, str]]:
    tokens = tokenize_mmcif(text)
    rows: list[dict[str, str]] = []
    n = len(tokens)
    i = 0
    while i < n:
        if tokens[i] == "loop_":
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
            keep = (cat == "_atom_site")
            while i < n:
                nxt = tokens[i]
                if nxt == "loop_" or nxt.startswith("_") or nxt.startswith("data_") or nxt in ("stop_", "global_"):
                    break
                if i + ncols > n:
                    break
                if keep:
                    rows.append({cols[k]: tokens[i + k] for k in range(ncols)})
                i += ncols
            continue
        i += 1
    return rows


def _clean(val: str | None, default: str = "") -> str:
    return default if val is None or val in (".", "?") else val


def _to_int(val: str | None) -> int | None:
    if val is None or val in ("", ".", "?"):
        return None
    try:
        return int(val)
    except ValueError:
        return None


def parse_structure(path: Path) -> dict[str, list[dict[str, Any]]]:
    with open_text(path) as fh:
        text = fh.read()
    is_cif = path.name.lower().endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")) or "_atom_site." in text
    raw_atoms: list[dict[str, Any]] = []
    if is_cif:
        rows = parse_mmcif_atom_site(text)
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
            auth_seq = _to_int(row.get("auth_seq_id"))
            label_seq = _to_int(row.get("label_seq_id"))
            if auth_seq is None:
                auth_seq = label_seq
            if auth_seq is None:
                continue
            ins_code = normalize_ins_code(row.get("pdbx_PDB_ins_code"))
            comp_id = (_clean(row.get("auth_comp_id")) or _clean(row.get("label_comp_id")) or "UNK").upper()
            atom_name = _clean(row.get("label_atom_id")) or _clean(row.get("auth_atom_id")) or ""
            element = (_clean(row.get("type_symbol")) or re.sub(r"[^A-Za-z]", "", atom_name)[:1] or "C").upper()
            if not atom_name:
                continue
            raw_atoms.append({
                "order": idx, "group_PDB": group_pdb, "chain": chain, "auth_seq_id": auth_seq,
                "label_seq_id": label_seq, "ins_code": ins_code, "comp_id": comp_id,
                "atom_name": atom_name, "element": element, "xyz": (x, y, z),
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
            ins_code = normalize_ins_code(line[26:27])
            comp_id = line[17:20].strip().upper() or "UNK"
            atom_name = line[12:16].strip()
            element = (line[76:78].strip() if len(line) >= 78 else "").upper()
            if not element:
                element = re.sub(r"[^A-Za-z]", "", atom_name)[:1].upper() or "C"
            raw_atoms.append({
                "order": idx, "group_PDB": rec, "chain": chain, "auth_seq_id": auth_seq,
                "label_seq_id": None, "ins_code": ins_code, "comp_id": comp_id,
                "atom_name": atom_name, "element": element, "xyz": (x, y, z),
            })

    groups: dict[tuple[str, int, str], dict[str, Any]] = {}
    for a in raw_atoms:
        rkey = (a["chain"], a["auth_seq_id"], a["ins_code"])
        b = groups.get(rkey)
        if b is None:
            b = {
                "order": a["order"], "chain": a["chain"], "auth_seq_id": a["auth_seq_id"],
                "label_seq_id": a["label_seq_id"], "ins_code": a["ins_code"],
                "comp_id": a["comp_id"], "group_PDB": a["group_PDB"],
                "atoms": {}, "atom_list": [],
            }
            groups[rkey] = b
        else:
            if a["group_PDB"] == "ATOM":
                b["group_PDB"] = "ATOM"
        if a["atom_name"] not in b["atoms"]:
            b["atoms"][a["atom_name"]] = a["xyz"]
            b["atom_list"].append((a["atom_name"], a["element"], a["xyz"]))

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
    return dict(chains)


def _format_author_label(chain: str, auth_seq_id: int, ins_code: str = "") -> str:
    ins = normalize_ins_code(ins_code)
    return f"{chain}{auth_seq_id}{ins}"


def _detect_chain_break(
    prev_res: dict[str, Any],
    curr_res: dict[str, Any],
    *,
    cn_cutoff: float = PEPTIDE_BREAK_CN_CUTOFF,
    ca_cutoff: float = PEPTIDE_BREAK_CA_CUTOFF,
) -> tuple[int, list[str]]:
    """Determine positive index step between consecutive residues, preserving real chain breaks.

    Returns `(step, reasons)` where `step == 1` indicates a physically and sequentially continuous
    peptide link (including continuous insertion-code spans like 52 -> 52A -> 52B -> 53), while
    `step >= 2` preserves an authentic sequence or geometric chain break (`idx_jump = step - 1`).
    """
    reasons: list[str] = []
    step = 1

    prev_ins = normalize_ins_code(prev_res.get("ins_code"))
    curr_ins = normalize_ins_code(curr_res.get("ins_code"))
    auth_diff = int(curr_res["auth_seq_id"]) - int(prev_res["auth_seq_id"])
    if not prev_ins and not curr_ins and auth_diff > 1:
        step = max(step, auth_diff)
        reasons.append(f"auth_gap:{prev_res['auth_seq_id']}->{curr_res['auth_seq_id']}")

    prev_lbl = prev_res.get("label_seq_id")
    curr_lbl = curr_res.get("label_seq_id")
    if isinstance(prev_lbl, int) and isinstance(curr_lbl, int) and curr_lbl - prev_lbl > 1:
        lbl_diff = curr_lbl - prev_lbl
        step = max(step, lbl_diff)
        reasons.append(f"label_gap:{prev_lbl}->{curr_lbl}")

    prev_atoms = prev_res.get("atoms") or {}
    curr_atoms = curr_res.get("atoms") or {}
    c_xyz = prev_atoms.get("C")
    n_xyz = curr_atoms.get("N")
    if c_xyz is not None and n_xyz is not None:
        cn_dist = math.dist(c_xyz, n_xyz)
        if cn_dist > cn_cutoff:
            step = max(step, 2)
            reasons.append(f"geom_cn_break:{cn_dist:.2f}A")
    else:
        ca_prev = prev_atoms.get("CA")
        ca_curr = curr_atoms.get("CA")
        if ca_prev is not None and ca_curr is not None:
            ca_dist = math.dist(ca_prev, ca_curr)
            if ca_dist > ca_cutoff:
                step = max(step, 2)
                reasons.append(f"geom_ca_break:{ca_dist:.2f}A")

    return step, reasons


def contiguous_contig_segments(chain: str, temp_nums: list[int]) -> list[str]:
    nums = sorted(set(temp_nums))
    if not nums:
        return []
    segs: list[str] = []
    start = prev = nums[0]
    for num in nums[1:]:
        if num == prev + 1:
            prev = num
        else:
            segs.append(f"{chain}{start}-{prev}")
            start = prev = num
    segs.append(f"{chain}{start}-{prev}")
    return segs


def build_positive_temp_numbering(
    chain: str,
    residues: list[dict[str, Any]],
    *,
    cn_cutoff: float = PEPTIDE_BREAK_CN_CUTOFF,
    ca_cutoff: float = PEPTIDE_BREAK_CA_CUTOFF,
) -> dict[str, Any]:
    """Build RFpeptides-safe strictly positive-integer residue numbers while preserving real breaks.

    RFpeptides (`rfdiffusion/contigs.py`) splits contig bounds on `-` and indexes PDB residues by
    `(chain, int(resnum))` without insertion codes, crashing on negative/zero author numbers (e.g.
    `A-1-117`) and colliding on insertion codes (e.g. `52` + `52A`). When any residue has
    `auth_seq_id <= 0`, non-empty `ins_code`, non-increasing/duplicate `auth_seq_id`, or a real
    sequence/geometric chain break across consecutive author indices, this builds a strictly
    positive monotonic temporary numbering that preserves every authentic chain break (`step >= 2`)
    and produces an exact bijective map back to the original `(chain, auth_seq_id, ins_code)`.
    """
    if not residues:
        raise Refused(f"Target chain {chain!r} has zero polymer residues")

    pair_steps: list[tuple[int, list[str]]] = []
    for i in range(1, len(residues)):
        pair_steps.append(
            _detect_chain_break(residues[i - 1], residues[i], cn_cutoff=cn_cutoff, ca_cutoff=ca_cutoff)
        )

    has_nonpositive = any(int(r["auth_seq_id"]) <= 0 for r in residues)
    has_ins_code = any(bool(normalize_ins_code(r.get("ins_code"))) for r in residues)
    has_non_monotonic = any(
        int(residues[i]["auth_seq_id"]) <= int(residues[i - 1]["auth_seq_id"])
        for i in range(1, len(residues))
    )
    has_hidden_break = any(
        step > 1 and int(residues[i]["auth_seq_id"]) - int(residues[i - 1]["auth_seq_id"]) <= 1
        for i, (step, _reasons) in enumerate(pair_steps, start=1)
    )
    needs_renumber = has_nonpositive or has_ins_code or has_non_monotonic or has_hidden_break

    orig_to_temp: dict[tuple[str, int, str], int] = {}
    temp_to_orig: dict[int, dict[str, Any]] = {}
    temp_nums: list[int] = []
    preserved_breaks: list[dict[str, Any]] = []

    if not needs_renumber:
        for idx, res in enumerate(residues):
            tnum = int(res["auth_seq_id"])
            ins = normalize_ins_code(res.get("ins_code"))
            orig_to_temp[(chain, int(res["auth_seq_id"]), ins)] = tnum
            temp_to_orig[tnum] = res
            temp_nums.append(tnum)
            if idx > 0:
                step, reasons = pair_steps[idx - 1]
                if step > 1:
                    preserved_breaks.append({
                        "after_author": _format_author_label(chain, residues[idx - 1]["auth_seq_id"], residues[idx - 1].get("ins_code", "")),
                        "before_author": _format_author_label(chain, res["auth_seq_id"], ins),
                        "temp_after": temp_nums[idx - 1],
                        "temp_before": tnum,
                        "idx_jump": tnum - temp_nums[idx - 1] - 1,
                        "reasons": reasons,
                    })
    else:
        min_auth = min(int(r["auth_seq_id"]) for r in residues)
        cur_temp = 1 if min_auth <= 0 else max(1, int(residues[0]["auth_seq_id"]))
        for idx, res in enumerate(residues):
            if idx > 0:
                step, reasons = pair_steps[idx - 1]
                prev_temp = cur_temp
                cur_temp += step
                if step > 1:
                    preserved_breaks.append({
                        "after_author": _format_author_label(chain, residues[idx - 1]["auth_seq_id"], residues[idx - 1].get("ins_code", "")),
                        "before_author": _format_author_label(chain, res["auth_seq_id"], res.get("ins_code", "")),
                        "temp_after": prev_temp,
                        "temp_before": cur_temp,
                        "idx_jump": cur_temp - prev_temp - 1,
                        "reasons": reasons,
                    })
            ins = normalize_ins_code(res.get("ins_code"))
            orig_to_temp[(chain, int(res["auth_seq_id"]), ins)] = cur_temp
            temp_to_orig[cur_temp] = res
            temp_nums.append(cur_temp)

    if any(n <= 0 or n > 9999 for n in temp_nums):
        raise Refused(f"Temporary PDB numbering for chain {chain!r} out of PDB column bounds (1..9999)")

    segs = contiguous_contig_segments(chain, temp_nums)
    # Upstream rfdiffusion/contigs.py:250-285 encodes intra-chain fragments of ONE receptor chain
    # as `A1-22/A28-119/0` (joining fragments with `/`, terminating the chain with `/0`) so
    # `receptor_chain_break` receives the exact physical `idx_jump` rather than a 200-aa new-chain jump.
    target_contig = "/".join(segs)
    return {
        "chain": chain,
        "needs_renumber": needs_renumber,
        "renumber_reasons": [
            r for r, flag in (
                ("nonpositive_auth_seq_id", has_nonpositive),
                ("insertion_code", has_ins_code),
                ("non_monotonic_auth_seq_id", has_non_monotonic),
                ("hidden_chain_break", has_hidden_break),
            ) if flag
        ],
        "orig_to_temp": orig_to_temp,
        "temp_to_orig": temp_to_orig,
        "temp_nums": temp_nums,
        "contig_segments": segs,
        "target_contig": target_contig,
        "preserved_chain_breaks": preserved_breaks,
    }


def write_target_pdb(
    chains: dict[str, list[dict[str, Any]]],
    target_chains: list[str],
    out_pdb: Path,
    *,
    orig_to_temp: dict[tuple[str, int, str], int] | None = None,
) -> None:
    aa1_to_3 = {v: k for k, v in L_AA3.items()}
    lines: list[str] = []
    serial = 1
    for ch in target_chains:
        for res in chains[ch]:
            raw_comp = res["comp_id"].upper()
            canon_comp = raw_comp if raw_comp in L_AA3 else aa1_to_3.get(res["aa1"], "ALA")
            comp = canon_comp[:3].rjust(3)
            ins = normalize_ins_code(res.get("ins_code"))
            if orig_to_temp is not None:
                resnum = int(orig_to_temp[(ch, int(res["auth_seq_id"]), ins)])
                icode = " "
            else:
                resnum = int(res["auth_seq_id"])
                icode = (ins or " ")[:1]
            for aname, el, (x, y, z) in res["atom_list"]:
                if el in ("H", "D"):
                    continue
                if raw_comp == "MSE" and aname == "SE":
                    aname, el = "SD", "S"
                afmt = f" {aname:<3s}" if len(aname) < 4 else f"{aname[:4]:<4s}"
                lines.append(
                    f"ATOM  {serial:5d} {afmt} {comp} {ch[:1]}{resnum:4d}{icode}   "
                    f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00          {el[:2]:>2s}"
                )
                serial += 1
        lines.append("TER")
    lines.append("END")
    out_pdb.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_remapped_mmcif(
    *,
    entry_id: str,
    target_chains_order: list[str],
    remapped_target: dict[str, list[dict[str, Any]]],
    binder_chain_id: str,
    binder_residues: list[dict[str, Any]],
    out_cif: Path,
) -> None:
    lines = [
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
        "_atom_site.pdbx_formal_charge",
        "_atom_site.auth_seq_id",
        "_atom_site.auth_comp_id",
        "_atom_site.auth_asym_id",
        "_atom_site.auth_atom_id",
        "_atom_site.pdbx_PDB_model_num",
    ]
    serial = 1
    entity_idx = 1
    for ch in target_chains_order:
        for fallback_lseq, res in enumerate(remapped_target[ch], start=1):
            orig_lbl = res.get("label_seq_id")
            lseq = int(orig_lbl) if isinstance(orig_lbl, int) and orig_lbl > 0 else fallback_lseq
            ins = normalize_ins_code(res.get("ins_code")) or "?"
            for aname, el, (x, y, z) in res["atom_list"]:
                lines.append(
                    f"ATOM {serial} {el} {aname} . {res['comp_id']} {ch} {entity_idx} {lseq} {ins} "
                    f"{x:.3f} {y:.3f} {z:.3f} 1.00 0.00 ? {res['auth_seq_id']} {res['comp_id']} {ch} {aname} 1"
                )
                serial += 1
        entity_idx += 1

    for lseq, res in enumerate(binder_residues, start=1):
        for aname, el, (x, y, z) in res["atom_list"]:
            lines.append(
                f"ATOM {serial} {el} {aname} . {res['comp_id']} {binder_chain_id} {entity_idx} {lseq} ? "
                f"{x:.3f} {y:.3f} {z:.3f} 1.00 0.00 ? {lseq} {res['comp_id']} {binder_chain_id} {aname} 1"
            )
            serial += 1
    lines.append("#")
    out_cif.write_text("\n".join(lines) + "\n", encoding="utf-8")


def min_forbidden_dist(
    binder_residues: list[dict[str, Any]],
    remapped_target: dict[str, list[dict[str, Any]]],
    forbidden_refs: list[dict[str, Any]],
) -> float | None:
    if not forbidden_refs:
        return None
    b_pts = [xyz for r in binder_residues for _an, el, xyz in r["atom_list"] if el not in ("H", "D")]
    if not b_pts:
        return None
    best = float("inf")
    for ref in forbidden_refs:
        rlist = remapped_target.get(ref["chain"], [])
        ref_ins = normalize_ins_code(ref.get("ins_code"))
        match = next(
            (r for r in rlist if r["auth_seq_id"] == ref["number"] and normalize_ins_code(r.get("ins_code")) == ref_ins),
            None,
        )
        if match is None:
            continue
        for _an, el, (bx, by, bz) in match["atom_list"]:
            if el in ("H", "D"):
                continue
            for ax, ay, az in b_pts:
                d2 = (ax - bx) ** 2 + (ay - by) ** 2 + (az - bz) ** 2
                if d2 < best:
                    best = d2
    return math.sqrt(best) if math.isfinite(best) else None


def remap_rfpeptides_design(
    *,
    parsed_pdb: dict[str, list[dict[str, Any]]],
    trb: dict[str, Any],
    temp_plan: dict[str, Any],
    input_target_seq: str,
    design_label: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Restore exact original receptor residue identities, author numbers, insertion codes & order."""
    ref_idxs = trb.get("complex_con_ref_pdb_idx") or trb.get("con_ref_pdb_idx") or []
    hal_idxs = trb.get("complex_con_hal_pdb_idx") or trb.get("con_hal_pdb_idx") or []
    if len(ref_idxs) != len(hal_idxs) or not ref_idxs:
        raise Refused(f"{design_label}: missing or mismatched con_ref/con_hal mapping")

    hal_to_ref: dict[tuple[str, int], tuple[str, int]] = {
        (str(hc), int(hn)): (str(rc), int(rn))
        for (rc, rn), (hc, hn) in zip(ref_idxs, hal_idxs)
    }
    temp_to_orig: dict[int, dict[str, Any]] = temp_plan["temp_to_orig"]
    all_hal_res = [r for ch_k in sorted(parsed_pdb) for r in parsed_pdb[ch_k]]

    remapped_target_list: list[dict[str, Any]] = []
    binder_list: list[dict[str, Any]] = []
    for r in all_hal_res:
        key = (r["chain"], r["auth_seq_id"])
        if key in hal_to_ref:
            ref_ch, temp_num = hal_to_ref[key]
            orig = temp_to_orig.get(temp_num)
            if orig is None:
                raise Refused(f"{design_label}: .trb mapped {key} -> {ref_ch}:{temp_num} absent from temp target map")
            if comp_to_aa1(r["comp_id"]) != comp_to_aa1(orig["comp_id"]):
                raise Refused(
                    f"{design_label}: receptor sequence mismatch at {ref_ch}:{orig['auth_seq_id']}{orig.get('ins_code', '')} "
                    f"(temp {temp_num}): got {r['comp_id']} vs {orig['comp_id']}"
                )
            remapped_target_list.append({
                "chain": orig["chain"],
                "auth_seq_id": int(orig["auth_seq_id"]),
                "ins_code": normalize_ins_code(orig.get("ins_code")),
                "label_seq_id": orig.get("label_seq_id"),
                "seq_idx": int(orig["seq_idx"]),
                "comp_id": r["comp_id"],
                "orig_comp_id": orig["comp_id"],
                "aa1": orig["aa1"],
                "atom_list": r["atom_list"],
                "atoms": r["atoms"],
            })
        else:
            binder_list.append(r)

    # Sort by original polymer sequence index so negative numbers & insertion codes stay in exact order.
    remapped_target_list.sort(key=lambda x: x["seq_idx"])
    obs_target_seq = "".join(r["aa1"] for r in remapped_target_list)
    if obs_target_seq != input_target_seq:
        raise Refused(
            f"{design_label}: receptor sequence immutability failed (len {len(obs_target_seq)} vs {len(input_target_seq)})"
        )
    if len(binder_list) < 2:
        raise Refused(f"{design_label}: diffused binder chain has <2 residues after .trb split")
    return remapped_target_list, binder_list, int(hal_idxs[0][1])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--rfpeptides-repo", required=True, type=Path)
    ap.add_argument("--weights-dir", required=True, type=Path)
    ap.add_argument("--num-designs", required=True, type=int)
    ap.add_argument("--length-min", required=True, type=int)
    ap.add_argument("--length-max", required=True, type=int)
    ap.add_argument("--diffuser-t", required=True, type=int)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--forbidden-clearance-angstrom", required=True, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    cohort_id = f"rfpep2-{started:%Y%m%dT%H%M%SZ}-s{args.seed}"

    run_script = args.rfpeptides_repo / "scripts" / "run_inference.py"
    if not run_script.is_file():
        raise Refused(f"RFpeptides run_inference.py absent at {run_script}")
    if not (args.weights_dir / "Complex_base_ckpt.pt").is_file():
        raise Refused(f"Complex_base_ckpt.pt absent in {args.weights_dir}")

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise Refused("Target screening decision is not 'permitted'")

    input_chains = parse_structure(args.structure)
    target_chains = [
        e["chain"] for e in (spec.get("entities") or [])
        if e.get("role") in ("target", "receptor", "scaffold") and e.get("chain") in input_chains
    ]
    if not target_chains:
        target_chains = list(input_chains)[:1]
    if len(target_chains) != 1:
        raise Refused(f"{CAPABILITY} requires 1 target chain, got {target_chains}")
    tchain = target_chains[0]
    input_target_seq = "".join(r["aa1"] for r in input_chains[tchain])

    # Build unified per-residue target chain map via gx_struct_math.residue_resolver.
    parsed_ref = parse_structure_file(args.structure)
    target_chain_map = build_target_chain_map(tchain, target_spec=spec, reference_structure=parsed_ref)
    if target_chain_map is None:
        raise Refused(f"Unable to build unified residue map for target chain {tchain!r}")

    temp_plan = build_positive_temp_numbering(tchain, input_chains[tchain])
    orig_to_temp = temp_plan["orig_to_temp"]

    dc = spec.get("design_constraints") or {}
    spec_lr = dc.get("length_range") or {}
    length_min = args.length_min if args.length_min > 0 else int(spec_lr.get("min") or 10)
    length_max = args.length_max if args.length_max > 0 else int(spec_lr.get("max") or 16)
    if length_min > length_max:
        raise Refused(f"length_min ({length_min}) > length_max ({length_max})")

    embedded_ec = spec.get("evaluation_criteria") if isinstance(spec.get("evaluation_criteria"), dict) else None
    spec_forb_thr = float(
        ((embedded_ec or {}).get("dimensions") or {}).get("geometry", {}).get("forbidden_clearance_angstrom")
        or spec.get("forbidden_clearance_angstrom")
        or 5.0
    )
    forb_thr = spec_forb_thr if args.forbidden_clearance_angstrom == -1.0 else float(args.forbidden_clearance_angstrom)

    hotspot_author_tokens: list[str] = []
    hotspot_temp_tokens: list[str] = []
    hotspot_mapping_records: list[dict[str, Any]] = []
    seen_temp_hs: set[int] = set()
    for entry in spec.get("hotspot_residues") or []:
        ref = entry if isinstance(entry, dict) else {"chain": tchain, "number": entry}
        ref_ch = str(ref.get("chain") or tchain).strip()
        if ref_ch != tchain:
            continue
        tr, status = target_chain_map.resolve_spec_residue(ref)
        if status == "UNRESOLVED_CONFLICT":
            raise Refused(f"Hotspot residue identity conflict for {ref!r} against target structure {args.structure.name}")
        if tr is None:
            continue
        tnum = orig_to_temp.get((tchain, tr.auth_seq_id, tr.ins_code))
        if tnum is None or tnum in seen_temp_hs:
            continue
        seen_temp_hs.add(tnum)
        auth_tok = _format_author_label(tchain, tr.auth_seq_id, tr.ins_code)
        temp_tok = f"{tchain}{tnum}"
        hotspot_author_tokens.append(auth_tok)
        hotspot_temp_tokens.append(temp_tok)
        hotspot_mapping_records.append({
            "chain": tchain,
            "author_seq_id": tr.auth_seq_id,
            "ins_code": tr.ins_code,
            "author_token": auth_tok,
            "temp_seq_id": tnum,
            "temp_token": temp_tok,
            "comp_id": tr.comp_id,
            "one_letter": tr.one_letter,
        })

    forbidden_refs: list[dict[str, Any]] = []
    for entry in spec.get("forbidden_residues") or []:
        ref = entry if isinstance(entry, dict) else {"chain": tchain, "number": entry}
        ref_ch = str(ref.get("chain") or tchain).strip()
        if ref_ch != tchain:
            continue
        tr, status = target_chain_map.resolve_spec_residue(ref)
        if status == "UNRESOLVED_CONFLICT":
            raise Refused(f"Forbidden residue identity conflict for {ref!r}")
        if tr is not None:
            forbidden_refs.append({"chain": tchain, "number": tr.auth_seq_id, "ins_code": tr.ins_code})

    binder_chain_id = "P" if "P" not in target_chains else "Z"
    contig_str = f"[{length_min}-{length_max} {temp_plan['target_contig']}/0]"

    work_dir = Path(tempfile.mkdtemp(prefix="gxrfpep2-", dir=os.environ.get("GX_SHORT_TMPDIR", "/tmp")))
    input_pdb = work_dir / "target.pdb"
    write_target_pdb(input_chains, target_chains, input_pdb, orig_to_temp=orig_to_temp)
    sched_dir = work_dir / "schedules"
    sched_dir.mkdir(parents=True, exist_ok=True)
    raw_out = work_dir / "rfpep_out"
    raw_out.mkdir(parents=True, exist_ok=True)
    prefix = raw_out / "design"

    argv = [
        sys.executable, "-B", str(run_script),
        "--config-name", "base",
        f"inference.input_pdb={input_pdb}",
        f"inference.output_prefix={prefix}",
        f"inference.num_designs={args.num_designs}",
        f"inference.design_startnum={args.seed}",
        "inference.cyclic=True",
        "inference.cyc_chains=a",
        f"diffuser.T={args.diffuser_t}",
        "inference.write_trajectory=False",
        "inference.deterministic=True",
        f"inference.model_directory_path={args.weights_dir.resolve()}",
        f"inference.schedule_directory_path={sched_dir}",
        f"contigmap.contigs={contig_str}",
        f"hydra.run.dir={work_dir / 'hydra'}",
    ]
    if hotspot_temp_tokens:
        argv.append("ppi.hotspot_res=[" + ",".join(hotspot_temp_tokens) + "]")

    env = {
        **os.environ,
        "PYTHONPATH": str(args.rfpeptides_repo.resolve()) + (":" + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
        "DGLBACKEND": "pytorch",
        "HYDRA_FULL_ERROR": "1",
        "TMPDIR": str(work_dir),
    }

    log_path = out / "upstream-run.log"
    try:
        with log_path.open("w", encoding="utf-8") as log_fh:
            log_fh.write(" ".join(argv) + "\n\n")
            log_fh.flush()
            code = subprocess.call(argv, stdout=log_fh, stderr=subprocess.STDOUT, env=env, cwd=work_dir)

        pdbs = sorted(raw_out.glob("design_*.pdb"))
        if code != 0 or not pdbs:
            raise Refused(f"RFpeptides exited {code} with {len(pdbs)} PDB(s); see {log_path.name}")

        structures_dir = out / "structures"
        structures_dir.mkdir(parents=True, exist_ok=True)

        candidates: list[dict[str, Any]] = []
        trb_summaries: list[dict[str, Any]] = []
        batch_records: list[dict[str, Any]] = []
        target_spec_sha = sha256_file(args.target_spec)
        input_structure_sha256 = sha256_file(args.structure)

        for idx, pdb_path in enumerate(pdbs):
            raw_id = f"rfpep-{idx:03d}"
            trb_path = pdb_path.with_suffix(".trb")
            if not trb_path.is_file():
                raise Refused(f"Missing per-design .trb file for {pdb_path.name}")
            raw_sha = sha256_file(pdb_path)
            with trb_path.open("rb") as tfh:
                trb = pickle.load(tfh)

            parsed_pdb = parse_structure(pdb_path)
            remapped_target_list, binder_list, target_start_hal = remap_rfpeptides_design(
                parsed_pdb=parsed_pdb,
                trb=trb,
                temp_plan=temp_plan,
                input_target_seq=input_target_seq,
                design_label=raw_id,
            )

            dest_cif = structures_dir / f"{raw_id}.cif"
            write_remapped_mmcif(
                entry_id=raw_id,
                target_chains_order=[tchain],
                remapped_target={tchain: remapped_target_list},
                binder_chain_id=binder_chain_id,
                binder_residues=binder_list,
                out_cif=dest_cif,
            )
            dest_sha = sha256_file(dest_cif)

            c_xyz = binder_list[-1]["atoms"].get("C")
            n_xyz = binder_list[0]["atoms"].get("N")
            raw_bond = math.dist(c_xyz, n_xyz) if (c_xyz is not None and n_xyz is not None) else None
            forb_dist = min_forbidden_dist(binder_list, {tchain: remapped_target_list}, forbidden_refs)
            seq = "".join(r["aa1"] for r in binder_list)
            canon_key = f"head_tail:{duval_least_rotation_str(seq)}#L{len(seq)}#{raw_id}"
            trb_summaries.append({
                "candidate_id": raw_id,
                "trb_file": trb_path.name,
                "binder_length": len(binder_list),
                "target_residues_remapped": len(remapped_target_list),
                "target_author_first": _format_author_label(
                    tchain, remapped_target_list[0]["auth_seq_id"], remapped_target_list[0].get("ins_code", "")
                ),
                "target_author_last": _format_author_label(
                    tchain, remapped_target_list[-1]["auth_seq_id"], remapped_target_list[-1].get("ins_code", "")
                ),
                "target_start_in_hal": target_start_hal,
                "raw_cn_distance_angstrom": raw_bond,
                "min_forbidden_clearance_angstrom": forb_dist,
            })
            eval_id = "eval-" + hashlib.sha256(
                f"{CAPABILITY}|{cohort_id}|{raw_id}|{dest_sha}".encode("utf-8")
            ).hexdigest()[:24]
            candidates.append({
                "candidate_id": raw_id,
                "member_id": raw_id,
                "evaluation_id": eval_id,
                "chemistry": "head_to_tail_amide",
                "sequence": seq,
                "length": len(binder_list),
                "canonical_entity_key": canon_key,
                "evaluation_lineage": {
                    "evaluation_id": eval_id,
                    "stage": "backbone_generation",
                    "parent_match_type": "standalone",
                    "conformer_structure_sha256": dest_sha,
                    "raw_structure_sha256": raw_sha,
                    "annotated_structure_sha256": dest_sha,
                    "input_structure_sha256": input_structure_sha256,
                    "target_spec_sha256": target_spec_sha,
                },
                "closure": {
                    "declared_connections": 0,
                    "bond_length_angstrom": raw_bond,
                    "bond_length_in_range": bool(raw_bond is not None and AMIDE_MIN <= raw_bond <= AMIDE_MAX),
                    "accepted_range_angstrom": [AMIDE_MIN, AMIDE_MAX],
                },
                "topology_evidence": {
                    "raw_model_connectivity": {
                        "present": False,
                        "declared_connections": 0,
                        "raw_structure_sha256": raw_sha,
                        "annotated_structure_sha256": dest_sha,
                        "note": "RFpeptides outputs poly-Gly backbone PDB with soft cyclic positional encoding; requires downstream locked MPNN + PyRosetta cyclic closure bridge.",
                    },
                    "coordinate_measured_closure": {
                        "atom_pair": "C_last-N_first",
                        "raw_bond_length_angstrom": raw_bond,
                        "accepted_range_angstrom": [AMIDE_MIN, AMIDE_MAX],
                    },
                },
                "verdicts": {
                    "geometry_verdict": "PASS" if (forb_dist is None or forb_dist >= forb_thr) else "FAIL",
                    "overall_verdict": "PROMOTABLE" if (forb_dist is None or forb_dist >= forb_thr) else "REJECTED",
                    "passed_all": bool(forb_dist is None or forb_dist >= forb_thr),
                    "note": "Backbone-only RFpeptides output; requires inverse folding (mpnn-sequence-design@3) and PyRosetta closure relaxation (rosetta-macrocycle-bridge@1).",
                },
                "structure": {
                    "artifact_ref": f"structures/{raw_id}.cif",
                    "format": "mmcif",
                    "sha256": dest_sha,
                },
                "chain_mapping": {
                    "target_to_structure_chain": {ch: ch for ch in target_chains},
                    "designable_chains": [binder_chain_id],
                    "locked_receptor_chains": list(target_chains),
                    "temp_numbering_applied": temp_plan["needs_renumber"],
                    "preserved_chain_breaks": temp_plan["preserved_chain_breaks"],
                },
                "provenance_routes": [{
                    "stage": "backbone_generation",
                    "capability": CAPABILITY,
                    "note": f"RFpeptides cyclic=True cyc_chains=a T={args.diffuser_t} seed={args.seed}, remapped via {trb_path.name}",
                }],
                "scores": [
                    {"metric": "raw_cn_distance_angstrom", "value": raw_bond, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
                    {"metric": "min_forbidden_clearance_angstrom", "value": forb_dist, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": True},
                ],
            })
            batch_records.append({
                "record_id": raw_id,
                "member": {"monomers": [{"symbol": "GLY", "stereochemistry": "achiral", "modifications": []} for _ in binder_list],
                           "closure": {"kind": "head_tail", "bond_class": "amide"}},
                "member_key": hashlib.sha256(f"{raw_id}:{dest_sha}".encode("utf-8")).hexdigest(),
                "technical_status": "succeeded",
                "scientific_status": "unassessed",
            })

        shutil.copyfile(out / candidates[0]["structure"]["artifact_ref"], out / "top-candidate.cif")
        finished = dt.datetime.now(dt.timezone.utc)
        cohort = {
            "schema": "gx.candidate_cohort/4",
            "cohort_id": cohort_id,
            "target_id": str(spec.get("target_id") or args.structure.stem),
            "produced_by": {
                "capability": CAPABILITY,
                "env_id": ENV_ID,
                "model_identity": {
                    "weights_dir": str(args.weights_dir),
                    "complex_ckpt_sha256": sha256_file(args.weights_dir / "Complex_base_ckpt.pt"),
                    "diffuser_t": int(args.diffuser_t),
                    "cyclic": True,
                    "cyc_chains": "a",
                    "contig": contig_str,
                },
                "randomness": {"mode": "seeded", "seed": int(args.seed)},
            },
            "conditioning_applied": {
                "target_chain": tchain,
                "binder_chain": binder_chain_id,
                "hotspots_conditioned": hotspot_author_tokens,
                "hotspots_temp_mapped": hotspot_temp_tokens,
                "hotspot_mapping": hotspot_mapping_records,
                "contig": contig_str,
                "temp_numbering_applied": temp_plan["needs_renumber"],
                "renumber_reasons": temp_plan["renumber_reasons"],
                "preserved_chain_breaks": temp_plan["preserved_chain_breaks"],
            },
            "receptor_immutability": {
                "verified_zero_mutations": True,
                "target_chain": tchain,
                "designs_checked": len(candidates),
            },
            "candidates": candidates,
            "denominators": {
                "generated": len(candidates),
                "distinct_entities": len(candidates),
                "evaluated": len(candidates),
                "passed": sum(1 for c in candidates if c["verdicts"]["passed_all"]),
                "hotspots_conditioned": len(hotspot_author_tokens),
                "stage_counts": [{"stage": "backbone_generation", "entered": args.num_designs, "survived": len(candidates)}],
            },
            "timing": {
                "started": started.isoformat(),
                "finished": finished.isoformat(),
                "wall_seconds": round((finished - started).total_seconds(), 1),
            },
            "limitations": (
                "RFpeptides generates poly-Gly cyclic peptide backbones via cyclic relative positional "
                "encoding (soft condition) without explicit _struct_conn or sidechains. Must be followed "
                "by receptor-locked ProteinMPNN (mpnn-sequence-design@3) and PyRosetta cyclic closure "
                "bridge (rosetta-macrocycle-bridge@1) before Stage-1 QC and orthogonal refolding."
            ),
        }
        (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
        (out / "cohort-batch.json").write_text(
            json.dumps({"schema": "gx.candidate-cohort-batch/1", "route": CAPABILITY, "stage": "backbone_generation", "records": batch_records}, indent=2) + "\n",
            encoding="utf-8",
        )
        (out / "trb-remapping-summary.json").write_text(
            json.dumps({
                "schema": "gx.rfpeptides_trb_remapping/2",
                "temp_numbering_applied": temp_plan["needs_renumber"],
                "renumber_reasons": temp_plan["renumber_reasons"],
                "contig": contig_str,
                "contig_segments": temp_plan["contig_segments"],
                "preserved_chain_breaks": temp_plan["preserved_chain_breaks"],
                "hotspot_mapping": hotspot_mapping_records,
                "designs": trb_summaries,
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        print(json.dumps({
            "designs_generated": len(candidates),
            "hotspots_conditioned": len(hotspot_author_tokens),
            "temp_numbering_applied": temp_plan["needs_renumber"],
            "preserved_chain_breaks": len(temp_plan["preserved_chain_breaks"]),
            "wall_seconds": cohort["timing"]["wall_seconds"],
        }, indent=2))
        return 0
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
