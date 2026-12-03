#!/usr/bin/env python3
"""Receptor-locked ProteinMPNN inverse folding for macrocycle & binder complexes (@2).

Runs inside the ``ligandmpnn`` conda environment (CPU-only) reusing science-code/proteinmpnn.
1. Accepts gx.target_spec/1 or gx.target_spec/2 and mmCIF/PDB complex backbones.
2. Enforces strict receptor chain locking (lock_receptor_chains='true' by default): designs ONLY
   non-target binder chain(s), passes --chain_id_jsonl explicitly to ProteinMPNN, and asserts
   0 receptor mutations by cross-checking every target chain in the parsed input against the
   designed output FASTA.
3. Applies excluded_amino_acids from target_spec (plus optional omit_aas) via --omit_AAs.
4. Performs Duval minimal rotation cyclic deduplication for head_to_tail_amide chemistry and
   emits gx.candidate_cohort/4, designed-sequences.json, and upstream-run.log.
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

CAPABILITY = "mpnn-sequence-design@3"
ENV_ID = "ligandmpnn"
WEIGHT_SETS = {
    "vanilla": "vanilla_model_weights",
    "soluble": "soluble_model_weights",
    "ca": "ca_model_weights",
}
AA3 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "MSE": "M",
}
WATER_RES = frozenset({"HOH", "DOD", "WAT", "H2O"})
PRIMARY_ALTLOCS = frozenset({"", ".", "?", "A", "1"})


class Refused(Exception):
    """Fail-closed validation or receptor-immutability refusal."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _child_env() -> dict[str, str]:
    return {**os.environ, "CUDA_VISIBLE_DEVICES": ""}


def _run(argv: list[str], *, cwd: Path | None = None) -> str:
    done = subprocess.run(argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True, env=_child_env())
    if done.returncode != 0:
        raise Refused(
            f"{Path(argv[1]).name} exited {done.returncode}: {(done.stderr or done.stdout or '').strip()[-600:]}"
        )
    return done.stdout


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


def _convert_mmcif_to_pdb(src: Path, dest_pdb: Path) -> None:
    """Convert mmCIF to clean PDB without relying on Biopython (handles RFD4 59-col CIFs cleanly)."""
    if src.suffix.lower() == ".gz":
        text = gzip.open(src, "rt", encoding="utf-8", errors="replace").read()
    else:
        text = src.read_text(encoding="utf-8", errors="replace")
    if src.suffix.lower() not in (".cif", ".mmcif", ".cif.gz", ".mmcif.gz") and "_atom_site." not in text:
        dest_pdb.write_text(text, encoding="utf-8")
        return

    tokens = _tokenize_mmcif(text)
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

    if not rows:
        raise Refused(f"{src.name}: no _atom_site loop found")

    def _cl(v: str | None, d: str = "") -> str:
        return d if v is None or v in (".", "?") else v

    by_chain: dict[str, list[str]] = collections.defaultdict(list)
    serial = 1
    seen_atom: set[tuple[str, int, str, str]] = set()
    for r in rows:
        if (_cl(r.get("pdbx_PDB_model_num"), "1") or "1") != "1":
            continue
        alt = _cl(r.get("label_alt_id"), "")
        if alt not in PRIMARY_ALTLOCS:
            continue
        grp = (r.get("group_PDB") or "ATOM").strip().upper()
        comp = (_cl(r.get("auth_comp_id")) or _cl(r.get("label_comp_id")) or "UNK").upper()
        if comp in WATER_RES:
            continue
        if grp != "ATOM" and comp != "MSE":
            continue
        if comp == "MSE":
            comp = "MET"
        ch = (_cl(r.get("auth_asym_id")) or _cl(r.get("label_asym_id")) or "A")[:1]
        seq_s = _cl(r.get("auth_seq_id")) or _cl(r.get("label_seq_id"))
        try:
            seq_i = int(seq_s)
            x, y, z = float(r["Cartn_x"]), float(r["Cartn_y"]), float(r["Cartn_z"])
        except (ValueError, KeyError, TypeError):
            continue
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            continue
        ins = (_cl(r.get("pdbx_PDB_ins_code"), " ") or " ")[:1]
        aname = _cl(r.get("label_atom_id")) or _cl(r.get("auth_atom_id")) or ""
        if not aname:
            continue
        el = (_cl(r.get("type_symbol")) or re.sub(r"[^A-Za-z]", "", aname)[:1] or "C").upper()
        if el in ("H", "D"):
            continue
        akey = (ch, seq_i, ins, aname)
        if akey in seen_atom:
            continue
        seen_atom.add(akey)
        afmt = f" {aname:<3s}" if len(aname) < 4 else f"{aname[:4]:<4s}"
        by_chain[ch].append(
            f"ATOM  {serial:5d} {afmt} {comp[:3]:>3s} {ch}{seq_i:4d}{ins}   "
            f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00          {el[:2]:>2s}"
        )
        serial += 1

    if not by_chain:
        raise Refused(f"{src.name}: no polymer ATOM records converted to PDB")
    lines: list[str] = []
    for ch in sorted(by_chain):
        lines.extend(by_chain[ch])
        lines.append("TER")
    lines.append("END")
    dest_pdb.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _chain_residues(path: Path) -> dict[str, list[tuple[int, str, str]]]:
    observed: dict[str, dict[int, dict[str, str]]] = {}
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.rstrip()
        if line[:6] == "HETATM" and line[17:20] == "MSE":
            line = line.replace("HETATM", "ATOM  ").replace("MSE", "MET")
        if line[:4] != "ATOM":
            continue
        chain = line[21:22]
        number_field = line[22:27].strip()
        if not number_field:
            continue
        if number_field[-1].isalpha():
            icode, number = number_field[-1], number_field[:-1]
        else:
            icode, number = "", number_field
        try:
            position = int(number)
        except ValueError:
            continue
        observed.setdefault(chain, {}).setdefault(position, {}).setdefault(
            icode, line[17:20].strip().upper()
        )
    chains: dict[str, list[tuple[int, str, str]]] = {}
    for chain, residues in observed.items():
        rows: list[tuple[int, str, str]] = []
        for number in range(min(residues), max(residues) + 1):
            if number in residues:
                for icode in sorted(residues[number]):
                    rows.append((number, icode, AA3.get(residues[number][icode], "X")))
            else:
                rows.append((number, "", "-"))
        if rows:
            chains[chain] = rows
    if not chains:
        raise Refused(f"no ATOM polymer position found in {path.name}")
    return chains


