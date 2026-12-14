"""Gemmi 0.7.5-native molecular instance parsing into immutable EntityBundle objects.

Every polymer subchain and every individual non-polymer ligand residue gets its own
canonical MolecularInstance with exact heavy-atom coordinates, per-residue Gemmi
tabulated chemistry (`ResidueKind.AA` / `AAD` / `RNA` / `DNA` — zero hardcoded D-AA
dictionaries), altloc-aware topological/chiral key atoms, and structure-level
covalent connections (`gemmi.Structure.connections`: mmCIF `_struct_conn` & PDB `LINK`/`SSBOND`):
  - Polymer subchains under the same author chain (e.g. auth B -> subchains P and Q)
    are NEVER concatenated.
  - Multiple ligands on the same author chain (e.g. ATP + GOL on auth B) are NEVER merged.
  - Solvent / waters (HOH/WAT/DOD) are separated and NEVER enter polymer or ligand coords.
  - Multi-model ensembles honor `_pdbx_nmr_representative.conformer_id`; ensembles without
    an explicit representative expose all models instead of silently assuming model 1.
  - Polymer chemistry (protein / rna / dna) is measured from residue chemistry, never
    overwritten by external declarations.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import gemmi
import numpy as np

_WATER_COMPS = frozenset({"HOH", "WAT", "DOD", "H2O", "OH2", "SOL", "TIP", "TIP3", "SPC"})

_RNA_BASE_COMPS = frozenset({"A", "C", "G", "U", "RA", "RC", "RG", "RU", "ADE", "CYT", "GUA", "URA", "PSU", "I", "N"})
_DNA_BASE_COMPS = frozenset({"DA", "DC", "DG", "DT", "DU", "DI", "DN"})
_RNA_ONE_LETTER = {
    "A": "A", "RA": "A", "ADE": "A",
    "C": "C", "RC": "C", "CYT": "C",
    "G": "G", "RG": "G", "GUA": "G",
    "U": "U", "RU": "U", "URA": "U", "PSU": "U",
    "I": "G", "N": "N",
}
_DNA_ONE_LETTER = {
    "DA": "A", "DC": "C", "DG": "G", "DT": "T", "DU": "U", "DI": "G", "DN": "N",
}
_PROTEIN_BACKBONE_ATOMS = frozenset({"N", "CA", "C", "O"})
_NA_BACKBONE_ATOMS = frozenset({"P", "O5'", "C5'", "C4'", "C3'", "O3'", "C1'"})
_KEY_TOPOLOGY_ATOMS = frozenset({
    "N", "CA", "C", "O", "CB", "OXT",
    "SG", "SD", "NZ", "CG", "CD", "CE",
    "OD1", "OD2", "OE1", "OE2", "ND2", "NE2",
    "OG", "OG1", "OH", "NH1", "NH2", "NE",
})


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _atom_is_hydrogen(atom: gemmi.Atom) -> bool:
    el = atom.element.name.upper() if atom.element else ""
    return el in ("H", "D", "T")


def _atom_is_finite(atom: gemmi.Atom) -> bool:
    p = atom.pos
    return math.isfinite(p.x) and math.isfinite(p.y) and math.isfinite(p.z)


def _resolve_parent_comp_id(comp_id: str, parent_comp_map: Mapping[str, str] | None = None) -> str:
    """Resolve custom dehydrated userCCD codes (e.g. `GX_DAR` via `_chem_comp.mon_nstd_parent_comp_id`)
    to their canonical wwPDB parent CCD code when that parent is a tabulated Gemmi residue."""
    name = comp_id.strip().upper()
    if parent_comp_map and name in parent_comp_map:
        parent = str(parent_comp_map[name]).strip().upper()
        if parent and parent not in (".", "?") and gemmi.find_tabulated_residue(parent).found():
            return parent
    if name.startswith("GX_") and len(name) > 3:
        cand = name[3:]
        if gemmi.find_tabulated_residue(cand).found():
            return cand
    return name


def _extract_parent_comp_map(path: Path, fmt: str) -> dict[str, str]:
    """Read `_chem_comp.mon_nstd_parent_comp_id` mappings from an mmCIF document via Gemmi."""
    if fmt != "cif":
        return {}
    out: dict[str, str] = {}
    try:
        doc = gemmi.cif.read(str(path))
        if len(doc) == 0:
            return out
        tbl = doc[0].find("_chem_comp.", ["id", "mon_nstd_parent_comp_id"])
        for row in tbl:
            cid = gemmi.cif.as_string(row[0]).strip().upper()
            pid = gemmi.cif.as_string(row[1]).strip().upper()
            if cid and pid and pid not in (".", "?") and cid != pid:
                out[cid] = pid
    except Exception:
        return out
    return out


def _classify_residue(
    res: gemmi.Residue,
    parent_comp_map: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Return `(polymer_type, one_letter)` from actual residue chemistry via Gemmi tabulated data."""
    name = _resolve_parent_comp_id(res.name, parent_comp_map)
    if name in _DNA_BASE_COMPS:
        return "dna", _DNA_ONE_LETTER.get(name, "N")
    if name in _RNA_BASE_COMPS:
        return "rna", _RNA_ONE_LETTER.get(name, "N")
    info = gemmi.find_tabulated_residue(name)
    if info.is_amino_acid():
        code = info.one_letter_code.upper()
        return "protein", (code if code.isalpha() else "X")
    if info.is_nucleic_acid():
        has_o2 = any(a.name.strip() in ("O2'", "O2*") for a in res)
        code = info.one_letter_code.upper()
        if info.kind == gemmi.ResidueKind.DNA or (not has_o2 and name.startswith("D")):
            return "dna", (code if code in ("A", "C", "G", "T", "U") else "N")
        return "rna", (code if code in ("A", "C", "G", "U") else "N")
    atom_names = {a.name.strip() for a in res}
    if "CA" in atom_names and ("N" in atom_names or "C" in atom_names):
        return "protein", "X"
    if "C4'" in atom_names or "C3'" in atom_names or "P" in atom_names:
        if "O2'" in atom_names or "O2*" in atom_names:
            return "rna", "N"
        return "dna", "N"
    return "unknown", "X"


