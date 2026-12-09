"""Holo enzyme co-fold & Near-Attack Conformation (NAC) 4-tier geometric evaluator.

Reuses gx_struct_math.kabsch_align_proper (read-only, SO(3) det=+1) and evaluates four
strictly separated physical tiers without conflating computational geometry with catalysis:
1. global_scaffold_fold: backbone pLDDT summary (+ optional self-consistency backbone RMSD)
2. motif_preorganization: symmetry-aware active-site heavy-atom RMSD (ASP OD1/OD2, GLU OE1/OE2,
   ARG NH1/NH2, PHE/TYR CD1/CD2 & CE1/CE2, VAL CG1/CG2, LEU CD1/CD2) + optional Apo-vs-Holo comparison
3. holo_nac_geometry: required metal/cofactor coordination, cross-interface steric clashes (< 2.0 A
   rejected as clash rather than binding), and catalytic NAC attack distance & angle windows;
   strictly UNASSESSED on Apo-only or unconfirmed substrate structures
4. experimental_catalysis: independent wet-lab denominator (computational geometry never proves catalysis)

Also enforces anti-cheat blind folding for de novo scaffolds:
- When fold_provenance.track == "de_novo", requires templates == off/false AND design MSA == empty/none.
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

# Symmetry-equivalent terminal atom pairs that can flip under 180-deg chi rotation
SYMMETRY_SWAP_GROUPS: dict[str, list[list[tuple[str, str]]]] = {
    "ASP": [[("OD1", "OD2")]],
    "GLU": [[("OE1", "OE2")]],
    "ARG": [[("NH1", "NH2")]],
    "PHE": [[("CD1", "CD2"), ("CE1", "CE2")]],
    "TYR": [[("CD1", "CD2"), ("CE1", "CE2")]],
    "VAL": [[("CG1", "CG2")]],
    "LEU": [[("CD1", "CD2")]],
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _joint(checks):
    """A conjunction of required observations, including observations that could not be made."""
    return False if False in checks else None if None in checks else True


def _agreed(values):
    """One value is reportable when all possible physical instances give that value."""
    return values[0] if values and all(value == values[0] for value in values) else None


def _in_window(value, window):
    return None if value is None else window[0] <= value <= window[1]


def _nac_check(index, constraint, motif, catalytic, substrates, angle_degrees):
    fallback = motif["catalytic_residues"][int(constraint.get("motif_index", 0))]
    cat_key = (str(constraint.get("catalytic_chain", fallback["chain"])),
               int(constraint.get("catalytic_auth_seq_id", fallback["auth_seq_id"])))
    residue = catalytic.get(cat_key)
    names = constraint.get("catalytic_atoms") or [constraint.get("catalytic_atom", "")]
    cat_names = {str(name).upper() for name in names if name}
    for group in SYMMETRY_SWAP_GROUPS.get(residue.comp_id if residue else "", ()):
        for pair in group:
            if cat_names.intersection(pair):
                cat_names.update(pair)
    target = str(constraint.get("substrate_atom") or "").upper()
    axis = str(constraint.get("substrate_axis_atom") or "").upper()
    component = str(constraint.get("substrate_resname") or "").upper()
    distance_window = list(map(float, constraint.get("distance_window_angstrom") or (2.2, 4.2)))
    angle_window = constraint.get("angle_window_deg")
    angles = list(map(float, angle_window)) if angle_window else None
    placements = list(residue.coexisting_sites(sorted(cat_names))) if residue and cat_names else [("", ())]
    measurements = []
    for ligand in substrates:
        if component and ligand.comp_id != component:
            continue
        for ligand_alt, sites in ligand.coexisting_sites((target, axis) if angles else (target,)):
            center = sites[0]
            leaving = sites[-1] if angles else None
            for protein_alt, atoms in placements:
                located = (atom for atom in atoms if atom and atom.located)
                distance, nearest = min(((math.dist(atom.coord, center.coord), atom) for atom in located),
                    key=lambda item: item[0], default=(None, None)) if center and center.located else (None, None)
                angle = (angle_degrees(nearest.coord, center.coord, leaving.coord)
                         if nearest and leaving and leaving.located else None)
                d_ok = _in_window(distance, distance_window)
                a_ok = _in_window(angle, angles) if angles else None
                measurements.append({
                    "chain": ligand.auth_asym_id, "label_chain": ligand.label_asym_id,
                    "auth_seq_id": ligand.auth_seq_id, "label_seq_id": ligand.label_seq_id,
                    "ins_code": ligand.ins_code, "resname": ligand.comp_id, "altloc": ligand_alt,
                    "catalytic_altloc": protein_alt,
                    "catalytic_atom": (f"{residue.comp_id}{residue.auth_seq_id}.{nearest.atom_name}"
                                       if nearest else None),
                    "distance_angstrom": round(distance, 4) if distance is not None else None,
                    "attack_angle_deg": round(angle, 2) if angle is not None else None,
                    "distance_passed": d_ok, "angle_passed": a_ok,
                    "passed": _joint([d_ok, a_ok] if angles else [d_ok]),
                })
    summary = {key: _agreed([row[key] for row in measurements]) for key in
               ("catalytic_atom", "distance_angstrom", "attack_angle_deg", "distance_passed", "angle_passed", "passed")}
    return {"constraint_index": index, "label": constraint.get("label") or f"nac_{index}",
            "substrate_atom": target, "distance_window_angstrom": distance_window, "angle_window_deg": angles,
            **summary, "placements": measurements}


def _experimental_catalysis(provenance, structure_sha, source_row):
    """Summarize typed observations in the bound provenance, keeping the subject and row locator."""
    claim = provenance.get("experimental_catalysis")
    claim = claim if isinstance(claim, dict) else {}
    declared = claim.get("confirmed_active")
    # A summary can point at a row. Only an identified, bound observation supplies its result.
    inline_locator = source_row({key: value for key, value in claim.items() if key not in ("source_ref", "source")})
    records = claim.get("measurements", provenance.get("measurements", [claim] if inline_locator else []))
    observations = {}
    for record in records if isinstance(records, list) else ():
        if not isinstance(record, dict):
            continue
        locator = source_row({**record, "source_ref": record.get("source_ref") or claim.get("source_ref")})
        identity = (locator.get("source_ref"),
                    locator.get("row_id"), locator.get("measurement_id"))
        subject = record.get("structure_sha256", claim.get("structure_sha256", provenance.get("structure_sha256")))
        value = record.get("confirmed_active")
        if (subject == structure_sha and isinstance(value, bool) and isinstance(identity[0], str)
                and identity[0].strip() and any(part is not None for part in identity[1:])
                and all(isinstance(part, (str, int, type(None))) for part in identity)):
            observations.setdefault(identity, set()).add(value)
    values = [next(iter(values)) if len(values) == 1 else None for values in observations.values()]
    measured = _agreed(values)
    if "confirmed_active" in claim and (type(declared) is not bool or declared is not measured):
        measured = None
    return {"status": {True: "CONFIRMED_ACTIVE", False: "MEASURED_INACTIVE", None: "UNASSESSED"}[measured],
            "n_measured": len(observations), "reported_n_measured": claim.get("n_measured"),
            "confirmed_active": measured, "source_ref": _agreed([key[0] for key in observations]),
            "reported_source_ref": claim.get("source_ref"),
            "source_rows": [dict(source_ref=ref, row_id=loc, measurement_id=mid,
                                 confirmed_active=_agreed(sorted(values)))
                            for (ref, loc, mid), values in observations.items()],
            "computational_geometry_proves_catalysis": False}


def _load_optional_structure(path: Path | None, parse_fn) -> dict[str, Any] | None:
    if path is None or str(path) in ("", "NONE", "none", "null", "/dev/null") or not path.is_file():
        return None
    raw = path.read_bytes()
    # Sentinel guard: if a JSON file was padded into the optional apo_structure slot, skip it
    head = raw.lstrip()[:1]
    if head in (b"{", b"["):
        return None
    parsed = parse_fn(raw, filename=path.name)
    if not parsed.get("chains"):
        return None
    parsed["sha256"] = _sha256(raw)
    return parsed


def _resolve_motif_residues_on_structure(
    parsed: Mapping[str, Any],
    motif_doc: Mapping[str, Any],
    residue_map: Mapping[str, Any] | None = None,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Match each reference catalytic residue to its observed residue in the predicted structure."""
    rmap = dict(residue_map or {})
    matched: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for idx, ref_res in enumerate(motif_doc.get("catalytic_residues") or ()):
        ref_ch = str(ref_res["chain"])
        ref_auth = int(ref_res["auth_seq_id"])
        key_full = f"{ref_ch}:{ref_auth}"
        override = rmap.get(key_full) or rmap.get(str(ref_auth)) or rmap.get(str(idx))
        if isinstance(override, dict):
            obs_ch = str(override.get("chain") or ref_ch)
            obs_auth = int(override["auth_seq_id"])
        elif isinstance(override, int):
            obs_ch, obs_auth = ref_ch, override
        else:
            obs_ch, obs_auth = ref_ch, ref_auth

        if obs_ch not in parsed["chains"]:
            raise ValueError(f"Predicted structure is missing catalytic chain {obs_ch!r}.")
        by_auth = {int(r["auth_seq_id"]): r for r in parsed["chains"][obs_ch] if not r["ins_code"]}
        if obs_auth not in by_auth:
            raise ValueError(
                f"Predicted structure is missing catalytic residue {obs_ch}:{obs_auth} "
                f"(ref {ref_ch}:{ref_auth} {ref_res['resname']})."
            )
        obs_res = by_auth[obs_auth]
        if obs_res["aa"] != ref_res["aa"]:
            raise ValueError(
                f"Catalytic residue identity mutated at {obs_ch}:{obs_auth}: "
                f"motif requires {ref_res['aa']!r}, predicted structure has {obs_res['aa']!r}."
            )
        matched.append((ref_res, obs_res))
    return matched


