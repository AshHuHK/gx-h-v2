"""Unified covalent topology, stereochemistry (L/D-AA), Duval cyclic canonicalization, and `gx.entity_digest/2`.

Architectural invariants (per Claude G-258/G-261 & Codex G-260):
  1. Zero hardcoded D-AA dictionaries: monomer stereochemistry comes directly from Gemmi 0.7.5
     `gemmi.find_tabulated_residue(comp_id).kind` (`ResidueKind.AA` vs `ResidueKind.AAD`).
  2. Externalized numeric thresholds: every bond-length window, angle range, and chiral
     near-planar cutoff can be supplied via `evaluation_criteria` / `target_spec` / explicit kwargs
     and is echoed back verbatim in the returned observation record.
  3. Honest missingness & multi-model handling: missing atoms, unspecified non-head-to-tail
     endpoints, near-planar chiral centers, or divergent multi-model ensembles without a declared
     representative return `UNASSESSED` — never `PASS`, and non-head-to-tail chemistries NEVER
     fall back to `C_last - N_first`.
  4. Monotonic cross-generation refutation: covalent topology and stereochemistry enter ONLY
     `member_entity_sha256` (`gx.entity_digest/2`) — NEVER `structure_sha256` (file bytes).
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import numpy as np

from .bundle import CovalentConnection, EntityBundle, MolecularInstance, ResidueDetail

ENTITY_DIGEST_VERSION = "gx.entity_digest/2"

DEFAULT_BOND_RANGES_ANGSTROM: dict[str, tuple[float, float]] = {
    "head_to_tail_amide": (1.20, 1.50),
    "disulfide": (1.85, 2.25),
    "lactam": (1.20, 1.50),
    "sidechain_lactam": (1.20, 1.50),
    "isopeptide": (1.20, 1.50),
    "thioether": (1.65, 2.00),
}
DEFAULT_AMIDE_ANGLE_RANGE_DEG: tuple[float, float] = (100.0, 135.0)
DEFAULT_MIN_ABS_CHIRAL_VOLUME: float = 0.5
KNOWN_CYCLIC_CHEMISTRIES = frozenset(DEFAULT_BOND_RANGES_ANGSTROM)


@dataclass(frozen=True)
class CovalentLinkSpec:
    """Explicit declarative covalent-closure specification for one polymer instance."""

    chemistry: str = "linear"  # "linear" | "head_to_tail_amide" | "disulfide" | "lactam" | "isopeptide" | "thioether"
    endpoint1: tuple[int, str] | None = None  # (index_or_auth_seq, atom_name)
    endpoint2: tuple[int, str] | None = None
    endpoint_indexing: str = "1based"  # "1based" | "auth_seq_id"
    expected_construct_length: int | None = None


def _dist(p1: tuple[float, float, float], p2: tuple[float, float, float]) -> float:
    dx = p1[0] - p2[0]
    dy = p1[1] - p2[1]
    dz = p1[2] - p2[2]
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def _angle_deg(
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    c: tuple[float, float, float],
) -> float | None:
    u = np.array([a[0] - b[0], a[1] - b[1], a[2] - b[2]], dtype=np.float64)
    v = np.array([c[0] - b[0], c[1] - b[1], c[2] - b[2]], dtype=np.float64)
    nu = float(np.linalg.norm(u))
    nv = float(np.linalg.norm(v))
    if nu < 1e-9 or nv < 1e-9:
        return None
    cos_t = max(-1.0, min(1.0, float(np.dot(u, v) / (nu * nv))))
    return math.degrees(math.acos(cos_t))


def _compatible_altloc_pairs(
    alts1: Mapping[str, tuple[float, float, float]],
    alts2: Mapping[str, tuple[float, float, float]],
) -> list[tuple[str, tuple[float, float, float], tuple[float, float, float]]]:
    """Pair coordinates across compatible altlocs (blank matches any; A pairs with A, B with B)."""
    if not alts1 or not alts2:
        return []
    pairs: list[tuple[str, tuple[float, float, float], tuple[float, float, float]]] = []
    shared = sorted(set(alts1) & set(alts2))
    for k in shared:
        pairs.append((k or "default", alts1[k], alts2[k]))
    if "" in alts1:
        for k, pt2 in sorted(alts2.items()):
            if k != "":
                pairs.append((k, alts1[""], pt2))
    if "" in alts2:
        for k, pt1 in sorted(alts1.items()):
            if k != "":
                pairs.append((k, pt1, alts2[""]))
    if not pairs:
        # Disjoint non-blank altlocs (rare): evaluate first pair explicitly
        k1 = sorted(alts1)[0]
        k2 = sorted(alts2)[0]
        pairs.append((f"{k1}/{k2}", alts1[k1], alts2[k2]))
    return pairs


def _matching_connections(
    connections: Sequence[CovalentConnection],
    chain_id: str,
    res1: ResidueDetail,
    atom1: str,
    res2: ResidueDetail,
    atom2: str,
) -> list[CovalentConnection]:
    a1, a2 = atom1.strip().upper(), atom2.strip().upper()
    c = chain_id.strip()
    out: list[CovalentConnection] = []
    for cn in connections:
        if cn.conn_type not in ("Covale", "Disulf"):
            continue
        fwd = (
            cn.chain1 == c and cn.seq1 == res1.auth_seq_id and cn.ins1 == res1.ins_code and cn.atom1 == a1
            and cn.chain2 == c and cn.seq2 == res2.auth_seq_id and cn.ins2 == res2.ins_code and cn.atom2 == a2
        )
        rev = (
            cn.chain1 == c and cn.seq1 == res2.auth_seq_id and cn.ins1 == res2.ins_code and cn.atom1 == a2
            and cn.chain2 == c and cn.seq2 == res1.auth_seq_id and cn.ins2 == res1.ins_code and cn.atom2 == a1
        )
        if fwd or rev:
            out.append(cn)
    return out


def _resolve_residue_by_spec(
    details: Sequence[ResidueDetail],
    index_val: int,
    indexing: str,
) -> ResidueDetail | None:
    if indexing == "auth_seq_id":
        return next((r for r in details if r.auth_seq_id == index_val), None)
    pos = index_val - 1
    if 0 <= pos < len(details):
        return details[pos]
    return None


def _check_closure_single_instance(
    connections: Sequence[CovalentConnection],
    instance: MolecularInstance,
    *,
    chemistry: str,
    link_spec: CovalentLinkSpec | None,
    bond_range: tuple[float, float],
    angle_range: tuple[float, float],
    require_struct_conn: bool,
    expected_construct_length: int | None,
) -> dict[str, Any]:
    chem = str(chemistry or "linear").strip().lower()
    if chem in ("linear", "none", ""):
        return {
            "chemistry": "linear",
            "cyclic_required": False,
            "verdict": "NOT_APPLICABLE",
            "reason": "linear_chemistry",
            "accepted_range_angstrom": None,
            "bond_length_angstrom": None,
            "matching_struct_conn_count": 0,
            "require_struct_conn": bool(require_struct_conn),
        }
    if chem not in KNOWN_CYCLIC_CHEMISTRIES:
        return {
            "chemistry": chem,
            "cyclic_required": True,
            "verdict": "UNASSESSED",
            "reason": f"unsupported_closure_chemistry:{chem}",
            "accepted_range_angstrom": list(bond_range),
            "bond_length_angstrom": None,
            "matching_struct_conn_count": 0,
            "require_struct_conn": bool(require_struct_conn),
        }

    details = instance.residue_details
    if len(details) < 2:
        return {
            "chemistry": chem,
            "cyclic_required": True,
            "verdict": "UNASSESSED",
            "reason": f"insufficient_residues:{len(details)}",
            "accepted_range_angstrom": list(bond_range),
            "bond_length_angstrom": None,
            "matching_struct_conn_count": 0,
            "require_struct_conn": bool(require_struct_conn),
        }

    # Resolve endpoints strictly by chemistry (non-head-to-tail NEVER falls back to C_last-N_first!)
    res1: ResidueDetail | None = None
    res2: ResidueDetail | None = None
    atom1 = ""
    atom2 = ""
    indexing = link_spec.endpoint_indexing if link_spec else "1based"
    missing_endpoints: list[str] = []

    if chem == "head_to_tail_amide":
        exp_len = expected_construct_length or (link_spec.expected_construct_length if link_spec else None)
        if exp_len is not None and len(details) != int(exp_len):
            missing_endpoints.append(f"declared_construct_length={exp_len}_observed={len(details)}")
            return {
                "chemistry": chem,
                "cyclic_required": True,
                "verdict": "UNASSESSED",
                "reason": f"Missing bound construct closure endpoint(s): declared length {exp_len}, observed {len(details)}",
                "missing_endpoints": missing_endpoints,
                "accepted_range_angstrom": list(bond_range),
                "accepted_angle_range_deg": list(angle_range),
                "bond_length_angstrom": None,
                "matching_struct_conn_count": 0,
                "require_struct_conn": bool(require_struct_conn),
            }
        res1, atom1 = details[-1], "C"
        res2, atom2 = details[0], "N"
    elif link_spec is not None and link_spec.endpoint1 is not None and link_spec.endpoint2 is not None:
        res1 = _resolve_residue_by_spec(details, link_spec.endpoint1[0], indexing)
        res2 = _resolve_residue_by_spec(details, link_spec.endpoint2[0], indexing)
        atom1 = link_spec.endpoint1[1].strip().upper()
        atom2 = link_spec.endpoint2[1].strip().upper()
        if res1 is None:
            missing_endpoints.append(f"endpoint1:{link_spec.endpoint1[0]}")
        if res2 is None:
            missing_endpoints.append(f"endpoint2:{link_spec.endpoint2[0]}")
    elif chem == "disulfide":
        # Prefer explicit SG-SG _struct_conn / SSBOND in this chain; else single unambiguous CYS/DCY pair.
        by_seq = {(r.auth_seq_id, r.ins_code): r for r in details}
        ss_conns = [
            cn for cn in connections
            if cn.conn_type in ("Covale", "Disulf")
            and cn.chain1 == instance.auth_asym_id and cn.chain2 == instance.auth_asym_id
            and cn.atom1 == "SG" and cn.atom2 == "SG"
            and (cn.seq1, cn.ins1) in by_seq and (cn.seq2, cn.ins2) in by_seq
            and (cn.seq1, cn.ins1) != (cn.seq2, cn.ins2)
        ]
        if len(ss_conns) == 1:
            res1, atom1 = by_seq[(ss_conns[0].seq1, ss_conns[0].ins1)], "SG"
            res2, atom2 = by_seq[(ss_conns[0].seq2, ss_conns[0].ins2)], "SG"
        elif len(ss_conns) > 1:
            return {
                "chemistry": chem,
                "cyclic_required": True,
                "verdict": "UNASSESSED",
                "reason": f"ambiguous_multiple_disulfide_links:{len(ss_conns)}",
                "accepted_range_angstrom": list(bond_range),
                "bond_length_angstrom": None,
                "matching_struct_conn_count": len(ss_conns),
                "require_struct_conn": bool(require_struct_conn),
            }
        else:
            cys_res = [r for r in details if r.comp_id in ("CYS", "DCY")]
            if len(cys_res) == 2:
                res1, atom1 = cys_res[0], "SG"
                res2, atom2 = cys_res[1], "SG"
            else:
                return {
                    "chemistry": chem,
                    "cyclic_required": True,
                    "verdict": "UNASSESSED",
                    "reason": f"disulfide_endpoints_unambiguous_pair_not_found:cys_count={len(cys_res)}",
                    "accepted_range_angstrom": list(bond_range),
                    "bond_length_angstrom": None,
                    "matching_struct_conn_count": 0,
                    "require_struct_conn": bool(require_struct_conn),
                }
    else:
        # lactam / isopeptide / thioether: MUST come from explicit endpoints or non-backbone _struct_conn!
        # NEVER falls back to C_last - N_first!
        by_seq = {(r.auth_seq_id, r.ins_code): (idx, r) for idx, r in enumerate(details)}
        non_bb_conns: list[tuple[ResidueDetail, str, ResidueDetail, str]] = []
        for cn in connections:
            if cn.conn_type not in ("Covale", "Disulf"):
                continue
            if cn.chain1 != instance.auth_asym_id or cn.chain2 != instance.auth_asym_id:
                continue
            k1, k2 = (cn.seq1, cn.ins1), (cn.seq2, cn.ins2)
            if k1 not in by_seq or k2 not in by_seq or k1 == k2:
                continue
            i1, r1 = by_seq[k1]
            i2, r2 = by_seq[k2]
            atoms_pair = {cn.atom1, cn.atom2}
            # Exclude sequential peptide backbone C(i)-N(i+1) and head-to-tail C(last)-N(first)
            if atoms_pair == {"C", "N"} and (abs(i1 - i2) == 1 or {i1, i2} == {0, len(details) - 1}):
                continue
            if chem == "thioether" and not (cn.atom1 == "SG" or cn.atom2 == "SG"):
                continue
            if chem in ("lactam", "sidechain_lactam", "isopeptide") and ("SG" in atoms_pair):
                continue
            non_bb_conns.append((r1, cn.atom1, r2, cn.atom2))
        if len(non_bb_conns) == 1:
            res1, atom1, res2, atom2 = non_bb_conns[0]
        elif len(non_bb_conns) > 1:
            return {
                "chemistry": chem,
                "cyclic_required": True,
                "verdict": "UNASSESSED",
                "reason": f"{chem}_ambiguous_multiple_struct_conn:{len(non_bb_conns)}",
                "accepted_range_angstrom": list(bond_range),
                "bond_length_angstrom": None,
                "matching_struct_conn_count": len(non_bb_conns),
                "require_struct_conn": bool(require_struct_conn),
            }
        else:
            return {
                "chemistry": chem,
                "cyclic_required": True,
                "verdict": "UNASSESSED",
                "reason": f"{chem}_endpoints_unspecified_and_no_matching_struct_conn",
                "accepted_range_angstrom": list(bond_range),
                "bond_length_angstrom": None,
                "matching_struct_conn_count": 0,
                "require_struct_conn": bool(require_struct_conn),
            }

    if res1 is None or res2 is None or missing_endpoints:
        return {
            "chemistry": chem,
            "cyclic_required": True,
            "verdict": "UNASSESSED",
            "reason": f"missing_closure_endpoints:{','.join(missing_endpoints)}",
            "missing_endpoints": missing_endpoints,
            "accepted_range_angstrom": list(bond_range),
            "bond_length_angstrom": None,
            "matching_struct_conn_count": 0,
            "require_struct_conn": bool(require_struct_conn),
        }

    alts1 = res1.atom_altlocs(atom1)
    alts2 = res2.atom_altlocs(atom2)
    if not alts1 or not alts2:
        if not alts1:
            missing_endpoints.append(f"{res1.comp_id}{res1.auth_seq_id}.{atom1}")
        if not alts2:
            missing_endpoints.append(f"{res2.comp_id}{res2.auth_seq_id}.{atom2}")
        return {
            "chemistry": chem,
            "cyclic_required": True,
            "verdict": "UNASSESSED",
            "reason": f"missing_endpoint_atom_coords:{','.join(missing_endpoints)}",
            "missing_endpoints": missing_endpoints,
            "accepted_range_angstrom": list(bond_range),
            "bond_length_angstrom": None,
            "matching_struct_conn_count": 0,
            "require_struct_conn": bool(require_struct_conn),
        }

    pairs = _compatible_altloc_pairs(alts1, alts2)
    dists = [(lbl, _dist(p1, p2)) for lbl, p1, p2 in pairs]
    lo, hi = float(bond_range[0]), float(bond_range[1])
    in_range_all = all(lo <= d <= hi for _, d in dists)
    best_dist = min(d for _, d in dists)
    worst_dist = max(d for _, d in dists)
    matched_conns = _matching_connections(connections, instance.auth_asym_id, res1, atom1, res2, atom2)

    residual_oxt = (chem == "head_to_tail_amide" and res1.has_atom("OXT"))
    angles_ok = True
    angle_ca_c_n = None
    angle_c_n_ca = None
    if chem == "head_to_tail_amide":
        ca1 = res1.primary_atom("CA")
        c1 = res1.primary_atom("C")
        n2 = res2.primary_atom("N")
        ca2 = res2.primary_atom("CA")
        if ca1 and c1 and n2:
            angle_ca_c_n = _angle_deg(ca1, c1, n2)
        if c1 and n2 and ca2:
            angle_c_n_ca = _angle_deg(c1, n2, ca2)
        alo, ahi = float(angle_range[0]), float(angle_range[1])
        if angle_ca_c_n is not None and not (alo <= angle_ca_c_n <= ahi):
            angles_ok = False
        if angle_c_n_ca is not None and not (alo <= angle_c_n_ca <= ahi):
            angles_ok = False

    issues: list[str] = []
    if not in_range_all:
        issues.append(f"bond_length_out_of_range:[{best_dist:.3f},{worst_dist:.3f}]_vs_[{lo:.2f},{hi:.2f}]")
    if residual_oxt:
        issues.append("residual_oxt_present_on_c_terminus")
    if not angles_ok:
        issues.append(f"amide_angles_out_of_range:ca_c_n={angle_ca_c_n},c_n_ca={angle_c_n_ca}")
    if require_struct_conn and not matched_conns:
        issues.append("required_struct_conn_missing")

    verdict = "PASS" if not issues else "FAIL"
    return {
        "chemistry": chem,
        "cyclic_required": True,
        "verdict": verdict,
        "reason": "closed_verified" if not issues else "; ".join(issues),
        "endpoints": {
            "atom1": [instance.auth_asym_id, res1.auth_seq_id, res1.comp_id, atom1],
            "atom2": [instance.auth_asym_id, res2.auth_seq_id, res2.comp_id, atom2],
        },
        "accepted_range_angstrom": [lo, hi],
        "accepted_angle_range_deg": list(angle_range) if chem == "head_to_tail_amide" else None,
        "bond_length_angstrom": round(best_dist, 4),
        "bond_length_range_altlocs_angstrom": [round(best_dist, 4), round(worst_dist, 4)],
        "bond_length_in_range": in_range_all,
        "angle_ca_c_n_deg": round(angle_ca_c_n, 2) if angle_ca_c_n is not None else None,
        "angle_c_n_ca_deg": round(angle_c_n_ca, 2) if angle_c_n_ca is not None else None,
        "residual_oxt_present": residual_oxt,
        "matching_struct_conn_count": len(matched_conns),
        "matching_original_struct_conn_count": sum(
            1 for cn in matched_conns if not cn.name.strip().lower().startswith("covale_gx")
        ),
        "require_struct_conn": bool(require_struct_conn),
        "issues": issues,
    }


def check_closure(
    bundle: EntityBundle,
    instance: MolecularInstance,
    *,
    chemistry: str = "head_to_tail_amide",
    link_spec: CovalentLinkSpec | None = None,
    bond_range_angstrom: tuple[float, float] | Sequence[float] | None = None,
    amide_angle_range_deg: tuple[float, float] | Sequence[float] | None = None,
    require_struct_conn: bool = False,
    expected_construct_length: int | None = None,
) -> dict[str, Any]:
    """Check covalent macrocycle closure with externalized cutoffs and multi-model ensemble honesty."""
    chem = str((link_spec.chemistry if link_spec else chemistry) or "linear").strip().lower()
    if bond_range_angstrom is not None:
        br = (float(bond_range_angstrom[0]), float(bond_range_angstrom[1]))
    else:
        br = DEFAULT_BOND_RANGES_ANGSTROM.get(chem, (1.20, 1.50))
    ar = (
        (float(amide_angle_range_deg[0]), float(amide_angle_range_deg[1]))
        if amide_angle_range_deg is not None
        else DEFAULT_AMIDE_ANGLE_RANGE_DEG
    )

    if bundle.model_selection_source == "ensemble_no_representative" and bundle.ensemble_models:
        per_model_verdicts: list[str] = []
        per_model_reports: list[dict[str, Any]] = []
        for mname, minsts in bundle.ensemble_models:
            matched = next(
                (i for i in minsts if i.entity_kind == "polymer" and i.auth_asym_id == instance.auth_asym_id and i.label_asym_id == instance.label_asym_id),
                None,
            )
            if matched is None:
                per_model_verdicts.append("UNASSESSED")
                continue
            rep = _check_closure_single_instance(
                bundle.connections,
                matched,
                chemistry=chem,
                link_spec=link_spec,
                bond_range=br,
                angle_range=ar,
                require_struct_conn=require_struct_conn,
                expected_construct_length=expected_construct_length,
            )
            per_model_verdicts.append(rep["verdict"])
            per_model_reports.append({"model": mname, **rep})
        unique_v = set(per_model_verdicts)
        if len(unique_v) == 1 and per_model_reports:
            base = dict(per_model_reports[0])
            base["model_selection"] = {"source": bundle.model_selection_source, "models_checked": len(per_model_reports), "unanimous": True}
            return base
        return {
            "chemistry": chem,
            "cyclic_required": chem != "linear",
            "verdict": "UNASSESSED",
            "reason": f"multi_model_ensemble_no_representative_divergent:{sorted(unique_v)}",
            "accepted_range_angstrom": list(br),
            "require_struct_conn": bool(require_struct_conn),
            "model_selection": {"source": bundle.model_selection_source, "models_checked": len(per_model_reports), "verdicts": sorted(unique_v)},
        }

    rep = _check_closure_single_instance(
        bundle.connections,
        instance,
        chemistry=chem,
        link_spec=link_spec,
        bond_range=br,
        angle_range=ar,
        require_struct_conn=require_struct_conn,
        expected_construct_length=expected_construct_length,
    )
    rep["model_selection"] = {
        "model": bundle.selected_model_name,
        "source": bundle.model_selection_source,
        "model_count": bundle.model_count,
    }
    return rep


def _signed_tetrahedral_volume(
    n_xyz: tuple[float, float, float],
    ca_xyz: tuple[float, float, float],
    c_xyz: tuple[float, float, float],
    cb_xyz: tuple[float, float, float],
) -> float:
    """Signed chiral volume V = ((N - CA) x (C - CA)) . (CB - CA).

    For standard L-amino acids (ResidueKind.AA): V > 0 (~ +2.5 Å^3).
    For D-amino acids (ResidueKind.AAD): V < 0 (~ -2.5 Å^3).
    """
    ca = np.array(ca_xyz, dtype=np.float64)
    vn = np.array(n_xyz, dtype=np.float64) - ca
    vc = np.array(c_xyz, dtype=np.float64) - ca
    vb = np.array(cb_xyz, dtype=np.float64) - ca
    return float(np.dot(np.cross(vn, vc), vb))


def _check_chirality_single_instance(
    instance: MolecularInstance,
    *,
    reference_instance: MolecularInstance | None,
    declared_comp_ids: Sequence[str] | None,
    min_abs_volume: float,
) -> dict[str, Any]:
    details = instance.residue_details
    if instance.polymer_type != "protein":
        return {
            "verdict": "NOT_APPLICABLE",
            "expected_centers": 0,
            "evaluated_centers": 0,
            "inverted_centers": 0,
            "near_planar_centers": 0,
            "missing_atom_centers": 0,
            "proxy_residue_substitution_count": 0,
            "min_abs_volume": float(min_abs_volume),
            "inversions": [],
            "proxy_substitutions": [],
            "unassessed_residues": [],
        }

    ref_comps: list[str] | None = None
    if reference_instance is not None and len(reference_instance.residue_details) == len(details):
        ref_comps = [r.comp_id for r in reference_instance.residue_details]
    elif declared_comp_ids is not None and len(declared_comp_ids) == len(details):
        ref_comps = [str(c).strip().upper() for c in declared_comp_ids]

    import gemmi

    expected_centers = 0
    evaluated_centers = 0
    inverted_centers = 0
    near_planar_centers = 0
    missing_atom_centers = 0
    proxy_subs: list[dict[str, Any]] = []
    inversions: list[dict[str, Any]] = []
    unassessed_residues: list[dict[str, Any]] = []

    for idx, res in enumerate(details):
        # 1. Reference D<->L comp_id proxy substitution check (catches D-AA silently replaced by L-AA!)
        if ref_comps is not None:
            ref_c = ref_comps[idx]
            ref_info = gemmi.find_tabulated_residue(ref_c)
            ref_is_d = ref_info.kind == gemmi.ResidueKind.AAD
            ref_is_l = ref_info.kind == gemmi.ResidueKind.AA
            if (ref_is_d and not res.is_d_amino_acid) or (ref_is_l and res.is_d_amino_acid):
                proxy_subs.append({
                    "position_1based": idx + 1,
                    "auth_seq_id": res.auth_seq_id,
                    "reference_comp_id": ref_c,
                    "observed_comp_id": res.comp_id,
                    "reference_kind": ref_info.kind.name,
                    "observed_kind": res.residue_kind,
                })

        if res.comp_id == "GLY":
            continue
        if res.residue_kind not in ("AA", "AAD"):
            continue
        expected_centers += 1
        expected_sign = -1 if res.is_d_amino_acid else 1

        n_alts = res.atom_altlocs("N")
        ca_alts = res.atom_altlocs("CA")
        c_alts = res.atom_altlocs("C")
        cb_alts = res.atom_altlocs("CB")
        if not (n_alts and ca_alts and c_alts and cb_alts):
            missing_atom_centers += 1
            unassessed_residues.append({
                "position_1based": idx + 1,
                "auth_seq_id": res.auth_seq_id,
                "comp_id": res.comp_id,
                "reason": "missing_chiral_atoms",
            })
            continue

        all_alt_keys = sorted((set(n_alts) | set(ca_alts) | set(c_alts) | set(cb_alts)) - {""})
        if not all_alt_keys:
            all_alt_keys = [""]

        res_inverted = False
        res_near_planar = False
        res_evaluated = False
        for ak in all_alt_keys:
            p_n = n_alts.get(ak) or n_alts.get("")
            p_ca = ca_alts.get(ak) or ca_alts.get("")
            p_c = c_alts.get(ak) or c_alts.get("")
            p_cb = cb_alts.get(ak) or cb_alts.get("")
            if not (p_n and p_ca and p_c and p_cb):
                continue
            vol = _signed_tetrahedral_volume(p_n, p_ca, p_c, p_cb)
            res_evaluated = True
            if abs(vol) < float(min_abs_volume):
                res_near_planar = True
                unassessed_residues.append({
                    "position_1based": idx + 1,
                    "auth_seq_id": res.auth_seq_id,
                    "comp_id": res.comp_id,
                    "altloc": ak or "default",
                    "volume": round(vol, 4),
                    "reason": "near_planar",
                })
            elif (vol > 0 and expected_sign < 0) or (vol < 0 and expected_sign > 0):
                res_inverted = True
                inversions.append({
                    "position_1based": idx + 1,
                    "auth_seq_id": res.auth_seq_id,
                    "comp_id": res.comp_id,
                    "expected_kind": res.residue_kind,
                    "altloc": ak or "default",
                    "signed_volume": round(vol, 4),
                })

        if not res_evaluated:
            missing_atom_centers += 1
            unassessed_residues.append({
                "position_1based": idx + 1,
                "auth_seq_id": res.auth_seq_id,
                "comp_id": res.comp_id,
                "reason": "incompatible_altlocs",
            })
        else:
            evaluated_centers += 1
            if res_inverted:
                inverted_centers += 1
            elif res_near_planar:
                near_planar_centers += 1

    if inverted_centers > 0 or proxy_subs:
        verdict = "FAIL"
    elif missing_atom_centers > 0 or near_planar_centers > 0 or (expected_centers > 0 and evaluated_centers == 0):
        verdict = "UNASSESSED"
    else:
        verdict = "PASS"

    return {
        "verdict": verdict,
        "expected_centers": expected_centers,
        "evaluated_centers": evaluated_centers,
        "inverted_centers": inverted_centers,
        "near_planar_centers": near_planar_centers,
        "missing_atom_centers": missing_atom_centers,
        "proxy_residue_substitution_count": len(proxy_subs),
        "min_abs_volume": float(min_abs_volume),
        "d_aa_count": sum(1 for r in details if r.is_d_amino_acid),
        "non_canonical_count": sum(1 for r in details if r.is_non_canonical),
        "inversions": inversions,
        "proxy_substitutions": proxy_subs,
        "unassessed_residues": unassessed_residues,
    }


def check_chirality(
    bundle: EntityBundle,
    instance: MolecularInstance,
    *,
    reference_instance: MolecularInstance | None = None,
    declared_comp_ids: Sequence[str] | None = None,
    min_abs_volume: float = DEFAULT_MIN_ABS_CHIRAL_VOLUME,
) -> dict[str, Any]:
    """Audit L/D C-alpha tetrahedral stereochemistry and D->L proxy substitutions with ensemble honesty."""
    if bundle.model_selection_source == "ensemble_no_representative" and bundle.ensemble_models:
        verdicts: list[str] = []
        reports: list[dict[str, Any]] = []
        for mname, minsts in bundle.ensemble_models:
            matched = next(
                (i for i in minsts if i.entity_kind == "polymer" and i.auth_asym_id == instance.auth_asym_id and i.label_asym_id == instance.label_asym_id),
                None,
            )
            if matched is None:
                verdicts.append("UNASSESSED")
                continue
            r = _check_chirality_single_instance(
                matched,
                reference_instance=reference_instance,
                declared_comp_ids=declared_comp_ids,
                min_abs_volume=min_abs_volume,
            )
            verdicts.append(r["verdict"])
            reports.append({"model": mname, **r})
        if len(set(verdicts)) == 1 and reports:
            base = dict(reports[0])
            base["model_selection"] = {"source": bundle.model_selection_source, "models_checked": len(reports), "unanimous": True}
            return base
        return {
            "verdict": "UNASSESSED",
            "reason": f"multi_model_ensemble_no_representative_divergent:{sorted(set(verdicts))}",
            "expected_centers": reports[0]["expected_centers"] if reports else 0,
            "evaluated_centers": 0,
            "inverted_centers": max((r["inverted_centers"] for r in reports), default=0),
            "near_planar_centers": max((r["near_planar_centers"] for r in reports), default=0),
            "missing_atom_centers": 0,
            "proxy_residue_substitution_count": max((r["proxy_residue_substitution_count"] for r in reports), default=0),
            "min_abs_volume": float(min_abs_volume),
            "model_selection": {"source": bundle.model_selection_source, "models_checked": len(reports), "verdicts": sorted(set(verdicts))},
        }

    rep = _check_chirality_single_instance(
        instance,
        reference_instance=reference_instance,
        declared_comp_ids=declared_comp_ids,
        min_abs_volume=min_abs_volume,
    )
    rep["model_selection"] = {
        "model": bundle.selected_model_name,
        "source": bundle.model_selection_source,
        "model_count": bundle.model_count,
    }
    return rep


def duval_least_rotation(seq: str) -> str:
    """Lexicographically smallest rotation of a cyclic sequence (Booth's O(n) algorithm)."""
    s = str(seq or "")
    n = len(s)
    if n <= 1:
        return s
    ss = s + s
    f = [-1] * (2 * n)
    k = 0
    for j in range(1, 2 * n):
        i = f[j - k - 1]
        while i != -1 and ss[j] != ss[k + i + 1]:
            if ss[j] < ss[k + i + 1]:
                k = j - i - 1
            i = f[i]
        if i == -1 and ss[j] != ss[k]:
            if ss[j] < ss[k]:
                k = j
            f[j - k] = -1
        else:
            f[j - k] = i + 1
    return ss[k : k + n]


def canonical_cyclic_tokens(tokens: Sequence[str]) -> tuple[str, ...]:
    """Lexicographically smallest cyclic rotation of a residue/comp_id token tuple."""
    t = tuple(str(x) for x in tokens)
    n = len(t)
    if n <= 1:
        return t
    return min(t[i:] + t[:i] for i in range(n))


def canonical_cyclic_key(
    sequence: str,
    chemistry: str = "linear",
    *,
    comp_ids: Sequence[str] = (),
) -> str:
    """Canonical sequence/topology key preserving stereochemistry (D-AA != L-AA)."""
    chem = str(chemistry or "linear").strip().lower()
    if chem == "head_to_tail_amide":
        if comp_ids:
            rot = canonical_cyclic_tokens([c.strip().upper() for c in comp_ids])
            return f"head_tail:{'-'.join(rot)}"
        return f"head_tail:{duval_least_rotation(sequence.strip().upper())}"
    if comp_ids:
        return f"{chem}:{'-'.join(c.strip().upper() for c in comp_ids)}"
    return f"{chem}:{sequence.strip().upper()}"


def compute_member_entity_digest(
    instance: MolecularInstance | None,
    *,
    chemistry: str = "linear",
    covalent_links: Sequence[Mapping[str, Any]] = (),
) -> tuple[str, str]:
    """Compute canonical `(member_entity_sha256, ENTITY_DIGEST_VERSION)`.

    Captures molecular identity, covalent topology, and per-residue stereochemistry (`comp_ids` +
    `residue_kind`), strictly separate from file-byte `structure_sha256` so cross-generation
    consumption blocking on `(member_id, structure_sha256)` stays strictly monotonic.
    """
    if instance is None:
        payload: dict[str, Any] = {
            "version": ENTITY_DIGEST_VERSION,
            "entity_kind": "missing",
            "chemistry": str(chemistry or "linear").strip().lower(),
        }
    elif instance.entity_kind == "ligand":
        payload = {
            "version": ENTITY_DIGEST_VERSION,
            "entity_kind": "ligand",
            "comp_id": instance.comp_id,
            "element_counts": list(instance.element_counts),
        }
    else:
        comp_ids = list(instance.comp_ids)
        stereo = [r.residue_kind for r in instance.residue_details]
        payload = {
            "version": ENTITY_DIGEST_VERSION,
            "entity_kind": "polymer",
            "polymer_type": instance.polymer_type,
            "sequence": instance.sequence,
            "comp_ids": comp_ids,
            "stereo_profile": stereo,
            "chemistry": str(chemistry or "linear").strip().lower(),
            "canonical_key": canonical_cyclic_key(instance.sequence, chemistry, comp_ids=comp_ids),
            "covalent_links": [dict(x) for x in covalent_links],
        }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest(), ENTITY_DIGEST_VERSION
