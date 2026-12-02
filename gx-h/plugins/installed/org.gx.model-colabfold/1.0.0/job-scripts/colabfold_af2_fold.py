#!/usr/bin/env python3
"""Offline GPU AlphaFold 2 / ColabFold structure and complex prediction.

Runs strictly offline inside `colabfold-af2` using SHA-256-verified AF2 weights
(`science-weights/af2`) with `--disable-unified-memory` and
`XLA_PYTHON_CLIENT_PREALLOCATE=false`. Never contacts api.colabfold.com or downloads weights.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SCHEMA = "gx.colabfold_af2_fold/1"
PTM1_SHA256 = "5e564f79af5bcd54ccef6e2a6bb0ff01015d01650ebc41d4575e35f0de9ecc84"
PTM1_BYTES = 373103340
MULTI1_SHA256 = "611da8fc7478928f68de12e8b226260ef1f4ce62bcc29b008572e52f4f212959"
MULTI1_BYTES = 373043148

VALID_AA = frozenset("ACDEFGHIKLMNPQRSTVWYBXZOU")
AA3_TO_1 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "MSE": "M", "SEC": "C", "PYL": "K", "HYP": "P", "SEP": "S",
    "TPO": "T", "PTR": "Y", "CSO": "C", "CSD": "C", "CME": "C",
    "MLY": "K", "KCX": "K", "PCA": "E",
}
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


def parse_a3m_first_query(text: str) -> tuple[str | None, str | None, int, bool]:
    """Return (header, ungapped_query_seq_without_colons, record_count, is_multimer_header)."""
    clean = text.replace("\x00", "").replace("\r\n", "\n")
    lines = clean.splitlines()
    is_multi = False
    header = None
    seq_parts: list[str] = []
    count = 0
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if s.startswith("#") and header is None:
            if "," in s:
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
        return None, None, count, is_multi
    return header, q, count, is_multi


def _extract_structure_chains(text: str, is_cif: bool) -> dict[str, str]:
    chains: dict[str, dict[Any, str]] = {}
    order: dict[str, list[Any]] = {}
    if is_cif:
        lines = text.splitlines()
        i, n = 0, len(lines)
        while i < n:
            if lines[i].strip() != "loop_":
                i += 1
                continue
            i += 1
            cols: list[str] = []
            while i < n and lines[i].strip().startswith("_"):
                cols.append(lines[i].strip().split()[0])
                i += 1
            if not any(c.startswith("_atom_site.") for c in cols):
                continue
            ig = cols.index("_atom_site.group_PDB") if "_atom_site.group_PDB" in cols else -1
            ic = cols.index("_atom_site.label_comp_id") if "_atom_site.label_comp_id" in cols else (
                cols.index("_atom_site.auth_comp_id") if "_atom_site.auth_comp_id" in cols else -1
            )
            ia = cols.index("_atom_site.auth_asym_id") if "_atom_site.auth_asym_id" in cols else (
                cols.index("_atom_site.label_asym_id") if "_atom_site.label_asym_id" in cols else -1
            )
            isq = cols.index("_atom_site.auth_seq_id") if "_atom_site.auth_seq_id" in cols else (
                cols.index("_atom_site.label_seq_id") if "_atom_site.label_seq_id" in cols else -1
            )
            while i < n:
                s = lines[i].strip()
                if not s or s.startswith("#"):
                    i += 1
                    continue
                if s.startswith(("loop_", "_", "data_", "save_")):
                    break
                toks = s.split()
                i += 1
                if len(toks) < len(cols):
                    continue
                if ig >= 0 and toks[ig] not in ("ATOM", "HETATM"):
                    continue
                comp = toks[ic].upper() if ic >= 0 else ""
                aa = AA3_TO_1.get(comp)
                if not aa or (ig >= 0 and toks[ig] == "HETATM" and comp not in ("MSE", "SEC", "PYL")):
                    continue
                cid = toks[ia] if ia >= 0 else "A"
                rkey = toks[isq] if isq >= 0 else ""
                chains.setdefault(cid, {})
                order.setdefault(cid, [])
                if rkey not in chains[cid]:
                    chains[cid][rkey] = aa
                    order[cid].append(rkey)
    else:
        for line in text.splitlines():
            if line.startswith("ENDMDL"):
                break
            rec = line[:6].strip()
            if rec not in ("ATOM", "HETATM") or len(line) < 27:
                continue
            comp = line[17:20].strip().upper()
            aa = AA3_TO_1.get(comp)
            if not aa or (rec == "HETATM" and comp not in ("MSE", "SEC", "PYL")):
                continue
            cid = line[21:22].strip() or "A"
            rkey = (line[22:26].strip(), line[26:27].strip())
            chains.setdefault(cid, {})
            order.setdefault(cid, [])
            if rkey not in chains[cid]:
                chains[cid][rkey] = aa
                order[cid].append(rkey)
    return {c: "".join(chains[c][k] for k in order[c]) for c in order if len(order[c]) >= 5}


def extract_query_seq(input_path: Path, chain_id: str) -> tuple[str, str, str]:
    raw = input_path.read_text(encoding="utf-8", errors="replace").replace("\x00", "")
    suffix = input_path.suffix.lower()
    stripped = raw.lstrip()

    if suffix == ".a3m":
        hdr, q, _cnt, _multi = parse_a3m_first_query(raw)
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

    raise Refused("Unsupported input format for colabfold-af2-fold")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", required=True, type=Path)
    ap.add_argument("--msa-a3m", required=True, type=Path)
    ap.add_argument("--data-dir", required=True, type=Path)
    ap.add_argument("--weights-ptm", required=True, type=Path)
    ap.add_argument("--weights-multimer", required=True, type=Path)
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

    for label, path, exp_bytes, exp_sha in (
        ("params_model_1_ptm.npz", args.weights_ptm, PTM1_BYTES, PTM1_SHA256),
        ("params_model_1_multimer_v3.npz", args.weights_multimer, MULTI1_BYTES, MULTI1_SHA256),
    ):
        if not path.is_file() or path.stat().st_size != exp_bytes:
            raise Refused(f"{label} absent or wrong size at {path}")
        got = sha256_file(path)
        if got != exp_sha:
            raise Refused(f"{label} SHA-256 mismatch ({got} != {exp_sha})")

    params_dir = args.data_dir / "params"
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
            _hdr, a3m_q, cnt, is_multi_a3m = parse_a3m_first_query(a3m_raw)
            if not a3m_q:
                raise Refused(f"Supplied msa_a3m {args.msa_a3m.name} is malformed or empty")
            if a3m_q != qseq.replace(":", ""):
                raise Refused(
                    f"msa_a3m query mismatch: a3m len={len(a3m_q)} != input len={len(qseq.replace(':', ''))}"
                )
            staged_in = work / f"{qname}.a3m"
            staged_in.write_text(a3m_raw, encoding="utf-8")
            msa_mode = "supplied_a3m"
            msa_depth = cnt
            msa_sha = sha256_file(args.msa_a3m)
            is_complex = (":" in qseq) or is_multi_a3m
        elif args.input.suffix.lower() == ".a3m":
            a3m_raw = args.input.read_text(encoding="utf-8", errors="replace").replace("\x00", "").replace("\r\n", "\n")
            hdr, a3m_q, cnt, is_multi_a3m = parse_a3m_first_query(a3m_raw)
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

        log_path = args.out / "upstream-run.log"
        with log_path.open("w", encoding="utf-8") as sink:
            proc = subprocess.run(cmd, stdout=sink, stderr=subprocess.STDOUT, env=env, check=False)

        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        downloads = [
            ln for ln in log_text.splitlines()
            if ("Downloading" in ln or "api.colabfold.com" in ln)
        ]
        if proc.returncode != 0 or downloads:
            raise Refused(
                f"colabfold_batch failed (rc={proc.returncode}, downloads={len(downloads)}); "
                f"log tail:\n{log_text[-1500:]}"
            )

        struct_dir = args.out / "structures"
        struct_dir.mkdir(parents=True, exist_ok=True)
        pdbs = sorted(pred_dir.glob("*.pdb"))
        if not pdbs:
            raise Refused(f"colabfold_batch produced no .pdb structures; log tail:\n{log_text[-1000:]}")

        predictions: list[dict[str, Any]] = []
        by_rank_state: dict[tuple[int, str], Path] = {}
        for pdb in pdbs:
            m = RANK_RE.search(pdb.name)
            if not m:
                continue
            state = m.group("state")
            rank = int(m.group("rank"))
            model_name = m.group("model")
            seed = m.group("seed") or str(args.random_seed)
            by_rank_state[(rank, state)] = pdb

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

            predictions.append({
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
            })

        if not predictions:
            raise Refused(f"No ranked PDB files matched expected ColabFold pattern among {[p.name for p in pdbs]}")

        top_pdb = by_rank_state.get((1, "relaxed")) or by_rank_state.get((1, "unrelaxed")) or pdbs[0]
        ranked_0 = args.out / "ranked_0.pdb"
        shutil.copy2(top_pdb, ranked_0)

    elapsed = round(time.monotonic() - started, 2)
    resolved_model_type = (
        ("alphafold2_multimer_v3" if is_complex else "alphafold2_ptm")
        if args.model_type == "auto" else args.model_type
    )
    plddts = [p["plddt"] for p in predictions if isinstance(p["plddt"], (int, float))]
    ptms = [p["ptm"] for p in predictions if isinstance(p["ptm"], (int, float))]
    iptms = [p["iptm"] for p in predictions if isinstance(p["iptm"], (int, float))]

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
        "weights": [
            {"file": "params_model_1_ptm.npz", "sha256": PTM1_SHA256, "bytes": PTM1_BYTES},
            {"file": "params_model_1_multimer_v3.npz", "sha256": MULTI1_SHA256, "bytes": MULTI1_BYTES},
        ],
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
        "best": {
            "plddt": max(plddts) if plddts else None,
            "ptm": max(ptms) if ptms else None,
            "iptm": max(iptms) if iptms else None,
        },
        "denominators": {
            "entries_requested": 1,
            "entries_predicted": 1,
            "predictions_written": len(predictions),
            "predictions_expected": args.num_models * args.num_seeds,
        },
        "elapsed_seconds": elapsed,
        "limitations": (
            "Independent AlphaFold 2 / ColabFold prediction run strictly offline on local SSD AF2 weights. "
            "When no A3M is supplied, folds in single_sequence mode which lowers accuracy on natural proteins "
            "without evolutionary homologues; run colabfold-mmseqs-search@1 first for full MSA accuracy. "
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
