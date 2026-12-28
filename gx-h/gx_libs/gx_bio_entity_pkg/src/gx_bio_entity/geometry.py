"""Water-clean, instance-scoped interface geometry, Kabsch receptor-aligned RMSD, and receptor conservation.

Consumes the exact heavy-atom / CA coordinate arrays already selected in BoundSelection:
  - Waters and unselected bystander ligands/subchains never enter distance calculations.
  - Missing measurements remain `None` (never cast to `0` for ranking).
  - Receptor conservation evaluates ONLY locked receptor entities (never tainted by binder mismatch).
  - Kabsch alignment enforces proper rotations (`det(R) = +1`, handling reflections cleanly).
"""
from __future__ import annotations

from typing import Any

import numpy as np

from .select import BoundSelection


def kabsch_align(mobile: np.ndarray, target: np.ndarray) -> tuple[np.ndarray, np.ndarray, float]:
    """Compute proper Kabsch rotation R (det=+1) & translation t minimizing ||(mobile @ R + t) - target||.

    Returns `(R, t, rmsd)` where `aligned = mobile @ R + t`.
    """
    p = np.asarray(mobile, dtype=np.float64).reshape((-1, 3))
    q = np.asarray(target, dtype=np.float64).reshape((-1, 3))
    if p.shape[0] != q.shape[0] or p.shape[0] == 0:
        raise ValueError(f"Kabsch requires matching non-empty (N, 3) arrays, got {p.shape} vs {q.shape}")
    cp = p.mean(axis=0)
    cq = q.mean(axis=0)
    p0 = p - cp
    q0 = q - cq
    h = p0.T @ q0
    u, _, vt = np.linalg.svd(h)
    r = u @ vt
    if np.linalg.det(r) < 0.0:
        vt[-1, :] *= -1.0
        r = u @ vt
    t = cq - cp @ r
    aligned = p @ r + t
    diff = aligned - q
    rmsd = float(np.sqrt(np.mean(np.sum(diff * diff, axis=1))))
    return r, t, rmsd


def _residue_ca_map(instance) -> dict[int, np.ndarray]:
    """Map residue 1-based position -> CA (3,) float64 coordinates for an instance."""
    ca_map: dict[int, np.ndarray] = {}
    for idx, rd in enumerate(getattr(instance, "residue_details", ()), start=1):
        seq_key = int(rd.label_seq_id) if getattr(rd, "label_seq_id", None) is not None else idx
        pos = rd.primary_atom("CA") if hasattr(rd, "primary_atom") else None
        if pos is not None:
            ca_map[seq_key] = np.asarray(pos, dtype=np.float64)
    return ca_map


