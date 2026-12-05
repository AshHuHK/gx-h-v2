#!/usr/bin/env python3
"""Freeze schema-valid gx.evaluation_criteria/2 bound to named GX Macrocycle & Protein Eval Card profiles."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

CAPABILITY = "eval-macrocycle-profile-freeze@2"

PROFILES: dict[str, dict[str, Any]] = {
    "macrocycle_strict_rfpeptides": {
        "criteria_version": "gx-eval-macrocycle-rfpeptides-v1",
        "applicable_scope": "complex_site_and_pose",
        "selected_eval_cards": [
            "eval-macrocycle-topology-chem@1",
            "eval-macrocycle-af2-cyclic-refold@1",
            "eval-macrocycle-orthogonal-consensus@1",
            "eval-macrocycle-interface-developability@1",
        ],
        "dimensions": {
            "geometry": {
                "required": True,
                "closure_required": True,
                "chemistry": "head_to_tail_amide",
                "bond_range_angstrom": [1.15, 1.80],
                "min_clash_angstrom": 2.0,
                "forbidden_clearance_angstrom": 5.0,
            },
            "site_contact": {
                "required": True,
                "hotspot_origin": "researcher_explicit",
                "contact_cutoff_angstrom": 4.0,
                "min_hotspot_hits": 2,
                "min_hotspot_coverage": 0.35,
            },
            "pose_preservation": {
                "required": True,
                "max_pose_rmsd_angstrom": 2.5,
            },
        },
        "confidence_gates": [
            {"metric": "binder_mean_plddt", "operator": "ge", "threshold": 80.0, "scope": "all", "origin": "researcher_explicit", "required": True},
            {"metric": "iptm", "operator": "ge", "threshold": 0.70, "scope": "complex", "origin": "researcher_explicit", "required": True},
            {"metric": "mean_ipae_angstrom", "operator": "le", "threshold": 8.0, "scope": "complex", "origin": "researcher_explicit", "required": True},
            {"metric": "binder_backbone_rmsd_angstrom", "operator": "le", "threshold": 1.5, "scope": "all", "origin": "researcher_explicit", "required": True},
        ],
        "divergence_adjudication_policy": "conformer_scoped_unanimous",
        "notes": (
            "RFpeptides/RFD4/BoltzGen canonical L-AA cyclic binder profile. Primary refolder: "
            "af2-macrocycle-cofold-eval@1 (weight=100, complex_multimer_default or complex_ptm_template_holdout); "
            "secondary orthogonal: protenix-20250630-macrocycle-cofold-eval@2 or macrocycle-boltz2-cofold-eval@5; "
            "interface physics: eval-macrocycle-interface-developability@1 (PyRosetta cyclic-aware ddG/Sc/SAP/BUNs)."
        ),
    },
    "macrocycle_colabdesign_antigaming": {
        "criteria_version": "gx-eval-macrocycle-colabdesign-antigaming-v1",
        "applicable_scope": "complex_site_and_pose",
        "selected_eval_cards": [
            "eval-macrocycle-topology-chem@1",
            "eval-macrocycle-af2-cyclic-refold@1",
            "eval-macrocycle-orthogonal-consensus@1",
            "eval-macrocycle-interface-developability@1",
        ],
        "dimensions": {
            "geometry": {
                "required": True,
                "closure_required": True,
                "chemistry": "head_to_tail_amide",
                "bond_range_angstrom": [1.15, 1.80],
                "min_clash_angstrom": 2.0,
                "forbidden_clearance_angstrom": 5.0,
            },
            "site_contact": {
                "required": True,
                "hotspot_origin": "researcher_explicit",
                "contact_cutoff_angstrom": 4.0,
                "min_hotspot_hits": 2,
                "min_hotspot_coverage": 0.35,
            },
            "pose_preservation": {
                "required": True,
                "max_pose_rmsd_angstrom": 2.5,
            },
        },
        "confidence_gates": [
            {"metric": "binder_mean_plddt", "operator": "ge", "threshold": 82.0, "scope": "all", "origin": "researcher_explicit", "required": True},
            {"metric": "iptm", "operator": "ge", "threshold": 0.72, "scope": "complex", "origin": "researcher_explicit", "required": True},
            {"metric": "mean_ipae_angstrom", "operator": "le", "threshold": 7.5, "scope": "complex", "origin": "researcher_explicit", "required": True},
            {"metric": "binder_backbone_rmsd_angstrom", "operator": "le", "threshold": 1.5, "scope": "all", "origin": "researcher_explicit", "required": True},
        ],
        "divergence_adjudication_policy": "unanimous_pass",
        "notes": (
            "ColabDesign / AfCycDesign anti-circular-validation profile. Requires cross-weight AF2 holdout "
            "(complex_ptm_template_holdout vs complex_multimer_default) AND mandatory >=1 non-AF2 orthogonal "
            "refolder (protenix-20250630-macrocycle-cofold-eval@2 / macrocycle-boltz2-cofold-eval@5 / "
            "af3-macrocycle-cofold-eval@2) before PROMOTABLE."
        ),
    },
    "macrocycle_monomer_afcycdesign": {
        "criteria_version": "gx-eval-macrocycle-monomer-afcycdesign-v1",
        "applicable_scope": "monomer_geometry",
        "selected_eval_cards": [
            "eval-macrocycle-topology-chem@1",
            "eval-macrocycle-af2-cyclic-refold@1",
            "eval-macrocycle-orthogonal-consensus@1",
        ],
        "dimensions": {
            "geometry": {
                "required": True,
                "closure_required": True,
                "chemistry": "head_to_tail_amide",
                "bond_range_angstrom": [1.15, 1.80],
                "min_clash_angstrom": 2.0,
                "forbidden_clearance_angstrom": None,
            },
            "site_contact": {
                "required": False,
                "hotspot_origin": "researcher_explicit",
                "contact_cutoff_angstrom": 4.0,
                "min_hotspot_hits": 0,
                "min_hotspot_coverage": 0.0,
            },
            "pose_preservation": {
                "required": False,
                "max_pose_rmsd_angstrom": None,
            },
        },
        "confidence_gates": [
            {"metric": "binder_mean_plddt", "operator": "ge", "threshold": 85.0, "scope": "monomer", "origin": "researcher_explicit", "required": True},
            {"metric": "binder_backbone_rmsd_angstrom", "operator": "le", "threshold": 1.5, "scope": "monomer", "origin": "researcher_explicit", "required": True},
        ],
        "divergence_adjudication_policy": "unanimous_pass",
        "notes": (
            "AfCycDesign monomer foldability profile (PMC12095755). Uses af2-macrocycle-cofold-eval@1 "
            "monomer_ptm_5model (5 models, 6 recycles) + optional circular_shift_check + Protenix/Boltz-2 cross-check."
        ),
    },
    "macrocycle_noncanonical_boltz2_protenix": {
        "criteria_version": "gx-eval-macrocycle-noncanonical-v1",
        "applicable_scope": "complex_site_and_pose",
        "selected_eval_cards": [
            "eval-macrocycle-topology-chem@1",
            "eval-macrocycle-orthogonal-consensus@1",
            "eval-macrocycle-interface-developability@1",
        ],
        "dimensions": {
            "geometry": {
                "required": True,
                "closure_required": True,
                "chemistry": "head_to_tail_amide",
                "bond_range_angstrom": [1.15, 1.80],
                "min_clash_angstrom": 2.0,
                "forbidden_clearance_angstrom": 5.0,
            },
            "site_contact": {
                "required": True,
                "hotspot_origin": "researcher_explicit",
                "contact_cutoff_angstrom": 4.0,
                "min_hotspot_hits": 1,
                "min_hotspot_coverage": 0.25,
            },
            "pose_preservation": {
                "required": True,
                "max_pose_rmsd_angstrom": 3.0,
            },
        },
        "confidence_gates": [
            {"metric": "binder_mean_plddt", "operator": "ge", "threshold": 75.0, "scope": "all", "origin": "researcher_explicit", "required": True},
            {"metric": "iptm", "operator": "ge", "threshold": 0.60, "scope": "complex", "origin": "researcher_explicit", "required": True},
            {"metric": "binder_backbone_rmsd_angstrom", "operator": "le", "threshold": 2.0, "scope": "all", "origin": "researcher_explicit", "required": True},
        ],
        "divergence_adjudication_policy": "unanimous_pass",
        "notes": (
            "Non-canonical (D-AA / N-Me / thioether / lactam) macrocycle branch. AF2 cannot natively promote "
            "D-AA/N-Me peptides (hard-gated to INSUFFICIENT_EVIDENCE); validates via explicit covalent bond "
            "models (Boltz-2 / Protenix-20250630 / AF3) with stereochemical provenance preserved."
        ),
    },
    "protein_binder_bindcraft_standard": {
        "criteria_version": "gx-eval-protein-binder-bindcraft-v1",
        "applicable_scope": "complex_site_and_pose",
        "selected_eval_cards": [
            "eval-protein-binder-standard@1",
        ],
        "dimensions": {
            "geometry": {
                "required": True,
                "closure_required": False,
                "chemistry": "linear",
                "bond_range_angstrom": None,
                "min_clash_angstrom": 2.0,
                "forbidden_clearance_angstrom": 5.0,
            },
            "site_contact": {
                "required": True,
                "hotspot_origin": "researcher_explicit",
                "contact_cutoff_angstrom": 4.0,
                "min_hotspot_hits": 3,
                "min_hotspot_coverage": 0.40,
            },
            "pose_preservation": {
                "required": True,
                "max_pose_rmsd_angstrom": 2.0,
            },
        },
        "confidence_gates": [
            {"metric": "binder_mean_plddt", "operator": "ge", "threshold": 80.0, "scope": "all", "origin": "researcher_explicit", "required": True},
            {"metric": "iptm", "operator": "ge", "threshold": 0.80, "scope": "complex", "origin": "researcher_explicit", "required": True},
            {"metric": "mean_ipae_angstrom", "operator": "le", "threshold": 10.85, "scope": "complex", "origin": "researcher_explicit", "required": True},
            {"metric": "binder_backbone_rmsd_angstrom", "operator": "le", "threshold": 1.5, "scope": "all", "origin": "researcher_explicit", "required": True},
        ],
        "divergence_adjudication_policy": "unanimous_pass",
        "notes": (
            "Globular protein binder (60-180 aa) standard profile isolated from macrocycles "
            "(BindCraft default_filters.json / Bennett et al. 2023)."
        ),
    },
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--profile", required=True, choices=sorted(PROFILES))
    ap.add_argument("--goal-version", required=True, type=int)
    ap.add_argument("--branch-revision", required=True)
    ap.add_argument("--divergence-policy", required=True, choices=("inherit", "unanimous_pass", "conformer_scoped_unanimous"))
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        print(f"REFUSED: Unsupported target_spec schema {spec.get('schema')!r}", file=sys.stderr)
        return 2
    if (spec.get("screening") or {}).get("decision") != "permitted":
        print("REFUSED: Target screening decision is not 'permitted'", file=sys.stderr)
        return 2

    ts_sha = sha256_file(args.target_spec)
    preset = PROFILES[args.profile]
    div_policy = preset["divergence_adjudication_policy"] if args.divergence_policy == "inherit" else args.divergence_policy

    # Strictly conforms to contracts/science_io.schema.json#/$defs/EvaluationCriteriaV2 (additionalProperties: false)
    criteria_v2: dict[str, Any] = {
        "schema": "gx.evaluation_criteria/2",
        "target_id": str(spec.get("target_id") or "target"),
        "criteria_version": preset["criteria_version"],
        "frozen_at_goal_version": int(args.goal_version),
        "frozen_at_branch_revision": str(args.branch_revision),
        "target_spec_sha256": ts_sha,
        "applicable_scope": preset["applicable_scope"],
        "dimensions": preset["dimensions"],
        "confidence_gates": preset["confidence_gates"],
        "notes": preset["notes"] + f" | EvalCards={','.join(preset['selected_eval_cards'])}",
        "divergence_adjudication_policy": div_policy,
    }
    if spec.get("hotspot_origin"):
        criteria_v2["hotspot_origin"] = spec["hotspot_origin"]

    args.out.mkdir(parents=True, exist_ok=True)
    ec_path = args.out / "evaluation-criteria.json"
    ec_path.write_text(json.dumps(criteria_v2, indent=2) + "\n", encoding="utf-8")

    manifest_doc = {
        "schema": "gx.eval_card_profile_binding/1",
        "capability": CAPABILITY,
        "profile": args.profile,
        "selected_eval_cards": preset["selected_eval_cards"],
        "target_spec_sha256": ts_sha,
        "evaluation_criteria_sha256": sha256_file(ec_path),
        "divergence_adjudication_policy": div_policy,
    }
    (args.out / "profile-binding.json").write_text(json.dumps(manifest_doc, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest_doc, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
