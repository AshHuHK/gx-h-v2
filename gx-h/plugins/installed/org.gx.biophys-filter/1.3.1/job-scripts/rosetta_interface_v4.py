#!/usr/bin/env python
"""Provenance-closed BindCraft/PyRosetta interface scorer (`rosetta-interface-filter@4`).

Closes the scoring coordinate provenance loop:
1. Reads the actual 3D coordinates of the supplied structure and computes its SHA-256.
2. Verifies frozen receptor chain(s) match TargetSpec residue-by-residue (0 mutations).
3. When a candidate_cohort is supplied, verifies candidate member_id, derived structure
   SHA-256, and 3D binder sequence against the candidate record, and BLOCKS parent-scaffold
   impersonation of redesigned-sequence derivatives while allowing explicit `baseline_control`
   scoring under baseline provenance.
4. Runs upstream BindCraft `functions/pyrosetta_utils.score_interface` before and after
   FastRelax, re-verifies post-relax receptor immutability, and publishes `gx.candidate_cohort/4`.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

# Resolve the shared coordinate reader under the package runner's isolated Python.
for ancestor in Path(__file__).resolve().parents:
    if (ancestor / "gx_libs" / "gx_struct_math").is_dir():
        sys.path.insert(0, str(ancestor / "gx_libs"))
        break
from gx_struct_math.rosetta_input import chain_reading, structure_chains


CAPABILITY = "rosetta-interface-filter@4"
AA3_TO_1 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "MSE": "M", "PHE": "F",
    "PRO": "P", "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y",
    "VAL": "V",
}


class Refused(RuntimeError):
    """Structured provenance or input failure before scoring."""


def digest(path: Path) -> str:
    out = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            out.update(chunk)
    return out.hexdigest()


def parse_chain_sequences(path: Path) -> tuple[dict[str, list[int]], dict[str, str]]:
    """Read author chain residue numbers and 1-letter sequences directly from 3D mmCIF/PDB coordinates."""
    text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    seen: dict[str, dict[tuple[int, str], str]] = collections.defaultdict(dict)
    if path.suffix.lower() in (".cif", ".mmcif"):
        fields = [
            line.strip()[len("_atom_site."):] for line in text
            if line.strip().startswith("_atom_site.")
        ]
        index = {name: pos for pos, name in enumerate(fields)}
        group_i = index.get("group_PDB")
        chain_i = index.get("auth_asym_id", index.get("label_asym_id"))
        num_i = index.get("auth_seq_id", index.get("label_seq_id"))
        comp_i = index.get("auth_comp_id", index.get("label_comp_id"))
        ins_i = index.get("pdbx_PDB_ins_code")
        alt_i = index.get("label_alt_id")
        if chain_i is None or num_i is None or comp_i is None:
            raise Refused(f"{path.name}: _atom_site loop lacks chain, seq_id, or comp_id fields")
        max_i = max(chain_i, num_i, comp_i)
        for line in text:
            if not line.startswith(("ATOM", "HETATM")):
                continue
            row = line.split()
            if len(row) <= max_i:
                continue
            grp = row[group_i] if group_i is not None and group_i < len(row) else row[0]
            comp = row[comp_i].upper()
            if grp != "ATOM" and comp != "MSE":
                continue
            if alt_i is not None and alt_i < len(row) and row[alt_i] not in (".", "?", "A"):
                continue
            try:
                rnum = int(row[num_i])
            except ValueError:
                continue
            ins = row[ins_i] if ins_i is not None and ins_i < len(row) and row[ins_i] not in (".", "?") else ""
            ch = row[chain_i]
            seen[ch].setdefault((rnum, ins), AA3_TO_1.get(comp, "X"))
    else:
        for line in text:
            if line.startswith("ENDMDL"):
                break
            if not line.startswith(("ATOM", "HETATM")) or len(line) < 27:
                continue
            comp = line[17:20].strip().upper()
            if line[:6].strip() != "ATOM" and comp != "MSE":
                continue
            alt = line[16:17].strip()
            if alt not in ("", "A"):
                continue
            try:
                rnum = int(line[22:26])
            except ValueError:
                continue
            ch = line[21].strip() or "A"
            ins = line[26:27].strip()
            seen[ch].setdefault((rnum, ins), AA3_TO_1.get(comp, "X"))
    nums: dict[str, list[int]] = {}
    seqs: dict[str, str] = {}
    for ch, res_map in seen.items():
        ordered = sorted(res_map.items(), key=lambda kv: (kv[0][0], kv[0][1]))
        nums[ch] = [k[0] for k, _ in ordered]
        seqs[ch] = "".join(aa for _, aa in ordered)
    return nums, seqs


def roles(spec: dict[str, Any], present: dict[str, list[int]]) -> tuple[str, str]:
    target = [
        entity.get("chain") for entity in spec.get("entities") or []
        if isinstance(entity, dict) and entity.get("role") in ("target", "receptor", "scaffold")
    ]
    binder = [
        entity.get("chain") for entity in spec.get("entities") or []
        if isinstance(entity, dict) and entity.get("role") in ("binder", "design", "designed", "ligand_protein")
    ]
    cm = spec.get("chain_mapping") if isinstance(spec.get("chain_mapping"), dict) else {}
    if not binder and isinstance(cm.get("designable_chains"), list):
        binder = list(cm["designable_chains"])
    target = [name for name in target if name in present]
    binder = [name for name in binder if name in present]
    if len(target) == 1 and len(binder) == 1:
        return target[0], binder[0]
    if len(target) == 1 and not binder:
        rest = [name for name in sorted(present) if name != target[0]]
        if len(rest) == 1:
            return target[0], rest[0]
        raise Refused(
            f"TargetSpec names target chain {target[0]} and complex has {sorted(present)}; "
            "declare entities[].role='binder' or chain_mapping.designable_chains."
        )
    raise Refused(
        f"Cannot unambiguously identify target and binder chains: targets={target}, binders={binder}, "
        f"complex={sorted(present)}"
    )


def _first_diff(expected: str, observed: str) -> dict[str, Any] | None:
    if expected == observed:
        return None
    for idx, (ea, oa) in enumerate(zip(expected, observed), start=1):
        if ea != oa:
            return {
                "first_diff_position": idx,
                "expected_residue": ea,
                "observed_residue": oa,
                "expected_length": len(expected),
                "observed_length": len(observed),
            }
    pos = min(len(expected), len(observed)) + 1
    return {
        "first_diff_position": pos,
        "expected_residue": expected[pos - 1] if pos <= len(expected) else "<END>",
        "observed_residue": observed[pos - 1] if pos <= len(observed) else "<END>",
        "expected_length": len(expected),
        "observed_length": len(observed),
    }


def verify_scoring_coordinate_provenance(
    structure_path: Path,
    spec: dict[str, Any],
    *,
    candidate_cohort_path: Path | None = None,
    target_spec_sha: str | None = None,
    candidate_id: str = "",
    scoring_role: str = "derived_candidate",
) -> dict[str, Any]:
    """Verify actual read 3D coordinates against frozen receptor and candidate derived-structure provenance.

    Blocks parent-scaffold impersonation of redesigned-sequence candidates while allowing
    explicit `scoring_role='baseline_control'` scoring under baseline provenance.
    """
    actual_sha = digest(structure_path)
    present, chain_seqs = parse_chain_sequences(structure_path)
    target_chain, binder_chain = roles(spec, present)
    issues: list[dict[str, Any]] = []

    # 1. Verify frozen receptor sequence against TargetSpec (if sequence declared on target entity)
    for ent in spec.get("entities") or []:
        if isinstance(ent, dict) and ent.get("chain") == target_chain and ent.get("role") in ("target", "receptor", "scaffold"):
            declared_seq = ent.get("sequence")
            if isinstance(declared_seq, str) and declared_seq.strip():
                exp_rec = re.sub(r"\s+", "", declared_seq.strip().upper())
                obs_rec = chain_seqs.get(target_chain, "")
                diff = _first_diff(exp_rec, obs_rec)
                if diff is not None:
                    issues.append({
                        "reason": "frozen_receptor_mismatch",
                        "chain": target_chain,
                        **diff,
                    })

    # 2. Optional candidate_cohort binding & anti-impersonation check
    cohort_doc = None
    if candidate_cohort_path is not None and candidate_cohort_path.is_file():
        cohort_sha = digest(candidate_cohort_path)
        if not target_spec_sha or cohort_sha != target_spec_sha:
            raw = json.loads(candidate_cohort_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("candidates"), list):
                cohort_doc = raw

    selected_cand: dict[str, Any] | None = None
    if cohort_doc is not None:
        cands = cohort_doc.get("candidates") or []
        if candidate_id:
            selected_cand = next((c for c in cands if c.get("candidate_id") == candidate_id or c.get("member_id") == candidate_id), None)
            if selected_cand is None:
                issues.append({
                    "reason": "candidate_id_not_found_in_cohort",
                    "candidate_id": candidate_id,
                })
        else:
            # Prefer exact structure SHA match first, otherwise first candidate
            selected_cand = next(
                (c for c in cands if (c.get("structure") or {}).get("sha256") == actual_sha),
                cands[0] if cands else None,
            )

    prov: dict[str, Any] = {
        "scoring_role": scoring_role,
        "is_baseline_control": scoring_role == "baseline_control",
        "attributed_to_redesigned_candidate": False,
        "target_chain": target_chain,
        "binder_chain": binder_chain,
        "actual_read_structure_sha256": actual_sha,
        "observed_receptor_sequence_sha256": hashlib.sha256(chain_seqs[target_chain].encode("utf-8")).hexdigest(),
        "observed_binder_sequence": chain_seqs[binder_chain],
        "candidate_id": None,
        "member_id": None,
        "derived_artifact_ref": None,
        "expected_derived_sha256": None,
        "parent_structure_sha256": None,
        "verified": False,
        "issues": issues,
    }

    if selected_cand is not None:
        struct_meta = selected_cand.get("structure") if isinstance(selected_cand.get("structure"), dict) else {}
        lineage = selected_cand.get("evaluation_lineage") if isinstance(selected_cand.get("evaluation_lineage"), dict) else {}
        expected_derived_sha = (
            struct_meta.get("post_relax_structure_sha256")
            or struct_meta.get("sha256")
            or lineage.get("conformer_structure_sha256")
        )
        parent_sha = (
            struct_meta.get("parent_structure_sha256")
            or lineage.get("parent_structure_sha256")
            or lineage.get("input_structure_sha256")
        )
        expected_seq = str(selected_cand.get("sequence") or "").strip().upper()
        prov.update({
            "candidate_id": selected_cand.get("candidate_id"),
            "member_id": selected_cand.get("member_id") or selected_cand.get("candidate_id"),
            "derived_artifact_ref": struct_meta.get("artifact_ref"),
            "expected_derived_sha256": expected_derived_sha,
            "parent_structure_sha256": parent_sha,
            "expected_binder_sequence": expected_seq,
            "declared_chemistry": selected_cand.get("chemistry"),
        })

        if scoring_role == "baseline_control":
            # Explicitly scoring the parent backbone as a baseline control — never attributed as a redesigned derivative!
            prov["attributed_to_redesigned_candidate"] = False
            prov["attribution_status"] = "parent_baseline"
            prov["eval_role"] = "parent_baseline"
            prov["baseline_note"] = "Scored explicitly as baseline_control; not attributed to redesigned candidate derivatives."
        else:
            if selected_cand.get("quarantined") or (selected_cand.get("verdicts") or {}).get("overall_verdict") == "QUARANTINED":
                issues.append({
                    "reason": "candidate_quarantined_upstream",
                    "candidate_id": selected_cand.get("candidate_id"),
                })
            obs_b = chain_seqs[binder_chain]
            seq_diff = _first_diff(expected_seq, obs_b) if expected_seq else None
            has_cand_identity = bool(str(prov.get("member_id") or prov.get("candidate_id") or "").strip())
            has_derived_sha = bool(isinstance(expected_derived_sha, str) and len(expected_derived_sha.strip()) >= 16)

            # Check parent-scaffold impersonation first!
            if parent_sha and actual_sha == parent_sha and (
                (has_derived_sha and expected_derived_sha != parent_sha)
                or selected_cand.get("threaded") is True
                or seq_diff is not None
            ):
                issues.append({
                    "reason": "parent_scaffold_impersonation_blocked",
                    "chain": binder_chain,
                    "actual_read_structure_sha256": actual_sha,
                    "parent_structure_sha256": parent_sha,
                    "expected_derived_sha256": expected_derived_sha,
                    **(seq_diff or {}),
                })
            elif seq_diff is not None:
                issues.append({
                    "reason": "binder_sequence_mismatch_in_scored_coordinates",
                    "chain": binder_chain,
                    **seq_diff,
                })
            elif has_derived_sha and actual_sha != expected_derived_sha:
                issues.append({
                    "reason": "derived_structure_sha_mismatch",
                    "expected_derived_sha256": expected_derived_sha,
                    "actual_read_structure_sha256": actual_sha,
                })
            elif not has_cand_identity or not has_derived_sha:
                # Phase 1C-1: Missing expected derived conformer SHA or candidate identity MUST NEVER
                # be attributed to a redesigned candidate or promoted — even if sequences match!
                prov["attributed_to_redesigned_candidate"] = False
                if parent_sha and actual_sha == parent_sha:
                    prov["attribution_status"] = "parent_baseline"
                    prov["eval_role"] = "parent_baseline"
                    prov["attribution_gap"] = (
                        "Scored structure matches original parent_structure_sha256 without derived conformer SHA; "
                        "classified strictly as parent_baseline."
                    )
                else:
                    prov["attribution_status"] = "UNASSESSED"
                    prov["eval_role"] = "unattributed_structure"
                    prov["attribution_gap"] = (
                        "missing_expected_derived_sha_or_candidate_identity: derived_candidate scoring requires "
                        "both explicit candidate member_id and expected derived structure_sha256 matching coordinates."
                    )
            if not issues and has_cand_identity and has_derived_sha and actual_sha == expected_derived_sha:
                prov["attributed_to_redesigned_candidate"] = True
                prov["attribution_status"] = "attributed_derived_candidate"
                prov["eval_role"] = "candidate_eval"

    if selected_cand is None and not issues:
        prov["attributed_to_redesigned_candidate"] = False
        if scoring_role == "baseline_control":
            prov["attribution_status"] = "parent_baseline"
            prov["eval_role"] = "parent_baseline"
        else:
            prov["attribution_status"] = "UNASSESSED"
            prov["eval_role"] = "unattributed_structure"
            prov["attribution_gap"] = (
                "missing_candidate_cohort_or_candidate_identity: derived_candidate scoring requires a real "
                "candidate_cohort carrying member_id and expected derived structure_sha256."
            )

    prov["verified"] = len(issues) == 0
    return prov


def relabelled(pose, target: str, binder: str, out: Path) -> Path:
    info = pose.pdb_info()
    mapping = {target: "A", binder: "B"}
    for residue in range(1, pose.total_residue() + 1):
        current = info.chain(residue)
        if current in mapping:
            info.chain(residue, mapping[current])
    pose.pdb_info(info)
    written = out / "complex-AB.pdb"
    pose.dump_pdb(str(written))
    return written


def thresholds(path: Path) -> dict[str, dict[str, Any]]:
    document = json.loads(path.read_text(encoding="utf-8"))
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
        entry = document.get(key)
        if not isinstance(entry, dict) or entry.get("threshold") is None:
            continue
        out[metric] = {
            "threshold": entry["threshold"],
            "higher_is_better": bool(entry["higher"]),
            "upstream_key": key,
        }
    if not out:
        raise Refused(f"{path}: no structure-derived threshold carried a value")
    return out


def verdict(scores: dict[str, Any], rules: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    checks = []
    for metric, rule in sorted(rules.items()):
        value = scores.get(metric)
        if not isinstance(value, (int, float)):
            checks.append({
                "metric": metric, "value": None, "threshold": rule["threshold"],
                "higher_is_better": rule["higher_is_better"], "passed": False,
                "why": "not reported by the scorer",
            })
            continue
        passed = (value >= rule["threshold"] if rule["higher_is_better"] else value <= rule["threshold"])
        checks.append({
            "metric": metric, "value": value, "threshold": rule["threshold"],
            "higher_is_better": rule["higher_is_better"], "passed": bool(passed),
            "upstream_key": rule["upstream_key"],
        })
    return checks, all(check["passed"] for check in checks)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--candidate-cohort", required=True, type=Path)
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

    # 1. Pre-compute coordinate provenance closure (blocks impersonation / mutation before launching PyRosetta!)
    prov = verify_scoring_coordinate_provenance(
        args.structure,
        spec,
        candidate_cohort_path=args.candidate_cohort,
        target_spec_sha=target_spec_sha,
        candidate_id=args.candidate_id,
        scoring_role=args.scoring_role,
    )
    if not prov["verified"]:
        raise Refused(
            "Scoring coordinate provenance verification failed: "
            + json.dumps(prov["issues"], ensure_ascii=False)
        )

    dalphaball = args.bindcraft / "functions/DAlphaBall.gcc"
    filters_path = args.bindcraft / "settings_filters" / f"{args.filter_set}_filters.json"
    for needed in (dalphaball, filters_path, args.bindcraft / "functions/pyrosetta_utils.py"):
        if not needed.exists():
            raise Refused(f"required upstream file is missing: {needed}")

    library = args.library_path.resolve()
    if not (library / "libgfortran.so.5").exists():
        raise Refused(f"{library} does not hold libgfortran.so.5 for DAlphaBall.gcc")
    os.environ["LD_LIBRARY_PATH"] = os.pathsep.join(
        [str(library)] + ([os.environ["LD_LIBRARY_PATH"]] if os.environ.get("LD_LIBRARY_PATH") else [])
    )
    probe = subprocess.run([str(dalphaball)], capture_output=True, text=True, timeout=120)
    if "shared libraries" in (probe.stderr or ""):
        raise Refused(f"DAlphaBall.gcc failed to load shared libraries: {probe.stderr.strip()}")

    import pyrosetta as pr
    pr.init(
        f"-ignore_unrecognized_res -ignore_zero_occupancy false -mute all "
        f"-holes:dalphaball {dalphaball} -corrections::beta_nov16 true "
        f"-relax:default_repeats {args.relax_repeats}"
    )
    sys.path.insert(0, str(args.bindcraft))
    from functions.pyrosetta_utils import score_interface

    target_chain, binder_chain = prov["target_chain"], prov["binder_chain"]
    present, before_seqs = parse_chain_sequences(args.structure)
    input_pose = pr.pose_from_file(str(args.structure))
    reading = chain_reading(structure_chains(args.structure), input_pose, binder_chain)
    if reading["identity_lost"] or not reading["paired_ca_count"]:
        cid = prov["candidate_id"] or "unassessed"
        chemistry = prov.get("declared_chemistry") or (spec.get("design_constraints") or {}).get("chemistry") or "linear"
        cohort = {"schema": "gx.candidate_cohort/4", "cohort_id": "rosetta-unassessed-" + digest(args.structure)[:16],
                  "target_id": spec.get("target_id"), "produced_by": {"capability": CAPABILITY, "env_id": "gx-rosetta-mcp"},
                  "candidates": [{"candidate_id": cid, "member_id": prov["member_id"] or cid,
                                  "sequence": reading["source_sequence"], "chemistry": chemistry,
                                  "structure": {"sha256": digest(args.structure), "coordinate_reading": reading},
                                  "verdicts": {"overall_verdict": "INSUFFICIENT_EVIDENCE", "passed_all": False,
                                               "insufficient_evidence_reasons": ["binder_input_coordinates_unavailable"]}}],
                  "denominators": {"evaluated": 0, "filters_applied": 0, "filters_passed": 0,
                                   "passed": 0, "receptor_mutations": 0}}
        (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n")
        return 0
    working = relabelled(input_pose, target_chain, binder_chain, out)

    raw_scores, _raw_aa, _raw_ids = score_interface(str(working), binder_chain="B")

    from pyrosetta.rosetta.protocols.relax import FastRelax
    pose = pr.pose_from_pdb(str(working))
    scorefxn = pr.get_fa_scorefxn()
    before_energy = float(scorefxn(pose))
    relax = FastRelax()
    relax.set_scorefxn(scorefxn)
    relax.apply(pose)
    after_energy = float(scorefxn(pose))
    relaxed_path = out / "complex-AB-relaxed.pdb"
    pose.dump_pdb(str(relaxed_path))

    # Re-verify receptor & binder sequences on relaxed PDB coordinates (0 mutations!)
    _rel_nums, rel_seqs = parse_chain_sequences(relaxed_path)
    if rel_seqs.get("A") != before_seqs[target_chain]:
        raise Refused("Receptor chain A mutated during Rosetta interface FastRelax!")
    if rel_seqs.get("B") != before_seqs[binder_chain]:
        raise Refused("Binder chain B sequence mutated during Rosetta interface FastRelax!")

    scores, _interface_aa, _interface_ids = score_interface(str(relaxed_path), binder_chain="B")
    rules = thresholds(filters_path)
    checks, passed = verdict(scores, rules)
    finished = dt.datetime.now(dt.timezone.utc)

    relaxed_sha = digest(relaxed_path)
    prov["post_relax_scored_structure_sha256"] = relaxed_sha
    cid = prov["candidate_id"] or ("baseline-000" if args.scoring_role == "baseline_control" else "complex-000")
    mid = prov["member_id"] or cid
    eval_id = "eval-" + hashlib.sha256(
        f"{CAPABILITY}|{cid}|{args.scoring_role}|{prov['actual_read_structure_sha256']}|{relaxed_sha}".encode("utf-8")
    ).hexdigest()[:24]

    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": f"rosetta-filter3-{started:%Y%m%dT%H%M%SZ}",
        "target_id": spec.get("target_id"),
        "produced_by": {
            "capability": CAPABILITY,
            "env_id": "gx-rosetta-mcp",
            "model_identity": {
                "scorer": "BindCraft functions/pyrosetta_utils.score_interface",
                "scorer_sha256": digest(args.bindcraft / "functions/pyrosetta_utils.py"),
                "filter_set": filters_path.name,
                "filter_set_sha256": digest(filters_path),
                "rosetta_flags": (
                    "-ignore_unrecognized_res -ignore_zero_occupancy false -mute all "
                    f"-holes:dalphaball <mount> -corrections::beta_nov16 true "
                    f"-relax:default_repeats {args.relax_repeats}"
                ),
            },
            "randomness": {"seed": None, "pinned": False},
        },
        "coordinate_provenance": prov,
        "scoring_protocol": {
            "chain_mapping": {"target": target_chain, "binder": binder_chain, "scored_as": "A_B"},
            "relax": {"repeats": args.relax_repeats, "energy_before": before_energy, "energy_after": after_energy},
            "raw_scores": raw_scores,
            "relaxed_scores": scores,
        },
        "candidates": [{
            "candidate_id": cid,
            "member_id": mid,
            "evaluation_id": eval_id,
            "scoring_role": args.scoring_role,
            "sequence": before_seqs[binder_chain],
            "length": len(before_seqs[binder_chain]),
            "chemistry": {"kind": "complex", "length": sum(len(v) for v in present.values())},
            "structure": {
                "path": relaxed_path.name,
                "sha256": relaxed_sha,
                "actual_read_structure_sha256": prov["actual_read_structure_sha256"],
                "expected_derived_sha256": prov["expected_derived_sha256"],
                "parent_structure_sha256": prov["parent_structure_sha256"],
                "derived_artifact_ref": prov["derived_artifact_ref"],
            },
            "coordinate_provenance": prov,
            "evaluation_lineage": {
                "evaluation_id": eval_id,
                "stage": "interface_scoring",
                "scoring_role": args.scoring_role,
                "member_id": mid,
                "parent_structure_sha256": prov["parent_structure_sha256"],
                "actual_read_structure_sha256": prov["actual_read_structure_sha256"],
                "post_relax_structure_sha256": relaxed_sha,
                "target_spec_sha256": target_spec_sha,
            },
            "eval_role": prov.get("eval_role") or ("parent_baseline" if args.scoring_role == "baseline_control" else "unattributed_structure"),
            "verdicts": {
                "overall_verdict": (
                    "BASELINE_CONTROL"
                    if (args.scoring_role == "baseline_control" or prov.get("attribution_status") == "parent_baseline")
                    else (
                        "UNASSESSED"
                        if not prov.get("attributed_to_redesigned_candidate")
                        else ("PROMOTABLE" if passed else "REJECTED")
                    )
                ),
                "passed_all": bool(passed and prov.get("attributed_to_redesigned_candidate")),
                "attributed_to_redesigned_candidate": bool(prov.get("attributed_to_redesigned_candidate")),
                "attribution_status": prov.get("attribution_status", "UNASSESSED"),
            },
            "filters": checks,
            "scores": [
                {"metric": k, "value": v, "unit": "1", "capability": CAPABILITY}
                for k, v in sorted(scores.items()) if isinstance(v, (int, float))
            ],
            "provenance_routes": [{"stage": "interface_scoring", "capability": CAPABILITY}],
        }],
        "denominators": {
            "evaluated": 1,
            "passed": 1 if passed else 0,
            "filters_applied": len(checks),
            "filters_passed": sum(1 for c in checks if c["passed"]),
            "receptor_mutations": 0,
        },
        "timing": {"started_utc": started.isoformat(), "finished_utc": finished.isoformat()},
        "limitations": (
            "Structure-derived BindCraft/PyRosetta interface metrics with explicit coordinate provenance closure. "
            "Scores are bound to actual read structure SHA-256 and verified receptor/binder 3D coordinates; "
            "parent-scaffold impersonation of redesigned candidates is blocked."
        ),
    }
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "candidate_id": cid,
        "scoring_role": args.scoring_role,
        "actual_read_structure_sha256": prov["actual_read_structure_sha256"],
        "filters_passed": cohort["denominators"]["filters_passed"],
        "filters_applied": cohort["denominators"]["filters_applied"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
