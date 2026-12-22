"""GX structural records derived from Gemmi CIF data and deposited PDB coordinates."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from functools import lru_cache
import hashlib
from itertools import product
import math
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

import gemmi

from .lineage import compare_declared_sequence

BACKBONE_ATOMS = frozenset({"N", "CA", "C", "O"})
NUCLEIC_SUGAR_BACKBONE_ATOMS = frozenset({"O5'", "C5'", "C4'", "O4'", "C3'", "O3'", "C2'", "C1'"})
NUCLEIC_PHOSPHATE_ATOMS = frozenset({"P", "OP1", "OP2"})
NUCLEIC_BACKBONE_ATOMS = NUCLEIC_SUGAR_BACKBONE_ATOMS | NUCLEIC_PHOSPHATE_ATOMS | frozenset({"O2'"})
_PEPTIDE_LEAVING_ATOMS = frozenset({"OXT"})
NUCLEIC_LEAVING_ATOMS = frozenset({"OP3"})
HYDROGEN_ELEMENTS = frozenset({"H", "D"})

L_AA_3TO1: dict[str, str] = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "MSE": "M", "SEC": "U", "PYL": "O",
}

D_AA_3TO1: dict[str, str] = {
    "DAL": "A", "DAR": "R", "DSG": "N", "DAS": "D", "DCY": "C",
    "DGN": "Q", "DGL": "E", "DHI": "H", "DIL": "I", "DLE": "L",
    "DLY": "K", "MED": "M", "DPN": "F",
    "DPR": "P", "DSN": "S", "DSE": "S", "DTH": "T", "DTR": "W",
    "DTY": "Y", "DVA": "V",
}

ALL_AA_3TO1: dict[str, str] = {**L_AA_3TO1, **D_AA_3TO1}

# Expected sidechain heavy atom counts for canonical L-AAs, D-AAs, and common CCD residues
# (heavy atoms excluding backbone N, CA, C, O and terminal OXT).
CANONICAL_SIDECHAIN_HEAVY: dict[str, int] = {
    # Standard L-amino acids
    "GLY": 0, "ALA": 1, "SER": 2, "CYS": 2, "VAL": 3, "THR": 3, "PRO": 3,
    "ILE": 4, "LEU": 4, "ASP": 4, "ASN": 4, "MET": 4, "GLU": 5, "GLN": 5,
    "LYS": 5, "HIS": 6, "PHE": 7, "ARG": 7, "TYR": 8, "TRP": 10,
    "MSE": 4, "SEC": 2, "PYL": 13,
    # D-amino acids (PDB CCD)
    "DAL": 1, "DSN": 2, "DSE": 3, "DCY": 2, "DVA": 3, "DTH": 3, "DPR": 3,
    "DIL": 4, "DLE": 4, "DAS": 4, "DSG": 4, "MED": 4, "DGL": 5,
    "DGN": 5, "DLY": 5, "DHI": 6, "DPN": 7, "DAR": 7, "DTY": 8,
    "DTR": 10,
    # Common non-canonical / modified CCD amino acids
    "NLE": 4, "ORN": 4, "DAB": 3, "AIB": 2, "SAR": 1, "HYP": 4,
    "MLY": 7, "M3L": 8, "SEP": 6, "TPO": 7, "PTR": 12, "CSO": 3, "ABA": 2,
}

# Expected nucleobase heavy-atom counts (excluding sugar-phosphate backbone and leaving OP3)
# for the 8 canonical wwPDB RNA/DNA residues when an offline CCD mirror is absent.
CANONICAL_NUCLEOBASE_HEAVY: dict[str, int] = {
    "A": 10, "U": 8, "G": 11, "C": 8,
    "DA": 10, "DT": 9, "DG": 11, "DC": 8,
}

_NON_POLYMER_ENTITY_TYPES = frozenset({"non-polymer", "water"})
_SITE_CCD = Path(__file__).resolve().parents[2] / "var/science-data/ccd-mirror"


@lru_cache(maxsize=512)
def _read_component_info(path, file_revision):
    """Polymer class, one-letter code, non-backbone atoms, digest, parent comp_id, and all polymer heavy atoms from a local CCD CIF."""
    data = path.read_bytes()
    block = gemmi.cif.read_string(data).sole_block()
    kind = gemmi.cif.as_string(block.find_value("_chem_comp.type") or "").upper()
    one_letter = gemmi.cif.as_string(block.find_value("_chem_comp.one_letter_code") or "").strip().upper()
    if one_letter in ("", "?", "."):
        one_letter = None
    raw_parent = gemmi.cif.as_string(block.find_value("_chem_comp.mon_nstd_parent_comp_id") or "").strip().upper()
    parent_comp_id = None
    if raw_parent and raw_parent not in ("?", ".") and "," not in raw_parent and " " not in raw_parent:
        parent_comp_id = raw_parent
    component = gemmi.make_chemcomp_from_block(block)
    if not component.atoms:
        return None, None, None, None, parent_comp_id, None
    if "PEPTIDE" in kind:
        poly_class = "peptide"
        leaving = _PEPTIDE_LEAVING_ATOMS
        excluded = BACKBONE_ATOMS | leaving
    elif "RNA" in kind:
        poly_class = "rna"
        leaving = NUCLEIC_LEAVING_ATOMS
        excluded = NUCLEIC_BACKBONE_ATOMS | leaving
    elif "DNA" in kind:
        poly_class = "dna"
        leaving = NUCLEIC_LEAVING_ATOMS
        excluded = NUCLEIC_BACKBONE_ATOMS | leaving
    else:
        return None, one_letter, None, None, parent_comp_id, None
    polymer_heavy = frozenset((a.id, a.el.name.upper()) for a in component.atoms
                              if not a.is_hydrogen() and a.id not in leaving)
    atoms = frozenset((a.id, a.el.name.upper()) for a in component.atoms
                      if not a.is_hydrogen() and a.id not in excluded)
    return poly_class, one_letter, atoms, hashlib.sha256(data).hexdigest(), parent_comp_id, polymer_heavy


def _read_component_atoms(path, file_revision):
    """The polymer component's non-backbone chemical atoms and digest of the local CCD entry supplying them."""
    _, _, atoms, digest, _, _ = _read_component_info(path, file_revision)
    return atoms, digest


def _ccd_component(code, mirror):
    if code and Path(code).name == code:
        path = mirror / code[0] / code / (code + ".cif")
        try:
            stat = path.stat()
            return _read_component_info(path, (stat.st_mtime_ns, stat.st_size))
        except (OSError, RuntimeError, ValueError):
            pass
    return None, None, None, None, None, None


def _ccd_mirror_root() -> Path:
    return Path(os.environ.get("CCD_MIRROR_PATH") or _SITE_CCD)


def ccd_polymer_heavy_atoms(code: str, *, mirror: Path | None = None) -> frozenset[tuple[str, str]] | None:
    """Return all non-leaving polymer heavy `(atom_name, element)` pairs for `code` from local CCD mirror."""
    m = mirror if mirror is not None else _ccd_mirror_root()
    if m is None or not m.exists():
        return None
    _, _, _, _, _, polymer_heavy = _ccd_component(str(code or "").strip().upper(), m)
    return polymer_heavy


def ccd_component_parent(code: str, *, mirror: Path | None = None) -> tuple[str | None, frozenset[tuple[str, str]] | None]:
    """Return `(parent_comp_id, parent_polymer_heavy_atoms)` from local CCD `_chem_comp.mon_nstd_parent_comp_id`."""
    m = mirror if mirror is not None else _ccd_mirror_root()
    if m is None or not m.exists():
        return None, None
    c = str(code or "").strip().upper()
    _, _, _, _, parent_id, _ = _ccd_component(c, m)
    if not parent_id or parent_id == c:
        return None, None
    return parent_id, ccd_polymer_heavy_atoms(parent_id, mirror=m)


def _sidechain_definition(code, mirror):
    """The bound CCD polymer component's non-backbone chemical sites, with GX's canonical counts offline."""
    _, _, atoms, digest, _, _ = _ccd_component(code, mirror)
    if atoms is not None:
        return len(atoms), atoms, digest
    if code in ALL_AA_3TO1:
        return CANONICAL_SIDECHAIN_HEAVY[code], None, None
    if code in CANONICAL_NUCLEOBASE_HEAVY:
        return CANONICAL_NUCLEOBASE_HEAVY[code], None, None
    return None, None, None


def _residue_polymer_class(comp_id: str, mirror: Path | None = None) -> str:
    """Classify a residue using Gemmi's built-in table first, then local CCD metadata."""
    c = comp_id.upper()
    tab = gemmi.find_tabulated_residue(c)
    if tab.found():
        if tab.is_amino_acid():
            return "peptide"
        if tab.kind == gemmi.ResidueKind.RNA:
            return "rna"
        if tab.kind == gemmi.ResidueKind.DNA:
            return "dna"
    if c in ALL_AA_3TO1:
        return "peptide"
    if mirror is not None:
        poly_class, _, _, _, _, _ = _ccd_component(c, mirror)
        if poly_class:
            return poly_class
    return "unknown"


