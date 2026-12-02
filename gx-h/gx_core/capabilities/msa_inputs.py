"""Shared deterministic input normalization for MSA/template search.

Accepts:
1. Existing AlphaFold 3 request JSON (``{"name": ..., "sequences": [...]}``);
2. Parseable ``TargetSpec`` JSON (``gx.target_spec/1`` or ``gx.target_spec/2``);
3. FASTA or plain/UniProt sequence files (``.fasta``, ``.fa``, ``.faa``, ``.txt``);
4. mmCIF or PDB structure files (``.cif``, ``.mmcif``, ``.pdb``).

Explicit-artifact rule:
When an explicit structure artifact is supplied, extract that artifact's own polymer
sequence deterministically (using ``chain_id`` or a bound ``TargetSpec.target_chain_id`` if
supplied, or the unique polymer chain sequence if unambiguous). Never reject because an
unrelated sequence file also exists in the workspace. Escalate ambiguity ONLY when the
selected structure itself has multiple distinct polymer protein chains without a chain
selector or bound ``TargetSpec``.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any

from ..errors import SchemaInvalid

AA3_TO_1: dict[str, str] = {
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
    tokens: list[str] = []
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


def parse_mmcif_protein_chains(text: str) -> tuple[dict[str, str], str]:
    """Extract polymer protein chains from mmCIF, preferring _entity_poly / _atom_site."""
    lines = text.splitlines()
    # Pass 1: _atom_site CA / backbone polymer residues by auth_asym_id (fallback label_asym_id)
    atom_chains: dict[str, dict[tuple[str, str], str]] = {}
    atom_order: dict[str, list[tuple[str, str]]] = {}

    i = 0
    n = len(lines)
    while i < n:
        stripped = lines[i].strip()
        if stripped != "loop_":
            i += 1
            continue
        i += 1
        cols: list[str] = []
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
                # Exclude non-polymer HETATM unless it's a known modified polymer AA (e.g. MSE)
                if idx_group >= 0 and toks[idx_group] == "HETATM" and comp not in ("MSE", "SEC", "PYL", "SEP", "TPO", "PTR", "CSO", "CME", "HYP", "PCA"):
                    continue
                chain = toks[idx_chain] if idx_chain >= 0 else "A"
                seq_id = toks[idx_seq] if idx_seq >= 0 else ""
                ins = toks[idx_ins] if idx_ins >= 0 and toks[idx_ins] not in (".", "?") else ""
                res_key = (seq_id, ins)
                if chain not in atom_chains:
                    atom_chains[chain] = {}
                    atom_order[chain] = []
                if res_key not in atom_chains[chain]:
                    atom_chains[chain][res_key] = aa
                    atom_order[chain].append(res_key)
        else:
            while i < n:
                s = lines[i].strip()
                if s.startswith("loop_") or s.startswith("_") or s.startswith("data_"):
                    break
                i += 1

    resolved = {
        chain: "".join(atom_chains[chain][k] for k in atom_order[chain])
        for chain in atom_order
        if len(atom_order[chain]) >= 5
    }
    if resolved:
        return resolved, "mmcif_atom_site"
    return {}, "mmcif_empty"


def parse_pdb_protein_chains(text: str) -> tuple[dict[str, str], str]:
    chains: dict[str, dict[tuple[str, str], str]] = {}
    order: dict[str, list[tuple[str, str]]] = {}
    for line in text.splitlines():
        if line.startswith("ENDMDL"):
            break
        rec = line[:6].strip()
        if rec not in ("ATOM", "HETATM") or len(line) < 27:
            continue
        alt = line[16:17].strip()
        if alt not in ("", "A", "1"):
            continue
        resname = line[17:20].strip().upper()
        aa = AA3_TO_1.get(resname)
        if not aa:
            continue
        if rec == "HETATM" and resname not in ("MSE", "SEC", "PYL", "SEP", "TPO", "PTR", "CSO", "CME", "HYP", "PCA"):
            continue
        chain = line[21:22].strip() or "A"
        resseq = line[22:26].strip()
        icode = line[26:27].strip()
        key = (resseq, icode)
        if chain not in chains:
            chains[chain] = {}
            order[chain] = []
        if key not in chains[chain]:
            chains[chain][key] = aa
            order[chain].append(key)
    resolved = {
        chain: "".join(chains[chain][k] for k in order[chain])
        for chain in order
        if len(order[chain]) >= 5
    }
    if resolved:
        return resolved, "pdb_atom_records"
    return {}, "pdb_empty"


def parse_fasta_or_sequence(text: str, *, default_name: str = "query") -> tuple[list[tuple[str, str]], str]:
    """Parse FASTA, UniProt flatfile SQ block, or plain single amino-acid sequence."""
    stripped = text.strip()
    if not stripped:
        return [], "empty"

    # UniProt flatfile format ("ID   ..." + "SQ   SEQUENCE ...")
    if re.search(r"^SQ\s+SEQUENCE\b", text, re.MULTILINE):
        ac_match = re.search(r"^AC\s+([A-Za-z0-9_-]+)", text, re.MULTILINE)
        name = ac_match.group(1) if ac_match else default_name
        in_sq = False
        seq_chunks: list[str] = []
        for line in text.splitlines():
            if line.startswith("SQ "):
                in_sq = True
                continue
            if in_sq:
                if line.startswith("//"):
                    break
                seq_chunks.append("".join(ch for ch in line.upper() if ch.isalpha()))
        seq = "".join(seq_chunks)
        if seq and all(ch in VALID_AA for ch in seq):
            return [(name, seq)], "uniprot_flatfile"

    # FASTA format
    if stripped.startswith(">"):
        records: list[tuple[str, str]] = []
        cur_header = default_name
        cur_chunks: list[str] = []
        for line in stripped.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith(">"):
                if cur_chunks:
                    seq = "".join(cur_chunks).upper()
                    if seq and all(ch in VALID_AA for ch in seq):
                        records.append((cur_header, seq))
                cur_header = s[1:].strip().split()[0] if s[1:].strip() else default_name
                cur_chunks = []
            else:
                cur_chunks.append("".join(s.split()))
        if cur_chunks:
            seq = "".join(cur_chunks).upper()
            if seq and all(ch in VALID_AA for ch in seq):
                records.append((cur_header, seq))
        if records:
            return records, "fasta"

    # Plain raw sequence (only letters and whitespace)
    compact = "".join(stripped.split()).upper()
    if len(compact) >= 5 and all(ch in VALID_AA for ch in compact):
        return [(default_name, compact)], "plain_sequence"
    return [], "unrecognized"


def extract_target_spec_info(doc: dict[str, Any]) -> dict[str, Any]:
    """Extract target chain id, sequence, and identifier from gx.target_spec/1 or /2."""
    schema_name = str(doc.get("schema") or "")
    is_target_spec = schema_name.startswith("gx.target_spec/") or (
        isinstance(doc, dict)
        and any(k in doc for k in ("target_chain_id", "receptor_chain_id", "target_sequence", "receptor_sequence"))
    )
    if not is_target_spec:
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
            if not isinstance(entry, dict):
                continue
            cid = entry.get("chain_id") or entry.get("id") or ""
            seq = entry.get("sequence") or ""
            if seq and (not chain_id or cid == chain_id):
                sequence = seq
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


def _select_structure_chain(
    chains: dict[str, str],
    *,
    requested_chain: str = "",
    bound_target_spec: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    if not chains:
        raise SchemaInvalid(
            "No polymer protein chains found in supplied structure",
            details={"reason": "structure_no_protein_chains"},
        )
    selector = (requested_chain or "").strip()
    selector_source = "parameter.chain_id"
    if not selector and bound_target_spec and bound_target_spec.get("chain_id"):
        selector = bound_target_spec["chain_id"]
        selector_source = "target_spec.target_chain_id"

    if selector:
        if selector not in chains:
            raise SchemaInvalid(
                f"Requested chain {selector!r} not found in structure (available: {sorted(chains)})",
                details={
                    "reason": "chain_not_found",
                    "requested_chain": selector,
                    "available_chains": sorted(chains),
                },
            )
        return selector, chains[selector], selector_source

    if len(chains) == 1:
        cid = next(iter(chains))
        return cid, chains[cid], "unique_polymer_chain"

    # Multiple chains: if all share the exact same sequence (homomer), deterministically take first chain
    unique_seqs = list(dict.fromkeys(chains.values()))
    if len(unique_seqs) == 1:
        cid = next(iter(chains))
        return cid, chains[cid], "homomer_first_chain"

    # Genuinely multi-chain distinct sequences without a chain selector or bound TargetSpec -> escalate!
    summary = [
        {
            "chain_id": cid,
            "length": len(seq),
            "sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest()[:16],
        }
        for cid, seq in chains.items()
    ]
    raise SchemaInvalid(
        "Supplied structure contains multiple distinct polymer protein chains and no chain_id or bound "
        "TargetSpec.target_chain_id was provided; specify parameters.chain_id or supply TargetSpec.",
        details={
            "reason": "ambiguous_multichain_structure",
            "field": "parameters.chain_id",
            "options": sorted(chains),
            "available_chains": summary,
        },
    )


def _normalize_existing_af3_request(doc: dict[str, Any], *, name_hint: str) -> tuple[dict[str, Any], dict[str, Any]]:
    sequences = doc.get("sequences")
    if not isinstance(sequences, list) or not sequences:
        raise SchemaInvalid(
            "AF3 request JSON requires a non-empty 'sequences' list",
            details={"reason": "invalid_af3_request"},
        )
    normalized = dict(doc)
    normalized.setdefault("dialect", "alphafold3")
    normalized.setdefault("version", 1)
    normalized.setdefault("modelSeeds", [1])
    normalized["name"] = _clean_name(str(doc.get("name") or name_hint or "query"))
    return normalized, {
        "input_kind": "af3_request_json",
        "chain_count": len(sequences),
        "normalized_name": normalized["name"],
    }


def _build_af3_protein_request(name: str, chain_id: str, sequence: str) -> dict[str, Any]:
    seq = "".join(sequence.split()).upper()
    if len(seq) < 5 or not all(ch in VALID_AA for ch in seq):
        invalid = sorted(set(seq) - VALID_AA)
        raise SchemaInvalid(
            f"Normalized protein sequence contains unsupported characters or is too short (len={len(seq)}, invalid={invalid[:10]})",
            details={"reason": "invalid_protein_sequence", "length": len(seq)},
        )
    return {
        "dialect": "alphafold3",
        "version": 1,
        "name": _clean_name(name),
        "modelSeeds": [1],
        "sequences": [
            {
                "protein": {
                    "id": (chain_id or "A").strip() or "A",
                    "sequence": seq,
                }
            }
        ],
    }


def normalize_to_af3_request(
    artifact_bytes: bytes,
    *,
    filename: str = "",
    media_type: str = "",
    target_spec_bytes: bytes | None = None,
    chain_id: str = "",
    name_hint: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Convert any supported MSA input artifact into a valid AF3 request JSON document."""
    text = artifact_bytes.decode("utf-8", errors="replace")
    suffix = Path(filename).suffix.lower() if filename else ""
    stem = Path(filename).stem if filename else ""
    base_name = _clean_name(name_hint or stem or "query")

    bound_spec: dict[str, Any] | None = None
    if target_spec_bytes:
        try:
            spec_doc = json.loads(target_spec_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            spec_doc = None
        if isinstance(spec_doc, dict):
            parsed = extract_target_spec_info(spec_doc)
            if parsed.get("is_target_spec"):
                bound_spec = parsed

    # 1. Try JSON (AF3 request JSON or TargetSpec JSON)
    stripped = text.lstrip()
    if suffix == ".json" or media_type == "application/json" or stripped.startswith("{"):
        try:
            doc = json.loads(text)
        except ValueError as exc:
            raise SchemaInvalid(
                f"Input {filename or 'artifact'} looks like JSON but could not be parsed: {exc}",
                details={"reason": "invalid_json_input"},
            ) from exc
        if isinstance(doc, dict):
            if "sequences" in doc and isinstance(doc["sequences"], list):
                return _normalize_existing_af3_request(doc, name_hint=base_name)
            ts = extract_target_spec_info(doc)
            if ts.get("is_target_spec"):
                if not ts["sequence"]:
                    raise SchemaInvalid(
                        "TargetSpec JSON does not contain a target/receptor protein sequence",
                        details={"reason": "target_spec_missing_sequence"},
                    )
                cid = (chain_id or ts["chain_id"] or "A").strip() or "A"
                req = _build_af3_protein_request(ts["target_id"] or base_name, cid, ts["sequence"])
                return req, {
                    "input_kind": "target_spec_json",
                    "target_spec_schema": ts["schema"],
                    "selected_chain": cid,
                    "sequence_length": len(ts["sequence"]),
                    "sequence_sha256": hashlib.sha256(ts["sequence"].encode("utf-8")).hexdigest(),
                }
            raise SchemaInvalid(
                "Supplied JSON is neither an AlphaFold 3 request JSON (missing 'sequences') nor a parseable TargetSpec JSON",
                details={"reason": "unsupported_json_schema", "top_level_keys": sorted(doc.keys())[:12]},
            )

    # 2. mmCIF structure
    if suffix in (".cif", ".mmcif") or "mmcif" in (media_type or "").lower() or "_atom_site." in text:
        chains, source_mode = parse_mmcif_protein_chains(text)
        cid, seq, sel_source = _select_structure_chain(
            chains, requested_chain=chain_id, bound_target_spec=bound_spec
        )
        req = _build_af3_protein_request(
            (bound_spec.get("target_id") if bound_spec else None) or base_name, cid, seq
        )
        return req, {
            "input_kind": "mmcif_structure",
            "extraction_source": source_mode,
            "chain_selection_source": sel_source,
            "selected_chain": cid,
            "available_chains": sorted(chains),
            "sequence_length": len(seq),
            "sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest(),
        }

    # 3. PDB structure
    if suffix == ".pdb" or "x-pdb" in (media_type or "").lower() or re.search(r"^ATOM\s+\d+", text, re.MULTILINE):
        chains, source_mode = parse_pdb_protein_chains(text)
        cid, seq, sel_source = _select_structure_chain(
            chains, requested_chain=chain_id, bound_target_spec=bound_spec
        )
        req = _build_af3_protein_request(
            (bound_spec.get("target_id") if bound_spec else None) or base_name, cid, seq
        )
        return req, {
            "input_kind": "pdb_structure",
            "extraction_source": source_mode,
            "chain_selection_source": sel_source,
            "selected_chain": cid,
            "available_chains": sorted(chains),
            "sequence_length": len(seq),
            "sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest(),
        }

    # 4. FASTA / UniProt flatfile / plain sequence
    records, seq_mode = parse_fasta_or_sequence(text, default_name=base_name)
    if records:
        if len(records) == 1:
            rec_name, seq = records[0]
            cid = (chain_id or (bound_spec.get("chain_id") if bound_spec else "") or "A").strip() or "A"
            req = _build_af3_protein_request(rec_name or base_name, cid, seq)
            return req, {
                "input_kind": seq_mode,
                "selected_chain": cid,
                "sequence_length": len(seq),
                "sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest(),
            }
        # Multi-record FASTA -> include all protein chains with deterministic chain IDs A, B, ...
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        seq_entries = []
        for idx, (rec_name, seq) in enumerate(records):
            cid = alphabet[idx] if idx < len(alphabet) else f"C{idx + 1}"
            seq_entries.append({"protein": {"id": cid, "sequence": seq}})
        req = {
            "dialect": "alphafold3",
            "version": 1,
            "name": _clean_name(base_name),
            "modelSeeds": [1],
            "sequences": seq_entries,
        }
        return req, {
            "input_kind": seq_mode,
            "chain_count": len(seq_entries),
            "selected_chains": [e["protein"]["id"] for e in seq_entries],
        }

    raise SchemaInvalid(
        f"Could not normalize input {filename or 'artifact'} to an AlphaFold 3 search request "
        "(expected AF3 request JSON, TargetSpec JSON, mmCIF/PDB structure, or FASTA/protein sequence)",
        details={"reason": "unrecognized_msa_input", "filename": filename, "media_type": media_type},
    )