def _symmetry_aware_motif_rmsd(
    matched: Sequence[tuple[dict[str, Any], dict[str, Any]]],
    kabsch_align_proper,
) -> dict[str, Any]:
    """Compute proper-rotation SO(3) heavy-atom and backbone RMSD over catalytic residues with symmetry flips."""
    if not matched:
        return {
            "status": "UNASSESSED",
            "heavy_atom_rmsd_angstrom": None,
            "backbone_rmsd_angstrom": None,
            "n_residues": 0,
            "n_heavy_atoms_paired": 0,
        }

    # Backbone-only RMSD (N, CA, C, O)
    bb_ref: list[tuple[float, float, float]] = []
    bb_obs: list[tuple[float, float, float]] = []
    for ref_r, obs_r in matched:
        for an in ("N", "CA", "C", "O"):
            if an in ref_r["atoms"] and an in obs_r["atoms"]:
                bb_ref.append(tuple(ref_r["atoms"][an]))
                bb_obs.append(tuple(obs_r["atoms"][an]))
    bb_rmsd = float(kabsch_align_proper(bb_obs, bb_ref)["rmsd_angstrom"]) if len(bb_ref) >= 3 else None

    # Build per-residue heavy-atom pair list + symmetry swap options
    per_res_atoms: list[tuple[dict[str, Any], dict[str, Any], list[str], list[list[tuple[str, str]]]]] = []
    total_flips = 0
    for ref_r, obs_r in matched:
        common = sorted(
            an for an in ref_r["atoms"]
            if an in obs_r["atoms"] and not an.startswith("H")
        )
        swaps: list[list[tuple[str, str]]] = []
        for grp in SYMMETRY_SWAP_GROUPS.get(ref_r["resname"], ()):
            if all(a in common and b in common for a, b in grp):
                swaps.append(grp)
        total_flips += len(swaps)
        per_res_atoms.append((ref_r, obs_r, common, swaps))

    def _eval_choice(flip_flags: Sequence[bool]) -> tuple[float, float, int]:
        ref_pts: list[tuple[float, float, float]] = []
        obs_pts: list[tuple[float, float, float]] = []
        fi = 0
        for ref_r, obs_r, common, swaps in per_res_atoms:
            remap: dict[str, str] = {}
            for grp in swaps:
                do_flip = flip_flags[fi]
                fi += 1
                if do_flip:
                    for a, b in grp:
                        remap[a] = b
                        remap[b] = a
            for an in common:
                ref_pts.append(tuple(ref_r["atoms"][an]))
                obs_pts.append(tuple(obs_r["atoms"][remap.get(an, an)]))
        if len(ref_pts) < 3:
            return math.inf, 1.0, len(ref_pts)
        res = kabsch_align_proper(obs_pts, ref_pts)
        return float(res["rmsd_angstrom"]), float(res["det_R"]), len(ref_pts)

    best_rmsd = math.inf
    best_det = 1.0
    best_flips: list[bool] = [False] * total_flips
    n_paired = 0

    if total_flips <= 10:
        for combo in itertools.product((False, True), repeat=total_flips):
            rmsd, det_r, n_p = _eval_choice(combo)
            n_paired = n_p
            if rmsd < best_rmsd:
                best_rmsd, best_det, best_flips = rmsd, det_r, list(combo)
    else:
        # Greedy coordinate descent for very large motifs
        cur = [False] * total_flips
        best_rmsd, best_det, n_paired = _eval_choice(cur)
        for idx in range(total_flips):
            cand = list(cur)
            cand[idx] = True
            rmsd, det_r, _ = _eval_choice(cand)
            if rmsd < best_rmsd:
                best_rmsd, best_det, cur = rmsd, det_r, cand
        best_flips = cur

    return {
        "heavy_atom_rmsd_angstrom": round(best_rmsd, 4) if math.isfinite(best_rmsd) else None,
        "backbone_rmsd_angstrom": round(bb_rmsd, 4) if bb_rmsd is not None else None,
        "proper_rotation_det_R": round(best_det, 6),
        "symmetry_flips_evaluated": (2 ** total_flips) if total_flips <= 10 else (total_flips + 1),
        "symmetry_flips_applied": sum(1 for x in best_flips if x),
        "n_residues": len(matched),
        "n_heavy_atoms_paired": n_paired,
    }