def _polymer_type_from_entity_poly(raw: str | None) -> str | None:
    low = (raw or "").strip().lower()
    if not low:
        return None
    if "polypeptide(d)" in low:
        return "peptide_d"
    if "polypeptide" in low or "peptide" in low:
        return "peptide_l"
    if "hybrid" in low and "ribonucleotide" in low:
        return "dna_rna_hybrid"
    if "polydeoxyribonucleotide" in low:
        return "dna"
    if "polyribonucleotide" in low:
        return "rna"
    return None


def _polymer_type_from_gemmi(pt: gemmi.PolymerType) -> str | None:
    mapping = {
        gemmi.PolymerType.PeptideL: "peptide_l",
        gemmi.PolymerType.PeptideD: "peptide_d",
        gemmi.PolymerType.Rna: "rna",
        gemmi.PolymerType.Dna: "dna",
        gemmi.PolymerType.DnaRnaHybrid: "dna_rna_hybrid",
    }
    return mapping.get(pt)


def _residue_identity(comp_id: str) -> tuple[str | None, str | None]:
    """Return (one_letter, declared_chirality) using Gemmi's built-in residue table first,
    then GX's CCD-verified amino-acid tables for modified residues Gemmi does not tabulate."""
    c = comp_id.upper()
    if c == "GLY":
        return "G", "ACHIRAL"
    tab = gemmi.find_tabulated_residue(c)
    if tab.found() and tab.is_amino_acid():
        letter = (tab.one_letter_code or "").strip().upper() or ALL_AA_3TO1.get(c)
        if tab.kind == gemmi.ResidueKind.AAD:
            return letter, "D"
        if tab.kind == gemmi.ResidueKind.AA:
            return letter, "L"
    if tab.found() and tab.is_nucleic_acid():
        letter = (tab.one_letter_code or "").strip().upper() or None
        return letter, None
    if c in D_AA_3TO1:
        return D_AA_3TO1[c], "D"
    if c in L_AA_3TO1:
        return L_AA_3TO1[c], "L"
    return None, None


@dataclass(frozen=True)
class AtomRecord:
    serial: int
    atom_name: str
    element: str
    comp_id: str
    auth_asym_id: str
    label_asym_id: str
    auth_seq_id: int
    label_seq_id: int
    ins_code: str
    x: float
    y: float
    z: float
    occupancy: float
    bfactor: float
    group_pdb: str = "ATOM"
    alt_id: str = ""
    label_entity_id: str = ""
    has_explicit_label_seq: bool = False
    auth_atom_id: str = ""
    auth_comp_id: str = ""
    source_entity_type: str = ""

    @property
    def coord(self) -> tuple[float, float, float]:
        return (self.x, self.y, self.z)

    @property
    def located(self) -> bool:
        return all(math.isfinite(c) for c in self.coord)

    @property
    def is_hydrogen(self) -> bool:
        el = self.element.strip().upper()
        if el in HYDROGEN_ELEMENTS:
            return True
        name = self.atom_name.strip().upper()
        return bool(name) and name[0] == "H" and not el

    @property
    def is_backbone(self) -> bool:
        return self.atom_name in BACKBONE_ATOMS

    def is_component_atom(self, identities):
        """Whether this deposit denotes a chemical atom in the given component template."""
        if identities is None:
            return gemmi.Element(self.element).atomic_number > 0
        return (self.atom_name, self.element.upper()) in identities


def _alt_order(alt):
    return (bool(alt), alt != "A", alt)


def _together(choices, others):
    """Whether two placements of `ResidueRecord.heavy_placements` can be deposited together.

    Each placement exists under its local choices. As in the clash counts, two placements coexist unless together they
    give one choice two values, so exclusive alternates of a residue are never together.
    """
    joint = choices | others
    return len({choice for choice, _ in joint}) == len(joint)


@dataclass
class ResidueRecord:
    index: int  # 0-based order within chain
    comp_id: str
    auth_asym_id: str
    label_asym_id: str
    auth_seq_id: int
    label_seq_id: int
    ins_code: str = ""
    atoms: dict[str, AtomRecord] = field(default_factory=dict)
    unplaced_origin_atoms: dict[str, AtomRecord] = field(default_factory=dict)
    occupancy_zero_backbone_atoms: int = 0
    has_oxt: bool = False
    entity_type: str = ""
    sites: dict[tuple[str, str], AtomRecord] = field(default_factory=dict)
    alternatives: dict[tuple[str, str], tuple[AtomRecord, ...]] = field(default_factory=dict)
    polymer_class: str = "peptide"
    backbone_atoms: frozenset[str] = BACKBONE_ATOMS

    @classmethod
    def from_atoms(cls, atoms, *, index=0, entity_type=""):
        """Make the same site and conformation view for a group of raw polymer or HETATM deposits."""
        residue, _ = _deposited_residue(atoms, index=index, entity_type=entity_type)
        return residue

    @property
    def is_non_polymer(self) -> bool:
        return self.entity_type.lower() in _NON_POLYMER_ENTITY_TYPES

    @property
    def is_peptide(self) -> bool:
        return self.polymer_class == "peptide"

    @property
    def is_nucleic_acid(self) -> bool:
        return self.polymer_class in ("rna", "dna")

    def is_backbone_atom(self, atom_name: str) -> bool:
        return atom_name in self.backbone_atoms

    def applicable_placements(self, name: str, alt: str) -> tuple[AtomRecord, ...]:
        """Every deposited placement of this specific atom instance; blank sites are shared."""
        selected = alt
        if not selected:
            selected = min((code for atom, code in (*self.sites, *self.alternatives) if atom == name), key=_alt_order, default="")
        if (name, selected) not in self.alternatives and (name, selected) not in self.sites:
            selected = ""
        if variants := self.alternatives.get((name, selected)):
            return variants
        atom = self.sites.get((name, selected)) or self.applicable_site(name, alt)
        return (atom,) if atom else ()

    def applicable_site(self, name: str, alt: str) -> AtomRecord | None:
        """A common (blank altloc) atom belongs to each explicitly selected conformation."""
        if not alt:
            return self.atoms.get(name)
        if (name, alt) in self.alternatives:
            return None
        return self.sites.get((name, alt)) or self.sites.get((name, ""))

    def coexisting_sites(self, names, *, altloc=""):
        """Yield the requested atoms from one local conformation, retaining missing sites."""
        alts = {alt for _, alt in (*self.sites, *self.alternatives) if alt}
        for alt in ((altloc,) if altloc else sorted(alts) or [""]):
            sites = [self.applicable_placements(name, alt) or (None,) for name in names]
            for group in product(*sites):
                yield alt, group

    def unique_site(self, name):
        """Return a scalar site only when every admissible deposit has the same located coordinates."""
        deposits = {site.coord if site and site.located else None: site
                    for _, (site,) in self.coexisting_sites((name,))}
        return next(iter(deposits.values())) if len(deposits) == 1 and None not in deposits else None

    def partly_placed_names(self):
        """Sites missing coordinates in at least one deposited residue conformation."""
        addresses = self.sites.keys() | self.alternatives.keys()
        alts = {alt for _, alt in addresses if alt}
        incomplete = set()
        names = {name for name, _ in addresses}
        for alt in alts:
            for name in names:
                sites = self.applicable_placements(name, alt)
                if not sites or not all(site.located for site in sites):
                    incomplete.add(name)
        return incomplete

    @property
    def one_letter(self) -> str:
        if self.is_non_polymer:
            return "X"
        letter, _ = _residue_identity(self.comp_id)
        return letter if letter else "X"

    @property
    def declared_chirality(self) -> str | None:
        if self.is_non_polymer:
            return None
        _, chirality = _residue_identity(self.comp_id)
        return chirality

    def heavy_placements(self, domains, *, altloc=""):
        """Yield each deposited heavy atom and the local choices under which it exists."""
        addresses = self.sites.keys() | self.alternatives.keys()
        if not addresses:
            for atom in self.heavy_atoms(altloc=altloc):
                yield atom, frozenset()
            return
        variants = sorted({alt for _, alt in addresses if alt})
        variant_key = (self.auth_asym_id, self.index, "alt")
        if len(variants) > 1 and not altloc:
            domains[variant_key] = variants
        for name in sorted({atom for atom, _ in addresses}):
            # Blank sites are shared unless the selected alternate has its own deposit.
            by_address, branch, branches = {}, variant_key, variants
            for alt in ([altloc] if altloc else variants or [""]):
                address = (name, alt) if (name, alt) in addresses else (name, "")
                if address in addresses:
                    by_address.setdefault(address, []).append(alt)
            if altloc and not by_address:
                # Deposited only under other alternates: each one stays possible, as this atom's own choice.
                branch, branches = (*variant_key, name), [alt for alt in variants if (name, alt) in addresses]
                by_address = {(name, alt): [alt] for alt in branches}
                if len(branches) > 1:
                    domains[branch] = branches
            for address, alts in by_address.items():
                placements = self.applicable_placements(name, address[1])
                positions = {a.coord if a.located else None: a for a in placements}
                choice = (*variant_key[:2], *address)
                if len(positions) > 1:
                    domains[choice] = tuple(positions)
                for coord in sorted(point for point in positions if point is not None):
                    atom = positions[coord]
                    if atom.is_hydrogen:
                        continue
                    conditions = {(choice, coord)} if len(positions) > 1 else set()
                    if branch in domains and len(alts) < len(branches):
                        for active in alts:
                            yield atom, frozenset(conditions | {(branch, active)})
                    else:
                        yield atom, frozenset(conditions)

    def heavy_atoms(self, *, include_backbone: bool = True, include_sidechain: bool = True,
                    altloc: str = "") -> list[AtomRecord]:
        out: list[AtomRecord] = []
        atoms = self.atoms.values()
        if altloc:
            names = dict.fromkeys(name for name, _ in self.sites)
            atoms = (self.applicable_site(name, altloc) for name in names)
        for atom in atoms:
            if atom is None or not atom.located or atom.is_hydrogen:
                continue
            is_bb = self.is_backbone_atom(atom.atom_name)
            if is_bb and not include_backbone:
                continue
            if (not is_bb) and not include_sidechain:
                continue
            out.append(atom)
        return out


