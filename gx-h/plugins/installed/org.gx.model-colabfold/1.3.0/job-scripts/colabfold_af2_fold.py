#!/usr/bin/env python3
"""Offline GPU AlphaFold 2.3.2 / ColabFold 1.6.2 primary structure & complex predictor (colabfold-af2-fold@4).

Fixes all audit findings from @1:
- Exact homomer & heteromer A3M header parsing (`#L1,L2\tN1,N2` AND homomer `#L\tN` where N > 1)
- Strict 2-input sequence and stoichiometry verification
- Full 10-weight AF2 SHA-256 + byte-size verification (model_1..5_ptm & model_1..5_multimer_v3)
- Exact unique prediction counting (relaxed + unrelaxed for same rank/model/seed do not double-count)
  and fail-closed check that unique predictions == num_models * num_seeds
- `best` matches ranked_0.pdb exactly (not column-wise max across different models)
- Model-1, insertion-code, primary-altloc CIF/PDB parser that detects & refuses D-AA / non-canonical
  residues instead of silently dropping them
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

os.environ.setdefault("XLA_PYTHON_CLIENT_PREALLOCATE", "false")
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")
os.environ.setdefault("MPLBACKEND", "Agg")
os.environ.setdefault("NUMPY_MADVISE_HUGEPAGE", "0")

SCHEMA = "gx.colabfold_af2_fold/2"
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

VALID_AA = frozenset("ACDEFGHIKLMNPQRSTVWYBXZOU")
L_AA3 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
}
TOLERATED_MOD_AA3 = {"MSE": "M", "SEC": "C", "PYL": "K"}
D_OR_NONCANON_AA3 = frozenset({
    "DAL", "DAR", "DSG", "DAS", "DCY", "DGN", "DGL", "DHI", "DIL", "DLE",
    "DLY", "MED", "DPN", "DPR", "DSN", "DTH", "DTR", "DTY", "DVA",
    "MLE", "MVA", "SAR", "BMT", "ABA", "AIB", "NLE", "NVA", "ORN", "DAB", "DAP",
    "HYP", "SEP", "TPO", "PTR", "CSO", "CSD", "CME", "MLY", "KCX", "PCA",
})
WATER_RES = frozenset({"HOH", "DOD", "WAT", "H2O"})
PRIMARY_ALTLOCS = frozenset({"", ".", "?", "A", "1"})
RANK_RE = re.compile(r"_(?P<state>relaxed|unrelaxed)_rank_(?P<rank>\d+)_(?P<model>.+?)(?:_seed_(?P<seed>\d+))?\.pdb$")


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


def parse_a3m_header_and_query(text: str) -> tuple[str | None, str | None, int, bool, list[int], list[int]]:
    """Parse ColabFold A3M including homomer `#L\\tN` and heteromer `#L1,L2\\tN1,N2` headers.

    Returns (header, ungapped_query_seq, record_count, is_multimer, lens, cardinalities).
    """
    clean = text.replace("\x00", "").replace("\r\n", "\n")
    lines = clean.splitlines()
    is_multi = False
    lens: list[int] = []
    cards: list[int] = []
    header = None
    seq_parts: list[str] = []
    count = 0
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if s.startswith("#") and header is None:
            body = s[1:].strip()
            parts = body.split("\t")
            if len(parts) == 2:
                try:
                    lens = [int(x.strip()) for x in parts[0].split(",") if x.strip()]
                    cards = [int(x.strip()) for x in parts[1].split(",") if x.strip()]
                    if len(lens) == len(cards) and (len(lens) > 1 or sum(cards) > 1):
                        is_multi = True
                except ValueError:
                    if "," in body:
                        is_multi = True
            elif "," in body:
                is_multi = True
            continue
        if s.startswith(">"):
            count += 1
            if header is None:
                header = s[1:].strip().split()[0] or "query"
            continue
        if count == 1:
            seq_parts.append("".join(ch for ch in s if ch.isupper()))
    q = "".join(seq_parts)
    if header is None or not q:
        return None, None, count, is_multi, lens, cards
    return header, q, count, is_multi, lens, cards


def _extract_structure_chains(text: str, is_cif: bool) -> dict[str, str]:
    """Extract canonical L-AA protein chains from model 1 / primary altloc using Bio.PDB."""
    import io
    from Bio.PDB import PDBParser
    from Bio.PDB.MMCIF2Dict import MMCIF2Dict

    chains: dict[str, dict[Any, str]] = {}
    order: dict[str, list[Any]] = {}
    noncanon_found: list[str] = []

    if is_cif:
        mm = MMCIF2Dict(io.StringIO(text))
        def _col(*keys: str) -> list[str] | None:
            for k in keys:
                if k in mm:
                    v = mm[k]
                    return v if isinstance(v, list) else [v]
            return None

        comps = _col("_atom_site.label_comp_id", "_atom_site.auth_comp_id") or []
        nrows = len(comps)
        grps = _col("_atom_site.group_PDB")
        asyms = _col("_atom_site.auth_asym_id", "_atom_site.label_asym_id")
        seqs = _col("_atom_site.auth_seq_id", "_atom_site.label_seq_id")
        inss = _col("_atom_site.pdbx_PDB_ins_code")
        alts = _col("_atom_site.label_alt_id")
        mods = _col("_atom_site.pdbx_PDB_model_num")
        atoms = _col("_atom_site.label_atom_id", "_atom_site.auth_atom_id")
        first_model = None
        for idx in range(nrows):
            if mods is not None:
                mval = mods[idx]
                if first_model is None:
                    first_model = mval
                if mval != first_model:
                    continue
            if alts is not None and alts[idx] not in PRIMARY_ALTLOCS:
                continue
            grp = grps[idx] if grps is not None else "ATOM"
            if grp not in ("ATOM", "HETATM"):
                continue
            comp = comps[idx].strip("'\"").upper()
            if comp in WATER_RES:
                continue
            cid = asyms[idx].strip("'\"") if asyms is not None else "A"
            seq_s = seqs[idx] if seqs is not None else ""
            ins_raw = inss[idx] if inss is not None else "."
            ins_s = "" if ins_raw in (".", "?") else ins_raw
            rkey = (seq_s, ins_s)
            atom = atoms[idx].strip("'\"") if atoms is not None else ""
            if comp in D_OR_NONCANON_AA3 and (grp == "ATOM" or atom in ("N", "CA", "C")):
                noncanon_found.append(f"{cid}:{seq_s}{ins_s}={comp}")
                continue
            aa = L_AA3.get(comp) or (TOLERATED_MOD_AA3.get(comp) if comp in TOLERATED_MOD_AA3 else None)
            if not aa:
                if grp == "ATOM":
                    noncanon_found.append(f"{cid}:{seq_s}{ins_s}={comp}")
                continue
            if grp == "HETATM" and comp not in TOLERATED_MOD_AA3:
                continue
            chains.setdefault(cid, {})
            order.setdefault(cid, [])
            if rkey not in chains[cid]:
                chains[cid][rkey] = aa
                order[cid].append(rkey)
    else:
        structure = PDBParser(QUIET=True, PERMISSIVE=True).get_structure("in", io.StringIO(text))
        models = list(structure.get_models())
        if models:
            for chain in models[0]:
                cid = chain.id.strip() or "A"
                for raw_res in chain:
                    confs = raw_res.disordered_get_list() if raw_res.is_disordered() == 2 else [raw_res]
                    for res in confs:
                        hetflag, seq_num, icode = res.id
                        grp = "ATOM" if hetflag == " " else "HETATM"
                        comp = res.get_resname().strip().upper()
                        if comp in WATER_RES or hetflag == "W":
                            continue
                        ins_s = icode.strip()
                        rkey = (str(seq_num), ins_s)
                        prim_atoms: list[str] = []
                        for atom in res:
                            alts = atom.disordered_get_list() if atom.is_disordered() else [atom]
                            for a in alts:
                                if a.get_altloc().strip() in PRIMARY_ALTLOCS:
                                    prim_atoms.append(a.get_name().strip())
                                    break
                        if not prim_atoms:
                            continue
                        if comp in D_OR_NONCANON_AA3 and (grp == "ATOM" or any(a in ("N", "CA", "C") for a in prim_atoms)):
                            noncanon_found.append(f"{cid}:{seq_num}{ins_s}={comp}")
                            continue
                        aa = L_AA3.get(comp) or (TOLERATED_MOD_AA3.get(comp) if comp in TOLERATED_MOD_AA3 else None)
                        if not aa:
                            if grp == "ATOM":
                                noncanon_found.append(f"{cid}:{seq_num}{ins_s}={comp}")
                            continue
                        if grp == "HETATM" and comp not in TOLERATED_MOD_AA3:
                            continue
                        chains.setdefault(cid, {})
                        order.setdefault(cid, [])
                        if rkey not in chains[cid]:
                            chains[cid][rkey] = aa
                            order[cid].append(rkey)

    if noncanon_found:
        uniq = sorted(set(noncanon_found))[:8]
        raise Refused(
            f"Structure contains D-amino acids or non-canonical polymer residues ({len(set(noncanon_found))}, "
            f"e.g. {uniq}) which AF2/ColabFold cannot natively represent; refusing silent residue deletion."
        )
    return {c: "".join(chains[c][k] for k in order[c]) for c in order if len(order[c]) >= 5}

def extract_query_seq(input_path: Path, chain_id: str) -> tuple[str, str, str]:
    raw = input_path.read_text(encoding="utf-8", errors="replace").replace("\x00", "")
    suffix = input_path.suffix.lower()
    stripped = raw.lstrip()

    if suffix == ".a3m":
        hdr, q, _cnt, _multi, _lens, _cards = parse_a3m_header_and_query(raw)
        if not hdr or not q:
            raise Refused(f"Malformed A3M input {input_path.name}")
        return re.sub(r"[^A-Za-z0-9_.-]+", "_", hdr).strip("_") or "query", q, "a3m"

    if suffix == ".json" or stripped.startswith(("{", "[")):
        doc = json.loads(raw)
        if isinstance(doc, list) and doc and isinstance(doc[0], dict):
            doc = doc[0]
        if isinstance(doc, dict) and isinstance(doc.get("sequences"), list) and doc["sequences"]:
            seqs: list[str] = []
            for entry in doc["sequences"]:
                if isinstance(entry, dict) and "proteinChain" in entry:
                    s = str(entry["proteinChain"].get("sequence") or "").strip().upper()
                    cnt = int(entry["proteinChain"].get("count") or 1)
                    if s:
                        seqs.extend([s] * cnt)
                elif isinstance(entry, dict) and "protein" in entry:
                    s = str(entry["protein"].get("sequence") or "").strip().upper()
                    ids = entry["protein"].get("id")
                    cnt = len(ids) if isinstance(ids, list) else 1
                    if s:
                        seqs.extend([s] * cnt)
            if not seqs:
                raise Refused("JSON request has no protein sequences")
            qname = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(doc.get("name") or input_path.stem)).strip("_") or "query"
            return qname, ":".join(seqs), "request_json"
        if isinstance(doc, dict):
            seq = (
                doc.get("target_sequence")
                or doc.get("receptor_sequence")
                or doc.get("sequence")
                or (doc.get("target") or {}).get("sequence")
                or ""
            )
            seq = "".join(str(seq).split()).upper()
            if len(seq) >= 5:
                qname = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(doc.get("target_id") or input_path.stem)).strip("_") or "query"
                return qname, seq, "target_spec_json"
        raise Refused("JSON input must be a Protenix/AF3 request JSON or TargetSpec JSON")

    if suffix in (".cif", ".mmcif") or "_atom_site." in raw:
        chains = _extract_structure_chains(raw, is_cif=True)
        src_kind = "mmcif"
    elif suffix == ".pdb" or re.search(r"^ATOM\s+\d+", raw, re.MULTILINE):
        chains = _extract_structure_chains(raw, is_cif=False)
        src_kind = "pdb"
    else:
        chains = None
        src_kind = ""

    if chains is not None:
        if not chains:
            raise Refused("Structure input contains no protein chains")
        if chain_id.strip():
            sel = [c.strip() for c in chain_id.split(",") if c.strip()]
            missing = [c for c in sel if c not in chains]
            if missing:
                raise Refused(f"chain_id {missing} absent from structure chains {sorted(chains)}")
            return input_path.stem or "query", ":".join(chains[c] for c in sel), src_kind
        return input_path.stem or "query", ":".join(chains.values()), src_kind

    if stripped.startswith(">") or stripped.startswith("#"):
        header = None
        parts: list[str] = []
        for ln in raw.splitlines():
            s = ln.strip()
            if not s or (s.startswith("#") and header is None):
                continue
            if s.startswith(">"):
                if header is not None:
                    break
                header = s[1:].strip().split()[0] or "query"
                continue
            if header is not None:
                parts.append("".join(ch for ch in s if ch.isupper() or ch == ":"))
        seq = "".join(parts)
        if not header or len(seq.replace(":", "")) < 5:
            raise Refused("FASTA input is empty or too short (<5 aa)")
        return re.sub(r"[^A-Za-z0-9_.-]+", "_", header).strip("_") or "query", seq, "fasta"

    compact = "".join(stripped.split()).upper()
    if len(compact.replace(":", "")) >= 5 and all((ch in VALID_AA or ch == ":") for ch in compact):
        return re.sub(r"[^A-Za-z0-9_.-]+", "_", input_path.stem).strip("_") or "query", compact, "plain_sequence"

    raise Refused("Unsupported input format for colabfold-af2-fold@4")


def verify_all_af2_weights(params_dir: Path) -> list[dict[str, Any]]:
    verified: list[dict[str, Any]] = []
    for fname, (exp_sha, exp_bytes) in AF2_WEIGHTS.items():
        fpath = (params_dir / fname).resolve()
        if not fpath.is_file() or fpath.stat().st_size != exp_bytes:
            raise Refused(f"{fname} absent or wrong size at {params_dir / fname}")
        got = sha256_file(fpath)
        if got != exp_sha:
            raise Refused(f"{fname} SHA-256 mismatch ({got} != {exp_sha})")
        verified.append({"file": fname, "sha256": got, "bytes": exp_bytes})
    return verified


def retain_unrelaxed(pred_dir, out_dir, query, chains):
    import io
    from Bio.PDB import PDBParser

    references = []
    prefix = query + "_unrelaxed_"
    for pdb in sorted(pred_dir.glob("*.pdb")):
        if not pdb.name.startswith(prefix):
            continue
        tag = pdb.stem[len(prefix):]
        scores = pred_dir / f"{query}_scores_{tag}.json"
        if not scores.is_file():
            continue
        try:
            raw = pdb.read_text()
            confidence = json.loads(scores.read_text())["plddt"]
            structure = PDBParser(QUIET=True, PERMISSIVE=False).get_structure("u", io.StringIO(raw))
            models = list(structure.get_models())
            if not models:
                continue
            by_chain: dict[str, list[str]] = {}
            residues: set[tuple[str, int, str]] = set()
            for chain in models[0]:
                for res in chain:
                    hetflag, seq_num, icode = res.id
                    if hetflag != " ":
                        continue
                    for atom in res:
                        if not all(math.isfinite(float(v)) for v in atom.get_coord()):
                            raise ValueError("non-finite coordinate")
                    if "CA" in res:
                        key = (chain.id, seq_num, icode)
                        if key in residues:
                            raise ValueError("duplicate C-alpha")
                        residues.add(key)
                        by_chain.setdefault(chain.id, []).append(L_AA3[res.get_resname().strip()])
            if list(chains) != ["".join(sequence) for sequence in by_chain.values()]:
                continue
            if not isinstance(confidence, list) or len(confidence) != len(residues) or not all(
                    type(value) in (float, int) and 0 <= value <= 100 for value in confidence):
                continue
        except (OSError, UnicodeError, ValueError, TypeError, KeyError, IndexError):
            continue
        folder = out_dir / "unrelaxed-references"
        folder.mkdir(exist_ok=True)
        shutil.copyfile(pdb, folder / pdb.name)
        shutil.copyfile(scores, folder / scores.name)
        references.append({"state": "unrelaxed", "path": f"{folder.name}/{pdb.name}",
                           "sha256": sha256_file(pdb), "confidence_path": f"{folder.name}/{scores.name}",
                           "confidence_sha256": sha256_file(scores), "plddt_mean": sum(confidence)/len(confidence)})
    if references:
        (out_dir / "unrelaxed-references.json").write_text(json.dumps(
            {"relaxation": "FAILED", "structures": references}, indent=2) + "\n")
        print(f"Amber failed. Retained {len(references)} sequence- and confidence-checked unrelaxed reference(s)"
              " in unrelaxed-references.json.", file=sys.stderr, flush=True)

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", required=True, type=Path)
    ap.add_argument("--msa-a3m", required=True, type=Path)
    ap.add_argument("--data-dir", required=True, type=Path)
    ap.add_argument("--model-type", required=True, choices=("auto", "alphafold2_ptm", "alphafold2_multimer_v3"))
    ap.add_argument("--num-models", required=True, type=int)
    ap.add_argument("--num-recycles", required=True, type=int)
    ap.add_argument("--num-seeds", required=True, type=int)
    ap.add_argument("--random-seed", required=True, type=int)
    ap.add_argument("--amber-relax", required=True)
    ap.add_argument("--use-gpu-relax", required=True)
    ap.add_argument("--chain-id", default="")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    amber_relax = _bool(args.amber_relax)
    use_gpu_relax = _bool(args.use_gpu_relax)
    if not (1 <= args.num_models <= 5):
        raise Refused(f"num_models must be in [1, 5], got {args.num_models}")
    if not (1 <= args.num_recycles <= 20):
        raise Refused(f"num_recycles must be in [1, 20], got {args.num_recycles}")
    if not (1 <= args.num_seeds <= 5):
        raise Refused(f"num_seeds must be in [1, 5], got {args.num_seeds}")

    params_dir = args.data_dir / "params"
    verified_weights = verify_all_af2_weights(params_dir)
    for marker in ("download_finished.txt", "download_complexes_multimer_v3_finished.txt"):
        if not (params_dir / marker).is_file():
            raise Refused(f"Offline completion marker missing: {params_dir / marker}")

    batch_cli = Path(sys.executable).parent / "colabfold_batch"
    if not batch_cli.is_file():
        raise Refused(f"colabfold_batch CLI missing at {batch_cli}")

    input_sha = sha256_file(args.input)
    separate_msa = args.msa_a3m.is_file() and sha256_file(args.msa_a3m) != input_sha

    args.out.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        pred_dir = work / "cf_out"
        pred_dir.mkdir()

        msa_mode = "single_sequence"
        msa_depth = 1
        msa_sha = None

        if separate_msa:
            qname, qseq, src_kind = extract_query_seq(args.input, args.chain_id)
            a3m_raw = args.msa_a3m.read_text(encoding="utf-8", errors="replace").replace("\x00", "").replace("\r\n", "\n")
            _hdr, a3m_q, cnt, is_multi_a3m, a3m_lens, a3m_cards = parse_a3m_header_and_query(a3m_raw)
            if not a3m_q:
                raise Refused(f"Supplied msa_a3m {args.msa_a3m.name} is malformed or empty")
            input_chains = qseq.split(":")
            # Support exact match OR homomer A3M (unique sequence once in A3M + #L\tN cardinality header)
            unique_in_concat = "".join(dict.fromkeys(input_chains))
            full_in_concat = "".join(input_chains)
            if a3m_q == full_in_concat:
                if is_multi_a3m and a3m_lens and a3m_cards:
                    total_a3m_chains = sum(a3m_cards)
                    if total_a3m_chains != len(input_chains):
                        raise Refused(
                            f"msa_a3m stoichiometry mismatch: header declares {total_a3m_chains} chains "
                            f"but input has {len(input_chains)} chains"
                        )
            elif a3m_q == unique_in_concat and is_multi_a3m and a3m_lens and a3m_cards:
                expanded = []
                pos = 0
                for L, C in zip(a3m_lens, a3m_cards):
                    seg = a3m_q[pos:pos + L]
                    expanded.extend([seg] * C)
                    pos += L
                if "".join(expanded) != full_in_concat:
                    raise Refused("msa_a3m homomer/multimer expanded sequence does not match input")
            else:
                raise Refused(
                    f"msa_a3m query mismatch: a3m len={len(a3m_q)} != input len={len(full_in_concat)}"
                )
            staged_in = work / f"{qname}.a3m"
            staged_in.write_text(a3m_raw, encoding="utf-8")
            msa_mode = "supplied_a3m"
            msa_depth = cnt
            msa_sha = sha256_file(args.msa_a3m)
            is_complex = (":" in qseq) or is_multi_a3m
        elif args.input.suffix.lower() == ".a3m":
            a3m_raw = args.input.read_text(encoding="utf-8", errors="replace").replace("\x00", "").replace("\r\n", "\n")
            hdr, a3m_q, cnt, is_multi_a3m, _lens, _cards = parse_a3m_header_and_query(a3m_raw)
            if not hdr or not a3m_q:
                raise Refused(f"Input A3M {args.input.name} is malformed or empty")
            qname = re.sub(r"[^A-Za-z0-9_.-]+", "_", hdr).strip("_") or "query"
            qseq = a3m_q
            src_kind = "a3m"
            staged_in = work / f"{qname}.a3m"
            staged_in.write_text(a3m_raw, encoding="utf-8")
            msa_mode = "supplied_a3m"
            msa_depth = cnt
            msa_sha = input_sha
            is_complex = is_multi_a3m
        else:
            qname, qseq, src_kind = extract_query_seq(args.input, args.chain_id)
            staged_in = work / f"{qname}.fasta"
            staged_in.write_text(f">{qname}\n{qseq}\n", encoding="utf-8")
            is_complex = ":" in qseq

        cmd = [
            str(batch_cli),
            "--data", str(args.data_dir),
            "--model-type", args.model_type,
            "--num-models", str(args.num_models),
            "--num-recycle", str(args.num_recycles),
            "--num-seeds", str(args.num_seeds),
            "--random-seed", str(args.random_seed),
            "--host-url", "http://127.0.0.1:9",
            "--disable-unified-memory",
            "--skip-output", "plots",
        ]
        if msa_mode == "single_sequence":
            cmd.extend(["--msa-mode", "single_sequence"])
        if amber_relax:
            cmd.extend(["--amber", "--num-relax", "1"])
            if use_gpu_relax:
                cmd.append("--use-gpu-relax")
        cmd.extend([str(staged_in), str(pred_dir)])

        env = dict(os.environ)
        env["PATH"] = f"{Path(sys.executable).parent}:{env.get('PATH', '')}"
        env["XLA_PYTHON_CLIENT_PREALLOCATE"] = "false"
        env["TF_CPP_MIN_LOG_LEVEL"] = "2"
        env["MPLBACKEND"] = "Agg"
        env["NUMPY_MADVISE_HUGEPAGE"] = "0"

        log_path = args.out / "upstream-run.log"
        with log_path.open("w", encoding="utf-8") as sink:
            proc = subprocess.run(cmd, stdout=sink, stderr=subprocess.STDOUT, env=env, check=False)

        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        downloads = [
            ln for ln in log_text.splitlines()
            if ("Downloading" in ln or "api.colabfold.com" in ln)
        ]
        relax_failed = amber_relax and re.search(r"\bMinimization failed after \d+ attempts?\b", log_text) is not None
        missing_relaxed = amber_relax and not any(pred_dir.glob("*_relaxed_rank_001_*.pdb"))
        if not downloads and (relax_failed or (missing_relaxed and proc.returncode == 0)):
            chains = qseq.split(":")
            if src_kind == "a3m" and is_multi_a3m:
                lengths, counts = parse_a3m_header_and_query(a3m_raw)[-2:]
                if sum(lengths) == len(qseq):
                    chains = []
                    offset = 0
                    for length, count in zip(lengths, counts):
                        chains.extend([qseq[offset:offset+length]] * count)
                        offset += length
            retain_unrelaxed(pred_dir, args.out, qname, chains)
        if proc.returncode != 0 or downloads or missing_relaxed or relax_failed:
            raise Refused(
                f"colabfold_batch failed (rc={proc.returncode}, downloads={len(downloads)}, "
                f"missing_relaxed={missing_relaxed}, relaxation_failed={relax_failed}); "
                f"log tail:\n{log_text[-1500:]}"
            )

        struct_dir = args.out / "structures"
        struct_dir.mkdir(parents=True, exist_ok=True)
        pdbs = sorted(pred_dir.glob("*.pdb"))
        if not pdbs:
            raise Refused(f"colabfold_batch produced no .pdb structures; log tail:\n{log_text[-1000:]}")

        predictions: list[dict[str, Any]] = []
        unique_slots: set[tuple[int, str, str]] = set()
        by_rank_state: dict[tuple[int, str], tuple[Path, dict[str, Any]]] = {}
        for pdb in pdbs:
            m = RANK_RE.search(pdb.name)
            if not m:
                continue
            state = m.group("state")
            rank = int(m.group("rank"))
            model_name = m.group("model")
            seed = m.group("seed") or str(args.random_seed)
            unique_slots.add((rank, model_name, seed))

            dest_pdb = struct_dir / pdb.name
            shutil.copy2(pdb, dest_pdb)

            score_candidates = list(pred_dir.glob(f"*_scores_rank_{rank:03d}_{model_name}_seed_{seed}.json"))
            if not score_candidates:
                score_candidates = list(pred_dir.glob(f"*_scores_rank_{rank:03d}_*.json"))
            plddt = None
            ptm = None
            iptm = None
            max_pae = None
            if score_candidates:
                sc_path = score_candidates[0]
                shutil.copy2(sc_path, struct_dir / sc_path.name)
                sc = json.loads(sc_path.read_text(encoding="utf-8"))
                plddts = sc.get("plddt")
                if isinstance(plddts, list) and plddts:
                    plddt = round(sum(float(x) for x in plddts) / len(plddts), 4)
                ptm = sc.get("ptm")
                iptm = sc.get("iptm")
                max_pae = sc.get("max_pae")

            row = {
                "entry": qname,
                "rank": rank,
                "state": state,
                "model": model_name,
                "seed": seed,
                "pdb": f"structures/{pdb.name}",
                "pdb_sha256": sha256_file(dest_pdb),
                "bytes": dest_pdb.stat().st_size,
                "plddt": plddt,
                "ptm": ptm,
                "iptm": iptm,
                "max_pae": max_pae,
            }
            predictions.append(row)
            by_rank_state[(rank, state)] = (pdb, row)

        expected_n = args.num_models * args.num_seeds
        if len(unique_slots) != expected_n:
            raise Refused(
                f"colabfold_batch wrote {len(unique_slots)} unique (rank,model,seed) predictions, "
                f"expected {expected_n} (num_models={args.num_models} * num_seeds={args.num_seeds})"
            )

        top_pair = by_rank_state.get((1, "relaxed")) or by_rank_state.get((1, "unrelaxed"))
        if top_pair is None:
            raise Refused("rank_001 PDB missing from ColabFold output")
        top_pdb, top_row = top_pair
        ranked_0 = args.out / "ranked_0.pdb"
        shutil.copy2(top_pdb, ranked_0)

    elapsed = round(time.monotonic() - started, 2)
    resolved_model_type = (
        ("alphafold2_multimer_v3" if is_complex else "alphafold2_ptm")
        if args.model_type == "auto" else args.model_type
    )

    env_info = subprocess.check_output(
        [
            sys.executable, "-I", "-c",
            "import sys, json, jax, colabfold; "
            "print(json.dumps({'python': sys.version.split()[0], 'jax': jax.__version__, "
            "'colabfold': getattr(colabfold, '__version__', 'installed')}))",
        ],
        text=True,
    )

    record = {
        "schema": SCHEMA,
        "query_name": qname,
        "request_sha256": input_sha,
        "source_kind": src_kind,
        "is_complex": is_complex,
        "model_type": resolved_model_type,
        "weights": verified_weights,
        "msa": msa_mode,
        "msa_depth": msa_depth,
        "msa_sha256": msa_sha,
        "settings": {
            "model_type": args.model_type,
            "num_models": args.num_models,
            "num_recycles": args.num_recycles,
            "num_seeds": args.num_seeds,
            "random_seed": args.random_seed,
            "amber_relax": amber_relax,
            "use_gpu_relax": use_gpu_relax,
        },
        "environment": json.loads(env_info),
        "offline": {"downloads_attempted": len(downloads)},
        "ranked_0_pdb": {"file": "ranked_0.pdb", "sha256": sha256_file(ranked_0), "bytes": ranked_0.stat().st_size},
        "predictions": predictions,
        # Exact match to ranked_0.pdb (never column-wise max across disparate models)
        "best": {
            "rank": top_row["rank"],
            "state": top_row["state"],
            "model": top_row["model"],
            "seed": top_row["seed"],
            "plddt": top_row["plddt"],
            "ptm": top_row["ptm"],
            "iptm": top_row["iptm"],
            "max_pae": top_row["max_pae"],
        },
        "denominators": {
            "entries_requested": 1,
            "entries_predicted": 1,
            "predictions_written": len(unique_slots),
            "pdb_files_written": len(predictions),
            "predictions_expected": expected_n,
        },
        "elapsed_seconds": elapsed,
        "limitations": (
            "Primary AlphaFold 2.3.2 / ColabFold 1.6.2 prediction run strictly offline on all 10 SHA-256-verified "
            "local AF2 weights. Models canonical L-amino-acid proteins and protein-protein complexes only "
            "(D-amino-acid / non-canonical polymer residues are refused rather than silently deleted). "
            "For cyclic macrocycles, use af2-macrocycle-cofold-eval@1 which injects native cyclic offsets. "
            "Computational predictions are not experimental evidence."
        ),
    }
    (args.out / "inference.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
