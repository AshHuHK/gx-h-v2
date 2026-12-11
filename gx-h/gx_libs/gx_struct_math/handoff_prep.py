"""Shared model-input projection, hotspot mapping, output restoration, and fold-request serialization.

Pure stdlib + Gemmi (zero gx_core imports), shared by plugins and verification so:
  1. Model inputs, hotspot mapping, output restoration, and settlement use ONE residue/chain map
     built from GX's `ParsedStructure`, `TargetChainMap`, site-level `MODRES` / `_pdbx_struct_mod_residue`,
     and local CCD `_chem_comp.mon_nstd_parent_comp_id`.
  2. Parent projection (e.g. `MSE -> MET`) applies ONLY to temporary model-input copies and retains
     ONLY `(atom_name, element)` pairs matching the parent CCD component (never relabeling Se as S,
     and never mutating original coordinates or non-canonical chemistry globally).
  3. Orthogonal fold-request serializers (AF3, Protenix) share ONE complete required chain manifest,
     honor each backend's real native format (including `X -> UNK/N/DN` and Protenix explicit `"id"`),
     and never silently drop a required chain.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

import gemmi

from .parser import (
    L_AA_3TO1,
    ChainRecord,
    ParsedStructure,
    ResidueRecord,
    ccd_component_parent,
    ccd_polymer_heavy_atoms,
    target_chain_roles,
)
from .residue_resolver import (
    TargetChainMap,
    build_target_chain_map,
    normalize_ins_code,
    parse_residue_token,
)

CANONICAL_PEPTIDE_20 = frozenset(k for k in L_AA_3TO1 if k not in ("MSE", "SEC", "PYL"))
CANONICAL_RNA_4 = frozenset({"A", "C", "G", "U"})
CANONICAL_DNA_4 = frozenset({"DA", "DC", "DG", "DT"})

# Exact native alphabets verified against station AF3 (`folding_input.py`) and Protenix (`json_parser.py`).
_AF3_PROTEIN_RE = re.compile(r"^[A-Z]+$")
_AF3_NA_RE = re.compile(r"^[A-Z]+$")
_PROTENIX_PROTEIN_ALPHABET = frozenset("ACDEFGHIKLMNPQRSTVWYX")
_PROTENIX_RNA_ALPHABET = frozenset("ACGUXIN")
_PROTENIX_DNA_ALPHABET = frozenset("ACGTXINU")


@dataclass(frozen=True)
class ProjectedSite:
    model_index: int  # 1-based contiguous index in temporary model input
    source_chain_id: str
    auth_seq_id: int
    ins_code: str
    label_seq_id: int
    orig_comp_id: str
    model_comp_id: str
    one_letter: str
    projected_to_parent: bool = False
    projection_source: str | None = None
    kept_atoms: tuple[str, ...] = ()
    omitted_atoms: tuple[str, ...] = ()

    @property
    def auth_key(self) -> tuple[int, str]:
        return (self.auth_seq_id, self.ins_code)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_index": self.model_index,
            "source_chain_id": self.source_chain_id,
            "auth_seq_id": self.auth_seq_id,
            "ins_code": self.ins_code,
            "label_seq_id": self.label_seq_id,
            "orig_comp_id": self.orig_comp_id,
            "model_comp_id": self.model_comp_id,
            "one_letter": self.one_letter,
            "projected_to_parent": self.projected_to_parent,
            "projection_source": self.projection_source,
            "kept_atoms": list(self.kept_atoms),
            "omitted_atoms": list(self.omitted_atoms),
        }


@dataclass
class CanonicalModelInput:
    source_chain_id: str
    model_chain_id: str
    polymer_type: str
    sites: list[ProjectedSite]
    target_map: TargetChainMap
    observed_sequence: str
    declared_length: int | None
    model_pdb_text: str
    projected_residues: list[dict[str, Any]] = field(default_factory=list)

    @property
    def observed_length(self) -> int:
        return len(self.sites)

    def site_by_auth(self, auth_seq_id: int, ins_code: str = "") -> ProjectedSite | None:
        key = (int(auth_seq_id), normalize_ins_code(ins_code))
        for site in self.sites:
            if site.auth_key == key:
                return site
        return None

    def site_by_model_index(self, model_index: int) -> ProjectedSite | None:
        if 1 <= model_index <= len(self.sites):
            return self.sites[model_index - 1]
        return None

    def write_pdb(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.model_pdb_text, encoding="utf-8")
        return path

    def map_hotspots(
        self,
        raw_hotspots: Sequence[Any],
        *,
        output_chain_letter: str,
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """Resolve structured TargetSpec hotspot dicts or CLI strings through `TargetChainMap`.

        Preserves insertion codes (`A10` vs `A10A`), numbering schemes (`author`/`label`/`uniprot`/`imgt`),
        and chemical identity checks, and refuses wrong-chain or unresolvable sites without guessing.
        """
        mapped_labels: list[str] = []
        records: list[dict[str, Any]] = []
        seen_indices: set[int] = set()

        for raw in raw_hotspots:
            spec_ref: dict[str, Any]
            requested_chain = ""
            if isinstance(raw, Mapping):
                spec_ref = dict(raw)
                requested_chain = str(
                    raw.get("chain") or raw.get("chain_id") or raw.get("auth_asym_id") or ""
                ).strip()
            else:
                tok = str(raw or "").strip()
                if not tok:
                    continue
                if ":" in tok or "_" in tok:
                    sep = ":" if ":" in tok else "_"
                    requested_chain, num_str = tok.split(sep, 1)
                    requested_chain = requested_chain.strip()
                    num_str = num_str.strip()
                else:
                    m = re.match(r"^([A-Za-z]*)(-?\d+[A-Za-z]?)$", tok)
                    if not m:
                        raise ValueError(f"Unsupported hotspot token {tok!r}; expected e.g. 'A10', 'A10A', 'A:10', or '10'")
                    requested_chain, num_str = m.group(1), m.group(2)
                parsed_num = parse_residue_token(num_str)
                if parsed_num is None:
                    raise ValueError(f"Invalid hotspot residue locator {tok!r}")
                num_val, ins_val = parsed_num
                spec_ref = {"number": num_val, "scheme": "author"}
                if ins_val:
                    spec_ref["ins_code"] = ins_val
                if requested_chain:
                    spec_ref["chain"] = requested_chain

            if requested_chain and requested_chain != self.source_chain_id:
                raise ValueError(
                    f"Hotspot {raw!r} names chain {requested_chain!r}, which does not match "
                    f"selected target chain {self.source_chain_id!r}"
                )

            resolved, status = self.target_map.resolve_spec_residue(spec_ref)
            if resolved is None or status != "RESOLVED":
                raise ValueError(
                    f"Hotspot {raw!r} could not be resolved on target chain {self.source_chain_id!r}: {status}"
                )

            site = self.site_by_auth(resolved.auth_seq_id, resolved.ins_code)
            if site is None:
                raise ValueError(
                    f"Hotspot {raw!r} resolved to {self.source_chain_id}{resolved.auth_seq_id}{resolved.ins_code}, "
                    f"which has no coordinates in the input structure"
                )
            if site.model_index in seen_indices:
                continue
            seen_indices.add(site.model_index)
            label = f"{output_chain_letter}{site.model_index}"
            mapped_labels.append(label)
            records.append({
                "input_spec": dict(raw) if isinstance(raw, Mapping) else str(raw),
                "source_chain_id": self.source_chain_id,
                "auth_seq_id": site.auth_seq_id,
                "ins_code": site.ins_code,
                "orig_comp_id": site.orig_comp_id,
                "model_comp_id": site.model_comp_id,
                "model_index": site.model_index,
                "model_hotspot_label": label,
            })

        return mapped_labels, records


def _is_canonical_comp(comp_id: str, polymer_class: str) -> bool:
    c = comp_id.upper()
    if polymer_class == "peptide":
        return c in CANONICAL_PEPTIDE_20
    if polymer_class == "rna":
        return c in CANONICAL_RNA_4
    if polymer_class == "dna":
        return c in CANONICAL_DNA_4
    return False


def _resolve_parent_projection(
    parsed: ParsedStructure,
    res: ResidueRecord,
    *,
    ccd_mirror: Path | None = None,
) -> tuple[str, str | None, frozenset[tuple[str, str]] | None]:
    """Return `(target_comp_id, source_label, allowed_heavy_atoms)` using site MODRES and CCD parent."""
    orig = res.comp_id.upper()
    if _is_canonical_comp(orig, res.polymer_class):
        return orig, None, None

    mod_entry = parsed.mod_residues.get((res.auth_asym_id, res.auth_seq_id, res.ins_code))
    mod_parent = str((mod_entry or {}).get("parent_comp_id") or "").strip().upper() or None
    ccd_parent, ccd_parent_atoms = ccd_component_parent(orig, mirror=ccd_mirror)

    chosen_parent: str | None = None
    source: str | None = None
    if mod_parent and _is_canonical_comp(mod_parent, res.polymer_class):
        chosen_parent = mod_parent
        source = "modres+ccd" if ccd_parent == mod_parent else "modres"
    elif ccd_parent and _is_canonical_comp(ccd_parent, res.polymer_class):
        chosen_parent = ccd_parent
        source = "ccd"

    if not chosen_parent:
        return orig, None, None

    parent_atoms = (
        ccd_parent_atoms
        if chosen_parent == ccd_parent and ccd_parent_atoms is not None
        else ccd_polymer_heavy_atoms(chosen_parent, mirror=ccd_mirror)
    )
    return chosen_parent, source, parent_atoms


def project_chain_for_canonical_model(
    parsed: ParsedStructure,
    *,
    target_chain: str | None = None,
    target_spec: Mapping[str, Any] | None = None,
    model_chain_id: str = "A",
    allow_parent_projection: bool = True,
    ccd_mirror: Path | None = None,
) -> CanonicalModelInput:
    """Build a contiguous canonical-residue model input copy while preserving 1-to-1 source site identity.

    - Selects the receptor chain via explicit `target_chain`, `target_chain_roles(target_spec)`, or
      the longest peptide chain.
    - Builds GX's `TargetChainMap` so downstream hotspot mapping preserves insertion codes, schemes,
      and chemical identity checks.
    - For modified residues with a canonical parent declared in site `MODRES`/`_pdbx_struct_mod_residue`
      or local CCD `_chem_comp.mon_nstd_parent_comp_id`, projects ONLY on this temporary model-input copy
      and copies ONLY atoms whose `(atom_name, element)` exist in the parent CCD component (so Se in MSE
      is never relabeled as S).
    """
    roles = target_chain_roles(target_spec) if target_spec else {"target_chains": []}
    req_chain = (target_chain or "").strip() or (roles["target_chains"][0] if roles["target_chains"] else "")

    chosen: ChainRecord | None = parsed.chain(req_chain) if req_chain else None
    if chosen is None and req_chain:
        raise ValueError(f"Requested target chain {req_chain!r} not found in structure (available: {sorted(parsed.chains)})")
    if chosen is None:
        peptide_chains = [c for c in parsed.chains.values() if c.is_peptide]
        pool = peptide_chains or list(parsed.chains.values())
        if not pool:
            raise ValueError("Input structure contains no polymer chains")
        chosen = max(pool, key=lambda c: c.length)

    target_map = build_target_chain_map(
        chosen.chain_id,
        target_spec=target_spec,
        reference_structure=parsed,
    )

    out_st = gemmi.Structure()
    model = gemmi.Model("1")
    chain = gemmi.Chain(model_chain_id)
    sites: list[ProjectedSite] = []
    projected_records: list[dict[str, Any]] = []

    for model_idx, res in enumerate(chosen.residues, start=1):
        orig_comp = res.comp_id.upper()
        model_comp = orig_comp
        proj_source: str | None = None
        allowed_atoms: frozenset[tuple[str, str]] | None = None
        if allow_parent_projection:
            model_comp, proj_source, allowed_atoms = _resolve_parent_projection(
                parsed, res, ccd_mirror=ccd_mirror
            )
        projected = (model_comp != orig_comp) and (proj_source is not None)

        g_res = gemmi.Residue()
        g_res.name = model_comp
        g_res.seqid = gemmi.SeqId(model_idx, " ")
        g_res.het_flag = "A" if _is_canonical_comp(model_comp, res.polymer_class) else "H"

        kept: list[str] = []
        omitted: list[str] = []
        for atom in res.atoms.values():
            if not atom.located or atom.is_hydrogen:
                continue
            el = (atom.element or "C").upper()
            if projected and allowed_atoms is not None and (atom.atom_name, el) not in allowed_atoms:
                omitted.append(atom.atom_name)
                continue
            g_atom = gemmi.Atom()
            g_atom.name = atom.atom_name
            g_atom.element = gemmi.Element(el)
            g_atom.pos = gemmi.Position(atom.x, atom.y, atom.z)
            g_atom.occ = atom.occupancy
            g_atom.b_iso = atom.bfactor
            g_res.add_atom(g_atom)
            kept.append(atom.atom_name)

        chain.add_residue(g_res)
        site = ProjectedSite(
            model_index=model_idx,
            source_chain_id=chosen.chain_id,
            auth_seq_id=res.auth_seq_id,
            ins_code=res.ins_code,
            label_seq_id=res.label_seq_id,
            orig_comp_id=orig_comp,
            model_comp_id=model_comp,
            one_letter=res.one_letter,
            projected_to_parent=projected,
            projection_source=proj_source,
            kept_atoms=tuple(sorted(kept)),
            omitted_atoms=tuple(sorted(omitted)),
        )
        sites.append(site)
        if projected:
            projected_records.append(site.to_dict())

    model.add_chain(chain)
    out_st.add_model(model)
    pdb_text = out_st.make_pdb_string()

    declared_len = len(chosen.construct_positions) if chosen.construct_positions else None
    return CanonicalModelInput(
        source_chain_id=chosen.chain_id,
        model_chain_id=model_chain_id,
        polymer_type=chosen.polymer_type,
        sites=sites,
        target_map=target_map,
        observed_sequence=chosen.sequence,
        declared_length=declared_len,
        model_pdb_text=pdb_text,
        projected_residues=projected_records,
    )


def _pick_non_colliding_chain_id(used: set[str], preferred: str | None = None) -> str:
    if preferred and preferred not in used:
        return preferred
    for letter in "BCDEFGHIJKLMNOPQRSTUVWXYZA":
        if letter not in used:
            return letter
    raise ValueError(f"No available single-letter PDB chain ID outside {sorted(used)}")


def restore_designed_complex_pdb(
    raw_pdb_path: Path,
    out_pdb_path: Path,
    *,
    projection: CanonicalModelInput,
    raw_receptor_chain: str,
    raw_binder_chain: str,
    preferred_binder_chain: str | None = None,
    trb_ref_to_hal: Mapping[tuple[str, int], tuple[str, int]] | None = None,
) -> dict[str, Any]:
    """Restore receptor chain ID, original author numbering, and insertion codes in a designed complex PDB.

    Places the receptor back on `projection.source_chain_id` with exact `(auth_seq_id, ins_code)` from
    `projection.sites` and assigns the generated binder to a non-colliding chain ID (e.g. `B` when
    receptor is `A`). Never fabricates missing heavy atoms or relabels predicted sulfur as selenium.
    """
    st = gemmi.read_pdb(str(raw_pdb_path))
    if len(st) == 0:
        raise ValueError(f"Empty model in {raw_pdb_path}")
    raw_model = st[0]

    raw_rec = raw_model.find_chain(raw_receptor_chain)
    raw_bind = raw_model.find_chain(raw_binder_chain)
    if raw_rec is None:
        raise ValueError(f"Raw receptor chain {raw_receptor_chain!r} missing from {raw_pdb_path}")
    if raw_bind is None:
        raise ValueError(f"Raw binder chain {raw_binder_chain!r} missing from {raw_pdb_path}")

    rec_residues = list(raw_rec)
    # Build lookup from raw (chain, resnum) -> ProjectedSite via trb mapping if available, else 1..N
    site_by_raw: dict[tuple[str, int], ProjectedSite] = {}
    if trb_ref_to_hal:
        for site in projection.sites:
            hal = trb_ref_to_hal.get((projection.model_chain_id, site.model_index))
            if hal is not None:
                site_by_raw[(str(hal[0]), int(hal[1]))] = site
    if len(site_by_raw) != len(projection.sites):
        if len(rec_residues) != len(projection.sites):
            raise ValueError(
                f"Receptor residue count mismatch during restoration: raw has {len(rec_residues)}, "
                f"projection has {len(projection.sites)}"
            )
        site_by_raw = {
            (raw_receptor_chain, int(r.seqid.num)): site
            for r, site in zip(rec_residues, projection.sites)
        }

    out_rec_id = projection.source_chain_id
    out_bind_id = _pick_non_colliding_chain_id({out_rec_id}, preferred=preferred_binder_chain)

    out_st = gemmi.Structure()
    out_model = gemmi.Model("1")

    # 1. Restored receptor chain with original chain ID + original author numbering & insertion codes
    out_rec = gemmi.Chain(out_rec_id)
    restored_count = 0
    for r in rec_residues:
        site = site_by_raw.get((raw_receptor_chain, int(r.seqid.num)))
        if site is None:
            raise ValueError(f"Unmapped receptor residue ({raw_receptor_chain}, {r.seqid.num}) in {raw_pdb_path}")
        new_r = r.clone()
        new_r.seqid = gemmi.SeqId(site.auth_seq_id, site.ins_code or " ")
        out_rec.add_residue(new_r)
        restored_count += 1
    out_model.add_chain(out_rec)

    # 2. Generated binder chain on non-colliding chain ID
    out_bind = gemmi.Chain(out_bind_id)
    for idx, r in enumerate(raw_bind, start=1):
        new_r = r.clone()
        new_r.seqid = gemmi.SeqId(idx, " ")
        out_bind.add_residue(new_r)
    out_model.add_chain(out_bind)

    # Preserve any additional chains if present
    used = {out_rec_id, out_bind_id}
    for ch in raw_model:
        if ch.name in (raw_receptor_chain, raw_binder_chain):
            continue
        cid = _pick_non_colliding_chain_id(used, preferred=ch.name)
        used.add(cid)
        cloned = ch.clone()
        cloned.name = cid
        out_model.add_chain(cloned)

    out_st.add_model(out_model)
    out_pdb_path.parent.mkdir(parents=True, exist_ok=True)
    out_st.write_pdb(str(out_pdb_path))

    return {
        "receptor_chain": out_rec_id,
        "binder_chain": out_bind_id,
        "restored_receptor_residues": restored_count,
        "chain_mapping": {
            "receptor_chains": [out_rec_id],
            "binder_chain": out_bind_id,
            "target_chain_map": {projection.source_chain_id: out_rec_id},
        },
        "input_parent_projections": list(projection.projected_residues),
    }


def build_handoff_chain_list(
    parsed: ParsedStructure,
    *,
    receptor_chains: Sequence[str] = (),
    binder_chains: Sequence[str] = (),
    chain_order: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Build ONE complete ordered required-chain manifest directly from a `ParsedStructure`."""
    rec_set = set(receptor_chains)
    bind_set = set(binder_chains)
    order: list[str] = []
    if chain_order:
        for cid in chain_order:
            if cid in parsed.chains and cid not in order:
                order.append(cid)
    for cid in (*receptor_chains, *binder_chains, *sorted(parsed.chains)):
        if cid in parsed.chains and cid not in order:
            order.append(cid)

    manifest: list[dict[str, Any]] = []
    for cid in order:
        ch = parsed.chains[cid]
        role = "receptor" if cid in rec_set else ("binder" if cid in bind_set else "polymer")
        manifest.append({
            "chain_id": ch.chain_id,
            "role": role,
            "polymer_type": ch.polymer_type,
            "sequence": ch.sequence,
            "length": ch.length,
        })
    return manifest


