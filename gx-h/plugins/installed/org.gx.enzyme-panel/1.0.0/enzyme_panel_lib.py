"""General whitelist-free enzyme variant panel, construct crosswalk, and multi-mutation library.

Supports:
- Arbitrary parent enzymes (FASTA or JSON sequence) + PDB/mmCIF structures bound by SHA-256;
- Arbitrary substrates/reactions (SMILES, InChIKey, reaction direction) with zero accession lock-in;
- Optional construct_crosswalk (offset, signal_peptide_offset, or explicit_map) verified residue-by-residue;
- Variable-length 1..K multi-point mutation lists (backward-compatible with legacy single-site rows),
  canonical variant IDs, deterministic mutant sequence reconstruction, and (parent_sha256,
  canonical_variant_id, sequence_sha256) identity binding;
- Automatic {WT, A, B, AB} combinatorial epistasis quad detection + 3D Cb/Ca pairwise distance calculation;
- Optional catalytic-site protection enforcement from catalytic-motif.json / protected_residues.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

AMINO_3TO1: dict[str, str] = {
    "ALA": "A", "CYS": "C", "ASP": "D", "GLU": "E", "PHE": "F",
    "GLY": "G", "HIS": "H", "ILE": "I", "LYS": "K", "LEU": "L",
    "MET": "M", "ASN": "N", "PRO": "P", "GLN": "Q", "ARG": "R",
    "SER": "S", "THR": "T", "VAL": "V", "TRP": "W", "TYR": "Y",
    "MSE": "M", "HID": "H", "HIE": "H", "HIP": "H", "CYX": "C",
}
AMINO_1: frozenset[str] = frozenset("ACDEFGHIKLMNPQRSTVWY")
BACKBONE_ATOMS: frozenset[str] = frozenset({"N", "CA", "C", "O"})
WATER_RESNAMES: frozenset[str] = frozenset({"HOH", "WAT", "DOD", "H2O"})
METAL_ELEMENTS: frozenset[str] = frozenset({
    "MG", "ZN", "CA", "MN", "FE", "CU", "CO", "NI", "NA", "K", "MO", "W", "V", "CD", "HG",
})
_MUT_TOKEN_RE = re.compile(r"^(?:(?P<chain>[A-Za-z0-9]):)?(?P<wt>[A-Z])(?P<pos>[0-9]+)(?P<mut>[A-Z])$")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_sequence(sequence: str) -> str:
    return sha256_bytes(sequence.encode("ascii"))


def parse_fasta_text(text: str) -> tuple[str, str]:
    header = ""
    seq_parts: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(">"):
            if header:
                break
            header = line[1:].strip().split()[0]
        else:
            seq_parts.append(re.sub(r"\s+", "", line).upper())
    seq = "".join(seq_parts)
    if not seq:
        raise ValueError("FASTA input contains no protein sequence.")
    invalid = sorted(set(seq) - AMINO_1)
    if invalid:
        raise ValueError(f"Parent sequence contains non-canonical amino-acid letters: {invalid}.")
    return header or "parent", seq


def validate_sequence(sequence: str, label: str = "parent_sequence") -> str:
    if not isinstance(sequence, str):
        raise ValueError(f"{label} must be a string.")
    cleaned = re.sub(r"\s+", "", sequence).upper()
    if not cleaned:
        raise ValueError(f"{label} must be nonempty.")
    invalid = sorted(set(cleaned) - AMINO_1)
    if invalid:
        raise ValueError(f"{label} contains invalid amino-acid letters: {invalid}.")
    return cleaned


def _tokenize_cif_line(line: str) -> list[str]:
    tokens: list[str] = []
    i, n = 0, len(line)
    while i < n:
        while i < n and line[i] in " \t":
            i += 1
        if i >= n or line[i] == "#":
            break
        if line[i] in ("'", '"'):
            quote = line[i]
            i += 1
            start = i
            while i < n and not (line[i] == quote and (i + 1 == n or line[i + 1] in " \t")):
                i += 1
            tokens.append(line[start:i])
            i += 1
        else:
            start = i
            while i < n and line[i] not in " \t":
                i += 1
            tokens.append(line[start:i])
    return tokens


def parse_structure_coords(structure_bytes: bytes, *, filename: str = "") -> dict[str, Any]:
    """Parse PDB or mmCIF protein residues (ATOM) and non-water ligands/metals (HETATM)."""
    text = structure_bytes.decode("utf-8", errors="replace")
    is_cif = filename.lower().endswith(".cif") or filename.lower().endswith(".mmcif") or (
        "loop_" in text and "_atom_site." in text and not text.lstrip().startswith(("ATOM  ", "HEADER", "TITLE "))
    )
    chains: dict[str, dict[tuple[int, str], dict[str, Any]]] = {}
    hetatms: list[dict[str, Any]] = []
    pdb_hetatm_lines: list[str] = []

    if is_cif:
        lines = text.splitlines()
        i, n = 0, len(lines)
        while i < n:
            if lines[i].strip() == "loop_":
                i += 1
                cols: list[str] = []
                while i < n and lines[i].strip().startswith("_"):
                    cols.append(lines[i].strip().split()[0])
                    i += 1
                if any(c.startswith("_atom_site.") for c in cols):
                    col_idx = {c: idx for idx, c in enumerate(cols)}
                    def _get(row: list[str], *names: str, default: str = "") -> str:
                        for nm in names:
                            idx = col_idx.get(nm)
                            if idx is not None and idx < len(row):
                                val = row[idx]
                                if val not in (".", "?"):
                                    return val
                        return default

                    while i < n:
                        ln = lines[i].strip()
                        if not ln or ln.startswith("#") or ln.startswith("loop_") or ln.startswith("_") or ln.startswith("data_"):
                            break
                        row = _tokenize_cif_line(ln)
                        i += 1
                        if len(row) < len(cols):
                            continue
                        model_num = _get(row, "_atom_site.pdbx_PDB_model_num", default="1")
                        if model_num not in ("1", ""):
                            continue
                        alt = _get(row, "_atom_site.label_alt_id", default="")
                        if alt not in ("", ".", "?", "A"):
                            continue
                        group = _get(row, "_atom_site.group_PDB", default="ATOM")
                        chain = _get(row, "_atom_site.auth_asym_id", "_atom_site.label_asym_id", default="A")
                        resname = _get(row, "_atom_site.auth_comp_id", "_atom_site.label_comp_id", default="UNK").upper()
                        atom_name = _get(row, "_atom_site.auth_atom_id", "_atom_site.label_atom_id", default="").upper()
                        element = _get(row, "_atom_site.type_symbol", default="").upper()
                        seq_raw = _get(row, "_atom_site.auth_seq_id", "_atom_site.label_seq_id", default="")
                        ins = _get(row, "_atom_site.pdbx_PDB_ins_code", default="")
                        try:
                            x = float(_get(row, "_atom_site.Cartn_x"))
                            y = float(_get(row, "_atom_site.Cartn_y"))
                            z = float(_get(row, "_atom_site.Cartn_z"))
                            bfactor = float(_get(row, "_atom_site.B_iso_or_equiv", default="0.0") or 0.0)
                        except ValueError:
                            continue
                        if not all(math.isfinite(v) for v in (x, y, z)):
                            continue
                        if group == "ATOM" and resname in AMINO_3TO1:
                            try:
                                seq_num = int(seq_raw)
                            except ValueError:
                                continue
                            res_map = chains.setdefault(chain, {})
                            key = (seq_num, ins)
                            rec = res_map.setdefault(
                                key,
                                {"auth_seq_id": seq_num, "ins_code": ins, "resname": resname,
                                 "aa": AMINO_3TO1[resname], "atoms": {}, "bfactors": {}},
                            )
                            if atom_name not in rec["atoms"] or alt in ("", ".", "?"):
                                rec["atoms"][atom_name] = (x, y, z)
                                rec["bfactors"][atom_name] = bfactor
                        elif group == "HETATM" and resname not in WATER_RESNAMES:
                            try:
                                seq_num = int(seq_raw) if seq_raw else 1
                            except ValueError:
                                seq_num = 1
                            if not element:
                                element = re.sub(r"[^A-Za-z]", "", atom_name)[:2].upper() or "C"
                            hetatms.append({
                                "chain": chain, "auth_seq_id": seq_num, "resname": resname,
                                "atom_name": atom_name, "element": element, "xyz": (x, y, z),
                                "is_metal": element in METAL_ELEMENTS or resname in METAL_ELEMENTS,
                            })
                    continue
            i += 1
    else:
        for line in text.splitlines():
            if line.startswith("ENDMDL"):
                break
            if line.startswith("ATOM  "):
                alt = line[16:17]
                if alt not in (" ", "A"):
                    continue
                resname = line[17:20].strip().upper()
                if resname not in AMINO_3TO1:
                    continue
                chain = (line[21:22].strip() or "A")
                try:
                    seq_num = int(line[22:26])
                    x = float(line[30:38])
                    y = float(line[38:46])
                    z = float(line[46:54])
                except ValueError:
                    continue
                if not all(math.isfinite(v) for v in (x, y, z)):
                    continue
                try:
                    bfactor = float(line[60:66]) if len(line) >= 66 and line[60:66].strip() else 0.0
                except ValueError:
                    bfactor = 0.0
                ins = line[26:27].strip()
                atom_name = line[12:16].strip().upper()
                res_map = chains.setdefault(chain, {})
                key = (seq_num, ins)
                rec = res_map.setdefault(
                    key,
                    {"auth_seq_id": seq_num, "ins_code": ins, "resname": resname,
                     "aa": AMINO_3TO1[resname], "atoms": {}, "bfactors": {}},
                )
                if atom_name not in rec["atoms"] or alt == " ":
                    rec["atoms"][atom_name] = (x, y, z)
                    rec["bfactors"][atom_name] = bfactor
            elif line.startswith("HETATM"):
                resname = line[17:20].strip().upper()
                if resname in WATER_RESNAMES:
                    continue
                chain = (line[21:22].strip() or "Z")
                try:
                    seq_num = int(line[22:26])
                    x = float(line[30:38])
                    y = float(line[38:46])
                    z = float(line[46:54])
                except ValueError:
                    continue
                if not all(math.isfinite(v) for v in (x, y, z)):
                    continue
                atom_name = line[12:16].strip().upper()
                element = (line[76:78].strip().upper() if len(line) >= 78 else "") or (
                    re.sub(r"[^A-Za-z]", "", atom_name)[:2].upper() or "C"
                )
                hetatms.append({
                    "chain": chain, "auth_seq_id": seq_num, "resname": resname,
                    "atom_name": atom_name, "element": element, "xyz": (x, y, z),
                    "is_metal": element in METAL_ELEMENTS or resname in METAL_ELEMENTS,
                })
                pdb_hetatm_lines.append(line)

    ordered_chains: dict[str, list[dict[str, Any]]] = {}
    for ch, res_map in chains.items():
        ordered_chains[ch] = [res_map[k] for k in sorted(res_map)]
    return {
        "format": "mmcif" if is_cif else "pdb",
        "chains": ordered_chains,
        "hetatms": hetatms,
        "pdb_hetatm_lines": pdb_hetatm_lines,
    }


def _format_pdb_atom(
    serial: int,
    record: str,
    atom_name: str,
    resname: str,
    chain: str,
    resseq: int,
    xyz: tuple[float, float, float],
    bfactor: float = 0.0,
    element: str = "",
) -> str:
    aname = f" {atom_name:<3s}" if len(atom_name) < 4 else f"{atom_name[:4]}"
    elem = (element or re.sub(r"[^A-Za-z]", "", atom_name)[:1] or "C").upper()[:2]
    ch = (chain[:1] if chain else "A")
    return (
        f"{record:<6s}{serial:5d} {aname:4s} {resname:>3s} {ch:1s}{resseq:4d}    "
        f"{xyz[0]:8.3f}{xyz[1]:8.3f}{xyz[2]:8.3f}{1.00:6.2f}{bfactor:6.2f}          {elem:>2s}"
    )


def build_normalized_backbone_pdb(
    chain_residues: Sequence[Mapping[str, Any]],
    *,
    include_all_atoms: bool = False,
    hetatms: Sequence[Mapping[str, Any]] = (),
    target_chain: str = "A",
) -> bytes:
    """Emit a deterministic 1-indexed contiguous PDB (backbone-only or full-atom+HETATM)."""
    lines: list[str] = []
    serial = 1
    for idx, res in enumerate(chain_residues, start=1):
        atoms = res["atoms"]
        bfactors = res.get("bfactors", {})
        if not BACKBONE_ATOMS <= set(atoms):
            raise ValueError(
                f"Structure residue auth_seq_id={res['auth_seq_id']} ({res['resname']}) "
                f"is missing required backbone atoms {sorted(BACKBONE_ATOMS - set(atoms))}."
            )
        atom_order = ("N", "CA", "C", "O") if not include_all_atoms else (
            "N", "CA", "C", "O", *[a for a in sorted(atoms) if a not in BACKBONE_ATOMS]
        )
        for aname in atom_order:
            if aname not in atoms:
                continue
            lines.append(_format_pdb_atom(
                serial, "ATOM", aname, res["resname"], target_chain, idx,
                atoms[aname], float(bfactors.get(aname, 0.0)),
            ))
            serial += 1
    lines.append("TER")
    for h in hetatms:
        hchain = h.get("chain") or "Z"
        if hchain == target_chain:
            hchain = "Z"
        lines.append(_format_pdb_atom(
            serial, "HETATM", h["atom_name"], h["resname"], hchain, int(h.get("auth_seq_id", 1)),
            tuple(h["xyz"]), 0.0, str(h.get("element", "")),
        ))
        serial += 1
    lines.append("END")
    return ("\n".join(lines) + "\n").encode("ascii")


def resolve_construct_crosswalk(
    parent_sequence: str,
    chain_residues: Sequence[Mapping[str, Any]],
    crosswalk: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Map 1-based parent_sequence positions to resolved structure residues and 0-based model indices.

    Supported crosswalk forms:
    - None / {}: direct 1-to-1 match (auth_seq_id == parent_pos)
    - {"offset": k} or {"signal_peptide_offset": k}: auth_seq_id == parent_pos + k
      (e.g. if construct drops 20 N-terminal signal-peptide residues so parent pos 21 is auth 1, offset=-20)
    - {"explicit_map": {"461": 441, ...}}: explicit parent_pos -> auth_seq_id mapping
    - {"auto_align": true}: exact ungapped sequence-substring alignment of resolved chain onto parent_sequence
    """
    if not chain_residues:
        raise ValueError("Selected structure chain contains zero canonical amino-acid residues.")
    resolved_by_auth: dict[int, tuple[int, Mapping[str, Any]]] = {}
    for idx, res in enumerate(chain_residues):
        if res["ins_code"]:
            continue
        resolved_by_auth[int(res["auth_seq_id"])] = (idx, res)

    cw = dict(crosswalk or {})
    mode = "direct"
    parent_to_model: dict[int, dict[str, Any]] = {}

    if cw.get("explicit_map"):
        mode = "explicit_map"
        raw_map = cw["explicit_map"]
        if not isinstance(raw_map, Mapping):
            raise ValueError("construct_crosswalk.explicit_map must be an object mapping parent_pos -> auth_seq_id.")
        for k_raw, auth_raw in raw_map.items():
            ppos = int(k_raw)
            auth = int(auth_raw)
            if not 1 <= ppos <= len(parent_sequence):
                raise ValueError(f"construct_crosswalk parent position {ppos} is out of range 1..{len(parent_sequence)}.")
            if auth not in resolved_by_auth:
                raise ValueError(f"construct_crosswalk auth_seq_id {auth} for parent position {ppos} not resolved in structure.")
            midx, res = resolved_by_auth[auth]
            if res["aa"] != parent_sequence[ppos - 1]:
                raise ValueError(
                    f"Construct crosswalk mismatch at parent pos {ppos} ({parent_sequence[ppos - 1]}) "
                    f"vs structure auth_seq_id {auth} ({res['aa']})."
                )
            parent_to_model[ppos] = {"auth_seq_id": auth, "model_index": midx, "aa": res["aa"]}
    elif "offset" in cw or "signal_peptide_offset" in cw:
        mode = "offset"
        offset = int(cw.get("offset", cw.get("signal_peptide_offset", 0)))
        for ppos in range(1, len(parent_sequence) + 1):
            auth = ppos + offset
            if auth in resolved_by_auth:
                midx, res = resolved_by_auth[auth]
                if res["aa"] != parent_sequence[ppos - 1]:
                    raise ValueError(
                        f"Construct offset ({offset}) disagrees at parent pos {ppos} "
                        f"(parent={parent_sequence[ppos - 1]}, structure auth {auth}={res['aa']})."
                    )
                parent_to_model[ppos] = {"auth_seq_id": auth, "model_index": midx, "aa": res["aa"]}
        if not parent_to_model:
            raise ValueError(f"Construct offset ({offset}) matched zero residues in structure.")
    elif cw.get("auto_align"):
        mode = "auto_align"
        struct_seq = "".join(r["aa"] for r in chain_residues)
        matches = [m.start() for m in re.finditer(re.escape(struct_seq), parent_sequence)]
        if len(matches) != 1:
            raise ValueError(
                f"construct_crosswalk.auto_align expected 1 exact match of structure chain ({len(struct_seq)} aa) "
                f"in parent sequence ({len(parent_sequence)} aa), found {len(matches)}."
            )
        start0 = matches[0]
        for midx, res in enumerate(chain_residues):
            ppos = start0 + midx + 1
            parent_to_model[ppos] = {"auth_seq_id": int(res["auth_seq_id"]), "model_index": midx, "aa": res["aa"]}
    else:
        for ppos in range(1, len(parent_sequence) + 1):
            if ppos in resolved_by_auth:
                midx, res = resolved_by_auth[ppos]
                if res["aa"] != parent_sequence[ppos - 1]:
                    raise ValueError(
                        f"Structure residue disagrees with parent sequence at position {ppos} "
                        f"(parent={parent_sequence[ppos - 1]}, structure={res['aa']}). "
                        f"Supply construct_crosswalk (offset / explicit_map / auto_align) if construct numbering differs."
                    )
                parent_to_model[ppos] = {"auth_seq_id": ppos, "model_index": midx, "aa": res["aa"]}
        if not parent_to_model:
            raise ValueError(
                "Direct 1-based numbering matched zero residues in structure. "
                "Supply construct_crosswalk (offset / explicit_map / auto_align)."
            )

    return {
        "mode": mode,
        "crosswalk_spec": cw,
        "n_mapped_residues": len(parent_to_model),
        "parent_to_model": parent_to_model,
    }


