"""Water-clean, instance-scoped interface geometry and receptor conservation on BoundSelection.

Consumes the exact heavy-atom coordinate arrays already selected in BoundSelection:
  - Waters and unselected bystander ligands/subchains never enter distance calculations.
  - Missing measurements remain `None` (never cast to `0` for ranking).
  - Receptor conservation evaluates ONLY locked receptor entities (never tainted by binder mismatch).
"""
from __future__ import annotations

from typing import Any

import numpy as np

from .select import BoundSelection


def compute_interface_metrics(
    selection: BoundSelection,
    *,
    clash_cutoff_angstrom: float = 2.0,
    contact_cutoff_angstrom: float = 5.0,
) -> dict[str, Any]:
    """Compute cross-interface distances, contacts, and severe clashes from BoundSelection."""
    binder_arrays = [
        e.instance.heavy_coords
        for e in selection.binders()
        if e.instance is not None and e.instance.heavy_coords.shape[0] > 0
    ]
    receptor_arrays = [
        e.instance.heavy_coords
        for e in selection.receptors()
        if e.instance is not None and e.instance.heavy_coords.shape[0] > 0
    ]
    binder_chains = [e.output_chain_id for e in selection.binders()]
    receptor_chains = [e.output_chain_id for e in selection.receptors()]

    if not binder_arrays or not receptor_arrays:
        return {
            "binder_chains": binder_chains,
            "receptor_chains": receptor_chains,
            "binder_heavy_atoms": int(sum(a.shape[0] for a in binder_arrays)),
            "receptor_heavy_atoms": int(sum(a.shape[0] for a in receptor_arrays)),
            "min_heavy_atom_dist_A": None,
            "heavy_atom_pairs_lt_5A": None,
            "cross_interface_severe_clashes": None,
            "clash_cutoff_angstrom": float(clash_cutoff_angstrom),
            "contact_cutoff_angstrom": float(contact_cutoff_angstrom),
        }

    b_pts = np.concatenate(binder_arrays, axis=0)
    r_pts = np.concatenate(receptor_arrays, axis=0)

    # Chunked exact squared Euclidean distances to stay memory-bounded on large complexes
    c_cut2 = float(clash_cutoff_angstrom) ** 2
    t_cut2 = float(contact_cutoff_angstrom) ** 2
    min_d2 = float("inf")
    clashes = 0
    contacts = 0
    chunk = 512
    for start in range(0, b_pts.shape[0], chunk):
        sub = b_pts[start : start + chunk]
        diff = sub[:, None, :] - r_pts[None, :, :]
        d2 = np.einsum("ijk,ijk->ij", diff, diff)
        cur_min = float(d2.min())
        if cur_min < min_d2:
            min_d2 = cur_min
        clashes += int(np.count_nonzero(d2 < c_cut2))
        contacts += int(np.count_nonzero(d2 < t_cut2))

    return {
        "binder_chains": binder_chains,
        "receptor_chains": receptor_chains,
        "binder_heavy_atoms": int(b_pts.shape[0]),
        "receptor_heavy_atoms": int(r_pts.shape[0]),
        "min_heavy_atom_dist_A": round(float(np.sqrt(min_d2)), 4) if np.isfinite(min_d2) else None,
        "heavy_atom_pairs_lt_5A": contacts,
        "cross_interface_severe_clashes": clashes,
        "clash_cutoff_angstrom": float(clash_cutoff_angstrom),
        "contact_cutoff_angstrom": float(contact_cutoff_angstrom),
    }


def check_receptor_conservation(selection: BoundSelection) -> dict[str, Any]:
    """Evaluate locked receptor conservation strictly from receptor BoundEntities.

    A binder-only sequence or coordinate mismatch NEVER causes receptor conservation to report FAIL.
    """
    rows: list[dict[str, Any]] = []
    all_conserved = True
    any_contradicted = False
    any_unverified = False
    total_mutations = 0
    measured_polymer_receptors = 0

    for ent in selection.receptors():
        if ent.auto_generated_complement:
            continue
        row: dict[str, Any] = {
            "chain_id": ent.output_chain_id,
            "source_chain_id": ent.source_auth_asym_id,
            "source_label_asym_id": ent.source_label_asym_id or None,
            "entity_kind": ent.entity_kind,
            "polymer_type": ent.polymer_type,
            "coordinate_present": ent.instance is not None,
            "identity_status": ent.identity_status,
            "coordinate_mismatch": ent.identity_status == "contradicted",
            "identity_unverified": ent.identity_status == "unverified",
            "detail": ent.identity_detail,
        }
        if ent.entity_kind == "polymer":
            measured_polymer_receptors += 1
            row["conserved"] = bool(ent.conserved) if ent.conserved is not None else (ent.identity_status == "confirmed")
            row["mutation_count"] = ent.mutation_count if ent.mutation_count is not None else 0
            total_mutations += int(row["mutation_count"] or 0)
            if not row["conserved"]:
                all_conserved = False
        else:
            row["declared_ccd_codes"] = list(ent.ccd_codes)
            row["observed_comp_ids"] = [ent.instance.comp_id] if ent.instance else []
        if ent.identity_status == "contradicted":
            any_contradicted = True
            all_conserved = False
        elif ent.identity_status == "unverified":
            any_unverified = True
        rows.append(row)

    verdict = "FAIL" if any_contradicted else ("UNVERIFIED" if any_unverified else ("PASS" if rows else "NOT_APPLICABLE"))
    return {
        "verdict": verdict,
        "receptor_conserved": all_conserved if rows else None,
        "total_receptor_mutations": total_mutations if measured_polymer_receptors else 0,
        "receptors": rows,
    }
