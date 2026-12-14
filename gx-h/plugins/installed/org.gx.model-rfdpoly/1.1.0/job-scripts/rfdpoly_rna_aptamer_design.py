#!/usr/bin/env python3
"""Offline SSD GPU RFDpoly RNA aptamer and nucleoprotein design job script.

Runs RosettaCommons/RFDpoly strictly offline inside SSD GPU environment `gx-rfdpoly`
with SHA-256-verified official weights (BFF_3.00.pt multi-polymer and BFF_7.00.pt RNA-only),
shared `gx_struct_math` (Gemmi 0.7.5) structure reading, unified `TargetChainMap` + MODRES/CCD
canonical parent projection on temporary model-input copies, `.trb`-backed restoration of original
target chain ID / author numbering / insertion codes, separation of `.trb` auxiliary files into
`metadata/` (`dir:feature_bundle`), zero-mutation receptor verification, ViennaRNA 2D QC, strict
`gx.candidate_cohort/4` member binding, and shared AF3/Protenix fold-request serialization.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Support isolated mode (`python -I -B`) importing sibling helper inside the signed plugin package
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from rfdpoly_common import (  # noqa: E402
    build_fold_requests,
    load_gx_struct_math,
    load_trb_ref_to_hal,
    parse_bool,
    sha256_file,
    summarize_parsed_structure,
)

SCHEMA = "gx.rfdpoly_rna_aptamer_design/1"
COHORT_SCHEMA = "gx.candidate_cohort/4"

CHECKPOINTS = {
    "multi_polymer": {
        "filename": "train_session2024-07-08_1720455712_BFF_3.00.pt",
        "sha256": "b85a9ae1048122389cb692259cf2ea2de567476dcb3beef698996009531abbb3",
        "bytes": 1338420065,
    },
    "rna_only": {
        "filename": "train_session2024-06-27_1719522052_BFF_7.00.pt",
        "sha256": "34c56a5f3fd8ba78415b83aa01877726aa69b82f67b56c544d1c3e3899f13b3b",
        "bytes": 1338420065,
    },
}

DBN_TO_RFDPOLY = str.maketrans({"(": "5", ")": "3", "[": "f", "]": "t", "{": "b", "}": "e", "<": "i", ">": "j"})


def translate_dbn(ss: str) -> str:
    """Convert standard ViennaRNA dot-bracket notation to Hydra-safe RFDpoly SS symbols."""
    return ss.strip().translate(DBN_TO_RFDPOLY)


def convert_to_pdb_via_gemmi(src: Path, dst_pdb: Path) -> Path:
    if src.suffix.lower() not in (".cif", ".mmcif"):
        shutil.copy2(src, dst_pdb)
        return dst_pdb
    import gemmi

    st = gemmi.read_structure(str(src))
    st.write_pdb(str(dst_pdb))
    return dst_pdb


def load_target_spec(sm, path: Path | None) -> tuple[dict[str, Any] | None, str, list[Any], str | None]:
    """Read optional `gx.target_spec` preserving structured hotspot dicts (chain, scheme, ins_code)."""
    if path is None or not path.is_file() or path.suffix.lower() != ".json":
        return None, "", [], None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None, "", [], None
    if not isinstance(doc, dict):
        return None, "", [], None
    roles = sm.target_chain_roles(doc)
    chain = (
        (roles["target_chains"][0] if roles["target_chains"] else "")
        or str(doc.get("target_chain_id") or doc.get("target_chain") or "").strip()
    )
    hs_raw = doc.get("hotspot_residues")
    if hs_raw is None:
        hs_raw = doc.get("hotspots")
    if not hs_raw:
        # Also inspect gx.target_spec/2 structured entities[*].hotspots / target_hotspots
        for ent in doc.get("entities") or []:
            if isinstance(ent, dict) and str(ent.get("role") or "").lower() in ("target", "receptor"):
                ent_hs = ent.get("hotspot_residues") or ent.get("hotspots")
                if ent_hs:
                    hs_raw = ent_hs
                    break
    hs: list[Any] = []
    if isinstance(hs_raw, list):
        for item in hs_raw:
            if isinstance(item, dict):
                hs.append(dict(item))
            elif str(item).strip():
                hs.append(str(item).strip())
    elif isinstance(hs_raw, str):
        hs = [x.strip() for x in hs_raw.split(",") if x.strip()]
    target_id = str(doc.get("target_id") or "").strip() or None
    return doc, chain, hs, target_id


def viennarna_qc(seq: str) -> dict[str, Any] | None:
    if not seq or not (set(seq) <= {"A", "C", "G", "U"}):
        return None
    import RNA

    fc = RNA.fold_compound(seq)
    mfe_ss, mfe = fc.mfe()
    fc.pf()
    cent_ss, _cent_dist = fc.centroid()
    ens_div = fc.mean_bp_distance()
    return {
        "sequence": seq,
        "length": len(seq),
        "gc_fraction": round(sum(c in "GC" for c in seq) / len(seq), 4),
        "mfe_kcal_mol": round(float(mfe), 3),
        "mfe_structure": mfe_ss,
        "centroid_structure": cent_ss,
        "mean_bp_distance_ensemble_diversity": round(float(ens_div), 3),
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--structure", type=Path, default=None)
    p.add_argument("--target-spec", type=Path, default=None)
    p.add_argument("--structure-lib", type=Path, required=True)
    p.add_argument("--rfdpoly-repo", type=Path, required=True)
    p.add_argument("--weights-dir", type=Path, required=True)
    p.add_argument("--schedule-cache", type=Path, default=None)
    p.add_argument("--mode", choices=["protein_aptamer", "rna_denovo", "motif_scaffold", "partial_diffusion"], required=True)
    p.add_argument("--checkpoint", choices=["multi_polymer", "rna_only"], default="multi_polymer")
    p.add_argument("--rna-length", type=int, default=36)
    p.add_argument("--target-chain", type=str, default="")
    p.add_argument("--hotspots", type=str, default="")
    p.add_argument("--contig", type=str, default="")
    p.add_argument("--polymer-chains", type=str, default="")
    p.add_argument("--target-ss", type=str, default="")
    p.add_argument("--target-ss-pairs", type=str, default="")
    p.add_argument("--diffuser-t", type=int, default=50)
    p.add_argument("--partial-t", type=int, default=0)
    p.add_argument("--num-designs", type=int, default=2)
    p.add_argument("--update-seq-t", type=str, default="true")
    p.add_argument("--aa-decode-steps", type=int, default=40)
    p.add_argument("--deterministic", type=str, default="true")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()

    sm = load_gx_struct_math(args.structure_lib)

    t0 = time.time()
    args.out.mkdir(parents=True, exist_ok=True)
    structures_dir = args.out / "structures"
    structures_dir.mkdir(parents=True, exist_ok=True)
    metadata_dir = args.out / "metadata"
    metadata_dir.mkdir(parents=True, exist_ok=True)

    # 1. Verify checkpoint integrity
    ckpt_meta = CHECKPOINTS[args.checkpoint]
    ckpt_path = args.weights_dir / ckpt_meta["filename"]
    if not ckpt_path.is_file():
        raise FileNotFoundError(f"RFDpoly checkpoint absent: {ckpt_path}")
    ckpt_bytes = ckpt_path.stat().st_size
    if ckpt_bytes != ckpt_meta["bytes"]:
        raise ValueError(f"Checkpoint size mismatch: {ckpt_bytes} != {ckpt_meta['bytes']}")
    ckpt_sha = sha256_file(ckpt_path)
    if ckpt_sha != ckpt_meta["sha256"]:
        raise ValueError(f"Checkpoint SHA-256 mismatch: {ckpt_sha} != {ckpt_meta['sha256']}")

    run_inf = args.rfdpoly_repo / "rf_diffusion" / "run_inference.py"
    if not run_inf.is_file():
        raise FileNotFoundError(f"RFDpoly run_inference.py absent: {run_inf}")

    update_seq_t = parse_bool(args.update_seq_t)
    deterministic = parse_bool(args.deterministic)
    spec_doc, spec_chain, spec_hotspots, spec_target_id = load_target_spec(sm, args.target_spec)
    parent_sha = sha256_file(args.structure) if (args.structure is not None and args.structure.is_file()) else None

    # 2. Prepare writable temporary working dir (seeded with IGSO3 schedule cache)
    with tempfile.TemporaryDirectory(prefix="gx-rfdpoly-") as tmp_str:
        tmp_dir = Path(tmp_str)
        sched_dir = tmp_dir / "schedules"
        sched_dir.mkdir(parents=True, exist_ok=True)
        if args.schedule_cache and args.schedule_cache.is_dir():
            for pkl in args.schedule_cache.glob("*.pkl"):
                shutil.copy2(pkl, sched_dir / pkl.name)
        raw_out_dir = tmp_dir / "raw_designs"
        raw_out_dir.mkdir(parents=True, exist_ok=True)

        target_projection = None
        expected_receptor_seq: str | None = None
        mapped_hotspots: list[str] = []
        hotspot_records: list[dict[str, Any]] = []
        input_pdb_for_rfdpoly: Path
        contig_str: str
        poly_list: list[str]
        ss_overrides: list[str] = []
        declared_receptor_chains: list[str] = []
        declared_binder_chains: list[str] = []

        if args.mode == "protein_aptamer":
            if args.structure is None or not args.structure.is_file():
                raise ValueError("mode=protein_aptamer requires --structure pointing to a target PDB/mmCIF")
            parsed_target = sm.parse_structure_file(args.structure)
            req_chain = args.target_chain.strip() or spec_chain
            target_projection = sm.project_chain_for_canonical_model(
                parsed_target,
                target_chain=req_chain or None,
                target_spec=spec_doc,
                model_chain_id="A",
                allow_parent_projection=True,
            )
            norm_pdb = target_projection.write_pdb(tmp_dir / "target_norm.pdb")
            input_pdb_for_rfdpoly = norm_pdb
            expected_receptor_seq = target_projection.observed_sequence
            n_prot = target_projection.observed_length

            # CRITICAL RFDpoly invariant: diffused RNA chain FIRST ('A'), fixed protein receptor LAST ('B') with ,0
            contig_str = f"{args.rna_length} A1-{n_prot},0"
            poly_list = ["rna", "protein"]

            raw_hs: list[Any] = (
                [x.strip() for x in args.hotspots.split(",") if x.strip()]
                if args.hotspots.strip()
                else spec_hotspots
            )
            if raw_hs:
                mapped_hotspots, hotspot_records = target_projection.map_hotspots(
                    raw_hs, output_chain_letter="B"
                )
            if args.target_ss.strip():
                ss_rf = translate_dbn(args.target_ss)
                if len(ss_rf) != args.rna_length:
                    raise ValueError(f"target_ss length ({len(ss_rf)}) must match rna_length ({args.rna_length})")
                ss_overrides.append(f'scaffoldguided.target_ss_string_list=["A1-{args.rna_length}:{ss_rf}"]')

        elif args.mode == "rna_denovo":
            default_dummy = args.rfdpoly_repo / "rf_diffusion" / "test_data" / "DBP035.pdb"
            input_pdb_for_rfdpoly = default_dummy
            contig_str = args.contig.strip() if args.contig.strip() else str(args.rna_length)
            poly_list = (
                [x.strip() for x in args.polymer_chains.split(",") if x.strip()]
                if args.polymer_chains.strip()
                else ["rna"] * len(contig_str.split())
            )
            declared_binder_chains = ["A"]
            if args.target_ss.strip():
                ss_rf = translate_dbn(args.target_ss)
                if ":" in ss_rf:
                    ss_overrides.append(f'scaffoldguided.target_ss_string_list=["{ss_rf}"]')
                else:
                    ss_overrides.append(f"scaffoldguided.target_ss_string={ss_rf}")

        elif args.mode in ("motif_scaffold", "partial_diffusion"):
            if args.structure is None or not args.structure.is_file():
                raise ValueError(f"mode={args.mode} requires --structure pointing to a motif/template PDB/mmCIF")
            input_pdb_for_rfdpoly = convert_to_pdb_via_gemmi(args.structure, tmp_dir / "motif_input.pdb")
            if not args.contig.strip():
                raise ValueError(f"mode={args.mode} requires explicit --contig")
            contig_str = args.contig.strip()
            poly_list = (
                [x.strip() for x in args.polymer_chains.split(",") if x.strip()]
                if args.polymer_chains.strip()
                else ["rna"] * len(contig_str.split())
            )
            if spec_doc is not None:
                roles = sm.target_chain_roles(spec_doc)
                declared_receptor_chains = list(roles["target_chains"])
                declared_binder_chains = list(roles["binder_chains"])
            if args.target_ss.strip():
                ss_rf = translate_dbn(args.target_ss)
                if ":" in ss_rf:
                    ss_overrides.append(f'scaffoldguided.target_ss_string_list=["{ss_rf}"]')
                else:
                    ss_overrides.append(f"scaffoldguided.target_ss_string={ss_rf}")

        if args.target_ss_pairs.strip():
            pairs = [x.strip() for x in args.target_ss_pairs.split(";") if x.strip()]
            ss_overrides.append(f"scaffoldguided.target_ss_pairs={json.dumps(pairs)}")

        # Write raw RFDpoly outputs into tmp_dir/raw_designs so ONLY restored PDBs enter `structures/`
        # and `.trb` auxiliary metadata files are cleanly archived under `metadata/` (`dir:feature_bundle`).
        prefix = raw_out_dir / "design"
        cmd = [
            sys.executable, "-u", "-s", "-B", str(run_inf),
            "--config-name=multi_polymer",
            f"diffuser.T={args.diffuser_t}",
            f"inference.num_designs={args.num_designs}",
            f"inference.design_startnum={args.seed}",
            f"inference.deterministic={'True' if deterministic else 'False'}",
            "inference.cautious=False",
            "inference.save_rna_oneletter=True",
            f"inference.update_seq_t={'True' if update_seq_t else 'False'}",
            f"diffuser.aa_decode_steps={args.aa_decode_steps}",
            f"contigmap.contigs={json.dumps([contig_str])}",
            f"contigmap.polymer_chains={json.dumps(poly_list)}",
            f"inference.input_pdb={input_pdb_for_rfdpoly}",
            f"inference.ckpt_path={ckpt_path}",
            f"inference.output_prefix={prefix}",
            f"hydra.run.dir={tmp_dir / 'hydra'}",
        ]
        if args.mode == "partial_diffusion" or args.partial_t > 0:
            pt = args.partial_t if args.partial_t > 0 else min(20, max(1, args.diffuser_t // 2))
            cmd.append(f"diffuser.partial_T={pt}")
            cmd.append("inference.keep_input_seq_partial=True")
        if mapped_hotspots:
            cmd.append(f"inference.protein_rna_hotspot_res={json.dumps(mapped_hotspots)}")
        cmd.extend(ss_overrides)

        run_env = os.environ.copy()
        run_env.setdefault("DGLBACKEND", "pytorch")
        run_env.setdefault("MPLBACKEND", "Agg")
        run_env["CUBLAS_WORKSPACE_CONFIG"] = ":4096:8"
        run_env.setdefault("CUDA_CACHE_PATH", str(args.out / ".cuda_cache"))

        log_path = args.out / "upstream-run.log"
        with log_path.open("w", encoding="utf-8") as log_fh:
            log_fh.write(f"# CMD: {' '.join(cmd)}\n# CWD: {sched_dir}\n\n")
            log_fh.flush()
            proc = subprocess.run(cmd, cwd=str(sched_dir), env=run_env, stdout=log_fh, stderr=subprocess.STDOUT, text=True)

        if proc.returncode != 0:
            raise RuntimeError(f"RFDpoly upstream inference failed (rc={proc.returncode}); see {log_path}")

        # 3. Restore coordinates (when target_projection applies), separate `.trb` into `metadata/`,
        #    and inspect every finalized structure through shared `gx_struct_math`.
        raw_pdbs = sorted(raw_out_dir.glob("design_*.pdb"))
        if len(raw_pdbs) < args.num_designs:
            raise RuntimeError(f"Expected {args.num_designs} design PDBs, found {len(raw_pdbs)}")

        candidates: list[dict[str, Any]] = []
        for idx, raw_pdb in enumerate(raw_pdbs):
            raw_trb = raw_pdb.with_suffix(".trb")
            trb_rel: str | None = None
            trb_map = None
            if raw_trb.is_file():
                dst_trb = metadata_dir / raw_trb.name
                shutil.copy2(raw_trb, dst_trb)
                trb_rel = str(dst_trb.relative_to(args.out))
                trb_map = load_trb_ref_to_hal(raw_trb)

            final_pdb = structures_dir / raw_pdb.name
            target_chain_map: dict[str, str] = {}
            if target_projection is not None:
                restoration = sm.restore_designed_complex_pdb(
                    raw_pdb,
                    final_pdb,
                    projection=target_projection,
                    raw_receptor_chain="B",
                    raw_binder_chain="A",
                    preferred_binder_chain="A",
                    trb_ref_to_hal=trb_map,
                )
                cand_rec_declared = [restoration["receptor_chain"]]
                cand_bind_declared = [restoration["binder_chain"]]
                target_chain_map = dict(restoration["chain_mapping"]["target_chain_map"])
            else:
                shutil.copy2(raw_pdb, final_pdb)
                cand_rec_declared = list(declared_receptor_chains)
                cand_bind_declared = list(declared_binder_chains)

            parsed = sm.parse_structure_file(final_pdb)
            summary = summarize_parsed_structure(
                sm,
                parsed,
                receptor_chains=cand_rec_declared,
                binder_chains=cand_bind_declared,
            )
            if summary["nan_atoms"] > 0:
                raise RuntimeError(f"Design {final_pdb.name} contains {summary['nan_atoms']} non-finite coordinates")

            rec_ids = summary["receptor_chains"]
            lig_id = summary["binder_chain"]
            if lig_id is None:
                na_chs = [cid for cid, ch in parsed.chains.items() if ch.is_nucleic_acid]
                lig_id = na_chs[0] if na_chs else (sorted(parsed.chains)[0] if parsed.chains else None)

            receptor_ok = None
            if expected_receptor_seq is not None:
                if not rec_ids:
                    raise RuntimeError(f"Design {final_pdb.name} lost target protein chain")
                rec_ch = parsed.chain(rec_ids[0])
                cons = sm.check_receptor_conservation(rec_ch, expected_sequence=expected_receptor_seq)
                receptor_ok = bool(cons["conserved"])
                if not receptor_ok:
                    raise RuntimeError(
                        f"Receptor sequence mutation detected in {final_pdb.name}: {cons['mutation_count']} diffs"
                    )

            lig_ch = parsed.chain(lig_id) if lig_id else None
            primary_rna_seq = lig_ch.sequence if lig_ch is not None else ""
            vrna = viennarna_qc(primary_rna_seq) if (update_seq_t and lig_ch is not None and lig_ch.polymer_type == "rna") else None
            pdb_sha = sha256_file(final_pdb)

            candidates.append({
                "candidate_id": final_pdb.stem,
                "rank_index": idx,
                "structure_path": str(final_pdb.relative_to(args.out)),
                "structure_sha256": pdb_sha,
                "trb_path": trb_rel,
                "binder_chain": lig_id,
                "receptor_chains": rec_ids,
                "target_chain_map": target_chain_map,
                "rna_chain": lig_id,
                "rna_sequence": primary_rna_seq,
                "rna_length": len(primary_rna_seq),
                "receptor_sequence_exact_match": receptor_ok,
                "protein_rna_interface": summary["interface"],
                "viennarna_qc": vrna,
                "chains": summary["chains"],
                "parsed": parsed,
                "atom_count": summary["atom_count"],
                "valid_backbone_fraction": lig_ch.valid_backbone_fraction if lig_ch else None,
                "valid_sidechain_atom_fraction": lig_ch.valid_sidechain_atom_fraction if lig_ch else None,
                "sidechain_completeness": lig_ch.sidechain_completeness if lig_ch else None,
            })

        # Rank: prefer zero cross-interface clashes, higher contacts, lower MFE
        def rank_key(c: dict[str, Any]):
            iface = c.get("protein_rna_interface") or {}
            clashes = int((iface.get("cross_interface_severe_clash_range") or [0])[0])
            contacts = int(iface.get("heavy_atom_pairs_lt_5A") or 0)
            mfe = float((c.get("viennarna_qc") or {}).get("mfe_kcal_mol") or 0.0)
            return (clashes, -contacts, mfe)

        candidates_ranked = sorted(candidates, key=rank_key)
        for rank, c in enumerate(candidates_ranked, start=1):
            c["rank"] = rank

        top = candidates_ranked[0]
        top_pdb = args.out / "top-candidate.pdb"
        shutil.copy2(args.out / top["structure_path"], top_pdb)

        # 4. Emit optional deterministic AF3 & Protenix fold requests from the SAME shared chain manifest
        fold_bundle = build_fold_requests(
            sm,
            name=f"rfdpoly_{top['candidate_id']}",
            parsed=top["parsed"],
            receptor_chains=top["receptor_chains"],
            binder_chains=[top["binder_chain"]] if top["binder_chain"] else [],
            seed=max(1, args.seed or 1),
        )
        fold_files: dict[str, str | None] = {"af3": None, "protenix": None}
        if fold_bundle["af3_request"] is not None:
            (args.out / "af3-request.json").write_text(
                json.dumps(fold_bundle["af3_request"], indent=2) + "\n", encoding="utf-8"
            )
            fold_files["af3"] = "af3-request.json"
        if fold_bundle["protenix_request"] is not None:
            (args.out / "protenix-request.json").write_text(
                json.dumps(fold_bundle["protenix_request"], indent=2) + "\n", encoding="utf-8"
            )
            fold_files["protenix"] = "protenix-request.json"

        elapsed = round(time.time() - t0, 3)
        mfe_vals = [c["viennarna_qc"]["mfe_kcal_mol"] for c in candidates_ranked if c.get("viennarna_qc")]
        contact_vals = [
            c["protein_rna_interface"]["heavy_atom_pairs_lt_5A"]
            for c in candidates_ranked if c.get("protein_rna_interface")
        ]
        target_id = spec_target_id or (args.structure.stem if args.structure is not None else f"rfdpoly-{args.mode}")
        top_chain_mapping: dict[str, Any] = {
            "receptor_chains": top["receptor_chains"],
            "binder_chain": top["binder_chain"],
        }
        if top["target_chain_map"]:
            top_chain_mapping["target_chain_map"] = top["target_chain_map"]

        projection_summary = (
            {
                "source_chain_id": target_projection.source_chain_id,
                "observed_coordinate_residues": target_projection.observed_length,
                "declared_construct_residues": target_projection.declared_length,
                "projected_residues": list(target_projection.projected_residues),
                "hotspot_mapping": hotspot_records,
            }
            if target_projection is not None
            else None
        )

        design_summary = {
            "schema": SCHEMA,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "mode": args.mode,
            "checkpoint": {
                "key": args.checkpoint,
                "filename": ckpt_meta["filename"],
                "sha256": ckpt_sha,
                "bytes": ckpt_bytes,
            },
            "request_sha256": parent_sha or ckpt_sha,
            "target_input_projection": projection_summary,
            "settings": {
                "contig": contig_str,
                "polymer_chains": poly_list,
                "hotspots_output_chain": mapped_hotspots,
                "target_ss": args.target_ss or None,
                "target_ss_pairs": args.target_ss_pairs or None,
                "diffuser_t": args.diffuser_t,
                "partial_t": args.partial_t,
                "num_designs": args.num_designs,
                "update_seq_t": update_seq_t,
                "aa_decode_steps": args.aa_decode_steps,
                "deterministic": deterministic,
                "seed": args.seed,
            },
            "denominators": {
                "designs_requested": args.num_designs,
                "designs_generated": len(candidates_ranked),
                "hotspots_conditioned": len(mapped_hotspots),
                "receptor_observed_residues": target_projection.observed_length if target_projection else None,
                "receptor_declared_residues": target_projection.declared_length if target_projection else None,
                "receptor_mutations": 0 if expected_receptor_seq is not None else None,
            },
            "best": {
                "candidate_id": top["candidate_id"],
                "rna_sequence": top["rna_sequence"],
                "rna_length": top["rna_length"],
                "mfe_kcal_mol": (top.get("viennarna_qc") or {}).get("mfe_kcal_mol"),
                "mfe_structure": (top.get("viennarna_qc") or {}).get("mfe_structure"),
                "protein_rna_contacts_lt_5A": (top.get("protein_rna_interface") or {}).get("heavy_atom_pairs_lt_5A"),
                "cross_interface_severe_clashes": (top.get("protein_rna_interface") or {}).get("cross_interface_severe_clashes"),
                "fold_request_files": {k: v for k, v in fold_files.items() if v is not None} or None,
                "fold_requests": {
                    "chains": fold_bundle["chains"],
                    "af3": fold_files["af3"],
                    "af3_skip_reason": fold_bundle["af3_skip_reason"],
                    "protenix": fold_files["protenix"],
                    "protenix_skip_reason": fold_bundle["protenix_skip_reason"],
                },
            },
            "summary_stats": {
                "best_mfe_kcal_mol": min(mfe_vals) if mfe_vals else None,
                "max_protein_rna_contacts_lt_5A": max(contact_vals) if contact_vals else None,
            },
            "candidates": [{k: v for k, v in c.items() if k != "parsed"} for c in candidates_ranked],
            "elapsed_seconds": elapsed,
            "limitations": (
                "RFDpoly generates RNA/nucleoprotein 3D backbones and optional co-designed RNA sequences; "
                "all candidates should undergo NA-MPNN RNA inverse folding (nampnn-rna-sequence-design@1) "
                "and orthogonal all-atom complex refolding (af3-fold@2 / protenix-v2-fold@1) before wet-lab synthesis."
            ),
        }
        (args.out / "design-summary.json").write_text(json.dumps(design_summary, indent=2) + "\n", encoding="utf-8")

        # 5. Strict Draft 2020-12 `gx.candidate_cohort/4` with full per-member coordinate binding
        cohort_candidates: list[dict[str, Any]] = []
        for c in candidates_ranked:
            scores: list[dict[str, Any]] = []
            raw_meas: dict[str, float | None] = {}
            vrna = c.get("viennarna_qc")
            if vrna:
                scores.append({
                    "metric": "viennarna_mfe",
                    "value": vrna["mfe_kcal_mol"],
                    "unit": "kcal/mol",
                    "capability": "rfdpoly-rna-aptamer-design@1",
                    "higher_is_better": False,
                })
                scores.append({
                    "metric": "viennarna_ensemble_diversity",
                    "value": vrna["mean_bp_distance_ensemble_diversity"],
                    "unit": "1",
                    "capability": "rfdpoly-rna-aptamer-design@1",
                    "higher_is_better": False,
                })
                raw_meas["mfe_kcal_mol"] = float(vrna["mfe_kcal_mol"])
                raw_meas["ensemble_diversity"] = float(vrna["mean_bp_distance_ensemble_diversity"])
            iface = c.get("protein_rna_interface")
            if iface:
                raw_meas["protein_rna_contacts_lt_5A"] = float(iface["heavy_atom_pairs_lt_5A"])
                if iface.get("min_heavy_atom_dist_A") is not None:
                    raw_meas["min_interface_heavy_atom_dist_A"] = float(iface["min_heavy_atom_dist_A"])

            seq_clean = re.sub(r"[^A-Za-z]", "", c["rna_sequence"] or "")
            cm: dict[str, Any] = {
                "receptor_chains": c["receptor_chains"],
                "binder_chain": c["binder_chain"],
            }
            if c["target_chain_map"]:
                cm["target_chain_map"] = c["target_chain_map"]
            cand_entry: dict[str, Any] = {
                "candidate_id": c["candidate_id"],
                "member_id": c["candidate_id"],
                "chemistry": "linear",
                "eval_role": "generation",
                "binder_chain": c["binder_chain"],
                "designed_chains": [c["binder_chain"]] if c["binder_chain"] else [],
                "chain_mapping": cm,
                "structure": {
                    "artifact_ref": c["structure_path"],
                    "format": "pdb",
                    "sha256": c["structure_sha256"],
                    "derived_from_parent": parent_sha is not None,
                    "parent_structure_sha256": parent_sha,
                },
                "provenance_routes": [{
                    "stage": "backbone_generation",
                    "capability": "rfdpoly-rna-aptamer-design@1",
                }],
                "scores": scores,
                "raw_measurements": raw_meas,
            }
            if seq_clean:
                cand_entry["sequence"] = seq_clean
                cand_entry["length"] = len(seq_clean)
                cand_entry["canonical_entity_key"] = seq_clean
            if c.get("valid_backbone_fraction") is not None:
                cand_entry["valid_backbone_fraction"] = c["valid_backbone_fraction"]
            if c.get("valid_sidechain_atom_fraction") is not None:
                cand_entry["valid_sidechain_atom_fraction"] = c["valid_sidechain_atom_fraction"]
            cohort_candidates.append(cand_entry)

        cohort_doc = {
            "schema": COHORT_SCHEMA,
            "cohort_id": f"rfdpoly-{args.mode}-{args.seed}",
            "target_id": target_id,
            "eval_role": "generation",
            "chain_mapping": top_chain_mapping,
            "produced_by": {
                "capability": "rfdpoly-rna-aptamer-design@1",
                "env_id": "gx-rfdpoly",
                "model_identity": {
                    "checkpoint_key": args.checkpoint,
                    "checkpoint_filename": ckpt_meta["filename"],
                    "checkpoint_sha256": ckpt_sha,
                },
                "randomness": {
                    "mode": "deterministic" if deterministic else "seeded",
                    "seed": args.seed,
                },
            },
            "conditioning_applied": {
                "mode": args.mode,
                "contig": contig_str,
                "polymer_chains": poly_list,
                "hotspots_output_chain": mapped_hotspots,
                "hotspot_mapping": hotspot_records,
                "input_parent_projections": list(target_projection.projected_residues) if target_projection else [],
                "target_ss": args.target_ss or None,
                "parent_structure_sha256": parent_sha,
            },
            "denominators": {
                "generated": len(cohort_candidates),
                "distinct_entities": len({c.get("sequence") for c in cohort_candidates if c.get("sequence")}),
                "evaluated": len(cohort_candidates),
                "passed": 0,
                "hotspots_conditioned": len(mapped_hotspots),
            },
            "candidates": cohort_candidates,
            "limitations": design_summary["limitations"],
        }
        (args.out / "candidate-cohort.json").write_text(json.dumps(cohort_doc, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
