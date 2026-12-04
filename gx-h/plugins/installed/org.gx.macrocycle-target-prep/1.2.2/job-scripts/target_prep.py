#!/usr/bin/env python3
"""Universal target structure preparation and residue-offset crosswalk for macrocycle design.

Stdlib-only Python 3.11. Accepts any protein/peptide target in mmCIF or PDB format (plain
or gzipped), extracts model 1 and primary alternate conformers, preserves polymer residues
from both ATOM records and backbone-bearing (N, CA, C) HETATM records (including D-amino
acids such as DAR/DPR/DGN and modified amino acids), strips non-polymer waters/ions/ligands
with an explicit inventory, builds per-chain numbering crosswalks (including optional
UniProt signal-peptide alignment), validates hotspot and forbidden residues fail-closed,
and emits prepared-target.cif, target-spec.json (gx.target_spec/2), frozen evaluation-criteria.json, and
residue-crosswalk.json.
"""
from __future__ import annotations

import argparse
import collections
import gzip
import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

CAPABILITY = "macrocycle-target-prep@5"
CRITERIA_VERSION = "1.2.2"
AMIDE_BOND_RANGE = [1.28, 1.38]
DISULFIDE_BOND_RANGE = [1.93, 2.13]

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
    "PYL": "K", "NLE": "L", "PCA": "E", "OCS": "C", "KCX": "K",
    "LLP": "K", "M3L": "K", "ALY": "K", "FME": "M", "CGU": "E",
}
ALL_AA3 = frozenset(L_AA3) | frozenset(D_AA3) | frozenset(MOD_AA3)
WATER_RES = frozenset({"HOH", "DOD", "WAT", "H2O"})
BACKBONE_REQUIRED = frozenset({"N", "CA", "C"})
PRIMARY_ALTLOCS = frozenset({"", ".", "?", "A", "1"})


class PrepError(Exception):
    """Fail-closed validation error naming the exact problem."""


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
    code = comp_id.upper()
    if code in L_AA3:
        return L_AA3[code]
    if code in D_AA3:
        return D_AA3[code]
    if code in MOD_AA3:
        return MOD_AA3[code]
    return "X"


def comp_chirality(comp_id: str) -> str:
    code = comp_id.upper()
    if code == "GLY":
        return "achiral"
    if code in L_AA3:
        return "L"
    if code in D_AA3:
        return "D"
    return "modified"


# --------------------------------------------------------------------------- mmCIF tokenizer

def tokenize_mmcif(text: str) -> list[str]:
    """Tokenize mmCIF respecting single/double quotes, semicolon blocks, and # comments."""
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
    """Parse both loop_ tables and single-row key-value blocks for requested categories."""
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


def _clean_null(val: str | None, default: str = "") -> str:
    if val is None or val in (".", "?"):
        return default
    return val


def _format_auth_token(auth_seq_id: int, ins_code: str) -> int | str:
    """Format an author residue locator preserving insertion codes (e.g. 52 vs '52A')."""
    ins = _clean_null(ins_code, "").strip()
    if ins:
        return f"{int(auth_seq_id)}{ins}"
    return int(auth_seq_id)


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
    an = atom_name.strip().upper().lstrip("0123456789")
    return an.startswith("H")


# --------------------------------------------------------------------------- Structure reader