def _deposited_residue(atoms, *, index, entity_type):
    """Group a single molecule's deposited coordinates, retaining alternates and scalar-compatible sites."""
    first = atoms[0]
    chain = first.auth_asym_id or first.label_asym_id or "A"
    residue = ResidueRecord(index, first.comp_id, chain, first.label_asym_id or chain,
                            first.auth_seq_id, first.label_seq_id, first.ins_code, entity_type=entity_type)
    deposits = defaultdict(list)
    for atom in atoms:
        deposits[(atom.atom_name, atom.alt_id)].append(atom)
    primary = {}
    for address, group in sorted(deposits.items(), key=lambda entry: (entry[0][0], _alt_order(entry[0][1]))):
        positions = {a.coord if a.located else None for a in group}
        if len(positions) == 1:
            residue.sites[address] = min(group, key=lambda a: a.serial)
        else:
            residue.alternatives[address] = tuple(group)
        name = address[0]
        if name not in primary:
            primary[name] = group
            atom = residue.sites.get(address)
            if atom is not None and atom.located:
                residue.atoms[name] = atom
    residue.has_oxt = bool(primary.get("OXT")) and all(a.located for a in primary["OXT"])
    return residue, primary


@dataclass
class ChainRecord:
    chain_id: str  # auth_asym_id
    label_asym_id: str
    residues: list[ResidueRecord] = field(default_factory=list)
    valid_backbone_atoms: int = 0
    expected_backbone_atoms: int = 0
    valid_backbone_fraction: float = 0.0
    valid_sidechain_heavy_atoms: int = 0
    total_sidechain_heavy_atoms: int = 0
    expected_sidechain_heavy_atoms: int | None = 0
    omitted_sidechain_heavy_atoms: int = 0
    backbone_only_non_gly_residues: int = 0
    origin_unplaced_sidechain_atoms: int = 0
    valid_sidechain_atom_fraction: float | None = None
    occupancy_zero_backbone_atoms: int = 0
    all_atom_assessable: bool = True
    has_non_backbone_sidechains: bool = True
    sidechain_completeness: str = "COMPLETE"
    label_entity_id: str = ""
    entity_type: str = ""
    has_explicit_label_seq: bool = False
    construct_positions: dict[int, str] = field(default_factory=dict)
    construct_length: int | None = None
    unresolved_sidechain_components: tuple[str, ...] = ()
    sidechain_template_sha256: dict[str, str] = field(default_factory=dict)
    unplaced_backbone_sites: bool = False
    polymer_type: str = "peptide_l"

    @property
    def is_peptide(self) -> bool:
        return self.polymer_type in ("peptide_l", "peptide_d", "peptide")

    @property
    def is_nucleic_acid(self) -> bool:
        return self.polymer_type in ("rna", "dna", "dna_rna_hybrid")

    @property
    def backbone_complete(self):
        return self.expected_backbone_atoms > 0 and self.valid_backbone_atoms == self.expected_backbone_atoms and not self.unplaced_backbone_sites

    @property
    def sequence(self) -> str:
        return "".join(r.one_letter for r in self.residues)

    @property
    def comp_ids(self) -> list[str]:
        return [r.comp_id for r in self.residues]

    @property
    def length(self) -> int:
        return len(self.residues)

    def by_auth_seq(self) -> dict[int, ResidueRecord]:
        return {r.auth_seq_id: r for r in self.residues}

    def by_auth_key(self) -> dict[tuple[int, str], ResidueRecord]:
        return {(r.auth_seq_id, r.ins_code): r for r in self.residues}

    def by_label_seq(self) -> dict[int, ResidueRecord]:
        return {r.label_seq_id: r for r in self.residues}

    def numbered_residues(self, *, label):
        return [(r.label_seq_id if label else (r.auth_seq_id, r.ins_code), r) for r in self.residues]


@dataclass(frozen=True)
class StructConnRecord:
    conn_id: str
    conn_type_id: str
    ptnr1_auth_asym_id: str
    ptnr1_label_asym_id: str
    ptnr1_auth_seq_id: int | None
    ptnr1_label_seq_id: int | None
    ptnr1_comp_id: str
    ptnr1_atom_id: str
    ptnr2_auth_asym_id: str
    ptnr2_label_asym_id: str
    ptnr2_auth_seq_id: int | None
    ptnr2_label_seq_id: int | None
    ptnr2_comp_id: str
    ptnr2_atom_id: str
    details: str = ""
    ptnr1_pdb_ins_code: str = ""
    ptnr2_pdb_ins_code: str = ""
    ptnr1_has_pdb_ins_code: bool = False
    ptnr2_has_pdb_ins_code: bool = False
    ptnr1_alt_id: str = ""
    ptnr2_alt_id: str = ""
    ptnr1_symmetry: str | None = None
    ptnr2_symmetry: str | None = None
    # Each partner retains its deposited (label atom, author atom, label component, author component).
    partner_names: tuple[tuple[str, str, str, str], ...] = ()

    @property
    def covalent(self):
        return self.conn_type_id.startswith("covale") or self.conn_type_id == "disulf"

    def resolve_partner(self, side: int, chains):
        """Identify the deposited residue and atom using both namespaces when present."""
        def field(name):
            return getattr(self, f"ptnr{side}_{name}")

        auth_chain, label_chain = field("auth_asym_id"), field("label_asym_id")
        auth, label = field("auth_seq_id"), field("label_seq_id")
        if not (auth_chain or label_chain) or (auth is None and label is None):
            return None
        names = self.partner_names[side - 1] if self.partner_names else (field("atom_id"), "", field("comp_id"), "")
        label_atom, auth_atom, label_comp, auth_comp = names
        alt = field("alt_id")
        matches = []
        for chain in chains:
            for res in chain.residues:
                if (auth_chain not in ("", res.auth_asym_id) or label_chain not in ("", res.label_asym_id)
                        or auth not in (None, res.auth_seq_id) or label not in (None, res.label_seq_id)
                        or label_comp not in ("", res.comp_id)):
                    continue
                if (field("has_pdb_ins_code") or label is None) and field("pdb_ins_code") != res.ins_code:
                    continue
                if auth_atom or auth_comp:
                    placements = (*res.sites.values(), *(a for group in res.alternatives.values() for a in group))
                    atoms = {a.atom_name for a in placements if (not alt or a.alt_id in ("", alt))
                             and label_atom in ("", a.atom_name)
                             and auth_atom in ("", (a.auth_atom_id or a.atom_name).upper())
                             and auth_comp in ("", a.auth_comp_id or res.comp_id)}
                else:
                    atoms = {label_atom} if label_atom else set()
                matches.extend((res, atom) for atom in atoms)
        return matches[0] if len(matches) == 1 else None




