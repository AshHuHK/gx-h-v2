#!/usr/bin/env python3
"""AbFlow Paratope-Centric & Multi-CDR All-Atom Flow-Matching Antibody Redesign (`abflow-cdr-redesign@2`).

Drives WangWenda87/AbFlow (MIT) strictly offline on CUDA using pinned official checkpoints,
ANARCI IMGT renumbering, MSMS antigen surface features, and shared `gx_bio_entity` (>=1.2.0)
strict Draft 2020-12 `gx.candidate_cohort/4` emission verified by `org.gx.bio-verifier@3.1.0`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import anarci
import gemmi
import gx_bio_entity as gbe

CAPABILITY = "abflow-cdr-redesign@2"
ENV_ID = "gx-abflow"

WEIGHT_MANIFEST = {
    "paratope_centric_design.ckpt": (
        "fcc614dc357d19e5b5709f22ed4fc8831241722e76e8600389d58c89a5927105",
        10162713,
    ),
    "multi_cdr_design.ckpt": (
        "ae5d78d583615b2c4c0d0a01081206c2fdf7121773e922d2575b973aa870eac4",
        10160985,
    ),
    "complex_structure_prediction.ckpt": (
        "e079d3cf0a6222eb9e7eb3e7cc396b8eb2916c7cf7f0a76988dbef61a448c2fb",
        10152857,
    ),
}

MODE_TO_CKPT = {
    "paratope_h3": "paratope_centric_design.ckpt",
    "multi_cdr": "multi_cdr_design.ckpt",
    "structure_prediction": "complex_structure_prediction.ckpt",
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _detect_ab_chains(seqs: dict[str, str]) -> tuple[str, str, list[str]]:
    env_bin = str(Path(sys.executable).resolve().parent)
    heavy = light = ""
    for cid, seq in seqs.items():
        if len(seq) < 60:
            continue
        num, det, _ = anarci.anarci([(cid, seq)], scheme="imgt", output=False, hmmerpath=env_bin)
        if det and det[0]:
            ct = det[0][0].get("chain_type")
            if ct == "H" and not heavy:
                heavy = cid
            elif ct in ("K", "L") and not light:
                light = cid
    ag = [cid for cid in seqs if cid not in (heavy, light)]
    return heavy, light, ag


def _cdr_imgt(seq: str) -> tuple[dict[str, str], str]:
    env_bin = str(Path(sys.executable).resolve().parent)
    num, det, _ = anarci.anarci([("ab", seq)], scheme="imgt", output=False, hmmerpath=env_bin)
    if not num or not num[0] or not det or not det[0]:
        return {}, seq
    dom_num = num[0][0][0]
    role = "H" if det[0][0].get("chain_type") == "H" else "L"
    cdrs = {f"{role}1": [], f"{role}2": [], f"{role}3": []}
    fr = []
    for (pos, _), aa in dom_num:
        if aa == "-":
            continue
        if 27 <= pos <= 38:
            cdrs[f"{role}1"].append(aa)
        elif 56 <= pos <= 65:
            cdrs[f"{role}2"].append(aa)
        elif 105 <= pos <= 117:
            cdrs[f"{role}3"].append(aa)
        else:
            fr.append(aa)
    return {k: "".join(v) for k, v in cdrs.items()}, "".join(fr)


def _cdr_liabilities(cdrs: dict[str, str]) -> int:
    total = 0
    for seq in cdrs.values():
        total += len(re.findall(r"C", seq)) + len(re.findall(r"N[^P][ST]", seq))
        total += len(re.findall(r"N[GSTN]", seq)) + len(re.findall(r"D[GSD]", seq))
    return total


def build_abflow_cohort_v4(
    *,
    cohort_id: str,
    target_id: str,
    heavy_ch: str,
    light_ch: str,
    ag_chains: list[str],
    records: list[dict[str, Any]],
    ckpt_name: str,
    ckpt_sha: str,
    seed: int,
    unique_h3: int,
    fw_intact_cnt: int,
) -> dict[str, Any]:
    """Build strict Draft 2020-12 `gx.candidate_cohort/4` via `gx_bio_entity.build_cohort_v4`."""
    binder_chains = [heavy_ch, light_ch]
    v4_inputs: list[dict[str, Any]] = []
    for rec in records:
        cand_id = str(rec["candidate_id"])
        cm = {
            "receptor_chains": list(ag_chains),
            "binder_chains": list(binder_chains),
            "designed_chains": list(binder_chains),
            "chain_sequences": dict(rec["chain_sequences"]),
        }
        v4_inputs.append({
            "candidate_id": cand_id,
            "chemistry": "linear",
            "sequence": None,  # Multi-chain Fv: omit ambiguous scalar sequence & length; full sequences live in chain_mapping
            "states": [{
                "evaluation_id": f"{cand_id}_eval",
                "member_id": cand_id,
                "chemistry": "linear",
                "files": [{
                    "artifact_ref": rec["structure_rel_path"],
                    "format": "mmcif",
                    "sha256": rec["structure_sha256"],
                }],
                "chain_mapping": cm,
                "scores": [
                    {"metric": "cdr_liability_count", "value": float(rec["cdr_liability_count"]), "unit": "1", "capability": CAPABILITY, "higher_is_better": False},
                    {"metric": "framework_intact", "value": 1.0 if rec["framework_intact"] else 0.0, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
                ],
                "raw_measurements": {
                    "cdr_liability_count": float(rec["cdr_liability_count"]),
                    "framework_intact": 1.0 if rec["framework_intact"] else 0.0,
                },
            }],
        })

    cohort = gbe.build_cohort_v4(
        job_id=cohort_id,
        capability=CAPABILITY,
        stage="generation",
        architecture_family="abflow_flow_matching",
        stage_role="generation",
        candidates=v4_inputs,
        target_id=target_id,
        env_id=ENV_ID,
        chemistry="linear",
        randomness={"mode": "seeded", "seed": int(seed)},
        require_complete=True,
        chain_mapping={"receptor_chains": list(ag_chains), "binder_chains": list(binder_chains)},
        denominators={
            "generated": len(records),
            "unique_cdr_h3": int(unique_h3),
            "framework_intact": int(fw_intact_cnt),
        },
        limitations="AbFlow flow-matching outputs require independent orthogonal co-folding (e.g. opendde-v2-cofold-eval, protenix-v2-fold, af3-fold, or iggm seq2str) for interface confidence scoring.",
    )
    cohort["produced_by"]["checkpoint"] = ckpt_name
    cohort["produced_by"]["checkpoint_sha256"] = ckpt_sha
    cohort["produced_by"]["requires_orthogonal_refolding"] = True
    return cohort


def main() -> None:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--structure", required=True)
    ap.add_argument("--target-spec", default="")
    ap.add_argument("--abflow-code", required=True)
    ap.add_argument("--abflow-weights", required=True)
    ap.add_argument("--design-mode", default="paratope_h3", choices=list(MODE_TO_CKPT.keys()))
    ap.add_argument("--heavy-chain", default="")
    ap.add_argument("--light-chain", default="")
    ap.add_argument("--antigen-chains", default="")
    ap.add_argument("--num-samples", type=int, default=3)
    ap.add_argument("--seed", type=int, default=2025)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    out_dir = Path(args.out).resolve()
    structs_dir = out_dir / "structures"
    structs_dir.mkdir(parents=True, exist_ok=True)

    code_dir = Path(args.abflow_code).resolve()
    weights_dir = Path(args.abflow_weights).resolve()
    ckpt_name = MODE_TO_CKPT[args.design_mode]
    ckpt_path = weights_dir / "checkpoints" / ckpt_name
    exp_sha, _ = WEIGHT_MANIFEST[ckpt_name]
    if not ckpt_path.is_file():
        raise SystemExit(f"AbFlow checkpoint missing: {ckpt_path}")
    got_sha = _sha256_file(ckpt_path)
    if got_sha != exp_sha:
        raise SystemExit(f"AbFlow checkpoint SHA-256 mismatch: {got_sha} != {exp_sha}")

    src_struct = Path(args.structure).resolve()
    spec_doc: dict[str, Any] = {}
    if args.target_spec and Path(args.target_spec).is_file():
        spec_doc = json.loads(Path(args.target_spec).read_text(encoding="utf-8"))
    try:
        resolved_spec = gbe.resolve_target_spec_v2(src_struct, spec_doc)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    seqs = resolved_spec["chain_sequences"]
    target_id = resolved_spec["target_id"]

    auto_h, auto_l, auto_ag = _detect_ab_chains(seqs)
    heavy_ch = args.heavy_chain.strip() or auto_h
    light_ch = args.light_chain.strip() or auto_l
    ag_chains = [c.strip() for c in args.antigen_chains.split(",") if c.strip()] or resolved_spec["target_chains"] or auto_ag
    if not heavy_ch or not light_ch or not ag_chains:
        raise SystemExit(
            f"AbFlow requires bound VH+VL+Antigen chains; detected heavy={heavy_ch!r}, light={light_ch!r}, antigen={ag_chains!r}"
        )

    wt_h_cdrs, wt_h_fr = _cdr_imgt(seqs[heavy_ch])
    wt_l_cdrs, wt_l_fr = _cdr_imgt(seqs[light_ch])

    env_bin = str(Path(sys.executable).resolve().parent)
    run_env = dict(os.environ)
    run_env["PATH"] = env_bin + os.pathsep + run_env.get("PATH", "")
    run_env["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["PATH"] = run_env["PATH"]

    sys.path.insert(0, str(code_dir))
    import torch
    from torch.utils.data import DataLoader
    from data.dataset import E2EDataset
    from data.surface import generate_surf_pkl
    from generate import to_cplx
    from utils.random_seed import setup_seed

    msms_verts_count = 0
    records: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="gx_abflow_") as td:
        work = Path(td)
        pdb_dir = work / "pdb"
        pdb_dir.mkdir()
        pdb_code = re.sub(r"[^A-Za-z0-9]", "", target_id)[:4].lower().ljust(4, "x")
        st = gemmi.read_structure(str(src_struct))
        st.write_pdb(str(pdb_dir / f"{pdb_code}.pdb"))

        ag_col = " | ".join(ag_chains)
        ag_types = " | ".join(["protein"] * len(ag_chains))
        (work / "summary.tsv").write_text(
            f"pdb\tHchain\tLchain\tantigen_chain\tantigen_type\n{pdb_code}\t{heavy_ch}\t{light_ch}\t{ag_col}\t{ag_types}\n",
            encoding="utf-8",
        )
        rc = subprocess.run(
            [
                sys.executable, "-B", "-m", "data.download",
                "--summary", str(work / "summary.tsv"),
                "--fout", str(work / "test.json"),
                "--type", "sabdab",
                "--pdb_dir", str(pdb_dir),
                "--numbering", "imgt",
                "--n_cpu", "4",
            ],
            cwd=str(code_dir),
            env=run_env,
            check=False,
        ).returncode
        if rc != 0 or not (work / "test.json").is_file() or (work / "test.json").stat().st_size == 0:
            raise SystemExit(f"AbFlow IMGT preparation failed (rc={rc})")

        prev_cwd = os.getcwd()
        os.chdir(str(work))
        try:
            generate_surf_pkl(str(work / "test.json"), str(work / "test_surf.pkl"), 50)
            vert_file = work / "msms" / f"{pdb_code}.vert"
            if vert_file.is_file():
                msms_verts_count = max(0, len(vert_file.read_text(encoding="utf-8", errors="ignore").splitlines()) - 3)

            device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
            model = torch.load(str(ckpt_path), map_location="cpu", weights_only=False)
            if not hasattr(model, "pep_seq"):
                model.pep_seq = True
            if not hasattr(model, "pep_struct"):
                model.pep_struct = True
            model.to(device)
            model.eval()
            cdr_type = model.cdr_type

            test_set = E2EDataset(str(work / "test.json"), pep_file=None, surf_file=str(work / "test_surf.pkl"), cdr=cdr_type)
            loader = DataLoader(test_set, batch_size=1, num_workers=0, collate_fn=E2EDataset.collate_fn)
            base_batch = next(iter(loader))

            for sample_idx in range(args.num_samples):
                sample_seed = args.seed + sample_idx
                setup_seed(sample_seed)
                batch = {k: (v.to(device) if hasattr(v, "to") else v) for k, v in base_batch.items() if k != "xloss_mask"}
                with torch.no_grad():
                    X, S, _ = model.sample(**batch)
                ori_cplx = test_set.data[0]
                cplx = to_cplx(ori_cplx, X.tolist(), S.tolist())
                cand_id = f"abflow_{args.design_mode}_s{sample_seed}"
                raw_pdb = work / f"{cand_id}.pdb"
                cplx.to_pdb(str(raw_pdb))
                st_out = gemmi.read_structure(str(raw_pdb))
                cif_rel = f"structures/{cand_id}.cif"
                cif_path = out_dir / cif_rel
                st_out.make_mmcif_document().write_file(str(cif_path))
                out_seqs = gbe.extract_structure_chain_sequences(cif_path)
                h_seq = out_seqs.get(heavy_ch, "")
                l_seq = out_seqs.get(light_ch, "")
                h_cdrs, h_fr = _cdr_imgt(h_seq) if h_seq else ({}, "")
                l_cdrs, l_fr = _cdr_imgt(l_seq) if l_seq else ({}, "")
                merged_cdrs = {**h_cdrs, **l_cdrs}
                cdr_h3 = merged_cdrs.get("H3", "")
                wt_h3 = wt_h_cdrs.get("H3", "")
                h3_recovery = (
                    round(sum(a == b for a, b in zip(cdr_h3, wt_h3)) / max(1, len(wt_h3)), 3)
                    if cdr_h3 and wt_h3 else None
                )
                fw_intact = (h_fr == wt_h_fr) and (l_fr == wt_l_fr)
                liab_cnt = _cdr_liabilities(merged_cdrs)
                records.append({
                    "candidate_id": cand_id,
                    "seed": sample_seed,
                    "heavy_sequence": h_seq,
                    "light_sequence": l_seq,
                    "chain_sequences": {heavy_ch: h_seq, light_ch: l_seq, **{c: out_seqs.get(c, seqs[c]) for c in ag_chains}},
                    "cdrs": merged_cdrs,
                    "cdr_h3": cdr_h3,
                    "cdr_h3_sequence_identity_to_wt": h3_recovery,
                    "framework_intact": fw_intact,
                    "cdr_liability_count": liab_cnt,
                    "structure_rel_path": cif_rel,
                    "structure_sha256": _sha256_file(cif_path),
                })
        finally:
            os.chdir(prev_cwd)

    records.sort(key=lambda c: (not c["framework_intact"], c["cdr_liability_count"], c["candidate_id"]))
    shutil.copyfile(out_dir / records[0]["structure_rel_path"], out_dir / "top-candidate.cif")

    unique_h3 = len({c["cdr_h3"] for c in records if c["cdr_h3"]})
    fw_intact_cnt = sum(1 for c in records if c["framework_intact"])
    cohort = build_abflow_cohort_v4(
        cohort_id=f"abflow_{target_id}_{args.design_mode}",
        target_id=target_id,
        heavy_ch=heavy_ch,
        light_ch=light_ch,
        ag_chains=ag_chains,
        records=records,
        ckpt_name=ckpt_name,
        ckpt_sha=got_sha,
        seed=args.seed,
        unique_h3=unique_h3,
        fw_intact_cnt=fw_intact_cnt,
    )
    (out_dir / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")

    summary = {
        "schema": "gx.abflow_design_summary/1",
        "capability": CAPABILITY,
        "design_mode": args.design_mode,
        "checkpoint": ckpt_name,
        "checkpoint_sha256": got_sha,
        "target_id": target_id,
        "heavy_chain": heavy_ch,
        "light_chain": light_ch,
        "antigen_chains": ag_chains,
        "generated": len(records),
        "unique_cdr_h3": unique_h3,
        "framework_intact": fw_intact_cnt,
        "msms_surface_vertices": msms_verts_count,
        "top_candidate_id": records[0]["candidate_id"],
        "candidates": records,
        "architecture_family": "abflow_flow_matching",
        "requires_orthogonal_refolding": True,
        "elapsed_seconds": round(time.time() - t0, 2),
    }
    (out_dir / "abflow-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
