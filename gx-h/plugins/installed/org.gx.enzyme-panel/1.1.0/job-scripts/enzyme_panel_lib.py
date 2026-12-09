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
import operator
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

AMINO_1: frozenset[str] = frozenset("ACDEFGHIKLMNPQRSTVWY")
BACKBONE_ATOMS: frozenset[str] = frozenset({"N", "CA", "C", "O"})
WATER_RESNAMES: frozenset[str] = frozenset({"HOH", "WAT", "DOD", "H2O"})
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


def structure_view(structure_bytes: bytes, *, filename: str = "", model_id=None):
    """Project one deposited model into panel coordinates and retain its physical residue instances."""
    from collections import defaultdict
    from operator import attrgetter

    import gemmi
    from gx_struct_math import ResidueRecord, parse_structure_text

    parsed = parse_structure_text(structure_bytes.decode("utf-8", errors="replace"), source_path=filename)
    number = model_id or parsed.representative_model_id or next(iter(parsed.models), parsed.model_id)
    model = parsed.select_model(number)
    address = attrgetter("auth_asym_id", "label_asym_id", "auth_seq_id", "label_seq_id", "ins_code", "comp_id")
    instances = {}
    chains = {}
    for chain in model.chains.values():
        residues = []
        for residue in chain.residues:
            instances[address(residue)] = residue
            atoms = {name: atom for name, atom in residue.atoms.items() if atom.located}
            residues.append({
                "chain": residue.auth_asym_id, "label_chain": residue.label_asym_id,
                "auth_seq_id": residue.auth_seq_id, "label_seq_id": residue.label_seq_id,
                "ins_code": residue.ins_code, "resname": residue.comp_id, "aa": residue.one_letter,
                "atoms": {name: atom.coord for name, atom in atoms.items()},
                "bfactors": {name: atom.bfactor for name, atom in atoms.items()},
            })
        chains[chain.chain_id] = residues

    deposits = defaultdict(list)
    hetero = []
    pdb_lines = []
    for atom in model.raw_atoms:
        if atom.group_pdb != "HETATM" or address(atom) in instances or atom.comp_id in WATER_RESNAMES:
            continue
        deposits[address(atom)].append(atom)
        if atom.located:
            hetero.append({
                "chain": atom.auth_asym_id, "label_chain": atom.label_asym_id,
                "auth_seq_id": atom.auth_seq_id, "label_seq_id": atom.label_seq_id,
                "ins_code": atom.ins_code, "altloc": atom.alt_id, "resname": atom.comp_id,
                "atom_name": atom.atom_name, "element": atom.element, "xyz": atom.coord,
                "is_metal": gemmi.Element(atom.element).is_metal,
            })
            if model.format == "pdb":
                pdb_lines.append(_format_pdb_atom(atom.serial, "HETATM", atom.atom_name, atom.comp_id,
                    atom.auth_asym_id, atom.auth_seq_id, atom.coord, atom.bfactor, atom.element,
                    ins_code=atom.ins_code, altloc=atom.alt_id, occupancy=atom.occupancy))
    instances.update((key, ResidueRecord.from_atoms(atoms, entity_type="non-polymer"))
                     for key, atoms in deposits.items())
    return {"format": model.format, "model_id": model.model_id, "chains": chains,
            "hetatms": hetero, "pdb_hetatm_lines": pdb_lines}, instances


