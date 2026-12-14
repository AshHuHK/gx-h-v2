"""Shared structure-reading, .trb mapping, and orthogonal fold-request delegation for RFDpoly & NA-MPNN.

Delegates structure parsing, chain-role resolution, canonical model projection/restoration, and
AF3/Protenix fold-request serialization strictly to GX's shared `gx_struct_math` (backed by Gemmi 0.7.5)
so plugin outputs and GX settlement always see the exact same chains, polymer types, residues, and sequences.
"""
from __future__ import annotations

import hashlib
import math
import pickle
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence


def load_gx_struct_math(structure_lib: Path):
    lib_str = str(structure_lib.resolve())
    if lib_str not in sys.path:
        sys.path.insert(0, lib_str)
    import gx_struct_math as sm  # type: ignore[import-not-found]
    return sm


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_bool(val: str) -> bool:
    low = str(val).strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise ValueError(f"Expected boolean string 'true' or 'false', got {val!r}")


def load_trb_ref_to_hal(trb_path: Path) -> dict[tuple[str, int], tuple[str, int]] | None:
    """Extract `(ref_chain, ref_resnum) -> (hal_chain, hal_resnum)` from an RFDpoly `.trb` file."""
    if not trb_path.is_file():
        return None
    try:
        with trb_path.open("rb") as fh:
            trb = pickle.load(fh)
    except Exception:
        return None
    if not isinstance(trb, Mapping):
        return None
    for ref_key, hal_key in (
        ("receptor_con_ref_pdb_idx", "receptor_con_hal_pdb_idx"),
        ("complex_con_ref_pdb_idx", "complex_con_hal_pdb_idx"),
        ("con_ref_pdb_idx", "con_hal_pdb_idx"),
    ):
        refs = trb.get(ref_key)
        hals = trb.get(hal_key)
        if refs and hals and len(refs) == len(hals):
            mapping: dict[tuple[str, int], tuple[str, int]] = {}
            for ref_item, hal_item in zip(refs, hals):
                mapping[(str(ref_item[0]), int(ref_item[1]))] = (str(hal_item[0]), int(hal_item[1]))
            if mapping:
                return mapping
    return None


def summarize_parsed_structure(
    sm,
    struct,
    *,
    receptor_chains: Sequence[str] = (),
    binder_chains: Sequence[str] = (),
    clash_cutoff: float = 2.0,
) -> dict[str, Any]:
    """Build a JSON-ready summary directly from a `gx_struct_math.ParsedStructure`."""
    nan_atoms = sum(1 for a in struct.raw_atoms if not a.located)
    chains_out: dict[str, Any] = {}
    for cid, ch in sorted(struct.chains.items()):
        pts = [a.coord for r in ch.residues for a in r.heavy_atoms()]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        zs = [p[2] for p in pts]
        res_nums = [r.auth_seq_id for r in ch.residues]
        chains_out[cid] = {
            "polymer_type": ch.polymer_type,
            "num_residues": ch.length,
            "min_resnum": min(res_nums) if res_nums else None,
            "max_resnum": max(res_nums) if res_nums else None,
            "sequence": ch.sequence,
            "valid_backbone_fraction": ch.valid_backbone_fraction,
            "valid_sidechain_atom_fraction": ch.valid_sidechain_atom_fraction,
            "sidechain_completeness": ch.sidechain_completeness,
            "all_atom_assessable": ch.all_atom_assessable,
            "bbox_span_angstrom": [
                round(max(xs) - min(xs), 3) if xs else 0.0,
                round(max(ys) - min(ys), 3) if ys else 0.0,
                round(max(zs) - min(zs), 3) if zs else 0.0,
            ],
        }

    receptors, lig_id, _ = sm.resolve_chain_roles(
        struct,
        receptor_chains=tuple(receptor_chains),
        binder_chains=tuple(binder_chains),
    )
    interface_info = None
    if lig_id and receptors:
        clash = sm.check_clashes_and_hotspots(
            struct,
            ligand_chain_id=lig_id,
            receptor_chain_id=receptors[0],
            receptor_chain_ids=receptors,
            clash_cutoff_angstrom=clash_cutoff,
            hotspot_contact_cutoff_angstrom=5.0,
            resolved_measurement=True,
        )
        rec_pts = [
            a.coord
            for rcid in receptors
            if (rc := struct.chain(rcid)) is not None
            for r in rc.residues
            for a in r.heavy_atoms()
        ]
        lig_ch = struct.chain(lig_id)
        lig_pts = [a.coord for r in lig_ch.residues for a in r.heavy_atoms()] if lig_ch else []
        c5 = 0
        min_d = math.inf
        for px, py, pz in rec_pts:
            for lx, ly, lz in lig_pts:
                d2 = (px - lx) ** 2 + (py - ly) ** 2 + (pz - lz) ** 2
                if d2 < 25.0:
                    c5 += 1
                    d = math.sqrt(d2)
                    if d < min_d:
                        min_d = d
        interface_info = {
            "receptor_chains": list(receptors),
            "binder_chain": lig_id,
            "heavy_atom_pairs_lt_5A": c5,
            "cross_interface_severe_clashes": clash["cross_interface_severe_clash_count"],
            "cross_interface_severe_clash_range": clash["cross_interface_severe_clash_count_range"],
            "clash_cutoff_angstrom": clash_cutoff,
            "min_heavy_atom_dist_A": round(min_d, 3) if math.isfinite(min_d) else None,
        }

    return {
        "atom_count": len(struct.raw_atoms),
        "nan_atoms": nan_atoms,
        "chains": chains_out,
        "receptor_chains": list(receptors),
        "binder_chain": lig_id,
        "interface": interface_info,
    }


