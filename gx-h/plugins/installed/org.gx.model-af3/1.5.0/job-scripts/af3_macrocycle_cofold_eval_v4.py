#!/usr/bin/env python3
"""Unified AlphaFold 3 Orthogonal Macrocycle Co-Folding & Evaluation (`af3-macrocycle-cofold-eval@4`).

Thin plugin shell over PEP 660 `gx_bio_entity` (zero `gx_struct_math` imports):
  1. Binds structure + TargetSpec + optional AF3 search `data.json` via `gx_bio_entity`.
  2. Serializes AF3 dialect v1 request via `gbe.serialize_handoff(backend="af3", ...)`
     using structured `gemmi.cif` dehydrated `userCCD` + `bondedAtomPairs` for cyclic and/or
     D-AA / non-canonical macrocycles (keeping peptide MSA empty while reusing matched target MSA).
  3. Invokes SHA-256-verified `archival-af3/source/run_alphafold.py` offline (`--run_data_pipeline=false
     --run_inference=true`) and requires `TERMS_OF_USE.md` beside prediction.
  4. Evaluates refolded complex against input reference via `gbe.assess_complex` (covalent closure,
     L/D chirality preservation, D->L proxy check, receptor conservation, interface, Kabsch RMSD)
     plus AF3 `_summary_confidences.json` / `_confidences.json` (pLDDT, ipTM, pTM, cross-chain iPAE).
  5. Emits strict Draft 2020-12 `candidate-cohort.json` (`gbe.build_cohort_v4`),
     `refolded-complex.cif`, `interface-metrics.json`, `TERMS_OF_USE.md`, and `upstream-run.log`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

import gx_bio_entity as gbe

CAPABILITY = "af3-macrocycle-cofold-eval@4"
ENV_ID = "control-plane-python"
RUNNER_SHA256 = "e429c22a1d1f36306c644238c5dd0058b4d9b4d847da158a0a3d583917baa26a"
WEIGHTS_NAME = "af3.bin.zst"
WEIGHTS_SHA256 = "79c91d5401fb89ecbd1692c40eb2351db2772654c597f557d674cbc0fff05616"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract_af3_confidence(
    summary_conf: dict[str, Any],
    full_conf: dict[str, Any],
    binder_chain: str,
    receptor_chains: list[str],
) -> dict[str, float | None]:
    iptm = summary_conf.get("iptm")
    ptm = summary_conf.get("ptm")
    ranking_score = summary_conf.get("ranking_score")
    binder_plddt: float | None = None
    complex_plddt: float | None = None
    mean_ipae: float | None = None

    atom_plddts = full_conf.get("atom_plddts")
    atom_chain_ids = full_conf.get("atom_chain_ids")
    if isinstance(atom_plddts, list) and atom_plddts:
        arr = np.asarray(atom_plddts, dtype=np.float64)
        complex_plddt = round(float(np.mean(arr)), 3)
        if isinstance(atom_chain_ids, list) and len(atom_chain_ids) == len(atom_plddts):
            bvals = [float(p) for p, c in zip(atom_plddts, atom_chain_ids) if str(c).strip() == binder_chain]
            if bvals:
                binder_plddt = round(float(np.mean(bvals)), 3)

    pae = full_conf.get("pae")
    tok_chains = full_conf.get("token_chain_ids")
    if receptor_chains and isinstance(pae, list) and isinstance(tok_chains, list) and len(pae) == len(tok_chains):
        rec_set = set(receptor_chains)
        b_idx = [i for i, c in enumerate(tok_chains) if str(c).strip() == binder_chain]
        r_idx = [i for i, c in enumerate(tok_chains) if str(c).strip() in rec_set]
        if b_idx and r_idx:
            mat = np.asarray(pae, dtype=np.float64)
            sub1 = mat[np.ix_(b_idx, r_idx)]
            sub2 = mat[np.ix_(r_idx, b_idx)]
            mean_ipae = round(float(0.5 * (np.mean(sub1) + np.mean(sub2))), 3)

    return {
        "binder_mean_plddt": binder_plddt,
        "complex_plddt": complex_plddt,
        "iptm": round(float(iptm), 4) if isinstance(iptm, (int, float)) else None,
        "ptm": round(float(ptm), 4) if isinstance(ptm, (int, float)) else None,
        "ranking_score": round(float(ranking_score), 4) if isinstance(ranking_score, (int, float)) else None,
        "mean_ipae_angstrom": mean_ipae,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--evaluation-criteria", default="")
    ap.add_argument("--target-msa-data", default="")
    ap.add_argument("--af3-source", required=True, type=Path)
    ap.add_argument("--af3-python", required=True, type=Path)
    ap.add_argument("--weights", required=True, type=Path)
    ap.add_argument("--ccd-mirror", required=True, type=Path)
    ap.add_argument("--mode", default="auto", choices=("auto", "monomer", "complex"))
    ap.add_argument("--cyclic", default="inherit", choices=("inherit", "true", "false"))
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--diffusion-samples", type=int, default=1)
    ap.add_argument("--recycles", type=int, default=5)
    ap.add_argument("--buckets", default="256,512,768,1024")
    ap.add_argument("--hotspot-contact-cutoff", type=float, default=4.0)
    ap.add_argument("--forbidden-clearance-angstrom", type=float, default=-1.0)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)

    runner = args.af3_source / "run_alphafold.py"
    for path, expect, what in ((runner, RUNNER_SHA256, "run_alphafold.py"), (args.weights, WEIGHTS_SHA256, WEIGHTS_NAME)):
        if not path.is_file() or _sha256_file(path) != expect:
            raise SystemExit(f"{what} missing or digest mismatch at {path}")
    if not args.af3_python.is_file():
        raise SystemExit(f"AF3 interpreter absent at {args.af3_python}")

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise SystemExit(f"Unsupported target_spec schema {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise SystemExit("Target screening decision is not 'permitted'")

    ec_doc: dict[str, Any] = {}
    ec_path = Path(args.evaluation_criteria) if str(args.evaluation_criteria).strip() else None
    if ec_path and ec_path.is_file():
        loaded_ec = json.loads(ec_path.read_text(encoding="utf-8"))
        if isinstance(loaded_ec, dict) and str(loaded_ec.get("schema") or "").startswith("gx.evaluation_criteria/"):
            ec_doc = loaded_ec

    topo_cfg = gbe.extract_chemistry_and_thresholds(spec, ec_doc)
    base_chem = topo_cfg["chemistry"]
    if base_chem == "linear":
        dc_chem = str((spec.get("design_constraints") or {}).get("chemistry") or "").strip().lower()
        base_chem = dc_chem or "head_to_tail_amide"
    cyclic_enforced = (base_chem != "linear") if args.cyclic == "inherit" else (args.cyclic == "true")
    eff_chem = base_chem if cyclic_enforced else "linear"

    bundle = gbe.parse_structure(args.structure)
    polys = [i.auth_asym_id for i in bundle.polymers()]
    if not polys:
        raise SystemExit(f"No polymer chains found in {args.structure}")

    spec_rec = [
        str(e.get("chain") or e.get("auth_asym_id") or "").strip()
        for e in (spec.get("entities") or ())
        if isinstance(e, dict) and str(e.get("role") or "").lower() in ("target", "receptor", "scaffold")
        and str(e.get("chain") or e.get("auth_asym_id") or "").strip() in polys
    ]
    if args.mode == "monomer" or (args.mode == "auto" and len(polys) == 1):
        effective_mode = "monomer"
        binder_chain = args.binder_chain.strip() if args.binder_chain.strip() in polys else polys[0]
        receptor_chains: list[str] = []
    else:
        effective_mode = "complex"
        receptor_chains = spec_rec or [max(polys, key=lambda c: next(i.length for i in bundle.polymers() if i.auth_asym_id == c))]
        non_rec = [c for c in polys if c not in receptor_chains]
        if args.binder_chain.strip() in polys:
            binder_chain = args.binder_chain.strip()
        elif non_rec:
            binder_chain = min(non_rec, key=lambda c: next(i.length for i in bundle.polymers() if i.auth_asym_id == c))
        else:
            raise SystemExit(f"Complex mode requires receptor + binder chains; found {polys}")

    sel = gbe.select_bound_entities(
        bundle,
        binder_chains=[binder_chain],
        target_chains=receptor_chains,
    )
    if sel.unresolved_reasons:
        raise SystemExit(f"Unresolved bound entities: {sel.unresolved_reasons}")

    msa_index = None
    msa_path = Path(args.target_msa_data) if str(args.target_msa_data).strip() else None
    if effective_mode == "complex" and msa_path and msa_path.is_file() and msa_path.resolve() != args.target_spec.resolve():
        try:
            msa_index = gbe.index_af3_search(msa_path)
        except Exception:
            msa_index = None

    entry_name = f"af3_mc_{'cyc' if cyclic_enforced else 'open'}"
    covalent_links = (
        {sel.binders()[0].output_chain_id: gbe.CovalentLinkSpec(chemistry=eff_chem)}
        if cyclic_enforced
        else None
    )
    req_doc, skip_reason, msa_accounting = gbe.serialize_af3_request(
        sel,
        name=entry_name,
        seed=int(args.seed),
        msa_index=msa_index,
        covalent_links=covalent_links,
        ccd_mirror=args.ccd_mirror,
    )
    if req_doc is None:
        raise SystemExit(f"Failed to serialize AF3 request: {skip_reason}")

    af3_binder_id = sel.binders()[0].output_chain_id
    af3_rec_ids = [e.output_chain_id for e in sel.receptors()]

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        req_path = work / f"{entry_name}.json"
        req_path.write_text(json.dumps(req_doc, indent=2) + "\n", encoding="utf-8")
        params = work / "params"
        params.mkdir()
        (params / WEIGHTS_NAME).symlink_to(args.weights.resolve())
        result = work / "folds"

        cmd = [
            str(args.af3_python), "-I", "-B", str(runner),
            f"--json_path={req_path}",
            f"--model_dir={params}",
            f"--output_dir={result}",
            "--run_data_pipeline=false",
            "--run_inference=true",
            f"--num_diffusion_samples={args.diffusion_samples}",
            f"--num_recycles={args.recycles}",
            f"--buckets={args.buckets}",
        ]
        env = dict(os.environ, XLA_PYTHON_CLIENT_PREALLOCATE="false", NUMPY_MADVISE_HUGEPAGE="0")
        log_path = out / "upstream-run.log"
        with log_path.open("w", encoding="utf-8") as sink:
            run = subprocess.run(cmd, stdout=sink, stderr=subprocess.STDOUT, env=env, check=False)
        if run.returncode != 0:
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-1500:]
            raise SystemExit(f"AF3 exited {run.returncode}: {tail}")

        top_cifs = sorted(result.rglob(f"{entry_name}_model.cif")) or sorted(result.rglob("*_model.cif"))
        if not top_cifs:
            raise SystemExit("AF3 produced no *_model.cif")
        top_cif = top_cifs[0]

        terms_candidates = list(result.rglob("TERMS_OF_USE.md"))
        if not terms_candidates:
            raise SystemExit("AF3 wrote no TERMS_OF_USE.md beside prediction")
        shutil.copyfile(terms_candidates[0], out / "TERMS_OF_USE.md")

        summary_path = top_cif.with_name(top_cif.name.replace("_model.cif", "_summary_confidences.json"))
        full_conf_path = top_cif.with_name(top_cif.name.replace("_model.cif", "_confidences.json"))
        summary_conf = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {}
        full_conf = json.loads(full_conf_path.read_text(encoding="utf-8")) if full_conf_path.is_file() else {}

        dest_cif = out / "refolded-complex.cif"
        shutil.copyfile(top_cif, dest_cif)
        dest_sha = _sha256_file(dest_cif)

    # Assess refolded complex against original input structure via gx_bio_entity
    assessed = gbe.assess_complex(
        dest_cif,
        target_spec=spec if effective_mode == "complex" else None,
        evaluation_criteria=ec_doc or None,
        reference_structure_path=args.structure,
        binder_chains=[af3_binder_id],
        receptor_chains=af3_rec_ids,
        reference_binder_chains=[binder_chain],
        reference_receptor_chains=receptor_chains,
        chemistry=eff_chem,
    )
    conf_metrics = _extract_af3_confidence(summary_conf, full_conf, af3_binder_id, af3_rec_ids)

    closure = dict(assessed["closure"])
    closure["declared_connections"] = int(closure.get("matching_struct_conn_count") or 0)
    closure["oxt_absent_at_c_terminus"] = (
        not bool(closure["residual_oxt_present"])
        if closure.get("residual_oxt_present") is not None
        else None
    )
    chirality = assessed["chirality"]
    rec_cons = assessed["receptor_conservation"]
    iface = assessed["interface"]
    rmsd = assessed["rmsd"] or {}
    ref_binder_inst = next(i for i in assessed["bundle"].polymers() if i.auth_asym_id == af3_binder_id)

    binder_rmsd = rmsd.get("ligand_ca_rmsd_self_aligned_A")
    pose_rmsd = rmsd.get("ligand_ca_rmsd_receptor_aligned_A")
    closed_flag = 1 if closure.get("verdict") == "PASS" else 0
    rejection_reasons: list[str] = []
    if cyclic_enforced and closure.get("verdict") == "FAIL":
        rejection_reasons.append(f"post_refold_closure_fail:{closure.get('reason')}")
    if chirality.get("verdict") == "FAIL":
        rejection_reasons.append(
            f"post_refold_chirality_fail:inversions={chirality.get('inverted_centers')},proxy={chirality.get('proxy_residue_substitution_count')}"
        )
    rec_muts = int(rec_cons.get("total_receptor_mutations") or 0)
    if rec_muts > 0:
        rejection_reasons.append(f"receptor_mutations:{rec_muts}")

    overall_verdict = "REJECTED" if rejection_reasons else (
        "INSUFFICIENT_EVIDENCE" if (cyclic_enforced and closure.get("verdict") == "UNASSESSED") else "PROMOTABLE"
    )
    passed_all = overall_verdict == "PROMOTABLE"

    scores = [
        {"metric": "post_refold_closed", "value": closed_flag, "capability": CAPABILITY, "unit": "1"},
        {"metric": "binder_backbone_rmsd_angstrom", "value": binder_rmsd, "capability": CAPABILITY, "unit": "angstrom"},
        {"metric": "binder_mean_plddt", "value": conf_metrics["binder_mean_plddt"], "capability": CAPABILITY, "unit": "1"},
        {"metric": "iptm", "value": conf_metrics["iptm"], "capability": CAPABILITY, "unit": "1"},
        {"metric": "mean_ipae_angstrom", "value": conf_metrics["mean_ipae_angstrom"], "capability": CAPABILITY, "unit": "angstrom"},
        {"metric": "complex_binder_pose_rmsd_angstrom", "value": pose_rmsd, "capability": CAPABILITY, "unit": "angstrom"},
        {"metric": "complex_plddt", "value": conf_metrics["complex_plddt"], "capability": CAPABILITY, "unit": "1"},
        {"metric": "ptm", "value": conf_metrics["ptm"], "capability": CAPABILITY, "unit": "1"},
    ]
    raw_measurements = {
        "closure_bond_length_angstrom": closure.get("bond_length_angstrom"),
        "post_refold_closed": closed_flag,
        "binder_backbone_rmsd_angstrom": binder_rmsd,
        "complex_binder_pose_rmsd_angstrom": pose_rmsd,
        "binder_mean_plddt": conf_metrics["binder_mean_plddt"],
        "complex_plddt": conf_metrics["complex_plddt"],
        "iptm": conf_metrics["iptm"],
        "ptm": conf_metrics["ptm"],
        "mean_ipae_angstrom": conf_metrics["mean_ipae_angstrom"],
        "d_aa_count": chirality.get("d_aa_count"),
        "inverted_chiral_centers": chirality.get("inverted_centers"),
        "proxy_residue_substitution_count": chirality.get("proxy_residue_substitution_count"),
        "cross_interface_contacts": iface.get("heavy_atom_pairs_lt_5A") if iface else None,
        "cross_interface_severe_clashes": iface.get("cross_interface_severe_clashes") if iface else None,
    }
    verdicts_doc = {
        "geometry_verdict": closure.get("verdict") if closure.get("verdict") in ("PASS", "FAIL", "UNASSESSED") else "NOT_APPLICABLE",
        "chirality_verdict": chirality.get("verdict") if chirality.get("verdict") in ("PASS", "FAIL", "UNASSESSED") else "UNASSESSED",
        "receptor_conservation_verdict": "PASS" if rec_muts == 0 else "FAIL",
        "overall_verdict": overall_verdict,
        "passed_all": passed_all,
        "rejection_reasons": rejection_reasons,
    }
    member_id = f"af3-mc-{dest_sha[:8]}"
    cand_state = {
        "member_id": member_id,
        "evaluation_id": f"{member_id}:af3_s{args.seed}",
        "chemistry": eff_chem,
        "files": [{"artifact_ref": dest_cif.name, "format": "mmcif", "sha256": dest_sha}],
        "chain_mapping": {
            "binder_chain": af3_binder_id,
            "receptor_chains": af3_rec_ids,
        },
        "chemical_identity": {
            "confirmed": chirality.get("verdict") != "FAIL" and rec_muts == 0,
            "comp_ids": list(ref_binder_inst.comp_ids),
            "d_aa_count": chirality.get("d_aa_count", 0),
        },
        "closure": closure,
        "chirality_verification": chirality,
        "verdicts": verdicts_doc,
        "scores": scores,
        "raw_measurements": raw_measurements,
        "status_verdict": {"status": "PASS" if passed_all else ("FAIL" if rejection_reasons else "UNASSESSED")},
    }
    cohort = gbe.build_cohort_v4(
        job_id=f"af3-mc-{dest_sha[:12]}",
        capability=CAPABILITY,
        stage="refolding",
        architecture_family="alphafold3",
        stage_role="evaluation",
        target_id=str(spec.get("target_id") or "unspecified"),
        env_id=ENV_ID,
        chemistry=eff_chem,
        randomness={"mode": "seeded", "seed": int(args.seed)},
        candidates=[{
            "candidate_id": member_id,
            "sequence": ref_binder_inst.sequence,
            "chemistry": eff_chem,
            "canonical_entity_key": assessed["canonical_key"],
            "states": [cand_state],
        }],
    )
    (out / "candidate-cohort.json").write_text(
        json.dumps(cohort, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    metrics_doc = {
        "schema": "gx.af3_macrocycle_metrics/3",
        "capability": CAPABILITY,
        "mode": effective_mode,
        "cyclic_enforced": cyclic_enforced,
        "chemistry": eff_chem,
        "target_id": spec.get("target_id"),
        "input_structure_sha256": _sha256_file(args.structure),
        "refolded_structure_sha256": dest_sha,
        "member_entity_sha256": assessed["member_entity_sha256"],
        "member_entity_digest_version": assessed["member_entity_digest_version"],
        "denominators": {
            "evaluated": 1,
            "promotable": 1 if passed_all else 0,
            "rejected": 1 if rejection_reasons else 0,
        },
        "msa_accounting": msa_accounting,
        "af3_confidence": conf_metrics,
        "closure": closure,
        "chirality": chirality,
        "rmsd": rmsd,
        "interface": iface,
        "receptor_conservation": rec_cons,
        "verdicts": verdicts_doc,
        "terms_of_use": "TERMS_OF_USE.md",
    }
    (out / "interface-metrics.json").write_text(
        json.dumps(metrics_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