def parse_structure_coords(structure_bytes: bytes, *, filename: str = "") -> dict[str, Any]:
    """Coordinate view consumed by the existing panel and sequence-model interfaces."""
    return structure_view(structure_bytes, filename=filename)[0]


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
    *, ins_code: str = "", altloc: str = "", occupancy: float = 1.0,
) -> str:
    aname = f" {atom_name:<3s}" if len(atom_name) < 4 else f"{atom_name[:4]}"
    elem = (element or re.sub(r"[^A-Za-z]", "", atom_name)[:1] or "C").upper()[:2]
    ch = (chain[:1] if chain else "A")
    return (
        f"{record:<6s}{serial:5d} {aname:4s}{altloc:1s}{resname:>3s} {ch:1s}{resseq:4d}{ins_code:1s}   "
        f"{xyz[0]:8.3f}{xyz[1]:8.3f}{xyz[2]:8.3f}{occupancy:6.2f}{bfactor:6.2f}          {elem:>2s}"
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


# The signed observation vocabulary pairs each stage and endpoint with one physical scale.
STAGE_INITIAL_RATE = "initial_rate_kinetics"
STAGE_PREHEAT_RESIDUAL = "post_preheat_residual_activity"
STAGE_CONTINUOUS_RATE = "continuous_reaction_timepoint_rate"
STAGE_CUMULATIVE_YIELD = "cumulative_yield_through_timepoint"

STAGE_ENDPOINT_SPECS = {
    (STAGE_INITIAL_RATE, "kcat"): ("turnover_rate_initial", "s^-1", None),
    (STAGE_INITIAL_RATE, "Km"): ("substrate_affinity_concentration", "mM", None),
    (STAGE_INITIAL_RATE, "kcat_over_Km"): ("catalytic_efficiency_initial", "mM^-1 s^-1", None),
    (STAGE_INITIAL_RATE, "specific_activity"): ("specific_activity_initial", "U/mg", None),
    (STAGE_PREHEAT_RESIDUAL, "residual_activity_pct"): ("post_preheat_residual_ratio", "fraction", "residual_reference"),
    (STAGE_PREHEAT_RESIDUAL, "residual_activity_fraction"): ("post_preheat_residual_ratio", "fraction", "residual_reference"),
    (STAGE_PREHEAT_RESIDUAL, "post_preheat_rate"): ("post_preheat_turnover_rate", "s^-1", None),
    (STAGE_PREHEAT_RESIDUAL, "residual_kcat"): ("post_preheat_turnover_rate", "s^-1", None),
    (STAGE_PREHEAT_RESIDUAL, "residual_specific_activity"): ("post_preheat_specific_activity", "U/mg", None),
    (STAGE_CONTINUOUS_RATE, "kcat"): ("continuous_timepoint_turnover_rate", "s^-1", None),
    (STAGE_CONTINUOUS_RATE, "timepoint_kcat"): ("continuous_timepoint_turnover_rate", "s^-1", None),
    (STAGE_CONTINUOUS_RATE, "rate_at_timepoint"): ("continuous_timepoint_turnover_rate", "s^-1", None),
    (STAGE_CONTINUOUS_RATE, "continuous_rate"): ("continuous_timepoint_turnover_rate", "s^-1", None),
    (STAGE_CONTINUOUS_RATE, "timepoint_specific_activity"): ("continuous_timepoint_specific_activity", "U/mg", None),
    (STAGE_CONTINUOUS_RATE, "relative_timepoint_rate_pct"): ("continuous_timepoint_relative_rate_pct", "fraction", "residual_reference"),
    (STAGE_CUMULATIVE_YIELD, "cumulative_yield_pct"): ("cumulative_conversion_pct", "fraction", "yield_reference"),
    (STAGE_CUMULATIVE_YIELD, "conversion_pct"): ("cumulative_conversion_pct", "fraction", "yield_reference"),
    (STAGE_CUMULATIVE_YIELD, "cumulative_product_mM"): ("cumulative_product_concentration", "mM", None),
    (STAGE_CUMULATIVE_YIELD, "cumulative_product_g_L"): ("cumulative_product_mass_concentration", "g/L", None),
    (STAGE_CUMULATIVE_YIELD, "total_turnover_number"): ("cumulative_turnover_number", "1", None),
}

STAGE_REQUIRED_CONDITIONS = {
    STAGE_INITIAL_RATE: ("substrate_id", "temperature_c", "ph", "duration_minutes"),
    STAGE_PREHEAT_RESIDUAL: (
        "preheat_temperature_c", "preheat_ph", "preheat_duration_minutes",
        "assay_temperature_c", "assay_ph", "assay_substrate_id",
    ),
    STAGE_CONTINUOUS_RATE: ("substrate_id", "temperature_c", "ph", "timepoint_minutes"),
    STAGE_CUMULATIVE_YIELD: ("substrate_id", "temperature_c", "ph", "timepoint_minutes"),
}

# Spellings in released assay documents, with all scaling left to Pint.
UNIT_SPELLINGS = {
    "mol_product/mol_enzyme": "1", "c": "degC", "C": "degC", "°c": "degC", "degc": "degC",
    "k": "K", "l/mol/s": "L/mol/s",
    **{unit + "-1": unit + "^-1" for unit in ("s", "sec", "ms", "min", "h", "hr")},
    **{"/" + unit: "1/" + unit for unit in ("s", "sec", "min", "h")},
    **{f"{concentration}{exponent}{time}{exponent}": f"{concentration}^-1 {time}^-1"
       for concentration in ("M", "mM", "uM") for time in ("s", "min") for exponent in ("-1", "^-1")},
    **{energy + "mol" + exponent: energy + "/mol"
       for energy in ("kcal", "kJ") for exponent in ("-1", "^-1")},
}


def assay_unit(unit):
    if not isinstance(unit, str):
        return None
    text = unit.strip().replace("⁻¹", "^-1").replace("−", "-").replace("·", " ").replace("μ", "u").replace("µ", "u")
    return UNIT_SPELLINGS.get("".join(text.split()).replace("*", ""), text)


def assay_conversion(value, source_unit, target_unit):
    from scientific_units import convert_fraction
    return convert_fraction(value, assay_unit(source_unit), target_unit)


def finite_number(value):
    from scientific_units import numeric_value
    return type(value) in (int, float) and numeric_value(value) is not None


_NONNEGATIVE = (operator.ge, "invalid_value", "Expected a finite nonnegative observation.")
_OBSERVATION_DOMAINS = {"Km": (operator.gt, "invalid_km", "A fitted Km must be positive.")}


def classify_observation(endpoint, raw_value):
    """Keep actual zero, censored observations and failed measurements distinguishable."""
    if raw_value is None:
        return "missing", None, None
    value = raw_value
    if isinstance(raw_value, dict):
        status = str(raw_value.get("status") or "").strip().lower()
        if status == "below_loq":
            return "below_loq", None, dict(raw_value)
        if status in ("fit_failed", "invalid", "unfit", "unfitted"):
            return "invalid", None, {"raw_value": raw_value, "status": status,
                                     "reason": raw_value.get("reason") or status}
        value = raw_value.get("value")
    accepts, code, reason = _OBSERVATION_DOMAINS.get(endpoint, _NONNEGATIVE)
    if not finite_number(value) or not accepts(value, 0):
        return "invalid", None, {"raw_value": raw_value, "status": code, "reason": reason}
    return "valid", value, None


_CONDITION_METADATA = frozenset((
    "duration_meaning", "measurement_stage", "provenance", "note", "notes", "source", "source_ref", "locator",
    "selection", "description", "substrate_concentration_unit", "residual_reference", "yield_reference",
))
# Inclusive lower bounds in the declared units. pH has no assumed instrumental range.
_CONDITION_DOMAINS = {
    "duration_minutes": 0, "preheat_duration_minutes": 0, "timepoint_minutes": 0,
    "temperature_c": -273.15, "preheat_temperature_c": -273.15, "assay_temperature_c": -273.15,
    "reaction_temperature_c": -273.15,
    "ph": None, "preheat_ph": None, "assay_ph": None, "reaction_ph": None,
}


def comparable_conditions(conditions):
    """Return scientific condition identity and any readings outside their declared domain."""
    from scientific_units import convert_quantity_text
    comparable = {}
    issues = []
    for key, value in conditions.items():
        if key in _CONDITION_METADATA or value is None or value == "":
            continue
        if key == "substrate_concentration" or key.startswith("substrate_concentration_"):
            unit = conditions.get("substrate_concentration_unit")
            if key.startswith("substrate_concentration_"):
                unit = unit or key.removeprefix("substrate_concentration_")
            if isinstance(value, dict):
                unit, value = value.get("unit"), value.get("value")
            number = convert_quantity_text(value, "mM") if isinstance(value, str) else None
            if number is None:
                number = assay_conversion(value, unit, "mM")
            if number is None or number < 0:
                issues.append(f"Invalid substrate concentration in {key}: {conditions[key]!r}.")
            else:
                existing = comparable.get("substrate_concentration_mM")
                if existing is not None and existing != float(number):
                    issues.append("Conflicting substrate concentrations.")
                comparable["substrate_concentration_mM"] = float(number)
        else:
            comparable[key] = value
            if key in _CONDITION_DOMAINS:
                lower = _CONDITION_DOMAINS[key]
                if not finite_number(value) or (lower is not None and value < lower):
                    issues.append(f"Invalid {key}: {value!r}.")
    return comparable, issues


def classify_stage_spec(record, *, is_target=False, compact=False):
    """Read the assay's stage and scope once. Compact rows bind conditions by their condition key."""
    conditions = record.get("conditions") if isinstance(record.get("conditions"), dict) else {}
    declared = [x for x in (record.get("measurement_stage"), conditions.get("measurement_stage"), record.get("stage"))
                if x is not None and x != ""]
    stage = declared[0] if declared else (STAGE_INITIAL_RATE if compact else "unverified")
    endpoint, unit = record.get("endpoint"), record.get("unit")
    stage = stage if isinstance(stage, str) else "invalid"
    endpoint = endpoint if isinstance(endpoint, str) else None
    dimension, canonical, ref_key = STAGE_ENDPOINT_SPECS.get((stage, endpoint), (None, None, None))
    if canonical is None and stage == "unverified":
        units = {spec[1] for (_, name), spec in STAGE_ENDPOINT_SPECS.items() if name == endpoint}
        canonical = next(iter(units)) if len(units) == 1 else None
    scope, issues = comparable_conditions(conditions)
    if stage == "unverified":
        issues.append("time_stage_unverified: measurement stage not explicitly declared.")
    elif any(s != stage for s in declared) or stage not in STAGE_REQUIRED_CONDITIONS:
        issues.append("Unknown or conflicting measurement stage declaration.")
        stage = "invalid"
    if dimension is None:
        issues.append(f"Endpoint {endpoint!r} is not defined for {stage!r}.")
    ref_key = ref_key or next((k for k in ("residual_reference", "yield_reference")
                               if record.get(k) or conditions.get(k)), None)
    ref = (record.get(ref_key) or conditions.get(ref_key)) if ref_key else None
    if ref_key and not (isinstance(ref, str) and ref.strip()):
        issues.append(f"Missing required {ref_key}.")
    if not compact:
        for key in STAGE_REQUIRED_CONDITIONS.get(stage, ()):
            if key not in scope:
                issues.append(f"Missing required stage condition {key!r}.")
        prov = record.get("provenance") if is_target else None
        if not ((isinstance(record.get("source"), str) and record["source"].strip())
                or (isinstance(prov, dict) and any(prov.get(k) for k in ("source", "goal_ref", "declared_by")))):
            issues.append("Missing target provenance/source." if is_target else "Missing measured source provenance.")
    unit_issues = []
    if canonical is not None and assay_conversion(1, unit, canonical) is None:
        unit_issues.append(f"Unit {unit!r} is incompatible with {endpoint!r} ({canonical}).")
    return {"measurement_stage": stage, "stage_verified": not (issues or unit_issues),
            "scope_issues": issues, "unit_verified": canonical is not None and not unit_issues,
            "stage_source": ("explicit_measurement_stage" if declared else
                             "method_default" if compact else "missing_stage_declaration"),
            "endpoint": endpoint, "dimension": dimension, "unit": unit, "canonical_unit": canonical, "conditions": scope,
            "reference_key": ref_key, "reference_value": ref, "issues": issues + unit_issues}


def source_row(record, *, paired=False):
    """Resolve an original row or assay measurement ID, never a document or a numeric value alone."""
    source = record.get("source_ref") or record.get("source")
    loc = next((record.get(k) for k in ("source_row_id", "row_id", "source_row", "locator")
                if record.get(k) is not None and record.get(k) != ""), None)
    key = record.get("measurement_id") or record.get("replicate_id")
    if paired:
        source = record.get("wt_source_ref") or source
        loc = record.get("wt_row_id", loc)
        key = record.get("wt_measurement_id") or key
    if isinstance(source, str) and "#" in source and loc is None:
        source, loc = source.split("#", 1)
    return {k: v for k, v in (("source_ref", source), ("row_id", loc), ("measurement_id", key))
            if v is not None and v != ""}


def normalize_assay_value(endpoint, raw, unit, canonical):
    """Preserve the absolute reading and compute its declared canonical magnitude once."""
    kind, value, detail = classify_observation(endpoint, raw)
    if kind != "valid":
        return kind, None, None, detail
    converted = assay_conversion(value, unit, canonical)
    if converted is None:
        return "invalid", None, None, {"raw_value": raw, "unit": unit, "status": "unverified_unit",
                                      "reason": f"No established conversion to {canonical!r} for {endpoint!r}."}
    return "valid", value, float(converted), None