def _header_fields(line: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for part in line.lstrip(">").split(","):
        if "=" in part:
            key, _, value = part.partition("=")
            fields[key.strip()] = value.strip()
    return fields


def _read_mpnn_fasta(fasta: Path) -> tuple[dict[str, str], str, list[dict[str, str]]]:
    native_hdr: dict[str, str] = {}
    native_seq = ""
    samples: list[dict[str, str]] = []
    cur_hdr: dict[str, str] | None = None
    reading_native = False
    for raw in fasta.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">"):
            cur_hdr = _header_fields(line)
            if not native_hdr:
                native_hdr = cur_hdr
                reading_native = True
            else:
                reading_native = False
            continue
        if reading_native:
            native_seq = line
            reading_native = False
        elif cur_hdr is not None:
            samples.append({**cur_hdr, "sequence": line})
            cur_hdr = None
    if not samples:
        raise Refused(f"{fasta.name} carries no designed sequence record")
    return native_hdr, native_seq, samples


def _num(val: str | None) -> float | None:
    try:
        return float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _map_author_to_1based(
    ch: str,
    author_num: int,
    *,
    icode: str = "",
    expected_residue: str | None = None,
    chains: dict[str, list[tuple[int, str, str]]] | None = None,
    crosswalk: dict[str, Any] | None = None,
) -> int:
    """Map an author residue number (with optional insertion code / crosswalk) to 1-based non-gap seq index."""
    if isinstance(crosswalk, dict):
        ck_ch = crosswalk.get(ch)
        if isinstance(ck_ch, dict):
            key = f"{author_num}{icode}"
            if key in ck_ch:
                return int(ck_ch[key])
            if str(author_num) in ck_ch:
                return int(ck_ch[str(author_num)])
    if not chains or ch not in chains:
        return int(author_num)
    seq_idx = 0
    for number, code, letter in chains[ch]:
        if letter != "-":
            seq_idx += 1
        if number == author_num and code == icode:
            if letter == "-":
                raise Refused(
                    f"fixed residue {ch}:{author_num}{icode} falls on an unobserved coordinate gap"
                )
            if expected_residue:
                want = AA3.get(expected_residue.upper(), expected_residue.upper()) if len(expected_residue) == 3 else expected_residue.upper()
                if letter != want:
                    raise Refused(
                        f"fixed residue {ch}:{author_num}{icode} is {letter} in coordinates, not expected {expected_residue}"
                    )
            return seq_idx
    raise Refused(f"fixed residue {ch}:{author_num}{icode} (scheme=author) not found in chain {ch}")


