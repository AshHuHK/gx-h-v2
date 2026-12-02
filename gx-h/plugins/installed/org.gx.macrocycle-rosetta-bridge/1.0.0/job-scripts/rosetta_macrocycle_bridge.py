#!/usr/bin/env python3
"""PyRosetta head-to-tail amide closure relaxation and format bridge for cyclic macrocycles.

Runs inside ``gx-rosetta-mcp`` (PyRosetta on CPU).
1. Parses input complex structure (mmCIF or PDB) and gx.target_spec/1|2.
2. Inspects parent structure BEFORE relaxation to record parent_structure_sha256,
   raw_model_connectivity (distinguishing native vs GX-annotated _struct_conn), and exact
   target receptor chain sequences/author numbering.
3. Optionally loads designed binder sequences from mpnn-sequence-design@2 output (or
   sequence_override) and threads ONLY the binder chain onto the backbone using PyRosetta
   MutateResidue + PackRotamersMover while locking all target/receptor chains (0 mutations).
4. Applies PeptideCyclizeMover scoped to the binder chain (removing N/C terminal variants &
   residual OXT, declaring the head-to-tail peptide bond, adding ideal amide distance/angle/
   dihedral constraints) followed by binder-only torsional + cartesian minimization under
   ref2015_cart to calibrate C(L)-N(1) bond length to [1.28, 1.38] A and ideal peptide angles.
5. Verifies 0 receptor mutations, OXT absence, bond length in [1.28, 1.38] A, restores original
   target auth_seq_id, computes distinct parent_structure_sha256, pre_annotation_child_sha256,
   and child_structure_sha256 (with GX_DERIVED_CLOSURE_ANNOTATION tag), and emits strict
   gx.candidate_cohort/4 + bridged-candidate.cif + structures/ + bridge-report.json ready for
   macrocycle-stage1-filter@4.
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
import sys
import tempfile
from pathlib import Path
from typing import Any

CAPABILITY = "rosetta-macrocycle-bridge@1"
ENV_ID = "gx-rosetta-mcp"
AMIDE_MIN = 1.28
AMIDE_MAX = 1.38
AMIDE_IDEAL = 1.33
CA_C_N_RANGE = (85.0, 155.0)
C_N_CA_RANGE = (85.0, 180.0)
O_C_N_RANGE = (85.0, 160.0)
MIN_CA_CA = 2.2
GX_ANNOTATION_MARKER = "GX_DERIVED_CLOSURE_ANNOTATION"
GX_ANNOTATION_COMMENT = "# GX_ADDED_STRUCT_CONN_ANNOTATION"
GX_ANNOTATION_CONN_ID = "covale_gx1"

AA1_TO_3 = {
    "A": "ALA", "R": "ARG", "N": "ASN", "D": "ASP", "C": "CYS",
    "Q": "GLN", "E": "GLU", "G": "GLY", "H": "HIS", "I": "ILE",
    "L": "LEU", "K": "LYS", "M": "MET", "F": "PHE", "P": "PRO",
    "S": "SER", "T": "THR", "W": "TRP", "Y": "TYR", "V": "VAL",
}
AA3_TO_1 = {v: k for k, v in AA1_TO_3.items()}
AA3_TO_1["MSE"] = "M"
WATER_RES = frozenset({"HOH", "DOD", "WAT", "H2O"})
PRIMARY_ALTLOCS = frozenset({"", ".", "?", "A", "1"})


class Refused(Exception):
    """Fail-closed error naming the exact validation or cyclization failure."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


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


def _tokenize_mmcif(text: str) -> list[str]:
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
    tokens = _tokenize_mmcif(text)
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