def _parse_single_mut_entry(item: Any, default_chain: str) -> dict[str, Any]:
    if isinstance(item, str):
        m = _MUT_TOKEN_RE.match(item.strip())
        if not m:
            raise ValueError(f"Invalid mutation token {item!r}; expected e.g. 'K461E' or 'A:K461E'.")
        return {
            "chain": m.group("chain") or default_chain,
            "pos": int(m.group("pos")),
            "wt": m.group("wt"),
            "mut": m.group("mut"),
        }
    if isinstance(item, Mapping):
        chain = str(item.get("chain") or default_chain)
        pos = item.get("pos", item.get("position"))
        wt = item.get("wt", item.get("wild_type"))
        mut = item.get("mut", item.get("mutant"))
        if type(pos) is not int:
            raise ValueError(f"Mutation position must be an integer, got {pos!r}.")
        return {"chain": chain, "pos": pos, "wt": str(wt).upper(), "mut": str(mut).upper()}
    raise ValueError(f"Unsupported mutation entry {item!r}.")


def canonical_variant_id(mutations: Sequence[Mapping[str, Any]], *, single_chain_id: str | None = None) -> str:
    ordered = sorted(mutations, key=lambda m: (str(m["chain"]), int(m["pos"]), str(m["mut"])))
    chains = {str(m["chain"]) for m in ordered}
    include_chain = len(chains) > 1 or (single_chain_id is not None and chains != {single_chain_id})
    parts = [
        f"{m['chain']}:{m['wt']}{m['pos']}{m['mut']}" if include_chain else f"{m['wt']}{m['pos']}{m['mut']}"
        for m in ordered
    ]
    return "/".join(parts)