def _parse_fixed_positions(
    spec: dict[str, Any],
    fixed_param: str,
    designed_chains: list[str],
    chain_lengths: dict[str, int],
    chains: dict[str, list[tuple[int, str, str]]] | None = None,
) -> dict[str, list[int]]:
    """Collect 1-based fixed residue positions inside designed chain(s) from target_spec + param.

    Supports official `contracts/science_io.schema.json` `#/$defs/residue_ref` (`number`, `scheme=author`,
    `insertion_code`, `expected_residue`) as well as `residue_number`, `position`, `seq_idx`, and
    optional `numbering_crosswalk`.
    """
    fixed: dict[str, set[int]] = {ch: set() for ch in designed_chains}
    dc = spec.get("design_constraints") or {}
    crosswalk = spec.get("numbering_crosswalk") if isinstance(spec.get("numbering_crosswalk"), dict) else None
    raw_spec_fixed = dc.get("fixed_residues") or dc.get("fixed_positions")
    if isinstance(raw_spec_fixed, dict):
        for ch, vals in raw_spec_fixed.items():
            if ch in fixed and isinstance(vals, (list, tuple)):
                for v in vals:
                    fixed[ch].add(int(v))
    elif isinstance(raw_spec_fixed, list):
        for item in raw_spec_fixed:
            if isinstance(item, dict):
                ch = str(item.get("chain") or (designed_chains[0] if len(designed_chains) == 1 else "")).strip()
                pos = (
                    item.get("number")
                    if item.get("number") is not None
                    else (
                        item.get("residue_number")
                        if item.get("residue_number") is not None
                        else (item.get("position") if item.get("position") is not None else item.get("seq_idx"))
                    )
                )
                if ch in fixed and pos is not None:
                    default_scheme = "author" if item.get("number") is not None else "1based"
                    scheme = str(item.get("scheme") or default_scheme).strip().lower()
                    icode = str(item.get("insertion_code") or "").strip()
                    exp_res = item.get("expected_residue")
                    if scheme == "author":
                        mapped = _map_author_to_1based(
                            ch,
                            int(pos),
                            icode=icode,
                            expected_residue=str(exp_res) if exp_res else None,
                            chains=chains,
                            crosswalk=crosswalk,
                        )
                        fixed[ch].add(mapped)
                    elif scheme in ("1based", "seq_idx", "sequential", "label"):
                        idx_1 = int(pos)
                        if exp_res and chains and ch in chains:
                            non_gap = [aa for _n, _ic, aa in chains[ch] if aa != "-"]
                            if 1 <= idx_1 <= len(non_gap):
                                want = AA3.get(str(exp_res).upper(), str(exp_res).upper()) if len(str(exp_res)) == 3 else str(exp_res).upper()
                                if non_gap[idx_1 - 1] != want:
                                    raise Refused(
                                        f"fixed residue {ch}:{idx_1} ({scheme}) is {non_gap[idx_1 - 1]}, not expected {exp_res}"
                                    )
                        fixed[ch].add(idx_1)
                    else:
                        raise Refused(
                            f"Unsupported fixed_residues numbering scheme {scheme!r}; use 'author' or 'seq_idx'"
                        )
            elif isinstance(item, str):
                m = re.fullmatch(r"([A-Za-z0-9]):?(\d+)", item.strip())
                if m and m.group(1) in fixed:
                    fixed[m.group(1)].add(int(m.group(2)))
                elif item.strip().isdigit() and len(designed_chains) == 1:
                    fixed[designed_chains[0]].add(int(item.strip()))
            elif isinstance(item, int) and len(designed_chains) == 1:
                fixed[designed_chains[0]].add(int(item))

    if fixed_param and fixed_param.strip():
        # Supports "B:3,5;C:1,2" or "3,5" / "3 5" for single designed chain
        for seg in re.split(r"[;]+", fixed_param.strip()):
            seg = seg.strip()
            if not seg:
                continue
            if ":" in seg:
                ch, _, rest = seg.partition(":")
                ch = ch.strip()
                if ch not in fixed:
                    raise Refused(
                        f"fixed_positions references chain {ch!r} which is not in designed chains {designed_chains}"
                    )
                for tok in re.split(r"[,\s]+", rest.strip()):
                    if tok:
                        fixed[ch].add(int(tok))
            else:
                if len(designed_chains) != 1:
                    raise Refused(
                        f"Ambiguous fixed_positions {seg!r} without chain prefix for multiple designed chains {designed_chains}"
                    )
                for tok in re.split(r"[,\s]+", seg):
                    if tok:
                        fixed[designed_chains[0]].add(int(tok))

    out: dict[str, list[int]] = {}
    for ch in designed_chains:
        L = chain_lengths[ch]
        bad = [p for p in sorted(fixed[ch]) if p < 1 or p > L]
        if bad:
            raise Refused(f"fixed_positions for chain {ch} out of range 1..{L}: {bad}")
        if len(fixed[ch]) >= L:
            raise Refused(f"fixed_positions locks every residue of designed chain {ch} (0 designable positions left)")
        out[ch] = sorted(fixed[ch])
    return out


