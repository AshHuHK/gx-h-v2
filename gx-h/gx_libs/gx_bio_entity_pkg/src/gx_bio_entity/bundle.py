"""Gemmi 0.7.5-native molecular instance parsing into immutable EntityBundle objects.

Every polymer subchain and every individual non-polymer ligand residue gets its own
canonical MolecularInstance with exact heavy-atom coordinates:
  - Polymer subchains under the same author chain (e.g. auth B -> subchains P and Q)
    are NEVER concatenated.
  - Multiple ligands on the same author chain (e.g. ATP + GOL on auth B) are NEVER merged.
  - Solvent / waters (HOH/WAT/DOD) are separated and NEVER enter polymer or ligand coords.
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


def _classify_residue(res: gemmi.Residue) -> tuple[str, str]:
    """Return `(polymer_type, one_letter)` from actual residue chemistry."""
    name = res.name.strip().upper()
    if name in _DNA_BASE_COMPS:
        return "dna", _DNA_ONE_LETTER.get(name, "N")
    if name in _RNA_BASE_COMPS:
        has_o2 = any(a.name.strip() in ("O2'", "O2*") for a in res)
        has_c2 = any(a.name.strip() in ("C2'", "C2*") for a in res)
        # Standard A/C/G/U (without 'D' prefix) is RNA unless explicitly deoxyribose with C2' and no O2' and name not U
        if name == "U" or name.startswith("R") or has_o2 or not has_c2:
            return "rna", _RNA_ONE_LETTER.get(name, "N")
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
    # Fallback by backbone atom signature (handles modified amino acids / nucleotides)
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

    @property
    def length(self) -> int:
        return len(self.residue_ids)

    def element_formula_dict(self) -> dict[str, int]:
        return dict(self.element_counts)


@dataclass(frozen=True)
class EntityBundle:
    """Parsed structural file exposing every polymer subchain and ligand instance distinctly."""

    path: str
    format: str  # "cif" | "pdb"
    sha256: str
    instances: tuple[MolecularInstance, ...]
    water_count: int
    non_finite_atom_count: int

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


def _extract_polymer_instance(
    model_name: str,
    auth_asym_id: str,
    label_asym_id: str,
    residues: list[gemmi.Residue],
) -> MolecularInstance:
    type_votes: dict[str, int] = {}
    seq_chars: list[str] = []
    res_ids: list[tuple[int, str, str]] = []
    coords: list[tuple[float, float, float]] = []
    non_finite = 0
    el_counts: dict[str, int] = {}
    bb_ok = 0
    sc_ok = 0

    for res in residues:
        ptype, ch = _classify_residue(res)
        if ptype != "unknown":
            type_votes[ptype] = type_votes.get(ptype, 0) + 1
        seq_chars.append(ch)
        icode = (res.seqid.icode or "").strip()
        res_ids.append((int(res.seqid.num), icode, res.name.strip().upper()))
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
            if (atom_names_finite - _PROTEIN_BACKBONE_ATOMS) or res.name.strip().upper() == "GLY":
                sc_ok += 1
        elif ptype in ("rna", "dna"):
            if {"C4'", "C3'", "C1'"} <= atom_names_finite or "C4'" in atom_names_finite:
                bb_ok += 1
            if atom_names_finite - _NA_BACKBONE_ATOMS:
                sc_ok += 1

    polymer_type = max(type_votes.items(), key=lambda kv: (kv[1], kv[0]))[0] if type_votes else "unknown"
    arr = np.asarray(coords, dtype=np.float64).reshape((-1, 3)) if coords else np.empty((0, 3), dtype=np.float64)
    arr.setflags(write=False)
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


def parse_structure(path: str | Path) -> EntityBundle:
    """Parse PDB or mmCIF into an immutable EntityBundle via Gemmi 0.7.5."""
    p = Path(path)
    st = gemmi.read_structure(str(p))
    # Preserve any existing mmCIF subchains; assign subchains cleanly for PDB files lacking them.
    if len(st) > 0:
        has_subchains = any(
            bool((res.subchain or "").strip())
            for chain in st[0]
            for res in chain
        )
        if not has_subchains:
            st.setup_entities()
            st.assign_subchains(force=False)
    fmt = "cif" if p.suffix.lower() in (".cif", ".mmcif") else "pdb"
    digest = _sha256_file(p)
    if len(st) == 0:
        return EntityBundle(path=str(p), format=fmt, sha256=digest, instances=(), water_count=0, non_finite_atom_count=0)

    model = st[0]
    model_name = str(getattr(model, "num", 1))
    instances: list[MolecularInstance] = []
    water_count = 0
    total_non_finite = 0

    for chain in model:
        auth_id = chain.name.strip()
        # Separate polymer residues (grouped strictly by subchain / label_asym_id!), ligands, and waters.
        poly_by_subchain: dict[str, list[gemmi.Residue]] = {}
        poly_order: list[str] = []
        ligand_residues: list[gemmi.Residue] = []

        for res in chain:
            cname = res.name.strip().upper()
            if cname in _WATER_COMPS or res.is_water():
                water_count += 1
                total_non_finite += sum(1 for a in res if not _atom_is_finite(a))
                continue
            # Explicit HETATM flag in PDB or non-polymer entity_type in mmCIF distinguishes ligands from polymers.
            is_het = (res.het_flag == "H") or (res.entity_type == gemmi.EntityType.NonPolymer)
            ptype, _ = _classify_residue(res)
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
            else:
                ligand_residues.append(res)

        for sub_id in poly_order:
            inst = _extract_polymer_instance(model_name, auth_id, sub_id, poly_by_subchain[sub_id])
            total_non_finite += inst.non_finite_atom_count
            instances.append(inst)

        for res in ligand_residues:
            inst = _extract_ligand_instance(model_name, auth_id, res)
            total_non_finite += inst.non_finite_atom_count
            instances.append(inst)

    return EntityBundle(
        path=str(p),
        format=fmt,
        sha256=digest,
        instances=tuple(instances),
        water_count=water_count,
        non_finite_atom_count=total_non_finite,
    )