def normalize_variants(
    raw_variants: Sequence[Any],
    parent_sequence: str,
    *,
    default_chain: str = "A",
    parent_to_model: Mapping[int, Mapping[str, Any]] | None = None,
    protected_positions: set[int] | None = None,
    allow_catalytic_control: bool = False,
) -> list[dict[str, Any]]:
    """Normalize 1..K mutation rows (or legacy single-site rows), verify WT & reconstruct full sequences."""
    if not isinstance(raw_variants, list) or not raw_variants:
        raise ValueError("Supply at least one non-WT variant row.")
    protected = set(protected_positions or ())
    seen_ids: set[str] = set()
    seen_canonical: set[str] = set()
    normalized: list[dict[str, Any]] = []

    for idx, row in enumerate(raw_variants):
        if isinstance(row, str):
            tokens = [t.strip() for t in re.split(r"[/+,;]+", row.strip()) if t.strip()]
            muts = [_parse_single_mut_entry(t, default_chain) for t in tokens]
            user_id = None
            row_allow_cat = allow_catalytic_control
        elif isinstance(row, Mapping):
            row_allow_cat = bool(row.get("allow_catalytic_control", allow_catalytic_control))
            user_id = row.get("id")
            if "mutations" in row:
                raw_muts = row["mutations"]
                if isinstance(raw_muts, str):
                    raw_muts = [t.strip() for t in re.split(r"[/+,;]+", raw_muts.strip()) if t.strip()]
                if not isinstance(raw_muts, list) or not raw_muts:
                    raise ValueError(f"Variant row #{idx} has empty mutations list.")
                muts = [_parse_single_mut_entry(m, default_chain) for m in raw_muts]
            elif {"position", "wild_type", "mutant"} <= set(row):
                muts = [_parse_single_mut_entry(row, default_chain)]
            else:
                raise ValueError(
                    f"Variant row #{idx} must specify 'mutations' (1..K list) or legacy single-site "
                    f"(position, wild_type, mutant)."
                )
        else:
            raise ValueError(f"Unsupported variant entry at index {idx}: {row!r}.")

        seen_pos: set[tuple[str, int]] = set()
        seq_chars = list(parent_sequence)
        enriched_muts: list[dict[str, Any]] = []
        for m in sorted(muts, key=lambda x: (x["chain"], x["pos"], x["mut"])):
            pos, wt, mut, ch = m["pos"], m["wt"], m["mut"], m["chain"]
            if not 1 <= pos <= len(parent_sequence):
                raise ValueError(
                    f"Mutation {ch}:{wt}{pos}{mut} out of range for parent sequence length {len(parent_sequence)}."
                )
            actual_wt = parent_sequence[pos - 1]
            if wt != actual_wt:
                raise ValueError(
                    f"Wild-type amino-acid mismatch at {ch}:{pos} in variant {user_id or canonical_variant_id(muts)}: "
                    f"declared {wt!r}, parent sequence has {actual_wt!r}."
                )
            if mut not in AMINO_1 or mut == wt:
                raise ValueError(
                    f"Invalid substitution {ch}:{wt}{pos}{mut}: mutant must be a standard amino acid differing from WT."
                )
            if (ch, pos) in seen_pos:
                raise ValueError(f"Duplicate mutated position {ch}:{pos} inside variant {user_id or muts}.")
            seen_pos.add((ch, pos))

            if pos in protected and not row_allow_cat:
                raise ValueError(
                    f"Mutation {ch}:{wt}{pos}{mut} targets protected catalytic residue {pos}. "
                    f"Remove this site or set allow_catalytic_control=true for an explicit catalytic knockout control."
                )

            entry = {"chain": ch, "pos": pos, "wt": wt, "mut": mut}
            if parent_to_model is not None:
                if pos not in parent_to_model:
                    raise ValueError(
                        f"Mutated position {ch}:{pos} ({wt}->{mut}) has no resolved structure backbone under construct_crosswalk."
                    )
                entry["auth_seq_id"] = parent_to_model[pos]["auth_seq_id"]
                entry["model_index"] = parent_to_model[pos]["model_index"]
            enriched_muts.append(entry)
            seq_chars[pos - 1] = mut

        canon_id = canonical_variant_id(enriched_muts, single_chain_id=default_chain)
        vid = str(user_id).strip() if isinstance(user_id, str) and user_id.strip() else canon_id
        if vid == "WT":
            raise ValueError("'WT' is reserved for the unmodified parent reference.")
        if vid in seen_ids:
            raise ValueError(f"Duplicate variant ID {vid!r}.")
        if canon_id in seen_canonical:
            raise ValueError(f"Duplicate canonical mutation set {canon_id!r} (variant ID {vid!r}).")
        seen_ids.add(vid)
        seen_canonical.add(canon_id)

        mut_seq = "".join(seq_chars)
        vrow: dict[str, Any] = {
            "id": vid,
            "canonical_variant_id": canon_id,
            "n_mutations": len(enriched_muts),
            "mutations": enriched_muts,
            "sequence_sha256": sha256_sequence(mut_seq),
            "sequence": mut_seq,
        }
        # Preserve legacy single-site convenience fields when n_mutations == 1
        if len(enriched_muts) == 1:
            m0 = enriched_muts[0]
            vrow["position"] = m0["pos"]
            vrow["wild_type"] = m0["wt"]
            vrow["mutant"] = m0["mut"]
            if "model_index" in m0:
                vrow["model_index"] = m0["model_index"]
        normalized.append(vrow)

    return normalized