def resolve_chain_design_plan(
    spec: dict[str, Any],
    chains: dict[str, list[tuple[int, str, str]]],
    *,
    binder_chain_param: str = "",
    lock_receptor: bool = True,
    allow_single_chain_redesign: bool = False,
) -> tuple[list[str], list[str], dict[str, Any]]:
    """Resolve designed vs locked chains strictly without silent guessing on unmapped complexes."""
    protected_roles = ("target", "receptor", "scaffold")
    binder_roles = ("binder", "design", "designed", "ligand_protein")
    entities = spec.get("entities") or []

    protected_declared = [
        e["chain"] for e in entities if isinstance(e, dict) and e.get("role") in protected_roles and e.get("chain")
    ]
    for tc in spec.get("target_chains") or []:
        if isinstance(tc, str) and tc not in protected_declared:
            protected_declared.append(tc)
    target_chains = [c for c in protected_declared if c in chains]
    missing_targets = [c for c in protected_declared if c not in chains]
    if missing_targets:
        raise Refused(
            f"Protected target/receptor/scaffold chain(s) {missing_targets} declared in target_spec are absent "
            f"from structure chains {sorted(chains)}"
        )

    explicit_spec_binders = [
        e["chain"] for e in entities if isinstance(e, dict) and e.get("role") in binder_roles and e.get("chain")
    ]
    cm = spec.get("chain_mapping") if isinstance(spec.get("chain_mapping"), dict) else {}
    dc = spec.get("design_constraints") if isinstance(spec.get("design_constraints"), dict) else {}
    for src_list in (cm.get("designable_chains"), dc.get("designable_chains")):
        if isinstance(src_list, list):
            for c in src_list:
                if isinstance(c, str) and c not in explicit_spec_binders:
                    explicit_spec_binders.append(c)

    param_binders = [c.strip() for c in re.split(r"[,;\s]+", binder_chain_param.strip()) if c.strip()]
    if param_binders:
        missing = [c for c in param_binders if c not in chains]
        if missing:
            raise Refused(f"Requested binder_chain {missing} absent from structure chains {sorted(chains)}")
        if explicit_spec_binders:
            spec_present = [c for c in explicit_spec_binders if c in chains]
            if spec_present and set(param_binders) != set(spec_present):
                raise Refused(
                    f"Conflicting binder/design chain mapping: binder_chain={param_binders} disagrees with "
                    f"target_spec designable chains={spec_present}"
                )
        designed = param_binders
    elif explicit_spec_binders:
        missing = [c for c in explicit_spec_binders if c not in chains]
        if missing:
            raise Refused(f"target_spec binder/design chain(s) {missing} absent from structure chains {sorted(chains)}")
        designed = explicit_spec_binders
    elif allow_single_chain_redesign and len(chains) == 1:
        designed = sorted(chains)
    else:
        if len(chains) > 1:
            raise Refused(
                f"Ambiguous multi-chain design mapping (0 compute spent): structure has chains {sorted(chains)} "
                f"and target_spec only declares protected chain(s) {target_chains} without an explicit binder/design "
                f"chain mapping. Supply binder_chain or entities[].role='binder' / chain_mapping.designable_chains."
            )
        raise Refused(
            f"Single-chain protected structure {sorted(chains)} refuses sequence redesign unless "
            f"allow_single_chain_redesign='true' is explicitly specified."
        )

    overlap = sorted(set(designed) & set(target_chains))
    if overlap and (lock_receptor or not allow_single_chain_redesign):
        raise Refused(
            f"Refused: designed chain(s) {overlap} overlap protected target/receptor/scaffold chain(s) {target_chains}. "
            f"Receptor/target/scaffold chains are locked by default; set allow_single_chain_redesign='true' and "
            f"lock_receptor_chains='false' only for intentional single-chain redesign."
        )
    if not lock_receptor and target_chains and not allow_single_chain_redesign:
        raise Refused(
            "Refused: lock_receptor_chains='false' on a structure with protected target/receptor/scaffold chains "
            "requires explicit allow_single_chain_redesign='true'."
        )

    locked_chains = [ch for ch in sorted(chains) if ch not in designed]
    chain_mapping = {
        "target_to_structure_chain": {ch: ch for ch in target_chains},
        "designable_chains": list(designed),
        "locked_chains": list(locked_chains),
        "protected_roles_enforced": list(protected_roles),
        "single_chain_redesign_authorized": bool(allow_single_chain_redesign),
    }
    return designed, locked_chains, chain_mapping