def compute_receptor_aligned_rmsd(
    pred_selection: BoundSelection,
    ref_selection: BoundSelection,
) -> dict[str, Any]:
    """Compute receptor-CA RMSD, receptor-aligned binder-CA RMSD, and self-aligned binder-CA RMSD.

    Returns `None` for any formal whole-ligand metric whose CA coordinates are partial or absent,
    while still reporting diagnostic `paired_ligand_atom_count`, `expected_ligand_atom_count`, and
    `observed_ligand_rmsd_angstrom` so partial-coordinate models remain strictly unassessed.
    """
    pred_recs = [e for e in pred_selection.receptors() if e.entity_kind == "polymer" and e.instance is not None and e.instance.ca_coords is not None]
    ref_recs = [e for e in ref_selection.receptors() if e.entity_kind == "polymer" and e.instance is not None and e.instance.ca_coords is not None]
    pred_binders = [e for e in pred_selection.binders() if e.entity_kind == "polymer" and e.instance is not None]
    ref_binders = [e for e in ref_selection.binders() if e.entity_kind == "polymer" and e.instance is not None]

    pred_b_inst = pred_binders[0].instance if pred_binders else None
    ref_b_inst = ref_binders[0].instance if ref_binders else None
    pred_b_ca_map = _residue_ca_map(pred_b_inst) if pred_b_inst is not None else {}
    ref_b_ca_map = _residue_ca_map(ref_b_inst) if ref_b_inst is not None else {}
    expected_lig = max(
        len(getattr(pred_b_inst, "residue_details", ())) if pred_b_inst is not None else 0,
        len(getattr(ref_b_inst, "residue_details", ())) if ref_b_inst is not None else 0,
    )
    common_lig_keys = sorted(set(pred_b_ca_map) & set(ref_b_ca_map))
    paired_lig = len(common_lig_keys)
    whole_lig_complete = expected_lig > 0 and paired_lig == expected_lig

    out: dict[str, Any] = {
        "receptor_ca_rmsd_A": None,
        "ligand_ca_rmsd_receptor_aligned_A": None,
        "ligand_ca_rmsd_self_aligned_A": None,
        "observed_ligand_rmsd_angstrom": None,
        "receptor_ca_count": 0,
        "ligand_ca_count": paired_lig if whole_lig_complete else 0,
        "paired_ligand_atom_count": paired_lig,
        "expected_ligand_atom_count": expected_lig,
    }

    # Self-aligned binder CA RMSD (works for monomer and complex alike)
    pred_b = np.vstack([pred_b_ca_map[k] for k in common_lig_keys]) if common_lig_keys else None
    ref_b = np.vstack([ref_b_ca_map[k] for k in common_lig_keys]) if common_lig_keys else None
    if whole_lig_complete and pred_b is not None and ref_b is not None and pred_b.shape[0] >= 3:
        _, _, b_self_rmsd = kabsch_align(pred_b, ref_b)
        out["ligand_ca_rmsd_self_aligned_A"] = round(b_self_rmsd, 4)

    # Receptor-aligned complex RMSD (pair receptor chains by order when counts & lengths match)
    if pred_recs and ref_recs and len(pred_recs) == len(ref_recs):
        p_parts = [e.instance.ca_coords for e in pred_recs]
        r_parts = [e.instance.ca_coords for e in ref_recs]
        if all(a.shape == b.shape for a, b in zip(p_parts, r_parts)):
            p_rec = np.concatenate(p_parts, axis=0)
            r_rec = np.concatenate(r_parts, axis=0)
            if p_rec.shape[0] >= 3:
                rot, trans, rec_rmsd = kabsch_align(p_rec, r_rec)
                out["receptor_ca_rmsd_A"] = round(rec_rmsd, 4)
                out["receptor_ca_count"] = int(p_rec.shape[0])
                if pred_b is not None and ref_b is not None and pred_b.shape[0] >= 1:
                    aligned_b = pred_b @ rot + trans
                    diff = aligned_b - ref_b
                    obs_rmsd = float(np.sqrt(np.mean(np.sum(diff * diff, axis=1))))
                    out["observed_ligand_rmsd_angstrom"] = obs_rmsd
                    if whole_lig_complete:
                        out["ligand_ca_rmsd_receptor_aligned_A"] = obs_rmsd
                        out["ligand_ca_count"] = paired_lig

    return out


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