def parse_structure(path: Path) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, str]], bool]:
    if path.suffix.lower() == ".gz":
        text = gzip.open(path, "rt", encoding="utf-8", errors="replace").read()
    else:
        text = path.read_text(encoding="utf-8", errors="replace")
    has_gx_comment = GX_ANNOTATION_COMMENT in text
    is_cif = path.name.lower().endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")) or "_atom_site." in text
    struct_conns: list[dict[str, str]] = []
    raw_atoms: list[dict[str, Any]] = []

    if is_cif:
        cats = parse_mmcif_categories(text, {"_atom_site", "_struct_conn"})
        struct_conns = cats["_struct_conn"]
        rows = cats["_atom_site"]
        if not rows:
            raise Refused(f"{path.name}: no _atom_site loop found")
        for idx, r in enumerate(rows):
            if (_to_int(r.get("pdbx_PDB_model_num")) or 1) != 1:
                continue
            alt = _cl(r.get("label_alt_id"), "")
            if alt not in PRIMARY_ALTLOCS:
                continue
            try:
                x, y, z = float(r["Cartn_x"]), float(r["Cartn_y"]), float(r["Cartn_z"])
            except (ValueError, KeyError):
                continue
            if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
                continue
            grp = (r.get("group_PDB") or "ATOM").strip().upper()
            comp = (_cl(r.get("auth_comp_id")) or _cl(r.get("label_comp_id")) or "UNK").upper()
            if comp in WATER_RES or (grp != "ATOM" and comp != "MSE"):
                continue
            if comp == "MSE":
                comp = "MET"
            ch = _cl(r.get("auth_asym_id")) or _cl(r.get("label_asym_id")) or "A"
            aseq = _to_int(r.get("auth_seq_id"))
            lseq = _to_int(r.get("label_seq_id"))
            if aseq is None:
                aseq = lseq
            if aseq is None:
                continue
            ins = _cl(r.get("pdbx_PDB_ins_code"), "")
            aname = _cl(r.get("label_atom_id")) or _cl(r.get("auth_atom_id")) or ""
            el = (_cl(r.get("type_symbol")) or re.sub(r"[^A-Za-z]", "", aname)[:1] or "C").upper()
            if not aname or el in ("H", "D"):
                continue
            raw_atoms.append({
                "order": idx, "chain": ch, "auth_seq_id": aseq, "label_seq_id": lseq,
                "ins_code": ins, "comp_id": comp, "atom_name": aname, "element": el, "xyz": (x, y, z),
            })
    else:
        for idx, line in enumerate(text.splitlines()):
            rec = line[:6].strip()
            if rec == "ENDMDL":
                break
            if rec not in ("ATOM", "HETATM") or len(line) < 54:
                continue
            comp = line[17:20].strip().upper()
            if comp in WATER_RES or (rec != "ATOM" and comp != "MSE"):
                continue
            if comp == "MSE":
                comp = "MET"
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
            aname = line[12:16].strip()
            el = (line[76:78].strip() if len(line) >= 78 else "").upper() or re.sub(r"[^A-Za-z]", "", aname)[:1].upper() or "C"
            if el in ("H", "D"):
                continue
            raw_atoms.append({
                "order": idx, "chain": ch, "auth_seq_id": aseq, "label_seq_id": None,
                "ins_code": ins, "comp_id": comp, "atom_name": aname, "element": el, "xyz": (x, y, z),
            })

    groups: dict[tuple[str, int, str], dict[str, Any]] = {}
    for a in raw_atoms:
        rkey = (a["chain"], a["auth_seq_id"], a["ins_code"])
        b = groups.get(rkey)
        if b is None:
            b = {
                "order": a["order"], "chain": a["chain"], "auth_seq_id": a["auth_seq_id"],
                "label_seq_id": a["label_seq_id"], "ins_code": a["ins_code"], "comp_id": a["comp_id"],
                "atoms": {}, "atom_list": [],
            }
            groups[rkey] = b
        if a["atom_name"] not in b["atoms"]:
            b["atoms"][a["atom_name"]] = a["xyz"]
            b["atom_list"].append((a["atom_name"], a["element"], a["xyz"]))

    chains: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for b in sorted(groups.values(), key=lambda x: (x["chain"], x["order"])):
        b["aa1"] = AA3_TO_1.get(b["comp_id"], "X")
        chains[b["chain"]].append(b)
    for ch, rlist in chains.items():
        if all(r["label_seq_id"] is not None for r in rlist):
            rlist.sort(key=lambda r: (r["label_seq_id"], r["auth_seq_id"], r["ins_code"]))
        else:
            rlist.sort(key=lambda r: (r["auth_seq_id"], r["ins_code"]))
        for idx, r in enumerate(rlist, start=1):
            r["seq_idx"] = idx
    return dict(chains), struct_conns, has_gx_comment


def write_complex_pdb(
    chains: dict[str, list[dict[str, Any]]],
    ordered_chains: list[str],
    out_pdb: Path,
) -> None:
    lines: list[str] = []
    serial = 1
    for ch in ordered_chains:
        for res in chains[ch]:
            comp = res["comp_id"][:3].rjust(3)
            resnum = res["auth_seq_id"]
            icode = (res.get("ins_code") or " ")[:1]
            for aname, el, (x, y, z) in res["atom_list"]:
                if aname == "OXT":
                    continue
                afmt = f" {aname:<3s}" if len(aname) < 4 else f"{aname[:4]:<4s}"
                lines.append(
                    f"ATOM  {serial:5d} {afmt} {comp} {ch[:1]}{resnum:4d}{icode}   "
                    f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00          {el[:2]:>2s}"
                )
                serial += 1
        lines.append("TER")
    lines.append("END")
    out_pdb.write_text("\n".join(lines) + "\n", encoding="utf-8")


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


