"""Normalized AlphaFold 3 MSA and structural template search (af3-msa-template-search@2).

Accepts an AF3 request JSON, a parseable gx.target_spec/1|2 JSON, an mmCIF/PDB structure
(optionally paired with a TargetSpec or --chain-id), or a FASTA/plain protein sequence.
Deterministically normalizes the explicitly supplied input artifact into an AF3 request JSON
and delegates execution to the immutable archival AF3 data pipeline script
(org.gx.model-af3/1.0.0/job-scripts/af3_search.py) on CPU offline.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

AA3_TO_1 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "MSE": "M", "SEC": "C", "PYL": "K", "HYP": "P", "SEP": "S",
    "TPO": "T", "PTR": "Y", "CSO": "C", "CSD": "C", "CME": "C",
    "MLY": "K", "KCX": "K", "PCA": "E",
}
VALID_AA = frozenset("ACDEFGHIKLMNPQRSTVWY")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _clean_name(value: str, fallback: str = "query") -> str:
    cleaned = _SAFE_NAME_RE.sub("_", (value or "").strip()).strip("_.-")
    return (cleaned or fallback)[:64]


def _tokenize_cif_line(line: str) -> list[str]:
    tokens = []
    i, n = 0, len(line)
    while i < n:
        while i < n and line[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        ch = line[i]
        if ch == "#":
            break
        if ch in ("'", '"'):
            quote = ch
            i += 1
            start = i
            while i < n:
                if line[i] == quote and (i + 1 == n or line[i + 1] in " \t\r\n"):
                    break
                i += 1
            tokens.append(line[start:i])
            i += 1
        else:
            start = i
            while i < n and line[i] not in " \t\r\n":
                i += 1
            tokens.append(line[start:i])
    return tokens


def _parse_mmcif_chains(text: str) -> dict[str, str]:
    lines = text.splitlines()
    atom_chains: dict[str, dict[tuple[str, str], str]] = {}
    atom_order: dict[str, list[tuple[str, str]]] = {}
    i, n = 0, len(lines)
    while i < n:
        if lines[i].strip() != "loop_":
            i += 1
            continue
        i += 1
        cols = []
        while i < n and lines[i].strip().startswith("_"):
            cols.append(lines[i].strip().split()[0])
            i += 1
        if not cols:
            continue
        if any(c.startswith("_atom_site.") for c in cols):
            idx_group = cols.index("_atom_site.group_PDB") if "_atom_site.group_PDB" in cols else -1
            idx_comp = cols.index("_atom_site.label_comp_id") if "_atom_site.label_comp_id" in cols else (
                cols.index("_atom_site.auth_comp_id") if "_atom_site.auth_comp_id" in cols else -1
            )
            idx_chain = cols.index("_atom_site.auth_asym_id") if "_atom_site.auth_asym_id" in cols else (
                cols.index("_atom_site.label_asym_id") if "_atom_site.label_asym_id" in cols else -1
            )
            idx_seq = cols.index("_atom_site.auth_seq_id") if "_atom_site.auth_seq_id" in cols else (
                cols.index("_atom_site.label_seq_id") if "_atom_site.label_seq_id" in cols else -1
            )
            idx_ins = cols.index("_atom_site.pdbx_PDB_ins_code") if "_atom_site.pdbx_PDB_ins_code" in cols else -1
            idx_model = cols.index("_atom_site.pdbx_PDB_model_num") if "_atom_site.pdbx_PDB_model_num" in cols else -1
            idx_alt = cols.index("_atom_site.label_alt_id") if "_atom_site.label_alt_id" in cols else -1
            first_model = None
            while i < n:
                raw = lines[i]
                s = raw.strip()
                if not s or s.startswith("#"):
                    i += 1
                    continue
                if s.startswith("loop_") or s.startswith("_") or s.startswith("data_") or s.startswith("save_"):
                    break
                toks = _tokenize_cif_line(raw)
                i += 1
                if len(toks) < len(cols):
                    continue
                if idx_model >= 0:
                    m = toks[idx_model]
                    if first_model is None:
                        first_model = m
                    elif m != first_model:
                        continue
                if idx_alt >= 0 and toks[idx_alt] not in (".", "?", "A", "1"):
                    continue
                if idx_group >= 0 and toks[idx_group] not in ("ATOM", "HETATM"):
                    continue
                comp = toks[idx_comp].upper() if idx_comp >= 0 else ""
                aa = AA3_TO_1.get(comp)
                if not aa:
                    continue
                if idx_group >= 0 and toks[idx_group] == "HETATM" and comp not in (
                    "MSE", "SEC", "PYL", "SEP", "TPO", "PTR", "CSO", "CME", "HYP", "PCA"
                ):
                    continue
                chain = toks[idx_chain] if idx_chain >= 0 else "A"
                seq_id = toks[idx_seq] if idx_seq >= 0 else ""
                ins = toks[idx_ins] if idx_ins >= 0 and toks[idx_ins] not in (".", "?") else ""
                key = (seq_id, ins)
                if chain not in atom_chains:
                    atom_chains[chain] = {}
                    atom_order[chain] = []
                if key not in atom_chains[chain]:
                    atom_chains[chain][key] = aa
                    atom_order[chain].append(key)
        else:
            while i < n:
                s = lines[i].strip()
                if s.startswith("loop_") or s.startswith("_") or s.startswith("data_"):
                    break
                i += 1
    return {c: "".join(atom_chains[c][k] for k in atom_order[c]) for c in atom_order if len(atom_order[c]) >= 5}


def _parse_pdb_chains(text: str) -> dict[str, str]:
    chains: dict[str, dict[tuple[str, str], str]] = {}
    order: dict[str, list[tuple[str, str]]] = {}
    for line in text.splitlines():
        if line.startswith("ENDMDL"):
            break
        rec = line[:6].strip()
        if rec not in ("ATOM", "HETATM") or len(line) < 27:
            continue
        if line[16:17].strip() not in ("", "A", "1"):
            continue
        resname = line[17:20].strip().upper()
        aa = AA3_TO_1.get(resname)
        if not aa:
            continue
        if rec == "HETATM" and resname not in ("MSE", "SEC", "PYL", "SEP", "TPO", "PTR", "CSO", "CME", "HYP", "PCA"):
            continue
        chain = line[21:22].strip() or "A"
        key = (line[22:26].strip(), line[26:27].strip())
        if chain not in chains:
            chains[chain] = {}
            order[chain] = []
        if key not in chains[chain]:
            chains[chain][key] = aa
            order[chain].append(key)
    return {c: "".join(chains[c][k] for k in order[c]) for c in order if len(order[c]) >= 5}


def _extract_target_spec(doc: dict) -> dict:
    schema_name = str(doc.get("schema") or "")
    if not (schema_name.startswith("gx.target_spec/") or any(
        k in doc for k in ("target_chain_id", "receptor_chain_id", "target_sequence", "receptor_sequence")
    )):
        return {}
    chain_id = (
        doc.get("target_chain_id")
        or doc.get("receptor_chain_id")
        or (doc.get("target") or {}).get("chain_id")
        or (doc.get("receptor") or {}).get("chain_id")
        or ""
    )
    sequence = (
        doc.get("target_sequence")
        or doc.get("receptor_sequence")
        or doc.get("sequence")
        or (doc.get("target") or {}).get("sequence")
        or (doc.get("receptor") or {}).get("sequence")
        or ""
    )
    if not sequence and isinstance(doc.get("chains"), list):
        for entry in doc["chains"]:
            if isinstance(entry, dict) and entry.get("sequence"):
                cid = entry.get("chain_id") or entry.get("id") or ""
                if not chain_id or cid == chain_id:
                    sequence = entry["sequence"]
                    chain_id = chain_id or cid
                    break
    target_id = (
        doc.get("target_id")
        or doc.get("pdb_id")
        or (doc.get("target") or {}).get("target_id")
        or (doc.get("target") or {}).get("pdb_id")
        or "target"
    )
    return {
        "is_target_spec": True,
        "schema": schema_name or "gx.target_spec",
        "target_id": str(target_id),
        "chain_id": str(chain_id).strip(),
        "sequence": "".join(str(sequence).split()).upper(),
    }


def _parse_fasta_or_seq(text: str, default_name: str) -> tuple[list[tuple[str, str]], str]:
    stripped = text.strip()
    if not stripped:
        return [], "empty"
    if re.search(r"^SQ\s+SEQUENCE\b", text, re.MULTILINE):
        ac = re.search(r"^AC\s+([A-Za-z0-9_-]+)", text, re.MULTILINE)
        name = ac.group(1) if ac else default_name
        in_sq, chunks = False, []
        for line in text.splitlines():
            if line.startswith("SQ "):
                in_sq = True
                continue
            if in_sq:
                if line.startswith("//"):
                    break
                chunks.append("".join(ch for ch in line.upper() if ch.isalpha()))
        seq = "".join(chunks)
        if seq and all(ch in VALID_AA for ch in seq):
            return [(name, seq)], "uniprot_flatfile"
    if stripped.startswith(">"):
        records, header, chunks = [], default_name, []
        for line in stripped.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith(">"):
                if chunks:
                    seq = "".join(chunks).upper()
                    if seq and all(ch in VALID_AA for ch in seq):
                        records.append((header, seq))
                header = s[1:].strip().split()[0] if s[1:].strip() else default_name
                chunks = []
            else:
                chunks.append("".join(s.split()))
        if chunks:
            seq = "".join(chunks).upper()
            if seq and all(ch in VALID_AA for ch in seq):
                records.append((header, seq))
        if records:
            return records, "fasta"
    compact = "".join(stripped.split()).upper()
    if len(compact) >= 5 and all(ch in VALID_AA for ch in compact):
        return [(default_name, compact)], "plain_sequence"
    return [], "unrecognized"


def _select_chain(chains: dict[str, str], requested_chain: str, bound_spec: dict | None) -> tuple[str, str, str]:
    if not chains:
        raise SystemExit("No polymer protein chains found in supplied structure")
    selector = (requested_chain or "").strip()
    source = "parameter.chain_id"
    if not selector and bound_spec and bound_spec.get("chain_id"):
        selector = bound_spec["chain_id"]
        source = "target_spec.target_chain_id"
    if selector:
        if selector not in chains:
            raise SystemExit(f"Requested chain {selector!r} not found in structure (available: {sorted(chains)})")
        return selector, chains[selector], source
    if len(chains) == 1:
        cid = next(iter(chains))
        return cid, chains[cid], "unique_polymer_chain"
    if len(set(chains.values())) == 1:
        cid = next(iter(chains))
        return cid, chains[cid], "homomer_first_chain"
    raise SystemExit(
        f"Ambiguous multi-chain structure with distinct chains {sorted(chains)}; supply --chain-id or target_spec"
    )


def normalize_input(input_path: Path, target_spec_path: Path | None, chain_id: str) -> tuple[dict, dict]:
    raw = input_path.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    suffix = input_path.suffix.lower()
    base_name = _clean_name(input_path.stem or "query")

    bound_spec = None
    if target_spec_path and target_spec_path.is_file():
        spec_bytes = target_spec_path.read_bytes()
        if spec_bytes != raw:
            try:
                spec_doc = json.loads(spec_bytes.decode("utf-8"))
                if isinstance(spec_doc, dict):
                    parsed = _extract_target_spec(spec_doc)
                    if parsed.get("is_target_spec"):
                        bound_spec = parsed
            except (UnicodeDecodeError, ValueError):
                pass

    stripped = text.lstrip()
    if suffix == ".json" or stripped.startswith("{"):
        doc = json.loads(text)
        if isinstance(doc, dict) and isinstance(doc.get("sequences"), list) and doc["sequences"]:
            norm = dict(doc)
            norm.setdefault("dialect", "alphafold3")
            norm.setdefault("version", 1)
            norm.setdefault("modelSeeds", [1])
            norm["name"] = _clean_name(str(doc.get("name") or base_name))
            return norm, {"input_kind": "af3_request_json", "chain_count": len(norm["sequences"])}
        if isinstance(doc, dict):
            ts = _extract_target_spec(doc)
            if ts.get("is_target_spec") and ts["sequence"]:
                cid = (chain_id or ts["chain_id"] or "A").strip() or "A"
                seq = ts["sequence"]
                return {
                    "dialect": "alphafold3",
                    "version": 1,
                    "name": _clean_name(ts["target_id"] or base_name),
                    "modelSeeds": [1],
                    "sequences": [{"protein": {"id": cid, "sequence": seq}}],
                }, {
                    "input_kind": "target_spec_json",
                    "selected_chain": cid,
                    "sequence_length": len(seq),
                    "sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest(),
                }
        raise SystemExit("Supplied JSON is neither an AF3 request JSON nor a parseable TargetSpec JSON")

    if suffix in (".cif", ".mmcif") or "_atom_site." in text:
        chains = _parse_mmcif_chains(text)
        cid, seq, sel = _select_chain(chains, chain_id, bound_spec)
        return {
            "dialect": "alphafold3",
            "version": 1,
            "name": _clean_name((bound_spec.get("target_id") if bound_spec else None) or base_name),
            "modelSeeds": [1],
            "sequences": [{"protein": {"id": cid, "sequence": seq}}],
        }, {
            "input_kind": "mmcif_structure",
            "chain_selection_source": sel,
            "selected_chain": cid,
            "available_chains": sorted(chains),
            "sequence_length": len(seq),
            "sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest(),
        }

    if suffix == ".pdb" or re.search(r"^ATOM\s+\d+", text, re.MULTILINE):
        chains = _parse_pdb_chains(text)
        cid, seq, sel = _select_chain(chains, chain_id, bound_spec)
        return {
            "dialect": "alphafold3",
            "version": 1,
            "name": _clean_name((bound_spec.get("target_id") if bound_spec else None) or base_name),
            "modelSeeds": [1],
            "sequences": [{"protein": {"id": cid, "sequence": seq}}],
        }, {
            "input_kind": "pdb_structure",
            "chain_selection_source": sel,
            "selected_chain": cid,
            "available_chains": sorted(chains),
            "sequence_length": len(seq),
            "sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest(),
        }

    records, mode = _parse_fasta_or_seq(text, base_name)
    if records:
        if len(records) == 1:
            rec_name, seq = records[0]
            cid = (chain_id or (bound_spec.get("chain_id") if bound_spec else "") or "A").strip() or "A"
            return {
                "dialect": "alphafold3",
                "version": 1,
                "name": _clean_name(rec_name or base_name),
                "modelSeeds": [1],
                "sequences": [{"protein": {"id": cid, "sequence": seq}}],
            }, {
                "input_kind": mode,
                "selected_chain": cid,
                "sequence_length": len(seq),
                "sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest(),
            }
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        seq_entries = [
            {"protein": {"id": alphabet[i] if i < len(alphabet) else f"C{i + 1}", "sequence": seq}}
            for i, (_, seq) in enumerate(records)
        ]
        return {
            "dialect": "alphafold3",
            "version": 1,
            "name": base_name,
            "modelSeeds": [1],
            "sequences": seq_entries,
        }, {
            "input_kind": mode,
            "chain_count": len(seq_entries),
        }

    raise SystemExit(f"Unsupported MSA search input format: {input_path.name}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--target-spec", default="")
    parser.add_argument("--chain-id", default="")
    parser.add_argument("--v1-script", required=True)
    parser.add_argument("--af3-source", required=True)
    parser.add_argument("--af3-python", required=True)
    parser.add_argument("--db-dir", required=True)
    parser.add_argument("--obsolete-dir", required=True)
    parser.add_argument("--max-template-date", required=True)
    parser.add_argument("--threads", required=True)
    parser.add_argument("--templates", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    input_path = Path(args.input)
    target_spec_path = Path(args.target_spec) if args.target_spec else None
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    req_doc, norm_meta = normalize_input(input_path, target_spec_path, args.chain_id)
    with tempfile.TemporaryDirectory(prefix="af3_search_v2_") as tmp_dir:
        req_file = Path(tmp_dir) / "normalized_request.json"
        req_file.write_text(json.dumps(req_doc, indent=2), encoding="utf-8")
        cmd = [
            sys.executable,
            "-I",
            "-B",
            args.v1_script,
            "--request",
            str(req_file),
            "--af3-source",
            args.af3_source,
            "--af3-python",
            args.af3_python,
            "--db-dir",
            args.db_dir,
            "--obsolete-dir",
            args.obsolete_dir,
            "--max-template-date",
            str(args.max_template_date),
            "--threads",
            str(args.threads),
            "--templates",
            str(args.templates),
            "--out",
            str(out_dir),
        ]
        proc = subprocess.run(cmd)
        if proc.returncode != 0:
            return proc.returncode

    search_json = out_dir / "search.json"
    if search_json.is_file():
        doc = json.loads(search_json.read_text(encoding="utf-8"))
        doc["input_normalization"] = norm_meta
        search_json.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