def _element_formula(res: gemmi.Residue) -> dict[str, int]:
    """Heavy-atom elemental composition of a residue (excluding hydrogens)."""
    counts: dict[str, int] = {}
    for atom in res:
        if _atom_is_hydrogen(atom):
            continue
        el = atom.element.name.strip().upper()
        if not el or el == "X":
            nm = "".join(ch for ch in atom.name.strip() if ch.isalpha()).upper()
            el = nm[:1] if nm else "X"
        counts[el] = counts.get(el, 0) + 1
    return counts


@dataclass(frozen=True)
class CovalentConnection:
    """Single covalent/structural connection extracted natively from `gemmi.Structure.connections`."""

    name: str
    conn_type: str  # "Covale" | "Disulf" | "MetalC" | "Hydrog" | "Unknown"
    chain1: str
    seq1: int
    ins1: str
    comp1: str
    atom1: str
    chain2: str
    seq2: int
    ins2: str
    comp2: str
    atom2: str


@dataclass(frozen=True)
class ResidueDetail:
    """Per-residue chemical & altloc-aware topological atom record."""

    auth_seq_id: int
    ins_code: str
    label_seq_id: int | None
    comp_id: str
    residue_kind: str  # Gemmi ResidueKind.name: "AA", "AAD", "RNA", "DNA", "ELS", "UNKNOWN", ...
    one_letter: str
    is_d_amino_acid: bool
    is_non_canonical: bool
    # Sorted tuple of (atom_name, tuple_of_(altloc, (x, y, z))) for finite heavy key atoms.
    key_atoms: tuple[tuple[str, tuple[tuple[str, tuple[float, float, float]], ...]], ...]

    def atom_altlocs(self, atom_name: str) -> dict[str, tuple[float, float, float]]:
        target = atom_name.strip().upper()
        for name, entries in self.key_atoms:
            if name == target:
                return {alt: xyz for alt, xyz in entries}
        return {}

    def has_atom(self, atom_name: str) -> bool:
        target = atom_name.strip().upper()
        return any(name == target and len(entries) > 0 for name, entries in self.key_atoms)

    def primary_atom(self, atom_name: str) -> tuple[float, float, float] | None:
        alts = self.atom_altlocs(atom_name)
        if not alts:
            return None
        for pref in ("", "A", "1"):
            if pref in alts:
                return alts[pref]
        return next(iter(alts.values()))