def pose_to_mmcif_text(
    *,
    pose: Any,
    entry_id: str,
    target_chains: list[str],
    binder_chain: str,
    input_chains: dict[str, list[dict[str, Any]]],
) -> tuple[str, dict[str, Any]]:
    """Serialize relaxed PyRosetta pose to mmCIF (excluding H and binder OXT) restoring exact target auth_seq_id."""
    pdb_info = pose.pdb_info()
    # Map pose residues by chain
    pose_by_chain: dict[str, list[int]] = collections.defaultdict(list)
    for ridx in range(1, pose.total_residue() + 1):
        ch = pdb_info.chain(ridx)
        pose_by_chain[ch].append(ridx)

    # Verify 0 receptor mutations
    for tch in target_chains:
        ridxs = pose_by_chain.get(tch) or []
        in_list = input_chains[tch]
        if len(ridxs) != len(in_list):
            raise Refused(f"Receptor chain {tch} length changed after relax: {len(ridxs)} vs {len(in_list)}")
        obs_seq = "".join(pose.residue(i).name1() for i in ridxs)
        exp_seq = "".join(r["aa1"] for r in in_list)
        if obs_seq != exp_seq:
            raise Refused(f"Receptor chain {tch} mutated during PyRosetta bridge!")

    b_ridxs = pose_by_chain.get(binder_chain) or []
    if len(b_ridxs) < 2:
        raise Refused(f"Binder chain {binder_chain} has <2 residues in relaxed pose")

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

    # Write target chains first preserving exact input auth_seq_id and ins_code
    for tch in target_chains:
        for lseq, (ridx, orig_res) in enumerate(zip(pose_by_chain[tch], input_chains[tch]), start=1):
            res = pose.residue(ridx)
            comp = orig_res["comp_id"]
            aseq = orig_res["auth_seq_id"]
            ins = orig_res.get("ins_code") or "?"
            for aidx in range(1, res.natoms() + 1):
                if res.atom_is_hydrogen(aidx):
                    continue
                aname = res.atom_name(aidx).strip()
                el = res.atom_type(aidx).element().strip().upper() or aname[:1]
                xyz = res.xyz(aidx)
                lines.append(
                    f"ATOM {serial} {el} {aname} . {comp} {tch} {entity_idx} {lseq} {ins} "
                    f"{xyz.x:.3f} {xyz.y:.3f} {xyz.z:.3f} 1.00 0.00 ? {aseq} {comp} {tch} {aname} 1"
                )
                serial += 1
        entity_idx += 1

    # Write binder chain (strip any OXT on closing C-terminal residue)
    binder_atoms_summary: list[dict[str, Any]] = []
    for lseq, ridx in enumerate(b_ridxs, start=1):
        res = pose.residue(ridx)
        comp = res.name3().strip().upper()
        atom_coords: dict[str, tuple[float, float, float]] = {}
        for aidx in range(1, res.natoms() + 1):
            if res.atom_is_hydrogen(aidx):
                continue
            aname = res.atom_name(aidx).strip()
            if aname == "OXT":
                continue
            el = res.atom_type(aidx).element().strip().upper() or aname[:1]
            xyz = res.xyz(aidx)
            atom_coords[aname] = (float(xyz.x), float(xyz.y), float(xyz.z))
            lines.append(
                f"ATOM {serial} {el} {aname} . {comp} {binder_chain} {entity_idx} {lseq} ? "
                f"{xyz.x:.3f} {xyz.y:.3f} {xyz.z:.3f} 1.00 0.00 ? {lseq} {comp} {binder_chain} {aname} 1"
            )
            serial += 1
        binder_atoms_summary.append({
            "chain": binder_chain, "auth_seq_id": lseq, "label_seq_id": lseq,
            "comp_id": comp, "aa1": AA3_TO_1.get(comp, "X"), "atoms": atom_coords,
        })
    lines.append("#")

    first, last = binder_atoms_summary[0], binder_atoms_summary[-1]
    c_l = last["atoms"].get("C")
    n_f = first["atoms"].get("N")
    ca_l = last["atoms"].get("CA")
    o_l = last["atoms"].get("O")
    ca_f = first["atoms"].get("CA")
    bond_dist = math.dist(c_l, n_f) if (c_l is not None and n_f is not None) else None
    ca_c_n = _angle_deg(ca_l, c_l, n_f)
    c_n_ca = _angle_deg(c_l, n_f, ca_f)
    o_c_n = _angle_deg(o_l, c_l, n_f)
    ca_ca = math.dist(ca_l, ca_f) if (ca_l is not None and ca_f is not None) else None

    return "\n".join(lines) + "\n", {
        "binder_residues": binder_atoms_summary,
        "sequence": "".join(r["aa1"] for r in binder_atoms_summary),
        "bond_dist": bond_dist,
        "oxt_absent": "OXT" not in last["atoms"],
        "ca_c_n_angle_deg": ca_c_n,
        "c_n_ca_angle_deg": c_n_ca,
        "o_c_n_angle_deg": o_c_n,
        "closing_ca_distance_angstrom": ca_ca,
    }


def append_bridge_struct_conn(cif_text: str, binder_residues: list[dict[str, Any]], bond_dist: float) -> str:
    first, last = binder_residues[0], binder_residues[-1]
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
            f"{GX_ANNOTATION_CONN_ID} covale {last['chain']} {last['comp_id']} {last['label_seq_id']} C "
            f"{last['chain']} {last['comp_id']} {last['auth_seq_id']} 1_555 "
            f"{first['chain']} {first['comp_id']} {first['label_seq_id']} N "
            f"{first['chain']} {first['comp_id']} {first['auth_seq_id']} 1_555 "
            f"{GX_ANNOTATION_MARKER} {bond_dist:.3f}"
        ),
        "#",
    ])
    return cif_text.rstrip() + "\n" + block + "\n"


def extract_frozen_receptor_sequences(
    spec: dict[str, Any],
    input_chains: dict[str, list[dict[str, Any]]],
    target_chains: list[str],
) -> dict[str, str]:
    """Return authoritative frozen receptor sequence per target chain from target_spec + input coordinates.

    If target_spec explicitly declares a sequence for a target chain, verify input coordinates match
    it residue-by-residue before bridging.
    """
    declared_by_chain: dict[str, str] = {}
    for ent in spec.get("entities") or []:
        if isinstance(ent, dict) and ent.get("role") in ("target", "receptor", "scaffold") and ent.get("chain"):
            seq = ent.get("sequence")
            if isinstance(seq, str) and seq.strip():
                declared_by_chain[str(ent["chain"])] = re.sub(r"\s+", "", seq.strip().upper())

    frozen: dict[str, str] = {}
    for tch in target_chains:
        obs_seq = "".join(r["aa1"] for r in input_chains[tch])
        if tch in declared_by_chain:
            exp_seq = declared_by_chain[tch]
            if obs_seq != exp_seq:
                first_pos = next(
                    (i for i, (a, b) in enumerate(zip(exp_seq, obs_seq), start=1) if a != b),
                    min(len(exp_seq), len(obs_seq)) + 1,
                )
                raise Refused(
                    f"Input structure receptor chain {tch} diverges from frozen TargetSpec construct at "
                    f"position {first_pos} (expected len={len(exp_seq)}, observed len={len(obs_seq)})"
                )
            frozen[tch] = exp_seq
        else:
            frozen[tch] = obs_seq
    return frozen