def _safe_request_name(name: str) -> str:
    return "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in str(name)).strip("_") or "design"


def serialize_af3_request(
    *,
    name: str,
    chains: Sequence[Mapping[str, Any]],
    seed: int = 1,
) -> tuple[dict[str, Any] | None, str | None]:
    """Serialize an AlphaFold 3 dialect v1 request from the complete required chain list.

    Honors AF3's native sequence grammar (including `X -> UNK` for proteins and `N/X` for nucleic acids).
    Returns `(None, reason)` if ANY required chain cannot be expressed natively — never silently drops a chain.
    """
    if not chains:
        return None, "empty_chain_list"
    af3_sequences: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for entry in chains:
        cid = str(entry.get("chain_id") or "").strip()
        ptype = str(entry.get("polymer_type") or "").strip().lower()
        seq = str(entry.get("sequence") or "").strip().upper()
        if not cid:
            return None, "missing_chain_id"
        if cid in seen_ids:
            return None, f"duplicate_chain_id:{cid}"
        seen_ids.add(cid)
        if not seq:
            return None, f"empty_sequence:{cid}"
        if ptype in ("peptide", "peptide_l", "protein"):
            if not _AF3_PROTEIN_RE.fullmatch(seq):
                return None, f"af3_invalid_protein_symbols:{cid}"
            af3_sequences.append({
                "protein": {
                    "id": cid,
                    "sequence": seq,
                    "unpairedMsa": "",
                    "pairedMsa": "",
                    "templates": [],
                }
            })
        elif ptype == "rna":
            if not _AF3_NA_RE.fullmatch(seq):
                return None, f"af3_invalid_rna_symbols:{cid}"
            af3_sequences.append({
                "rna": {
                    "id": cid,
                    "sequence": seq,
                    "unpairedMsa": "",
                }
            })
        elif ptype == "dna":
            if not _AF3_NA_RE.fullmatch(seq):
                return None, f"af3_invalid_dna_symbols:{cid}"
            af3_sequences.append({
                "dna": {
                    "id": cid,
                    "sequence": seq,
                }
            })
        else:
            return None, f"af3_unsupported_polymer_type:{cid}:{ptype or 'unknown'}"

    return {
        "name": _safe_request_name(name),
        "dialect": "alphafold3",
        "version": 1,
        "modelSeeds": [int(seed)],
        "sequences": af3_sequences,
    }, None