def parse_structure(path: Path) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], list[dict[str, Any]], int, str]:
    """Return (chains_dict, stripped_hetatms, struct_conns, model_used, input_format).

    chains_dict maps chain_id (auth_asym_id) -> ordered list of polymer residue dicts:
      {chain, label_asym_id, auth_seq_id, label_seq_id, ins_code, comp_id, aa1,
       chirality, group_PDB, atoms: [{name, element, x, y, z, occ, bfactor, charge, is_heavy}]}
    """
    with open_text(path) as fh:
        raw_text = fh.read()
    lower = path.name.lower()
    is_cif = lower.endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")) or "_atom_site." in raw_text
    if lower.endswith(".cif.gz") or lower.endswith(".mmcif.gz"):
        fmt = "mmcif_gz"
    elif is_cif:
        fmt = "mmcif"
    elif lower.endswith(".pdb.gz"):
        fmt = "pdb_gz"
    else:
        fmt = "pdb"

    raw_records: list[dict[str, Any]] = []
    struct_conns: list[dict[str, str]] = []
    model_used = 1

    if is_cif:
        cats = parse_mmcif_categories(raw_text, {"_atom_site", "_struct_conn"})
        atom_rows = cats["_atom_site"]
        struct_conns = cats["_struct_conn"]
        if not atom_rows:
            raise PrepError(f"{path.name}: no _atom_site records found")
        sample = atom_rows[0]
        for req in ("Cartn_x", "Cartn_y", "Cartn_z"):
            if req not in sample:
                raise PrepError(f"{path.name}: _atom_site lacks required column {req!r}")
        if "label_atom_id" not in sample and "auth_atom_id" not in sample:
            raise PrepError(f"{path.name}: _atom_site lacks atom name column")
        if "label_comp_id" not in sample and "auth_comp_id" not in sample:
            raise PrepError(f"{path.name}: _atom_site lacks component column")

        models_seen: list[int] = []
        for row in atom_rows:
            m = _to_int(row.get("pdbx_PDB_model_num"))
            m = 1 if m is None else m
            if not models_seen or models_seen[-1] != m:
                if m not in models_seen:
                    models_seen.append(m)
        model_used = 1 if 1 in models_seen else (models_seen[0] if models_seen else 1)

        for idx, row in enumerate(atom_rows):
            m = _to_int(row.get("pdbx_PDB_model_num"))
            m = 1 if m is None else m
            if m != model_used:
                continue
            alt = _clean_null(row.get("label_alt_id"), "")
            if alt not in PRIMARY_ALTLOCS:
                continue
            occ = _to_float(row.get("occupancy"), 1.0)
            if occ <= 0.0:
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
            chain = _clean_null(row.get("auth_asym_id")) or _clean_null(row.get("label_asym_id")) or "A"
            label_asym = _clean_null(row.get("label_asym_id")) or chain
            auth_seq = _to_int(row.get("auth_seq_id"))
            label_seq = _to_int(row.get("label_seq_id"))
            if auth_seq is None:
                auth_seq = label_seq
            if auth_seq is None:
                continue
            ins_code = _clean_null(row.get("pdbx_PDB_ins_code"), "")
            comp_id = (_clean_null(row.get("auth_comp_id")) or _clean_null(row.get("label_comp_id")) or "UNK").upper()
            atom_name = _clean_null(row.get("label_atom_id")) or _clean_null(row.get("auth_atom_id")) or ""
            if not atom_name:
                continue
            element = (_clean_null(row.get("type_symbol")) or re.sub(r"[^A-Za-z]", "", atom_name)[:1] or "C").upper()
            bfactor = _to_float(row.get("B_iso_or_equiv"), 0.0)
            charge = _clean_null(row.get("pdbx_formal_charge"), "?") or "?"
            raw_records.append({
                "order": idx,
                "group_PDB": group_pdb,
                "chain": chain,
                "label_asym_id": label_asym,
                "auth_seq_id": auth_seq,
                "label_seq_id": label_seq,
                "ins_code": ins_code,
                "comp_id": comp_id,
                "atom_name": atom_name,
                "alt": alt,
                "element": element,
                "x": x,
                "y": y,
                "z": z,
                "occ": occ,
                "bfactor": bfactor,
                "charge": charge,
            })
    else:
        in_model = False
        current_model = 1
        found_any_model = False
        for idx, line in enumerate(raw_text.splitlines()):
            rec = line[:6].strip()
            if rec == "MODEL":
                found_any_model = True
                m = _to_int(line[6:].strip())
                current_model = 1 if m is None else m
                in_model = True
                continue
            if rec == "ENDMDL":
                if current_model == 1:
                    break
                in_model = False
                continue
            if found_any_model and current_model != 1:
                continue
            if rec not in ("ATOM", "HETATM"):
                continue
            if len(line) < 54:
                continue
            alt = line[16:17].strip()
            if alt not in PRIMARY_ALTLOCS:
                continue
            occ = _to_float(line[54:60].strip(), 1.0) if len(line) >= 60 else 1.0
            if occ <= 0.0:
                continue
            try:
                auth_seq = int(line[22:26])
                x = float(line[30:38])
                y = float(line[38:46])
                z = float(line[46:54])
            except ValueError:
                continue
            if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
                continue
            chain = line[21:22].strip() or "A"
            ins_code = line[26:27].strip()
            comp_id = line[17:20].strip().upper() or "UNK"
            atom_name = line[12:16].strip()
            if not atom_name:
                continue
            element = (line[76:78].strip() if len(line) >= 78 else "").upper()
            if not element:
                element = re.sub(r"[^A-Za-z]", "", atom_name)[:1].upper() or "C"
            bfactor = _to_float(line[60:66].strip(), 0.0) if len(line) >= 66 else 0.0
            raw_records.append({
                "order": idx,
                "group_PDB": rec,
                "chain": chain,
                "label_asym_id": chain,
                "auth_seq_id": auth_seq,
                "label_seq_id": None,
                "ins_code": ins_code,
                "comp_id": comp_id,
                "atom_name": atom_name,
                "alt": alt,
                "element": element,
                "x": x,
                "y": y,
                "z": z,
                "occ": occ,
                "bfactor": bfactor,
                "charge": "?",
            })

    if not raw_records:
        raise PrepError(f"{path.name}: no valid model {model_used} atom coordinates parsed")

    # Group into residue buckets preserving first-seen order
    res_groups: dict[tuple[str, int, str], dict[str, Any]] = {}
    for rec in raw_records:
        rkey = (rec["chain"], rec["auth_seq_id"], rec["ins_code"])
        bucket = res_groups.get(rkey)
        if bucket is None:
            bucket = {
                "order": rec["order"],
                "chain": rec["chain"],
                "label_asym_id": rec["label_asym_id"],
                "auth_seq_id": rec["auth_seq_id"],
                "label_seq_id": rec["label_seq_id"],
                "ins_code": rec["ins_code"],
                "comp_id": rec["comp_id"],
                "group_PDB": rec["group_PDB"],
                "atoms_by_name": {},
            }
            res_groups[rkey] = bucket
        else:
            if bucket["label_seq_id"] is None and rec["label_seq_id"] is not None:
                bucket["label_seq_id"] = rec["label_seq_id"]
            if rec["group_PDB"] == "ATOM":
                bucket["group_PDB"] = "ATOM"
        # Prefer blank/'.' altloc over 'A' when both exist for the same atom name
        aname = rec["atom_name"]
        prev = bucket["atoms_by_name"].get(aname)
        if prev is None or (prev["alt"] not in ("", ".", "?") and rec["alt"] in ("", ".", "?")):
            bucket["atoms_by_name"][aname] = rec

    chains: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    stripped_hetatms: list[dict[str, Any]] = []

    for bucket in sorted(res_groups.values(), key=lambda b: (b["chain"], b["order"])):
        atom_names = set(bucket["atoms_by_name"])
        comp = bucket["comp_id"]
        is_poly = (
            (bucket["group_PDB"] == "ATOM" and comp not in WATER_RES)
            or (bucket["group_PDB"] == "HETATM" and BACKBONE_REQUIRED <= atom_names and comp not in WATER_RES)
        )
        if not is_poly:
            stripped_hetatms.append({
                "chain": bucket["chain"],
                "auth_seq_id": bucket["auth_seq_id"],
                "ins_code": bucket["ins_code"],
                "comp_id": comp,
                "atom_count": len(bucket["atoms_by_name"]),
                "category": "water" if comp in WATER_RES else "non_polymer_hetatm",
            })
            continue
        atoms_list = []
        for a in sorted(bucket["atoms_by_name"].values(), key=lambda x: x["order"]):
            atoms_list.append({
                "name": a["atom_name"],
                "element": a["element"],
                "x": a["x"],
                "y": a["y"],
                "z": a["z"],
                "occ": a["occ"],
                "bfactor": a["bfactor"],
                "charge": a["charge"],
                "is_heavy": not is_hydrogen(a["element"], a["atom_name"]),
            })
        chains[bucket["chain"]].append({
            "chain": bucket["chain"],
            "label_asym_id": bucket["label_asym_id"],
            "auth_seq_id": bucket["auth_seq_id"],
            "label_seq_id": bucket["label_seq_id"],
            "ins_code": bucket["ins_code"],
            "comp_id": comp,
            "aa1": comp_to_aa1(comp),
            "chirality": comp_chirality(comp),
            "group_PDB": bucket["group_PDB"],
            "atoms": atoms_list,
        })

    if not chains:
        raise PrepError(f"{path.name}: no polymer amino-acid chains found (only non-polymer records present)")

    # Sort residues within each chain cleanly
    for ch, rlist in chains.items():
        if all(r["label_seq_id"] is not None for r in rlist):
            rlist.sort(key=lambda r: (r["label_seq_id"], r["auth_seq_id"], r["ins_code"]))
        else:
            rlist.sort(key=lambda r: (r["auth_seq_id"], r["ins_code"]))
        for seq_idx, r in enumerate(rlist, start=1):
            r["seq_idx"] = seq_idx

    return dict(chains), stripped_hetatms, struct_conns, model_used, fmt


# --------------------------------------------------------------------------- Sequence alignment

def align_to_target_sequence(
    residues: list[dict[str, Any]],
    full_seq: str,
) -> dict[str, Any]:
    """Align observed chain residues onto full_seq (UniProt/construct) to compute exact offsets."""
    clean_full = re.sub(r"[^A-Za-z]", "", full_seq).upper()
    obs_seq = "".join(r["aa1"] for r in residues)
    if not clean_full or not obs_seq:
        return {"aligned": False, "reason": "empty_sequence"}

    # 1. Exact ungapped substring match
    idx = clean_full.find(obs_seq)
    if idx != -1:
        uniprot_positions = [idx + 1 + i for i in range(len(residues))]
        return _summarize_uniprot_alignment(residues, clean_full, uniprot_positions, method="exact_substring")

    # 2. K-mer seed voting on delta = uniprot_pos - auth_seq_id (handles internal missing loops!)
    # Guarded against chains with insertion codes so distinct sites (e.g. 52 and 52A) never collide
    # onto the same UniProt coordinate; those fall through cleanly to 1-to-1 seq_idx voting below.
    has_ins_codes = any(bool(r.get("ins_code")) for r in residues)
    k = 5 if len(obs_seq) >= 5 else max(1, len(obs_seq))
    votes: collections.Counter[int] = collections.Counter()
    kmer_pos: dict[str, list[int]] = collections.defaultdict(list)
    for pos in range(len(clean_full) - k + 1):
        kmer_pos[clean_full[pos:pos + k]].append(pos + 1)  # 1-based

    if not has_ins_codes:
        for i in range(len(obs_seq) - k + 1):
            sub = obs_seq[i:i + k]
            if "X" in sub:
                continue
            auth_num = residues[i]["auth_seq_id"]
            for u_pos in kmer_pos.get(sub, ()):
                votes[u_pos - auth_num] += 1

    if votes and not has_ins_codes:
        best_delta, _count = votes.most_common(1)[0]
        # Verify fraction of residues matching at auth_seq_id + best_delta
        matched = 0
        in_bounds = 0
        positions: list[int | None] = []
        for r in residues:
            u = r["auth_seq_id"] + best_delta
            if 1 <= u <= len(clean_full):
                in_bounds += 1
                positions.append(u)
                if clean_full[u - 1] == r["aa1"] or r["aa1"] == "X":
                    matched += 1
            else:
                positions.append(None)
        if in_bounds > 0 and (matched / len(residues)) >= 0.70:
            return _summarize_uniprot_alignment(residues, clean_full, positions, method="kmer_auth_delta")

    # 3. Fallback: K-mer seed voting on delta = uniprot_pos - seq_idx
    seq_votes: collections.Counter[int] = collections.Counter()
    for i in range(len(obs_seq) - k + 1):
        sub = obs_seq[i:i + k]
        if "X" in sub:
            continue
        for u_pos in kmer_pos.get(sub, ()):
            seq_votes[u_pos - (i + 1)] += 1
    if seq_votes:
        best_delta, _ = seq_votes.most_common(1)[0]
        positions = []
        matched = 0
        for i, r in enumerate(residues):
            u = (i + 1) + best_delta
            if 1 <= u <= len(clean_full):
                positions.append(u)
                if clean_full[u - 1] == r["aa1"] or r["aa1"] == "X":
                    matched += 1
            else:
                positions.append(None)
        if matched / len(residues) >= 0.60:
            return _summarize_uniprot_alignment(residues, clean_full, positions, method="kmer_seq_delta")

    return {"aligned": False, "reason": "no_high_identity_alignment_found", "full_sequence_length": len(clean_full)}


