"""Zero-boilerplate offline 1.8 TB MMseqs2 MSA & evolutionary profiling (Neff, entropy, PSSM) primitive.

Accepts raw FASTA or PDB/mmCIF structure, searches local `colabfold-mmseqsdb` using the station's
fast Lustre/SSD-optimized `fast_uniref30` 3-iteration profile search (`MMSEQS_IGNORE_INDEX=1 --prefilter-mode 1`,
~3.5 GB RAM, ~1 min vs 457 GB cold-index stall!) or optional `full_colabfold` mode with environmental DB.
Outputs `.a3m` files directly consumable by `bio-fold@1`, plus per-position conservation and PSSM log-odds.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any

_LIB_DIR = str(Path(__file__).resolve().parents[2] / "lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from gx_batch import write_files_tar
import gx_item_cache
from gx_item_cache import code_fingerprint, compute_item_key, lookup_items, merge_origins, store_items

GX_METHOD_SPEC = {
    "id": "bio-msa@1",
    "tier": "general",
    "description": "Local 1.8 TB MMseqs2 MSA (.a3m) + evolutionary Neff, entropy, conservation & PSSM from FASTA/PDB.",
    "env_id": "colabfold-af2",
    "inputs": [
        {"role": "fasta", "required": False},
        {"role": "structure", "required": False},
    ],
    "outputs": [
        {"name": "evolution.json", "object_type": "bio.msa_evolution/1"},
        {"name": "msa_bundle.tar", "object_type": "bio.msa_bundle/1"},
        {"name": "summary.json", "object_type": "bio.msa_summary/1"},
    ],
    "parameter_defaults": {"mode": "fast_uniref30", "use_env": 0, "use_templates": 0, "threads": 0},
    "resources": {"cpu_threads": "auto", "cpu_min": 4, "cpu_max": 64, "memory_mib": 32768, "wall_seconds": 1200},
    "method_card": {
        "family": "evolution_msa",
        "mechanism": "offline_mmseqs2_msa_and_pssm",
        "applicable_domain": {
            "inputs": [
                "fasta", "pdb", "mmcif", "msa", "phylogeny", "homologs", "conservation",
                "protein", "ppi", "ddg", "epistasis", "mutant", "pssm",
            ],
        },
        "contract": {
            "modes": "fast_uniref30 (~1 min offline 1.8 TB UniRef30, low RAM) or full_colabfold (with environmental DB)",
            "outputs": "per-chain .a3m files + evolution.json with chain-stratified Neff, site_entropy, and wt_log_odds (separates conserved groove/core anchors from hypervariable loops)",
        },
    },
    "input_slots": {
        "fasta": {"object_type": "bio.sequence_fasta/1"},
        "structure": {"object_type": "bio.structure/1"},
    },
    "reusable": True,
}

_AA = "ACDEFGHIKLMNPQRSTVWY"
_AA_IDX = {a: i for i, a in enumerate(_AA)}
_AA3 = {
    "ALA": "A", "CYS": "C", "ASP": "D", "GLU": "E", "PHE": "F", "GLY": "G", "HIS": "H", "ILE": "I",
    "LYS": "K", "LEU": "L", "MET": "M", "ASN": "N", "PRO": "P", "GLN": "Q", "ARG": "R", "SER": "S",
    "THR": "T", "VAL": "V", "TRP": "W", "TYR": "Y", "MSE": "M",
}


def _science_root() -> Path:
    if os.environ.get("GX_SCIENCE_ROOT"):
        return Path(os.environ["GX_SCIENCE_ROOT"]).resolve()
    hroot = Path(os.environ["GX_HARNESS_ROOT"]).resolve() if os.environ.get("GX_HARNESS_ROOT") else Path(__file__).resolve().parents[3]
    for c in (hroot.parent / "science-root", hroot.parent.parent.parent / "gx" / "science-root"):
        if c.is_dir():
            return c.resolve()
    return hroot.parent / "science-root"


def _extract_queries(fasta: Path | None, structure: Path | None) -> list[tuple[str, str]]:
    if fasta and fasta.is_file():
        raw_recs: list[tuple[str, str]] = []
        cid: str | None = None
        buf: list[str] = []
        for ln in fasta.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if not s:
                continue
            if s.startswith(">"):
                if cid is not None and buf:
                    raw_recs.append((cid, "".join(buf)))
                parts_h = s[1:].split()
                raw_h = parts_h[0] if parts_h else ""
                cid = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw_h) or f"chain_{len(raw_recs)+1}"
                buf = []
            else:
                if cid is None:
                    cid = "chain_1"
                buf.append(s)
        if cid is not None and buf:
            raw_recs.append((cid, "".join(buf)))
        has_colon = any(":" in sq for _, sq in raw_recs)
        if has_colon and len(raw_recs) > 1:
            raise ValueError("Multi-record FASTA cannot contain ':' chain separators; use separate '>' headers or one ':'-separated complex record.")
        out: list[tuple[str, str]] = []
        if has_colon and len(raw_recs) == 1:
            for idx, part in enumerate(raw_recs[0][1].split(":")):
                sq = re.sub(r"[^A-Za-z]", "", part).upper()
                if not sq:
                    raise ValueError(f"Empty chain segment at index {idx} in ':'-separated FASTA")
                out.append((chr(65 + idx) if idx < 26 else f"chain_{idx+1}", sq))
        else:
            seen_ids: set[str] = set()
            for r_cid, r_sq in raw_recs:
                sq = re.sub(r"[^A-Za-z]", "", r_sq).upper()
                if not sq:
                    continue
                uniq_cid = r_cid
                k_dup = 2
                while uniq_cid in seen_ids:
                    uniq_cid = f"{r_cid}_{k_dup}"
                    k_dup += 1
                seen_ids.add(uniq_cid)
                out.append((uniq_cid, sq))
        return out
    if structure and structure.is_file():
        by_ch: dict[str, list[str]] = {}
        if structure.suffix.lower() in (".cif", ".mmcif"):
            from Bio.PDB import MMCIFParser
            st = MMCIFParser(QUIET=True).get_structure("q", str(structure))
            for ch in next(st.get_models()):
                aas = [_AA3.get(res.get_resname().strip().upper(), "X") for res in ch if res.id[0] == " "]
                if aas:
                    by_ch[ch.id] = aas
        else:
            seen: set[tuple[str, str]] = set()
            for ln in structure.read_text(encoding="utf-8", errors="replace").splitlines():
                if not ln.startswith("ATOM  "):
                    continue
                ch = ln[21:22].strip() or "A"
                rk = f"{ln[22:26].strip()}{ln[26:27].strip()}"
                if (ch, rk) in seen:
                    continue
                seen.add((ch, rk))
                by_ch.setdefault(ch, []).append(_AA3.get(ln[17:20].strip().upper(), "X"))
        seen_seq: set[str] = set()
        out = []
        for ch, aas in by_ch.items():
            sq = "".join(aas)
            if sq and sq not in seen_seq:
                seen_seq.add(sq)
                out.append((ch, sq))
        return out
    raise ValueError("Provide --fasta or --structure")


def _run_checked(cmd: list[str], env: dict[str, str]) -> None:
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed (rc={proc.returncode}): {' '.join(cmd[:4])}\n{proc.stderr[-1500:]}\n{proc.stdout[-800:]}")


def _run_fast_uniref30(
    queries: list[tuple[str, str]],
    *,
    mmseqs_bin: Path,
    db_dir: Path,
    threads: int,
    work_dir: Path,
) -> dict[str, Path]:
    """Fast 3-iteration ungapped profile search on 5.4 GB UniRef30 reps (avoids 457 GB cold-index read!)."""
    q_fa = work_dir / "queries.fasta"
    q_fa.write_text("".join(f">{101 + i}\n{seq}\n" for i, (_, seq) in enumerate(queries)), encoding="utf-8")
    mm_env = {**os.environ, "MMSEQS_IGNORE_INDEX": "1", "MMSEQS_CALL_DEPTH": "1"}
    qdb = work_dir / "qdb"
    res = work_dir / "res"
    tmp_s = work_dir / "tmp_s"
    _run_checked([str(mmseqs_bin), "createdb", str(q_fa), str(qdb), "--shuffle", "0", "--dbtype", "1"], mm_env)
    _run_checked([
        str(mmseqs_bin), "search", str(qdb), str(db_dir / "uniref30_2302_db"),
        str(res), str(tmp_s),
        "--threads", str(threads),
        "--num-iterations", "3",
        "--prefilter-mode", "1",
        "--db-load-mode", "0",
        "-a", "-e", "0.1", "--max-seqs", "10000",
    ], mm_env)

    # Hit-scoped tiny header DB (avoids scanning 41 GB _seq_h!)
    sdb = work_dir / "staged_uniref"
    sdb.mkdir()
    for suf in ("", ".index", ".dbtype"):
        (sdb / f"uniref30_2302_db{suf}").symlink_to((db_dir / f"uniref30_2302_db{suf}").resolve())
    shutil.copy2(db_dir / "uniref30_2302_db_h.dbtype", sdb / "uniref30_2302_db_h.dbtype")
    hit_ids: set[int] = set()
    for raw_ln in res.read_bytes().replace(b"\x00", b"").decode("ascii", errors="ignore").splitlines():
        parts = raw_ln.split("\t")
        if parts and parts[0].isdigit():
            hit_ids.add(int(parts[0]))
    off = 0
    with (sdb / "uniref30_2302_db_h").open("wb") as df, (sdb / "uniref30_2302_db_h.index").open("w", encoding="ascii") as idxf:
        for tid in sorted(hit_ids):
            rec = f"uniref30_{tid}\n\x00".encode("ascii")
            df.write(rec)
            idxf.write(f"{tid}\t{off}\t{len(rec)}\n")
            off += len(rec)

    msa_db = work_dir / "uniref.a3m"
    _run_checked([
        str(mmseqs_bin), "result2msa",
        str(qdb), str(sdb / "uniref30_2302_db"), str(res), str(msa_db),
        "--msa-format-mode", "6",
        "--db-load-mode", "0",
        "--threads", str(threads),
        "--filter-msa", "1",
        "--filter-min-enable", "1000",
        "--diff", "3000",
        "--qid", "0.0,0.2,0.4,0.6,0.8,1.0",
        "--qsc", "0",
        "--max-seq-id", "0.95",
    ], mm_env)

    unpacked = work_dir / "unpacked"
    unpacked.mkdir()
    _run_checked([
        str(mmseqs_bin), "unpackdb", str(msa_db), str(unpacked),
        "--unpack-name-mode", "0", "--unpack-suffix", ".a3m",
    ], mm_env)

    out_map: dict[str, Path] = {}
    for idx, (cid, seq) in enumerate(queries):
        p = unpacked / f"{idx}.a3m"
        txt = p.read_text(encoding="utf-8", errors="replace").replace("\x00", "").replace("\r\n", "\n") if p.is_file() else f">{cid}\n{seq}\n"
        lines = [ln for ln in txt.splitlines() if ln.strip() and not ln.startswith("#")]
        if not lines or not lines[0].startswith(">"):
            lines = [f">{cid}", seq]
        else:
            lines[0] = f">{cid}"
        clean_p = work_dir / f"clean_{cid}.a3m"
        clean_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        out_map[cid] = clean_p
    return out_map


def _analyze_a3m(a3m_path: Path, query_seq: str) -> dict[str, Any]:
    seqs: list[str] = []
    cur: list[str] = []
    for raw in a3m_path.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = raw.strip()
        if not ln or ln.startswith("#"):
            continue
        if ln.startswith(">"):
            if cur:
                seqs.append("".join(cur))
            cur = []
        else:
            cur.append(re.sub(r"[a-z]", "", ln))
    if cur:
        seqs.append("".join(cur))
    L = len(query_seq)
    aligned = [s[:L].ljust(L, "-") for s in seqs if len(s) >= L // 2]
    n_seqs = len(aligned)
    if n_seqs == 0:
        return {"n_seqs": 0, "neff": 0.0, "mean_entropy": 0.0, "site_entropy": [], "wt_log_odds": []}

    import numpy as np
    step = max(1, n_seqs // 512)
    sample = aligned[::step][:512]
    mat = np.frombuffer("".join(sample).encode("ascii", errors="replace"), dtype=np.uint8).reshape(len(sample), L)
    eq = (mat[:, None, :] == mat[None, :, :]).mean(axis=2)
    weights = 1.0 / np.maximum(1.0, (eq >= 0.8).sum(axis=1))
    neff = float(weights.sum()) * (n_seqs / len(sample))

    counts = np.ones((L, 20), dtype=np.float64) * 0.5
    for s in aligned[:4096]:
        for pos, ch in enumerate(s):
            idx = _AA_IDX.get(ch)
            if idx is not None:
                counts[pos, idx] += 1.0
    probs = counts / counts.sum(axis=1, keepdims=True)
    entropy = -(probs * np.log2(probs)).sum(axis=1)
    log_odds = np.log2(probs / 0.05)
    return {
        "n_seqs": n_seqs,
        "neff": round(neff, 2),
        "length": L,
        "mean_entropy": round(float(entropy.mean()), 4),
        "site_entropy": [round(float(x), 4) for x in entropy],
        "wt_log_odds": [round(float(log_odds[i, _AA_IDX[c]]) if c in _AA_IDX else 0.0, 4) for i, c in enumerate(query_seq)],
    }


def _effective_threads(req: int) -> int:
    try:
        aff_n = len(os.sched_getaffinity(0))
    except Exception:
        aff_n = int(os.cpu_count() or 16)
    quota_n: int | None = None
    cg2 = Path("/sys/fs/cgroup/cpu.max")
    if cg2.is_file():
        try:
            parts = cg2.read_text(encoding="utf-8").strip().split()
            if len(parts) >= 2 and parts[0] != "max" and int(parts[0]) > 0 and int(parts[1]) > 0:
                quota_n = max(1, int(parts[0]) // int(parts[1]))
        except Exception:
            pass
    if quota_n is None:
        for base in ("/sys/fs/cgroup/cpu", "/sys/fs/cgroup/cpu,cpuacct"):
            qf, pf = Path(base) / "cpu.cfs_quota_us", Path(base) / "cpu.cfs_period_us"
            if qf.is_file() and pf.is_file():
                try:
                    qv, pv = int(qf.read_text(encoding="utf-8").strip()), int(pf.read_text(encoding="utf-8").strip())
                    if qv > 0 and pv > 0:
                        quota_n = max(1, qv // pv)
                        break
                except Exception:
                    pass
    avail = max(1, min(aff_n, quota_n) if quota_n is not None else aff_n)
    if req and int(req) > 0:
        return max(1, min(int(req), avail))
    return avail


def _db_fingerprint(db_dir: Path, mode: str, use_env: int) -> str:
    parts: list[str] = [mode, str(use_env)]
    for name in ("uniref30_2302_db.index", "colabfold_envdb_202108_db.index"):
        p = db_dir / name
        if p.is_file():
            st = p.stat()
            parts.append(f"{name}:{st.st_size}:{int(st.st_mtime)}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--fasta", type=Path, default=None)
    ap.add_argument("--structure", type=Path, default=None)
    ap.add_argument("--mode", default="fast_uniref30", choices=("fast_uniref30", "full_colabfold"))
    ap.add_argument("--use-env", type=int, default=0)
    ap.add_argument("--use-templates", type=int, default=0)
    ap.add_argument("--threads", type=int, default=0)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    sroot = _science_root()
    db_dir = sroot / "data/colabfold-mmseqsdb"
    mmseqs_bin = sroot / "code/mmseqs/bin/mmseqs"
    if not mmseqs_bin.is_file():
        mmseqs_bin = sroot / "conda/envs/colabfold-af2/bin/mmseqs"

    eff_threads = _effective_threads(int(args.threads))
    queries = _extract_queries(args.fasta, args.structure)
    code_sha = code_fingerprint([Path(__file__), Path(gx_item_cache.__file__)])
    db_fp = _db_fingerprint(db_dir, args.mode, int(args.use_env))

    t0 = time.monotonic()
    q_keys: dict[str, str] = {}
    for cid, seq in queries:
        q_keys[cid] = compute_item_key(
            "bio-msa@1",
            {
                "code_sha": code_sha,
                "mode": args.mode,
                "use_env": int(args.use_env),
                "use_templates": int(args.use_templates),
                "db_fp": db_fp,
                "seq_sha256": hashlib.sha256(seq.encode("ascii")).hexdigest(),
            },
        )
    ic_hits, ic_origins = lookup_items("bio-msa@1", list(dict.fromkeys(q_keys.values())))
    chains_out: dict[str, Any] = {}
    missed_by_key: dict[str, list[tuple[str, str]]] = {}
    for cid, seq in queries:
        ck = q_keys[cid]
        ent = ic_hits.get(ck)
        if isinstance(ent, dict) and isinstance(ent.get("a3m_gz_b64"), str) and isinstance(ent.get("stats"), dict):
            dst = args.out / f"{cid}.a3m"
            a3m_txt = gzip.decompress(base64.b64decode(ent["a3m_gz_b64"].encode("ascii"))).decode("utf-8", errors="replace")
            lines = a3m_txt.splitlines()
            if lines and lines[0].startswith(">"):
                lines[0] = f">{cid}"
                a3m_txt = "\n".join(lines) + "\n"
            dst.write_text(a3m_txt, encoding="utf-8")
            stats = dict(ent["stats"])
            stats["a3m_file"] = dst.name
            chains_out[cid] = stats
        else:
            missed_by_key.setdefault(ck, []).append((cid, seq))

    pending_store: dict[str, dict[str, Any]] = {}
    if missed_by_key:
        uniq_missed = [(group[0][0], group[0][1], ck) for ck, group in missed_by_key.items()]
        run_queries = [(cid, seq) for cid, seq, _ in uniq_missed]
        work_dir = args.out / "_work"
        work_dir.mkdir(exist_ok=True)
        try:
            if args.mode == "fast_uniref30" and not args.use_env:
                raw_a3ms = _run_fast_uniref30(run_queries, mmseqs_bin=mmseqs_bin, db_dir=db_dir, threads=eff_threads, work_dir=work_dir)
            else:
                cf_search = sroot / "conda/envs/colabfold-af2/bin/colabfold_search"
                q_fa = work_dir / "queries.fasta"
                q_fa.write_text("".join(f">{cid}\n{seq}\n" for cid, seq in run_queries), encoding="utf-8")
                _run_checked([
                    str(cf_search), "--threads", str(eff_threads),
                    "--use-env", str(int(args.use_env)), "--use-templates", str(int(args.use_templates)),
                    "--mmseqs", str(mmseqs_bin), str(q_fa), str(db_dir), str(work_dir / "res"),
                ], dict(os.environ))
                res_dir = work_dir / "res"
                a3ms = sorted(res_dir.glob("*.a3m"))
                raw_a3ms = {}
                for idx, (cid, _) in enumerate(run_queries):
                    cand = res_dir / f"{idx}.a3m"
                    if not cand.is_file() and idx < len(a3ms):
                        cand = a3ms[idx]
                    if cand.is_file():
                        raw_a3ms[cid] = cand
            for rep_cid, seq, ck in uniq_missed:
                src = raw_a3ms.get(rep_cid)
                if not src or not src.is_file():
                    raise RuntimeError(f"MSA search produced no .a3m output for chain {rep_cid!r}")
                raw_a3m_txt = src.read_text(encoding="utf-8", errors="replace")
                rep_stats = _analyze_a3m(src, seq)
                pending_store[ck] = {
                    "a3m_gz_b64": base64.b64encode(gzip.compress(raw_a3m_txt.encode("utf-8"), mtime=0)).decode("ascii"),
                    "stats": {k: v for k, v in rep_stats.items() if k != "a3m_file"},
                }
                for cid, _sq in missed_by_key[ck]:
                    dst = args.out / f"{cid}.a3m"
                    lines = raw_a3m_txt.splitlines()
                    if lines and lines[0].startswith(">"):
                        lines[0] = f">{cid}"
                        dst.write_text("\n".join(lines) + "\n", encoding="utf-8")
                    else:
                        dst.write_text(raw_a3m_txt, encoding="utf-8")
                    st_c = dict(rep_stats)
                    st_c["a3m_file"] = dst.name
                    chains_out[cid] = st_c
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
    if pending_store and len(chains_out) == len(queries):
        store_items("bio-msa@1", pending_store)
    elapsed = time.monotonic() - t0
    item_cache_origins = merge_origins([ic_origins]) if ic_origins else []
    item_cache_hits = sum(len(o.get("item_keys") or ()) for o in item_cache_origins)

    evo_doc = {"schema": "bio.msa_evolution/1", "method": "bio-msa@1", "mode": args.mode, "elapsed_s": round(elapsed, 2), "chains": chains_out}
    (args.out / "evolution.json").write_text(json.dumps(evo_doc, indent=2) + "\n", encoding="utf-8")
    neffs = [v["neff"] for v in chains_out.values()]
    ents = [v["mean_entropy"] for v in chains_out.values()]
    a3m_map = {k: v["a3m_file"] for k, v in chains_out.items()}
    msa_bundle_name: str | None = None
    if a3m_map:
        write_files_tar(
            args.out / "msa_bundle.tar",
            {fname: args.out / fname for fname in a3m_map.values() if (args.out / fname).is_file()},
        )
        msa_bundle_name = "msa_bundle.tar"
    summary = {
        "schema": "bio.msa_summary/1",
        "method": "bio-msa@1",
        "threads_used": eff_threads,
        "item_cache_hits": item_cache_hits,
        **({"item_cache_origins": item_cache_origins} if item_cache_origins else {}),
        **({"msa_bundle_tar": msa_bundle_name} if msa_bundle_name else {}),
        "gx_metrics": {
            "n_chains": len(chains_out),
            "min_neff": round(min(neffs), 2) if neffs else 0.0,
            "max_seqs": max((v["n_seqs"] for v in chains_out.values()), default=0),
            "mean_entropy": round(sum(ents) / len(ents), 4) if ents else 0.0,
            "item_cache_hits": item_cache_hits,
            "elapsed_s": round(elapsed, 2),
        },
        "a3m_files": a3m_map,
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
