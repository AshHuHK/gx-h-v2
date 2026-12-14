#!/usr/bin/env python3
"""Unified BindCraft/PyRosetta interface scorer (`rosetta-interface-filter@5`).

Zero `gx_struct_math` imports and zero hand-rolled mmCIF/PDB parsers: uses PEP 660 `gx_bio_entity`
+ Gemmi for coordinate parsing, receptor conservation, anti-impersonation provenance closure,
and strict Draft 2020-12 `gx.candidate_cohort/4` emission verified by `org.gx.bio-verifier@2.0.0`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import gx_bio_entity as gbe

CAPABILITY = "rosetta-interface-filter@5"
ENV_ID = "gx-rosetta-mcp"


class Refused(RuntimeError):
    """Structured provenance or input failure before scoring."""


def digest(path: Path) -> str:
    out = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            out.update(chunk)
    return out.hexdigest()


def _roles(spec: dict[str, Any], present: dict[str, str]) -> tuple[str, str]:
    targets = [
        e.get("chain") for e in spec.get("entities") or ()
        if isinstance(e, dict) and e.get("role") in ("target", "receptor", "scaffold") and e.get("chain") in present
    ]
    binders = [
        e.get("chain") for e in spec.get("entities") or ()
        if isinstance(e, dict) and e.get("role") in ("binder", "design", "designed", "ligand_protein") and e.get("chain") in present
    ]
    cm = spec.get("chain_mapping") if isinstance(spec.get("chain_mapping"), dict) else {}
    if not binders and isinstance(cm.get("designable_chains"), list):
        binders = [c for c in cm["designable_chains"] if c in present]
    if len(targets) == 1 and len(binders) == 1:
        return targets[0], binders[0]
    if len(targets) == 1 and not binders:
        rest = [c for c in sorted(present) if c != targets[0]]
        if len(rest) == 1:
            return targets[0], rest[0]
    raise Refused(f"Cannot unambiguously identify target and binder chains: targets={targets}, binders={binders}, present={sorted(present)}")


def _verify_provenance(
    structure_path: Path,
    spec: dict[str, Any],
    *,
    cohort_path: Path | None,
    target_spec_sha: str,
    candidate_id: str,
    scoring_role: str,
) -> dict[str, Any]:
    bundle = gbe.parse_structure(structure_path)
    actual_sha = bundle.sha256
    chain_seqs = {m.auth_asym_id: m.sequence for m in bundle.polymers()}
    target_chain, binder_chain = _roles(spec, chain_seqs)
    issues: list[dict[str, Any]] = []

    for ent in spec.get("entities") or ():
        if isinstance(ent, dict) and ent.get("chain") == target_chain and ent.get("role") in ("target", "receptor", "scaffold"):
            decl_seq = ent.get("sequence")
            if isinstance(decl_seq, str) and decl_seq.strip():
                exp = re.sub(r"\s+", "", decl_seq.strip().upper())
                if chain_seqs.get(target_chain, "") != exp:
                    issues.append({"reason": "frozen_receptor_mismatch", "chain": target_chain})

    cohort_doc = None
    if cohort_path is not None and cohort_path.is_file() and digest(cohort_path) != target_spec_sha:
        raw = json.loads(cohort_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("candidates"), list):
            cohort_doc = raw

    selected = None
    if cohort_doc is not None:
        cands = cohort_doc.get("candidates") or []
        if candidate_id:
            selected = next((c for c in cands if c.get("candidate_id") == candidate_id or c.get("member_id") == candidate_id), None)
            if selected is None:
                issues.append({"reason": "candidate_id_not_found_in_cohort", "candidate_id": candidate_id})
        else:
            selected = next((c for c in cands if (c.get("structure") or {}).get("sha256") == actual_sha), cands[0] if cands else None)

    prov: dict[str, Any] = {
        "scoring_role": scoring_role,
        "target_chain": target_chain,
        "binder_chain": binder_chain,
        "actual_read_structure_sha256": actual_sha,
        "observed_binder_sequence": chain_seqs[binder_chain],
        "candidate_id": None,
        "member_id": None,
        "expected_derived_sha256": None,
        "parent_structure_sha256": None,
        "attributed_to_redesigned_candidate": False,
        "issues": issues,
        "verified": False,
    }
    if selected is not None:
        st_meta = selected.get("structure") if isinstance(selected.get("structure"), dict) else {}
        lin = selected.get("evaluation_lineage") if isinstance(selected.get("evaluation_lineage"), dict) else {}
        exp_sha = st_meta.get("post_relax_structure_sha256") or st_meta.get("sha256") or lin.get("conformer_structure_sha256")
        parent_sha = st_meta.get("parent_structure_sha256") or lin.get("parent_structure_sha256") or lin.get("input_structure_sha256")
        exp_seq = str(selected.get("sequence") or "").strip().upper()
        prov.update(
            candidate_id=selected.get("candidate_id"),
            member_id=selected.get("member_id") or selected.get("candidate_id"),
            expected_derived_sha256=exp_sha,
            parent_structure_sha256=parent_sha,
        )
        if scoring_role != "baseline_control":
            if selected.get("quarantined") or (selected.get("verdicts") or {}).get("overall_verdict") == "QUARANTINED":
                issues.append({"reason": "candidate_quarantined_upstream", "candidate_id": selected.get("candidate_id")})
            if parent_sha and actual_sha == parent_sha and (
                (exp_sha and exp_sha != parent_sha) or selected.get("threaded") is True or (exp_seq and exp_seq != chain_seqs[binder_chain])
            ):
                issues.append({"reason": "parent_scaffold_impersonation_blocked", "chain": binder_chain})
            elif exp_seq and exp_seq != chain_seqs[binder_chain]:
                issues.append({"reason": "binder_sequence_mismatch_in_scored_coordinates", "chain": binder_chain})
            elif exp_sha and actual_sha != exp_sha:
                issues.append({"reason": "derived_structure_sha_mismatch", "expected": exp_sha, "actual": actual_sha})
            elif not issues and exp_sha and actual_sha == exp_sha:
                prov["attributed_to_redesigned_candidate"] = True
    prov["verified"] = len(issues) == 0
    return prov


def _relabelled(pose, target: str, binder: str, out: Path) -> Path:
    info = pose.pdb_info()
    mapping = {target: "A", binder: "B"}
    for residue in range(1, pose.total_residue() + 1):
        cur = info.chain(residue)
        if cur in mapping:
            info.chain(residue, mapping[cur])
    pose.pdb_info(info)
    written = out / "complex-AB.pdb"
    pose.dump_pdb(str(written))
    return written


def _thresholds(path: Path) -> dict[str, dict[str, Any]]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    wanted = {
        "binder_score": "Average_Binder_Energy_Score",
        "surface_hydrophobicity": "Average_Surface_Hydrophobicity",
        "interface_sc": "Average_ShapeComplementarity",
        "interface_dG": "Average_dG",
        "interface_dSASA": "Average_dSASA",
        "interface_nres": "Average_n_InterfaceResidues",
        "interface_interface_hbonds": "Average_n_InterfaceHbonds",
        "interface_delta_unsat_hbonds": "Average_n_InterfaceUnsatHbonds",
    }
    out = {}
    for metric, key in wanted.items():
        entry = doc.get(key)
        if isinstance(entry, dict) and entry.get("threshold") is not None:
            out[metric] = {"threshold": entry["threshold"], "higher_is_better": bool(entry["higher"]), "upstream_key": key}
    if not out:
        raise Refused(f"{path}: no structure-derived threshold carried a value")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--candidate-cohort", default="")
    ap.add_argument("--bindcraft", required=True, type=Path)
    ap.add_argument("--library-path", required=True, type=Path)
    ap.add_argument("--filter-set", required=True)
    ap.add_argument("--relax-repeats", required=True, type=int)
    ap.add_argument("--candidate-id", default="")
    ap.add_argument("--scoring-role", default="derived_candidate", choices=("derived_candidate", "baseline_control"))
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    target_spec_sha = digest(args.target_spec)
    cohort_path = Path(args.candidate_cohort) if args.candidate_cohort and Path(args.candidate_cohort).is_file() else None

    prov = _verify_provenance(
        args.structure, spec,
        cohort_path=cohort_path, target_spec_sha=target_spec_sha,
        candidate_id=args.candidate_id, scoring_role=args.scoring_role,
    )
    if not prov["verified"]:
        raise Refused("Scoring coordinate provenance verification failed: " + json.dumps(prov["issues"]))

    dalphaball = args.bindcraft / "functions/DAlphaBall.gcc"
    filters_path = args.bindcraft / "settings_filters" / f"{args.filter_set}_filters.json"
    for needed in (dalphaball, filters_path, args.bindcraft / "functions/pyrosetta_utils.py"):
        if not needed.exists():
            raise Refused(f"Required upstream file missing: {needed}")
    library = args.library_path.resolve()
    if not (library / "libgfortran.so.5").exists():
        raise Refused(f"{library} lacks libgfortran.so.5 for DAlphaBall.gcc")
    os.environ["LD_LIBRARY_PATH"] = os.pathsep.join([str(library)] + ([os.environ["LD_LIBRARY_PATH"]] if os.environ.get("LD_LIBRARY_PATH") else []))

    import pyrosetta as pr
    pr.init(
        f"-ignore_unrecognized_res -ignore_zero_occupancy false -mute all "
        f"-holes:dalphaball {dalphaball} -corrections::beta_nov16 true -relax:default_repeats {args.relax_repeats}"
    )
    sys.path.insert(0, str(args.bindcraft))
    from functions.pyrosetta_utils import score_interface
    from pyrosetta.rosetta.protocols.relax import FastRelax

    target_chain, binder_chain = prov["target_chain"], prov["binder_chain"]
    before_bundle = gbe.parse_structure(args.structure)
    before_seqs = {m.auth_asym_id: m.sequence for m in before_bundle.polymers()}

    input_pose = pr.pose_from_file(str(args.structure))
    working = _relabelled(input_pose, target_chain, binder_chain, out)
    raw_scores, _, _ = score_interface(str(working), binder_chain="B")

    pose = pr.pose_from_pdb(str(working))
    scorefxn = pr.get_fa_scorefxn()
    before_energy = float(scorefxn(pose))
    relax = FastRelax()
    relax.set_scorefxn(scorefxn)
    relax.apply(pose)
    after_energy = float(scorefxn(pose))
    relaxed_path = out / "complex-AB-relaxed.pdb"
    pose.dump_pdb(str(relaxed_path))

    rel_bundle = gbe.parse_structure(relaxed_path)
    rel_seqs = {m.auth_asym_id: m.sequence for m in rel_bundle.polymers()}
    if rel_seqs.get("A") != before_seqs[target_chain]:
        raise Refused("Receptor chain A mutated during Rosetta interface FastRelax")
    if rel_seqs.get("B") != before_seqs[binder_chain]:
        raise Refused("Binder chain B mutated during Rosetta interface FastRelax")

    scores, _, _ = score_interface(str(relaxed_path), binder_chain="B")
    rules = _thresholds(filters_path)
    checks = []
    for metric, rule in sorted(rules.items()):
        val = scores.get(metric)
        ok = isinstance(val, (int, float)) and (val >= rule["threshold"] if rule["higher_is_better"] else val <= rule["threshold"])
        checks.append({"metric": metric, "value": val, "threshold": rule["threshold"], "higher_is_better": rule["higher_is_better"], "passed": bool(ok)})
    passed = all(c["passed"] for c in checks)

    relaxed_sha = rel_bundle.sha256
    assessed = gbe.assess_complex(relaxed_path, binder_chains=["B"], receptor_chains=["A"])
    cid = prov["candidate_id"] or ("baseline-000" if args.scoring_role == "baseline_control" else "complex-000")
    mid = prov["member_id"] or cid
    eval_id = "eval-" + hashlib.sha256(f"{CAPABILITY}|{cid}|{args.scoring_role}|{prov['actual_read_structure_sha256']}|{relaxed_sha}".encode()).hexdigest()[:24]
    chemistry = str((spec.get("design_constraints") or {}).get("chemistry") or "linear")
    filters_passed_cnt = sum(1 for c in checks if c["passed"])
    overall_ok = bool(passed and (args.scoring_role == "baseline_control" or prov["attributed_to_redesigned_candidate"]))
    binder_inst = next((i for i in assessed["bundle"].polymers() if i.auth_asym_id == "B"), None)

    cohort = gbe.build_cohort_v4(
        job_id=f"rosetta-filter5-{started:%Y%m%dT%H%M%SZ}",
        capability=CAPABILITY,
        stage="parent_baseline" if args.scoring_role == "baseline_control" else "candidate_eval",
        architecture_family="rosetta",
        stage_role="evaluation",
        target_id=str(spec.get("target_id") or args.structure.stem),
        env_id=ENV_ID,
        chemistry=chemistry,
        candidates=[{
            "candidate_id": cid,
            "sequence": before_seqs[binder_chain],
            "chemistry": chemistry,
            "states": [{
                "member_id": mid,
                "evaluation_id": eval_id,
                "chemistry": chemistry,
                "files": [{"artifact_ref": relaxed_path.name, "format": "pdb", "sha256": relaxed_sha}],
                "chain_mapping": {
                    "binder_chain": "B",
                    "receptor_chains": ["A"],
                    "source_binder_chain": binder_chain,
                    "source_receptor_chains": target_chains,
                },
                "chemical_identity": {
                    "confirmed": True,
                    "comp_ids": list(binder_inst.comp_ids) if binder_inst is not None else [],
                    "parent_structure_sha256": prov["actual_read_structure_sha256"],
                    "member_entity_sha256": assessed["member_entity_sha256"],
                },
                "verdicts": {
                    "geometry_verdict": "PASS" if overall_ok else "FAIL",
                    "overall_verdict": "PROMOTABLE" if overall_ok else "REJECTED",
                    "passed_all": overall_ok,
                },
                "scores": [
                    {"metric": k, "value": float(v), "unit": "1", "capability": CAPABILITY}
                    for k, v in sorted(scores.items()) if isinstance(v, (int, float))
                ],
                "raw_measurements": {
                    **{k: float(v) for k, v in sorted(scores.items()) if isinstance(v, (int, float))},
                    "energy_before": float(before_energy),
                    "energy_after": float(after_energy),
                    "filters_passed": float(filters_passed_cnt),
                    "filters_applied": float(len(checks)),
                    "receptor_mutations": 0.0,
                },
            }],
        }],
    )
    cohort["denominators"] = {
        "generated": 1,
        "distinct_entities": 1,
        "evaluated": 1,
        "passed": 1 if overall_ok else 0,
        "filters_applied": len(checks),
        "filters_passed": filters_passed_cnt,
        "receptor_mutations": 0,
    }
    cohort["limitations"] = (
        "PyRosetta interface biophysics scores on FastRelaxed complex; requires orthogonal co-folding "
        "for conformational validation and never establishes wet-lab binding."
    )
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "candidate_id": cid,
        "scoring_role": args.scoring_role,
        "filters_passed": sum(1 for c in checks if c["passed"]),
        "filters_applied": len(checks),
        "energy_before": before_energy,
        "energy_after": after_energy,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