@dataclass(frozen=True)
class MolecularInstance:
    """Single immutable molecular instance (one polymer subchain OR one ligand residue)."""

    instance_key: str
    model_name: str
    auth_asym_id: str
    label_asym_id: str
    entity_kind: str  # "polymer" | "ligand"
    polymer_type: str | None  # "protein" | "rna" | "dna" | None
    sequence: str  # polymer 1-letter sequence, or "" for ligand
    comp_id: str  # primary comp_id (for ligand) or "" for polymer
    seq_num: int | None  # residue auth_seq_id for ligand, or None for polymer
    ins_code: str  # insertion code for ligand, or ""
    residue_ids: tuple[tuple[int, str, str], ...]  # ((auth_seq_id, ins_code, comp_id), ...)
    heavy_coords: np.ndarray  # shape (N, 3), dtype float64, finite heavy atoms ONLY
    heavy_atom_count: int
    non_finite_atom_count: int
    element_counts: tuple[tuple[str, int], ...]  # sorted (ELEMENT, count) for heavy atoms
    valid_backbone_fraction: float | None = None
    valid_sidechain_atom_fraction: float | None = None
    residue_details: tuple[ResidueDetail, ...] = ()
    ca_coords: np.ndarray | None = None

    @property
    def length(self) -> int:
        return len(self.residue_ids)

    @property
    def comp_ids(self) -> tuple[str, ...]:
        return tuple(r[2] for r in self.residue_ids)

    @property
    def has_d_amino_acids(self) -> bool:
        return any(rd.is_d_amino_acid for rd in self.residue_details)

    @property
    def has_non_canonical_residues(self) -> bool:
        return any(rd.is_non_canonical for rd in self.residue_details)

    def element_formula_dict(self) -> dict[str, int]:
        return dict(self.element_counts)


@dataclass(frozen=True)
class EntityBundle:
    """Parsed structural file exposing every polymer subchain, ligand instance, and covalent link."""

    path: str
    format: str  # "cif" | "pdb"
    sha256: str
    instances: tuple[MolecularInstance, ...]
    water_count: int
    non_finite_atom_count: int
    connections: tuple[CovalentConnection, ...] = ()
    model_count: int = 1
    selected_model_name: str = "1"
    model_selection_source: str = "single_model"
    # Populated ONLY when model_count > 1 and no representative model was declared/selected,
    # so topology/chirality checks remain honest across ensembles rather than assuming model 1.
    ensemble_models: tuple[tuple[str, tuple[MolecularInstance, ...]], ...] = ()

    def polymers(self) -> list[MolecularInstance]:
        return [inst for inst in self.instances if inst.entity_kind == "polymer"]

    def ligands(self) -> list[MolecularInstance]:
        return [inst for inst in self.instances if inst.entity_kind == "ligand"]

    def by_label(self, label_asym_id: str) -> list[MolecularInstance]:
        lbl = str(label_asym_id).strip()
        return [inst for inst in self.instances if inst.label_asym_id == lbl]

    def by_auth(self, auth_asym_id: str) -> list[MolecularInstance]:
        cid = str(auth_asym_id).strip()
        return [inst for inst in self.instances if inst.auth_asym_id == cid]


def _build_residue_detail(
    res: gemmi.Residue,
    ptype: str,
    one_letter: str,
    parent_comp_map: Mapping[str, str] | None = None,
) -> ResidueDetail:
    comp_id = _resolve_parent_comp_id(res.name, parent_comp_map)
    info = gemmi.find_tabulated_residue(comp_id)
    rkind = info.kind.name
    is_d_aa = info.kind == gemmi.ResidueKind.AAD
    if ptype == "protein":
        is_non_canon = is_d_aa or (not info.is_standard())
    elif ptype in ("rna", "dna"):
        is_non_canon = not info.is_standard()
    else:
        is_non_canon = False

    key_map: dict[str, dict[str, tuple[float, float, float]]] = {}
    for atom in res:
        if not _atom_is_finite(atom) or _atom_is_hydrogen(atom):
            continue
        aname = atom.name.strip().upper()
        if aname in _KEY_TOPOLOGY_ATOMS:
            alt = (atom.altloc or "").strip()
            if alt == "\x00":
                alt = ""
            # Keep first coordinate per (atom_name, altloc) deterministically
            bucket = key_map.setdefault(aname, {})
            if alt not in bucket:
                bucket[alt] = (float(atom.pos.x), float(atom.pos.y), float(atom.pos.z))

    key_atoms = tuple(
        (aname, tuple(sorted(alts.items(), key=lambda kv: kv[0])))
        for aname, alts in sorted(key_map.items())
    )
    lbl_seq = int(res.label_seq) if isinstance(res.label_seq, int) and res.label_seq > 0 else None
    return ResidueDetail(
        auth_seq_id=int(res.seqid.num),
        ins_code=(res.seqid.icode or "").strip(),
        label_seq_id=lbl_seq,
        comp_id=comp_id,
        residue_kind=rkind,
        one_letter=one_letter,
        is_d_amino_acid=is_d_aa,
        is_non_canonical=is_non_canon,
        key_atoms=key_atoms,
    )