def compute_all_atom_geometry(
    bundle: Any,
    *,
    clash_cutoff_angstrom: float = 2.0,
    contact_cutoff_angstrom: float = 5.0,
) -> dict[str, Any]:
    """Role-agnostic, water-clean all-atom inter-entity geometry directly over an EntityBundle.

    Works identically across monomers, apo polymers, homomultimers, nucleic-acid/ligand complexes,
    protein/small-molecule complexes, and cyclic macrocycles without assuming any binder/target roles.
    For single-entity structures (monomers), inter-entity distances and clashes are honestly `None`.
    """
    instances = [
        inst for inst in getattr(bundle, "instances", ())
        if getattr(inst, "heavy_coords", None) is not None and inst.heavy_coords.shape[0] > 0
    ]
    c_cut2 = float(clash_cutoff_angstrom) ** 2
    t_cut2 = float(contact_cutoff_angstrom) ** 2

    pairs: list[dict[str, Any]] = []
    global_min_d2 = float("inf")
    total_clashes = 0
    total_contacts = 0
    chunk = 512

    for i in range(len(instances)):
        inst_a = instances[i]
        pts_a = inst_a.heavy_coords
        for j in range(i + 1, len(instances)):
            inst_b = instances[j]
            pts_b = inst_b.heavy_coords
            pair_min_d2 = float("inf")
            pair_clashes = 0
            pair_contacts = 0
            for start in range(0, pts_a.shape[0], chunk):
                sub = pts_a[start : start + chunk]
                diff = sub[:, None, :] - pts_b[None, :, :]
                d2 = np.einsum("ijk,ijk->ij", diff, diff)
                cur_min = float(d2.min())
                if cur_min < pair_min_d2:
                    pair_min_d2 = cur_min
                pair_clashes += int(np.count_nonzero(d2 < c_cut2))
                pair_contacts += int(np.count_nonzero(d2 < t_cut2))
            if pair_min_d2 < global_min_d2:
                global_min_d2 = pair_min_d2
            total_clashes += pair_clashes
            total_contacts += pair_contacts
            pairs.append({
                "entity_a": inst_a.instance_key,
                "chain_a": inst_a.auth_asym_id,
                "kind_a": inst_a.polymer_type or inst_a.entity_kind,
                "entity_b": inst_b.instance_key,
                "chain_b": inst_b.auth_asym_id,
                "kind_b": inst_b.polymer_type or inst_b.entity_kind,
                "min_heavy_atom_dist_A": round(float(np.sqrt(pair_min_d2)), 4) if np.isfinite(pair_min_d2) else None,
                "severe_clash_count": pair_clashes,
                "heavy_atom_pairs_lt_5A": pair_contacts,
            })

    has_pairs = len(pairs) > 0
    covalent_inter = sum(
        1 for c in getattr(bundle, "connections", ())
        if str(getattr(c, "chain1", "")) != str(getattr(c, "chain2", ""))
    )
    return {
        "instance_count": len(getattr(bundle, "instances", ())),
        "polymer_count": len(bundle.polymers()) if hasattr(bundle, "polymers") else 0,
        "ligand_count": len(bundle.ligands()) if hasattr(bundle, "ligands") else 0,
        "total_heavy_atoms": int(sum(inst.heavy_coords.shape[0] for inst in instances)),
        "water_count": int(getattr(bundle, "water_count", 0) or 0),
        "non_finite_atoms": int(getattr(bundle, "non_finite_atom_count", 0) or 0),
        "covalent_inter_chain_connections": covalent_inter,
        "inter_entity_pair_count": len(pairs),
        "min_heavy_atom_dist_A": round(float(np.sqrt(global_min_d2)), 4) if (has_pairs and np.isfinite(global_min_d2)) else None,
        "severe_clash_count": total_clashes if has_pairs else None,
        "heavy_atom_pairs_lt_5A": total_contacts if has_pairs else None,
        "clash_cutoff_angstrom": float(clash_cutoff_angstrom),
        "contact_cutoff_angstrom": float(contact_cutoff_angstrom),
        "inter_entity_pairs": pairs,
    }


_BACKBONE_ATOM_NAMES = frozenset({"N", "CA", "C", "O"})
_WATER_COMPS_GEOM = frozenset({"HOH", "WAT", "DOD", "H2O", "OH2", "SOL", "TIP", "TIP3", "SPC"})


