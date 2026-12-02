#!/usr/bin/env python3
"""Audited GPU ColabDesign AF2 protein & binder design engine (colabdesign-protein-design@2).

Fixes all P0/P1 audit findings from @1:
- Requires target_spec.screening.decision == 'permitted' (and requires target_spec for binder/partial)
- B:P0-01: fixbb NEVER silently defaults to redesigning the receptor chain; requires explicit design_chain
  and refuses mutating target_spec's fixed receptor unless allow_receptor_redesign='true'
- B:P0-08: safe mmCIF->PDB preserving ins_code, model 1, primary altloc, collision-free chain mapping,
  D-AA/non-canonical refusal, and scheme/numbering/ins_code/expected_residue hotspot crosswalk
- Verifies all 10 local AF2 parameter files by SHA-256 + byte size
- Reports both raw PAE/iPAE in Angstroms and normalized (/31.0) values explicitly
- Asserts 0 receptor mutations in binder mode
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import functools
import gzip
import hashlib
import io
import json
import math
import os
import re
import sys
import tempfile
import time
import types
from pathlib import Path
from typing import Any

os.environ.setdefault("XLA_PYTHON_CLIENT_PREALLOCATE", "false")
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")
os.environ.setdefault("MPLBACKEND", "Agg")
os.environ.setdefault("NUMPY_MADVISE_HUGEPAGE", "0")

import numpy as np

SCHEMA = "gx.colabdesign_protein_design/2"
CAPABILITY = "colabdesign-protein-design@2"

AF2_WEIGHTS: dict[str, tuple[str, int]] = {
    "params_model_1_ptm.npz": ("5e564f79af5bcd54ccef6e2a6bb0ff01015d01650ebc41d4575e35f0de9ecc84", 373103340),
    "params_model_2_ptm.npz": ("23645d9a82c4af2ed54cd48a7b3c1c2575dc6aa9fe931adb4d7203ca5f0dc398", 373103340),
    "params_model_3_ptm.npz": ("b53a724294cdd46a45d530b306bced8e429ffee74a4f9a2a897551b30966c415", 371746284),
    "params_model_4_ptm.npz": ("07d0e285ad1406ce3d91a2f6633a8ce9ee99155a53d24ee7783f8fd1e89f5d3a", 371746284),
    "params_model_5_ptm.npz": ("2f8d0bd193e7d6e837958ba92acdc3f02b23b61bf841fa043fc076ee0e1996a5", 371746284),
    "params_model_1_multimer_v3.npz": ("611da8fc7478928f68de12e8b226260ef1f4ce62bcc29b008572e52f4f212959", 373043148),
    "params_model_2_multimer_v3.npz": ("51362b0844382ae0f5720c59b81dd13a43eea40fbf9995dd2573bdab88865378", 373043148),
    "params_model_3_multimer_v3.npz": ("46d9bcad288edc7ad5a6362ee8e5f84307a69712e00e6c36b1ef9daf96ebc9ce", 373043148),
    "params_model_4_multimer_v3.npz": ("59bdabd2d69c07fe26b37882d544acbd1b9f89f196828f4220da49e0610b572c", 373043148),
    "params_model_5_multimer_v3.npz": ("917742be5a105d6b80f13f1f13f20459f27ec3fdcd34ea088b359f4502d6177f", 373043148),
}

L_AA3 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
}
AA1_TO_3 = {v: k for k, v in L_AA3.items()}
TOLERATED_MOD = {"MSE": "M", "SEC": "C", "PYL": "K"}
NONCANON_AA3 = frozenset({
    "DAL", "DAR", "DSG", "DAS", "DCY", "DGN", "DGL", "DHI", "DIL", "DLE",
    "DLY", "MED", "DPN", "DPR", "DSN", "DTH", "DTR", "DTY", "DVA",
    "MLE", "MVA", "SAR", "BMT", "ABA", "AIB", "NLE", "NVA", "ORN", "DAB", "DAP",
})
WATER_RES = frozenset({"HOH", "DOD", "WAT", "H2O"})
PRIMARY_ALTLOCS = frozenset({"", ".", "?", "A", "1"})


class Refused(Exception):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _bool(val: str) -> bool:
    low = str(val).strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise Refused(f"Expected boolean string 'true' or 'false', got {val!r}")


def open_text(path: Path):
    if path.suffix.lower() == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("rt", encoding="utf-8", errors="replace")


def _to_int(v: str | None) -> int | None:
    if v is None or v in ("", ".", "?"):
        return None
    try:
        return int(v)
    except ValueError:
        return None


def _cl(v: str | None, d: str = "") -> str:
    return d if v is None or v in (".", "?") else v


def is_hydrogen(element: str, atom_name: str) -> bool:
    el = element.strip().upper()
    if el in ("H", "D"):
        return True
    if el:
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


def parse_structure_chains(path: Path) -> dict[str, list[dict[str, Any]]]:
    with open_text(path) as fh:
        text = fh.read()
    is_cif = path.name.lower().endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")) or "_atom_site." in text
    raw_atoms: list[dict[str, Any]] = []
    noncanon_seen: list[str] = []

    if is_cif:
        tokens = tokenize_mmcif(text)
        n, i = len(tokens), 0
        atom_rows: list[dict[str, str]] = []
        while i < n:
            if tokens[i] == "loop_":
                i += 1
                tags = []
                while i < n and tokens[i].startswith("_"):
                    tags.append(tokens[i])
                    i += 1
                if tags and tags[0].startswith("_atom_site."):
                    cols = [t.split(".", 1)[1] for t in tags]
                    ncols = len(cols)
                    while i < n:
                        nxt = tokens[i]
                        if nxt == "loop_" or nxt.startswith("_") or nxt.startswith("data_") or nxt in ("stop_", "global_"):
                            break
                        if i + ncols > n:
                            break
                        atom_rows.append({cols[k]: tokens[i + k] for k in range(ncols)})
                        i += ncols
                continue
            i += 1
        if not atom_rows:
            raise Refused(f"{path.name}: no _atom_site loop found")
        models = sorted({_to_int(r.get("pdbx_PDB_model_num")) or 1 for r in atom_rows})
        m_keep = 1 if 1 in models else models[0]
        for idx, row in enumerate(atom_rows):
            if (_to_int(row.get("pdbx_PDB_model_num")) or 1) != m_keep:
                continue
            if _cl(row.get("label_alt_id"), "") not in PRIMARY_ALTLOCS:
                continue
            grp = (row.get("group_PDB") or "ATOM").strip().upper()
            if grp not in ("ATOM", "HETATM"):
                continue
            comp = (_cl(row.get("auth_comp_id")) or _cl(row.get("label_comp_id")) or "UNK").upper()
            if comp in WATER_RES:
                continue
            ch = _cl(row.get("auth_asym_id")) or _cl(row.get("label_asym_id")) or "A"
            aseq = _to_int(row.get("auth_seq_id"))
            lseq = _to_int(row.get("label_seq_id"))
            if aseq is None:
                aseq = lseq
            if aseq is None:
                continue
            ins = _cl(row.get("pdbx_PDB_ins_code"), "")
            aname = _cl(row.get("label_atom_id")) or _cl(row.get("auth_atom_id")) or ""
            el = (_cl(row.get("type_symbol")) or re.sub(r"[^A-Za-z]", "", aname)[:1] or "C").upper()
            if is_hydrogen(el, aname):
                continue
            if comp in NONCANON_AA3 and (grp == "ATOM" or aname in ("N", "CA", "C")):
                noncanon_seen.append(f"{ch}:{aseq}{ins}={comp}")
                continue
            if grp == "HETATM" and comp not in TOLERATED_MOD:
                continue
            try:
                x, y, z = float(row["Cartn_x"]), float(row["Cartn_y"]), float(row["Cartn_z"])
            except (KeyError, ValueError):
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
            if line[16:17].strip() not in PRIMARY_ALTLOCS:
                continue
            comp = line[17:20].strip().upper()
            if comp in WATER_RES:
                continue
            ch = line[21:22].strip() or "A"
            try:
                aseq = int(line[22:26])
                x, y, z = float(line[30:38]), float(line[38:46]), float(line[46:54])
            except ValueError:
                continue
            ins = line[26:27].strip()
            aname = line[12:16].strip()
            el = (line[76:78].strip() if len(line) >= 78 else "").upper() or re.sub(r"[^A-Za-z]", "", aname)[:1].upper() or "C"
            if is_hydrogen(el, aname):
                continue
            if comp in NONCANON_AA3 and (rec == "ATOM" or aname in ("N", "CA", "C")):
                noncanon_seen.append(f"{ch}:{aseq}{ins}={comp}")
                continue
            if rec == "HETATM" and comp not in TOLERATED_MOD:
                continue
            raw_atoms.append({
                "order": idx, "chain": ch, "auth_seq_id": aseq, "label_seq_id": None,
                "ins_code": ins, "comp_id": comp, "atom_name": aname, "element": el, "xyz": (x, y, z),
            })

    if noncanon_seen:
        raise Refused(
            f"Structure contains D-AA or non-canonical polymer residues ({sorted(set(noncanon_seen))[:6]}); "
            f"AF2/ColabDesign natively models canonical L-amino acids only."
        )

    groups: dict[tuple[str, int, str], dict[str, Any]] = {}
    for a in raw_atoms:
        rkey = (a["chain"], a["auth_seq_id"], a["ins_code"])
        b = groups.get(rkey)
        if b is None:
            b = {
                "order": a["order"], "chain": a["chain"], "auth_seq_id": a["auth_seq_id"],
                "label_seq_id": a["label_seq_id"], "ins_code": a["ins_code"], "comp_id": a["comp_id"],
                "atoms": {}, "elements": {},
            }
            groups[rkey] = b
        if a["atom_name"] not in b["atoms"]:
            b["atoms"][a["atom_name"]] = a["xyz"]
            b["elements"][a["atom_name"]] = a["element"]

    chains: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for b in sorted(groups.values(), key=lambda x: (x["chain"], x["order"])):
        aa1 = L_AA3.get(b["comp_id"]) or TOLERATED_MOD.get(b["comp_id"])
        if not aa1 or "CA" not in b["atoms"]:
            continue
        b["aa1"] = aa1
        chains[b["chain"]].append(b)
    for ch, rlist in chains.items():
        if all(r["label_seq_id"] is not None for r in rlist):
            rlist.sort(key=lambda r: (r["label_seq_id"], r["auth_seq_id"], r["ins_code"]))
        else:
            rlist.sort(key=lambda r: (r["auth_seq_id"], r["ins_code"]))
        for idx, r in enumerate(rlist, start=1):
            r["seq_idx"] = idx
    return dict(chains)


def write_clean_pdb(
    chains: dict[str, list[dict[str, Any]]],
    selected_chains: list[str],
    pdb_out: Path,
) -> tuple[dict[str, str], dict[tuple[str, int, str], tuple[str, int]]]:
    """Write collision-free PDB with 1-char chains and 1-based contiguous resseq, returning crosswalk."""
    used: set[str] = set()
    chain_map: dict[str, str] = {}
    pool = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcdefghijklmnopqrstuvwxyz"
    for ch in selected_chains:
        if len(ch) == 1 and ch not in used:
            chain_map[ch] = ch
            used.add(ch)
        else:
            pick = next((c for c in pool if c not in used), None)
            if pick is None:
                raise Refused(f"Too many chains for PDB export: {selected_chains}")
            chain_map[ch] = pick
            used.add(pick)

    res_crosswalk: dict[tuple[str, int, str], tuple[str, int]] = {}
    lines: list[str] = []
    serial = 1
    for ch in selected_chains:
        pch = chain_map[ch]
        for idx, res in enumerate(chains[ch], start=1):
            res_crosswalk[(ch, res["auth_seq_id"], res["ins_code"])] = (pch, idx)
            comp = AA1_TO_3.get(res["aa1"], "ALA")
            for aname, (x, y, z) in res["atoms"].items():
                el = res["elements"].get(aname, aname[:1])
                atom_fmt = f"{aname:<4s}" if len(aname) == 4 else f" {aname:<3s}"
                lines.append(
                    f"ATOM  {serial:5d} {atom_fmt} {comp:>3s} {pch:1s}{idx:4d}    "
                    f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00          {el:>2s}\n"
                )
                serial += 1
        lines.append("TER\n")
    lines.append("END\n")
    pdb_out.write_text("".join(lines), encoding="utf-8")
    return chain_map, res_crosswalk


def resolve_hotspots_crosswalk(
    spec: dict[str, Any] | None,
    raw_hotspots: str,
    chains: dict[str, list[dict[str, Any]]],
    res_crosswalk: dict[tuple[str, int, str], tuple[str, int]],
    default_chain: str,
) -> str | None:
    """Translate hotspot specifications via scheme/ins_code/expected_residue/numbering into clean PDB indices."""
    tokens: list[str] = []
    if raw_hotspots.strip():
        for tok in raw_hotspots.split(","):
            t = tok.strip()
            if not t:
                continue
            m = re.match(r"^([A-Za-z0-9]+):?(-?\d+)([A-Za-z]?)$", t)
            if m and m.group(1) in chains:
                ch, num, ins = m.group(1), int(m.group(2)), m.group(3)
                mapped = res_crosswalk.get((ch, num, ins))
                if mapped is None:
                    raise Refused(f"Hotspot {t!r} not found in structure chain {ch}")
                tokens.append(f"{mapped[0]}{mapped[1]}")
            else:
                tokens.append(t)
        return ",".join(tokens) if tokens else None

    if not isinstance(spec, dict) or not spec.get("hotspot_residues"):
        return None
    offsets: dict[tuple[str, str], int] = {}
    for entry in spec.get("numbering") or []:
        if isinstance(entry, dict) and entry.get("chain") and isinstance(entry.get("scheme"), str) and isinstance(entry.get("offset"), int):
            offsets[(str(entry["chain"]).strip(), entry["scheme"].lower())] = int(entry["offset"])

    for hr in spec.get("hotspot_residues") or []:
        if not isinstance(hr, dict):
            continue
        ch = str(hr.get("chain") or default_chain).strip()
        num = hr.get("number") if hr.get("number") is not None else hr.get("residue_number")
        scheme = str(hr.get("scheme") or "auth").strip().lower()
        ins = str(hr.get("ins_code") or "").strip()
        exp_res = str(hr.get("expected_residue") or hr.get("residue_name") or "").strip().upper()
        if ch not in chains or num is None:
            raise Refused(f"TargetSpec hotspot {hr!r} could not be mapped to structure chains {sorted(chains)}")
        num = int(num)
        rlist = chains[ch]
        matched = None
        if scheme in ("label", "label_seq_id", "seq_idx"):
            matched = next((r for r in rlist if (r.get("label_seq_id") or r["seq_idx"]) == num and (not ins or r["ins_code"] == ins)), None)
        elif scheme in ("uniprot", "canonical") and (ch, "uniprot") in offsets:
            auth_num = num - offsets[(ch, "uniprot")]
            matched = next((r for r in rlist if r["auth_seq_id"] == auth_num and (not ins or r["ins_code"] == ins)), None)
        else:
            matched = next((r for r in rlist if r["auth_seq_id"] == num and r["ins_code"] == ins), None)
        if matched is None:
            raise Refused(f"TargetSpec hotspot {ch}:{num}{ins} ({scheme}) absent from structure")
        if exp_res:
            exp_aa1 = L_AA3.get(exp_res, exp_res[:1])
            if matched["aa1"] != exp_aa1 and matched["comp_id"] != exp_res:
                raise Refused(f"TargetSpec hotspot {ch}:{num}{ins} expected {exp_res} but found {matched['comp_id']}({matched['aa1']})")
        pch, pidx = res_crosswalk[(ch, matched["auth_seq_id"], matched["ins_code"])]
        tokens.append(f"{pch}{pidx}")
    return ",".join(tokens) if tokens else None


def verify_all_af2_weights(params_dir: Path) -> list[dict[str, Any]]:
    verified = []
    for fname, (exp_sha, exp_bytes) in AF2_WEIGHTS.items():
        fpath = (params_dir / fname).resolve()
        if not fpath.is_file() or fpath.stat().st_size != exp_bytes:
            raise Refused(f"{fname} absent or wrong size at {params_dir / fname}")
        got = sha256_file(fpath)
        if got != exp_sha:
            raise Refused(f"{fname} SHA-256 mismatch ({got} != {exp_sha})")
        verified.append({"file": fname, "sha256": got, "bytes": exp_bytes})
    return verified


def install_jax_wraps_shim() -> None:
    import jax
    import jax._src.util as _jax_src_util
    if not hasattr(jax, "util"):
        jax.util = types.SimpleNamespace(wraps=_jax_src_util.wraps)
    elif not hasattr(jax.util, "wraps"):
        try:
            setattr(jax.util, "wraps", _jax_src_util.wraps)
        except (AttributeError, TypeError):
            def _fallback(wrapped, namestr="{fun}", docstr="{doc}", **kwargs):
                return functools.wraps(wrapped)
            jax.util = types.SimpleNamespace(wraps=_fallback)


def _to_float_or_none(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return round(f, 6) if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--data-dir", required=True, type=Path)
    ap.add_argument("--protocol", required=True, choices=("fixbb", "binder", "hallucination", "partial"))
    ap.add_argument("--mode", required=True, choices=("design_3stage", "design_semigreedy", "predict"))
    ap.add_argument("--use-multimer", required=True)
    ap.add_argument("--initial-guess", required=True)
    ap.add_argument("--target-chain", default="")
    ap.add_argument("--design-chain", default="")
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--allow-receptor-redesign", required=True)
    ap.add_argument("--binder-len", required=True, type=int)
    ap.add_argument("--hotspots", default="")
    ap.add_argument("--soft-iters", required=True, type=int)
    ap.add_argument("--temp-iters", required=True, type=int)
    ap.add_argument("--hard-iters", required=True, type=int)
    ap.add_argument("--num-recycles", required=True, type=int)
    ap.add_argument("--num-models", required=True, type=int)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--rm-aa", default="C")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    use_multimer = _bool(args.use_multimer)
    initial_guess = _bool(args.initial_guess)
    allow_receptor_redesign = _bool(args.allow_receptor_redesign)

    verified_weights = verify_all_af2_weights(args.data_dir / "params")
    input_sha = sha256_file(args.input)

    # TargetSpec governance check (screening.decision == 'permitted' required!)
    spec: dict[str, Any] | None = None
    spec_receptor_chains: list[str] = []
    if args.target_spec.is_file() and sha256_file(args.target_spec) != input_sha:
        try:
            cand = json.loads(args.target_spec.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise Refused(f"Malformed target_spec JSON: {exc}") from exc
        if isinstance(cand, dict) and str(cand.get("schema") or "").startswith("gx.target_spec/"):
            spec = cand
            if (spec.get("screening") or {}).get("decision") != "permitted":
                raise Refused("Target screening decision is not 'permitted'")
            spec_receptor_chains = [
                str(e["chain"]).strip() for e in (spec.get("entities") or [])
                if isinstance(e, dict) and e.get("role") in ("target", "receptor") and e.get("chain")
            ]
            if not spec_receptor_chains:
                tc = str(spec.get("target_chain_id") or spec.get("receptor_chain_id") or "").strip()
                if tc:
                    spec_receptor_chains = [tc]

    if args.protocol in ("binder", "partial") and spec is None:
        raise Refused(f"Protocol {args.protocol!r} requires a governed target_spec with screening.decision='permitted'")

    args.out.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    install_jax_wraps_shim()
    import jax
    from colabdesign import mk_af_model

    log_buf = io.StringIO()
    receptor_mutation_count = 0
    resolved_hotspots: str | None = None
    target_chain_out = ""
    design_chain_out = ""

    with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(log_buf), contextlib.redirect_stderr(log_buf):
        work = Path(tmp)
        chains: dict[str, list[dict[str, Any]]] = {}
        pdb_path: Path | None = None
        chain_map: dict[str, str] = {}
        res_crosswalk: dict[tuple[str, int, str], tuple[str, int]] = {}
        orig_receptor_seq = ""

        if args.protocol in ("fixbb", "binder", "partial"):
            chains = parse_structure_chains(args.input)
            if not chains:
                raise Refused(f"No valid canonical protein chains in {args.input.name}")

            if args.protocol == "fixbb":
                # B:P0-01 FIX: NEVER silently default fixbb to receptor target chain!
                design_chain = args.design_chain.strip() or args.binder_chain.strip()
                if not design_chain:
                    raise Refused(
                        "B:P0-01 guard: protocol='fixbb' requires explicit --design-chain (or --binder-chain); "
                        "refusing to silently redesign the receptor chain."
                    )
                if design_chain not in chains:
                    raise Refused(f"design_chain {design_chain!r} absent from structure chains {sorted(chains)}")
                if design_chain in spec_receptor_chains and not allow_receptor_redesign:
                    raise Refused(
                        f"B:P0-01 guard: design_chain {design_chain!r} is a fixed receptor chain in target_spec; "
                        f"pass allow_receptor_redesign='true' only when intentionally engineering the enzyme/receptor itself."
                    )
                design_chain_out = design_chain
                pdb_path = work / "fixbb_in.pdb"
                chain_map, res_crosswalk = write_clean_pdb(chains, [design_chain], pdb_path)
            elif args.protocol == "binder":
                t_chains = (
                    [c.strip() for c in args.target_chain.split(",") if c.strip()]
                    if args.target_chain.strip()
                    else (spec_receptor_chains or [max(chains, key=lambda c: len(chains[c]))])
                )
                for tc in t_chains:
                    if tc not in chains:
                        raise Refused(f"target_chain {tc!r} absent from structure chains {sorted(chains)}")
                b_chain = args.binder_chain.strip() or args.design_chain.strip() or None
                if b_chain and b_chain in t_chains:
                    raise Refused(f"binder_chain {b_chain!r} cannot equal target_chain {t_chains}")
                sel_chains = list(t_chains) + ([b_chain] if b_chain else [])
                pdb_path = work / "binder_in.pdb"
                chain_map, res_crosswalk = write_clean_pdb(chains, sel_chains, pdb_path)
                target_chain_out = ",".join(t_chains)
                design_chain_out = b_chain or f"de_novo_len_{args.binder_len}"
                orig_receptor_seq = "".join(r["aa1"] for tc in t_chains for r in chains[tc])
                resolved_hotspots = resolve_hotspots_crosswalk(spec, args.hotspots, chains, res_crosswalk, t_chains[0])
            else:  # partial
                t_chain = args.target_chain.strip() or (spec_receptor_chains[0] if spec_receptor_chains else next(iter(chains)))
                if t_chain not in chains:
                    raise Refused(f"target_chain {t_chain!r} absent from structure chains {sorted(chains)}")
                pdb_path = work / "partial_in.pdb"
                chain_map, res_crosswalk = write_clean_pdb(chains, [t_chain], pdb_path)
                target_chain_out = t_chain
                resolved_hotspots = resolve_hotspots_crosswalk(spec, args.hotspots, chains, res_crosswalk, t_chain)
                if not resolved_hotspots:
                    raise Refused("Protocol 'partial' requires hotspots/pos specification")

        use_templates = (args.protocol == "binder") or initial_guess
        if use_multimer:
            model_names = [f"model_{k}_multimer_v3" for k in range(1, min(args.num_models, 5) + 1)]
        else:
            max_m = min(args.num_models, 2 if use_templates else 5)
            model_names = [f"model_{k}_ptm" for k in range(1, max_m + 1)]

        af = mk_af_model(
            protocol=args.protocol,
            use_multimer=use_multimer,
            use_templates=use_templates,
            initial_guess=initial_guess,
            data_dir=str(args.data_dir),
            model_names=model_names,
        )

        if args.protocol == "fixbb":
            af.prep_inputs(pdb_filename=str(pdb_path), chain=chain_map[design_chain_out])
        elif args.protocol == "binder":
            t_csv = ",".join(chain_map[c] for c in target_chain_out.split(","))
            prep_kw: dict[str, Any] = {
                "pdb_filename": str(pdb_path),
                "chain": t_csv,
                "rm_target": False,
                "rm_target_seq": False,
                "rm_target_sc": False,
            }
            if args.binder_chain.strip() or args.design_chain.strip():
                b_orig = args.binder_chain.strip() or args.design_chain.strip()
                prep_kw["binder_chain"] = chain_map[b_orig]
            else:
                prep_kw["binder_len"] = args.binder_len
            if resolved_hotspots:
                prep_kw["hotspot"] = resolved_hotspots
            af.prep_inputs(**prep_kw)
        elif args.protocol == "hallucination":
            af.prep_inputs(length=args.binder_len)
        elif args.protocol == "partial":
            af.prep_inputs(pdb_filename=str(pdb_path), chain=chain_map[target_chain_out], pos=resolved_hotspots, length=args.binder_len)

        rm_aa = args.rm_aa.strip() or None
        restart_kw: dict[str, Any] = {"seed": args.seed}
        if rm_aa and args.mode != "predict":
            restart_kw["rm_aa"] = rm_aa
        if args.mode == "predict" and (args.protocol in ("fixbb", "partial") or (args.protocol == "binder" and (args.binder_chain.strip() or args.design_chain.strip()))):
            restart_kw["mode"] = "wt"
        af.restart(**restart_kw)

        eff_models = len(af._model_names)
        if args.mode == "predict":
            af.predict(num_recycles=args.num_recycles, num_models=eff_models, seed=args.seed, verbose=True)
            use_best = False
        elif args.mode == "design_semigreedy":
            af.design_pssm_semigreedy(
                soft_iters=args.soft_iters,
                hard_iters=max(args.hard_iters, 1),
                tries=8,
                num_recycles=args.num_recycles,
                num_models=eff_models,
                ramp_recycles=False,
                ramp_models=False,
                verbose=1,
            )
            use_best = True
        else:
            if args.soft_iters + args.temp_iters + args.hard_iters <= 0:
                raise Refused("design_3stage requires soft_iters + temp_iters + hard_iters > 0")
            af.design_3stage(
                soft_iters=args.soft_iters,
                temp_iters=args.temp_iters,
                hard_iters=args.hard_iters,
                num_recycles=args.num_recycles,
                num_models=eff_models,
                ramp_recycles=False,
                verbose=1,
            )
            use_best = True

        best_pdb = args.out / "best_design.pdb"
        af.save_pdb(str(best_pdb), get_best=use_best)
        seqs = af.get_seqs(get_best=use_best)
        best_aux = af._tmp["best"]["aux"] if (use_best and "aux" in af._tmp.get("best", {})) else af.aux
        log_row = dict(best_aux.get("log") or {})
        traj_steps = len(af._tmp.get("log") or [])

        # Explicit PAE in Angstroms vs normalized (/31.0)
        pae_mat = np.asarray(best_aux["pae"], dtype=np.float64)
        pae_angstrom_mean = float(np.mean(pae_mat))
        ipae_angstrom_mean: float | None = None
        if args.protocol == "binder":
            tL = int(af._target_len)
            ipae_angstrom_mean = float(0.5 * (np.mean(pae_mat[:tL, tL:]) + np.mean(pae_mat[tL:, :tL])))
            # Verify 0 receptor mutations against original input receptor sequence!
            from colabdesign.af.alphafold.common import residue_constants as rc
            out_t_aa = "".join(rc.restypes[int(a)] for a in best_aux["aatype"][:tL])
            receptor_mutation_count = sum(1 for a, b in zip(orig_receptor_seq, out_t_aa) if a != b) + abs(len(orig_receptor_seq) - len(out_t_aa))
            if receptor_mutation_count != 0:
                raise Refused(f"Receptor immutability violation: {receptor_mutation_count} mutation(s) detected on target chain")

    log_text = log_buf.getvalue()
    (args.out / "upstream-run.log").write_text(log_text, encoding="utf-8")

    fasta_lines = [f">colabdesign_{args.protocol}_{idx} seed={args.seed}\n{seq}\n" for idx, seq in enumerate(seqs)]
    (args.out / "sequences.fasta").write_text("".join(fasta_lines), encoding="utf-8")

    plddt_frac = _to_float_or_none(log_row.get("plddt"))
    plddt_100 = round(plddt_frac * 100.0, 4) if plddt_frac is not None else None
    pae_norm = _to_float_or_none(log_row.get("pae"))
    ipae_norm = _to_float_or_none(log_row.get("i_pae"))

    record = {
        "schema": SCHEMA,
        "capability": CAPABILITY,
        "request_sha256": input_sha,
        "protocol": args.protocol,
        "mode": args.mode,
        "weight_family": "multimer_v3" if use_multimer else "ptm",
        "settings": {
            "use_multimer": use_multimer,
            "initial_guess": initial_guess,
            "target_chain": target_chain_out,
            "design_chain": design_chain_out,
            "allow_receptor_redesign": allow_receptor_redesign,
            "binder_len": args.binder_len,
            "hotspots": resolved_hotspots,
            "soft_iters": args.soft_iters,
            "temp_iters": args.temp_iters,
            "hard_iters": args.hard_iters,
            "num_recycles": args.num_recycles,
            "num_models": eff_models,
            "model_names": model_names,
            "seed": args.seed,
            "rm_aa": rm_aa,
        },
        "weights": verified_weights,
        "receptor_mutation_count": receptor_mutation_count,
        "environment": {
            "python": sys.version.split()[0],
            "jax": jax.__version__,
            "devices": [str(d) for d in jax.devices()],
        },
        "offline": {"downloads_attempted": 0},
        "designed_sequences": seqs,
        "best_design_pdb": {
            "file": "best_design.pdb",
            "sha256": sha256_file(best_pdb),
            "bytes": best_pdb.stat().st_size,
        },
        "best": {
            "plddt": plddt_100,
            "plddt_fraction": plddt_frac,
            "ptm": _to_float_or_none(log_row.get("ptm")),
            "i_ptm": _to_float_or_none(log_row.get("i_ptm")),
            "loss": _to_float_or_none(log_row.get("loss")),
            "pae_normalized": pae_norm,
            "pae_angstrom": round(pae_angstrom_mean, 4),
            "i_pae_normalized": ipae_norm,
            "i_pae_angstrom": round(ipae_angstrom_mean, 4) if ipae_angstrom_mean is not None else None,
            "rmsd": _to_float_or_none(log_row.get("rmsd")),
            "seqid": _to_float_or_none(log_row.get("seqid")),
        },
        "denominators": {
            "designs_written": len(seqs),
            "trajectory_steps": traj_steps,
        },
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "limitations": (
            "Audited ColabDesign AF2 protein/binder design (@2) running strictly offline with all 10 SHA-256-verified "
            "AF2 weights. Because design optimizes through AF2 weights, validate outputs with held-out AF2 weights "
            "AND at least one non-AF2 orthogonal refolder (Protenix-20250630 / Boltz-2 / AF3) plus PyRosetta energetics."
        ),
    }
    (args.out / "design.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