def _extract_polymer_instance(
    model_name: str,
    auth_asym_id: str,
    label_asym_id: str,
    residues: list[gemmi.Residue],
    parent_comp_map: Mapping[str, str] | None = None,
) -> MolecularInstance:
    type_votes: dict[str, int] = {}
    seq_chars: list[str] = []
    res_ids: list[tuple[int, str, str]] = []
    res_details: list[ResidueDetail] = []
    ca_list: list[tuple[float, float, float]] = []
    all_ca_present = True
    coords: list[tuple[float, float, float]] = []
    non_finite = 0
    el_counts: dict[str, int] = {}
    bb_ok = 0
    sc_ok = 0

    for res in residues:
        ptype, ch = _classify_residue(res, parent_comp_map)
        if ptype != "unknown":
            type_votes[ptype] = type_votes.get(ptype, 0) + 1
        seq_chars.append(ch)
        icode = (res.seqid.icode or "").strip()
        comp_id = _resolve_parent_comp_id(res.name, parent_comp_map)
        res_ids.append((int(res.seqid.num), icode, comp_id))
        rdet = _build_residue_detail(res, ptype, ch, parent_comp_map)
        res_details.append(rdet)
        ca_pt = rdet.primary_atom("CA")
        if ca_pt is not None:
            ca_list.append(ca_pt)
        else:
            all_ca_present = False
        atom_names_finite: set[str] = set()
        for atom in res:
            if not _atom_is_finite(atom):
                non_finite += 1
                continue
            if _atom_is_hydrogen(atom):
                continue
            coords.append((float(atom.pos.x), float(atom.pos.y), float(atom.pos.z)))
            aname = atom.name.strip()
            atom_names_finite.add(aname)
            el = atom.element.name.strip().upper() or "X"
            el_counts[el] = el_counts.get(el, 0) + 1
        if ptype == "protein":
            if _PROTEIN_BACKBONE_ATOMS <= atom_names_finite:
                bb_ok += 1
            if (atom_names_finite - _PROTEIN_BACKBONE_ATOMS) or comp_id == "GLY":
                sc_ok += 1
        elif ptype in ("rna", "dna"):
            if {"C4'", "C3'", "C1'"} <= atom_names_finite or "C4'" in atom_names_finite:
                bb_ok += 1
            if atom_names_finite - _NA_BACKBONE_ATOMS:
                sc_ok += 1

    polymer_type = max(type_votes.items(), key=lambda kv: (kv[1], kv[0]))[0] if type_votes else "unknown"
    arr = np.asarray(coords, dtype=np.float64).reshape((-1, 3)) if coords else np.empty((0, 3), dtype=np.float64)
    arr.setflags(write=False)
    ca_arr: np.ndarray | None = None
    if polymer_type == "protein" and all_ca_present and len(ca_list) == len(residues) and ca_list:
        ca_arr = np.asarray(ca_list, dtype=np.float64).reshape((-1, 3))
        ca_arr.setflags(write=False)
    n_res = len(residues)
    inst_key = f"polymer:{model_name}:{auth_asym_id}:{label_asym_id}"
    return MolecularInstance(
        instance_key=inst_key,
        model_name=model_name,
        auth_asym_id=auth_asym_id,
        label_asym_id=label_asym_id,
        entity_kind="polymer",
        polymer_type=polymer_type,
        sequence="".join(seq_chars),
        comp_id="",
        seq_num=None,
        ins_code="",
        residue_ids=tuple(res_ids),
        heavy_coords=arr,
        heavy_atom_count=int(arr.shape[0]),
        non_finite_atom_count=non_finite,
        element_counts=tuple(sorted(el_counts.items())),
        valid_backbone_fraction=(round(bb_ok / n_res, 6) if n_res else None),
        valid_sidechain_atom_fraction=(round(sc_ok / n_res, 6) if n_res else None),
        residue_details=tuple(res_details),
        ca_coords=ca_arr,
    )


