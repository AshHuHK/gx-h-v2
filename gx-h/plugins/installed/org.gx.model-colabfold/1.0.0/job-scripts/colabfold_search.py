#!/usr/bin/env python3
"""Offline local MMseqs2 MSA and PDB100 template search for ColabFold/AF2 and Protenix.

Uses the station's local SSD MMseqs2 binary (`science-code/mmseqs`) and offline
databases (`science-data/colabfold-mmseqsdb`: uniref30_2302_db, pdb100_230517,
colabfold_envdb_202108_db). Never contacts any remote MSA server.

Search modes:
- `fast_uniref30` (default): Lustre/HDD-optimized native MMseqs2 3-iteration profile search
  on the 5.4 GB UniRef30 cluster-representative DB (`MMSEQS_IGNORE_INDEX=1 --prefilter-mode 1`,
  ~3.5 GB RAM) followed by official `mmseqs result2msa --msa-format-mode 6 --filter-msa 1 --diff 3000`
  using an on-the-fly hit-scoped header DB (avoiding the 41 GB `_seq_h` / 8.4 GB index read on HDD)
  and optional `pdb100_230517` template search (~3 s). Completes in ~1 min warm (~6 min cold)
  while returning thousands of diverse UniRef30 cluster homologues.
- `full_colabfold`: delegates to upstream `python -m colabfold.mmseqs.search` with full cluster
  expansion (`expandaln`) and optional `colabfold_envdb_202108_db` (`use_env=true`).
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

SCHEMA = "gx.colabfold_search/1"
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


class Refused(Exception):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _bool(val: str) -> bool:
    low = str(val).strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise Refused(f"Expected boolean string 'true' or 'false', got {val!r}")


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


def normalize_input(
    input_path: Path,
    target_spec_path: Path | None,
    chain_id: str,
) -> tuple[str, str, dict[str, Any]]:
    """Return (query_name, colabfold_sequence_str, normalization_meta)."""
    raw = input_path.read_text(encoding="utf-8", errors="replace").replace("\x00", "")
    suffix = input_path.suffix.lower()
    chain_sel = chain_id.strip()

    if not chain_sel and target_spec_path is not None and target_spec_path.is_file():
        if sha256_file(target_spec_path) != sha256_file(input_path):
            try:
                ts = json.loads(target_spec_path.read_text(encoding="utf-8"))
                if isinstance(ts, dict):
                    chain_sel = str(
                        ts.get("target_chain_id")
                        or ts.get("receptor_chain_id")
                        or (ts.get("target") or {}).get("chain_id")
                        or ""
                    ).strip()
                    if not chain_sel:
                        for ent in ts.get("entities") or []:
                            if isinstance(ent, dict) and ent.get("role") in ("target", "receptor") and ent.get("chain"):
                                chain_sel = str(ent["chain"]).strip()
                                break
            except ValueError:
                pass

    stripped = raw.lstrip()
    if suffix == ".json" or stripped.startswith(("{", "[")):
        try:
            doc = json.loads(raw)
        except ValueError as exc:
            raise Refused(f"JSON input could not be parsed: {exc}") from exc
        if isinstance(doc, list) and doc and isinstance(doc[0], dict):
            doc = doc[0]
        if isinstance(doc, dict) and isinstance(doc.get("sequences"), list) and doc["sequences"]:
            seqs: list[str] = []
            for entry in doc["sequences"]:
                if not isinstance(entry, dict):
                    continue
                if "proteinChain" in entry:
                    s = str(entry["proteinChain"].get("sequence") or "").strip().upper()
                    cnt = int(entry["proteinChain"].get("count") or 1)
                    if s:
                        seqs.extend([s] * cnt)
                elif "protein" in entry:
                    s = str(entry["protein"].get("sequence") or "").strip().upper()
                    ids = entry["protein"].get("id")
                    cnt = len(ids) if isinstance(ids, list) else 1
                    if s:
                        seqs.extend([s] * cnt)
            if not seqs:
                raise Refused("JSON request contains no protein sequences")
            qname = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(doc.get("name") or input_path.stem)).strip("_") or "query"
            return qname, ":".join(seqs), {"source_kind": "request_json", "chains": len(seqs)}
        if isinstance(doc, dict):
            seq = (
                doc.get("target_sequence")
                or doc.get("receptor_sequence")
                or doc.get("sequence")
                or (doc.get("target") or {}).get("sequence")
                or ""
            )
            if not seq:
                for ent in doc.get("entities") or []:
                    if isinstance(ent, dict) and ent.get("role") in ("target", "receptor") and ent.get("sequence"):
                        seq = str(ent["sequence"])
                        break
            seq = "".join(str(seq).split()).upper()
            if len(seq) >= 5:
                qname = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(doc.get("target_id") or input_path.stem)).strip("_") or "query"
                return qname, seq, {"source_kind": "target_spec_json", "chains": 1}
        raise Refused("JSON input must be a Protenix/AF3 request JSON or a TargetSpec with a protein sequence")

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
            raise Refused("No polymer protein chains found in structure input")
        if chain_sel:
            req_chains = [c.strip() for c in chain_sel.split(",") if c.strip()]
            missing = [c for c in req_chains if c not in chains]
            if missing:
                raise Refused(f"Requested chain_id(s) {missing} not in structure chains {sorted(chains)}")
            chosen = ":".join(chains[c] for c in req_chains)
            return input_path.stem or "query", chosen, {
                "source_kind": src_kind, "selected_chains": req_chains, "chains": len(req_chains),
            }
        if len(chains) == 1 or len(set(chains.values())) == 1:
            cid = next(iter(chains))
            return input_path.stem or "query", chains[cid], {"source_kind": src_kind, "selected_chains": [cid], "chains": 1}
        raise Refused(
            f"Ambiguous multi-chain structure with distinct chains {sorted(chains)}; "
            "specify chain_id (e.g. 'A' or 'A,B') or supply a bound TargetSpec"
        )

    if stripped.startswith(">") or stripped.startswith("#"):
        header = None
        seq_parts: list[str] = []
        for line in raw.splitlines():
            s = line.strip()
            if not s or (s.startswith("#") and header is None):
                continue
            if s.startswith(">"):
                if header is not None:
                    break
                header = s[1:].strip().split()[0] or "query"
                continue
            if header is not None:
                seq_parts.append("".join(ch for ch in s if ch.isupper() or ch == ":"))
        seq = "".join(seq_parts)
        if not header or not seq or len(seq.replace(":", "")) < 5:
            raise Refused("FASTA input is empty or too short (<5 aa)")
        qname = re.sub(r"[^A-Za-z0-9_.-]+", "_", header).strip("_") or "query"
        return qname, seq, {"source_kind": "fasta", "chains": len(seq.split(":"))}

    compact = "".join(stripped.split()).upper()
    if len(compact.replace(":", "")) >= 5 and all((ch in VALID_AA or ch == ":") for ch in compact):
        qname = re.sub(r"[^A-Za-z0-9_.-]+", "_", input_path.stem).strip("_") or "query"
        return qname, compact, {"source_kind": "plain_sequence", "chains": len(compact.split(":"))}

    raise Refused(
        "Unsupported input format. Supply FASTA, plain protein sequence (or SEQ1:SEQ2 multimer), "
        "mmCIF/PDB structure, TargetSpec JSON, or Protenix/AF3 request JSON."
    )


def _run_cmd(cmd: list[str], env: dict[str, str], log_fh) -> None:
    log_fh.write(f"\n$ {' '.join(cmd)}\n")
    log_fh.flush()
    proc = subprocess.run(cmd, stdout=log_fh, stderr=subprocess.STDOUT, env=env, check=False)
    if proc.returncode != 0:
        raise Refused(f"Command failed (rc={proc.returncode}): {' '.join(cmd[:4])}")


def _run_fast_uniref30(
    *,
    mmseqs_bin: Path,
    db_dir: Path,
    query_name: str,
    chain_seqs: list[str],
    use_templates: bool,
    threads: int,
    work: Path,
    env: dict[str, str],
    log_fh,
) -> tuple[str, str | None]:
    """Lustre/HDD-optimized native MMseqs2 search over UniRef30 cluster reps + optional PDB100."""
    # Deduplicate identical chains while preserving cardinality for multimer headers
    unique_seqs: list[str] = []
    cardinality: list[int] = []
    for s in chain_seqs:
        if s in unique_seqs:
            cardinality[unique_seqs.index(s)] += 1
        else:
            unique_seqs.append(s)
            cardinality.append(1)

    qfas = work / "query.fas"
    with qfas.open("w", encoding="utf-8") as fh:
        for idx, seq in enumerate(unique_seqs):
            fh.write(f">{101 + idx}\n{seq}\n")

    mm_env = dict(env, MMSEQS_IGNORE_INDEX="1", MMSEQS_CALL_DEPTH="1")
    qdb = work / "qdb"
    res = work / "res"
    tmp_search = work / "tmp_search"
    _run_cmd([str(mmseqs_bin), "createdb", str(qfas), str(qdb), "--shuffle", "0", "--dbtype", "1"], mm_env, log_fh)

    # 3-iteration ungapped profile search against 5.4 GB UniRef30 cluster reps (~3.5 GB RAM)
    _run_cmd([
        str(mmseqs_bin), "search", str(qdb), str(db_dir / "uniref30_2302_db"),
        str(res), str(tmp_search),
        "--threads", str(threads),
        "--num-iterations", "3",
        "--prefilter-mode", "1",
        "--db-load-mode", "0",
        "-a", "-e", "0.1", "--max-seqs", "10000",
    ], mm_env, log_fh)

    # Stage UniRef30 DB with hit-scoped tiny header DB (avoids reading 41 GB _seq_h on HDD!)
    sdb = work / "staged_uniref"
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

    msa_db = work / "uniref.a3m"
    _run_cmd([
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
    ], mm_env, log_fh)

    unpacked_dir = work / "unpacked"
    unpacked_dir.mkdir()
    _run_cmd([
        str(mmseqs_bin), "unpackdb", str(msa_db), str(unpacked_dir),
        "--unpack-name-mode", "0", "--unpack-suffix", ".a3m",
    ], mm_env, log_fh)

    per_chain_a3ms: list[str] = []
    for idx, seq in enumerate(unique_seqs):
        p = unpacked_dir / f"{idx}.a3m"
        txt = p.read_text(encoding="utf-8", errors="replace").replace("\x00", "").replace("\r\n", "\n") if p.is_file() else f">{101 + idx}\n{seq}\n"
        lines = txt.splitlines()
        while lines and (not lines[0].strip() or lines[0].startswith("#")):
            lines.pop(0)
        if not lines or not lines[0].startswith(">"):
            lines = [f">{101 + idx}", seq]
        else:
            lines[0] = f">{query_name}" if len(unique_seqs) == 1 else f">{101 + idx}"
        per_chain_a3ms.append("\n".join(lines).rstrip() + "\n")

    if len(chain_seqs) == 1:
        final_a3m = per_chain_a3ms[0]
    else:
        from colabfold.input import msa_to_str
        final_a3m = msa_to_str(per_chain_a3ms, None, unique_seqs, cardinality).replace("\x00", "").rstrip() + "\n"

    m8_text: str | None = None
    if use_templates:
        prof_src = tmp_search / "latest" / "profile_1"
        query_for_pdb = qdb
        if prof_src.with_suffix(".dbtype").is_file() or prof_src.is_file():
            prof_res = work / "prof_res"
            _run_cmd([str(mmseqs_bin), "mvdb", str(prof_src), str(prof_res)], mm_env, log_fh)
            _run_cmd([str(mmseqs_bin), "lndb", str(work / "qdb_h"), str(work / "prof_res_h")], mm_env, log_fh)
            query_for_pdb = prof_res
        res_pdb = work / "res_pdb"
        tmp_pdb = work / "tmp_pdb"
        m8_path = work / "pdb100.m8"
        _run_cmd([
            str(mmseqs_bin), "search", str(query_for_pdb), str(db_dir / "pdb100_230517"),
            str(res_pdb), str(tmp_pdb),
            "--prefilter-mode", "1", "--db-load-mode", "0",
            "--threads", str(threads), "-a", "-e", "0.1", "-s", "7.5",
        ], mm_env, log_fh)
        _run_cmd([
            str(mmseqs_bin), "convertalis", str(query_for_pdb), str(db_dir / "pdb100_230517"),
            str(res_pdb), str(m8_path),
            "--format-output", "query,target,fident,alnlen,mismatch,gapopen,qstart,qend,tstart,tend,evalue,bits,cigar",
            "--db-load-mode", "0", "--threads", str(threads),
        ], mm_env, log_fh)
        if m8_path.is_file():
            m8_text = m8_path.read_text(encoding="utf-8", errors="replace").replace("\x00", "")

    return final_a3m, m8_text


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--db-dir", required=True, type=Path)
    ap.add_argument("--mmseqs-dir", required=True, type=Path)
    ap.add_argument("--search-mode", required=True, choices=("fast_uniref30", "full_colabfold"))
    ap.add_argument("--use-env", required=True)
    ap.add_argument("--use-templates", required=True)
    ap.add_argument("--db-load-mode", required=True, type=int, choices=(0, 2))
    ap.add_argument("--threads", required=True, type=int)
    ap.add_argument("--chain-id", default="")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    use_env = _bool(args.use_env)
    use_templates = _bool(args.use_templates)
    if args.threads < 1 or args.threads > 64:
        raise Refused(f"threads must be in [1, 64], got {args.threads}")

    mmseqs_bin = args.mmseqs_dir / "bin" / "mmseqs"
    if not mmseqs_bin.is_file():
        raise Refused(f"MMseqs2 binary missing at {mmseqs_bin}")

    required_dbs = ["uniref30_2302_db"]
    if args.search_mode == "full_colabfold" and use_env:
        required_dbs.append("colabfold_envdb_202108_db")
    if use_templates:
        required_dbs.append("pdb100_230517")
    for db in required_dbs:
        if not (args.db_dir / f"{db}.dbtype").is_file():
            raise Refused(f"Offline MMseqs2 database {db}.dbtype missing under {args.db_dir}")

    query_name, query_seq, norm_meta = normalize_input(args.input, args.target_spec, args.chain_id)
    chain_seqs = query_seq.split(":")
    is_multimer = len(chain_seqs) > 1
    args.out.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    env = dict(os.environ)
    env["PATH"] = f"{Path(sys.executable).parent}:{args.mmseqs_dir / 'bin'}:{env.get('PATH', '')}"
    log_path = args.out / "upstream-run.log"

    with tempfile.TemporaryDirectory() as tmp, log_path.open("w", encoding="utf-8") as log_fh:
        work = Path(tmp)
        if args.search_mode == "fast_uniref30":
            clean_a3m, m8_text = _run_fast_uniref30(
                mmseqs_bin=mmseqs_bin,
                db_dir=args.db_dir,
                query_name=query_name,
                chain_seqs=chain_seqs,
                use_templates=use_templates,
                threads=args.threads,
                work=work,
                env=env,
                log_fh=log_fh,
            )
        else:
            qfa = work / "query.fasta"
            qfa.write_text(f">{query_name}\n{query_seq}\n", encoding="utf-8")
            res_dir = work / "msa_out"
            res_dir.mkdir()
            cmd = [
                sys.executable, "-m", "colabfold.mmseqs.search",
                "--mmseqs", str(mmseqs_bin),
                "--db1", "uniref30_2302_db",
                "--db2", "pdb100_230517",
                "--db3", "colabfold_envdb_202108_db",
                "--use-env", "1" if use_env else "0",
                "--use-templates", "1" if use_templates else "0",
                "--db-load-mode", str(args.db_load_mode),
                "--threads", str(args.threads),
                str(qfa), str(args.db_dir), str(res_dir),
            ]
            _run_cmd(cmd, env, log_fh)
            a3m_files = sorted(res_dir.glob("*.a3m"))
            if not a3m_files:
                raise Refused(f"colabfold.mmseqs.search produced no .a3m file in {res_dir}")
            raw_a3m = a3m_files[0].read_text(encoding="utf-8", errors="replace").replace("\x00", "").replace("\r\n", "\n")
            if not is_multimer:
                lines = raw_a3m.splitlines()
                while lines and (not lines[0].strip() or lines[0].startswith("#")):
                    lines.pop(0)
                clean_a3m = "\n".join(lines).rstrip() + "\n"
            else:
                clean_a3m = raw_a3m.rstrip() + "\n"
            m8_files = sorted(res_dir.glob("*.m8")) if use_templates else []
            m8_text = m8_files[0].read_text(encoding="utf-8", errors="replace").replace("\x00", "") if m8_files else None

    out_a3m = args.out / "msa.a3m"
    out_a3m.write_text(clean_a3m, encoding="utf-8")
    msa_depth = sum(1 for ln in clean_a3m.splitlines() if ln.startswith(">"))

    template_hits = 0
    m8_written = False
    m8_sha = None
    if use_templates and m8_text is not None:
        out_m8 = args.out / "pdb100.m8"
        out_m8.write_text(m8_text, encoding="utf-8")
        template_hits = sum(1 for ln in m8_text.splitlines() if ln.strip())
        m8_written = True
        m8_sha = sha256_file(out_m8)

    elapsed = round(time.monotonic() - started, 2)
    record = {
        "schema": SCHEMA,
        "query_name": query_name,
        "request_sha256": sha256_file(args.input),
        "query_sequence_length": len(query_seq.replace(":", "")),
        "query_sequence_sha256": sha256_text(query_seq),
        "is_multimer": is_multimer,
        "chain_lengths": [len(c) for c in chain_seqs],
        "input_normalization": norm_meta,
        "settings": {
            "search_mode": args.search_mode,
            "db1": "uniref30_2302_db",
            "db2": "pdb100_230517" if use_templates else None,
            "db3": "colabfold_envdb_202108_db" if (args.search_mode == "full_colabfold" and use_env) else None,
            "use_env": use_env,
            "use_templates": use_templates,
            "db_load_mode": args.db_load_mode,
            "threads": args.threads,
        },
        "offline": {"network_calls_attempted": 0},
        "msa": {
            "file": "msa.a3m",
            "sha256": sha256_file(out_a3m),
            "bytes": out_a3m.stat().st_size,
            "depth": msa_depth,
            "includes_query": True,
        },
        "templates": {
            "file": "pdb100.m8" if m8_written else None,
            "sha256": m8_sha,
            "hits": template_hits,
        },
        "denominators": {
            "queries_requested": 1,
            "queries_completed": 1,
            "msa_depth": msa_depth,
            "template_hits": template_hits,
        },
        "elapsed_seconds": elapsed,
        "limitations": (
            "Offline CPU MMseqs2 search against local databases under science-data/colabfold-mmseqsdb. "
            "Default search_mode='fast_uniref30' runs 3-iteration ungapped MMseqs2 profile search over the 5.4 GB "
            "UniRef30 cluster-representative DB (~3.5 GB RAM) + official result2msa diversity filtering (--diff 3000) "
            "using a hit-scoped header DB to avoid slow 41 GB header / 214 GB index scans over Lustre HDD. "
            "De novo designed sequences legitimately return shallow MSAs; judge depth against a natural control."
        ),
    }
    (args.out / "search.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