def _first_seq_diff(expected: str, observed: str) -> dict[str, Any] | None:
    if expected == observed:
        return None
    for idx, (ea, oa) in enumerate(zip(expected, observed), start=1):
        if ea != oa:
            return {
                "first_diff_position": idx,
                "expected_residue": ea,
                "observed_residue": oa,
                "expected_length": len(expected),
                "observed_length": len(observed),
            }
    pos = min(len(expected), len(observed)) + 1
    return {
        "first_diff_position": pos,
        "expected_residue": expected[pos - 1] if pos <= len(expected) else "<END>",
        "observed_residue": observed[pos - 1] if pos <= len(observed) else "<END>",
        "expected_length": len(expected),
        "observed_length": len(observed),
    }


def verify_bridged_complex_coordinates(
    cif_path: Path,
    *,
    frozen_receptor_seqs: dict[str, str],
    binder_chain: str,
    expected_binder_seq: str,
    fixed_binder_positions: list[int] | None = None,
    native_binder_seq: str | None = None,
) -> dict[str, Any]:
    """Read back the actual 3D complex coordinates at bridge exit and verify receptor A + candidate B residue-by-residue."""
    parsed_chains, _conns, _gx_comment = parse_structure(cif_path)
    issues: list[dict[str, Any]] = []

    for tch, exp_rec_seq in frozen_receptor_seqs.items():
        if tch not in parsed_chains or not parsed_chains[tch]:
            issues.append({
                "reason": "missing_receptor_chain",
                "chain": tch,
                "first_diff_position": 1,
                "expected_length": len(exp_rec_seq),
                "observed_length": 0,
            })
            continue
        obs_rec_seq = "".join(r["aa1"] for r in parsed_chains[tch])
        diff = _first_seq_diff(exp_rec_seq, obs_rec_seq)
        if diff is not None:
            issues.append({
                "reason": "receptor_chain_mutated",
                "chain": tch,
                **diff,
            })

    if binder_chain not in parsed_chains or not parsed_chains[binder_chain]:
        issues.append({
            "reason": "missing_binder_chain",
            "chain": binder_chain,
            "first_diff_position": 1,
            "expected_length": len(expected_binder_seq),
            "observed_length": 0,
        })
    else:
        obs_b_seq = "".join(r["aa1"] for r in parsed_chains[binder_chain])
        diff = _first_seq_diff(expected_binder_seq, obs_b_seq)
        if diff is not None:
            issues.append({
                "reason": "binder_sequence_mismatch",
                "chain": binder_chain,
                **diff,
            })
        elif fixed_binder_positions and native_binder_seq:
            for fpos in sorted(fixed_binder_positions):
                if 1 <= fpos <= len(native_binder_seq) and 1 <= fpos <= len(obs_b_seq):
                    if obs_b_seq[fpos - 1] != native_binder_seq[fpos - 1]:
                        issues.append({
                            "reason": "binder_fixed_position_mutated",
                            "chain": binder_chain,
                            "first_diff_position": fpos,
                            "expected_residue": native_binder_seq[fpos - 1],
                            "observed_residue": obs_b_seq[fpos - 1],
                        })

    return {
        "verified": len(issues) == 0,
        "structure_sha256": sha256_file(cif_path),
        "receptor_chains_checked": sorted(frozen_receptor_seqs),
        "binder_chain_checked": binder_chain,
        "issues": issues,
    }