def _extract_ligand_instance(
    model_name: str,
    auth_asym_id: str,
    res: gemmi.Residue,
) -> MolecularInstance:
    comp_id = res.name.strip().upper()
    label_asym_id = (res.subchain or "").strip() or f"{auth_asym_id}:{comp_id}:{int(res.seqid.num)}"
    icode = (res.seqid.icode or "").strip()
    seq_num = int(res.seqid.num)
    coords: list[tuple[float, float, float]] = []
    non_finite = 0
    for atom in res:
        if not _atom_is_finite(atom):
            non_finite += 1
            continue
        if _atom_is_hydrogen(atom):
            continue
        coords.append((float(atom.pos.x), float(atom.pos.y), float(atom.pos.z)))
    arr = np.asarray(coords, dtype=np.float64).reshape((-1, 3)) if coords else np.empty((0, 3), dtype=np.float64)
    arr.setflags(write=False)
    el_counts = _element_formula(res)
    inst_key = f"ligand:{model_name}:{auth_asym_id}:{label_asym_id}:{seq_num}{icode}:{comp_id}"
    return MolecularInstance(
        instance_key=inst_key,
        model_name=model_name,
        auth_asym_id=auth_asym_id,
        label_asym_id=label_asym_id,
        entity_kind="ligand",
        polymer_type=None,
        sequence="",
        comp_id=comp_id,
        seq_num=seq_num,
        ins_code=icode,
        residue_ids=((seq_num, icode, comp_id),),
        heavy_coords=arr,
        heavy_atom_count=int(arr.shape[0]),
        non_finite_atom_count=non_finite,
        element_counts=tuple(sorted(el_counts.items())),
    )


def _extract_model_instances(
    model: gemmi.Model,
    *,
    connections: tuple[CovalentConnection, ...] = (),
    parent_comp_map: Mapping[str, str] | None = None,
) -> tuple[tuple[MolecularInstance, ...], int, int]:
    model_name = str(getattr(model, "num", 1))
    instances: list[MolecularInstance] = []
    water_count = 0
    total_non_finite = 0

    # Pre-index intra-chain covalent peptide C-N connections (e.g. AF3 multi-CCD bondedAtomPairs)
    peptide_linked_res: set[tuple[str, int, str]] = set()
    for cn in connections:
        if cn.conn_type in ("Covale", "Disulf") and cn.chain1 == cn.chain2 and {cn.atom1, cn.atom2} == {"C", "N"}:
            peptide_linked_res.add((cn.chain1, cn.seq1, cn.ins1))
            peptide_linked_res.add((cn.chain2, cn.seq2, cn.ins2))

    for chain in model:
        auth_id = chain.name.strip()
        poly_by_subchain: dict[str, list[gemmi.Residue]] = {}
        poly_order: list[str] = []
        het_aa_by_subchain: dict[str, list[gemmi.Residue]] = {}
        ligand_residues: list[gemmi.Residue] = []

        for res in chain:
            cname = res.name.strip().upper()
            if cname in _WATER_COMPS or res.is_water():
                water_count += 1
                total_non_finite += sum(1 for a in res if not _atom_is_finite(a))
                continue
            is_het = (res.het_flag == "H") or (res.entity_type == gemmi.EntityType.NonPolymer)
            ptype, _ = _classify_residue(res, parent_comp_map)
            if not is_het and ptype in ("protein", "rna", "dna"):
                sub_id = (res.subchain or "").strip() or auth_id
                if sub_id not in poly_by_subchain:
                    poly_by_subchain[sub_id] = []
                    poly_order.append(sub_id)
                poly_by_subchain[sub_id].append(res)
            elif res.entity_type == gemmi.EntityType.Polymer and ptype in ("protein", "rna", "dna"):
                sub_id = (res.subchain or "").strip() or auth_id
                if sub_id not in poly_by_subchain:
                    poly_by_subchain[sub_id] = []
                    poly_order.append(sub_id)
                poly_by_subchain[sub_id].append(res)
            elif ptype == "protein" and (
                (auth_id, int(res.seqid.num), (res.seqid.icode or "").strip()) in peptide_linked_res
                or cname.startswith("GX_")
            ):
                # Multi-CCD covalently linked peptide chain (e.g. AF3 HighFold4 userCCD output)
                sub_id = (res.subchain or "").strip() or auth_id
                het_aa_by_subchain.setdefault(sub_id, []).append(res)
            else:
                ligand_residues.append(res)

        for sub_id, hres in het_aa_by_subchain.items():
            if len(hres) >= 2:
                if sub_id not in poly_by_subchain:
                    poly_by_subchain[sub_id] = []
                    poly_order.append(sub_id)
                poly_by_subchain[sub_id].extend(hres)
            else:
                ligand_residues.extend(hres)

        for sub_id in poly_order:
            inst = _extract_polymer_instance(model_name, auth_id, sub_id, poly_by_subchain[sub_id], parent_comp_map)
            total_non_finite += inst.non_finite_atom_count
            instances.append(inst)

        for res in ligand_residues:
            inst = _extract_ligand_instance(model_name, auth_id, res)
            total_non_finite += inst.non_finite_atom_count
            instances.append(inst)

    return tuple(instances), water_count, total_non_finite


