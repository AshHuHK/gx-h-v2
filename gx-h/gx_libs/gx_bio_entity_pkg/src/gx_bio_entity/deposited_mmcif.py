"""Read-only Gemmi 0.7.5 + NumPy deposited mmCIF view for structural QC & polymer-record plugins.

Eliminates per-plugin hand-rolled `MMCIF2Dict` parsers and their parsing divergences
(polypeptide type filter, H/D/T isotope handling, altloc conformers, missing/unknown '.'/'?'
occupancy & coordinates, case-sensitive `_struct_conn` types, and multi-chain inventories).

Strict immutability contract:
  - Every public value is a frozen dataclass, tuple, primitive, or `MappingProxyType`.
  - No mutable `gemmi` parser/Structure/Block objects are ever exposed to callers.
  - Every extracted field distinguishes `"present"`, `"missing"`, `"unknown"`, and `"out_of_scope"`
    with mmCIF `(category, row_index, column)` source provenance.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import hashlib
import math
from pathlib import Path
import sys
from types import MappingProxyType
from typing import Any, Mapping

import gemmi
import numpy as np

DEPOSITED_VIEW_SCHEMA = "gx.bio_entity.deposited_mmcif/1"
ALTLOC_POLICY = "blank_then_max_occupancy_then_lex_alt_id"
_HYDROGEN_ELEMENTS = frozenset({"H", "D", "T"})
_BACKBONE_ATOMS = ("N", "CA", "C", "O")


@dataclass(frozen=True)
class SourceLocation:
    """Exact mmCIF provenance location for an extracted record or field."""

    category: str
    row_index: int | None = None
    column: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"category": self.category}
        if self.row_index is not None:
            out["row_index"] = self.row_index
        if self.column is not None:
            out["column"] = self.column
        return out


@dataclass(frozen=True)
class FieldValue:
    """Read-only provenance-tagged field distinguishing missing/unknown/out_of_scope from present."""

    status: str  # "present" | "missing" | "unknown" | "out_of_scope"
    value: Any
    source: SourceLocation


@dataclass(frozen=True)
class SkippedRecord:
    """Explicit record of an mmCIF row skipped due to missing/unknown/zero-occupancy or scope rules."""

    reason: str  # "missing" | "unknown" | "zero_occupancy" | "hydrogen_isotope" | "out_of_scope"
    detail: str
    source: SourceLocation


@dataclass(frozen=True)
class DepositedPosition:
    """Immutable sequence & model-1 observation record for one declared polypeptide residue position."""

    label_asym_id: str
    entity_id: str
    label_seq_id: int
    mon_id: str
    comp_type: FieldValue
    pdb_strand_id: FieldValue
    pdb_seq_num: FieldValue
    auth_seq_num: FieldValue
    pdb_ins_code: FieldValue
    observed: bool
    atom_site_author: Mapping[str, str] | None
    named_alt_ids: tuple[str, ...]
    # Model-1 observed alt_id FieldValues keyed by atom_id (preserving status & SourceLocation)
    model1_atom_alt_records: Mapping[str, tuple[FieldValue, ...]]
    # Model-1 observed decoded alt_id strings keyed by atom_id (MappingProxyType[str, tuple[str, ...]])
    model1_atom_alts: Mapping[str, tuple[str, ...]]
    # Model-1 primary heavy-atom coordinates keyed by atom_id (MappingProxyType[str, tuple[float, float, float]])
    model1_primary_atoms: Mapping[str, tuple[float, float, float]]
    source: SourceLocation


@dataclass(frozen=True)
class DepositedChain:
    """Immutable declared polypeptide label chain view."""

    label_asym_id: str
    entity_id: str
    polymer_type: str
    positions: tuple[DepositedPosition, ...]
    declared_positions: int
    observed_positions: int
    alt_positions: int
    source: SourceLocation


@dataclass(frozen=True)
class DepositedConnectionPartner:
    """Immutable partner endpoint in a deposited `_struct_conn` record."""

    label_asym_id: str
    label_seq_id: int | None
    label_comp_id: str
    label_atom_id: str
    symmetry: FieldValue
    auth_asym_id: str
    auth_seq_id: str
    label_alt_id: FieldValue
    pdb_ins_code: FieldValue


@dataclass(frozen=True)
class DepositedConnection:
    """Immutable deposited `_struct_conn` link with case-normalized type and source location."""

    conn_id: str
    conn_type_raw: str
    conn_type: str  # normalized lowercase, e.g. "covale", "disulf"
    partner1: DepositedConnectionPartner
    partner2: DepositedConnectionPartner
    deposited_distance_A: FieldValue
    source: SourceLocation


@dataclass(frozen=True)
class DepositedEntryView:
    """Immutable, read-only Gemmi-backed view of one deposited mmCIF entry."""

    schema: str
    entry_id: str
    input_sha256: str
    parser_backend: str
    gemmi_version: str
    numpy_version: str
    gx_bio_entity_version: str
    altloc_policy: str
    experimental_methods: tuple[str, ...]
    experimental_methods_status: str  # "present" | "missing" | "unknown"
    model_nums: tuple[int, ...]
    chains: tuple[DepositedChain, ...]
    connections: tuple[DepositedConnection, ...]
    struct_conn_present: bool
    chem_comp_types: Mapping[str, FieldValue]
    # Per-model primary heavy-atom coordinates: MappingProxyType[int, MappingProxyType[tuple[str, int, str], tuple[float, float, float]]]
    model_primary_atoms: Mapping[int, Mapping[tuple[str, int, str], tuple[float, float, float]]]
    skipped_records: tuple[SkippedRecord, ...]
    scope_diagnostics: tuple[str, ...]

    def chain(self, label_asym_id: str) -> DepositedChain:
        for ch in self.chains:
            if ch.label_asym_id == label_asym_id:
                return ch
        raise KeyError(f"Polypeptide label chain {label_asym_id!r} not found in entry {self.entry_id}")

    def _select_single_chain(self, chain_id: str | None) -> DepositedChain:
        if chain_id is not None:
            return self.chain(chain_id)
        if len(self.chains) != 1:
            raise ValueError(
                f"out_of_scope: single-chain summary requires 1 deposited polypeptide chain, "
                f"found {len(self.chains)} ({[c.label_asym_id for c in self.chains]}); pass chain_id explicitly"
            )
        return self.chains[0]

    def backbone_summary(self, *, chain_id: str | None = None, model: int = 1) -> dict[str, Any]:
        """Compute deterministic backbone coverage & NumPy CA radius of gyration for one polypeptide chain."""
        ch = self._select_single_chain(chain_id)
        if model not in self.model_primary_atoms:
            raise ValueError(f"missing: model {model} polymer coordinates absent in entry {self.entry_id}")
        atoms_m = self.model_primary_atoms[model]
        declared_seqs = [p.label_seq_id for p in ch.positions]
        observed_seqs = {seq for (cid, seq, _an) in atoms_m if cid == ch.label_asym_id}
        ca_pts = [
            atoms_m[(ch.label_asym_id, seq, "CA")]
            for seq in declared_seqs
            if (ch.label_asym_id, seq, "CA") in atoms_m
        ]
        ca_rg: float | None = None
        if ca_pts:
            arr = np.asarray(ca_pts, dtype=np.float64)
            center = arr.mean(axis=0)
            diffs = arr - center
            ca_rg = float(np.sqrt(np.mean(np.sum(diffs * diffs, axis=1))))
        complete_bb = sum(
            all((ch.label_asym_id, seq, an) in atoms_m for an in _BACKBONE_ATOMS)
            for seq in declared_seqs
        )
        return {
            "schema": "gx.deposited-backbone-qc/2",
            "view_schema": self.schema,
            "entry": self.entry_id,
            "chain": ch.label_asym_id,
            "entity": ch.entity_id,
            "polymer_type": ch.polymer_type,
            "input_sha256": self.input_sha256,
            "parser": self.parser_backend,
            "altloc_policy": self.altloc_policy,
            "declared_residues": ch.declared_positions,
            "model_count": len(self.model_nums),
            "model": model,
            "observed_residues": len(observed_seqs),
            "alt_positions": ch.alt_positions,
            "ca_count": len(ca_pts),
            "complete_backbones": complete_bb,
            "missing_label_positions": sorted(set(declared_seqs) - observed_seqs),
            "ca_radius_of_gyration_A": ca_rg,
            "skipped_atom_records": len({
                (s.source.category, s.source.row_index)
                for s in self.skipped_records
                if s.source.category == "_atom_site"
            }),
        }

    def macrocycle_summary(self, *, chain_id: str | None = None, max_residues: int = 64) -> dict[str, Any]:
        """Compute head-to-tail macrocycle closure, endpoint geometry, and non-neighbor heavy-atom contacts."""
        ch = self._select_single_chain(chain_id)
        if ch.declared_positions > max_residues:
            raise ValueError(
                f"out_of_scope: short-peptide ring summary supports up to {max_residues} positions, "
                f"got {ch.declared_positions}"
            )
        seq_map = {p.label_seq_id: p.mon_id for p in ch.positions}
        first, last = min(seq_map), max(seq_map)
        expected = {
            (ch.label_asym_id, first, seq_map[first], "N"),
            (ch.label_asym_id, last, seq_map[last], "C"),
        }
        closure_ids = [
            conn.conn_id
            for conn in self.connections
            if conn.conn_type == "covale"
            and conn.partner1.symmetry.status == "present"
            and conn.partner1.symmetry.value == "1_555"
            and conn.partner2.symmetry.status == "present"
            and conn.partner2.symmetry.value == "1_555"
            and {
                (conn.partner1.label_asym_id, conn.partner1.label_seq_id, conn.partner1.label_comp_id, conn.partner1.label_atom_id),
                (conn.partner2.label_asym_id, conn.partner2.label_seq_id, conn.partner2.label_comp_id, conn.partner2.label_atom_id),
            } == expected
        ]
        positions_sorted = sorted(seq_map)
        neighbors = {
            tuple(sorted((p, q)))
            for p, q in zip(positions_sorted, positions_sorted[1:] + positions_sorted[:1])
        }
        model_records: list[dict[str, Any]] = []
        for m in self.model_nums:
            atoms_m = self.model_primary_atoms[m]
            ep_keys = [
                (ch.label_asym_id, last, "CA"),
                (ch.label_asym_id, last, "C"),
                (ch.label_asym_id, first, "N"),
                (ch.label_asym_id, first, "CA"),
            ]
            ca_last, carbon, nitrogen, ca_first = [atoms_m.get(k) for k in ep_keys]
            by_pos: dict[int, list[tuple[float, float, float]]] = defaultdict(list)
            for (cid, seq, _an), pt in atoms_m.items():
                if cid == ch.label_asym_id:
                    by_pos[seq].append(pt)
            pairs_tested = 0
            close_pairs = 0
            pos_arrays = {
                seq: np.asarray(pts, dtype=np.float64)
                for seq, pts in by_pos.items()
                if pts
            }
            for i, p in enumerate(positions_sorted):
                arr_p = pos_arrays.get(p)
                if arr_p is None:
                    continue
                for q in positions_sorted[i + 1:]:
                    if (p, q) in neighbors:
                        continue
                    arr_q = pos_arrays.get(q)
                    if arr_q is None:
                        continue
                    diff = arr_p[:, None, :] - arr_q[None, :, :]
                    d2 = np.sum(diff * diff, axis=-1)
                    pairs_tested += int(d2.size)
                    close_pairs += int(np.sum(d2 < 4.0))
            model_records.append({
                "model": m,
                "mapped_endpoint_atoms": sum(k in atoms_m for k in ep_keys),
                "endpoint_atom_denominator": 4,
                "distance_A": _dist_np(carbon, nitrogen) if (carbon and nitrogen) else None,
                "ca_c_n_deg": _angle_np(ca_last, carbon, nitrogen) if (ca_last and carbon and nitrogen) else None,
                "c_n_ca_deg": _angle_np(carbon, nitrogen, ca_first) if (carbon and nitrogen and ca_first) else None,
                "heavy_pairs_lt_2_A": close_pairs,
                "nonneighbor_heavy_pair_denominator": pairs_tested,
            })
        return {
            "schema": "gx.deposited-macrocycle-qc/2",
            "view_schema": self.schema,
            "entry": self.entry_id,
            "chain": ch.label_asym_id,
            "entity": ch.entity_id,
            "polymer_type": ch.polymer_type,
            "input_sha256": self.input_sha256,
            "parser": self.parser_backend,
            "altloc_policy": self.altloc_policy,
            "declared_residues": ch.declared_positions,
            "model_count": len(self.model_nums),
            "declared_closure": int(bool(closure_ids)),
            "closure_link_ids": closure_ids,
            "topology": "declared_head_to_tail" if closure_ids else "missing_head_to_tail_declaration",
            "endpoint_mapping": [
                {"label_asym_id": ch.label_asym_id, "label_seq_id": pos, "comp_id": seq_map[pos], "atom_id": an}
                for pos, an in ((last, "CA"), (last, "C"), (first, "N"), (first, "CA"))
            ],
            "residue_chemistry": [
                {
                    "label_seq_id": p.label_seq_id,
                    "comp_id": p.mon_id,
                    "type": p.comp_type.value,
                    "type_status": p.comp_type.status,
                    "type_source": p.comp_type.source.to_dict(),
                }
                for p in ch.positions
            ],
            "models": model_records,
            "mapped_models": sum(row["mapped_endpoint_atoms"] == 4 for row in model_records),
            "model_1_distance_A": next(row["distance_A"] for row in model_records if row["model"] == 1),
        }

    def polymer_record_summary(self, *, require_experimental_method: bool = True) -> dict[str, Any]:
        """Compute deposited polymer numbering, positive-occupancy observation, altloc, and disulfide inventory."""
        if require_experimental_method:
            if not self.experimental_methods or not any(
                any(w in m.upper() for w in ("DIFFRACTION", "NMR", "MICROSCOPY"))
                for m in self.experimental_methods
            ):
                raise ValueError("out_of_scope: requires a deposited diffraction, NMR or microscopy experiment")
        chain_map = {c.label_asym_id: c for c in self.chains}
        pos_map = {
            (c.label_asym_id, p.label_seq_id): p
            for c in self.chains
            for p in c.positions
        }
        disulf_out: list[dict[str, Any]] = []
        for conn in self.connections:
            if conn.conn_type != "disulf":
                continue
            partners_out: list[dict[str, Any]] = []
            for ptnr in (conn.partner1, conn.partner2):
                pdict: dict[str, Any] = {
                    "label_asym_id": ptnr.label_asym_id,
                    "label_seq_id": str(ptnr.label_seq_id) if ptnr.label_seq_id is not None else None,
                    "label_comp_id": ptnr.label_comp_id,
                    "label_atom_id": ptnr.label_atom_id,
                    "symmetry": ptnr.symmetry.value,
                    "symmetry_status": ptnr.symmetry.status,
                    "symmetry_source": ptnr.symmetry.source.to_dict(),
                    "auth_asym_id": ptnr.auth_asym_id,
                    "auth_seq_id": ptnr.auth_seq_id,
                    "label_alt_id": ptnr.label_alt_id.value,
                    "label_alt_id_status": ptnr.label_alt_id.status,
                    "pdb_ins_code": ptnr.pdb_ins_code.value,
                    "pdb_ins_code_status": ptnr.pdb_ins_code.status,
                }
                if ptnr.label_asym_id in chain_map and ptnr.label_seq_id is not None:
                    pos = pos_map.get((ptnr.label_asym_id, ptnr.label_seq_id))
                    if pos is None or pos.mon_id != ptnr.label_comp_id:
                        raise ValueError(
                            f"Connection {conn.conn_id} disagrees with polymer position "
                            f"({ptnr.label_asym_id}, {ptnr.label_seq_id})"
                        )
                    alt_recs = pos.model1_atom_alt_records.get(ptnr.label_atom_id, ())
                    alts = pos.model1_atom_alts.get(ptnr.label_atom_id, ())
                    pdict["model_1_atom_alt_ids"] = list(alts)
                    if ptnr.label_alt_id.status != "present":
                        pdict["model_1_atom_observed"] = bool(alt_recs)
                    else:
                        pdict["model_1_atom_observed"] = any(
                            rec.status == "present" and rec.value == ptnr.label_alt_id.value
                            for rec in alt_recs
                        )
                partners_out.append(pdict)
            disulf_out.append({
                "id": conn.conn_id,
                "type": conn.conn_type_raw,
                "deposited_distance_A": conn.deposited_distance_A.value,
                "deposited_distance_status": conn.deposited_distance_A.status,
                "partners": partners_out,
                "source": conn.source.to_dict(),
            })
        chains_out: list[dict[str, Any]] = []
        for c in self.chains:
            pos_rows = [
                {
                    "label_seq_id": p.label_seq_id,
                    "mon_id": p.mon_id,
                    "pdb_strand_id": p.pdb_strand_id.value,
                    "pdb_seq_num": p.pdb_seq_num.value,
                    "auth_seq_num": p.auth_seq_num.value,
                    "pdb_ins_code": p.pdb_ins_code.value,
                    "pdb_ins_code_status": p.pdb_ins_code.status,
                    "observed": p.observed,
                    "atom_site_author": dict(p.atom_site_author) if p.atom_site_author is not None else None,
                    "named_alt_ids": list(p.named_alt_ids),
                }
                for p in c.positions
            ]
            chains_out.append({
                "label_asym_id": c.label_asym_id,
                "entity_id": c.entity_id,
                "polymer_type": c.polymer_type,
                "declared_positions": c.declared_positions,
                "observed_positions": c.observed_positions,
                "alt_positions": c.alt_positions,
                "positions": pos_rows,
            })
        return {
            "schema": "gx.deposited-polymer-record-qc/2",
            "view_schema": self.schema,
            "entry": self.entry_id,
            "model": 1,
            "experimental_methods": list(self.experimental_methods),
            "experimental_methods_status": self.experimental_methods_status,
            "input_sha256": self.input_sha256,
            "parser": self.parser_backend,
            "altloc_policy": self.altloc_policy,
            "declared_positions": sum(c.declared_positions for c in self.chains),
            "observed_positions": sum(c.observed_positions for c in self.chains),
            "alt_positions": sum(c.alt_positions for c in self.chains),
            "disulfide_records": len(disulf_out),
            "struct_conn_present": self.struct_conn_present,
            "chains": chains_out,
            "disulfides": disulf_out,
        }


def runtime_observation_payload() -> dict[str, Any]:
    """Build worker-side self-reported runtime observation payload (`gx-runtime-observation.json`)."""
    from . import VERSION
    return {
        "schema": "gx.worker_runtime_observation/1",
        "python_executable": sys.executable,
        "sys_prefix": sys.prefix,
        "python_version": ".".join(map(str, sys.version_info[:3])),
        "gx_bio_entity_version": VERSION,
        "gx_bio_entity_file": str(Path(__file__).resolve()),
        "gemmi_version": gemmi.__version__,
        "numpy_version": np.__version__,
    }


def _classify_token(raw_tok: str | None, *, category: str, row_index: int | None, column: str) -> FieldValue:
    loc = SourceLocation(category=category, row_index=row_index, column=column)
    if raw_tok is None or raw_tok == ".":
        return FieldValue(status="missing", value=None, source=loc)
    if raw_tok == "?":
        return FieldValue(status="unknown", value=None, source=loc)
    return FieldValue(status="present", value=gemmi.cif.as_string(raw_tok), source=loc)


def _dist_np(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    va = np.asarray(a, dtype=np.float64)
    vb = np.asarray(b, dtype=np.float64)
    return float(np.linalg.norm(va - vb))


def _angle_np(
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    c: tuple[float, float, float],
) -> float | None:
    va = np.asarray(a, dtype=np.float64) - np.asarray(b, dtype=np.float64)
    vc = np.asarray(c, dtype=np.float64) - np.asarray(b, dtype=np.float64)
    denom = float(np.linalg.norm(va) * np.linalg.norm(vc))
    if denom == 0.0:
        return None
    cos_v = float(np.clip(np.dot(va, vc) / denom, -1.0, 1.0))
    return float(math.degrees(math.acos(cos_v)))


def _table_rows(block: gemmi.cif.Block, prefix: str, cols: list[str]) -> list[tuple[str | None, ...]]:
    """Read raw CIF tokens for `cols` under `prefix` (handling single-value & loop categories uniformly)."""
    present_idx = []
    present_cols = []
    for i, col in enumerate(cols):
        tag = prefix + col
        if block.find_values(tag):
            present_idx.append(i)
            present_cols.append(col)
    if not present_cols:
        return []
    tbl = block.find(prefix, present_cols)
    rows: list[tuple[str | None, ...]] = []
    for row in tbl:
        vals: list[str | None] = [None] * len(cols)
        for pos, col_i in enumerate(present_idx):
            vals[col_i] = row[pos]
        rows.append(tuple(vals))
    return rows


def load_deposited_mmcif(path: str | Path) -> DepositedEntryView:
    """Parse a deposited mmCIF file via `gemmi.cif` into an immutable `DepositedEntryView`."""
    from . import VERSION

    cif_path = Path(path)
    raw_bytes = cif_path.read_bytes()
    input_sha = hashlib.sha256(raw_bytes).hexdigest()
    doc = gemmi.cif.read_string(raw_bytes.decode("utf-8"))
    if len(doc) == 0:
        raise ValueError(f"Empty mmCIF document: {cif_path.name}")
    block = doc[0]

    entry_raw = block.find_value("_entry.id")
    if entry_raw is None or entry_raw in (".", "?"):
        raise ValueError(f"missing: _entry.id absent in {cif_path.name}")
    entry_id = gemmi.cif.as_string(entry_raw)

    # Experimental methods
    exptl_rows = _table_rows(block, "_exptl.", ["method"])
    exptl_methods: list[str] = []
    exptl_status = "missing"
    for r_i, (m_tok,) in enumerate(exptl_rows):
        fv = _classify_token(m_tok, category="_exptl", row_index=r_i, column="method")
        if fv.status == "present" and fv.value:
            exptl_methods.append(str(fv.value))
            exptl_status = "present"
        elif fv.status == "unknown" and exptl_status == "missing":
            exptl_status = "unknown"

    # Chemical component types (preserve exact status & row_index for every declared _chem_comp row)
    chem_types: dict[str, FieldValue] = {}
    for r_i, (cid_tok, ctype_tok) in enumerate(_table_rows(block, "_chem_comp.", ["id", "type"])):
        cid_fv = _classify_token(cid_tok, category="_chem_comp", row_index=r_i, column="id")
        if cid_fv.status != "present":
            continue
        chem_types[str(cid_fv.value)] = _classify_token(ctype_tok, category="_chem_comp", row_index=r_i, column="type")

    # Polypeptide entities (case-insensitive polypeptide* — matches bare "polypeptide", "polypeptide(L)", "polypeptide(D)")
    poly_entities: dict[str, str] = {}
    scope_diags: list[str] = []
    for r_i, (eid_tok, kind_tok) in enumerate(_table_rows(block, "_entity_poly.", ["entity_id", "type"])):
        if eid_tok in (None, ".", "?") or kind_tok in (None, ".", "?"):
            continue
        eid = gemmi.cif.as_string(eid_tok)
        kind = gemmi.cif.as_string(kind_tok)
        if kind.lower().startswith("polypeptide"):
            poly_entities[eid] = kind
        else:
            scope_diags.append(f"out_of_scope:_entity_poly[{r_i}]:entity={eid}:type={kind}")

    # Label chains mapped to polypeptide entities
    chain_defs: list[tuple[str, str, int]] = []
    chain_to_entity: dict[str, str] = {}
    for r_i, (cid_tok, eid_tok) in enumerate(_table_rows(block, "_struct_asym.", ["id", "entity_id"])):
        if cid_tok in (None, ".", "?") or eid_tok in (None, ".", "?"):
            continue
        cid = gemmi.cif.as_string(cid_tok)
        eid = gemmi.cif.as_string(eid_tok)
        if eid in poly_entities:
            chain_defs.append((cid, eid, r_i))
            chain_to_entity[cid] = eid
    if not chain_defs:
        raise ValueError("out_of_scope: no polypeptide chains found in deposited mmCIF entry")

    # Declared sequence per entity
    entity_seq: dict[tuple[str, int], tuple[str, int]] = {}
    for r_i, (eid_tok, num_tok, mon_tok) in enumerate(_table_rows(block, "_entity_poly_seq.", ["entity_id", "num", "mon_id"])):
        if eid_tok in (None, ".", "?") or num_tok in (None, ".", "?") or mon_tok in (None, ".", "?"):
            continue
        eid = gemmi.cif.as_string(eid_tok)
        if eid not in poly_entities:
            continue
        num = int(gemmi.cif.as_string(num_tok))
        mon = gemmi.cif.as_string(mon_tok)
        if (eid, num) in entity_seq:
            raise ValueError(f"out_of_scope: microheterogeneous or duplicate sequence position ({eid}, {num})")
        entity_seq[(eid, num)] = (mon, r_i)

    # Optional/standard `_pdbx_poly_seq_scheme` numbering table
    scheme_cols = ["asym_id", "entity_id", "seq_id", "mon_id", "pdb_strand_id", "pdb_seq_num", "auth_seq_num", "pdb_ins_code"]
    scheme_map: dict[tuple[str, int], tuple[int, tuple[str | None, ...]]] = {}
    for r_i, row in enumerate(_table_rows(block, "_pdbx_poly_seq_scheme.", scheme_cols)):
        cid_tok, eid_tok, seq_tok, mon_tok = row[:4]
        if any(t in (None, ".", "?") for t in (cid_tok, eid_tok, seq_tok, mon_tok)):
            continue
        cid = gemmi.cif.as_string(cid_tok)
        if cid not in chain_to_entity:
            continue
        eid = gemmi.cif.as_string(eid_tok)
        seq_i = int(gemmi.cif.as_string(seq_tok))
        mon = gemmi.cif.as_string(mon_tok)
        key = (cid, seq_i)
        if key in scheme_map or chain_to_entity[cid] != eid or entity_seq.get((eid, seq_i), (None, -1))[0] != mon:
            raise ValueError(f"Sequence scheme disagrees with deposited entity or repeats position {key}")
        scheme_map[key] = (r_i, row)

    # `_atom_site` heavy-atom parsing across all models (strict H/D/T filter, missing/unknown '.'/'?' skip, altloc tracking)
    atom_cols = [
        "pdbx_PDB_model_num", "label_asym_id", "label_entity_id", "label_seq_id", "label_comp_id",
        "label_atom_id", "type_symbol", "label_alt_id", "occupancy", "Cartn_x", "Cartn_y", "Cartn_z",
        "auth_asym_id", "auth_seq_id", "pdbx_PDB_ins_code",
    ]
    skipped: list[SkippedRecord] = []
    # Per model -> (chain, seq, atom) -> (rank, xyz)
    model_primary_raw: dict[int, dict[tuple[str, int, str], tuple[tuple[int, float, str], tuple[float, float, float]]]] = defaultdict(dict)
    # Model 1 per (chain, seq) -> atom -> {(status, decoded_val): FieldValue}
    m1_sites: dict[tuple[str, int], dict[str, dict[tuple[str, str | None], FieldValue]]] = defaultdict(lambda: defaultdict(dict))
    m1_author_keys: dict[tuple[str, int], tuple[tuple[str, str | None], tuple[str, str | None], tuple[str, str | None]]] = {}
    m1_authors: dict[tuple[str, int], tuple[str, str, str]] = {}

    for r_i, row in enumerate(_table_rows(block, "_atom_site.", atom_cols)):
        (m_tok, c_tok, e_tok, s_tok, comp_tok, an_tok, el_tok, alt_tok,
         occ_tok, x_tok, y_tok, z_tok, a_asym_tok, a_seq_tok, a_ins_tok) = row
        if c_tok in (None, ".", "?") or e_tok in (None, ".", "?"):
            continue
        cid = gemmi.cif.as_string(c_tok)
        eid = gemmi.cif.as_string(e_tok)
        if cid not in chain_to_entity:
            continue
        if chain_to_entity[cid] != eid:
            raise ValueError(f"Atom row {r_i} entity {eid!r} disagrees with chain {cid!r}")
        el = gemmi.cif.as_string(el_tok).upper() if el_tok not in (None, ".", "?") else ""
        if el in _HYDROGEN_ELEMENTS:
            skipped.append(SkippedRecord(reason="hydrogen_isotope", detail=f"element={el}", source=SourceLocation("_atom_site", r_i, "type_symbol")))
            continue
        req_cells = (
            ("pdbx_PDB_model_num", m_tok),
            ("label_seq_id", s_tok),
            ("label_comp_id", comp_tok),
            ("label_atom_id", an_tok),
            ("occupancy", occ_tok),
            ("Cartn_x", x_tok),
            ("Cartn_y", y_tok),
            ("Cartn_z", z_tok),
        )
        bad_fvs = [
            _classify_token(tok, category="_atom_site", row_index=r_i, column=col)
            for col, tok in req_cells
            if tok in (None, ".", "?")
        ]
        if bad_fvs:
            for fv in bad_fvs:
                skipped.append(SkippedRecord(
                    reason=fv.status,
                    detail=f"{fv.source.column} is {fv.status}",
                    source=fv.source,
                ))
            continue
        occ = float(gemmi.cif.as_string(occ_tok))
        xyz = (float(gemmi.cif.as_string(x_tok)), float(gemmi.cif.as_string(y_tok)), float(gemmi.cif.as_string(z_tok)))
        if not math.isfinite(occ) or not (0.0 <= occ <= 1.0) or not all(math.isfinite(v) for v in xyz):
            raise ValueError(f"Nonfinite coordinate or invalid occupancy at _atom_site row {r_i}")
        if occ == 0.0:
            skipped.append(SkippedRecord(reason="zero_occupancy", detail="occupancy=0", source=SourceLocation("_atom_site", r_i, "occupancy")))
            continue
        m_num = int(gemmi.cif.as_string(m_tok))
        seq_i = int(gemmi.cif.as_string(s_tok))
        comp = gemmi.cif.as_string(comp_tok)
        aname = gemmi.cif.as_string(an_tok)
        expected_comp = entity_seq.get((eid, seq_i), (None, -1))[0]
        if expected_comp != comp:
            raise ValueError(f"Coordinate residue {comp!r} disagrees with declared polymer ({eid}, {seq_i})={expected_comp!r}")
        alt_fv = _classify_token(alt_tok, category="_atom_site", row_index=r_i, column="label_alt_id")
        alt_clean = str(alt_fv.value) if alt_fv.status == "present" else ""
        rank = (0 if alt_clean == "" else 1, -occ, alt_clean)
        cur = model_primary_raw[m_num].get((cid, seq_i, aname))
        if cur is None or rank < cur[0]:
            model_primary_raw[m_num][(cid, seq_i, aname)] = (rank, xyz)
        if m_num == 1:
            key = (cid, seq_i)
            alt_key = (alt_fv.status, alt_fv.value)
            if alt_key in m1_sites[key][aname]:
                raise ValueError(f"Duplicate model-1 atom site {key}, {aname}, {alt_key}")
            m1_sites[key][aname][alt_key] = alt_fv
            fv_a_asym = _classify_token(a_asym_tok, category="_atom_site", row_index=r_i, column="auth_asym_id")
            fv_a_seq = _classify_token(a_seq_tok, category="_atom_site", row_index=r_i, column="auth_seq_id")
            fv_a_ins = _classify_token(a_ins_tok, category="_atom_site", row_index=r_i, column="pdbx_PDB_ins_code")
            author_key = (
                (fv_a_asym.status, fv_a_asym.value),
                (fv_a_seq.status, fv_a_seq.value),
                (fv_a_ins.status, fv_a_ins.value),
            )
            if m1_author_keys.setdefault(key, author_key) != author_key:
                raise ValueError(f"Inconsistent author mapping within observed position {key}")
            m1_authors[key] = (
                str(fv_a_asym.value) if fv_a_asym.status == "present" else ("." if fv_a_asym.status == "missing" else "?"),
                str(fv_a_seq.value) if fv_a_seq.status == "present" else ("." if fv_a_seq.status == "missing" else "?"),
                str(fv_a_ins.value) if fv_a_ins.status == "present" else ("." if fv_a_ins.status == "missing" else "?"),
            )

    if 1 not in model_primary_raw:
        raise ValueError(f"missing: no model 1 polymer coordinates in entry {entry_id}")

    frozen_models = MappingProxyType({
        m: MappingProxyType({k: pt for k, (_rank, pt) in sorted(atoms.items())})
        for m, atoms in sorted(model_primary_raw.items())
    })
    m1_by_pos: dict[tuple[str, int], dict[str, tuple[float, float, float]]] = defaultdict(dict)
    for (c2, s2, an), pt in frozen_models[1].items():
        m1_by_pos[(c2, s2)][an] = pt

    def _alt_sort_key(fv: FieldValue) -> tuple[int, str]:
        if fv.status == "present":
            return (0, str(fv.value))
        return (1 if fv.status == "missing" else 2, "")

    def _alt_display(fv: FieldValue) -> str:
        if fv.status == "present":
            return str(fv.value)
        return "." if fv.status == "missing" else "?"

    # Build frozen DepositedChain objects
    chains_out: list[DepositedChain] = []
    for cid, eid, ch_row_i in chain_defs:
        seq_nums = sorted(num for (se, num) in entity_seq if se == eid)
        if len(seq_nums) < 2:
            raise ValueError(f"out_of_scope: chain {cid!r} has fewer than 2 declared positions ({len(seq_nums)})")
        pos_list: list[DepositedPosition] = []
        for seq_i in seq_nums:
            mon, seq_row_i = entity_seq[(eid, seq_i)]
            key = (cid, seq_i)
            sch_info = scheme_map.get(key)
            if sch_info is not None:
                sch_row_i, sch_row = sch_info
                fv_strand = _classify_token(sch_row[4], category="_pdbx_poly_seq_scheme", row_index=sch_row_i, column="pdb_strand_id")
                fv_pdb_num = _classify_token(sch_row[5], category="_pdbx_poly_seq_scheme", row_index=sch_row_i, column="pdb_seq_num")
                fv_auth_num = _classify_token(sch_row[6], category="_pdbx_poly_seq_scheme", row_index=sch_row_i, column="auth_seq_num")
                fv_ins = _classify_token(sch_row[7], category="_pdbx_poly_seq_scheme", row_index=sch_row_i, column="pdb_ins_code")
            else:
                loc_m = SourceLocation("_pdbx_poly_seq_scheme", None, None)
                fv_strand = FieldValue("missing", None, loc_m)
                fv_pdb_num = FieldValue("missing", None, loc_m)
                fv_auth_num = FieldValue("missing", None, loc_m)
                fv_ins = FieldValue("missing", None, loc_m)
            fv_ct = chem_types.get(mon) or FieldValue(
                "missing",
                None,
                SourceLocation("_chem_comp", None, "type"),
            )
            observed = key in m1_authors
            author_map = (
                MappingProxyType({
                    "auth_asym_id": m1_authors[key][0],
                    "auth_seq_id": m1_authors[key][1],
                    "pdbx_PDB_ins_code": m1_authors[key][2],
                })
                if observed else None
            )
            site_dict = m1_sites.get(key, {})
            named_alts = tuple(sorted({
                str(fv.value)
                for alts in site_dict.values()
                for fv in alts.values()
                if fv.status == "present"
            }))
            m1_atom_alt_recs = MappingProxyType({
                an: tuple(sorted(alts.values(), key=_alt_sort_key))
                for an, alts in sorted(site_dict.items())
            })
            m1_atom_alts = MappingProxyType({
                an: tuple(_alt_display(fv) for fv in recs)
                for an, recs in m1_atom_alt_recs.items()
            })
            m1_prim = MappingProxyType(dict(m1_by_pos.get(key, {})))
            pos_list.append(DepositedPosition(
                label_asym_id=cid,
                entity_id=eid,
                label_seq_id=seq_i,
                mon_id=mon,
                comp_type=fv_ct,
                pdb_strand_id=fv_strand,
                pdb_seq_num=fv_pdb_num,
                auth_seq_num=fv_auth_num,
                pdb_ins_code=fv_ins,
                observed=observed,
                atom_site_author=author_map,
                named_alt_ids=named_alts,
                model1_atom_alt_records=m1_atom_alt_recs,
                model1_atom_alts=m1_atom_alts,
                model1_primary_atoms=m1_prim,
                source=SourceLocation("_entity_poly_seq", seq_row_i, "num"),
            ))
        chains_out.append(DepositedChain(
            label_asym_id=cid,
            entity_id=eid,
            polymer_type=poly_entities[eid],
            positions=tuple(pos_list),
            declared_positions=len(pos_list),
            observed_positions=sum(p.observed for p in pos_list),
            alt_positions=sum(bool(p.named_alt_ids) for p in pos_list),
            source=SourceLocation("_struct_asym", ch_row_i, "id"),
        ))

    # `_struct_conn` connections (case-insensitive conn_type_id)
    conn_cols = [
        "id", "conn_type_id",
        "ptnr1_label_asym_id", "ptnr1_label_seq_id", "ptnr1_label_comp_id", "ptnr1_label_atom_id", "ptnr1_symmetry", "ptnr1_auth_asym_id", "ptnr1_auth_seq_id",
        "ptnr2_label_asym_id", "ptnr2_label_seq_id", "ptnr2_label_comp_id", "ptnr2_label_atom_id", "ptnr2_symmetry", "ptnr2_auth_asym_id", "ptnr2_auth_seq_id",
        "pdbx_dist_value", "pdbx_ptnr1_label_alt_id", "pdbx_ptnr2_label_alt_id", "pdbx_ptnr1_PDB_ins_code", "pdbx_ptnr2_PDB_ins_code",
    ]
    conn_rows = _table_rows(block, "_struct_conn.", conn_cols)
    struct_conn_present = bool(conn_rows) or bool(block.find_values("_struct_conn.id"))
    conns_out: list[DepositedConnection] = []
    for r_i, row in enumerate(conn_rows):
        cid_tok, ctype_tok = row[0], row[1]
        if cid_tok in (None, ".", "?") or ctype_tok in (None, ".", "?"):
            continue
        conn_id = gemmi.cif.as_string(cid_tok)
        ctype_raw = gemmi.cif.as_string(ctype_tok)

        def _make_partner(offset: int, alt_tok: str | None, ins_tok: str | None, pfx: str) -> DepositedConnectionPartner:
            p_asym = gemmi.cif.as_string(row[offset]) if row[offset] not in (None, ".", "?") else ""
            p_seq = int(gemmi.cif.as_string(row[offset + 1])) if row[offset + 1] not in (None, ".", "?") else None
            p_comp = gemmi.cif.as_string(row[offset + 2]) if row[offset + 2] not in (None, ".", "?") else ""
            p_atom = gemmi.cif.as_string(row[offset + 3]) if row[offset + 3] not in (None, ".", "?") else ""
            p_sym = _classify_token(row[offset + 4], category="_struct_conn", row_index=r_i, column=f"{pfx}_symmetry")
            p_a_asym = gemmi.cif.as_string(row[offset + 5]) if row[offset + 5] not in (None, ".", "?") else ""
            p_a_seq = gemmi.cif.as_string(row[offset + 6]) if row[offset + 6] not in (None, ".", "?") else ""
            return DepositedConnectionPartner(
                label_asym_id=p_asym,
                label_seq_id=p_seq,
                label_comp_id=p_comp,
                label_atom_id=p_atom,
                symmetry=p_sym,
                auth_asym_id=p_a_asym,
                auth_seq_id=p_a_seq,
                label_alt_id=_classify_token(alt_tok, category="_struct_conn", row_index=r_i, column=f"pdbx_{pfx}_label_alt_id"),
                pdb_ins_code=_classify_token(ins_tok, category="_struct_conn", row_index=r_i, column=f"pdbx_{pfx}_PDB_ins_code"),
            )

        conns_out.append(DepositedConnection(
            conn_id=conn_id,
            conn_type_raw=ctype_raw,
            conn_type=ctype_raw.lower(),
            partner1=_make_partner(2, row[17], row[19], "ptnr1"),
            partner2=_make_partner(9, row[18], row[20], "ptnr2"),
            deposited_distance_A=_classify_token(row[16], category="_struct_conn", row_index=r_i, column="pdbx_dist_value"),
            source=SourceLocation("_struct_conn", r_i, "id"),
        ))

    return DepositedEntryView(
        schema=DEPOSITED_VIEW_SCHEMA,
        entry_id=entry_id,
        input_sha256=input_sha,
        parser_backend=f"gx_bio_entity {VERSION} (gemmi {gemmi.__version__}, numpy {np.__version__})",
        gemmi_version=gemmi.__version__,
        numpy_version=np.__version__,
        gx_bio_entity_version=VERSION,
        altloc_policy=ALTLOC_POLICY,
        experimental_methods=tuple(exptl_methods),
        experimental_methods_status=exptl_status,
        model_nums=tuple(sorted(frozen_models)),
        chains=tuple(chains_out),
        connections=tuple(conns_out),
        struct_conn_present=struct_conn_present,
        chem_comp_types=MappingProxyType(chem_types),
        model_primary_atoms=frozen_models,
        skipped_records=tuple(skipped),
        scope_diagnostics=tuple(scope_diags),
    )