def check_backbone_continuity(
    instance: Any,
    *,
    max_peptide_bond_angstrom: float = 2.0,
) -> dict[str, Any]:
    """Audit intra-chain peptide-bond continuity (`C_i -> N_{i+1}`) and backbone completeness on a polymer instance."""
    rds = getattr(instance, "residue_details", ()) or ()
    chain_id = str(getattr(instance, "auth_asym_id", "") or "")
    missing_backbone: list[dict[str, Any]] = []
    peptide_breaks: list[dict[str, Any]] = []
    max_cn: float | None = None

    for idx, rd in enumerate(rds):
        missing_atoms = [a for a in ("N", "CA", "C") if rd.primary_atom(a) is None]
        if missing_atoms:
            missing_backbone.append({
                "chain": chain_id,
                "index": idx,
                "auth_seq_id": rd.auth_seq_id,
                "ins_code": rd.ins_code,
                "comp_id": rd.comp_id,
                "missing_atoms": missing_atoms,
            })

    for idx in range(len(rds) - 1):
        r1, r2 = rds[idx], rds[idx + 1]
        c_pos = r1.primary_atom("C")
        n_pos = r2.primary_atom("N")
        if c_pos is None or n_pos is None:
            peptide_breaks.append({
                "chain": chain_id,
                "prev_seq_id": f"{r1.auth_seq_id}{r1.ins_code}",
                "next_seq_id": f"{r2.auth_seq_id}{r2.ins_code}",
                "dist_A": None,
                "reason": "missing_peptide_bond_atom",
            })
            continue
        dx = c_pos[0] - n_pos[0]
        dy = c_pos[1] - n_pos[1]
        dz = c_pos[2] - n_pos[2]
        dist = float(np.sqrt(dx * dx + dy * dy + dz * dz))
        if max_cn is None or dist > max_cn:
            max_cn = dist
        if dist > float(max_peptide_bond_angstrom):
            peptide_breaks.append({
                "chain": chain_id,
                "prev_seq_id": f"{r1.auth_seq_id}{r1.ins_code}",
                "next_seq_id": f"{r2.auth_seq_id}{r2.ins_code}",
                "dist_A": round(dist, 4),
                "reason": "peptide_bond_break",
            })

    valid_frac = getattr(instance, "valid_backbone_fraction", None)
    if valid_frac is None and len(rds) > 0:
        valid_frac = (len(rds) - len(missing_backbone)) / len(rds)
    frac_ok = valid_frac is None or float(valid_frac) >= 1.0 - 1e-9
    passed = (not missing_backbone) and (not peptide_breaks) and frac_ok
    return {
        "chain_id": chain_id,
        "verdict": "PASS" if passed else "FAIL",
        "residue_count": len(rds),
        "valid_backbone_fraction": round(float(valid_frac), 6) if valid_frac is not None else None,
        "max_peptide_bond_angstrom": round(max_cn, 4) if max_cn is not None else None,
        "max_allowed_peptide_bond_angstrom": float(max_peptide_bond_angstrom),
        "missing_backbone_count": len(missing_backbone),
        "missing_backbone_residues": missing_backbone[:20],
        "peptide_break_count": len(peptide_breaks),
        "peptide_breaks": peptide_breaks[:20],
    }


