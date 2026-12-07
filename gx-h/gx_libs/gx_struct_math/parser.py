"""Source-aware mmCIF and PDB structural parser (pure stdlib, zero gx_core imports).

Key invariants:
- Preserves valid backbone atoms even when generative models write occupancy <= 0.0
  (fixes 6EQE RFD4 Gly deletion where backbone N/CA/C/O carry occupancy 0.0).
- Detects and strips unplaced origin sidechain heavy atoms at (0, 0, 0) while
  recording exact `valid_backbone_fraction` and `valid_sidechain_atom_fraction`.
- Restricts to first model and primary altloc ('.', '?', '', 'A', or first seen).
- Preserves exact non-standard / D-amino-acid 3-letter `comp_id` labels (`DAR`, `DPR`,
  `DGN`, `DGL`, etc.) and both author & label chain/residue numbering.
- Parses `_struct_conn` covalent links (mmCIF) and `LINK`/`CONECT` records (PDB).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

BACKBONE_ATOMS = frozenset({"N", "CA", "C", "O"})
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
    "DLY": "K", "MED": "M", "DME": "M", "DPN": "F", "DPH": "F",
    "DPR": "P", "DSN": "S", "DSE": "S", "DTH": "T", "DTR": "W",
    "DTY": "Y", "DVA": "V",
}

ALL_AA_3TO1: dict[str, str] = {**L_AA_3TO1, **D_AA_3TO1}

# Expected sidechain heavy atom counts for canonical L-AAs, D-AAs, and common CCD residues
CANONICAL_SIDECHAIN_HEAVY: dict[str, int] = {
    # Standard L-amino acids
    "GLY": 0, "ALA": 1, "SER": 2, "CYS": 2, "VAL": 3, "THR": 3, "PRO": 3,
    "ILE": 4, "LEU": 4, "ASP": 4, "ASN": 4, "MET": 4, "GLU": 5, "GLN": 5,
    "LYS": 5, "HIS": 6, "PHE": 7, "ARG": 7, "TYR": 8, "TRP": 10,
    "MSE": 4, "SEC": 2, "PYL": 12,
    # D-amino acids (PDB CCD)
    "DAL": 1, "DSN": 2, "DSE": 2, "DCY": 2, "DVA": 3, "DTH": 3, "DPR": 3,
    "DIL": 4, "DLE": 4, "DAS": 4, "DSG": 4, "MED": 4, "DME": 4, "DGL": 5,
    "DGN": 5, "DLY": 5, "DHI": 6, "DPN": 7, "DPH": 7, "DAR": 7, "DTY": 8,
    "DTR": 10,
    # Common non-canonical / modified CCD amino acids
    "NLE": 4, "ORN": 4, "DAB": 3, "AIB": 2, "SAR": 1, "HYP": 4,
    "MLY": 7, "M3L": 8, "SEP": 6, "TPO": 7, "PTR": 12, "CSO": 3, "ABA": 2,
}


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

    @property
    def coord(self) -> tuple[float, float, float]:
        return (self.x, self.y, self.z)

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

    @property
    def one_letter(self) -> str:
        c = self.comp_id.upper()
        if c in ALL_AA_3TO1:
            return ALL_AA_3TO1[c]
        return "X"

    @property
    def declared_chirality(self) -> str | None:
        c = self.comp_id.upper()
        if c == "GLY":
            return "ACHIRAL"
        if c in D_AA_3TO1:
            return "D"
        if c in L_AA_3TO1:
            return "L"
        return None

    def heavy_atoms(self, *, include_backbone: bool = True, include_sidechain: bool = True) -> list[AtomRecord]:
        out: list[AtomRecord] = []
        for atom in self.atoms.values():
            if atom.is_hydrogen:
                continue
            if atom.is_backbone and not include_backbone:
                continue
            if (not atom.is_backbone) and not include_sidechain:
                continue
            out.append(atom)
        return out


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
    expected_sidechain_heavy_atoms: int = 0
    omitted_sidechain_heavy_atoms: int = 0
    backbone_only_non_gly_residues: int = 0
    origin_unplaced_sidechain_atoms: int = 0
    valid_sidechain_atom_fraction: float | None = None
    occupancy_zero_backbone_atoms: int = 0
    all_atom_assessable: bool = True
    label_entity_id: str = ""
    has_explicit_label_seq: bool = False
    construct_positions: dict[int, str] = field(default_factory=dict)
    construct_length: int | None = None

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


@dataclass
class ParsedStructure:
    format: str  # "mmcif" or "pdb"
    chains: dict[str, ChainRecord]
    struct_conns: list[StructConnRecord]
    source_path: str | None = None
    model_id: str = "1"
    occupancy_zero_backbone_atoms_preserved: int = 0
    origin_unplaced_sidechain_atoms_stripped: int = 0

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


def _dist3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def _norm3(a: tuple[float, float, float]) -> float:
    return math.sqrt(a[0] * a[0] + a[1] * a[1] + a[2] * a[2])


def _tokenize_cif_line(line: str) -> list[str]:
    tokens: list[str] = []
    i = 0
    n = len(line)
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
            if i < n:
                i += 1
        else:
            start = i
            while i < n and line[i] not in " \t\r\n":
                i += 1
            tokens.append(line[start:i])
    return tokens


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
    """Extract loop_ blocks and single-row category tags from an mmCIF document."""
    lines = text.splitlines()
    loops: dict[str, tuple[list[str], list[list[str]]]] = {}
    singles: dict[str, dict[str, str]] = {}
    i = 0
    n = len(lines)
    while i < n:
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if stripped.lower() == "loop_":
            i += 1
            cols: list[str] = []
            while i < n:
                s = lines[i].strip()
                if not s or s.startswith("#"):
                    i += 1
                    continue
                if s.startswith("_"):
                    cols.append(s)
                    i += 1
                else:
                    break
            if not cols:
                continue
            category = cols[0].split(".", 1)[0]
            ncols = len(cols)
            rows: list[list[str]] = []
            buf: list[str] = []
            while i < n:
                raw_line = lines[i]
                s = raw_line.strip()
                if not s or s.startswith("#"):
                    i += 1
                    continue
                if s.startswith(";"):
                    # Multiline text field
                    field_lines = [raw_line[1:]]
                    i += 1
                    while i < n and not lines[i].startswith(";"):
                        field_lines.append(lines[i])
                        i += 1
                    if i < n:
                        i += 1
                    buf.append("\n".join(field_lines))
                    while len(buf) >= ncols:
                        rows.append(buf[:ncols])
                        buf = buf[ncols:]
                    continue
                low = s.lower()
                if s.startswith("_") or low == "loop_" or low.startswith("data_") or low.startswith("save_") or low == "stop_":
                    break
                toks = _tokenize_cif_line(raw_line)
                buf.extend(toks)
                while len(buf) >= ncols:
                    rows.append(buf[:ncols])
                    buf = buf[ncols:]
                i += 1
            if category not in loops:
                loops[category] = (cols, rows)
            continue
        if stripped.startswith("_") and "." in stripped:
            toks = _tokenize_cif_line(lines[i])
            if len(toks) >= 2:
                tag = toks[0]
                cat = tag.split(".", 1)[0]
                singles.setdefault(cat, {})[tag] = toks[1]
            elif len(toks) == 1 and i + 1 < n and lines[i + 1].startswith(";"):
                tag = toks[0]
                cat = tag.split(".", 1)[0]
                field_lines = [lines[i + 1][1:]]
                i += 2
                while i < n and not lines[i].startswith(";"):
                    field_lines.append(lines[i])
                    i += 1
                singles.setdefault(cat, {})[tag] = "\n".join(field_lines)
            i += 1
            continue
        i += 1

    # Convert single-row categories (like a 1-bond _struct_conn written in key-value style)
    for cat, kv in singles.items():
        if cat not in loops:
            cols = list(kv.keys())
            loops[cat] = (cols, [[kv[c] for c in cols]])
    return loops


def _finalize_chains(
    raw_atoms: Sequence[AtomRecord],
    *,
    strip_origin_sidechains: bool = True,
    origin_tol: float = 1e-4,
    origin_ca_min_dist: float = 2.5,
    construct_by_label_asym: Mapping[str, dict[int, str]] | None = None,
    construct_by_entity: Mapping[str, dict[int, str]] | None = None,
    entity_by_label_asym: Mapping[str, str] | None = None,
) -> tuple[dict[str, ChainRecord], int, int]:
    """Group atoms into chains/residues with source-aware masking."""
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
        ch_bb_only_nongly = 0
        ch_origin_sc = 0
        ch_occ0_bb = 0

        for rkey in ordered_keys:
            auth_seq, ins_code, label_seq, comp_id = rkey
            alist = res_atoms_raw[(cid, rkey)]
            # Pick primary altloc per atom name deterministically regardless of atom row order
            chosen_by_name: dict[str, AtomRecord] = {}
            for atom in alist:
                alt = atom.alt_id
                if atom.atom_name not in chosen_by_name:
                    chosen_by_name[atom.atom_name] = atom
                else:
                    prev = chosen_by_name[atom.atom_name]
                    # Prefer empty/'.'/'?' over 'A' over lexicographically earlier altloc
                    def _alt_rank(val: str) -> tuple[int, str]:
                        if val in ("", ".", "?"):
                            return (0, "")
                        if val == "A":
                            return (1, "A")
                        return (2, val)
                    if _alt_rank(alt) < _alt_rank(prev.alt_id):
                        chosen_by_name[atom.atom_name] = atom

            # Locate valid CA coord for origin-unplaced sidechain detection
            ca_atom = chosen_by_name.get("CA")
            ca_coord = ca_atom.coord if ca_atom is not None else None
            ca_at_origin = (ca_coord is not None and _norm3(ca_coord) <= origin_tol)

            res = ResidueRecord(
                index=len(residues),
                comp_id=comp_id,
                auth_asym_id=cid,
                label_asym_id=alist[0].label_asym_id or chain_label_map[cid],
                auth_seq_id=auth_seq,
                label_seq_id=label_seq,
                ins_code=ins_code,
            )

            res_valid_sc = 0
            res_present_sc = 0
            for aname, atom in chosen_by_name.items():
                if aname == "OXT":
                    res.has_oxt = True
                    res.atoms[aname] = atom
                    continue
                if atom.is_backbone:
                    if atom.occupancy <= 0.0:
                        res.occupancy_zero_backbone_atoms += 1
                        ch_occ0_bb += 1
                        total_occ0_bb += 1
                    res.atoms[aname] = atom
                    ch_valid_bb += 1
                else:
                    if not atom.is_hydrogen:
                        ch_total_sc += 1
                        res_present_sc += 1
                        is_origin_unplaced = False
                        if strip_origin_sidechains and _norm3(atom.coord) <= origin_tol:
                            if ca_coord is not None and not ca_at_origin and _dist3(atom.coord, ca_coord) >= origin_ca_min_dist:
                                is_origin_unplaced = True
                        if is_origin_unplaced:
                            res.unplaced_origin_atoms[aname] = atom
                            ch_origin_sc += 1
                            total_origin_sc += 1
                        else:
                            res.atoms[aname] = atom
                            ch_valid_sc += 1
                            res_valid_sc += 1
                    else:
                        res.atoms[aname] = atom

            # Only include polymer/peptide residues (must have at least one backbone atom or be a known AA)
            if any(a in res.atoms for a in BACKBONE_ATOMS) or comp_id.upper() in ALL_AA_3TO1:
                ch_expected_bb += 4
                theo_sc = CANONICAL_SIDECHAIN_HEAVY.get(comp_id.upper())
                if theo_sc is not None:
                    res_exp_sc = max(theo_sc, res_present_sc)
                else:
                    res_exp_sc = res_present_sc
                ch_expected_sc += res_exp_sc
                if res_exp_sc > res_present_sc:
                    ch_omitted_sc += (res_exp_sc - res_present_sc)
                if res_exp_sc > 0 and res_valid_sc == 0:
                    ch_bb_only_nongly += 1
                residues.append(res)

        if not residues:
            continue

        valid_bb_frac = (ch_valid_bb / ch_expected_bb) if ch_expected_bb > 0 else 0.0
        sc_denom = max(ch_total_sc, ch_expected_sc)
        if sc_denom > 0:
            valid_sc_frac: float | None = ch_valid_sc / sc_denom
            # All-atom clash assessment requires placed sidechains AND no non-Gly residues
            # stripped down to backbone-only (whether via origin placeholders or omitted rows).
            all_atom_ok = (valid_sc_frac > 0.0 and ch_bb_only_nongly == 0)
        else:
            valid_sc_frac = None
            all_atom_ok = True  # e.g. poly-Gly has 0 theoretical sidechain heavy atoms

        label_asym = chain_label_map[cid]
        entity_id = chain_entity_map.get(cid) or (entity_by_label_asym or {}).get(label_asym, "")
        construct_pos: dict[int, str] = {}
        if construct_by_label_asym and label_asym in construct_by_label_asym:
            construct_pos = dict(construct_by_label_asym[label_asym])
        elif construct_by_entity and entity_id and entity_id in construct_by_entity:
            construct_pos = dict(construct_by_entity[entity_id])
        construct_len = len(construct_pos) if construct_pos else None

        chains[cid] = ChainRecord(
            chain_id=cid,
            label_asym_id=label_asym,
            residues=residues,
            valid_backbone_atoms=ch_valid_bb,
            expected_backbone_atoms=ch_expected_bb,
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
            label_entity_id=entity_id,
            has_explicit_label_seq=explicit_label,
            construct_positions=construct_pos,
            construct_length=construct_len,
        )

    return chains, total_occ0_bb, total_origin_sc


def parse_mmcif_text(
    text: str,
    *,
    source_path: str | None = None,
    strip_origin_sidechains: bool = True,
) -> ParsedStructure:
    """Parse mmCIF text with source-aware atom masking and _struct_conn extraction."""
    loops = _extract_cif_loops(text)
    raw_atoms: list[AtomRecord] = []
    selected_model: str | None = None

    if "_atom_site" in loops:
        cols, rows = loops["_atom_site"]
        col_idx = {c: i for i, c in enumerate(cols)}

        def get(row: list[str], *names: str) -> str | None:
            for nm in names:
                idx = col_idx.get(nm)
                if idx is not None and idx < len(row):
                    v = row[idx]
                    if v not in (".", "?"):
                        return v
            return None

        for idx_row, row in enumerate(rows):
            model_num = get(row, "_atom_site.pdbx_PDB_model_num") or "1"
            if selected_model is None:
                selected_model = model_num
            elif model_num != selected_model:
                continue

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
            x = _parse_float(get(row, "_atom_site.Cartn_x"))
            y = _parse_float(get(row, "_atom_site.Cartn_y"))
            z = _parse_float(get(row, "_atom_site.Cartn_z"))
            occ = _parse_float(get(row, "_atom_site.occupancy"), default=1.0)
            bfac = _parse_float(get(row, "_atom_site.B_iso_or_equiv"), default=0.0)
            serial = _parse_int(get(row, "_atom_site.id"), default=idx_row + 1) or (idx_row + 1)
            el = _infer_element(atom_name, get(row, "_atom_site.type_symbol") or "")

            raw_atoms.append(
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
                )
            )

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

    if "_entity_poly" in loops:
        cols, rows = loops["_entity_poly"]
        cidx = {c: i for i, c in enumerate(cols)}
        ent_i = cidx.get("_entity_poly.entity_id")
        seq_i = cidx.get("_entity_poly.pdbx_seq_one_letter_code_can")
        if seq_i is None:
            seq_i = cidx.get("_entity_poly.pdbx_seq_one_letter_code")
        strand_i = cidx.get("_entity_poly.pdbx_strand_id")
        if ent_i is not None and seq_i is not None:
            for row in rows:
                if ent_i < len(row) and seq_i < len(row):
                    eid_s = _clean_str(row[ent_i])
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
                idx = col_idx.get(nm)
                if idx is not None and idx < len(row):
                    v = row[idx]
                    if v not in (".", "?"):
                        return v
            return None

        has_p1_ins = "_struct_conn.pdbx_ptnr1_PDB_ins_code" in col_idx
        has_p2_ins = "_struct_conn.pdbx_ptnr2_PDB_ins_code" in col_idx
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
                    ptnr1_pdb_ins_code=_clean_str(cget(row, "_struct_conn.pdbx_ptnr1_PDB_ins_code")),
                    ptnr2_pdb_ins_code=_clean_str(cget(row, "_struct_conn.pdbx_ptnr2_PDB_ins_code")),
                    ptnr1_has_pdb_ins_code=has_p1_ins,
                    ptnr2_has_pdb_ins_code=has_p2_ins,
                )
            )

    chains, occ0_bb, orig_sc = _finalize_chains(
        raw_atoms,
        strip_origin_sidechains=strip_origin_sidechains,
        construct_by_label_asym=construct_by_label_asym,
        construct_by_entity=construct_by_entity,
        entity_by_label_asym=entity_by_label_asym,
    )
    return ParsedStructure(
        format="mmcif",
        chains=chains,
        struct_conns=conns,
        source_path=source_path,
        model_id=selected_model or "1",
        occupancy_zero_backbone_atoms_preserved=occ0_bb,
        origin_unplaced_sidechain_atoms_stripped=orig_sc,
    )


def parse_pdb_text(
    text: str,
    *,
    source_path: str | None = None,
    strip_origin_sidechains: bool = True,
) -> ParsedStructure:
    """Parse fixed-column PDB text with source-aware masking and LINK/CONECT records."""
    raw_atoms: list[AtomRecord] = []
    atom_by_serial: dict[int, AtomRecord] = {}
    conns: list[StructConnRecord] = []
    in_first_model = True
    seen_model = False
    label_seq_counter: dict[str, int] = {}
    seen_res_in_chain: dict[tuple[str, int, str], int] = {}

    for line in text.splitlines():
        rec = line[:6].strip().upper()
        if rec == "MODEL":
            if seen_model:
                in_first_model = False
                break
            seen_model = True
            continue
        if rec == "ENDMDL" and seen_model:
            break
        if not in_first_model:
            continue
        if rec in ("ATOM", "HETATM") and len(line) >= 54:
            serial = _parse_int(line[6:11].strip(), default=len(raw_atoms) + 1) or (len(raw_atoms) + 1)
            atom_name = line[12:16].strip()
            alt_id = line[16:17].strip()
            comp_id = line[17:20].strip().upper()
            chain_id = line[21:22].strip() or "A"
            auth_seq = _parse_int(line[22:26].strip(), default=0) or 0
            ins_code = line[26:27].strip()
            x = _parse_float(line[30:38].strip())
            y = _parse_float(line[38:46].strip())
            z = _parse_float(line[46:54].strip())
            occ = _parse_float(line[54:60].strip(), default=1.0) if len(line) >= 60 else 1.0
            bfac = _parse_float(line[60:66].strip(), default=0.0) if len(line) >= 66 else 0.0
            el_raw = line[76:78].strip() if len(line) >= 78 else ""
            el = _infer_element(atom_name, el_raw)
            rkey = (chain_id, auth_seq, ins_code)
            if rkey not in seen_res_in_chain:
                label_seq_counter[chain_id] = label_seq_counter.get(chain_id, 0) + 1
                seen_res_in_chain[rkey] = label_seq_counter[chain_id]
            label_seq = seen_res_in_chain[rkey]
            atom = AtomRecord(
                serial=serial,
                atom_name=atom_name,
                element=el,
                comp_id=comp_id,
                auth_asym_id=chain_id,
                label_asym_id=chain_id,
                auth_seq_id=auth_seq,
                label_seq_id=label_seq,
                ins_code=ins_code,
                x=x,
                y=y,
                z=z,
                occupancy=occ,
                bfactor=bfac,
                group_pdb=rec,
                alt_id=alt_id,
            )
            raw_atoms.append(atom)
            atom_by_serial[serial] = atom
        elif rec == "LINK" and len(line) >= 56:
            a1_name = line[12:16].strip()
            a1_comp = line[17:20].strip().upper()
            a1_ch = line[21:22].strip() or "A"
            a1_seq = _parse_int(line[22:26].strip())
            a1_ins = line[26:27].strip() if len(line) >= 27 else ""
            a2_name = line[42:46].strip()
            a2_comp = line[47:50].strip().upper()
            a2_ch = line[51:52].strip() or "A"
            a2_seq = _parse_int(line[52:56].strip())
            a2_ins = line[56:57].strip() if len(line) >= 57 else ""
            conns.append(
                StructConnRecord(
                    conn_id=f"link_{len(conns)+1}",
                    conn_type_id="covale",
                    ptnr1_auth_asym_id=a1_ch,
                    ptnr1_label_asym_id="",
                    ptnr1_auth_seq_id=a1_seq,
                    ptnr1_label_seq_id=None,
                    ptnr1_comp_id=a1_comp,
                    ptnr1_atom_id=a1_name,
                    ptnr2_auth_asym_id=a2_ch,
                    ptnr2_label_asym_id="",
                    ptnr2_auth_seq_id=a2_seq,
                    ptnr2_label_seq_id=None,
                    ptnr2_comp_id=a2_comp,
                    ptnr2_atom_id=a2_name,
                    details="PDB_LINK",
                    ptnr1_pdb_ins_code=a1_ins,
                    ptnr2_pdb_ins_code=a2_ins,
                    ptnr1_has_pdb_ins_code=True,
                    ptnr2_has_pdb_ins_code=True,
                )
            )
        elif rec == "SSBOND" and len(line) >= 35:
            a1_ch = line[15:16].strip() or "A"
            a1_seq = _parse_int(line[17:21].strip())
            a1_ins = line[21:22].strip() if len(line) >= 22 else ""
            a2_ch = line[29:30].strip() or "A"
            a2_seq = _parse_int(line[31:35].strip())
            a2_ins = line[35:36].strip() if len(line) >= 36 else ""
            conns.append(
                StructConnRecord(
                    conn_id=f"ssbond_{len(conns)+1}",
                    conn_type_id="disulf",
                    ptnr1_auth_asym_id=a1_ch,
                    ptnr1_label_asym_id="",
                    ptnr1_auth_seq_id=a1_seq,
                    ptnr1_label_seq_id=None,
                    ptnr1_comp_id="CYS",
                    ptnr1_atom_id="SG",
                    ptnr2_auth_asym_id=a2_ch,
                    ptnr2_label_asym_id="",
                    ptnr2_auth_seq_id=a2_seq,
                    ptnr2_label_seq_id=None,
                    ptnr2_comp_id="CYS",
                    ptnr2_atom_id="SG",
                    details="PDB_SSBOND",
                    ptnr1_pdb_ins_code=a1_ins,
                    ptnr2_pdb_ins_code=a2_ins,
                    ptnr1_has_pdb_ins_code=True,
                    ptnr2_has_pdb_ins_code=True,
                )
            )
        elif rec == "CONECT" and len(line) >= 16:
            s1 = _parse_int(line[6:11].strip())
            a1 = atom_by_serial.get(s1) if s1 is not None else None
            if a1 is not None:
                for pos in (11, 16, 21, 26):
                    if pos + 5 <= len(line):
                        s2 = _parse_int(line[pos:pos + 5].strip())
                        a2 = atom_by_serial.get(s2) if s2 is not None else None
                        if a2 is not None and s1 < s2:
                            conns.append(
                                StructConnRecord(
                                    conn_id=f"conect_{s1}_{s2}",
                                    conn_type_id="covale",
                                    ptnr1_auth_asym_id=a1.auth_asym_id,
                                    ptnr1_label_asym_id=a1.label_asym_id,
                                    ptnr1_auth_seq_id=a1.auth_seq_id,
                                    ptnr1_label_seq_id=a1.label_seq_id,
                                    ptnr1_comp_id=a1.comp_id,
                                    ptnr1_atom_id=a1.atom_name,
                                    ptnr2_auth_asym_id=a2.auth_asym_id,
                                    ptnr2_label_asym_id=a2.label_asym_id,
                                    ptnr2_auth_seq_id=a2.auth_seq_id,
                                    ptnr2_label_seq_id=a2.label_seq_id,
                                    ptnr2_comp_id=a2.comp_id,
                                    ptnr2_atom_id=a2.atom_name,
                                    details="PDB_CONECT",
                                    ptnr1_pdb_ins_code=a1.ins_code,
                                    ptnr2_pdb_ins_code=a2.ins_code,
                                    ptnr1_has_pdb_ins_code=True,
                                    ptnr2_has_pdb_ins_code=True,
                                )
                            )

    chains, occ0_bb, orig_sc = _finalize_chains(raw_atoms, strip_origin_sidechains=strip_origin_sidechains)
    return ParsedStructure(
        format="pdb",
        chains=chains,
        struct_conns=conns,
        source_path=source_path,
        model_id="1",
        occupancy_zero_backbone_atoms_preserved=occ0_bb,
        origin_unplaced_sidechain_atoms_stripped=orig_sc,
    )


def parse_structure_text(
    text: str,
    *,
    fmt: str | None = None,
    source_path: str | None = None,
    strip_origin_sidechains: bool = True,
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
        return parse_mmcif_text(text, source_path=source_path, strip_origin_sidechains=strip_origin_sidechains)
    return parse_pdb_text(text, source_path=source_path, strip_origin_sidechains=strip_origin_sidechains)


def parse_structure_file(
    path: str | Path,
    *,
    fmt: str | None = None,
    strip_origin_sidechains: bool = True,
) -> ParsedStructure:
    """Parse mmCIF or PDB file from disk."""
    p = Path(path)
    text = p.read_text(encoding="utf-8", errors="replace")
    return parse_structure_text(text, fmt=fmt, source_path=str(p), strip_origin_sidechains=strip_origin_sidechains)