def _residue_rep_coord(res: Mapping[str, Any]) -> tuple[float, float, float] | None:
    atoms = res.get("atoms", {})
    if "CB" in atoms:
        return tuple(atoms["CB"])
    if "CA" in atoms:
        return tuple(atoms["CA"])
    return None


def _euclidean(a: Sequence[float], b: Sequence[float]) -> float:
    return math.sqrt(sum((float(x) - float(y)) ** 2 for x, y in zip(a, b)))


def detect_epistasis_groups(
    variants: Sequence[Mapping[str, Any]],
    *,
    chain_residues: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Detect all complete {WT, A, B, AB} combinatorial quads (and higher-order groups with full singles)."""
    singles_by_key: dict[tuple[str, int, str], Mapping[str, Any]] = {}
    for v in variants:
        if v["n_mutations"] == 1:
            m0 = v["mutations"][0]
            singles_by_key[(m0["chain"], m0["pos"], m0["mut"])] = v

    groups: list[dict[str, Any]] = []
    for v in variants:
        if v["n_mutations"] < 2:
            continue
        comp_keys = [(m["chain"], m["pos"], m["mut"]) for m in v["mutations"]]
        if not all(k in singles_by_key for k in comp_keys):
            groups.append({
                "group_id": f"combo:{v['canonical_variant_id']}",
                "order": v["n_mutations"],
                "combined_id": v["id"],
                "combined_canonical_id": v["canonical_variant_id"],
                "component_single_ids": [singles_by_key[k]["id"] for k in comp_keys if k in singles_by_key],
                "missing_component_singles": [
                    f"{k[0]}:{m['wt']}{k[1]}{k[2]}"
                    for k, m in zip(comp_keys, v["mutations"])
                    if k not in singles_by_key
                ],
                "complete_quad": False,
                "min_pair_distance_angstrom": None,
                "spatial_proximity_class": "unknown",
            })
            continue

        comp_rows = [singles_by_key[k] for k in comp_keys]
        min_dist: float | None = None
        pair_dists: list[dict[str, Any]] = []
        if chain_residues is not None:
            coords = []
            for m in v["mutations"]:
                midx = m.get("model_index")
                if midx is not None and 0 <= midx < len(chain_residues):
                    c = _residue_rep_coord(chain_residues[midx])
                    coords.append((m, c))
            for i in range(len(coords)):
                for j in range(i + 1, len(coords)):
                    mi, ci = coords[i]
                    mj, cj = coords[j]
                    if ci is not None and cj is not None:
                        d = round(_euclidean(ci, cj), 3)
                        pair_dists.append({
                            "site_a": f"{mi['wt']}{mi['pos']}{mi['mut']}",
                            "site_b": f"{mj['wt']}{mj['pos']}{mj['mut']}",
                            "distance_angstrom": d,
                        })
                        min_dist = d if min_dist is None else min(min_dist, d)

        if min_dist is None:
            prox = "unknown"
        elif min_dist < 6.0:
            prox = "direct_contact"
        elif min_dist < 12.0:
            prox = "nearby_coupled"
        else:
            prox = "distal"

        groups.append({
            "group_id": f"quad:{v['canonical_variant_id']}" if v["n_mutations"] == 2 else f"combo:{v['canonical_variant_id']}",
            "order": v["n_mutations"],
            "wt_id": "WT",
            "combined_id": v["id"],
            "combined_canonical_id": v["canonical_variant_id"],
            "component_single_ids": [r["id"] for r in comp_rows],
            "component_canonical_ids": [r["canonical_variant_id"] for r in comp_rows],
            "complete_quad": v["n_mutations"] == 2,
            "complete_all_singles": True,
            "min_pair_distance_angstrom": min_dist,
            "pair_distances": pair_dists,
            "spatial_proximity_class": prox,
        })
    return groups


def validate_generic_assay(assay: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an arbitrary enzyme assay (any parent, any substrate SMILES, any reaction direction)."""
    if not isinstance(assay, Mapping):
        raise ValueError("Assay attachment must be a JSON object.")
    schema = assay.get("schema")
    if schema not in ("gx.enzyme_assay/2", "gx.glycosidase_activity_assay/1"):
        raise ValueError(f"Unsupported assay schema {schema!r}; expected gx.enzyme_assay/2.")
    smiles = str(assay.get("substrate_smiles") or assay.get("smiles") or "").strip()
    if not smiles:
        raise ValueError("Assay must declare non-empty substrate_smiles.")
    temp = assay.get("temperature_c")
    ph = assay.get("ph")
    dur = assay.get("duration_minutes")
    for k, val in (("temperature_c", temp), ("ph", ph), ("duration_minutes", dur)):
        if type(val) not in (int, float) or not math.isfinite(val):
            raise ValueError(f"Assay requires finite numeric {k}, got {val!r}.")
    if temp <= -273.15 or not (0.0 <= ph <= 14.0) or dur <= 0:
        raise ValueError("Assay temperature_c, ph, or duration_minutes is outside physical bounds.")
    out = {
        "schema": "gx.enzyme_assay/2",
        "parent_id": str(assay.get("parent_id") or "").strip(),
        "substrate_id": str(assay.get("substrate_id") or assay.get("substrate_inchikey") or assay.get("substrate_name") or "custom_substrate").strip(),
        "substrate_name": str(assay.get("substrate_name") or assay.get("substrate_id") or "custom_substrate").strip(),
        "substrate_smiles": smiles,
        "substrate_inchikey": str(assay.get("substrate_inchikey") or assay.get("inchikey") or "").strip() or None,
        "reaction_smiles": str(assay.get("reaction_smiles") or "").strip() or None,
        "reaction_direction": str(assay.get("reaction_direction") or "forward").strip(),
        "kcat_reactant_smiles": str(assay.get("kcat_reactant_smiles") or "").strip() or None,
        "temperature_c": float(temp),
        "ph": float(ph),
        "duration_minutes": float(dur),
        "target_stage": str(assay.get("target_stage") or "").strip() or None,
    }
    return out


def load_panel_and_verify_sequences(panel_path: Path | str) -> tuple[dict[str, Any], dict[str, str]]:
    """Load gx.enzyme_variant_panel/2 and re-verify every variant's reconstructed sequence SHA-256."""
    raw = Path(panel_path).read_bytes()
    doc = json.loads(raw)
    if not isinstance(doc, dict) or doc.get("schema") != "gx.enzyme_variant_panel/2":
        raise ValueError(f"Expected gx.enzyme_variant_panel/2 panel, got {doc.get('schema')!r}.")
    parent_seq = validate_sequence(doc["parent_sequence"], "parent_sequence")
    parent_sha = sha256_sequence(parent_seq)
    if doc.get("parent_sequence_sha256") != parent_sha:
        raise ValueError(
            f"Panel parent_sequence_sha256 mismatch: declared {doc.get('parent_sequence_sha256')}, "
            f"actual {parent_sha}."
        )
    sequences: dict[str, str] = {"WT": parent_seq}
    for row in doc.get("variants") or ():
        vid = row["id"]
        seq_chars = list(parent_seq)
        for m in row["mutations"]:
            pos = int(m["pos"])
            if parent_seq[pos - 1] != m["wt"]:
                raise ValueError(f"Panel mutation WT mismatch at {pos} in {vid}.")
            seq_chars[pos - 1] = m["mut"]
        rebuilt = "".join(seq_chars)
        rebuilt_sha = sha256_sequence(rebuilt)
        if row.get("sequence_sha256") != rebuilt_sha:
            raise ValueError(
                f"Variant {vid} sequence_sha256 mismatch: declared {row.get('sequence_sha256')}, rebuilt {rebuilt_sha}."
            )
        sequences[vid] = rebuilt
    doc = dict(doc)
    doc["panel_sha256"] = sha256_bytes(raw)
    return doc, sequences