def serialize_protenix_request(
    *,
    name: str,
    chains: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Serialize a Protenix native request list from the complete required chain list.

    Honors Protenix's native `json_parser.py` residue maps (`X -> UNK/N/DN`) AND writes explicit
    `"id": [chain_id]` per `json_to_feature.py`. Returns `(None, reason)` if ANY required chain cannot
    be expressed natively — never silently drops a chain.
    """
    if not chains:
        return None, "empty_chain_list"
    protenix_sequences: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for entry in chains:
        cid = str(entry.get("chain_id") or "").strip()
        ptype = str(entry.get("polymer_type") or "").strip().lower()
        seq = str(entry.get("sequence") or "").strip().upper()
        if not cid:
            return None, "missing_chain_id"
        if cid in seen_ids:
            return None, f"duplicate_chain_id:{cid}"
        seen_ids.add(cid)
        if not seq:
            return None, f"empty_sequence:{cid}"
        if ptype in ("peptide", "peptide_l", "protein"):
            bad = sorted(set(seq) - _PROTENIX_PROTEIN_ALPHABET)
            if bad:
                return None, f"protenix_unsupported_protein_symbols:{cid}:{''.join(bad)}"
            protenix_sequences.append({
                "proteinChain": {
                    "id": [cid],
                    "sequence": seq,
                    "count": 1,
                }
            })
        elif ptype == "rna":
            bad = sorted(set(seq) - _PROTENIX_RNA_ALPHABET)
            if bad:
                return None, f"protenix_unsupported_rna_symbols:{cid}:{''.join(bad)}"
            protenix_sequences.append({
                "rnaSequence": {
                    "id": [cid],
                    "sequence": seq,
                    "count": 1,
                }
            })
        elif ptype == "dna":
            bad = sorted(set(seq) - _PROTENIX_DNA_ALPHABET)
            if bad:
                return None, f"protenix_unsupported_dna_symbols:{cid}:{''.join(bad)}"
            protenix_sequences.append({
                "dnaSequence": {
                    "id": [cid],
                    "sequence": seq,
                    "count": 1,
                }
            })
        else:
            return None, f"protenix_unsupported_polymer_type:{cid}:{ptype or 'unknown'}"

    return [
        {
            "name": _safe_request_name(name),
            "sequences": protenix_sequences,
        }
    ], None