def _summarize_uniprot_alignment(
    residues: list[dict[str, Any]],
    clean_full: str,
    uniprot_positions: list[int | None],
    *,
    method: str,
) -> dict[str, Any]:
    mapped_pairs: list[tuple[int, int, str, bool]] = []  # (uniprot_pos, auth_seq_id, ins_code, aa_match)
    for r, u in zip(residues, uniprot_positions):
        r["uniprot_pos"] = u
        if u is not None:
            aa_ok = (clean_full[u - 1] == r["aa1"]) or (r["aa1"] == "X")
            mapped_pairs.append((u, r["auth_seq_id"], r["ins_code"], aa_ok))
    if not mapped_pairs:
        return {"aligned": False, "reason": "no_positions_in_bounds"}

    offsets = {auth - u for u, auth, _, _ in mapped_pairs}
    has_ins_codes = any(bool(ins) for _, _, ins, _ in mapped_pairs)
    first_u = min(u for u, _, _, _ in mapped_pairs)
    last_u = max(u for u, _, _, _ in mapped_pairs)
    signal_peptide_offset = first_u - 1
    identity = sum(1 for _, _, _, ok in mapped_pairs if ok) / len(mapped_pairs)
    constant_offset = next(iter(offsets)) if (len(offsets) == 1 and not has_ins_codes) else None
    return {
        "aligned": True,
        "method": method,
        "full_sequence_length": len(clean_full),
        "mapped_residue_count": len(mapped_pairs),
        "identity_fraction": round(identity, 4),
        "first_uniprot_pos": first_u,
        "last_uniprot_pos": last_u,
        "signal_peptide_offset": signal_peptide_offset,
        "uniprot_to_auth_offset": constant_offset,
        "explicit_map": (
            [{"from": u, "to": _format_auth_token(auth, ins)} for u, auth, ins, _ in mapped_pairs]
            if constant_offset is None else None
        ),
        "valid_over": [{"start": first_u, "end": last_u}],
    }


# --------------------------------------------------------------------------- Residue selector parsing

def _parse_single_residue_token(token: str, default_chain: str, default_scheme: str) -> dict[str, Any]:
    """Parse one residue selector token supporting colon/slash/paren residue annotations."""
    if ":" in token:
        parts = token.split(":")
        if len(parts) == 3:
            ch = parts[0].strip() or default_chain
            p1, p2 = parts[1].strip(), parts[2].strip()
            m_num = re.fullmatch(r"(-?\d+)([A-Za-z]?)", p1)
            m_res = re.fullmatch(r"[A-Za-z](?:[A-Za-z]{2})?", p2)
            if m_num and m_res:
                return {
                    "chain": ch,
                    "number": int(m_num.group(1)),
                    "insertion_code": m_num.group(2),
                    "scheme": default_scheme,
                    "expected_residue": p2.upper(),
                }
            m_res_alt = re.fullmatch(r"[A-Za-z](?:[A-Za-z]{2})?", p1)
            m_num_alt = re.fullmatch(r"(-?\d+)([A-Za-z]?)", p2)
            if m_res_alt and m_num_alt:
                return {
                    "chain": ch,
                    "number": int(m_num_alt.group(1)),
                    "insertion_code": m_num_alt.group(2),
                    "scheme": default_scheme,
                    "expected_residue": p1.upper(),
                }
            raise PrepError(
                f"Cannot parse residue token {token!r}; expected CHAIN:NUMBER:RES or CHAIN:NUMBER"
            )
        if len(parts) == 2:
            p0, p1 = parts[0].strip(), parts[1].strip()
            # NUMBER:RES (e.g. '17:LEU', '17A:LEU', '37:Q') when p0 is number and p1 is pure residue code
            m_num0 = re.fullmatch(r"(-?\d+)([A-Za-z]?)", p0)
            m_res1 = re.fullmatch(r"[A-Za-z](?:[A-Za-z]{2})?", p1)
            if m_num0 and m_res1:
                return {
                    "chain": default_chain,
                    "number": int(m_num0.group(1)),
                    "insertion_code": m_num0.group(2),
                    "scheme": default_scheme,
                    "expected_residue": p1.upper(),
                }
            ch = p0 or default_chain
            # CHAIN:NUMBER, CHAIN:NUMBER/RES, or CHAIN:NUMBER(RES)
            m_cn = re.fullmatch(
                r"(-?\d+)([A-Za-z]?)(?:/([A-Za-z](?:[A-Za-z]{2})?)|\(([A-Za-z](?:[A-Za-z]{2})?)\))?",
                p1,
            )
            if m_cn:
                annot = m_cn.group(3) or m_cn.group(4)
                return {
                    "chain": ch,
                    "number": int(m_cn.group(1)),
                    "insertion_code": m_cn.group(2),
                    "scheme": default_scheme,
                    "expected_residue": annot.upper() if annot else None,
                }
            # CHAIN:RES_NUMBER (e.g. 'A:LEU17', 'A:GLN37', 'A:S160', 'A:Q37', 'A:LEU_17')
            m_rn = re.fullmatch(r"([A-Za-z](?:[A-Za-z]{2})?)_?(-?\d+)([A-Za-z]?)", p1)
            if m_rn:
                return {
                    "chain": ch,
                    "number": int(m_rn.group(2)),
                    "insertion_code": m_rn.group(3),
                    "scheme": default_scheme,
                    "expected_residue": m_rn.group(1).upper(),
                }
            raise PrepError(
                f"Cannot parse residue token {token!r}; expected CHAIN:NUMBER, CHAIN:NUMBER:RES, or CHAIN:RES_NUMBER"
            )
        raise PrepError(f"Cannot parse residue token {token!r}; too many ':' separators")

    # Uncolonized NUMBER, NUMBER/RES, or NUMBER(RES) (e.g. '45', '17A', '160/SER', '17(LEU)')
    m_num_only = re.fullmatch(
        r"(-?\d+)([A-Za-z]?)(?:/([A-Za-z](?:[A-Za-z]{2})?)|\(([A-Za-z](?:[A-Za-z]{2})?)\))?",
        token,
    )
    if m_num_only:
        annot = m_num_only.group(3) or m_num_only.group(4)
        return {
            "chain": default_chain,
            "number": int(m_num_only.group(1)),
            "insertion_code": m_num_only.group(2),
            "scheme": default_scheme,
            "expected_residue": annot.upper() if annot else None,
        }

    # Uncolonized prefix + number: either 3-letter AA ('LEU17', 'SER160') or CHAIN+NUMBER ('A45', 'A45/LEU')
    m_pref = re.fullmatch(
        r"([A-Za-z]+)(-?\d+)([A-Za-z]?)(?:/([A-Za-z](?:[A-Za-z]{2})?)|\(([A-Za-z](?:[A-Za-z]{2})?)\))?",
        token,
    )
    if m_pref:
        prefix, num_str, icode = m_pref.group(1), m_pref.group(2), m_pref.group(3)
        annot = m_pref.group(4) or m_pref.group(5)
        if len(prefix) == 3 and prefix.upper() in ALL_AA3:
            if annot:
                raise PrepError(f"Ambiguous residue token {token!r}; specify CHAIN:NUMBER:RES explicitly")
            return {
                "chain": default_chain,
                "number": int(num_str),
                "insertion_code": icode,
                "scheme": default_scheme,
                "expected_residue": prefix.upper(),
            }
        return {
            "chain": prefix,
            "number": int(num_str),
            "insertion_code": icode,
            "scheme": default_scheme,
            "expected_residue": annot.upper() if annot else None,
        }

    raise PrepError(f"Cannot parse residue token {token!r}; expected CHAIN:NUMBER or NUMBER")