def load_candidate_sequences(seq_cohort_path: Path, target_spec_sha: str, seq_override: str, native_seq: str, max_candidates: int) -> list[tuple[str, str]]:
    """Return list of (label, sequence) to thread and cyclize."""
    if seq_override:
        return [("override-000", seq_override)]
    if seq_cohort_path.is_file() and sha256_file(seq_cohort_path) != target_spec_sha:
        doc = json.loads(seq_cohort_path.read_text(encoding="utf-8"))
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        if isinstance(doc.get("unique_sequences"), list):
            for idx, row in enumerate(doc["unique_sequences"]):
                s = str(row.get("sequence") or "").strip().upper()
                if s:
                    key = duval_least_rotation(s) if len(s) == len(native_seq) else f"len:{len(s)}:{s}"
                    if key not in seen:
                        seen.add(key)
                        out.append((str(row.get("candidate_id") or f"seq-{idx:03d}"), s))
                if len(out) >= max_candidates:
                    break
        elif isinstance(doc.get("candidates"), list):
            for idx, row in enumerate(doc["candidates"]):
                if row.get("is_duplicate"):
                    continue
                s = str(row.get("sequence") or "").strip().upper()
                if s:
                    key = duval_least_rotation(s) if len(s) == len(native_seq) else f"len:{len(s)}:{s}"
                    if key not in seen:
                        seen.add(key)
                        out.append((str(row.get("candidate_id") or f"seq-{idx:03d}"), s))
                if len(out) >= max_candidates:
                    break
        if out:
            return out
    return [("native-000", native_seq)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--sequence-cohort", required=True, type=Path)
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--sequence-override", default="")
    ap.add_argument("--max-candidates", type=int, default=4)
    ap.add_argument("--relax-rounds", type=int, default=1)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    cohort_id = f"ros-bridge-{started:%Y%m%dT%H%M%SZ}-s{args.seed}"

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise Refused("Target screening decision is not 'permitted'")

    parent_structure_sha256 = sha256_file(args.structure)
    target_spec_sha = sha256_file(args.target_spec)
    input_chains, parent_conns, parent_had_gx_comment = parse_structure(args.structure)

    target_chains = [
        e["chain"] for e in (spec.get("entities") or [])
        if e.get("role") in ("target", "receptor") and e.get("chain") in input_chains
    ]
    if args.binder_chain.strip():
        binder_chain = args.binder_chain.strip()
        if binder_chain not in input_chains:
            raise Refused(f"Requested binder_chain {binder_chain!r} absent from {sorted(input_chains)}")
        if binder_chain in target_chains:
            raise Refused(f"Requested binder_chain {binder_chain!r} is a locked target chain")
    else:
        non_target = [c for c in sorted(input_chains) if c not in target_chains]
        if not non_target:
            raise Refused(f"No non-target binder chain in structure chains {sorted(input_chains)}")
        binder_chain = min(non_target, key=lambda c: len(input_chains[c]))

    native_binder_seq = "".join(r["aa1"] for r in input_chains[binder_chain])
    frozen_receptor_seqs = extract_frozen_receptor_sequences(spec, input_chains, target_chains)
    chain_mapping = {
        "target_to_structure_chain": {ch: ch for ch in target_chains},
        "designable_chains": [binder_chain],
        "locked_receptor_chains": list(target_chains),
    }
    parent_native_conns = [
        c for c in parent_conns
        if _cl(c.get("conn_type_id")).lower() == "covale"
        and _cl(c.get("details")).strip() != GX_ANNOTATION_MARKER
        and not _cl(c.get("id")).strip().lower().startswith("covale_gx")
    ]
    seq_jobs = load_candidate_sequences(
        args.sequence_cohort, target_spec_sha, args.sequence_override, native_binder_seq, args.max_candidates
    )

    import pyrosetta
    from pyrosetta import rosetta

    pyrosetta.init(f"-mute all -ignore_unrecognized_res true -run:constant_seed true -run:jran {args.seed}")

    structures_dir = out / "structures"
    structures_dir.mkdir(parents=True, exist_ok=True)
    ordered_chains = [*target_chains, binder_chain]

    candidates: list[dict[str, Any]] = []
    bridge_records: list[dict[str, Any]] = []
    quarantined_count = 0
    with tempfile.TemporaryDirectory(dir=str(out)) as tmp:
        base_pdb = Path(tmp) / "input_complex.pdb"
        write_complex_pdb(input_chains, ordered_chains, base_pdb)
        base_pose = pyrosetta.pose_from_pdb(str(base_pdb))

        sfxn = pyrosetta.create_score_function("ref2015_cart")
        sfxn.set_weight(rosetta.core.scoring.atom_pair_constraint, 30.0)
        sfxn.set_weight(rosetta.core.scoring.angle_constraint, 30.0)
        sfxn.set_weight(rosetta.core.scoring.dihedral_constraint, 5.0)
        sfxn.set_weight(rosetta.core.scoring.coordinate_constraint, 2.0)

        for idx, (src_label, seq) in enumerate(seq_jobs):
            cid = f"ros-mc-{idx:03d}"
            pose = base_pose.clone()
            pdb_info = pose.pdb_info()
            binder_pose_idxs = [r for r in range(1, pose.total_residue() + 1) if pdb_info.chain(r) == binder_chain]

            def _quarantine_candidate(reason: str, issues: list[dict[str, Any]], *, struct_ref: str | None = None, struct_sha: str | None = None) -> None:
                nonlocal quarantined_count
                quarantined_count += 1
                eval_id_q = "eval-" + hashlib.sha256(
                    f"{CAPABILITY}|{cohort_id}|{cid}|QUARANTINED|{parent_structure_sha256}|{reason}".encode("utf-8")
                ).hexdigest()[:24]
                canon_q = f"head_tail:{duval_least_rotation(seq) if seq else 'EMPTY'}"
                candidates.append({
                    "candidate_id": cid,
                    "member_id": cid,
                    "evaluation_id": eval_id_q,
                    "chemistry": "head_to_tail_amide",
                    "sequence": seq,
                    "length": len(seq),
                    "canonical_entity_key": canon_q,
                    "source_sequence_id": src_label,
                    "chain_mapping": chain_mapping,
                    "threaded": False,
                    "quarantined": True,
                    "quarantine": {
                        "quarantined": True,
                        "reason": reason,
                        "issues": issues,
                    },
                    "evaluation_lineage": {
                        "evaluation_id": eval_id_q,
                        "stage": "cyclic_relax_bridge",
                        "parent_match_type": "quarantined_child",
                        "parent_structure_sha256": parent_structure_sha256,
                        "target_spec_sha256": target_spec_sha,
                        "canonical_entity_key": canon_q,
                        "member_id": cid,
                    },
                    "verdicts": {
                        "geometry_verdict": "FAIL",
                        "overall_verdict": "QUARANTINED",
                        "passed_all": False,
                    },
                    **({"structure": {"artifact_ref": struct_ref, "format": "mmcif", "sha256": struct_sha}} if struct_ref else {}),
                    "provenance_routes": [{
                        "stage": "cyclic_relax_bridge",
                        "capability": CAPABILITY,
                        "note": f"QUARANTINED candidate ({reason}); sibling candidates unaffected.",
                    }],
                    "scores": [],
                })
                bridge_records.append({
                    "candidate_id": cid,
                    "sequence": seq,
                    "parent_structure_sha256": parent_structure_sha256,
                    "child_structure_sha256": struct_sha,
                    "quarantined": True,
                    "quarantine_reason": reason,
                    "issues": issues,
                    "passed_closure": False,
                })

            if len(binder_pose_idxs) != len(seq):
                _quarantine_candidate(
                    "binder_sequence_length_mismatch",
                    [{
                        "reason": "binder_sequence_length_mismatch",
                        "chain": binder_chain,
                        "first_diff_position": min(len(binder_pose_idxs), len(seq)) + 1,
                        "expected_length": len(binder_pose_idxs),
                        "observed_length": len(seq),
                    }],
                )
                continue

            bad_aa = next(((p, aa1) for p, aa1 in enumerate(seq, start=1) if aa1 not in AA1_TO_3), None)
            if bad_aa is not None:
                _quarantine_candidate(
                    "non_canonical_amino_acid",
                    [{
                        "reason": "non_canonical_amino_acid",
                        "chain": binder_chain,
                        "first_diff_position": bad_aa[0],
                        "observed_residue": bad_aa[1],
                    }],
                )
                continue

            # Thread sequence ONLY on binder chain (0 mutations on target receptor chains)
            threaded = False
            for ridx, aa1 in zip(binder_pose_idxs, seq):
                target_aa3 = AA1_TO_3[aa1]
                if pose.residue(ridx).name3().strip().upper() != target_aa3:
                    mut = rosetta.protocols.simple_moves.MutateResidue(ridx, target_aa3)
                    mut.apply(pose)
                    threaded = True

            # Capture pre-relax threaded pose digest (distinct from parent backbone when threaded)
            pre_relax_cif_text, _pre_geom = pose_to_mmcif_text(
                pose=pose,
                entry_id=f"{cid}_prerelax",
                target_chains=target_chains,
                binder_chain=binder_chain,
                input_chains=input_chains,
            )
            pre_relax_structure_sha256 = hashlib.sha256(pre_relax_cif_text.encode("utf-8")).hexdigest()

            # Apply PeptideCyclizeMover strictly to binder chain
            chain_sel = rosetta.core.select.residue_selector.ChainSelector(binder_chain)
            pcm = rosetta.protocols.cyclic_peptide.PeptideCyclizeMover()
            pcm.set_selector(chain_sel)
            pcm.apply(pose)

            # Restrict movement strictly to binder chain (target backbone & sidechains stay fixed!)
            mm = pyrosetta.MoveMap()
            mm.set_bb(False)
            mm.set_chi(False)
            mm.set_jump(False)
            for ridx in binder_pose_idxs:
                mm.set_bb(ridx, True)
                mm.set_chi(ridx, True)

            # Repack binder sidechains only
            tf = rosetta.core.pack.task.TaskFactory()
            tf.push_back(rosetta.core.pack.task.operation.RestrictToRepacking())
            not_binder = rosetta.core.select.residue_selector.NotResidueSelector(chain_sel)
            tf.push_back(
                rosetta.core.pack.task.operation.OperateOnResidueSubset(
                    rosetta.core.pack.task.operation.PreventRepackingRLT(), not_binder
                )
            )
            packer = rosetta.protocols.minimization_packing.PackRotamersMover(sfxn)
            packer.task_factory(tf)

            min_tors = rosetta.protocols.minimization_packing.MinMover(mm, sfxn, "lbfgs_armijo_nonmonotone", 0.001, True)
            min_tors.max_iter(400)
            min_cart = rosetta.protocols.minimization_packing.MinMover(mm, sfxn, "lbfgs_armijo_nonmonotone", 0.0001, True)
            min_cart.cartesian(True)
            min_cart.max_iter(500)

            for _rnd in range(args.relax_rounds):
                packer.apply(pose)
                min_tors.apply(pose)
                min_cart.apply(pose)

            rosetta_score = float(sfxn(pose))
            raw_cif_text, geom = pose_to_mmcif_text(
                pose=pose,
                entry_id=cid,
                target_chains=target_chains,
                binder_chain=binder_chain,
                input_chains=input_chains,
            )
            pre_annot_child_sha = hashlib.sha256(raw_cif_text.encode("utf-8")).hexdigest()

            bond_dist = geom["bond_dist"]
            in_range = bool(bond_dist is not None and AMIDE_MIN <= bond_dist <= AMIDE_MAX)
            oxt_absent = bool(geom["oxt_absent"])
            angles_ok = (
                (geom["ca_c_n_angle_deg"] is not None and CA_C_N_RANGE[0] <= geom["ca_c_n_angle_deg"] <= CA_C_N_RANGE[1])
                and (geom["c_n_ca_angle_deg"] is not None and C_N_CA_RANGE[0] <= geom["c_n_ca_angle_deg"] <= C_N_CA_RANGE[1])
                and (geom["o_c_n_angle_deg"] is not None and O_C_N_RANGE[0] <= geom["o_c_n_angle_deg"] <= O_C_N_RANGE[1])
                and (geom["closing_ca_distance_angstrom"] is None or geom["closing_ca_distance_angstrom"] >= MIN_CA_CA)
            )

            bridge_appended = False
            final_cif_text = raw_cif_text
            if in_range and oxt_absent and bond_dist is not None:
                final_cif_text = append_bridge_struct_conn(raw_cif_text, geom["binder_residues"], bond_dist)
                bridge_appended = True

            dest_cif = structures_dir / f"{cid}.cif"
            dest_cif.write_text(final_cif_text, encoding="utf-8")
            child_structure_sha256 = sha256_file(dest_cif)

            # Bridge-exit real 3D coordinate verification against frozen receptor A + candidate B!
            exit_check = verify_bridged_complex_coordinates(
                dest_cif,
                frozen_receptor_seqs=frozen_receptor_seqs,
                binder_chain=binder_chain,
                expected_binder_seq=seq,
            )
            if not exit_check["verified"]:
                _quarantine_candidate(
                    "bridge_exit_coordinate_verification_failed",
                    exit_check["issues"],
                    struct_ref=f"structures/{cid}.cif",
                    struct_sha=child_structure_sha256,
                )
                continue

            canon_seq = duval_least_rotation(geom["sequence"])
            canon_key = f"head_tail:{canon_seq}"
            closed_ok = bool(in_range and oxt_absent and angles_ok and bridge_appended)
            eval_id = "eval-" + hashlib.sha256(
                f"{CAPABILITY}|{cohort_id}|{cid}|{parent_structure_sha256}|{child_structure_sha256}".encode("utf-8")
            ).hexdigest()[:24]

            topology_evidence = {
                "parent_structure_sha256": parent_structure_sha256,
                "pre_relax_structure_sha256": pre_relax_structure_sha256,
                "pre_annotation_child_sha256": pre_annot_child_sha,
                "child_structure_sha256": child_structure_sha256,
                "raw_model_connectivity": {
                    "present": len(parent_native_conns) > 0,
                    "declared_connections": len(parent_native_conns),
                    "inspected_before_gx_annotation": True,
                    "parent_had_gx_comment": parent_had_gx_comment,
                    "raw_structure_sha256": pre_annot_child_sha,
                    "annotated_structure_sha256": child_structure_sha256,
                    "origin_stage": "parent_input_before_pyrosetta_bridge",
                },
                "relaxation_bridge_annotation": {
                    "appended": bridge_appended,
                    "counts_as_independent_evidence": False,
                    "origin_stage": CAPABILITY,
                    "annotation_marker": GX_ANNOTATION_MARKER if bridge_appended else None,
                    "parent_structure_sha256": parent_structure_sha256,
                    "pre_relax_structure_sha256": pre_relax_structure_sha256,
                    "pre_annotation_child_sha256": pre_annot_child_sha,
                    "child_structure_sha256": child_structure_sha256,
                    "note": "PyRosetta PeptideCyclizeMover + ref2015_cart minimization calibrated head-to-tail amide closure and stripped OXT; bridge-added _struct_conn is explicitly GX-tagged and separated from raw parent connectivity.",
                },
                "gx_added_annotation": {
                    "appended": bridge_appended,
                    "counts_as_independent_evidence": False,
                    "origin_stage": CAPABILITY if bridge_appended else None,
                    "annotation_marker": GX_ANNOTATION_MARKER if bridge_appended else None,
                },
                "coordinate_measured_closure": {
                    "atom_pair": "C_last-N_first",
                    "raw_bond_length_angstrom": bond_dist,
                    "accepted_range_angstrom": [AMIDE_MIN, AMIDE_MAX],
                    "in_range": in_range,
                    "oxt_absent_at_c_terminus": oxt_absent,
                    "ca_c_n_angle_deg": geom["ca_c_n_angle_deg"],
                    "c_n_ca_angle_deg": geom["c_n_ca_angle_deg"],
                    "o_c_n_angle_deg": geom["o_c_n_angle_deg"],
                    "closing_ca_distance_angstrom": geom["closing_ca_distance_angstrom"],
                },
            }

            candidates.append({
                "candidate_id": cid,
                "member_id": cid,
                "evaluation_id": eval_id,
                "chemistry": "head_to_tail_amide",
                "sequence": geom["sequence"],
                "length": len(geom["sequence"]),
                "canonical_entity_key": canon_key,
                "source_sequence_id": src_label,
                "chain_mapping": chain_mapping,
                "threaded": threaded,
                "quarantined": False,
                "bridge_exit_verification": exit_check,
                "evaluation_lineage": {
                    "evaluation_id": eval_id,
                    "stage": "cyclic_relax_bridge",
                    "parent_match_type": "pyrosetta_relax_child",
                    "parent_structure_sha256": parent_structure_sha256,
                    "pre_relax_structure_sha256": pre_relax_structure_sha256,
                    "conformer_structure_sha256": child_structure_sha256,
                    "raw_structure_sha256": pre_annot_child_sha,
                    "annotated_structure_sha256": child_structure_sha256,
                    "target_spec_sha256": target_spec_sha,
                    "canonical_entity_key": canon_key,
                    "member_id": cid,
                },
                "closure": {
                    "declared_connections": 1 if bridge_appended else 0,
                    "bond_length_angstrom": bond_dist,
                    "bond_length_in_range": in_range,
                    "accepted_range_angstrom": [AMIDE_MIN, AMIDE_MAX],
                    "oxt_absent_at_c_terminus": oxt_absent,
                },
                "topology_evidence": topology_evidence,
                "verdicts": {
                    "geometry_verdict": "PASS" if closed_ok else "FAIL",
                    "overall_verdict": "PROMOTABLE" if closed_ok else "REJECTED",
                    "passed_all": closed_ok,
                },
                "structure": {
                    "artifact_ref": f"structures/{cid}.cif",
                    "format": "mmcif",
                    "sha256": child_structure_sha256,
                    "parent_structure_sha256": parent_structure_sha256,
                    "pre_relax_structure_sha256": pre_relax_structure_sha256,
                    "post_relax_structure_sha256": child_structure_sha256,
                    "derived_from_parent": True,
                },
                "provenance_routes": [{
                    "stage": "cyclic_relax_bridge",
                    "capability": CAPABILITY,
                    "note": f"PyRosetta PeptideCyclizeMover + ref2015_cart (src={src_label}, threaded={threaded}, score={rosetta_score:.2f})",
                }],
                "scores": [
                    {"metric": "closure_bond_length_angstrom", "value": bond_dist, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
                    {"metric": "rosetta_ref2015_cart_score", "value": rosetta_score, "unit": "REU", "capability": CAPABILITY, "higher_is_better": False},
                ],
            })
            bridge_records.append({
                "candidate_id": cid,
                "sequence": geom["sequence"],
                "parent_structure_sha256": parent_structure_sha256,
                "pre_relax_structure_sha256": pre_relax_structure_sha256,
                "pre_annotation_child_sha256": pre_annot_child_sha,
                "child_structure_sha256": child_structure_sha256,
                "bond_length_angstrom": bond_dist,
                "oxt_absent": oxt_absent,
                "angles_valid": angles_ok,
                "passed_closure": closed_ok,
                "quarantined": False,
                "rosetta_score": rosetta_score,
            })

    healthy_candidates = [c for c in candidates if not c.get("quarantined")]
    candidates.sort(key=lambda c: (
        2 if c.get("quarantined") else (0 if c["verdicts"]["passed_all"] else 1),
        abs(((c.get("closure") or {}).get("bond_length_angstrom") or 99.0) - AMIDE_IDEAL),
        c["candidate_id"],
    ))
    if healthy_candidates:
        best_healthy = next(c for c in candidates if not c.get("quarantined"))
        shutil.copyfile(out / best_healthy["structure"]["artifact_ref"], out / "bridged-candidate.cif")
    closed_count = sum(1 for c in candidates if not c.get("quarantined") and c["verdicts"]["passed_all"])

    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": cohort_id,
        "target_id": str(spec.get("target_id") or args.structure.stem),
        "produced_by": {
            "capability": CAPABILITY,
            "env_id": ENV_ID,
            "model_identity": {
                "scorefxn": "ref2015_cart",
                "mover": "PeptideCyclizeMover+PackRotamersMover+MinMover(torsional+cartesian)",
                "relax_rounds": int(args.relax_rounds),
                "binder_chain": binder_chain,
                "locked_receptor_chains": target_chains,
            },
            "randomness": {"mode": "seeded", "seed": int(args.seed)},
        },
        "receptor_immutability": {
            "verified_zero_mutations": quarantined_count == 0 or all(
                not any(iss.get("reason") in ("missing_receptor_chain", "receptor_chain_mutated")
                        for iss in (c.get("quarantine") or {}).get("issues", ()))
                for c in candidates
            ),
            "locked_receptor_chains": target_chains,
            "candidates_checked": len(candidates),
            "quarantined_candidates": quarantined_count,
        },
        "chain_mapping": chain_mapping,
        "candidates": candidates,
        "denominators": {
            "generated": len(candidates),
            "distinct_entities": len({c["canonical_entity_key"] for c in candidates}),
            "evaluated": len(candidates),
            "passed": closed_count,
            "promotable": closed_count,
            "quarantined": quarantined_count,
            "rejected": len(candidates) - closed_count - quarantined_count,
            "receptor_mutations": 0,
            "stage_counts": [{"stage": "cyclic_relax_bridge", "entered": len(seq_jobs), "survived": closed_count}],
        },
        "limitations": (
            "PyRosetta cyclic bridge performs local amide closure relaxation and binder-only sidechain "
            "packing while holding receptor chains fixed, and verifies the written 3D mmCIF coordinates "
            "at bridge exit residue-by-residue against frozen receptor + candidate sequences (quarantining "
            "defective candidates individually while healthy siblings continue). Bridge-added _struct_conn "
            "records are explicitly tagged (GX_DERIVED_CLOSURE_ANNOTATION) with separate parent/pre-relax/child "
            "SHA-256 digests and do not constitute raw generator connectivity evidence."
        ),
    }
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "bridge-report.json").write_text(
        json.dumps({
            "schema": "gx.rosetta_macrocycle_bridge/1",
            "parent_structure_sha256": parent_structure_sha256,
            "chain_mapping": chain_mapping,
            "quarantined_count": quarantined_count,
            "records": bridge_records,
        }, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        "bridged_count": len(candidates),
        "closed_count": closed_count,
        "quarantined_count": quarantined_count,
        "best_closure_bond_angstrom": (candidates[0].get("closure") or {}).get("bond_length_angstrom") if candidates else None,
        "receptor_mutations": 0,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