@dataclass
class ParsedStructure:
    format: str  # "mmcif" or "pdb"
    chains: dict[str, ChainRecord]
    struct_conns: list[StructConnRecord]
    source_path: str | None = None
    model_id: str = "1"
    occupancy_zero_backbone_atoms_preserved: int = 0
    origin_unplaced_sidechain_atoms_stripped: int = 0

    models: dict[str, ParsedStructure] = field(default_factory=dict)
    crystal_context: bool = False
    symmetry_ops: dict[str, gemmi.Op] = field(default_factory=dict)
    raw_atoms: tuple[AtomRecord, ...] = ()
    deposited_connections: frozenset[StructConnRecord] = frozenset()
    representative_model_id: str | None = None
    mod_residues: dict[tuple[str, int, str], dict[str, str]] = field(default_factory=dict)

    @property
    def has_located_non_water_heavy_atoms(self) -> bool:
        return any(
            a.located and not a.is_hydrogen and a.comp_id.upper() not in ("HOH", "WAT", "DOD")
            for a in self.raw_atoms
        )

    def image_operation(self, code: str | None) -> gemmi.Op | None:
        """Resolve a deposited site-symmetry operator and its unit-cell translation."""
        if code in (None, "."):
            return None if self.crystal_context else gemmi.Op()
        identifier, separator, shift = code.partition("_")
        operation = self.symmetry_ops.get(identifier)
        if operation is None or not separator:
            return operation
        if len(shift) == 3 and shift.isascii() and shift.isdigit():
            return operation.translated([(int(digit) - 5) * operation.DEN for digit in shift])
        return None

    def same_instance(self, conn: StructConnRecord) -> bool | None:
        first = self.image_operation(conn.ptnr1_symmetry)
        second = self.image_operation(conn.ptnr2_symmetry)
        return None if first is None or second is None else first == second

    def select_model(self, number: int | str) -> ParsedStructure:
        key = str(number)
        if key == self.model_id:
            return self
        if key in self.models:
            return self.models[key]
        return replace(self, model_id=key, chains={}, models={}, raw_atoms=(), struct_conns=[],
                       deposited_connections=frozenset(), representative_model_id=None)

    def chain(self, chain_id: str) -> ChainRecord | None:
        if chain_id in self.chains:
            return self.chains[chain_id]
        for ch in self.chains.values():
            if ch.label_asym_id == chain_id:
                return ch
        return None

    def declared_chains(self, names):
        """Resolve declared author/label chain IDs and retain every unresolved name."""
        resolved = set()
        missing = []
        for name in names:
            chain = self.chain(name)
            if chain is None:
                missing.append(name)
            else:
                resolved.add(chain.chain_id)
        return resolved, missing


def target_chain_roles(target_spec):
    """Collect the receptor and design declarations in a TargetSpec, before resolving coordinate aliases."""
    receptors, required, binders, locked = [], [], [], {}
    for entity in (target_spec or {}).get("entities") or ():
        if not isinstance(entity, Mapping):
            continue
        chain = str(entity.get("chain") or "").strip()
        role = str(entity.get("role") or "").lower()
        if chain and role in ("target", "receptor", "scaffold"):
            receptors.append(chain)
            if role in ("target", "receptor"):
                required.append(chain)
                sequence = str(entity.get("sequence") or "").strip()
                if sequence:
                    locked[chain] = sequence
        elif chain and role in ("binder", "design", "designed", "ligand", "ligand_protein"):
            binders.append(chain)
    return dict(target_chains=list(dict.fromkeys(receptors)), required_receptor_chains=list(dict.fromkeys(required)),
                binder_chains=list(dict.fromkeys(binders)),
                locked_receptors=locked)


def resolve_chain_roles(structure, *, receptor_chains=(), binder_chains=(), chain_mapping=None,
                        requested_binder=None, expected_ligand_sequence=None, cyclic=False):
    """Resolve the job's chain bindings in this particular model, in declaration order.

    Return (receptors, unique design chain, unresolved names). The established two-chain
    length convention can identify an otherwise unannotated pair. Spectators do not
    compete with an explicitly declared design or receptor.
    """
    mapping = chain_mapping or {}
    raw_tmap = mapping.get("target_chain_map") or mapping.get("source_to_output_chain")
    target_chain_map = (
        {str(k).strip(): str(v).strip() for k, v in raw_tmap.items() if str(k).strip() and str(v).strip()}
        if isinstance(raw_tmap, Mapping) else {}
    )
    named_receptors = mapping.get("receptor_chains") or mapping.get("locked_receptor_chains") or ()
    if isinstance(named_receptors, str):
        named_receptors = (named_receptors,)
    mapped_ligand = mapping.get("binder_chain") or mapping.get("ligand_chain")
    mapped_binders = mapping.get("binder_chains") or ()
    if isinstance(mapped_binders, str):
        mapped_binders = (mapped_binders,)
    else:
        mapped_binders = tuple(mapped_binders)
    if not mapped_ligand and len(mapped_binders) == 1:
        mapped_ligand = mapped_binders[0]
    mapped_all_binders = tuple(dict.fromkeys((*(mapped_binders), *([mapped_ligand] if mapped_ligand else ()))))
    translated_receptors = tuple(target_chain_map.get(name, name) for name in receptor_chains)
    if named_receptors and (target_chain_map or any(b in receptor_chains and b not in named_receptors for b in mapped_all_binders)):
        receptor_names = tuple(dict.fromkeys((*named_receptors, *(n for n in translated_receptors if n not in mapped_all_binders))))
    else:
        receptor_names = tuple(dict.fromkeys((*named_receptors, *translated_receptors)))
    receptors = tuple(dict.fromkeys(c.chain_id for name in receptor_names if (c := structure.chain(name))))
    binders, _ = structure.declared_chains(binder_chains)
    if requested_binder:
        design_names = (requested_binder,)
    elif mapped_binders and not binder_chains:
        design_names = mapped_binders
    elif mapped_ligand and (not binder_chains or
                            ((c := structure.chain(mapped_ligand)) and c.chain_id in binders)):
        design_names = (mapped_ligand,)
    else:
        design_names = binder_chains
    designs, missing_designs = structure.declared_chains(design_names)
    _, missing_receptors = structure.declared_chains(receptor_names)
    remaining = set(structure.chains).difference(receptors)
    if (expected_ligand_sequence and not requested_binder and len(design_names) == 1 and
            not designs and len(remaining) == 1):
        candidate, = remaining
        relation = compare_declared_sequence(expected_ligand_sequence, structure.chains[candidate].sequence, cyclic=cyclic)
        if relation in ("MATCH", "MATCH_CYCLIC_ROTATION"):
            designs, missing_designs = {candidate}, []
    if requested_binder:
        receptors = tuple(chain for chain in receptors if chain not in designs)
    if not design_names and len(remaining) == 1:
        designs = remaining
    if not receptor_names and len(structure.chains) == 2:
        if not design_names:
            ordered = sorted(structure.chains.values(), key=lambda c: c.length)
            if ordered[0].length != ordered[1].length:
                designs = {ordered[0].chain_id}
        if len(designs) == 1:
            receptors = tuple(c for c in structure.chains if c not in designs)
    ligand = next(iter(designs)) if len(designs) == 1 and designs.isdisjoint(receptors) else None
    return receptors, ligand, tuple(dict.fromkeys((*missing_receptors, *missing_designs)))


def _parse_int(val: str | None, default: int | None = None) -> int | None:
    if val is None or val in (".", "?", ""):
        return default
    try:
        return int(val)
    except ValueError:
        try:
            return int(float(val))
        except ValueError:
            return default


def _parse_float(val: str | None, default: float = 0.0) -> float:
    if val is None or val in (".", "?", ""):
        return default
    try:
        return float(val)
    except ValueError:
        return default


def _clean_str(val: str | None, default: str = "") -> str:
    if val is None or val in (".", "?"):
        return default
    return val.strip()


def _infer_element(atom_name: str, element: str) -> str:
    el = _clean_str(element).upper()
    if el:
        return el
    cleaned = "".join(c for c in atom_name.strip().upper() if c.isalpha())
    if not cleaned:
        return ""
    if cleaned.startswith(("CL", "BR", "SE", "MG", "ZN", "FE", "CA", "NA", "MN", "CU")):
        if atom_name.strip().upper() == "CA":
            return "C"
        return cleaned[:2]
    return cleaned[0]