def _extract_connections(st: gemmi.Structure) -> tuple[CovalentConnection, ...]:
    out: list[CovalentConnection] = []
    for cn in st.connections:
        p1, p2 = cn.partner1, cn.partner2
        out.append(
            CovalentConnection(
                name=str(cn.name or ""),
                conn_type=cn.type.name if hasattr(cn.type, "name") else str(cn.type),
                chain1=str(p1.chain_name or "").strip(),
                seq1=int(p1.res_id.seqid.num) if p1.res_id.seqid.num is not None else 0,
                ins1=(p1.res_id.seqid.icode or "").strip(),
                comp1=str(p1.res_id.name or "").strip().upper(),
                atom1=str(p1.atom_name or "").strip().upper(),
                chain2=str(p2.chain_name or "").strip(),
                seq2=int(p2.res_id.seqid.num) if p2.res_id.seqid.num is not None else 0,
                ins2=(p2.res_id.seqid.icode or "").strip(),
                comp2=str(p2.res_id.name or "").strip().upper(),
                atom2=str(p2.atom_name or "").strip().upper(),
            )
        )
    return tuple(out)


def _detect_nmr_representative_model(path: Path, fmt: str) -> str | None:
    if fmt != "cif":
        return None
    try:
        doc = gemmi.cif.read(str(path))
        if len(doc) == 0:
            return None
        val = doc[0].find_value("_pdbx_nmr_representative.conformer_id")
        if val is not None:
            cleaned = gemmi.cif.as_string(val).strip()
            if cleaned and cleaned not in (".", "?"):
                return cleaned
    except Exception:
        return None
    return None


def _make_structure_from_cif_block(blk: gemmi.cif.Block) -> gemmi.Structure:
    """Build gemmi.Structure from a CIF block, filling Gemmi-required default `_atom_site` columns if omitted."""
    st = gemmi.make_structure_from_block(blk)
    if len(st) > 0:
        return st
    loop_col = blk.find_loop("_atom_site.id") or blk.find_loop("_atom_site.Cartn_x")
    if not loop_col:
        return st
    loop = loop_col.get_loop()
    n, w = loop.length(), loop.width()
    if n <= 0 or w <= 0:
        return st
    vals = list(loop.values)
    tags = [t.split(".", 1)[1] for t in loop.tags]
    cols = [[vals[i * w + j] for i in range(n)] for j in range(w)]
    changed = False
    for name, default in (("label_alt_id", "."), ("occupancy", "1.00"), ("B_iso_or_equiv", "0.00")):
        if name not in tags:
            tags.append(name)
            cols.append([default] * n)
            changed = True
    if not changed:
        return st
    blk.init_loop("_atom_site.", tags).set_all_values(cols)
    return gemmi.make_structure_from_block(blk)


def _read_gemmi_structure(p: Path) -> gemmi.Structure:
    """Read PDB/mmCIF (including .gz) with gemmi 0.6.x/0.7.x parity on minimal mmCIF atom tables."""
    low_name = p.name.lower()
    is_cif = low_name.endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz"))
    try:
        st = gemmi.read_structure(str(p))
        if len(st) > 0 or not is_cif:
            return st
    except RuntimeError as exc:
        if "no structural models" not in str(exc).lower() or not is_cif:
            raise
    doc = gemmi.cif.read(str(p))
    if len(doc) == 0:
        raise RuntimeError(f"No CIF blocks found in {p}")
    return _make_structure_from_cif_block(doc[0])