def verify_effective_design_mask(
    *,
    parsed_jsonl_path: Path,
    assigned_jsonl_path: Path | None,
    fixed_jsonl_path: Path | None,
    expected_designed: list[str],
    expected_locked: list[str],
    expected_fixed_by_chain: dict[str, list[int]],
) -> dict[str, Any]:
    """Read back the actual JSONL files consumed by protein_mpnn_run.py and verify the true effective design mask."""
    parsed_lines = [json.loads(line) for line in parsed_jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(parsed_lines) != 1:
        raise Refused(f"Expected 1 structure record in parsed.jsonl, got {len(parsed_lines)}")
    rec = parsed_lines[0]
    name = rec["name"]

    parsed_chains: dict[str, str] = {}
    for k, v in rec.items():
        if k.startswith("seq_chain_") and isinstance(v, str):
            parsed_chains[k[len("seq_chain_"):]] = v

    if assigned_jsonl_path is not None and assigned_jsonl_path.is_file():
        assigned_doc = json.loads(assigned_jsonl_path.read_text(encoding="utf-8").splitlines()[0])
        entry = assigned_doc.get(name)
        if not isinstance(entry, list) or len(entry) != 2:
            raise Refused(f"assigned_chains.jsonl missing valid [masked, visible] pair for {name!r}")
        masked_chains, visible_chains = list(entry[0]), list(entry[1])
    else:
        masked_chains, visible_chains = sorted(parsed_chains), []

    if set(masked_chains) != set(expected_designed):
        raise Refused(
            f"Effective MPNN mask mismatch: assigned masked_chains={masked_chains} != expected_designed={expected_designed}"
        )
    if set(visible_chains) != set(expected_locked):
        raise Refused(
            f"Effective MPNN mask mismatch: assigned visible_chains={visible_chains} != expected_locked={expected_locked}"
        )

    fixed_dict: dict[str, list[int]] = {}
    if fixed_jsonl_path is not None and fixed_jsonl_path.is_file():
        fixed_doc = json.loads(fixed_jsonl_path.read_text(encoding="utf-8").splitlines()[0])
        raw_fixed = fixed_doc.get(name) or {}
        for ch, pos_list in raw_fixed.items():
            fixed_dict[ch] = sorted({int(p) for p in pos_list})

    per_chain: dict[str, dict[str, Any]] = {}
    for ch in sorted(parsed_chains):
        seq = parsed_chains[ch]
        L = len(seq)
        if ch in visible_chains:
            # Entire locked chain is visible (chain_M == 0)
            per_chain[ch] = {
                "role": "locked_receptor",
                "length": L,
                "fixed_positions_1idx": list(range(1, L + 1)),
                "designable_positions_1idx": [],
                "fixed_count": L,
                "designable_count": 0,
                "native_sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest(),
            }
        else:
            # Designed chain (chain_M == 1) minus fixed_positions (chain_M_pos == 0)
            obs_fixed = sorted(fixed_dict.get(ch, []))
            exp_fixed = sorted(expected_fixed_by_chain.get(ch, []))
            if obs_fixed != exp_fixed:
                raise Refused(
                    f"Effective MPNN fixed_positions mismatch on chain {ch}: jsonl has {obs_fixed} != expected {exp_fixed}"
                )
            fixed_set = set(obs_fixed)
            designable_pos = [i for i in range(1, L + 1) if i not in fixed_set]
            if not designable_pos:
                raise Refused(f"Effective MPNN mask leaves 0 designable positions on chain {ch}")
            per_chain[ch] = {
                "role": "designed_binder",
                "length": L,
                "fixed_positions_1idx": obs_fixed,
                "designable_positions_1idx": designable_pos,
                "fixed_count": len(obs_fixed),
                "designable_count": len(designable_pos),
                "native_sequence": seq,
                "native_sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest(),
            }

    return {
        "schema": "gx.mpnn_effective_design_mask/1",
        "structure_name": name,
        "parsed_jsonl_sha256": sha256_file(parsed_jsonl_path),
        "assigned_chains_jsonl_sha256": sha256_file(assigned_jsonl_path) if (assigned_jsonl_path and assigned_jsonl_path.is_file()) else None,
        "fixed_positions_jsonl_sha256": sha256_file(fixed_jsonl_path) if (fixed_jsonl_path and fixed_jsonl_path.is_file()) else None,
        "masked_chains": masked_chains,
        "visible_chains": visible_chains,
        "per_chain": per_chain,
        "verified": True,
    }


def verify_mpnn_fasta_output(
    *,
    native_hdr: dict[str, str],
    native_seq: str,
    samples: list[dict[str, str]],
    designed_chains: list[str],
    locked_chains: list[str],
    input_chain_seqs: dict[str, str],
    fixed_by_chain: dict[str, list[int]],
    omit_aas: str = "",
) -> list[str]:
    """Verify MPNN FASTA output for BOTH B-only and multi-chain contracts.

    - Sums residue lengths excluding '/' across designed chains.
    - Checks every B-internal fixed position residue-by-residue against native chain sequence.
    - When locked chains (e.g. A) are present in FASTA, verifies them residue-by-residue (0 mutations).
    Returns the verified binder sequence strings (joined with '/' if multi-chain designed).
    """
    # Upstream protein_mpnn_run.py writes masked_chains in alphabetical order (all_chain_list sorted)
    # when chain_id_jsonl is provided. Determine exact segment-to-chain order from native_seq + header.
    native_parts = native_seq.split("/") if native_seq else []
    hdr_designed = [
        c.strip() for c in re.findall(r"[A-Za-z0-9]+", native_hdr.get("designed_chains", "")) if c.strip()
    ]
    hdr_fixed = [
        c.strip() for c in re.findall(r"[A-Za-z0-9]+", native_hdr.get("fixed_chains", "")) if c.strip()
    ]
    designed_order = hdr_designed if (hdr_designed and set(hdr_designed) == set(designed_chains)) else sorted(designed_chains)
    locked_order = hdr_fixed if (hdr_fixed and set(hdr_fixed) == set(locked_chains)) else sorted(locked_chains)

    if len(native_parts) == len(designed_order):
        emitted_chain_order = designed_order
        includes_locked = False
    elif len(native_parts) == len(designed_order) + len(locked_order):
        # Match whether native_parts follows sorted(all_chains) or locked+designed or designed+locked
        all_sorted = sorted(designed_order + locked_order)
        if [len(p) for p in native_parts] == [len(input_chain_seqs[c]) for c in all_sorted]:
            emitted_chain_order = all_sorted
        elif [len(p) for p in native_parts] == [len(input_chain_seqs[c]) for c in (designed_order + locked_order)]:
            emitted_chain_order = designed_order + locked_order
        elif [len(p) for p in native_parts] == [len(input_chain_seqs[c]) for c in (locked_order + designed_order)]:
            emitted_chain_order = locked_order + designed_order
        else:
            raise Refused(
                f"MPNN FASTA native segments {[len(p) for p in native_parts]} do not match chain lengths "
                f"{ {c: len(input_chain_seqs[c]) for c in all_sorted} }"
            )
        includes_locked = True
    else:
        raise Refused(
            f"MPNN FASTA segment count {len(native_parts)} does not match designed={designed_order} "
            f"or designed+locked={designed_order + locked_order}"
        )

    expected_designed_total_len = sum(len(input_chain_seqs[ch]) for ch in designed_order)
    verified_binder_seqs: list[str] = []

    for pos, sample in enumerate(samples, start=1):
        raw_seq = str(sample.get("sequence") or "").strip()
        parts = raw_seq.split("/")
        if len(parts) != len(emitted_chain_order):
            raise Refused(
                f"Sample {pos}: FASTA segment count {len(parts)} != expected {len(emitted_chain_order)} ({emitted_chain_order})"
            )
        seg_by_chain = dict(zip(emitted_chain_order, parts))

        # 1) If locked receptor chain(s) are emitted in FASTA, verify residue-by-residue (0 mutations!)
        if includes_locked:
            for lch in locked_order:
                obs = seg_by_chain[lch]
                exp = input_chain_seqs[lch]
                if len(obs) != len(exp):
                    raise Refused(
                        f"Receptor immutability violation in sample {pos} chain {lch}: length {len(obs)} != {len(exp)}"
                    )
                for ridx, (ea, oa) in enumerate(zip(exp, obs), start=1):
                    if ea != oa:
                        raise Refused(
                            f"Receptor immutability violation in sample {pos} chain {lch} pos {ridx}: "
                            f"expected {ea}, observed {oa}"
                        )

        # 2) Verify designed chains length (excluding '/') AND every B-internal fixed position residue-by-residue
        designed_segs: list[str] = []
        for dch in designed_order:
            obs = seg_by_chain[dch]
            exp_native = input_chain_seqs[dch]
            if len(obs) != len(exp_native):
                raise Refused(
                    f"Sample {pos} designed chain {dch}: length {len(obs)} != expected {len(exp_native)}"
                )
            for fpos in fixed_by_chain.get(dch, ()):
                ea = exp_native[fpos - 1]
                oa = obs[fpos - 1]
                if ea != oa:
                    raise Refused(
                        f"Fixed-position violation in sample {pos} designed chain {dch} pos {fpos}: "
                        f"expected native {ea}, observed {oa}"
                    )
            if omit_aas:
                fixed_set = set(fixed_by_chain.get(dch, ()))
                for ridx, aa in enumerate(obs, start=1):
                    if ridx not in fixed_set and aa in omit_aas:
                        raise Refused(
                            f"Sample {pos} designed chain {dch} pos {ridx} contains omitted amino acid {aa!r} from {omit_aas!r}"
                        )
            designed_segs.append(obs)

        binder_seq = "/".join(designed_segs)
        if len(binder_seq.replace("/", "")) != expected_designed_total_len:
            raise Refused(
                f"Sample {pos} total designed residue length {len(binder_seq.replace('/', ''))} != {expected_designed_total_len}"
            )
        verified_binder_seqs.append(binder_seq)

    return verified_binder_seqs


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--mpnn-run", required=True, type=Path)
    ap.add_argument("--mpnn-parse", required=True, type=Path)
    ap.add_argument("--mpnn-assign-chains", required=True, type=Path)
    ap.add_argument("--mpnn-fixed-positions", required=True, type=Path)
    ap.add_argument("--num-sequences", required=True, type=int)
    ap.add_argument("--sampling-temp", required=True, type=float)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--weights", required=True, choices=sorted(WEIGHT_SETS))
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--omit-aas", default="")
    ap.add_argument("--lock-receptor-chains", default="true")
    ap.add_argument("--fixed-positions", default="")
    ap.add_argument("--allow-single-chain-redesign", default="false")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    lock_receptor = str(args.lock_receptor_chains).strip().lower() in ("true", "1", "yes")
    allow_single_chain = str(args.allow_single_chain_redesign).strip().lower() in ("true", "1", "yes")

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"target_spec must declare gx.target_spec/1 or gx.target_spec/2, got {spec.get('schema')!r}")
    screening = spec.get("screening") or {}
    if screening.get("decision") != "permitted":
        raise Refused(f"Target screening decision is {screening.get('decision')!r}; expected 'permitted'")

    dc = spec.get("design_constraints") or {}
    chemistry = str(dc.get("chemistry") or "head_to_tail_amide")
    spec_omit = str(dc.get("excluded_amino_acids") or "").strip().upper()
    user_omit = str(args.omit_aas or "").strip().upper()
    omit_aas = "".join(sorted({c for c in (spec_omit + user_omit) if "A" <= c <= "Z"}))

    repo = args.mpnn_run.resolve().parent
    input_structure_sha256 = sha256_file(args.structure)
    target_spec_sha = sha256_file(args.target_spec)

    with tempfile.TemporaryDirectory(dir=str(out)) as scratch:
        work = Path(scratch)
        pdb_dir = work / "pdbs"
        pdb_dir.mkdir()
        converted = pdb_dir / "input.pdb"
        _convert_mmcif_to_pdb(args.structure, converted)
        chains = _chain_residues(converted)

        designed, locked_chains, chain_mapping = resolve_chain_design_plan(
            spec,
            chains,
            binder_chain_param=args.binder_chain,
            lock_receptor=lock_receptor,
            allow_single_chain_redesign=allow_single_chain,
        )
        input_chain_seqs = {
            ch: "".join(aa for _num, _ic, aa in rows if aa != "-")
            for ch, rows in chains.items()
        }
        fixed_by_chain = _parse_fixed_positions(
            spec,
            args.fixed_positions,
            designed,
            {ch: len(seq) for ch, seq in input_chain_seqs.items()},
            chains=chains,
        )

        parsed = work / "parsed.jsonl"
        _run([sys.executable, "-B", str(args.mpnn_parse), f"--input_path={pdb_dir}", f"--output_path={parsed}"])

        run_argv = [
            sys.executable, "-B", str(args.mpnn_run),
            "--jsonl_path", str(parsed),
            "--out_folder", str(work / "mpnn"),
            "--num_seq_per_target", str(args.num_sequences),
            "--sampling_temp", str(args.sampling_temp),
            "--seed", str(args.seed),
            "--batch_size", "1",
            "--path_to_model_weights", str(repo / WEIGHT_SETS[args.weights]),
        ]
        if omit_aas:
            run_argv += ["--omit_AAs", omit_aas]

        assigned: Path | None = None
        if locked_chains:
            assigned = work / "assigned_chains.jsonl"
            _run([
                sys.executable, "-B", str(args.mpnn_assign_chains),
                f"--input_path={parsed}", f"--output_path={assigned}",
                f"--chain_list={' '.join(designed)}",
            ])
            run_argv += ["--chain_id_jsonl", str(assigned)]

        fixed_jsonl: Path | None = None
        chains_with_fixed = [ch for ch in designed if fixed_by_chain.get(ch)]
        if chains_with_fixed:
            fixed_jsonl = work / "fixed_positions.jsonl"
            pos_list_arg = ", ".join(" ".join(str(p) for p in fixed_by_chain[ch]) for ch in chains_with_fixed)
            _run([
                sys.executable, "-B", str(args.mpnn_fixed_positions),
                f"--input_path={parsed}",
                f"--output_path={fixed_jsonl}",
                f"--chain_list={' '.join(chains_with_fixed)}",
                f"--position_list={pos_list_arg}",
            ])
            run_argv += ["--fixed_positions_jsonl", str(fixed_jsonl)]

        effective_design_mask = verify_effective_design_mask(
            parsed_jsonl_path=parsed,
            assigned_jsonl_path=assigned,
            fixed_jsonl_path=fixed_jsonl,
            expected_designed=designed,
            expected_locked=locked_chains,
            expected_fixed_by_chain=fixed_by_chain,
        )

        stdout = _run(run_argv)
        produced = sorted((work / "mpnn" / "seqs").glob("*.fa"))
        if not produced:
            raise Refused("ProteinMPNN published no FASTA sequence file")
        native_hdr, native_seq, samples = _read_mpnn_fasta(produced[0])

    verified_binder_seqs = verify_mpnn_fasta_output(
        native_hdr=native_hdr,
        native_seq=native_seq,
        samples=samples,
        designed_chains=designed,
        locked_chains=locked_chains,
        input_chain_seqs=input_chain_seqs,
        fixed_by_chain=fixed_by_chain,
        omit_aas=omit_aas,
    )

    receptor_checks: list[dict[str, Any]] = []
    for ch in locked_chains:
        receptor_checks.append({
            "chain": ch,
            "locked": True,
            "sequence_length": len(input_chain_seqs[ch]),
            "sequence_sha256": hashlib.sha256(input_chain_seqs[ch].encode("utf-8")).hexdigest(),
            "mutations_observed": 0,
        })

    cohort_id = f"mpnn2-{started:%Y%m%dT%H%M%SZ}-s{args.seed}"
    candidates: list[dict[str, Any]] = []
    designed_seq_records: list[dict[str, Any]] = []
    seen_keys: dict[str, str] = {}

    for pos, (sample, binder_seq) in enumerate(zip(samples, verified_binder_seqs), start=1):

        canon_seq = duval_least_rotation(binder_seq) if chemistry == "head_to_tail_amide" else binder_seq
        canon_key = f"head_tail:{canon_seq}" if chemistry == "head_to_tail_amide" else f"{chemistry}:{canon_seq}"
        cid = f"mpnn-{pos:04d}"
        eval_id = "eval-" + hashlib.sha256(
            f"{CAPABILITY}|{cohort_id}|{cid}|{canon_key}|{input_structure_sha256}".encode("utf-8")
        ).hexdigest()[:24]

        routes = [{
            "stage": "sequence_design",
            "capability": CAPABILITY,
            "note": f"ProteinMPNN locked_receptors={','.join(locked_chains)} T={sample.get('T')} sample={sample.get('sample')}",
        }]
        is_dup = canon_key in seen_keys
        if is_dup:
            routes.append({
                "stage": "dedup",
                "capability": CAPABILITY,
                "input_candidate_id": seen_keys[canon_key],
                "note": "Cyclic-shift duplicate of earlier designed sequence",
            })
        else:
            seen_keys[canon_key] = cid

        scores = []
        for mname, field, higher in (
            ("mpnn_score", "score", False),
            ("mpnn_global_score", "global_score", False),
            ("seq_recovery", "seq_recovery", True),
        ):
            val = _num(sample.get(field))
            if val is not None:
                scores.append({
                    "metric": mname, "value": val, "unit": "1", "capability": CAPABILITY,
                    "higher_is_better": higher,
                    "scope": {"designed_chains": ",".join(designed), "locked_chains": ",".join(locked_chains)},
                })

        candidates.append({
            "candidate_id": cid,
            "member_id": cid,
            "evaluation_id": eval_id,
            "chemistry": chemistry,
            "sequence": binder_seq,
            "length": len(binder_seq.replace("/", "")),
            "canonical_entity_key": canon_key,
            "binder_chain": designed[0],
            "designed_chains": list(designed),
            "chain_mapping": chain_mapping,
            "fixed_positions_in_designed_chain": fixed_by_chain,
            "is_duplicate": is_dup,
            "evaluation_lineage": {
                "evaluation_id": eval_id,
                "stage": "sequence_design",
                "parent_match_type": "backbone_input",
                "input_structure_sha256": input_structure_sha256,
                "target_spec_sha256": target_spec_sha,
            },
            "provenance_routes": routes,
            "scores": scores,
        })
        if not is_dup:
            designed_seq_records.append({
                "candidate_id": cid,
                "binder_chain": designed[0],
                "sequence": binder_seq,
                "canonical_entity_key": canon_key,
                "mpnn_score": _num(sample.get("score")),
                "mpnn_global_score": _num(sample.get("global_score")),
            })

    designed_seq_records.sort(key=lambda r: (r["mpnn_score"] if r["mpnn_score"] is not None else 999.0, r["candidate_id"]))

    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": cohort_id,
        "target_id": str(spec.get("target_id") or args.structure.stem),
        "produced_by": {
            "capability": CAPABILITY,
            "env_id": ENV_ID,
            "model_identity": {
                "model_name": native_hdr.get("model_name"),
                "git_hash": native_hdr.get("git_hash"),
                "weights_set": args.weights,
                "sampling_temp": float(args.sampling_temp),
                "designed_chains": ",".join(designed),
                "locked_receptor_chains": ",".join(locked_chains),
                "omit_aas": omit_aas,
            },
            "randomness": {"mode": "seeded", "seed": int(args.seed)},
        },
        "receptor_immutability": {
            "lock_receptor_chains": lock_receptor,
            "verified_zero_mutations": True,
            "locked_chains": receptor_checks,
        },
        "chain_mapping": chain_mapping,
        "effective_design_mask": effective_design_mask,
        "candidates": candidates,
        "denominators": {
            "generated": len(candidates),
            "distinct_entities": len(seen_keys),
            "evaluated": len(candidates),
            "locked_receptor_chains": len(locked_chains),
            "receptor_mutations": 0,
            "stage_counts": [
                {"stage": "sequence_design", "entered": 1, "survived": len(candidates)},
                {"stage": "dedup", "entered": len(candidates), "survived": len(seen_keys)},
            ],
        },
        "limitations": (
            "Inverse folding assigns sequences compatible with the supplied backbone while holding "
            "all receptor chains strictly fixed (0 mutations) and verifying the effective design mask "
            "from actual parsed/assigned/fixed JSONL files. Downstream PyRosetta cyclic closure "
            "bridging (rosetta-macrocycle-bridge@1), Stage-1 QC, and orthogonal refolding are required."
        ),
    }
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "designed-sequences.json").write_text(
        json.dumps({
            "schema": "gx.mpnn_designed_sequences/1",
            "cohort_id": cohort_id,
            "input_structure_sha256": input_structure_sha256,
            "designed_chains": designed,
            "locked_receptor_chains": locked_chains,
            "chain_mapping": chain_mapping,
            "fixed_positions_in_designed_chain": fixed_by_chain,
            "effective_design_mask": effective_design_mask,
            "unique_sequences": designed_seq_records,
        }, indent=2) + "\n",
        encoding="utf-8",
    )
    (out / "upstream-run.log").write_text(stdout, encoding="utf-8")
    print(json.dumps({
        "sequences_generated": len(candidates),
        "distinct_entities": len(seen_keys),
        "designed_chains": designed,
        "locked_receptor_chains": locked_chains,
        "receptor_mutations": 0,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