def compute_steric_clashes(
    structure_path: str | Path,
    *,
    binder_chains: Sequence[str],
    receptor_chains: Sequence[str] = (),
    clash_cutoff_angstrom: float = 2.0,
    model_name: str | None = None,
    connections: Sequence[Any] = (),
) -> dict[str, Any]:
    """Classify severe non-bonded heavy-atom steric clashes (`< clash_cutoff_angstrom`) into
    backbone-backbone (`N/CA/C/O` vs `N/CA/C/O`) vs sidechain-involved (at least one sidechain atom)
    clashes across BOTH cross-interface (`binder` vs `receptor`) and intra-binder (`binder` vs `binder`,
    excluding peptide-bonded neighbors `|i-j|<=1`, altlocs on the same residue, conserved CYS SG-SG
    disulfides, and explicit covalent links).
    """
    import math
    import gemmi

    st = gemmi.read_structure(str(structure_path))
    if len(st) == 0:
        return {
            "clash_cutoff_angstrom": float(clash_cutoff_angstrom),
            "cross_interface_backbone_clashes": 0,
            "cross_interface_sidechain_clashes": 0,
            "intra_binder_backbone_clashes": 0,
            "intra_binder_sidechain_clashes": 0,
            "total_backbone_clashes": 0,
            "total_sidechain_only_clashes": 0,
            "total_severe_clashes": 0,
        }
    mdl = st[0]
    if model_name:
        for cand in st:
            cand_id = str(getattr(cand, "name", getattr(cand, "num", "")))
            if cand_id == str(model_name):
                mdl = cand
                break

    b_set = {str(c).strip() for c in binder_chains if str(c).strip()}
    r_set = {str(c).strip() for c in receptor_chains if str(c).strip()}
    cov_pairs: set[tuple[tuple[str, int, str, str], tuple[str, int, str, str]]] = set()
    for conn in connections or ():
        a = (str(getattr(conn, "chain1", "")), int(getattr(conn, "seq1", 0)), str(getattr(conn, "ins1", "")), str(getattr(conn, "atom1", "")).strip().upper())
        b = (str(getattr(conn, "chain2", "")), int(getattr(conn, "seq2", 0)), str(getattr(conn, "ins2", "")), str(getattr(conn, "atom2", "")).strip().upper())
        cov_pairs.add((a, b))
        cov_pairs.add((b, a))

    def _collect_atoms(chain_ids: set[str]) -> tuple[np.ndarray, list[tuple[str, int, int, str, str, str, bool]]]:
        coords: list[list[float]] = []
        meta: list[tuple[str, int, int, str, str, str, bool]] = []
        for ch in mdl:
            if ch.name not in chain_ids:
                continue
            res_idx = 0
            for res in ch:
                cname = res.name.strip().upper()
                if cname in _WATER_COMPS_GEOM:
                    continue
                res_idx += 1
                ic = str(res.seqid.icode or "").strip("\x00 ")
                by_name: dict[str, tuple[str, list[float]]] = {}
                for atom in res:
                    el = atom.element.name.upper() if atom.element else ""
                    if el in ("H", "D", "T"):
                        continue
                    p = atom.pos
                    if not (math.isfinite(p.x) and math.isfinite(p.y) and math.isfinite(p.z)):
                        continue
                    aname = atom.name.strip().upper()
                    alt = str(atom.altloc or "").strip("\x00 ")
                    if aname not in by_name or (alt in ("", "A", "1") and by_name[aname][0] not in ("", "A", "1")):
                        by_name[aname] = (alt, [float(p.x), float(p.y), float(p.z)])
                for aname, (_, xyz) in by_name.items():
                    coords.append(xyz)
                    meta.append((ch.name, res_idx, int(res.seqid.num), ic, cname, aname, aname in _BACKBONE_ATOM_NAMES))
        arr = np.asarray(coords, dtype=np.float64) if coords else np.zeros((0, 3), dtype=np.float64)
        return arr, meta

    b_pts, b_meta = _collect_atoms(b_set)
    r_pts, r_meta = _collect_atoms(r_set)
    cut2 = float(clash_cutoff_angstrom) ** 2
    chunk = 512

    def _is_covalent_or_disulfide(ma, mb, d2: float) -> bool:
        ka = (ma[0], ma[2], ma[3], ma[5])
        kb = (mb[0], mb[2], mb[3], mb[5])
        if (ka, kb) in cov_pairs:
            return True
        if ma[4] == "CYS" and mb[4] == "CYS" and ma[5] == "SG" and mb[5] == "SG" and d2 >= 1.6 * 1.6:
            return True
        return False

    ci_bb = 0
    ci_sc = 0
    if b_pts.shape[0] > 0 and r_pts.shape[0] > 0:
        for start in range(0, b_pts.shape[0], chunk):
            sub = b_pts[start : start + chunk]
            diff = sub[:, None, :] - r_pts[None, :, :]
            d2 = np.einsum("ijk,ijk->ij", diff, diff)
            ii, jj = np.where(d2 < cut2)
            for li, lj in zip(ii.tolist(), jj.tolist()):
                ma = b_meta[start + li]
                mb = r_meta[lj]
                if _is_covalent_or_disulfide(ma, mb, float(d2[li, lj])):
                    continue
                if ma[6] and mb[6]:
                    ci_bb += 1
                else:
                    ci_sc += 1

    ib_bb = 0
    ib_sc = 0
    n_b = b_pts.shape[0]
    if n_b > 1:
        for start in range(0, n_b, chunk):
            end = min(n_b, start + chunk)
            sub = b_pts[start:end]
            diff = sub[:, None, :] - b_pts[None, :, :]
            d2 = np.einsum("ijk,ijk->ij", diff, diff)
            ii, jj = np.where(d2 < cut2)
            for li, lj in zip(ii.tolist(), jj.tolist()):
                gi = start + li
                if lj <= gi:
                    continue
                ma = b_meta[gi]
                mb = b_meta[lj]
                if ma[0] == mb[0] and abs(ma[1] - mb[1]) <= 1:
                    continue
                if _is_covalent_or_disulfide(ma, mb, float(d2[li, lj])):
                    continue
                if ma[6] and mb[6]:
                    ib_bb += 1
                else:
                    ib_sc += 1

    tot_bb = ci_bb + ib_bb
    tot_sc = ci_sc + ib_sc
    return {
        "clash_cutoff_angstrom": float(clash_cutoff_angstrom),
        "cross_interface_backbone_clashes": ci_bb,
        "cross_interface_sidechain_clashes": ci_sc,
        "intra_binder_backbone_clashes": ib_bb,
        "intra_binder_sidechain_clashes": ib_sc,
        "total_backbone_clashes": tot_bb,
        "total_sidechain_only_clashes": tot_sc,
        "total_severe_clashes": tot_bb + tot_sc,
    }