def parse_residue_selectors(raw: str, default_chain: str, default_scheme: str) -> list[dict[str, Any]]:
    """Parse comma-separated ('A:45,A:48', 'A:17:LEU', 'A:LEU17', 'LEU17', '45', 'A45') or JSON list selectors."""
    text = raw.strip()
    if not text:
        return []
    out: list[dict[str, Any]] = []
    if text.startswith("["):
        try:
            items = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PrepError(f"Invalid JSON residue selector list {raw!r}: {exc}") from exc
        if not isinstance(items, list):
            raise PrepError("JSON residue selector must be a list")
        for item in items:
            if isinstance(item, dict):
                ch = str(item.get("chain") or default_chain).strip()
                num = item.get("number")
                if num is None and "residue_number" in item:
                    raise PrepError("Use 'number' (not 'residue_number') in residue_ref objects")
                if isinstance(num, bool) or not isinstance(num, int):
                    raise PrepError(f"Residue selector 'number' must be an integer, got {num!r}")
                out.append({
                    "chain": ch,
                    "number": num,
                    "insertion_code": str(item.get("insertion_code") or "").strip(),
                    "scheme": str(item.get("scheme") or default_scheme).strip(),
                    "expected_residue": str(item.get("expected_residue") or "").strip().upper() or None,
                })
            elif isinstance(item, (str, int)):
                out.extend(parse_residue_selectors(str(item), default_chain, default_scheme))
            else:
                raise PrepError(f"Unsupported residue selector entry {item!r}")
        return out

    normalized = re.sub(r"(?<=\w)\s*\(\s*([A-Za-z]{1,3})\s*\)", r"(\1)", text)
    for part in re.split(r"[,;\s]+", normalized):
        token = part.strip()
        if not token:
            continue
        out.append(_parse_single_residue_token(token, default_chain, default_scheme))
    return out


def resolve_selector(
    sel: dict[str, Any],
    selected_chains: dict[str, list[dict[str, Any]]],
    role_label: str,
) -> dict[str, Any]:
    """Resolve one residue selector fail-closed against the selected target chains."""
    ch = sel["chain"]
    if ch not in selected_chains:
        raise PrepError(
            f"{role_label} residue {ch}:{sel['number']} names chain {ch!r}, which is not in "
            f"prepared target chains {sorted(selected_chains)}"
        )
    scheme = sel["scheme"]
    num = sel["number"]
    icode = sel.get("insertion_code", "")
    matches = []
    for r in selected_chains[ch]:
        if scheme == "author":
            if r["auth_seq_id"] == num and r["ins_code"] == icode:
                matches.append(r)
        elif scheme == "label":
            lbl = r["label_seq_id"] if r["label_seq_id"] is not None else r["seq_idx"]
            if lbl == num:
                matches.append(r)
        elif scheme == "uniprot":
            if r.get("uniprot_pos") == num:
                matches.append(r)
        else:
            raise PrepError(f"Unsupported numbering scheme {scheme!r} for {role_label}")

    if not matches:
        rlist = selected_chains[ch]
        auth_span = f"{rlist[0]['auth_seq_id']}..{rlist[-1]['auth_seq_id']}"
        extra = ""
        if scheme == "uniprot":
            u_vals = [r["uniprot_pos"] for r in rlist if r.get("uniprot_pos") is not None]
            extra = (
                f" (aligned UniProt span {min(u_vals)}..{max(u_vals)})"
                if u_vals else " (no UniProt alignment available; supply --target-sequence)"
            )
        raise PrepError(
            f"{role_label} residue {ch}:{num}{icode} (scheme={scheme}) does not exist in "
            f"target chain {ch} (author span {auth_span}, {len(rlist)} observed residues){extra}"
        )

    res = matches[0]
    expected = sel.get("expected_residue")
    if expected:
        if len(expected) == 3:
            want = comp_to_aa1(expected)
            ok = (res["comp_id"] == expected) or (want != "X" and res["aa1"] == want)
        else:
            ok = (res["aa1"] == expected) or (res["comp_id"] == expected)
        if not ok:
            raise PrepError(
                f"{role_label} residue {ch}:{num}{icode} is {res['comp_id']} ({res['aa1']}) in coordinates, "
                f"disagreeing with expected_residue={expected!r}"
            )
    return res


def make_residue_ref(res: dict[str, Any]) -> dict[str, Any]:
    ref: dict[str, Any] = {
        "chain": res["chain"],
        "number": int(res["auth_seq_id"]),
        "scheme": "author",
    }
    if res["ins_code"]:
        ref["insertion_code"] = res["ins_code"]
    if re.fullmatch(r"[A-Z]{1,3}", res["comp_id"]):
        ref["expected_residue"] = res["comp_id"]
    return ref


# --------------------------------------------------------------------------- Auto surface hotspots

def _res_heavy_coords(res: dict[str, Any]) -> list[tuple[float, float, float]]:
    pts = [(a["x"], a["y"], a["z"]) for a in res["atoms"] if a["is_heavy"]]
    return pts if pts else [(a["x"], a["y"], a["z"]) for a in res["atoms"]]


def _res_ca_or_center(res: dict[str, Any]) -> tuple[float, float, float]:
    for a in res["atoms"]:
        if a["name"] == "CA":
            return (a["x"], a["y"], a["z"])
    pts = _res_heavy_coords(res)
    n = len(pts)
    return (sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n, sum(p[2] for p in pts) / n)


def _min_heavy_dist(res_a: dict[str, Any], res_b: dict[str, Any]) -> float:
    pa = _res_heavy_coords(res_a)
    pb = _res_heavy_coords(res_b)
    best_sq = float("inf")
    for ax, ay, az in pa:
        for bx, by, bz in pb:
            dx = ax - bx
            dy = ay - by
            dz = az - bz
            d2 = dx * dx + dy * dy + dz * dz
            if d2 < best_sq:
                best_sq = d2
    return math.sqrt(best_sq)