def _build_entity_bundle(
    st: gemmi.Structure,
    *,
    path_label: str,
    fmt: str,
    digest: str,
    model_name: str | None = None,
    nmr_rep: str | None = None,
    parent_comp_map: dict[str, str] | None = None,
) -> EntityBundle:
    if len(st) > 0:
        has_subchains = any(
            bool((res.subchain or "").strip())
            for chain in st[0]
            for res in chain
        )
        if not has_subchains:
            st.setup_entities()
            st.assign_subchains(force=False)
    connections = _extract_connections(st)
    n_models = len(st)
    if n_models == 0:
        return EntityBundle(
            path=path_label,
            format=fmt,
            sha256=digest,
            instances=(),
            water_count=0,
            non_finite_atom_count=0,
            connections=connections,
            model_count=0,
            selected_model_name="",
            model_selection_source="empty",
        )

    chosen_model = st[0]
    sel_source = "single_model"
    if n_models > 1:
        if model_name is not None:
            want = str(model_name).strip()
            matched = next((st[i] for i in range(n_models) if str(getattr(st[i], "num", i + 1)) == want), None)
            if matched is not None:
                chosen_model = matched
                sel_source = "explicit_model"
            else:
                sel_source = "ensemble_no_representative"
        else:
            matched = next((st[i] for i in range(n_models) if str(getattr(st[i], "num", i + 1)) == nmr_rep), None) if nmr_rep else None
            if matched is not None:
                chosen_model = matched
                sel_source = "_pdbx_nmr_representative.conformer_id"
            else:
                sel_source = "ensemble_no_representative"

    pcm = parent_comp_map or {}
    instances, water_count, total_non_finite = _extract_model_instances(
        chosen_model,
        connections=connections,
        parent_comp_map=pcm,
    )
    ensemble_models: list[tuple[str, tuple[MolecularInstance, ...]]] = []
    if sel_source == "ensemble_no_representative":
        for i in range(n_models):
            m = st[i]
            m_insts, _, _ = _extract_model_instances(
                m,
                connections=connections,
                parent_comp_map=pcm,
            )
            ensemble_models.append((str(getattr(m, "num", i + 1)), m_insts))

    return EntityBundle(
        path=path_label,
        format=fmt,
        sha256=digest,
        instances=instances,
        water_count=water_count,
        non_finite_atom_count=total_non_finite,
        connections=connections,
        model_count=n_models,
        selected_model_name=str(getattr(chosen_model, "num", 1)),
        model_selection_source=sel_source,
        ensemble_models=tuple(ensemble_models),
    )


def parse_structure_bytes(
    data: bytes,
    *,
    fmt: str = "mmcif",
    model_name: str | None = None,
    source_label: str = "<memory>",
) -> EntityBundle:
    """Parse PDB or mmCIF bytes (including .gz) strictly in memory via Gemmi (zero disk I/O)."""
    f = str(fmt or "mmcif").strip().lower()
    raw = data
    if f.endswith("gz"):
        import gzip
        raw = gzip.decompress(data)
    text = raw.decode("utf-8", errors="replace")
    is_cif = f in ("mmcif", "cif", "mmcif_gz", "cif.gz")
    norm_fmt = "cif" if is_cif else "pdb"
    if is_cif:
        doc = gemmi.cif.read_string(text)
        st = _make_structure_from_cif_block(doc.sole_block())
    else:
        st = gemmi.read_pdb_string(text)
    digest = hashlib.sha256(data).hexdigest()
    return _build_entity_bundle(
        st, path_label=source_label, fmt=norm_fmt, digest=digest, model_name=model_name,
    )


def parse_structure(path: str | Path, *, model_name: str | None = None) -> EntityBundle:
    """Parse PDB or mmCIF (including .gz) into an immutable EntityBundle via Gemmi."""
    p = Path(path)
    st = _read_gemmi_structure(p)
    low_name = p.name.lower()
    fmt = "cif" if (low_name.endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz"))) else "pdb"
    digest = _sha256_file(p)
    nmr_rep = _detect_nmr_representative_model(p, fmt) if len(st) > 1 and model_name is None else None
    parent_comp_map = _extract_parent_comp_map(p, fmt) if len(st) > 0 else {}
    return _build_entity_bundle(
        st,
        path_label=str(p),
        fmt=fmt,
        digest=digest,
        model_name=model_name,
        nmr_rep=nmr_rep,
        parent_comp_map=parent_comp_map,
    )