def build_fold_requests(
    sm,
    *,
    name: str,
    parsed,
    receptor_chains: Sequence[str] = (),
    binder_chains: Sequence[str] = (),
    chain_order: Sequence[str] | None = None,
    sequence_overrides: Mapping[str, str] | None = None,
    seed: int = 1,
) -> dict[str, Any]:
    """Serialize AF3 and Protenix native requests via GX's shared `gx_struct_math` serializers.

    Preserves the full required chain manifest (including `X -> UNK/N/DN` and Protenix explicit `"id"`).
    If a backend cannot express any required chain, only that backend's request is skipped with an
    explicit reason — never silently dropping a chain.
    """
    chain_manifest = sm.build_handoff_chain_list(
        parsed,
        receptor_chains=receptor_chains,
        binder_chains=binder_chains,
        chain_order=chain_order,
    )
    if sequence_overrides:
        updated: list[dict[str, Any]] = []
        for entry in chain_manifest:
            cid = entry["chain_id"]
            if cid in sequence_overrides and sequence_overrides[cid]:
                seq = str(sequence_overrides[cid]).strip().upper()
                updated.append({**entry, "sequence": seq, "length": len(seq)})
            else:
                updated.append(dict(entry))
        chain_manifest = updated

    af3_req, af3_skip = sm.serialize_af3_request(name=name, chains=chain_manifest, seed=seed)
    protenix_req, protenix_skip = sm.serialize_protenix_request(name=name, chains=chain_manifest)
    return {
        "chains": chain_manifest,
        "af3_request": af3_req,
        "af3_skip_reason": af3_skip,
        "protenix_request": protenix_req,
        "protenix_skip_reason": protenix_skip,
    }


def build_fold_requests_bio_entity(
    *,
    name: str,
    structure_path: Path,
    target_spec: Mapping[str, Any] | None = None,
    receptor_chains: Sequence[str] = (),
    binder_chains: Sequence[str] = (),
    sequence_overrides: Mapping[str, str] | None = None,
    seed: int = 1,
    ccd_pkl_path: Path | None = None,
) -> dict[str, Any]:
    """Delegate directly to unified `gx_bio_entity.reconcile_and_handoff`."""
    import gx_bio_entity as gbe  # type: ignore[import-not-found]
    return gbe.reconcile_and_handoff(
        structure_path,
        name=name,
        target_spec=target_spec,
        binder_chains=binder_chains,
        receptor_chains=receptor_chains,
        sequence_overrides=sequence_overrides,
        seed=seed,
        ccd_pkl_path=ccd_pkl_path,
    )
