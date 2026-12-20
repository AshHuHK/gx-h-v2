#!/usr/bin/env python3
"""Unified Protenix 20250630 Orthogonal Macrocycle Co-Folding & Evaluation (`protenix-20250630-macrocycle-cofold-eval@7`).

Thin plugin shell over PEP 660 `gx_bio_entity` (zero `gx_struct_math` imports):
  1. Binds input structure + TargetSpec + optional evaluation_criteria / target_msa / parent_cohort
     via `gx_bio_entity`.
  2. Serializes native Protenix JSON request via `gbe.serialize_protenix_request` with explicit
     `covalent_bonds` (head-to-tail amide / disulfide / sidechain lactam) and `modifications`
     (`ptmPosition`/`ptmType: "CCD_<comp>"`) for D-AA / non-canonical macrocycles.
  3. Invokes `protenix pred` strictly offline against SHA-256-verified `protenix_base_20250630_v1.0.0.pt`
     and staged `protenix-common` caches.
  4. Evaluates refolded complex against input reference via `gbe.assess_complex` (closure, chirality,
     D->L proxy check, receptor conservation, interface, Kabsch RMSD) plus Protenix summary confidence.
  5. Emits strict Draft 2020-12 `candidate-cohort.json` (`gbe.build_cohort_v4`),
     `refolded-complex.cif`, `interface-metrics.json`, and `upstream-run.log`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import gx_bio_entity as gbe

CAPABILITY = "protenix-20250630-macrocycle-cofold-eval@7"
ENV_ID = "gx-protenix"
MODEL_NAME = "protenix_base_20250630_v1.0.0"
WEIGHTS_SHA256 = "e850a6b16b3d254ba9a7f67cefd9b59e111fb2036ae036d2703d050aff6ab611"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _stage_target_msa_a3m(
    msa_path: Path | None,
    target_spec_path: Path,
    target_seq: str,
    work: Path,
) -> tuple[Path | None, dict[str, Any]]:
    info: dict[str, Any] = {"used": False, "source": None, "depth": 0, "peptide_msa": "empty"}
    if not msa_path or not msa_path.is_file() or msa_path.resolve() == target_spec_path.resolve():
        return None, info
    raw = msa_path.read_text(encoding="utf-8", errors="replace")
    if msa_path.suffix.lower() == ".json" or raw.lstrip().startswith("{"):
        try:
            idx = gbe.index_af3_search(msa_path)
            feat, acc = gbe.lookup_msa_template(idx, chain_id="", source_chain_id="", sequence=target_seq)
            if feat and feat.get("unpairedMsa"):
                a3m_out = work / "target_unpaired.a3m"
                a3m_out.write_text(feat["unpairedMsa"], encoding="utf-8")
                info.update(used=True, source=msa_path.name, depth=int(acc.get("unpaired_depth") or 0), match_mode=acc.get("match_mode"))
                return a3m_out, info
        except Exception:
            return None, info
        return None, info
    # Plain A3M file
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if lines and lines[0].startswith(">"):
        seqs = [ln for ln in lines if not ln.startswith(">")]
        if seqs and seqs[0].replace("-", "").upper() == target_seq.upper():
            a3m_out = work / "target_unpaired.a3m"
            a3m_out.write_text(raw, encoding="utf-8")
            info.update(used=True, source=msa_path.name, depth=len(seqs), match_mode="raw_a3m_exact")
            return a3m_out, info
    return None, info


def _attribute_output_chains(
    ref_bundle: gbe.EntityBundle,
    sel: gbe.BoundSelection,
) -> tuple[str, list[str]]:
    """Map Protenix output polymer chains back to `(binder_chain_id, receptor_chain_ids)`."""
    out_polys = ref_bundle.polymers()
    req_polys = [e for e in sel.entities if e.entity_kind == "polymer"]
    if len(out_polys) != len(req_polys):
        raise SystemExit(
            f"Protenix output polymer chain count {len(out_polys)} != requested {len(req_polys)}"
        )
    # Protenix emits chains in exact request sequence order (A, B, C, ...); verify length match
    binder_out = ""
    rec_outs: list[str] = []
    for req_ent, out_inst in zip(req_polys, out_polys):
        if out_inst.length != len(req_ent.sequence):
            raise SystemExit(
                f"Protenix output chain {out_inst.auth_asym_id} length {out_inst.length} != requested {len(req_ent.sequence)}"
            )
        if req_ent.role == "binder":
            binder_out = out_inst.auth_asym_id
        else:
            rec_outs.append(out_inst.auth_asym_id)
    if not binder_out:
        raise SystemExit("Unable to attribute binder chain in Protenix output")
    return binder_out, rec_outs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--evaluation-criteria", default="")
    ap.add_argument("--target-msa", default="")
    ap.add_argument("--parent-cohort", default="")
    ap.add_argument("--weights", required=True, type=Path)
    ap.add_argument("--common", required=True, type=Path)
    ap.add_argument("--mode", default="auto", choices=("auto", "monomer", "complex"))
    ap.add_argument("--cyclic", default="inherit", choices=("inherit", "true", "false"))
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--parent-member-id", default="")
    ap.add_argument("--seeds", default="101")
    ap.add_argument("--cycle", type=int, default=4)
    ap.add_argument("--step", type=int, default=50)
    ap.add_argument("--samples", type=int, default=1)
    ap.add_argument("--hotspot-contact-cutoff", type=float, default=4.0)
    ap.add_argument("--forbidden-clearance-angstrom", type=float, default=-1.0)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)

    if not args.weights.is_file() or _sha256_file(args.weights) != WEIGHTS_SHA256:
        raise SystemExit(f"Protenix weights missing or digest mismatch at {args.weights}")
    cli = Path(sys.executable).parent / "protenix"
    if not cli.is_file():
        raise SystemExit(f"protenix CLI absent at {cli}")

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

    entry_name = f"ptx_mc_{'cyc' if cyclic_enforced else 'open'}"
    covalent_links = (
        {sel.binders()[0].output_chain_id: gbe.CovalentLinkSpec(chemistry=eff_chem)}
        if cyclic_enforced
        else None
    )
    req_list, skip_reason = gbe.serialize_protenix_request(
        sel,
        name=entry_name,
        covalent_links=covalent_links,
        allow_non_canonical_modifications=True,
    )
    if req_list is None:
        raise SystemExit(f"Failed to serialize Protenix request: {skip_reason}")

    seeds = [s.strip() for s in str(args.seeds).split(",") if s.strip()]
    first_seed = int(seeds[0]) if seeds and seeds[0].isdigit() else 101

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        root = work / "protenix-root"
        (root / "checkpoint").mkdir(parents=True)
        (root / "checkpoint" / f"{MODEL_NAME}.pt").symlink_to(args.weights.resolve())
        (root / "common").symlink_to(args.common.resolve())

        use_msa = False
        msa_info: dict[str, Any] = {"used": False, "source": None, "depth": 0, "peptide_msa": "empty"}
        msa_path = Path(args.target_msa) if str(args.target_msa).strip() else None
        if effective_mode == "complex" and msa_path and msa_path.is_file():
            for ent, seq_item in zip(sel.entities, req_list[0]["sequences"]):
                if ent.role != "binder" and "proteinChain" in seq_item:
                    staged_a3m, msa_info = _stage_target_msa_a3m(
                        msa_path, args.target_spec, seq_item["proteinChain"]["sequence"], work
                    )
                    if staged_a3m is not None:
                        seq_item["proteinChain"]["unpairedMsaPath"] = str(staged_a3m.resolve())
                        use_msa = True
                        break
            if use_msa:
                for ent, seq_item in zip(sel.entities, req_list[0]["sequences"]):
                    if ent.role == "binder" and "proteinChain" in seq_item:
                        pep_a3m = work / "peptide_empty.a3m"
                        pep_a3m.write_text(f">query\n{seq_item['proteinChain']['sequence']}\n", encoding="utf-8")
                        seq_item["proteinChain"]["unpairedMsaPath"] = str(pep_a3m.resolve())

        req_path = work / "request.json"
        req_path.write_text(json.dumps(req_list, indent=2) + "\n", encoding="utf-8")

        pred_dir = work / "predictions"
        cmd = [
            str(cli), "pred",
            "-i", str(req_path),
            "-o", str(pred_dir),
            "-s", ",".join(seeds),
            "-c", str(args.cycle),
            "-p", str(args.step),
            "-e", str(args.samples),
            "-n", MODEL_NAME,
            "--use_msa", "true" if use_msa else "false",
            "--use_rna_msa", "false",
            "--use_template", "false",
        ]
        env = dict(os.environ, PROTENIX_ROOT_DIR=str(root), NUMPY_MADVISE_HUGEPAGE="0")
        log_path = out / "upstream-run.log"
        with log_path.open("w", encoding="utf-8") as sink:
            run = subprocess.run(cmd, stdout=sink, stderr=subprocess.STDOUT, env=env, check=False)

        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        downloads = [ln for ln in log_text.splitlines() if "Downloading" in ln]
        if run.returncode != 0 or downloads:
            raise SystemExit(f"Protenix exited {run.returncode} (downloads={len(downloads)}): {log_text[-1200:]}")

        cifs = sorted(pred_dir.rglob(f"{entry_name}_sample_*.cif"))
        if not cifs:
            raise SystemExit(f"Protenix produced no *_sample_*.cif for {entry_name}")
        top_cif = cifs[0]
        conf_path = top_cif.with_name(
            top_cif.name.replace("_sample_", "_summary_confidence_sample_").replace(".cif", ".json")
        )
        conf = json.loads(conf_path.read_text(encoding="utf-8")) if conf_path.is_file() else {}

        dest_cif = out / "refolded-complex.cif"
        shutil.copyfile(top_cif, dest_cif)
        dest_sha = _sha256_file(dest_cif)

    ref_bundle = gbe.parse_structure(dest_cif)
    out_binder_chain, out_rec_chains = _attribute_output_chains(ref_bundle, sel)

    assessed = gbe.assess_complex(
        dest_cif,
        target_spec=spec if effective_mode == "complex" else None,
        evaluation_criteria=ec_doc or None,
        reference_structure_path=args.structure,
        binder_chains=[out_binder_chain],
        receptor_chains=out_rec_chains,
        reference_binder_chains=[binder_chain],
        reference_receptor_chains=receptor_chains,
        chemistry=eff_chem,
    )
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
    ref_binder_inst = next(i for i in assessed["bundle"].polymers() if i.auth_asym_id == out_binder_chain)
    binder_rmsd = rmsd.get("ligand_ca_rmsd_self_aligned_A")
    pose_rmsd = rmsd.get("ligand_ca_rmsd_receptor_aligned_A")

    def _fnum(v: Any) -> float | None:
        return round(float(v), 4) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    plddt_val = _fnum(conf.get("plddt"))
    iptm_val = _fnum(conf.get("iptm"))
    ptm_val = _fnum(conf.get("ptm"))
    gpde_val = _fnum(conf.get("gpde"))
    ranking_val = _fnum(conf.get("ranking_score"))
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

    parent_lineage: list[dict[str, Any]] = []
    parent_path = Path(args.parent_cohort) if str(args.parent_cohort).strip() else None
    if parent_path and parent_path.is_file() and parent_path.resolve() != args.target_spec.resolve():
        try:
            pdoc = json.loads(parent_path.read_text(encoding="utf-8"))
            if isinstance(pdoc, dict) and str(pdoc.get("schema") or "").startswith("gx.candidate_cohort/"):
                parent_lineage = [dict(x) for x in (pdoc.get("lineage_chain") or ()) if isinstance(x, dict)]
        except Exception:
            pass

    member_id = args.parent_member_id.strip() or f"protenix-mc-{dest_sha[:8]}"
    scores = [
        {"metric": "post_refold_closed", "value": closed_flag, "capability": CAPABILITY, "unit": "1"},
        {"metric": "binder_backbone_rmsd_angstrom", "value": binder_rmsd, "capability": CAPABILITY, "unit": "angstrom"},
        {"metric": "complex_plddt", "value": plddt_val, "capability": CAPABILITY, "unit": "1"},
        {"metric": "iptm", "value": iptm_val, "capability": CAPABILITY, "unit": "1"},
        {"metric": "gpde", "value": gpde_val, "capability": CAPABILITY, "unit": "angstrom"},
        {"metric": "complex_binder_pose_rmsd_angstrom", "value": pose_rmsd, "capability": CAPABILITY, "unit": "angstrom"},
        {"metric": "ptm", "value": ptm_val, "capability": CAPABILITY, "unit": "1"},
        {"metric": "ranking_score", "value": ranking_val, "capability": CAPABILITY, "unit": "1"},
    ]
    raw_measurements = {
        "closure_bond_length_angstrom": closure.get("bond_length_angstrom"),
        "post_refold_closed": closed_flag,
        "binder_backbone_rmsd_angstrom": binder_rmsd,
        "complex_binder_pose_rmsd_angstrom": pose_rmsd,
        "complex_plddt": plddt_val,
        "iptm": iptm_val,
        "ptm": ptm_val,
        "gpde": gpde_val,
        "ranking_score": ranking_val,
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
    cand_state = {
        "member_id": member_id,
        "evaluation_id": f"{member_id}:protenix_s{first_seed}",
        "chemistry": eff_chem,
        "files": [{"artifact_ref": dest_cif.name, "format": "mmcif", "sha256": dest_sha}],
        "chain_mapping": {
            "binder_chain": out_binder_chain,
            "receptor_chains": out_rec_chains,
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
        job_id=f"protenix-mc-{dest_sha[:12]}",
        capability=CAPABILITY,
        stage="refolding",
        architecture_family="protenix",
        stage_role="evaluation",
        target_id=str(spec.get("target_id") or "unspecified"),
        env_id=ENV_ID,
        chemistry=eff_chem,
        randomness={"mode": "seeded", "seed": first_seed},
        parent_lineage_chain=parent_lineage,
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
        "schema": "gx.protenix_macrocycle_metrics/3",
        "capability": CAPABILITY,
        "model_name": MODEL_NAME,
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
        "msa_accounting": msa_info,
        "protenix_confidence": {
            "complex_plddt": plddt_val,
            "iptm": iptm_val,
            "ptm": ptm_val,
            "gpde": gpde_val,
            "ranking_score": ranking_val,
        },
        "closure": closure,
        "chirality": chirality,
        "rmsd": rmsd,
        "interface": iface,
        "receptor_conservation": rec_cons,
        "verdicts": verdicts_doc,
    }
    (out / "interface-metrics.json").write_text(
        json.dumps(metrics_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