def _audit_blind_fold(prov: Mapping[str, Any]) -> dict[str, Any]:
    track = str(prov.get("track") or "natural_engineering").strip().lower()
    raw_tpl = prov.get("templates", prov.get("use_template"))
    raw_msa = prov.get("design_msa", prov.get("msa_mode", prov.get("use_msa")))

    def _is_off(val: Any) -> bool:
        if val is False or val is None:
            return True
        if isinstance(val, str) and val.strip().lower() in ("off", "false", "none", "empty", "0", "disabled"):
            return True
        return False

    if track == "de_novo":
        tpl_declared = ("templates" in prov) or ("use_template" in prov)
        msa_declared = ("design_msa" in prov) or ("msa_mode" in prov) or ("use_msa" in prov)
        tpl_ok = tpl_declared and _is_off(raw_tpl)
        msa_ok = msa_declared and _is_off(raw_msa)
        passed = bool(tpl_ok and msa_ok)
        reasons = []
        if not tpl_ok:
            reasons.append(f"de_novo scaffold requires templates=off/false (got {raw_tpl!r})")
        if not msa_ok:
            reasons.append(f"de_novo scaffold requires design_msa=empty/off (got {raw_msa!r})")
        return {
            "track": track,
            "templates_effective": raw_tpl,
            "design_msa_effective": raw_msa,
            "passed": passed,
            "status": "PASS" if passed else "FAIL (template_or_msa_leakage)",
            "reasons": reasons,
        }

    return {
        "track": track,
        "templates_effective": raw_tpl,
        "design_msa_effective": raw_msa,
        "passed": True,
        "status": "PASS_NATURAL_CONTROLLED_MSA",
        "reasons": [],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--structure", required=True, type=Path)
    parser.add_argument("--catalytic-motif", required=True, type=Path)
    parser.add_argument("--fold-provenance", required=True, type=Path)
    parser.add_argument("--apo-structure", default=None, type=Path)
    parser.add_argument("--shared", required=True, type=Path)
    parser.add_argument("--kabsch-mod", required=True, type=Path)
    parser.add_argument("--motif-rmsd-max-angstrom", type=float, default=1.5)
    parser.add_argument("--clash-cutoff-angstrom", type=float, default=2.0)
    parser.add_argument("--metal-coordination-cutoff-angstrom", type=float, default=2.8)
    parser.add_argument("--plddt-min-threshold", type=float, default=70.0)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()

    sys.path.insert(0, str(args.shared.parent))
    sys.path.insert(0, str(args.kabsch_mod.parents[1]))  # gx_libs/
    from enzyme_panel_lib import parse_structure_coords, source_row, structure_view
    from gx_struct_math import angle_degrees, kabsch_align_proper

    struct_bytes = args.structure.read_bytes()
    struct_sha = _sha256(struct_bytes)
    parsed, instances = structure_view(struct_bytes, filename=args.structure.name)
    if not parsed["chains"]:
        raise ValueError("Predicted structure contains zero protein chains.")

    motif_bytes = args.catalytic_motif.read_bytes()
    motif_doc = json.loads(motif_bytes)
    if motif_doc.get("schema") != "gx.catalytic_motif/1":
        raise ValueError(f"Expected gx.catalytic_motif/1, got {motif_doc.get('schema')!r}.")

    prov = json.loads(args.fold_provenance.read_bytes())
    if not isinstance(prov, dict):
        raise ValueError("fold_provenance must be a JSON object.")

    # 0. Anti-cheat blind fold audit
    blind_audit = _audit_blind_fold(prov)

    # 1. Tier 1: global_scaffold_fold (pLDDT + optional self-consistency RMSD)
    ca_bfactors: list[float] = []
    for ch_res in parsed["chains"].values():
        for r in ch_res:
            if "CA" in r.get("bfactors", {}):
                ca_bfactors.append(float(r["bfactors"]["CA"]))
    if ca_bfactors:
        max_b = max(ca_bfactors)
        # Normalize 0..1 pLDDT scale to 0..100 if needed
        scale = 100.0 if 0.0 < max_b <= 1.0 else 1.0
        plddt_vals = [b * scale for b in ca_bfactors]
        mean_plddt = round(sum(plddt_vals) / len(plddt_vals), 3)
        min_plddt = round(min(plddt_vals), 3)
        plddt_source = "structure_ca_bfactor"
    elif isinstance(prov.get("mean_plddt"), (int, float)):
        val = float(prov["mean_plddt"])
        mean_plddt = round(val * 100.0 if val <= 1.0 else val, 3)
        min_plddt = None
        plddt_source = "fold_provenance"
    else:
        mean_plddt = None
        min_plddt = None
        plddt_source = "unavailable"

    sc_rmsd = prov.get("self_consistency_rmsd_angstrom")
    tier1_passed = (mean_plddt is not None and mean_plddt >= float(args.plddt_min_threshold))
    global_scaffold_fold = {
        "status": "PASS" if tier1_passed else ("UNASSESSED" if mean_plddt is None else "FAIL"),
        "mean_plddt": mean_plddt,
        "min_plddt": min_plddt,
        "plddt_threshold": float(args.plddt_min_threshold),
        "plddt_source": plddt_source,
        "self_consistency_rmsd_angstrom": float(sc_rmsd) if isinstance(sc_rmsd, (int, float)) else None,
        "n_protein_residues": sum(len(v) for v in parsed["chains"].values()),
    }

    # 2. Tier 2: motif_preorganization (symmetry-aware active-site heavy-atom RMSD + optional Apo comparison)
    matched = _resolve_motif_residues_on_structure(parsed, motif_doc, prov.get("residue_map"))
    holo_motif = _symmetry_aware_motif_rmsd(matched, kabsch_align_proper)
    rmsd_val = holo_motif["heavy_atom_rmsd_angstrom"]
    motif_passed = (rmsd_val is not None and rmsd_val <= float(args.motif_rmsd_max_angstrom))

    apo_parsed = _load_optional_structure(args.apo_structure, parse_structure_coords)
    apo_comparison: dict[str, Any] | None = None
    if apo_parsed is not None:
        apo_matched = _resolve_motif_residues_on_structure(apo_parsed, motif_doc, prov.get("apo_residue_map") or prov.get("residue_map"))
        apo_motif = _symmetry_aware_motif_rmsd(apo_matched, kabsch_align_proper)
        apo_rmsd = apo_motif["heavy_atom_rmsd_angstrom"]
        apo_comparison = {
            "apo_structure_sha256": apo_parsed["sha256"],
            "apo_heavy_atom_rmsd_angstrom": apo_rmsd,
            "apo_backbone_rmsd_angstrom": apo_motif["backbone_rmsd_angstrom"],
            "delta_holo_minus_apo_rmsd_angstrom": (
                round(rmsd_val - apo_rmsd, 4) if (rmsd_val is not None and apo_rmsd is not None) else None
            ),
            "preorganized_within_threshold": bool(apo_rmsd is not None and apo_rmsd <= float(args.motif_rmsd_max_angstrom)),
        }

    motif_preorganization = {
        "status": "PASS" if motif_passed else ("UNASSESSED" if rmsd_val is None else "FAIL"),
        "motif_rmsd_max_angstrom": float(args.motif_rmsd_max_angstrom),
        **holo_motif,
        "apo_comparison": apo_comparison,
    }

    # 3. Tier 3: holo_nac_geometry (metal coordination, cross-interface clashes < 2.0 A, NAC distance & angle)
    hetatms = parsed["hetatms"]
    metals_obs = [h for h in hetatms if h["is_metal"]]
    sub_filter = {str(x).upper() for x in (motif_doc.get("substrate_resnames") or ())}
    if prov.get("substrate_resname"):
        sub_filter.add(str(prov["substrate_resname"]).upper())
    non_metal_het = [h for h in hetatms if not h["is_metal"]]
    substrate_atoms = [h for h in non_metal_het if (not sub_filter or h["resname"] in sub_filter)]

    substrate_keys = {(h["chain"], h["label_chain"], h["auth_seq_id"], h["label_seq_id"], h["ins_code"], h["resname"])
                      for h in substrate_atoms}
    substrates = [instances[key] for key in sorted(substrate_keys)]

    required_metals = [str(m).upper() for m in (motif_doc.get("required_metals") or ())]
    substrate_identity_confirmed = prov.get("substrate_identity_confirmed", bool(sub_filter and substrates)) is True

    if not substrate_atoms or not substrate_identity_confirmed:
        holo_nac_geometry = {
            "status": "UNASSESSED",
            "reason_code": "apo_structure_only" if not non_metal_het else (
                "substrate_identity_unconfirmed" if not substrate_identity_confirmed else "missing_substrate"
            ),
            "n_substrate_atoms": len(substrate_atoms),
            "n_metal_atoms": len(metals_obs),
            "required_metals": required_metals,
            "observed_metals": sorted({m["resname"] for m in metals_obs}),
            "protein_substrate_clashes": None,
            "metal_coordination": [],
            "nac_checks": [],
        }
    else:
        # 3a. Cross-interface steric clashes (< clash_cutoff_angstrom between protein heavy atoms & substrate atoms)
        clash_cut = float(args.clash_cutoff_angstrom)
        clashes: list[dict[str, Any]] = []
        min_prot_sub_dist = math.inf
        for ch, res_list in parsed["chains"].items():
            for r in res_list:
                for an, p_xyz in r["atoms"].items():
                    if an.startswith("H"):
                        continue
                    for s_atom in substrate_atoms:
                        if s_atom["element"] == "H":
                            continue
                        d = math.dist(p_xyz, s_atom["xyz"])
                        if d < min_prot_sub_dist:
                            min_prot_sub_dist = d
                        if d < clash_cut:
                            clashes.append({
                                "protein_chain": ch,
                                "protein_res": f"{r['resname']}{r['auth_seq_id']}.{an}",
                                "substrate_atom": f"{s_atom['resname']}{s_atom['auth_seq_id']}.{s_atom['atom_name']}",
                                "distance_angstrom": round(d, 4),
                            })

        # 3b. Required metal coordination check
        metal_cut = float(args.metal_coordination_cutoff_angstrom)
        metal_checks: list[dict[str, Any]] = []
        all_metals_ok = True
        catalytic_atom_pts = [
            (ref_r["role"], obs_r, an, xyz)
            for ref_r, obs_r in matched
            for an, xyz in obs_r["atoms"].items()
            if not an.startswith("H")
        ]
        for req_m in required_metals:
            cand_m = [m for m in metals_obs if m["resname"] == req_m or m["element"] == req_m]
            if not cand_m:
                all_metals_ok = False
                metal_checks.append({
                    "required_metal": req_m,
                    "present": False,
                    "coordinated": False,
                    "min_distance_to_catalytic_angstrom": None,
                })
                continue
            best_d = math.inf
            best_partner = None
            for m_atom in cand_m:
                for role, obs_r, an, xyz in catalytic_atom_pts:
                    d = math.dist(m_atom["xyz"], xyz)
                    if d < best_d:
                        best_d = d
                        best_partner = f"{obs_r['resname']}{obs_r['auth_seq_id']}.{an}"
            coord_ok = bool(best_d <= metal_cut)
            if not coord_ok:
                all_metals_ok = False
            metal_checks.append({
                "required_metal": req_m,
                "present": True,
                "coordinated": coord_ok,
                "cutoff_angstrom": metal_cut,
                "min_distance_to_catalytic_angstrom": round(best_d, 4) if math.isfinite(best_d) else None,
                "nearest_catalytic_atom": best_partner,
            })

        catalytic = {
            (ref["chain"], int(ref["auth_seq_id"])): instances[
                (obs["chain"], obs["label_chain"], obs["auth_seq_id"], obs["label_seq_id"], obs["ins_code"], obs["resname"])]
            for ref, obs in matched
        }
        nac_checks = [_nac_check(index, constraint, motif_doc, catalytic, substrates, angle_degrees)
                      for index, constraint in enumerate(motif_doc.get("nac_constraints") or ())]
        clash_free = not clashes
        passed = _joint([clash_free, all_metals_ok, *(check["passed"] for check in nac_checks)])
        nac_status = {True: "PASS", False: "FAIL", None: "UNASSESSED"}[passed]
        holo_nac_geometry = {
            "status": nac_status,
            "reason_code": "nac_geometry_unassessed" if passed is None else "holo_nac_verified" if passed else (
                "steric_clash_detected" if not clash_free else (
                    "required_metal_missing_or_uncoordinated" if not all_metals_ok else "nac_geometry_out_of_window"
                )
            ),
            "n_substrate_atoms": len(substrate_atoms),
            "n_metal_atoms": len(metals_obs),
            "min_protein_substrate_distance_angstrom": round(min_prot_sub_dist, 4) if math.isfinite(min_prot_sub_dist) else None,
            "clash_cutoff_angstrom": clash_cut,
            "n_protein_substrate_clashes": len(clashes),
            "protein_substrate_clashes": clashes[:20],
            "metal_coordination": metal_checks,
            "nac_checks": nac_checks,
        }

    # 4. Tier 4: experimental_catalysis (strictly separate wet-lab denominator)
    experimental_catalysis = _experimental_catalysis(prov, struct_sha, source_row)

    # Overall geometric & anti-cheat verdict (never claims experimental catalysis!)
    if not blind_audit["passed"]:
        overall_verdict = "REJECTED_BLIND_FOLD_LEAKAGE"
    elif global_scaffold_fold["status"] == "FAIL" or motif_preorganization["status"] == "FAIL":
        overall_verdict = "REJECTED_FOLD_OR_MOTIF_GEOMETRY"
    elif holo_nac_geometry["status"] == "FAIL":
        overall_verdict = "REJECTED_HOLO_NAC_OR_CLASH"
    elif holo_nac_geometry["status"] == "UNASSESSED":
        overall_verdict = "SCAFFOLD_AND_MOTIF_OK_HOLO_UNASSESSED"
    else:
        overall_verdict = "GEOMETRICALLY_COMPATIBLE_PENDING_WET_LAB_CATALYSIS"

    report = {
        "schema": "gx.eval_enzyme_holo/1",
        "method": "eval-enzyme-holo@3",
        "structure_sha256": struct_sha,
        "model_id": parsed["model_id"],
        "catalytic_motif_sha256": _sha256(motif_bytes),
        "motif_id": motif_doc.get("motif_id"),
        "overall_verdict": overall_verdict,
        "blind_fold_audit": blind_audit,
        "tiers": {
            "global_scaffold_fold": global_scaffold_fold,
            "motif_preorganization": motif_preorganization,
            "holo_nac_geometry": holo_nac_geometry,
            "experimental_catalysis": experimental_catalysis,
        },
        "summary_metrics": {
            "mean_plddt": global_scaffold_fold["mean_plddt"],
            "motif_heavy_atom_rmsd_angstrom": motif_preorganization["heavy_atom_rmsd_angstrom"],
            "n_protein_substrate_clashes": holo_nac_geometry.get("n_protein_substrate_clashes"),
            "holo_nac_status": holo_nac_geometry["status"],
            "blind_fold_passed": blind_audit["passed"],
            "experimental_catalysis_status": experimental_catalysis["status"],
        },
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
