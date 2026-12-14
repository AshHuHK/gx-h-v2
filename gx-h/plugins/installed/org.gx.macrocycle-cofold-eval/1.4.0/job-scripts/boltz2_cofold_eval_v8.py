#!/usr/bin/env python3
"""Unified Boltz-2 cyclic macrocycle co-folding evaluator (`macrocycle-boltz2-cofold-eval@8`).

Thin plugin shell over PEP 660 `gx_bio_entity` + Gemmi (zero `gx_struct_math`, zero hand-rolled parsers):
  1. Binds input complex/monomer + TargetSpec via `gbe.parse_structure` & `gbe.select_bound_entities`.
  2. Projects the topology-preserving Boltz-2 YAML (`cyclic: true`, CCD modifications, covalent
     constraints) via `gbe.serialize_boltz2_request`.
  3. Invokes `boltz predict --model boltz2 --use_potentials --write_full_pae --no_kernels` strictly
     offline under a short (<70 char) TMPDIR.
  4. Evaluates closure, chirality (D->L proxy audit), water-clean interface metrics, receptor-aligned
     Kabsch RMSD, hotspot coverage, forbidden-site clearance, Boltz-2 confidence arrays, and tri-state
     lineage orthogonality via `gbe.assess_complex` and `gbe.check_orthogonality`.
  5. Emits strict Draft 2020-12 `gx.candidate_cohort/4` via `gbe.build_cohort_v4`, `refolded-complex.cif`,
     `interface-metrics.json`, `boltz-parse-verification.json`, and `upstream-run.log`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import gemmi
import numpy as np
import yaml

import gx_bio_entity as gbe

CAPABILITY = "macrocycle-boltz2-cofold-eval@8"
ENV_ID = "boltz2_latest"


class Refused(Exception):
    pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_optional_json(raw: str) -> tuple[dict[str, Any] | None, str | None, str | None]:
    p_str = str(raw or "").strip()
    if not p_str:
        return None, None, None
    p = Path(p_str)
    if not p.is_file():
        return None, None, None
    return json.loads(p.read_text(encoding="utf-8")), _sha256_file(p), p.name


def _hotspot_and_forbidden_metrics(
    cif_path: Path,
    binder_chain: str,
    target_chains: list[str],
    spec: dict[str, Any],
    contact_cutoff: float,
    forb_threshold: float,
) -> dict[str, Any]:
    st = gemmi.read_structure(str(cif_path))
    model = st[0]
    bch = model.find_chain(binder_chain)
    b_pts = np.array([[a.pos.x, a.pos.y, a.pos.z] for r in (bch or ()) for a in r if not a.is_hydrogen()], dtype=np.float64)

    def _measure_refs(refs: list[Any], cutoff: float) -> tuple[int, int, float | None]:
        req = len(refs)
        hits = 0
        min_d: float | None = None
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            ch_id = str(ref.get("chain") or (target_chains[0] if target_chains else "")).strip()
            num = ref.get("number", ref.get("residue_number"))
            ch = model.find_chain(ch_id)
            if ch is None or num is None:
                continue
            poly = [r for r in ch if not r.is_water() and gemmi.find_tabulated_residue(r.name).is_amino_acid()]
            match = next((r for r in poly if r.seqid.num == int(num)), None)
            if match is None and 1 <= int(num) <= len(poly):
                match = poly[int(num) - 1]
            if match is None:
                continue
            pts = np.array([[a.pos.x, a.pos.y, a.pos.z] for a in match if not a.is_hydrogen()], dtype=np.float64)
            if b_pts.size == 0 or pts.size == 0:
                continue
            d = float(math.sqrt(float(np.min(np.sum((b_pts[:, None, :] - pts[None, :, :]) ** 2, axis=2)))))
            if math.isfinite(d):
                if min_d is None or d < min_d:
                    min_d = d
                if d <= cutoff:
                    hits += 1
        return req, hits, min_d

    hs_req, hs_hits, _ = _measure_refs(list(spec.get("hotspot_residues") or ()), contact_cutoff)
    fb_req, fb_hits, fb_min = _measure_refs(list(spec.get("forbidden_residues") or ()), forb_threshold)
    return {
        "hotspot_requested": hs_req,
        "hotspot_contacts_count": hs_hits,
        "hotspot_coverage_fraction": (hs_hits / hs_req) if hs_req > 0 else None,
        "forbidden_requested": fb_req,
        "forbidden_hits": fb_hits,
        "min_forbidden_clearance_angstrom": fb_min,
    }


def _read_boltz_confidence(pred_dir: Path, yaml_stem: str, binder_len: int, target_len: int) -> dict[str, float | None]:
    out: dict[str, float | None] = {
        "binder_mean_plddt": None,
        "complex_plddt": None,
        "iptm": None,
        "ptm": None,
        "mean_ipae_angstrom": None,
    }
    conf_files = sorted(pred_dir.glob(f"confidence_{yaml_stem}_model_0.json")) or sorted(pred_dir.glob("confidence_*_model_0.json"))
    if conf_files:
        cdoc = json.loads(conf_files[0].read_text(encoding="utf-8"))
        for src_k, dst_k in (("iptm", "iptm"), ("ptm", "ptm"), ("complex_plddt", "complex_plddt")):
            v = cdoc.get(src_k)
            if isinstance(v, (int, float)) and math.isfinite(float(v)):
                out[dst_k] = float(v) * (100.0 if dst_k == "complex_plddt" and float(v) <= 1.0 else 1.0)
    plddt_files = sorted(pred_dir.glob(f"plddt_{yaml_stem}_model_0.npz")) or sorted(pred_dir.glob("plddt_*_model_0.npz"))
    if plddt_files:
        arr = np.load(plddt_files[0])
        vec = np.asarray(arr[arr.files[0]], dtype=np.float64).reshape(-1)
        scale = 100.0 if vec.size > 0 and float(np.nanmax(vec)) <= 1.0 else 1.0
        if vec.size > 0:
            out["complex_plddt"] = float(np.nanmean(vec)) * scale
        if binder_len > 0 and vec.size >= target_len + binder_len:
            out["binder_mean_plddt"] = float(np.nanmean(vec[target_len:target_len + binder_len])) * scale
        elif binder_len > 0 and vec.size >= binder_len:
            out["binder_mean_plddt"] = float(np.nanmean(vec[-binder_len:])) * scale
    pae_files = sorted(pred_dir.glob(f"pae_{yaml_stem}_model_0.npz")) or sorted(pred_dir.glob("pae_*_model_0.npz"))
    if pae_files and target_len > 0 and binder_len > 0:
        arr = np.load(pae_files[0])
        mat = np.asarray(arr[arr.files[0]], dtype=np.float64)
        if mat.ndim == 2 and mat.shape[0] >= target_len + binder_len:
            ipae = 0.5 * (
                float(np.nanmean(mat[:target_len, target_len:target_len + binder_len]))
                + float(np.nanmean(mat[target_len:target_len + binder_len, :target_len]))
            )
            if math.isfinite(ipae):
                out["mean_ipae_angstrom"] = ipae
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--evaluation-criteria", default="")
    ap.add_argument("--parent-cohort", default="")
    ap.add_argument("--parent-member-id", default="")
    ap.add_argument("--boltz-cache", required=True, type=Path)
    ap.add_argument("--boltz-bin", required=True, type=Path)
    ap.add_argument("--mode", default="auto", choices=("auto", "monomer", "complex"))
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--recycling-steps", type=int, default=3)
    ap.add_argument("--sampling-steps", type=int, default=50)
    ap.add_argument("--diffusion-samples", type=int, default=1)
    ap.add_argument("--hotspot-contact-cutoff", type=float, default=4.0)
    ap.add_argument("--forbidden-clearance-angstrom", type=float, default=-1.0)
    ap.add_argument("--require-site-contact", default="inherit")
    ap.add_argument("--require-pose-preservation", default="inherit")
    ap.add_argument("--max-pose-rmsd-angstrom", type=float, default=-1.0)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    cohort_id = f"boltz2-mc-{started:%Y%m%dT%H%M%SZ}-s{args.seed}"

    cache_dir = args.boltz_cache.resolve()
    for req_name in ("mols", "boltz2_conf.ckpt"):
        if not (cache_dir / req_name).exists():
            raise Refused(f"Boltz-2 offline cache asset {req_name!r} missing under {cache_dir}")
    if not args.boltz_bin.exists():
        raise Refused(f"boltz entrypoint missing at {args.boltz_bin}")

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise Refused("Target screening decision is not 'permitted'")

    ec_doc, ec_sha, _ = _load_optional_json(args.evaluation_criteria)
    if ec_doc is None and isinstance(spec.get("evaluation_criteria"), dict):
        ec_doc = spec["evaluation_criteria"]
    parent_doc, parent_sha, parent_name = _load_optional_json(args.parent_cohort)
    parent_lineage: list[dict[str, Any]] = []
    if isinstance(parent_doc, dict) and isinstance(parent_doc.get("lineage_chain"), list):
        parent_lineage = [dict(x) for x in parent_doc["lineage_chain"] if isinstance(x, dict)]

    input_structure_sha = _sha256_file(args.structure)
    target_spec_sha = _sha256_file(args.target_spec)
    bundle = gbe.parse_structure(args.structure)
    polys = bundle.polymers()
    if not polys:
        raise Refused(f"No polymer chains parsed in {args.structure.name}")

    spec_targets = [
        str(e["chain"]).strip() for e in (spec.get("entities") or [])
        if isinstance(e, dict) and e.get("role") in ("target", "receptor", "scaffold")
        and any(p.auth_asym_id == str(e["chain"]).strip() for p in polys)
    ]
    if args.binder_chain.strip():
        binder_chain = args.binder_chain.strip()
    else:
        non_t = [p for p in polys if p.auth_asym_id not in spec_targets]
        binder_chain = min(non_t or polys, key=lambda p: len(p.residue_details)).auth_asym_id
    target_chains = [] if args.mode == "monomer" else [c for c in (spec_targets or [p.auth_asym_id for p in polys if p.auth_asym_id != binder_chain]) if c != binder_chain]
    eff_mode = "complex" if target_chains else "monomer"

    cfg = gbe.extract_chemistry_and_thresholds(spec, ec_doc)
    chemistry = cfg["chemistry"]
    link_spec = cfg["link_spec"]

    sel = gbe.select_bound_entities(bundle, binder_chains=[binder_chain], target_chains=target_chains)
    yaml_stem = "boltz2_macrocycle_req"
    boltz_req, skip_reason = gbe.serialize_boltz2_request(
        sel,
        name=yaml_stem,
        covalent_links={binder_chain: link_spec} if link_spec is not None else None,
    )
    if boltz_req is None:
        raise Refused(f"Unable to serialize Boltz-2 request: {skip_reason}")
    # Boltz-2 YAML expects version + sequences + optional constraints (no top-level 'name' key in YAML)
    yaml_payload: dict[str, Any] = {"version": 1, "sequences": boltz_req["sequences"]}
    if boltz_req.get("constraints"):
        yaml_payload["constraints"] = boltz_req["constraints"]
    yaml_text = yaml.safe_dump(yaml_payload, sort_keys=False)

    work_dir = out / ".boltz2_work"
    work_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = work_dir / f"{yaml_stem}.yaml"
    yaml_path.write_text(yaml_text, encoding="utf-8")

    ipc = Path(tempfile.mkdtemp(prefix="gxbz2-", dir=os.environ.get("GX_SHORT_TMPDIR", "/tmp")))
    if len(str(ipc)) > 70:
        shutil.rmtree(ipc, ignore_errors=True)
        raise Refused(f"IPC TMPDIR {ipc} exceeds 70 chars")

    env = {
        **os.environ,
        "TMPDIR": str(ipc),
        "BOLTZ_CACHE": str(cache_dir),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "WANDB_MODE": "disabled",
        "PYTHONHASHSEED": str(args.seed),
    }
    argv = [
        sys.executable,
        str(args.boltz_bin),
        "predict",
        str(yaml_path),
        "--out_dir", str(work_dir),
        "--cache", str(cache_dir),
        "--model", "boltz2",
        "--accelerator", "gpu",
        "--devices", "1",
        "--no_kernels",
        "--recycling_steps", str(args.recycling_steps),
        "--sampling_steps", str(args.sampling_steps),
        "--diffusion_samples", str(args.diffusion_samples),
        "--seed", str(args.seed),
        "--use_potentials",
        "--write_full_pae",
        "--output_format", "mmcif",
        "--num_workers", "0",
        "--preprocessing-threads", "1",
        "--override",
    ]
    log_path = out / "upstream-run.log"
    try:
        with log_path.open("w", encoding="utf-8") as log_fh:
            log_fh.write("# Boltz-2 YAML:\n" + yaml_text + "\n# Command:\n" + " ".join(argv) + "\n\n")
            log_fh.flush()
            code = subprocess.call(argv, stdout=log_fh, stderr=subprocess.STDOUT, env=env, cwd=out)
    finally:
        shutil.rmtree(ipc, ignore_errors=True)

    pred_dir = work_dir / f"boltz_results_{yaml_stem}" / "predictions" / yaml_stem
    model0_cif = pred_dir / f"{yaml_stem}_model_0.cif"
    if not model0_cif.is_file():
        found = sorted(work_dir.rglob("*_model_0.cif"))
        if found:
            model0_cif = found[0]
            pred_dir = model0_cif.parent
    if code != 0 or not model0_cif.is_file():
        raise Refused(f"Boltz-2 predict exited {code} without producing *_model_0.cif; see {log_path.name}")

    refolded_dir = out / "refolded"
    refolded_dir.mkdir(parents=True, exist_ok=True)
    refolded_cif = out / "refolded-complex.cif"
    shutil.copyfile(model0_cif, refolded_cif)
    shutil.copyfile(model0_cif, refolded_dir / "model_0.cif")
    refolded_sha = _sha256_file(refolded_cif)

    assessed = gbe.assess_complex(
        refolded_cif,
        target_spec=spec,
        evaluation_criteria=ec_doc,
        reference_structure_path=args.structure,
        binder_chains=[binder_chain],
        receptor_chains=target_chains,
        chemistry=chemistry,
    )
    in_binder = next(p for p in polys if p.auth_asym_id == binder_chain)
    in_t_len = sum(len(p.residue_details) for p in polys if p.auth_asym_id in target_chains)
    conf = _read_boltz_confidence(pred_dir, yaml_stem, len(in_binder.residue_details), in_t_len)
    forb_thr = float(args.forbidden_clearance_angstrom if args.forbidden_clearance_angstrom > 0 else (spec.get("forbidden_clearance_angstrom") or 4.0))
    site_m = _hotspot_and_forbidden_metrics(refolded_cif, binder_chain, target_chains, spec, args.hotspot_contact_cutoff, forb_thr)

    ortho = gbe.check_orthogonality(parent_lineage, evaluator_family="boltz2")
    closure = dict(assessed["closure"])
    closure["declared_connections"] = int(closure.get("matching_struct_conn_count") or 0)
    bond_dist = closure.get("bond_length_angstrom")
    closed_ok = bool(closure.get("verdict") == "PASS") if chemistry != "linear" else True
    rmsd_info = assessed.get("rmsd") or {}
    binder_rmsd = rmsd_info.get("ligand_ca_rmsd_self_aligned_A")
    pose_rmsd = rmsd_info.get("ligand_ca_rmsd_receptor_aligned_A")
    clashes = int((assessed["interface"] or {}).get("cross_interface_severe_clashes") or 0)
    chirality = assessed["chirality"]
    proxy_count = int(chirality.get("proxy_residue_substitution_count") or 0)
    chem_confirmed = proxy_count == 0

    max_pose = args.max_pose_rmsd_angstrom if args.max_pose_rmsd_angstrom > 0 else 4.0
    rej_reasons: list[str] = []
    insuff_reasons: list[str] = []
    if not closed_ok:
        rej_reasons.append(f"Post-refold closure failed (bond={bond_dist} A)")
    if site_m["forbidden_hits"] > 0:
        rej_reasons.append(f"Forbidden residue clearance violated (min={site_m['min_forbidden_clearance_angstrom']} A < {forb_thr} A)")
    if proxy_count > 0:
        insuff_reasons.append(f"D-AA proxy substitution count={proxy_count}; stereochemical identity unconfirmed")
    if ortho.get("is_cross_architecture_orthogonal") is False:
        insuff_reasons.append(f"Non-orthogonal lineage ({ortho.get('orthogonality_status')}); independent cross-architecture refolder required")

    if rej_reasons:
        ov = "REJECTED"
    elif insuff_reasons:
        ov = "INSUFFICIENT_EVIDENCE"
    else:
        ov = "PROMOTABLE"

    cid = args.parent_member_id.strip() or "boltz2-mc-000"
    eval_id = "eval-" + hashlib.sha256(f"{CAPABILITY}|{cohort_id}|{cid}|{input_structure_sha}|{refolded_sha}".encode()).hexdigest()[:24]
    canon_key = assessed["canonical_key"]

    scores = [
        {"metric": "post_refold_closed", "value": 1.0 if closed_ok else 0.0, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "binder_backbone_rmsd_angstrom", "value": binder_rmsd, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "binder_mean_plddt", "value": conf["binder_mean_plddt"], "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "iptm", "value": conf["iptm"], "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "mean_ipae_angstrom", "value": conf["mean_ipae_angstrom"], "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "delta_sasa_angstrom2", "value": (assessed["interface"] or {}).get("delta_sasa_angstrom2"), "unit": "angstrom2", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "hotspot_coverage_fraction", "value": site_m["hotspot_coverage_fraction"], "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "post_refold_min_forbidden_clearance_angstrom", "value": site_m["min_forbidden_clearance_angstrom"], "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "complex_binder_pose_rmsd_angstrom", "value": pose_rmsd, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "complex_plddt", "value": conf["complex_plddt"], "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "ptm", "value": conf["ptm"], "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "hotspot_contacts_count", "value": float(site_m["hotspot_contacts_count"]), "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "intra_ring_clash_count", "value": float(clashes), "unit": "1", "capability": CAPABILITY, "higher_is_better": False},
    ]

    cohort = gbe.build_cohort_v4(
        job_id=cohort_id,
        capability=CAPABILITY,
        stage="refolding",
        architecture_family="boltz2",
        stage_role="stage2",
        target_id=str(spec.get("target_id") or args.structure.stem),
        env_id=ENV_ID,
        chemistry=chemistry,
        randomness={"mode": "seeded", "seed": int(args.seed)},
        parent_lineage_chain=parent_lineage,
        candidates=[{
            "candidate_id": cid,
            "sequence": in_binder.sequence,
            "chemistry": chemistry,
            "canonical_entity_key": canon_key,
            "states": [{
                "member_id": cid,
                "evaluation_id": eval_id,
                "chemistry": chemistry,
                "files": [{"artifact_ref": "refolded-complex.cif", "format": "mmcif", "sha256": refolded_sha}],
                "chain_mapping": {"binder_chain": binder_chain, "receptor_chains": list(target_chains)},
                "chemical_identity": {
                    "confirmed": chem_confirmed,
                    "confirmed_flag": 1 if chem_confirmed else 0,
                    "proxy_substitution_count": proxy_count,
                    "required_endpoints_present_flag": 1 if bond_dist is not None else 0,
                    "receptor_present_flag": 1 if target_chains else 0,
                    "comp_ids": list(in_binder.comp_ids),
                    "member_entity_sha256": assessed["member_entity_sha256"],
                    "input_structure_sha256": input_structure_sha,
                    "target_spec_sha256": target_spec_sha,
                },
                "closure": closure,
                "chirality_verification": chirality,
                "verdicts": {
                    "geometry_verdict": "PASS" if closed_ok else "FAIL",
                    "overall_verdict": ov,
                    "passed_all": ov == "PROMOTABLE",
                    "rejection_reasons": rej_reasons,
                    "insufficient_evidence_reasons": insuff_reasons,
                    "orthogonality": ortho,
                },
                "scores": scores,
                "raw_measurements": {
                    "closure_bond_length_angstrom": bond_dist,
                    "binder_backbone_rmsd_angstrom": binder_rmsd,
                    "complex_binder_pose_rmsd_angstrom": pose_rmsd,
                    "binder_mean_plddt": conf["binder_mean_plddt"],
                    "complex_plddt": conf["complex_plddt"],
                    "iptm": conf["iptm"],
                    "ptm": conf["ptm"],
                    "mean_ipae_angstrom": conf["mean_ipae_angstrom"],
                    "hotspot_coverage_fraction": site_m["hotspot_coverage_fraction"],
                    "min_forbidden_clearance_angstrom": site_m["min_forbidden_clearance_angstrom"],
                    "intra_ring_clash_count": float(clashes),
                },
            }],
        }],
    )
    cohort["denominators"] = {
        "generated": 1,
        "distinct_entities": 1,
        "evaluated": 1,
        "passed": 1 if ov == "PROMOTABLE" else 0,
        "promotable": 1 if ov == "PROMOTABLE" else 0,
        "rejected": 1 if ov == "REJECTED" else 0,
        "insufficient_evidence": 1 if ov == "INSUFFICIENT_EVIDENCE" else 0,
        "interface_passed": 1 if (eff_mode == "complex" and ov == "PROMOTABLE") else 0,
    }
    cohort["limitations"] = (
        "Offline Boltz-2 single-sequence cyclic refolding. Computational structural compatibility only; "
        "does not establish wet-lab binding. Boltz-2 shares the Boltz ecosystem with BoltzGen."
    )
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "interface-metrics.json").write_text(json.dumps({
        "schema": "gx.macrocycle_boltz2_metrics/2",
        "capability": CAPABILITY,
        "mode": eff_mode,
        "chemistry": chemistry,
        "input_structure_sha256": input_structure_sha,
        "refolded_structure_sha256": refolded_sha,
        "parent_cohort": parent_name,
        "parent_cohort_sha256": parent_sha,
        "evaluation_criteria_sha256": ec_sha,
        "orthogonality": ortho,
        "confidence": conf,
        "site_metrics": site_m,
        "rmsd": rmsd_info,
        "closure": closure,
        "chirality": chirality,
        "overall_verdict": ov,
    }, indent=2) + "\n", encoding="utf-8")
    (out / "boltz-parse-verification.json").write_text(json.dumps({
        "schema": "gx.boltz_parse_verification/2",
        "serialized_via": "gx_bio_entity.serialize_boltz2_request",
        "yaml_payload": yaml_payload,
        "model0_cif": model0_cif.name,
        "refolded_sha256": refolded_sha,
    }, indent=2) + "\n", encoding="utf-8")
    shutil.rmtree(work_dir, ignore_errors=True)
    print(json.dumps({
        "overall_verdict": ov,
        "post_refold_closed": closed_ok,
        "closure_bond_angstrom": bond_dist,
        "iptm": conf["iptm"],
        "binder_mean_plddt": conf["binder_mean_plddt"],
        "orthogonality_status": ortho.get("orthogonality_status"),
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