def _extract_cif_loops(text: str) -> dict[str, tuple[list[str], list[list[str]]]]:
    """Expose deposited categories through Gemmi, preserving unknown and inapplicable tokens."""
    # Legacy callers also supply standalone category fragments.
    first = next((line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")), "")
    if first.lower() == "loop_" or first.startswith("_"):
        text = "data_fragment\n" + text
    doc = gemmi.cif.read_string(text)
    block = doc.sole_block()
    categories = {}
    for prefix in block.get_mmcif_category_names():
        table = block.find_mmcif_category(prefix)
        fields = [name.lower() for name in table.tags]
        categories[prefix.rstrip(".").lower()] = (fields, [
            [v if v in ("?", ".") else gemmi.cif.as_string(v) for v in row] for row in table])
    return categories


def _crystal_operators(loops):
    """Explicit CIF operation IDs take precedence over the declared space-group setting."""
    for prefix, expression in (("_space_group_symop", "operation_xyz"), ("_symmetry_equiv", "pos_as_xyz")):
        if prefix in loops:
            tags, rows = loops[prefix]
            out = {}
            if prefix + ".id" in tags and prefix + "." + expression in tags:
                for row in rows:
                    try:
                        out[row[tags.index(prefix + ".id")]] = gemmi.Op(row[tags.index(prefix + "." + expression)])
                    except (ValueError, RuntimeError):
                        continue
            return out
    for prefix, key in (("_space_group", "name_h-m_alt"), ("_symmetry", "space_group_name_h-m")):
        tags, rows = loops.get(prefix, ((), ()))
        if rows and prefix + "." + key in tags:
            group = gemmi.find_spacegroup_by_name(rows[0][tags.index(prefix + "." + key)])
            if group:
                return {str(i): op for i, op in enumerate(group.operations(), 1)}
    # Standard identity operator when only a coordinate frame is supplied.
    return {"1": gemmi.Op()}


def _finalize_chains(
    raw_atoms: Sequence[AtomRecord],
    *,
    strip_origin_sidechains: bool = True,
    construct_by_label_asym: Mapping[str, dict[int, str]] | None = None,
    construct_by_entity: Mapping[str, dict[int, str]] | None = None,
    entity_by_label_asym: Mapping[str, str] | None = None,
    entity_type_by_id: Mapping[str, str] | None = None,
    entity_poly_type_by_id: Mapping[str, str] | None = None,
    source_polymer_types: Mapping[tuple[str, str], str] | None = None,
    model_num: str = "1",
) -> tuple[dict[str, ChainRecord], int, int]:
    """Build a polymer coordinate view while retaining deposited atom variants on each residue."""
    chain_order: list[str] = []
    chain_label_map: dict[str, str] = {}
    chain_entity_map: dict[str, str] = {}
    chain_has_explicit_label_seq: dict[str, bool] = {}
    res_order: dict[str, list[tuple[int, str, int, str]]] = {}
    res_atoms_raw: dict[tuple[str, tuple[int, str, int, str]], list[AtomRecord]] = {}

    for atom in raw_atoms:
        # Skip solvent/water and standalone non-polymer ions in ATOM/HETATM if clearly water
        if atom.comp_id.upper() in ("HOH", "WAT", "DOD"):
            continue
        cid = atom.auth_asym_id or atom.label_asym_id or "A"
        if cid not in chain_label_map:
            chain_order.append(cid)
            chain_label_map[cid] = atom.label_asym_id or cid
            chain_entity_map[cid] = atom.label_entity_id
            chain_has_explicit_label_seq[cid] = True
            res_order[cid] = []
        elif not chain_entity_map[cid] and atom.label_entity_id:
            chain_entity_map[cid] = atom.label_entity_id
        if not atom.has_explicit_label_seq:
            chain_has_explicit_label_seq[cid] = False
        rkey = (atom.auth_seq_id, atom.ins_code, atom.label_seq_id, atom.comp_id)
        full_key = (cid, rkey)
        if full_key not in res_atoms_raw:
            res_order[cid].append(rkey)
            res_atoms_raw[full_key] = []
        res_atoms_raw[full_key].append(atom)

    chains: dict[str, ChainRecord] = {}
    mirror = Path(os.environ.get("CCD_MIRROR_PATH") or _SITE_CCD)
    definitions = {}
    def definition(code):
        if code not in definitions:
            definitions[code] = _sidechain_definition(code, mirror)
        return definitions[code]
    total_occ0_bb = 0
    total_origin_sc = 0

    for cid in chain_order:
        ordered_keys = list(res_order[cid])
        explicit_label = bool(chain_has_explicit_label_seq.get(cid)) and bool(ordered_keys)
        if explicit_label:
            # Order mmCIF polymer residues deterministically by canonical entity label_seq_id
            # rather than _atom_site file appearance order.
            ordered_keys.sort(key=lambda rk: (rk[2], rk[0], rk[1], rk[3]))
        residues: list[ResidueRecord] = []
        ch_valid_bb = 0
        ch_expected_bb = 0
        ch_valid_sc = 0
        ch_total_sc = 0
        ch_expected_sc = 0
        ch_omitted_sc = 0
        backbone_only: set[int] = set()  # non-Gly residues reduced to their backbone, each counted once
        ch_origin_sc = 0
        ch_occ0_bb = 0
        present_sidechains: dict[int, set[str]] = {}
        unknown_components = set()
        template_sources = {}
        incomplete_backbone_sites = False
        incomplete_sidechain_sites = False
        observed_classes: Counter[str] = Counter()

        for rkey in ordered_keys:
            alist = res_atoms_raw[(cid, rkey)]
            first = alist[0]
            label = first.label_asym_id or chain_label_map[cid]
            entity = first.label_entity_id or (entity_by_label_asym or {}).get(label, "")
            entity_type = (entity_type_by_id or {}).get(entity, "") or first.source_entity_type
            res, preferred = _deposited_residue(alist, index=len(residues), entity_type=entity_type)
            comp_id = res.comp_id
            if res.is_non_polymer:
                # Non-polymer ligands/solvents stay in raw_atoms for geometry checks,
                # never entering polymer sequence, chirality, or sidechain counts.
                continue
            res_class = _residue_polymer_class(comp_id, mirror)
            has_pep_bb = bool(BACKBONE_ATOMS.intersection(preferred))
            has_na_bb = bool(NUCLEIC_SUGAR_BACKBONE_ATOMS.intersection(preferred))
            has_heavy = any(
                all(a.located and not a.is_hydrogen for a in group)
                for group in preferred.values()
            )
            if res_class == "unknown":
                if not (has_pep_bb or has_na_bb or _residue_identity(comp_id)[0] is not None
                        or (entity_type.lower() == "polymer" and has_heavy)):
                    continue

            if res_class == "peptide" or (res_class == "unknown" and has_pep_bb):
                res_backbone = BACKBONE_ATOMS
                res_leaving = _PEPTIDE_LEAVING_ATOMS
                eff_class = "peptide"
            elif res_class in ("rna", "dna") or (res_class == "unknown" and has_na_bb):
                bb = set(NUCLEIC_SUGAR_BACKBONE_ATOMS)
                if res_class == "rna" or (res_class == "unknown" and "O2'" in preferred):
                    bb.add("O2'")
                if len(residues) > 0 or bool(NUCLEIC_PHOSPHATE_ATOMS.intersection(preferred)):
                    bb.update(NUCLEIC_PHOSPHATE_ATOMS)
                res_backbone = frozenset(bb)
                res_leaving = NUCLEIC_LEAVING_ATOMS
                eff_class = res_class if res_class in ("rna", "dna") else ("rna" if "O2'" in preferred else "dna")
            else:
                res_backbone = frozenset()
                res_leaving = frozenset()
                eff_class = "unknown"

            res.polymer_class = eff_class
            res.backbone_atoms = res_backbone
            observed_classes[eff_class] += 1

            expected, identities, source = definition(comp_id)
            if source:
                template_sources[comp_id] = source
            if expected is None:
                unknown_components.add(comp_id)

            res_valid_sc = 0
            res_present_sc = 0
            present_sidechains[res.index] = present = set()
            for aname, group in preferred.items():
                if not all(a.located for a in group):
                    continue
                if aname in res_leaving:
                    continue
                elif aname in res_backbone:
                    if all(a.occupancy <= 0.0 for a in group):
                        res.occupancy_zero_backbone_atoms += 1
                        ch_occ0_bb += 1
                        total_occ0_bb += 1
                    ch_valid_bb += 1
                elif all(not a.is_hydrogen for a in group):
                    ch_total_sc += 1
                    res_valid_sc += 1
                    if all(a.is_component_atom(identities) for a in group):
                        res_present_sc += 1
                        present.add(aname)

            ch_expected_bb += len(res_backbone)
            if expected is not None:
                ch_expected_sc += expected
                ch_omitted_sc += max(0, expected - res_present_sc)
            partial_sites = res.partly_placed_names()
            incomplete_backbone_sites |= bool(partial_sites & res_backbone)
            incomplete_sidechain_sites |= bool(partial_sites & present)
            if expected and res_valid_sc == 0:
                backbone_only.add(res.index)
            residues.append(res)

        if not residues:
            continue

        # Placement diagnostics count coincident sites across distinct atoms; every site
        # remains available for explicit endpoint measurements, irrespective of position.
        # Every deposited placement counts: an atom is a placeholder if any of its placements shares its point with a
        # placement of another atom that can be deposited together with it.
        placements = {res.index: [(atom, choices) for atom, choices in res.heavy_placements({})
                                  if not res.is_backbone_atom(atom.atom_name) and (
                                      atom.atom_name in (_PEPTIDE_LEAVING_ATOMS if res.is_peptide else NUCLEIC_LEAVING_ATOMS)
                                      or atom.is_component_atom(definition(res.comp_id)[1]))]
                      for res in residues}
        at_point = defaultdict(list)
        for index, deposited in placements.items():
            for atom, choices in deposited:
                at_point[atom.coord].append(((index, atom.atom_name), choices))
        for res in residues:
            sidechains = placements[res.index]
            res.unplaced_origin_atoms = {
                atom.atom_name: atom for atom, choices in sidechains
                if any(other != (res.index, atom.atom_name) and _together(choices, theirs)
                       for other, theirs in at_point[atom.coord])}
            ch_origin_sc += len(res.unplaced_origin_atoms)
            # Count a chemical atom at most once. Unknown templates retain the observed atom count.
            admitted = len(present_sidechains[res.index] - res.unplaced_origin_atoms.keys())
            expected = definition(res.comp_id)[0]
            ch_valid_sc += admitted if expected is None else min(admitted, expected)
            incomplete_sidechain_sites |= expected is not None and admitted > expected
            if sidechains and len({atom.atom_name for atom, _ in sidechains}) == len(res.unplaced_origin_atoms):
                backbone_only.add(res.index)
        total_origin_sc += ch_origin_sc
        ch_bb_only_nongly = len(backbone_only)

        label_asym = chain_label_map[cid]
        entity_id = chain_entity_map.get(cid) or (entity_by_label_asym or {}).get(label_asym, "")
        entity_type = (entity_type_by_id or {}).get(entity_id, "") or residues[0].entity_type
        poly_type = (
            _polymer_type_from_entity_poly((entity_poly_type_by_id or {}).get(entity_id))
            or (source_polymer_types or {}).get((model_num, cid))
        )
        if not poly_type:
            has_rna = observed_classes.get("rna", 0) > 0
            has_dna = observed_classes.get("dna", 0) > 0
            has_pep = observed_classes.get("peptide", 0) > 0
            if has_rna and has_dna and not has_pep:
                poly_type = "dna_rna_hybrid"
            elif has_rna and not has_pep:
                poly_type = "rna"
            elif has_dna and not has_pep:
                poly_type = "dna"
            elif has_pep and not has_rna and not has_dna:
                d_count = sum(1 for r in residues if r.declared_chirality == "D")
                l_count = sum(1 for r in residues if r.declared_chirality == "L")
                poly_type = "peptide_d" if d_count > 0 and l_count == 0 else "peptide_l"
            else:
                poly_type = "unknown"
        construct_pos = dict((construct_by_label_asym or {}).get(label_asym) or
                             (construct_by_entity or {}).get(entity_id) or {})
        construct_len = len(construct_pos) or None
        # Unmodeled declared residues supply a denominator even when neither deposited model has them.
        if explicit_label:
            missing_components = [construct_pos[pos] for pos in construct_pos.keys() -
                                  {r.label_seq_id for r in residues}]
        else:
            missing_components = list((Counter(construct_pos.values()) -
                                       Counter(r.comp_id for r in residues)).elements())
        material_has_sidechains = ch_bb_only_nongly == 0 and (ch_expected_sc == 0 or ch_valid_sc > 0)
        for code in missing_components:
            expected, _, source = definition(code)
            if expected is None:
                unknown_components.add(code)
            else:
                ch_omitted_sc += expected
                ch_expected_sc += expected
            if source:
                template_sources[code] = source

        valid_bb_frac = (ch_valid_bb / ch_expected_bb) if ch_expected_bb > 0 else 0.0
        # An unresolved component has no denominator. Placed atoms can still supply known clashes
        # and the existing material-availability predicate independently of this measurement.
        sc_denom = None if unknown_components else ch_expected_sc
        if sc_denom is None:
            valid_sc_frac = None
            non_backbone_only = material_has_sidechains and ch_expected_bb > 0
            all_atom_ok = False
            sc_completeness = "UNASSESSED"
        elif sc_denom > 0:
            valid_sc_frac: float | None = ch_valid_sc / sc_denom
            # Operational non-backbone-only check: no non-Gly residue stripped down to backbone-only.
            non_backbone_only = material_has_sidechains
            # Scientific all-atom completeness: every expected sidechain heavy atom is validly placed.
            all_atom_ok = (
                ch_valid_sc == sc_denom
                and ch_omitted_sc == 0
                and ch_origin_sc == 0
                and ch_bb_only_nongly == 0
                and not incomplete_sidechain_sites
            )
            sc_completeness = (
                "COMPLETE" if all_atom_ok
                else ("PARTIAL" if non_backbone_only else "BACKBONE_ONLY")
            )
        else:
            valid_sc_frac = None
            non_backbone_only = ch_expected_bb > 0
            all_atom_ok = ch_expected_bb > 0  # e.g. poly-Gly has 0 theoretical sidechain heavy atoms
            sc_completeness = "COMPLETE" if ch_expected_bb > 0 else "UNASSESSED"

        chains[cid] = ChainRecord(
            chain_id=cid,
            label_asym_id=label_asym,
            residues=residues,
            valid_backbone_atoms=ch_valid_bb,
            expected_backbone_atoms=ch_expected_bb,
            unplaced_backbone_sites=bool(missing_components) or incomplete_backbone_sites,
            valid_backbone_fraction=round(valid_bb_frac, 6),
            valid_sidechain_heavy_atoms=ch_valid_sc,
            total_sidechain_heavy_atoms=ch_total_sc,
            expected_sidechain_heavy_atoms=sc_denom,
            omitted_sidechain_heavy_atoms=ch_omitted_sc,
            backbone_only_non_gly_residues=ch_bb_only_nongly,
            origin_unplaced_sidechain_atoms=ch_origin_sc,
            valid_sidechain_atom_fraction=(round(valid_sc_frac, 6) if valid_sc_frac is not None else None),
            occupancy_zero_backbone_atoms=ch_occ0_bb,
            all_atom_assessable=all_atom_ok,
            has_non_backbone_sidechains=non_backbone_only,
            sidechain_completeness=sc_completeness,
            label_entity_id=entity_id,
            entity_type=entity_type,
            has_explicit_label_seq=explicit_label,
            construct_positions=construct_pos,
            construct_length=construct_len,
            unresolved_sidechain_components=tuple(sorted(unknown_components)),
            sidechain_template_sha256=template_sources,
            polymer_type=poly_type,
        )

    return chains, total_occ0_bb, total_origin_sc


def parse_mmcif_text(
    text: str,
    *,
    source_path: str | None = None,
    strip_origin_sidechains: bool = True,
    model_id: str | int | None = None,
    _source_entity_types=None,
    _source_polymer_types=None,
) -> ParsedStructure:
    """Parse all deposited models. A bound model can be selected explicitly."""
    loops = _extract_cif_loops(text)
    model_atoms: dict[str, list[AtomRecord]] = defaultdict(list)

    if "_atom_site" in loops:
        cols, rows = loops["_atom_site"]
        col_idx = {c: i for i, c in enumerate(cols)}

        def get(row: list[str], *names: str) -> str | None:
            for nm in names:
                idx = col_idx.get(nm.lower())
                if idx is not None and idx < len(row):
                    v = row[idx]
                    if v not in (".", "?"):
                        return v
            return None

        for idx_row, row in enumerate(rows):
            model_num = get(row, "_atom_site.pdbx_PDB_model_num") or "1"
            group_pdb = (get(row, "_atom_site.group_PDB") or "ATOM").upper()
            if group_pdb not in ("ATOM", "HETATM"):
                continue

            alt_id = _clean_str(get(row, "_atom_site.label_alt_id"))
            atom_name = _clean_str(get(row, "_atom_site.label_atom_id", "_atom_site.auth_atom_id"))
            comp_id = _clean_str(get(row, "_atom_site.label_comp_id", "_atom_site.auth_comp_id")).upper()
            auth_asym = _clean_str(get(row, "_atom_site.auth_asym_id", "_atom_site.label_asym_id")) or "A"
            label_asym = _clean_str(get(row, "_atom_site.label_asym_id", "_atom_site.auth_asym_id")) or auth_asym
            auth_seq = _parse_int(get(row, "_atom_site.auth_seq_id", "_atom_site.label_seq_id"), default=0)
            raw_label_seq = _parse_int(get(row, "_atom_site.label_seq_id"), default=None)
            has_explicit_label_seq = raw_label_seq is not None
            label_seq = raw_label_seq if raw_label_seq is not None else auth_seq
            if auth_seq is None:
                auth_seq = 0
            if label_seq is None:
                label_seq = auth_seq
            ins_code = _clean_str(get(row, "_atom_site.pdbx_PDB_ins_code"))
            x = gemmi.cif.as_number(get(row, "_atom_site.Cartn_x") or "?")
            y = gemmi.cif.as_number(get(row, "_atom_site.Cartn_y") or "?")
            z = gemmi.cif.as_number(get(row, "_atom_site.Cartn_z") or "?")
            occ = _parse_float(get(row, "_atom_site.occupancy"), default=1.0)
            bfac = _parse_float(get(row, "_atom_site.B_iso_or_equiv"), default=0.0)
            serial = _parse_int(get(row, "_atom_site.id"), default=idx_row + 1) or (idx_row + 1)
            el = _infer_element(atom_name, get(row, "_atom_site.type_symbol") or "")

            model_atoms[model_num].append(
                AtomRecord(
                    serial=serial,
                    atom_name=atom_name,
                    element=el,
                    comp_id=comp_id,
                    auth_asym_id=auth_asym,
                    label_asym_id=label_asym,
                    auth_seq_id=auth_seq,
                    label_seq_id=label_seq,
                    ins_code=ins_code,
                    x=x,
                    y=y,
                    z=z,
                    occupancy=occ,
                    bfactor=bfac,
                    group_pdb=group_pdb,
                    alt_id=alt_id,
                    label_entity_id=_clean_str(get(row, "_atom_site.label_entity_id")),
                    has_explicit_label_seq=has_explicit_label_seq,
                    auth_atom_id=_clean_str(get(row, "_atom_site.auth_atom_id")),
                    auth_comp_id=_clean_str(get(row, "_atom_site.auth_comp_id")).upper(),
                    source_entity_type=(_source_entity_types or {}).get((model_num, auth_asym, auth_seq, ins_code, comp_id), ""),
                )
            )

    entity_type_by_id: dict[str, str] = {}
    if "_entity" in loops:
        cols, rows = loops["_entity"]
        cidx = {c: i for i, c in enumerate(cols)}
        id_i, type_i = cidx.get("_entity.id"), cidx.get("_entity.type")
        if id_i is not None and type_i is not None:
            for row in rows:
                if id_i < len(row) and type_i < len(row):
                    eid_s = _clean_str(row[id_i])
                    etype = _clean_str(row[type_i]).lower()
                    if eid_s and etype:
                        entity_type_by_id[eid_s] = etype

    entity_by_label_asym: dict[str, str] = {}
    if "_struct_asym" in loops:
        cols, rows = loops["_struct_asym"]
        cidx = {c: i for i, c in enumerate(cols)}
        id_i, ent_i = cidx.get("_struct_asym.id"), cidx.get("_struct_asym.entity_id")
        if id_i is not None and ent_i is not None:
            for row in rows:
                if id_i < len(row) and ent_i < len(row):
                    aid_s = _clean_str(row[id_i])
                    eid_s = _clean_str(row[ent_i])
                    if aid_s and eid_s:
                        entity_by_label_asym[aid_s] = eid_s

    construct_by_entity: dict[str, dict[int, str]] = {}
    if "_entity_poly_seq" in loops:
        cols, rows = loops["_entity_poly_seq"]
        cidx = {c: i for i, c in enumerate(cols)}
        ent_i = cidx.get("_entity_poly_seq.entity_id")
        num_i = cidx.get("_entity_poly_seq.num")
        mon_i = cidx.get("_entity_poly_seq.mon_id")
        if ent_i is not None and num_i is not None:
            for row in rows:
                if ent_i < len(row) and num_i < len(row):
                    eid_s = _clean_str(row[ent_i])
                    pos = _parse_int(row[num_i])
                    mon = _clean_str(row[mon_i]).upper() if (mon_i is not None and mon_i < len(row)) else ""
                    if eid_s and pos is not None and pos >= 1:
                        construct_by_entity.setdefault(eid_s, {})[pos] = mon

    entity_poly_type_by_id: dict[str, str] = {}
    if "_entity_poly" in loops:
        cols, rows = loops["_entity_poly"]
        cidx = {c: i for i, c in enumerate(cols)}
        ent_i = cidx.get("_entity_poly.entity_id")
        ptype_i = cidx.get("_entity_poly.type")
        seq_i = cidx.get("_entity_poly.pdbx_seq_one_letter_code_can")
        if seq_i is None:
            seq_i = cidx.get("_entity_poly.pdbx_seq_one_letter_code")
        strand_i = cidx.get("_entity_poly.pdbx_strand_id")
        if ent_i is not None:
            for row in rows:
                if ent_i >= len(row):
                    continue
                eid_s = _clean_str(row[ent_i])
                if eid_s and ptype_i is not None and ptype_i < len(row):
                    pt = _clean_str(row[ptype_i])
                    if pt:
                        entity_poly_type_by_id[eid_s] = pt
                if seq_i is not None and seq_i < len(row):
                    raw_seq = _clean_str(row[seq_i])
                    if eid_s and raw_seq and eid_s not in construct_by_entity:
                        cleaned = "".join(ch for ch in raw_seq if ch.isalpha())
                        if cleaned:
                            construct_by_entity[eid_s] = {i + 1: ch for i, ch in enumerate(cleaned)}
                if eid_s and strand_i is not None and strand_i < len(row):
                    for strand in _clean_str(row[strand_i]).split(","):
                        strand = strand.strip()
                        if strand and strand not in entity_by_label_asym:
                            entity_by_label_asym[strand] = eid_s

    construct_by_label_asym: dict[str, dict[int, str]] = {}
    if "_pdbx_poly_seq_scheme" in loops:
        cols, rows = loops["_pdbx_poly_seq_scheme"]
        cidx = {c: i for i, c in enumerate(cols)}
        asym_i = cidx.get("_pdbx_poly_seq_scheme.asym_id")
        seq_i = cidx.get("_pdbx_poly_seq_scheme.seq_id")
        mon_i = cidx.get("_pdbx_poly_seq_scheme.mon_id")
        ent_i = cidx.get("_pdbx_poly_seq_scheme.entity_id")
        if asym_i is not None and seq_i is not None:
            for row in rows:
                if asym_i < len(row) and seq_i < len(row):
                    asym_s = _clean_str(row[asym_i])
                    pos = _parse_int(row[seq_i])
                    mon = _clean_str(row[mon_i]).upper() if (mon_i is not None and mon_i < len(row)) else ""
                    if asym_s and pos is not None and pos >= 1:
                        construct_by_label_asym.setdefault(asym_s, {})[pos] = mon
                        if ent_i is not None and ent_i < len(row):
                            eid_s = _clean_str(row[ent_i])
                            if eid_s and asym_s not in entity_by_label_asym:
                                entity_by_label_asym[asym_s] = eid_s

    conns: list[StructConnRecord] = []
    if "_struct_conn" in loops:
        cols, rows = loops["_struct_conn"]
        col_idx = {c: i for i, c in enumerate(cols)}

        def cget(row: list[str], *names: str) -> str | None:
            for nm in names:
                idx = col_idx.get(nm.lower())
                if idx is not None and idx < len(row):
                    v = row[idx]
                    if v not in (".", "?"):
                        return v
            return None

        has_p1_ins = "_struct_conn.pdbx_ptnr1_pdb_ins_code" in col_idx
        has_p2_ins = "_struct_conn.pdbx_ptnr2_pdb_ins_code" in col_idx
        for row in rows:
            conns.append(
                StructConnRecord(
                    conn_id=_clean_str(cget(row, "_struct_conn.id")),
                    conn_type_id=_clean_str(cget(row, "_struct_conn.conn_type_id")).lower(),
                    ptnr1_auth_asym_id=_clean_str(cget(row, "_struct_conn.ptnr1_auth_asym_id")),
                    ptnr1_label_asym_id=_clean_str(cget(row, "_struct_conn.ptnr1_label_asym_id")),
                    ptnr1_auth_seq_id=_parse_int(cget(row, "_struct_conn.ptnr1_auth_seq_id")),
                    ptnr1_label_seq_id=_parse_int(cget(row, "_struct_conn.ptnr1_label_seq_id")),
                    ptnr1_comp_id=_clean_str(cget(row, "_struct_conn.ptnr1_label_comp_id", "_struct_conn.ptnr1_auth_comp_id")).upper(),
                    ptnr1_atom_id=_clean_str(cget(row, "_struct_conn.ptnr1_label_atom_id", "_struct_conn.ptnr1_auth_atom_id")),
                    ptnr2_auth_asym_id=_clean_str(cget(row, "_struct_conn.ptnr2_auth_asym_id")),
                    ptnr2_label_asym_id=_clean_str(cget(row, "_struct_conn.ptnr2_label_asym_id")),
                    ptnr2_auth_seq_id=_parse_int(cget(row, "_struct_conn.ptnr2_auth_seq_id")),
                    ptnr2_label_seq_id=_parse_int(cget(row, "_struct_conn.ptnr2_label_seq_id")),
                    ptnr2_comp_id=_clean_str(cget(row, "_struct_conn.ptnr2_label_comp_id", "_struct_conn.ptnr2_auth_comp_id")).upper(),
                    ptnr2_atom_id=_clean_str(cget(row, "_struct_conn.ptnr2_label_atom_id", "_struct_conn.ptnr2_auth_atom_id")),
                    details=_clean_str(cget(row, "_struct_conn.details")),
                    partner_names=tuple(tuple(_clean_str(cget(row, f"_struct_conn.ptnr{side}_{field}")).upper()
                                              for field in ("label_atom_id", "auth_atom_id", "label_comp_id", "auth_comp_id"))
                                        for side in (1, 2)),
                    ptnr1_pdb_ins_code=_clean_str(cget(row, "_struct_conn.pdbx_ptnr1_PDB_ins_code")),
                    ptnr2_pdb_ins_code=_clean_str(cget(row, "_struct_conn.pdbx_ptnr2_PDB_ins_code")),
                    ptnr1_has_pdb_ins_code=has_p1_ins,
                    ptnr2_has_pdb_ins_code=has_p2_ins,
                    ptnr1_alt_id=_clean_str(cget(row, "_struct_conn.pdbx_ptnr1_label_alt_id")),
                    ptnr2_alt_id=_clean_str(cget(row, "_struct_conn.pdbx_ptnr2_label_alt_id")),
                    ptnr1_symmetry=row[col_idx["_struct_conn.ptnr1_symmetry"]] if "_struct_conn.ptnr1_symmetry" in col_idx else None,
                    ptnr2_symmetry=row[col_idx["_struct_conn.ptnr2_symmetry"]] if "_struct_conn.ptnr2_symmetry" in col_idx else None,
                )
            )

    mod_residues: dict[tuple[str, int, str], dict[str, str]] = {}
    if "_pdbx_struct_mod_residue" in loops:
        mcols, mrows = loops["_pdbx_struct_mod_residue"]
        midx = {c: i for i, c in enumerate(mcols)}
        m_ch = midx.get("_pdbx_struct_mod_residue.auth_asym_id", midx.get("_pdbx_struct_mod_residue.label_asym_id"))
        m_seq = midx.get("_pdbx_struct_mod_residue.auth_seq_id", midx.get("_pdbx_struct_mod_residue.label_seq_id"))
        m_ins = midx.get("_pdbx_struct_mod_residue.pdb_ins_code")
        m_comp = midx.get("_pdbx_struct_mod_residue.auth_comp_id", midx.get("_pdbx_struct_mod_residue.label_comp_id"))
        m_par = midx.get("_pdbx_struct_mod_residue.parent_comp_id")
        m_det = midx.get("_pdbx_struct_mod_residue.details")
        if m_ch is not None and m_seq is not None and m_par is not None:
            for row in mrows:
                ch_s = _clean_str(row[m_ch]) if m_ch < len(row) else ""
                seq_i = _parse_int(row[m_seq]) if m_seq < len(row) else None
                ins_s = _clean_str(row[m_ins]) if (m_ins is not None and m_ins < len(row)) else ""
                comp_s = _clean_str(row[m_comp]).upper() if (m_comp is not None and m_comp < len(row)) else ""
                par_s = _clean_str(row[m_par]).upper() if m_par < len(row) else ""
                det_s = _clean_str(row[m_det]) if (m_det is not None and m_det < len(row)) else ""
                if ch_s and seq_i is not None and par_s:
                    mod_residues[(ch_s, seq_i, ins_s)] = {
                        "comp_id": comp_s,
                        "parent_comp_id": par_s,
                        "details": det_s,
                    }

    context = any(k in loops for k in ("_space_group", "_symmetry", "_space_group_symop", "_symmetry_equiv", "_cell"))
    operators = _crystal_operators(loops)
    def build(number, atoms):
        chains, occ0, _ = _finalize_chains(atoms, construct_by_label_asym=construct_by_label_asym,
            construct_by_entity=construct_by_entity, entity_by_label_asym=entity_by_label_asym,
            entity_type_by_id=entity_type_by_id, entity_poly_type_by_id=entity_poly_type_by_id,
            source_polymer_types=_source_polymer_types, model_num=str(number))
        return ParsedStructure("mmcif", chains, conns, source_path, number, occ0,
                               crystal_context=context, symmetry_ops=operators, raw_atoms=tuple(atoms),
                               deposited_connections=frozenset(conns), mod_residues=dict(mod_residues))
    models = {number: build(number, atoms) for number, atoms in model_atoms.items()}
    cols, rows = loops.get("_pdbx_nmr_representative", ([], []))
    declared = {row[cols.index("_pdbx_nmr_representative.conformer_id")] for row in rows
                if "_pdbx_nmr_representative.conformer_id" in cols}
    if model_id is None and len(declared) == 1:
        number = next(iter(declared))
        if number in models:
            return replace(models[number], models=models, representative_model_id=number)
    return _model_view(models, model_id, build)


def _model_view(models, model_id, build):
    if model_id is not None:
        number = str(model_id)
        return models[number] if number in models else build(number, [])
    if len(models) == 1:
        return next(iter(models.values()))
    if not models:
        return build("1", [])
    # Only unanimously deposited coordinates can stand in an unselected ensemble's
    # scalar view. Operators that assess an ensemble can address every original model.
    sites = defaultdict(list)
    for number, model in models.items():
        for atom in model.raw_atoms:
            key = (atom.auth_asym_id, atom.label_asym_id, atom.auth_seq_id, atom.label_seq_id,
                   atom.ins_code, atom.comp_id, atom.atom_name, atom.alt_id)
            sites[key].append((number, atom))
    common = []
    for entries in sites.values():
        atom = entries[0][1]
        coordinates = {a.coord for _, a in entries}
        if len(coordinates) != 1 or {n for n, _ in entries} != models.keys():
            atom = replace(atom, x=math.nan, y=math.nan, z=math.nan)
        common.append(atom)
    return replace(build("ensemble", common), models=models)


def parse_pdb_text(
    text: str, *, source_path: str | None = None, strip_origin_sidechains: bool = True,
    model_id: str | int | None = None,
) -> ParsedStructure:
    """Use Gemmi for PDB LINK, SSBOND, coordinates and MODEL labels."""
    structure = gemmi.read_pdb_string(text)
    # Gemmi classifies native PDB residues without inventing new label identifiers or SEQRES
    # mappings. Keep the coordinate serialization used by existing conformer digests.
    structure.add_entity_types()
    entity_types = {
        (str(model.num), chain.name or "A", res.seqid.num, res.seqid.icode.strip(), res.name.upper()):
        ("non-polymer" if res.entity_type == gemmi.EntityType.NonPolymer else res.entity_type.name.lower())
        for model in structure for chain in model for res in chain
    }
    polymer_types = {}
    for model in structure:
        for chain in model:
            poly = chain.get_polymer()
            if len(poly):
                pt = _polymer_type_from_gemmi(poly.check_polymer_type())
                if pt:
                    polymer_types[(str(model.num), chain.name or "A")] = pt
    # Gemmi exposes PDB CONECT separately from named LINK/SSBOND records. Only
    # promote serial pairs whose deposited atom addresses resolve unambiguously.
    if structure.conect_map:
        addresses = defaultdict(set)
        for model in structure:
            for chain in model:
                for residue in chain:
                    for atom in residue:
                        addresses[atom.serial].add((chain.name, residue.seqid.num, residue.seqid.icode,
                                                    residue.name, atom.name, atom.altloc))
        pairs = {tuple(sorted((first, second))) for first, bonds in structure.conect_map.items()
                 for second in bonds if first != second}
        for first, second in sorted(pairs):
            if len(addresses[first]) != 1 or len(addresses[second]) != 1:
                continue
            connection = gemmi.Connection()
            connection.name, connection.type, connection.asu = f"conect_{first}_{second}", gemmi.ConnectionType.Covale, gemmi.Asu.Same
            for side, serial in enumerate((first, second), 1):
                chain, seq, ins, name, atom, alt = next(iter(addresses[serial]))
                address = gemmi.AtomAddress(chain, gemmi.SeqId(seq, ins), name, atom, alt)
                setattr(connection, f"partner{side}", address)
            structure.connections.append(connection)
    groups = gemmi.MmcifOutputGroups(True)
    groups.cell = groups.symmetry = structure.cell.is_crystal()
    normalized = structure.make_mmcif_document(groups).as_string()
    parsed = parse_mmcif_text(
        normalized, source_path=source_path, model_id=model_id,
        _source_entity_types=entity_types, _source_polymer_types=polymer_types,
    )
    parsed.format = "pdb"
    for model in parsed.models.values():
        model.format = "pdb"
    return parsed


def parse_structure_text(
    text: str,
    *,
    fmt: str | None = None,
    source_path: str | None = None,
    strip_origin_sidechains: bool = True,
    model_id: str | int | None = None,
) -> ParsedStructure:
    """Parse mmCIF or PDB text automatically."""
    chosen = (fmt or "").lower().strip()
    if not chosen:
        if source_path and str(source_path).lower().endswith((".cif", ".mmcif")):
            chosen = "mmcif"
        elif source_path and str(source_path).lower().endswith(".pdb"):
            chosen = "pdb"
        elif "_atom_site." in text or text.lstrip().startswith("data_"):
            chosen = "mmcif"
        else:
            chosen = "pdb"
    if chosen in ("cif", "mmcif"):
        return parse_mmcif_text(text, source_path=source_path, strip_origin_sidechains=strip_origin_sidechains, model_id=model_id)
    return parse_pdb_text(text, source_path=source_path, strip_origin_sidechains=strip_origin_sidechains, model_id=model_id)


def parse_structure_file(
    path: str | Path,
    *,
    fmt: str | None = None,
    strip_origin_sidechains: bool = True,
    model_id: str | int | None = None,
) -> ParsedStructure:
    """Parse mmCIF or PDB file from disk."""
    p = Path(path)
    text = p.read_text(encoding="utf-8", errors="replace")
    return parse_structure_text(text, fmt=fmt, source_path=str(p), strip_origin_sidechains=strip_origin_sidechains, model_id=model_id)