def auto_select_surface_hotspots(
    selected_chains: dict[str, list[dict[str, Any]]],
    forbidden_res: list[dict[str, Any]],
    min_forbidden_dist: float = 8.0,
    patch_size: int = 6,
    all_input_chains: dict[str, list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Select a spatially coherent surface-exposed patch >= 8 A from all forbidden residues.

    When all_input_chains has additional oligomer subunit chains (or multiple chains exist),
    CN10 is computed across all polymer CA atoms in all_input_chains and residues with any heavy
    atom within < 5.0 A of another subunit chain are excluded (with graceful fallback for tiny
    complexes). Extreme N/C-terminal 2 residues are also avoided when internal residues exist.
    """
    all_res = [r for ch in sorted(selected_chains) for r in selected_chains[ch]]
    if not all_res:
        return []
    context_chains = all_input_chains if all_input_chains is not None else selected_chains
    forbidden_keys = {(r["chain"], r["auth_seq_id"], r["ins_code"]) for r in forbidden_res}
    ca_coords = [_res_ca_or_center(r) for r in all_res]
    context_ca = [
        ((r["chain"], r["auth_seq_id"], r["ins_code"]), _res_ca_or_center(r))
        for ch in sorted(context_chains)
        for r in context_chains[ch]
    ]

    # Compute CN10 (number of other polymer CA within 10 A across all_input_chains)
    cn10: list[int] = []
    for i, r in enumerate(all_res):
        rkey = (r["chain"], r["auth_seq_id"], r["ins_code"])
        c1 = ca_coords[i]
        cnt = 0
        for okey, c2 in context_ca:
            if okey != rkey and math.dist(c1, c2) <= 10.0:
                cnt += 1
        cn10.append(cnt)

    # Precompute heavy-atom coordinates per chain when oligomer partner chains exist
    has_other_chains = len(context_chains) > 1
    other_chain_geom: dict[str, list[tuple[tuple[float, float, float], list[tuple[float, float, float]], float]]] = {}
    if has_other_chains:
        for ch, rlist in context_chains.items():
            geom_list = []
            for or_res in rlist:
                oca = _res_ca_or_center(or_res)
                opts = _res_heavy_coords(or_res)
                omax_r = max((math.dist(oca, p) for p in opts), default=0.0)
                geom_list.append((oca, opts, omax_r))
            other_chain_geom[ch] = geom_list

    candidates: list[tuple[int, float, int, bool, bool, bool]] = []
    for i, r in enumerate(all_res):
        rkey = (r["chain"], r["auth_seq_id"], r["ins_code"])
        if rkey in forbidden_keys:
            continue
        if forbidden_res:
            min_f = float("inf")
            for f_res in forbidden_res:
                d = _min_heavy_dist(r, f_res)
                if d < min_f:
                    min_f = d
                    if min_f < min_forbidden_dist:
                        break
            far_from_forbidden = min_f >= min_forbidden_dist
        else:
            min_f = 999.0
            far_from_forbidden = True

        not_at_interface = True
        if has_other_chains:
            rca = ca_coords[i]
            rpts = _res_heavy_coords(r)
            rmax_r = max((math.dist(rca, p) for p in rpts), default=0.0)
            for other_ch, geom_list in other_chain_geom.items():
                if other_ch == r["chain"]:
                    continue
                for oca, opts, omax_r in geom_list:
                    if math.dist(rca, oca) > rmax_r + omax_r + 5.01:
                        continue
                    close = False
                    for ax, ay, az in rpts:
                        for bx, by, bz in opts:
                            dx = ax - bx
                            dy = ay - by
                            dz = az - bz
                            if dx * dx + dy * dy + dz * dz < 25.0:
                                close = True
                                break
                        if close:
                            break
                    if close:
                        not_at_interface = False
                        break
                if not not_at_interface:
                    break

        chain_len = len(selected_chains[r["chain"]])
        not_terminal = not (chain_len > 12 and (r["seq_idx"] <= 2 or r["seq_idx"] > chain_len - 2))
        candidates.append((cn10[i], -min_f, i, far_from_forbidden, not_at_interface, not_terminal))

    # Graceful fallback: strict -> allow termini -> allow subunit interface -> tiny-peptide relax
    eligible: list[tuple[int, float, int]] = []
    for pred in (
        lambda c: c[3] and c[4] and c[5],
        lambda c: c[3] and c[4],
        lambda c: c[3] and c[5],
        lambda c: c[3],
        lambda c: c[4],
        lambda c: True,
    ):
        eligible = [(c[0], c[1], c[2]) for c in candidates if pred(c)]
        if eligible:
            break
    if not eligible:
        return []

    eligible.sort()
    anchor_idx = eligible[0][2]
    anchor_ca = ca_coords[anchor_idx]
    eligible_indices = [idx for _, _, idx in eligible]

    # Grow a spatially coherent surface patch within 12 A of anchor, favoring low CN10
    neighbors = [
        (cn10[idx], math.dist(anchor_ca, ca_coords[idx]), idx)
        for idx in eligible_indices
        if idx != anchor_idx and math.dist(anchor_ca, ca_coords[idx]) <= 12.0
    ]
    neighbors.sort()
    chosen_indices = [anchor_idx] + [idx for _, _, idx in neighbors[: max(0, patch_size - 1)]]

    # If patch is smaller than desired, top up with closest eligible exposed residues
    if len(chosen_indices) < min(patch_size, len(eligible_indices)):
        rest = [
            (math.dist(anchor_ca, ca_coords[idx]), cn10[idx], idx)
            for idx in eligible_indices
            if idx not in chosen_indices
        ]
        rest.sort()
        for _, _, idx in rest:
            if len(chosen_indices) >= patch_size:
                break
            chosen_indices.append(idx)

    chosen = [all_res[idx] for idx in chosen_indices]
    chosen.sort(key=lambda r: (r["chain"], r["seq_idx"]))
    return chosen


# --------------------------------------------------------------------------- Clean mmCIF writer

def _cif_val(val: str) -> str:
    if not val:
        return "?"
    if any(ch in val for ch in (" ", "\t", "'", '"')):
        return "'" + val.replace("'", "") + "'"
    return val


def write_prepared_mmcif(
    out_path: Path,
    target_id: str,
    selected_chains: dict[str, list[dict[str, Any]]],
    struct_conns: list[dict[str, str]],
) -> None:
    """Write a clean, standards-compliant mmCIF with sequential _entity_poly_seq and preserved auth numbering."""
    safe_block = re.sub(r"[^A-Za-z0-9_.-]", "_", target_id) or "target"
    lines: list[str] = [
        f"data_{safe_block}",
        "#",
        f"_entry.id {safe_block}",
        "#",
    ]

    chain_names = sorted(selected_chains)
    # _entity
    lines.extend(["loop_", "_entity.id", "_entity.type"])
    for ent_idx, _ch in enumerate(chain_names, start=1):
        lines.append(f"{ent_idx} polymer")
    lines.append("#")

    # _entity_poly
    lines.extend([
        "loop_",
        "_entity_poly.entity_id",
        "_entity_poly.type",
        "_entity_poly.pdbx_strand_id",
        "_entity_poly.pdbx_seq_one_letter_code_can",
    ])
    for ent_idx, ch in enumerate(chain_names, start=1):
        seq_can = "".join(r["aa1"] for r in selected_chains[ch])
        lines.append(f"{ent_idx} 'polypeptide(L)' {_cif_val(ch)} {seq_can}")
    lines.append("#")

    # _entity_poly_seq (1..N observed residues, matching label_seq_id cleanly)
    lines.extend([
        "loop_",
        "_entity_poly_seq.entity_id",
        "_entity_poly_seq.num",
        "_entity_poly_seq.mon_id",
        "_entity_poly_seq.hetero",
    ])
    for ent_idx, ch in enumerate(chain_names, start=1):
        for r in selected_chains[ch]:
            lines.append(f"{ent_idx} {r['seq_idx']} {r['comp_id']} n")
    lines.append("#")

    # _struct_asym
    lines.extend(["loop_", "_struct_asym.id", "_struct_asym.entity_id"])
    for ent_idx, ch in enumerate(chain_names, start=1):
        lines.append(f"{_cif_val(ch)} {ent_idx}")
    lines.append("#")

    # Preserve _struct_conn records whose both partners belong to kept chains
    chain_auth_to_seq: dict[tuple[str, int, str], dict[str, Any]] = {}
    chain_label_to_seq: dict[tuple[str, int], dict[str, Any]] = {}
    for ch in chain_names:
        for r in selected_chains[ch]:
            chain_auth_to_seq[(ch, r["auth_seq_id"], r["ins_code"])] = r
            if r["label_seq_id"] is not None:
                chain_label_to_seq[(r["label_asym_id"], r["label_seq_id"])] = r

    kept_conns: list[dict[str, str]] = []
    for row in struct_conns:
        def _match_partner(prefix: str) -> dict[str, Any] | None:
            ach = _clean_null(row.get(f"{prefix}_auth_asym_id"))
            aseq = _to_int(row.get(f"{prefix}_auth_seq_id"))
            ains = _clean_null(row.get(f"pdbx_{prefix}_PDB_ins_code"), "")
            if ach and aseq is not None and (ach, aseq, ains) in chain_auth_to_seq:
                return chain_auth_to_seq[(ach, aseq, ains)]
            lch = _clean_null(row.get(f"{prefix}_label_asym_id"))
            lseq = _to_int(row.get(f"{prefix}_label_seq_id"))
            if lch and lseq is not None and (lch, lseq) in chain_label_to_seq:
                return chain_label_to_seq[(lch, lseq)]
            if lch and lseq is not None and (lch, lseq, "") in chain_auth_to_seq:
                return chain_auth_to_seq[(lch, lseq, "")]
            return None

        r1 = _match_partner("ptnr1")
        r2 = _match_partner("ptnr2")
        if r1 is None or r2 is None:
            continue
        a1 = _clean_null(row.get("ptnr1_label_atom_id")) or _clean_null(row.get("ptnr1_auth_atom_id"))
        a2 = _clean_null(row.get("ptnr2_label_atom_id")) or _clean_null(row.get("ptnr2_auth_atom_id"))
        if not a1 or not a2:
            continue
        kept_conns.append({
            "id": _clean_null(row.get("id")) or f"conn{len(kept_conns) + 1}",
            "conn_type_id": _clean_null(row.get("conn_type_id")) or "covale",
            "p1_ch": r1["chain"],
            "p1_comp": r1["comp_id"],
            "p1_lseq": str(r1["seq_idx"]),
            "p1_aseq": str(r1["auth_seq_id"]),
            "p1_ins": r1["ins_code"] if r1["ins_code"] else "?",
            "p1_atom": a1,
            "p1_sym": _clean_null(row.get("ptnr1_symmetry")) or "1_555",
            "p2_ch": r2["chain"],
            "p2_comp": r2["comp_id"],
            "p2_lseq": str(r2["seq_idx"]),
            "p2_aseq": str(r2["auth_seq_id"]),
            "p2_ins": r2["ins_code"] if r2["ins_code"] else "?",
            "p2_atom": a2,
            "p2_sym": _clean_null(row.get("ptnr2_symmetry")) or "1_555",
        })

    if kept_conns:
        lines.extend([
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
            "_struct_conn.pdbx_ptnr1_PDB_ins_code",
            "_struct_conn.ptnr1_symmetry",
            "_struct_conn.ptnr2_label_asym_id",
            "_struct_conn.ptnr2_label_comp_id",
            "_struct_conn.ptnr2_label_seq_id",
            "_struct_conn.ptnr2_label_atom_id",
            "_struct_conn.ptnr2_auth_asym_id",
            "_struct_conn.ptnr2_auth_comp_id",
            "_struct_conn.ptnr2_auth_seq_id",
            "_struct_conn.pdbx_ptnr2_PDB_ins_code",
            "_struct_conn.ptnr2_symmetry",
        ])
        for c in kept_conns:
            lines.append(
                f"{_cif_val(c['id'])} {_cif_val(c['conn_type_id'])} "
                f"{_cif_val(c['p1_ch'])} {c['p1_comp']} {c['p1_lseq']} {_cif_val(c['p1_atom'])} "
                f"{_cif_val(c['p1_ch'])} {c['p1_comp']} {c['p1_aseq']} {c['p1_ins']} {c['p1_sym']} "
                f"{_cif_val(c['p2_ch'])} {c['p2_comp']} {c['p2_lseq']} {_cif_val(c['p2_atom'])} "
                f"{_cif_val(c['p2_ch'])} {c['p2_comp']} {c['p2_aseq']} {c['p2_ins']} {c['p2_sym']}"
            )
        lines.append("#")

    # _atom_site
    lines.extend([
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
    ])
    atom_serial = 0
    for ent_idx, ch in enumerate(chain_names, start=1):
        for r in selected_chains[ch]:
            ins = r["ins_code"] if r["ins_code"] else "?"
            for a in r["atoms"]:
                atom_serial += 1
                aname = _cif_val(a["name"])
                lines.append(
                    f"{r['group_PDB']} {atom_serial} {a['element']} {aname} . "
                    f"{r['comp_id']} {_cif_val(ch)} {ent_idx} {r['seq_idx']} {ins} "
                    f"{a['x']:.3f} {a['y']:.3f} {a['z']:.3f} "
                    f"{a['occ']:.2f} {a['bfactor']:.2f} {a['charge']} "
                    f"{r['auth_seq_id']} {r['comp_id']} {_cif_val(ch)} {aname} 1"
                )
    lines.append("#")
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- Main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-id", required=True)
    ap.add_argument("--target-chains", required=True)
    ap.add_argument("--hotspots", required=True)
    ap.add_argument("--forbidden-residues", required=True)
    ap.add_argument("--forbidden-clearance-angstrom", required=True, type=float)
    ap.add_argument("--chemistry", required=True)
    ap.add_argument("--length-min", required=True, type=int)
    ap.add_argument("--length-max", required=True, type=int)
    ap.add_argument("--excluded-amino-acids", required=True)
    ap.add_argument("--target-sequence", required=True)
    ap.add_argument("--numbering-scheme", required=True, choices=("author", "label", "uniprot"))
    ap.add_argument(
        "--hotspot-origin",
        default="",
        choices=("", "pi_specified", "researcher_explicit", "auto_surface_heuristic"),
    )
    ap.add_argument("--require-site-contact", default="auto", choices=("auto", "true", "false"))
    ap.add_argument("--min-hotspot-hits", default=1, type=int)
    ap.add_argument("--min-hotspot-coverage", default=0.0, type=float)
    ap.add_argument("--require-pose-preservation", default="false", choices=("false", "true"))
    ap.add_argument("--max-pose-rmsd-angstrom", default=5.0, type=float)
    ap.add_argument(
        "--divergence-adjudication-policy",
        choices=("unanimous_pass", "conformer_scoped_unanimous"),
        default="unanimous_pass",
        help="Freeze how distinct evaluations of the same molecule are reported.",
    )
    ap.add_argument("--goal-version", default=1, type=int)
    ap.add_argument("--branch-revision", default="")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    if not math.isfinite(args.forbidden_clearance_angstrom) or not (0.0 < args.forbidden_clearance_angstrom <= 100.0):
        raise PrepError("forbidden_clearance_angstrom must be a finite number in (0, 100]")
    if args.min_hotspot_hits < 0:
        raise PrepError("min_hotspot_hits must be >= 0")
    if not math.isfinite(args.min_hotspot_coverage) or not (0.0 <= args.min_hotspot_coverage <= 1.0):
        raise PrepError("min_hotspot_coverage must be a finite number in [0.0, 1.0]")
    if not math.isfinite(args.max_pose_rmsd_angstrom) or not (0.0 < args.max_pose_rmsd_angstrom <= 100.0):
        raise PrepError("max_pose_rmsd_angstrom must be a finite number in (0, 100]")
    if args.goal_version < 1:
        raise PrepError("goal_version must be >= 1")

    out = args.out
    out.mkdir(parents=True, exist_ok=True)

    chains, stripped_hetatms, struct_conns, model_used, _in_fmt = parse_structure(args.structure)

    # Select requested target chains (fail-closed if requested chain is absent)
    raw_chains = args.target_chains.strip()
    if not raw_chains or raw_chains in ("*", "all", "ALL"):
        wanted_chains = sorted(chains)
    else:
        wanted_chains = [c.strip() for c in re.split(r"[,;\s]+", raw_chains) if c.strip()]
        missing_chains = [c for c in wanted_chains if c not in chains]
        if missing_chains:
            raise PrepError(
                f"Requested target chain(s) {missing_chains} not present in {args.structure.name}; "
                f"available polymer chains: {sorted(chains)}"
            )
    selected_chains = {c: chains[c] for c in dict.fromkeys(wanted_chains)}
    default_chain = wanted_chains[0]

    # Parse residue selectors early and auto-include any co-present oligomer chains referenced
    forbidden_selectors = parse_residue_selectors(args.forbidden_residues, default_chain, args.numbering_scheme)
    hotspot_selectors = parse_residue_selectors(args.hotspots, default_chain, args.numbering_scheme)
    auto_included_chains: list[str] = []
    for sel in [*forbidden_selectors, *hotspot_selectors]:
        ch = sel["chain"]
        if ch in chains and ch not in selected_chains:
            selected_chains[ch] = chains[ch]
            auto_included_chains.append(ch)

    # Build per-chain crosswalk & optional UniProt alignment
    crosswalk_chains: dict[str, Any] = {}
    numbering_entries: list[dict[str, Any]] = []
    offset_gap_count = 0

    for ch, rlist in selected_chains.items():
        auth_gaps = 0
        label_gaps = 0
        rows = []
        auth_minus_seq_vals = set()
        auth_minus_label_vals = set()
        for prev, curr in zip(rlist, rlist[1:]):
            if curr["auth_seq_id"] - prev["auth_seq_id"] > 1:
                auth_gaps += 1
            if prev["label_seq_id"] is not None and curr["label_seq_id"] is not None:
                if curr["label_seq_id"] - prev["label_seq_id"] > 1:
                    label_gaps += 1

        uniprot_info = (
            align_to_target_sequence(rlist, args.target_sequence)
            if args.target_sequence.strip()
            else {"aligned": False, "reason": "target_sequence_not_supplied"}
        )

        for r in rlist:
            obs_lbl = r["label_seq_id"] if r["label_seq_id"] is not None else r["seq_idx"]
            off_seq = r["auth_seq_id"] - r["seq_idx"]
            off_lbl = r["auth_seq_id"] - obs_lbl
            auth_minus_seq_vals.add(off_seq)
            auth_minus_label_vals.add(off_lbl)
            rows.append({
                "seq_idx": r["seq_idx"],
                "label_seq_id": r["label_seq_id"],
                "auth_seq_id": r["auth_seq_id"],
                "ins_code": r["ins_code"],
                "comp_id": r["comp_id"],
                "aa1": r["aa1"],
                "chirality": r["chirality"],
                "group_PDB": r["group_PDB"],
                "offset_auth_minus_seq": off_seq,
                "uniprot_pos": r.get("uniprot_pos"),
            })

        # Add label -> author crosswalk entry for TargetSpec.
        # Whenever any residue in this chain carries an insertion code, emit explicit_map with
        # insertion-code-bearing author tokens (e.g., 52 vs "52A") rather than flattening to int
        # or collapsing onto a scalar offset.
        has_ins_codes = any(bool(r["ins_code"]) for r in rlist)
        lbl_entry: dict[str, Any] = {
            "chain": ch,
            "from_scheme": "label",
            "to_scheme": "author",
            "valid_over": [{"start": 1, "end": len(rlist)}],
        }
        if len(auth_minus_seq_vals) == 1 and not has_ins_codes:
            lbl_entry["offset"] = next(iter(auth_minus_seq_vals))
        else:
            lbl_entry["explicit_map"] = [
                {"from": r["seq_idx"], "to": _format_auth_token(r["auth_seq_id"], r["ins_code"])}
                for r in rlist
            ]
        numbering_entries.append(lbl_entry)

        # Add uniprot -> author crosswalk entry when aligned
        uniprot_leading_offset = 0
        if uniprot_info.get("aligned"):
            uniprot_leading_offset = max(0, int(uniprot_info["signal_peptide_offset"]))
            u_entry: dict[str, Any] = {
                "chain": ch,
                "from_scheme": "uniprot",
                "to_scheme": "author",
                "valid_over": uniprot_info["valid_over"],
            }
            if uniprot_info["uniprot_to_auth_offset"] is not None:
                u_entry["offset"] = int(uniprot_info["uniprot_to_auth_offset"])
            else:
                u_entry["explicit_map"] = uniprot_info["explicit_map"]
            numbering_entries.append(u_entry)

        chain_gaps = auth_gaps + (1 if uniprot_leading_offset > 0 else 0)
        offset_gap_count += chain_gaps
        crosswalk_chains[ch] = {
            "residue_count": len(rlist),
            "observed_sequence": "".join(r["aa1"] for r in rlist),
            "auth_seq_range": [rlist[0]["auth_seq_id"], rlist[-1]["auth_seq_id"]],
            "internal_auth_gaps": auth_gaps,
            "internal_label_gaps": label_gaps,
            "insertion_code_count": sum(1 for r in rlist if r["ins_code"]),
            "constant_offset_auth_minus_seq": (
                next(iter(auth_minus_seq_vals))
                if (len(auth_minus_seq_vals) == 1 and not has_ins_codes)
                else None
            ),
            "constant_offset_auth_minus_orig_label": (
                next(iter(auth_minus_label_vals))
                if (len(auth_minus_label_vals) == 1 and not has_ins_codes)
                else None
            ),
            "d_amino_acid_count": sum(1 for r in rlist if r["chirality"] == "D"),
            "modified_residue_count": sum(1 for r in rlist if r["chirality"] == "modified"),
            "uniprot_alignment": uniprot_info,
            "residues": rows,
        }

    # Resolve forbidden residues first (fail-closed!)
    forbidden_resolved = [resolve_selector(sel, selected_chains, "forbidden") for sel in forbidden_selectors]
    # Deduplicate preserving order
    seen_forb: set[tuple[str, int, str]] = set()
    forbidden_unique: list[dict[str, Any]] = []
    for r in forbidden_resolved:
        k = (r["chain"], r["auth_seq_id"], r["ins_code"])
        if k not in seen_forb:
            seen_forb.add(k)
            forbidden_unique.append(r)

    # Validate hotspot_origin and require_site_contact before resolving hotspots (fail-closed!)
    has_explicit_hotspots = bool(hotspot_selectors)
    raw_origin = args.hotspot_origin.strip()
    if not raw_origin:
        hotspot_origin = "researcher_explicit" if has_explicit_hotspots else "auto_surface_heuristic"
    else:
        hotspot_origin = raw_origin
        if not has_explicit_hotspots and hotspot_origin in ("pi_specified", "researcher_explicit"):
            raise PrepError(
                f"Contradictory hotspot parameters: hotspot_origin={hotspot_origin!r} requires non-empty hotspots"
            )
        if has_explicit_hotspots and hotspot_origin == "auto_surface_heuristic":
            raise PrepError(
                "Contradictory hotspot parameters: hotspot_origin='auto_surface_heuristic' conflicts with explicit hotspots"
            )

    req_site_raw = args.require_site_contact.strip().lower()
    if req_site_raw == "true" and hotspot_origin == "auto_surface_heuristic":
        raise PrepError(
            "Refused: require_site_contact='true' is forbidden when hotspot_origin='auto_surface_heuristic'"
        )
    if req_site_raw == "true" and not has_explicit_hotspots:
        raise PrepError("Refused: require_site_contact='true' requires explicit non-empty hotspots")

    # Resolve hotspots (explicit fail-closed OR auto surface non-forbidden)
    if hotspot_selectors:
        hotspot_mode = "explicit_validated"
        hotspot_resolved = [resolve_selector(sel, selected_chains, "hotspot") for sel in hotspot_selectors]
        seen_hot: set[tuple[str, int, str]] = set()
        hotspot_unique: list[dict[str, Any]] = []
        for r in hotspot_resolved:
            k = (r["chain"], r["auth_seq_id"], r["ins_code"])
            if k in seen_forb:
                raise PrepError(
                    f"Requested hotspot {r['chain']}:{r['auth_seq_id']}{r['ins_code']} overlaps a declared forbidden residue"
                )
            if k not in seen_hot:
                seen_hot.add(k)
                hotspot_unique.append(r)
    else:
        hotspot_mode = "auto_surface_non_forbidden"
        hotspot_unique = auto_select_surface_hotspots(
            selected_chains,
            forbidden_unique,
            min_forbidden_dist=8.0,
            patch_size=6,
            all_input_chains=chains,
        )

    if req_site_raw == "auto":
        site_contact_required = bool(
            hotspot_origin in ("pi_specified", "researcher_explicit") and len(hotspot_unique) > 0
        )
    else:
        site_contact_required = (req_site_raw == "true")
    pose_preservation_required = (args.require_pose_preservation.strip().lower() == "true")

    if site_contact_required and pose_preservation_required:
        applicable_scope = "complex_site_and_pose"
    elif site_contact_required:
        applicable_scope = "complex_site_targeted"
    elif pose_preservation_required:
        applicable_scope = "complex_pose_targeted"
    else:
        applicable_scope = "complex_geometry_only"

    if args.chemistry == "linear":
        bond_range = None
    elif args.chemistry == "disulfide":
        bond_range = list(DISULFIDE_BOND_RANGE)
    else:
        bond_range = list(AMIDE_BOND_RANGE)

    criteria_dimensions: dict[str, Any] = {
        "geometry": {
            "required": True,
            "closure_required": args.chemistry != "linear",
            "chemistry": args.chemistry,
            "bond_range_angstrom": bond_range,
            "min_clash_angstrom": 2.0,
            "forbidden_clearance_angstrom": float(args.forbidden_clearance_angstrom),
        },
        "site_contact": {
            "required": bool(site_contact_required),
            "hotspot_origin": hotspot_origin,
            "contact_cutoff_angstrom": 4.0,
            "min_hotspot_hits": int(args.min_hotspot_hits),
            "min_hotspot_coverage": float(args.min_hotspot_coverage),
        },
        "pose_preservation": {
            "required": bool(pose_preservation_required),
            "max_pose_rmsd_angstrom": float(args.max_pose_rmsd_angstrom),
        },
    }

    embedded_criteria: dict[str, Any] = {
        "criteria_version": CRITERIA_VERSION,
        "frozen_at_goal_version": int(args.goal_version),
        "frozen_at_branch_revision": args.branch_revision,
        "applicable_scope": applicable_scope,
        "dimensions": criteria_dimensions,
        "confidence_gates": [],
    }

    # Write clean prepared-target.cif
    prepared_cif = out / "prepared-target.cif"
    write_prepared_mmcif(prepared_cif, args.target_id, selected_chains, struct_conns)
    prepared_sha = sha256_file(prepared_cif)

    # Clean excluded amino acids (strict ^[A-Z]*$ per science_io.schema.json)
    raw_excl = args.excluded_amino_acids.strip().upper()
    if raw_excl:
        excl_tokens = [t.strip() for t in re.split(r"[,;\s]+", raw_excl) if t.strip()]
        excl_letters: list[str] = []
        for tok in excl_tokens:
            if len(tok) == 3 and tok in L_AA3:
                excl_letters.append(L_AA3[tok])
            else:
                for ch_c in tok:
                    if "A" <= ch_c <= "Z":
                        excl_letters.append(ch_c)
        excluded_aa = "".join(sorted(set(excl_letters)))
    else:
        excluded_aa = ""

    # Build gx.target_spec/2 for the existing generation capability.
    entities = []
    for ch, rlist in selected_chains.items():
        seq_str = "".join(r["aa1"] for r in rlist)
        ent: dict[str, Any] = {
            "chain": ch,
            "role": "target",
            "molecule": "peptide" if len(rlist) <= 30 else "protein",
            "sequence_scheme": "deposited_observed",
            "label_asym_id": ch,
        }
        if seq_str and re.fullmatch(r"[A-Za-z]+", seq_str):
            ent["sequence"] = seq_str
        entities.append(ent)

    target_spec: dict[str, Any] = {
        "schema": "gx.target_spec/2",
        "target_id": args.target_id,
        "entities": entities,
        "structure": {
            "artifact_ref": "prepared-target.cif",
            "format": "mmcif",
            "sha256": prepared_sha,
            "model": 1,
            "assembly": "supplied_subset" if len(selected_chains) < len(chains) else "deposited_asymmetric_unit",
        },
        "numbering": numbering_entries,
        "hotspot_origin": hotspot_origin,
        "hotspot_residues": [make_residue_ref(r) for r in hotspot_unique],
        "forbidden_residues": [make_residue_ref(r) for r in forbidden_unique],
        "forbidden_clearance_angstrom": float(args.forbidden_clearance_angstrom),
        "design_constraints": {
            "length_range": {"min": int(args.length_min), "max": int(args.length_max)},
            "chemistry": args.chemistry,
            "excluded_amino_acids": excluded_aa,
        },
        "evaluation_criteria": embedded_criteria,
        "screening": {
            "decision": "permitted",
            "owner": "target-prep-input",
            "basis": f"Prepared from operator-supplied structure input via {CAPABILITY}.",
        },
    }

    target_spec_path = out / "target-spec.json"
    target_spec_path.write_text(json.dumps(target_spec, indent=2) + "\n", encoding="utf-8")
    target_spec_sha = sha256_file(target_spec_path)

    evaluation_criteria_doc: dict[str, Any] = {
        "schema": "gx.evaluation_criteria/2",
        "divergence_adjudication_policy": args.divergence_adjudication_policy,
        "target_id": args.target_id,
        "hotspot_origin": hotspot_origin,
        "criteria_version": CRITERIA_VERSION,
        "frozen_at_goal_version": int(args.goal_version),
        "frozen_at_branch_revision": args.branch_revision,
        "target_spec_sha256": target_spec_sha,
        "applicable_scope": applicable_scope,
        "dimensions": criteria_dimensions,
        "confidence_gates": [],
        "notes": (
            "Pre-observation frozen evaluation criteria bound to target-spec.json by SHA-256. "
            "Confidence metrics (iptm, ptm, binder_mean_plddt, mean_ipae) are diagnostic only "
            "unless explicit confidence_gates are registered before observation."
        ),
    }
    eval_criteria_path = out / "evaluation-criteria.json"
    eval_criteria_path.write_text(json.dumps(evaluation_criteria_doc, indent=2) + "\n", encoding="utf-8")
    eval_criteria_sha = sha256_file(eval_criteria_path)

    target_residue_count = sum(len(rlist) for rlist in selected_chains.values())
    crosswalk_doc = {
        "schema": "gx.macrocycle-residue-crosswalk/2",
        "capability": CAPABILITY,
        "target_id": args.target_id,
        "input_structure_name": args.structure.name,
        "input_structure_sha256": sha256_file(args.structure),
        "prepared_structure_sha256": prepared_sha,
        "target_spec_sha256": target_spec_sha,
        "evaluation_criteria_sha256": eval_criteria_sha,
        "model_used": model_used,
        "all_polymer_chains_present": sorted(chains),
        "selected_target_chains": list(selected_chains.keys()),
        "auto_included_context_chains": auto_included_chains,
        "target_residue_count": target_residue_count,
        "hotspot_count": len(hotspot_unique),
        "forbidden_count": len(forbidden_unique),
        "offset_gap_count": offset_gap_count,
        "hotspot_origin": hotspot_origin,
        "hotspot_selection_mode": hotspot_mode,
        "site_contact_required": site_contact_required,
        "pose_preservation_required": pose_preservation_required,
        "applicable_scope": applicable_scope,
        "hotspots_resolved": [
            {
                "chain": r["chain"],
                "auth_seq_id": r["auth_seq_id"],
                "ins_code": r["ins_code"],
                "seq_idx": r["seq_idx"],
                "comp_id": r["comp_id"],
                "aa1": r["aa1"],
                "uniprot_pos": r.get("uniprot_pos"),
            }
            for r in hotspot_unique
        ],
        "forbidden_resolved": [
            {
                "chain": r["chain"],
                "auth_seq_id": r["auth_seq_id"],
                "ins_code": r["ins_code"],
                "seq_idx": r["seq_idx"],
                "comp_id": r["comp_id"],
                "aa1": r["aa1"],
                "uniprot_pos": r.get("uniprot_pos"),
            }
            for r in forbidden_unique
        ],
        "stripped_hetatms_summary": {
            "total_stripped_residues": len(stripped_hetatms),
            "water_count": sum(1 for h in stripped_hetatms if h["category"] == "water"),
            "non_water_hetatm_count": sum(1 for h in stripped_hetatms if h["category"] != "water"),
            "non_water_hetatms": [h for h in stripped_hetatms if h["category"] != "water"][:100],
        },
        "chains": crosswalk_chains,
    }

    (out / "residue-crosswalk.json").write_text(json.dumps(crosswalk_doc, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "target_id": args.target_id,
        "target_residue_count": target_residue_count,
        "hotspot_count": len(hotspot_unique),
        "hotspot_origin": hotspot_origin,
        "hotspot_selection_mode": hotspot_mode,
        "site_contact_required": site_contact_required,
        "pose_preservation_required": pose_preservation_required,
        "applicable_scope": applicable_scope,
        "forbidden_count": len(forbidden_unique),
        "offset_gap_count": offset_gap_count,
        "target_spec_sha256": target_spec_sha,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PrepError as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
