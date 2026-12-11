#!/usr/bin/env python3
"""Offline SSD GPU NA-MPNN RNA sequence inverse folding + ViennaRNA 2D thermodynamic QC.

Runs baker-laboratory/NA-MPNN strictly offline inside SSD GPU environment `gx-rfdpoly`
with SHA-256-verified checkpoints, shared `gx_struct_math` (Gemmi 0.7.5) input/output parsing,
exact per-member backbone coordinate binding in `gx.candidate_cohort/4`, receptor conservation
verification, ViennaRNA 2D scoring, and deterministic AF3/Protenix handoff request generation.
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

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from rfdpoly_common import (  # noqa: E402
    build_fold_requests,
    load_gx_struct_math,
    parse_bool,
    sha256_file,
)

SCHEMA = "gx.nampnn_rna_sequence_design/1"
COHORT_SCHEMA = "gx.candidate_cohort/4"

CHECKPOINTS = {
    "rfdpoly_rna": {
        "filename": "model_v_161_s_10137.pt",
        "sha256": "bef9f2fc63fa2f75bc245d98e36d835372eaee517726b6dbc9aaef6495f917aa",
        "bytes": 27667482,
    },
    "design": {
        "filename": "s_19137.pt",
        "sha256": "5fb12951a0ad3ee44b91f33b7dd19114e755b49eb577d9eb1be71b24b7e49e4c",
        "bytes": 27667482,
    },
    "specificity": {
        "filename": "s_70114.pt",
        "sha256": "dcce4199a4b1dd00c592c1a73f4eeb51642123e2c850fc71e11b7f49c3695965",
        "bytes": 27667482,
    },
}

RNA_DECODE = {"b": "A", "d": "C", "h": "G", "u": "U", "y": "N"}
DNA_DECODE = {"a": "A", "c": "C", "g": "G", "t": "T", "x": "N"}
NA_CHARS = set(RNA_DECODE) | set(DNA_DECODE)
RFDPOLY_TO_DBN = str.maketrans({"5": "(", "3": ")", "f": "[", "t": "]", "b": "{", "e": "}", "i": "<", "j": ">"})
_LEGACY_RNA_RENAMES = {"RA": "A", "RC": "C", "RG": "G", "RU": "U", "ADE": "A", "CYT": "C", "GUA": "G", "URA": "U"}


def normalize_pdb_for_nampnn_via_gemmi(src: Path, dst_pdb: Path) -> Path:
    """Read PDB/mmCIF via Gemmi 0.7.5 and normalize legacy RNA residue names to wwPDB A/C/G/U."""
    import gemmi

    st = gemmi.read_structure(str(src))
    for model in st:
        for chain in model:
            for res in chain:
                mapped = _LEGACY_RNA_RENAMES.get(res.name.strip().upper())
                if mapped:
                    res.name = mapped
    st.write_pdb(str(dst_pdb))
    return dst_pdb


def dbn_base_pairs(dbn: str) -> set[tuple[int, int]]:
    pairs: set[tuple[int, int]] = set()
    for open_ch, close_ch in (("(", ")"), ("[", "]"), ("{", "}"), ("<", ">")):
        stack: list[int] = []
        for idx, ch in enumerate(dbn):
            if ch == open_ch:
                stack.append(idx)
            elif ch == close_ch and stack:
                i = stack.pop()
                pairs.add((i, idx))
    return pairs


def viennarna_score(seq: str, target_ss: str = "") -> dict[str, Any] | None:
    if not seq or not (set(seq) <= {"A", "C", "G", "U"}):
        return None
    import RNA

    fc = RNA.fold_compound(seq)
    mfe_ss, mfe = fc.mfe()
    fc.pf()
    cent_ss, _cent_dist = fc.centroid()
    ens_div = fc.mean_bp_distance()
    res: dict[str, Any] = {
        "sequence": seq,
        "length": len(seq),
        "gc_fraction": round(sum(c in "GC" for c in seq) / len(seq), 4),
        "mfe_kcal_mol": round(float(mfe), 3),
        "mfe_structure": mfe_ss,
        "centroid_structure": cent_ss,
        "mean_bp_distance_ensemble_diversity": round(float(ens_div), 3),
    }
    if target_ss:
        tgt_dbn = target_ss.strip().translate(RFDPOLY_TO_DBN)
        if len(tgt_dbn) == len(seq):
            t_bp = dbn_base_pairs(tgt_dbn)
            p_bp = dbn_base_pairs(mfe_ss)
            inter = len(t_bp & p_bp)
            prec = inter / len(p_bp) if p_bp else (1.0 if not t_bp else 0.0)
            rec = inter / len(t_bp) if t_bp else (1.0 if not p_bp else 0.0)
            f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
            res["target_ss_dbn"] = tgt_dbn
            res["target_ss_bp_f1"] = round(f1, 4)
            res["target_ss_exact_match"] = (mfe_ss == tgt_dbn)
    return res


def parse_header_metrics(hdr: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("id", "T", "seed", "overall_confidence", "seq_rec"):
        m = re.search(rf"\b{key}=([^\s,]+)", hdr)
        if m:
            raw = m.group(1)
            try:
                out[key] = int(raw) if key in ("id", "seed") else float(raw)
            except ValueError:
                out[key] = raw
    return out


def decode_nampnn_chain(chain_seq: str) -> tuple[str, str]:
    chars = set(chain_seq)
    if chars and chars <= set(RNA_DECODE):
        return "rna", "".join(RNA_DECODE[c] for c in chain_seq)
    if chars and chars <= set(DNA_DECODE):
        return "dna", "".join(DNA_DECODE[c] for c in chain_seq)
    if chars and chars <= NA_CHARS:
        return "rna", "".join(RNA_DECODE.get(c, DNA_DECODE.get(c, c)) for c in chain_seq)
    return "protein", chain_seq


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--structure", type=Path, required=True)
    p.add_argument("--structure-lib", type=Path, required=True)
    p.add_argument("--nampnn-repo", type=Path, required=True)
    p.add_argument("--weights-dir", type=Path, required=True)
    p.add_argument("--checkpoint", choices=sorted(CHECKPOINTS), default="rfdpoly_rna")
    p.add_argument("--design-na-only", type=str, default="true")
    p.add_argument("--chains-to-design", type=str, default="")
    p.add_argument("--fixed-residues", type=str, default="")
    p.add_argument("--target-ss", type=str, default="")
    p.add_argument("--num-seqs", type=int, default=8)
    p.add_argument("--num-batches", type=int, default=1)
    p.add_argument("--temperature", type=float, default=0.1)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()

    sm = load_gx_struct_math(args.structure_lib)

    t0 = time.time()
    args.out.mkdir(parents=True, exist_ok=True)

    ckpt_meta = CHECKPOINTS[args.checkpoint]
    ckpt_path = args.weights_dir / ckpt_meta["filename"]
    if not ckpt_path.is_file():
        raise FileNotFoundError(f"NA-MPNN checkpoint absent: {ckpt_path}")
    ckpt_bytes = ckpt_path.stat().st_size
    if ckpt_bytes != ckpt_meta["bytes"]:
        raise ValueError(f"Checkpoint size mismatch: {ckpt_bytes} != {ckpt_meta['bytes']}")
    ckpt_sha = sha256_file(ckpt_path)
    if ckpt_sha != ckpt_meta["sha256"]:
        raise ValueError(f"Checkpoint SHA-256 mismatch: {ckpt_sha} != {ckpt_meta['sha256']}")

    run_script = args.nampnn_repo / "inference" / "run.py"
    if not run_script.is_file():
        raise FileNotFoundError(f"NA-MPNN inference/run.py absent: {run_script}")

    design_na_only = parse_bool(args.design_na_only)
    input_sha = sha256_file(args.structure)

    # Read parent input coordinates through GX's shared `gx_struct_math`
    parent_parsed = sm.parse_structure_file(args.structure)
    parent_chains_ordered = list(parent_parsed.chains.values())
    if not parent_chains_ordered:
        raise ValueError(f"gx_struct_math found no polymer chains in input structure {args.structure}")

    requested_design_chains = [c.strip() for c in re.split(r"[\s,]+", args.chains_to_design.strip()) if c.strip()]
    if requested_design_chains:
        designed_chain_ids = [c for c in requested_design_chains if parent_parsed.chain(c) is not None]
    elif design_na_only:
        designed_chain_ids = [ch.chain_id for ch in parent_chains_ordered if ch.is_nucleic_acid]
    else:
        designed_chain_ids = [ch.chain_id for ch in parent_chains_ordered]
    if not designed_chain_ids:
        raise ValueError(f"No designable chains found in {args.structure} (chains={sorted(parent_parsed.chains)})")
    receptor_chain_ids = [ch.chain_id for ch in parent_chains_ordered if ch.chain_id not in designed_chain_ids]
    primary_designed_chain = designed_chain_ids[0]

    with tempfile.TemporaryDirectory(prefix="gx-nampnn-") as tmp_str:
        tmp_dir = Path(tmp_str)
        norm_pdb = normalize_pdb_for_nampnn_via_gemmi(args.structure, tmp_dir / f"{args.structure.stem}.pdb")
        raw_out = tmp_dir / "raw_out"
        raw_out.mkdir(parents=True, exist_ok=True)

        cmd = [
            sys.executable, "-u", "-s", "-B", str(run_script),
            "--model_type", "na_mpnn",
            "--checkpoint_na_mpnn", str(ckpt_path),
            "--pdb_path", str(norm_pdb),
            "--out_folder", str(raw_out),
            "--design_na_only", "1" if design_na_only else "0",
            "--batch_size", str(args.num_seqs),
            "--number_of_batches", str(args.num_batches),
            "--temperature", str(args.temperature),
            "--seed", str(args.seed),
            "--output_pdbs", "1",
            "--output_sequences", "1",
        ]
        if args.chains_to_design.strip():
            cmd.extend(["--chains_to_design", args.chains_to_design.strip()])
        if args.fixed_residues.strip():
            fixed_clean = " ".join(tok for tok in re.split(r"[\s,]+", args.fixed_residues.strip()) if tok)
            cmd.extend(["--fixed_residues", fixed_clean])

        run_env = os.environ.copy()
        run_env.setdefault("CUDA_CACHE_PATH", str(args.out / ".cuda_cache"))

        log_path = args.out / "upstream-run.log"
        with log_path.open("w", encoding="utf-8") as log_fh:
            log_fh.write(f"# CMD: {' '.join(cmd)}\n\n")
            log_fh.flush()
            proc = subprocess.run(cmd, cwd=str(tmp_dir), env=run_env, stdout=log_fh, stderr=subprocess.STDOUT, text=True)

        if proc.returncode != 0:
            raise RuntimeError(f"NA-MPNN upstream failed (rc={proc.returncode}); see {log_path}")

        fa_files = sorted((raw_out / "seqs").glob("*.fa*"))
        if not fa_files:
            raise RuntimeError(f"NA-MPNN produced no FASTA output under {raw_out / 'seqs'}")
        fa_lines = [ln.strip() for ln in fa_files[0].read_text(encoding="utf-8").splitlines() if ln.strip()]
        if len(fa_lines) < 4:
            raise RuntimeError(f"Unexpected NA-MPNN FASTA line count: {len(fa_lines)}")

        # Copy output backbones into args.out/backbones and index each file through `gx_struct_math`
        bb_out = args.out / "backbones"
        if bb_out.exists():
            shutil.rmtree(bb_out)
        if (raw_out / "backbones").is_dir():
            shutil.copytree(raw_out / "backbones", bb_out)
        else:
            bb_out.mkdir(parents=True, exist_ok=True)

        bb_index: list[dict[str, Any]] = []
        for bb_file in sorted(bb_out.glob("*.pdb")):
            bb_parsed = sm.parse_structure_file(bb_file)
            bb_sha = sha256_file(bb_file)
            # Extract trailing sample integer id if present (e.g. `<stem>_1.pdb`)
            m_id = re.search(r"_(\d+)\.pdb$", bb_file.name)
            file_sample_id = int(m_id.group(1)) if m_id else None
            # Verify fixed receptor conservation against parent coordinates via `gx_struct_math`
            for rec_cid in receptor_chain_ids:
                parent_rec = parent_parsed.chain(rec_cid)
                obs_rec = bb_parsed.chain(rec_cid)
                if parent_rec is not None and obs_rec is not None and design_na_only:
                    cons = sm.check_receptor_conservation(obs_rec, expected_sequence=parent_rec.sequence)
                    if not cons["conserved"]:
                        raise RuntimeError(
                            f"NA-MPNN backbone {bb_file.name} mutated locked chain {rec_cid}: {cons['mutation_count']} diffs"
                        )
            lig_ch = bb_parsed.chain(primary_designed_chain)
            bb_index.append({
                "path": bb_file,
                "rel_path": str(bb_file.relative_to(args.out)),
                "sha256": bb_sha,
                "sample_id": file_sample_id,
                "designed_seq": lig_ch.sequence if lig_ch is not None else "",
                "parsed": bb_parsed,
                "lig_chain": lig_ch,
                "used": False,
            })

        # Parse native record (first entry)
        native_parts = fa_lines[1].split("/")
        native_decoded = [decode_nampnn_chain(part) for part in native_parts]

        candidates: list[dict[str, Any]] = []
        fasta_records: list[str] = []
        for rec_idx in range(2, len(fa_lines), 2):
            hdr = fa_lines[rec_idx]
            raw_seq = fa_lines[rec_idx + 1]
            meta = parse_header_metrics(hdr)
            parts = raw_seq.split("/")
            decoded = [decode_nampnn_chain(part) for part in parts]

            protein_preserved = True
            rna_seqs: list[str] = []
            prot_seqs: list[str] = []
            for (nkind, nseq), (dkind, dseq) in zip(native_decoded, decoded):
                if nkind == "protein":
                    prot_seqs.append(dseq)
                    if design_na_only and dseq != nseq:
                        protein_preserved = False
                elif dkind == "rna":
                    rna_seqs.append(dseq)
                else:
                    rna_seqs.append(dseq)

            if design_na_only and not protein_preserved:
                raise RuntimeError(f"NA-MPNN mutated fixed protein chain in record {hdr}")

            primary_rna = rna_seqs[0] if rna_seqs else ""
            vrna = viennarna_score(primary_rna, args.target_ss)
            seq_id = int(meta.get("id", len(candidates) + 1))
            cid = f"{args.structure.stem}_nampnn_{seq_id}"
            conf = float(meta.get("overall_confidence", 0.0))
            seq_rec = float(meta.get("seq_rec", 0.0))

            # Bind this candidate deterministically to its exact output backbone PDB (by sample_id + sequence check)
            matched_bb = None
            for bb in bb_index:
                if not bb["used"] and bb["sample_id"] == seq_id and bb["designed_seq"] == primary_rna:
                    matched_bb = bb
                    break
            if matched_bb is None:
                for bb in bb_index:
                    if not bb["used"] and bb["designed_seq"] == primary_rna:
                        matched_bb = bb
                        break
            if matched_bb is not None:
                matched_bb["used"] = True

            src_struct = matched_bb["parsed"] if matched_bb is not None else parent_parsed
            lig_ch = matched_bb["lig_chain"] if matched_bb is not None else None
            cand = {
                "candidate_id": cid,
                "sample_id": seq_id,
                "overall_confidence": conf,
                "seq_recovery": seq_rec,
                "rna_sequence": primary_rna,
                "all_rna_sequences": rna_seqs,
                "protein_sequences": prot_seqs,
                "protein_preserved": protein_preserved if prot_seqs else None,
                "viennarna_qc": vrna,
                "backbone_rel_path": matched_bb["rel_path"] if matched_bb is not None else None,
                "backbone_sha256": matched_bb["sha256"] if matched_bb is not None else None,
                "valid_backbone_fraction": lig_ch.valid_backbone_fraction if lig_ch is not None else None,
                "valid_sidechain_atom_fraction": lig_ch.valid_sidechain_atom_fraction if lig_ch is not None else None,
                "sidechain_completeness": lig_ch.sidechain_completeness if lig_ch is not None else None,
                "src_struct": src_struct,
            }
            candidates.append(cand)
            mfe_tag = f" mfe={vrna['mfe_kcal_mol']}" if vrna else ""
            f1_tag = f" ss_f1={vrna['target_ss_bp_f1']}" if (vrna and "target_ss_bp_f1" in vrna) else ""
            fasta_records.append(f">{cid} conf={conf:.4f} seq_rec={seq_rec:.4f}{mfe_tag}{f1_tag}\n{primary_rna}")

        def rank_key(c: dict[str, Any]):
            vrna = c.get("viennarna_qc") or {}
            f1 = float(vrna.get("target_ss_bp_f1", 0.0))
            mfe = float(vrna.get("mfe_kcal_mol", 0.0))
            return (-f1, -c["overall_confidence"], mfe)

        candidates_ranked = sorted(candidates, key=rank_key)
        for r, c in enumerate(candidates_ranked, start=1):
            c["rank"] = r

        fasta_path = args.out / "sequences.fasta"
        fasta_path.write_text("\n".join(fasta_records) + "\n", encoding="utf-8")

        top = candidates_ranked[0]
        # Emit optional deterministic AF3 & Protenix fold requests from the SAME shared chain manifest
        fold_bundle = build_fold_requests(
            sm,
            name=f"nampnn_{top['candidate_id']}",
            parsed=top["src_struct"],
            receptor_chains=receptor_chain_ids,
            binder_chains=designed_chain_ids,
            sequence_overrides={primary_designed_chain: top["rna_sequence"]} if top["rna_sequence"] else None,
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

        mfe_vals = [c["viennarna_qc"]["mfe_kcal_mol"] for c in candidates_ranked if c.get("viennarna_qc")]
        conf_vals = [c["overall_confidence"] for c in candidates_ranked]
        unique_rnas = sorted({c["rna_sequence"] for c in candidates_ranked if c["rna_sequence"]})
        elapsed = round(time.time() - t0, 3)

        limitations_text = (
            "NA-MPNN performs fixed-backbone inverse folding and writes sugar-phosphate backbone-only PDBs "
            "(not all-atom structures); ViennaRNA predicts 2D minimum-free-energy secondary structures without "
            "tertiary or protein-binding energetics. Candidates must undergo orthogonal 3D complex refolding "
            "(af3-fold@2 / protenix-v2-fold@1) before experimental synthesis."
        )

        qc_doc = {
            "schema": SCHEMA,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "checkpoint": {
                "key": args.checkpoint,
                "filename": ckpt_meta["filename"],
                "sha256": ckpt_sha,
                "bytes": ckpt_bytes,
            },
            "request_sha256": input_sha,
            "chain_mapping": {
                "receptor_chains": receptor_chain_ids,
                "binder_chain": primary_designed_chain,
            },
            "settings": {
                "design_na_only": design_na_only,
                "chains_to_design": args.chains_to_design or None,
                "fixed_residues": args.fixed_residues or None,
                "target_ss": args.target_ss or None,
                "num_seqs": args.num_seqs,
                "num_batches": args.num_batches,
                "temperature": args.temperature,
                "seed": args.seed,
            },
            "denominators": {
                "sequences_requested": args.num_seqs * args.num_batches,
                "sequences_generated": len(candidates_ranked),
                "unique_rna_sequences": len(unique_rnas),
            },
            "best": {
                "candidate_id": top["candidate_id"],
                "rna_sequence": top["rna_sequence"],
                "overall_confidence": top["overall_confidence"],
                "mfe_kcal_mol": (top.get("viennarna_qc") or {}).get("mfe_kcal_mol"),
                "mfe_structure": (top.get("viennarna_qc") or {}).get("mfe_structure"),
                "target_ss_bp_f1": (top.get("viennarna_qc") or {}).get("target_ss_bp_f1"),
                "target_ss_exact_match": (top.get("viennarna_qc") or {}).get("target_ss_exact_match"),
                "backbone_file": top.get("backbone_rel_path"),
                "backbone_sha256": top.get("backbone_sha256"),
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
                "max_overall_confidence": max(conf_vals) if conf_vals else None,
                "best_mfe_kcal_mol": min(mfe_vals) if mfe_vals else None,
            },
            "candidates": [{k: v for k, v in c.items() if k != "src_struct"} for c in candidates_ranked],
            "elapsed_seconds": elapsed,
            "limitations": limitations_text,
        }
        (args.out / "rna-qc.json").write_text(json.dumps(qc_doc, indent=2) + "\n", encoding="utf-8")

        # Strict Draft 2020-12 `gx.candidate_cohort/4` with exact per-member backbone binding
        cohort_candidates: list[dict[str, Any]] = []
        for c in candidates_ranked:
            scores: list[dict[str, Any]] = [
                {
                    "metric": "nampnn_overall_confidence",
                    "value": c["overall_confidence"],
                    "unit": "1",
                    "capability": "nampnn-rna-sequence-design@1",
                    "higher_is_better": True,
                },
                {
                    "metric": "nampnn_seq_recovery",
                    "value": c["seq_recovery"],
                    "unit": "1",
                    "capability": "nampnn-rna-sequence-design@1",
                    "higher_is_better": True,
                },
            ]
            raw_meas: dict[str, float | None] = {
                "overall_confidence": float(c["overall_confidence"]),
                "seq_recovery": float(c["seq_recovery"]),
            }
            vrna = c.get("viennarna_qc")
            if vrna:
                scores.append({
                    "metric": "viennarna_mfe",
                    "value": vrna["mfe_kcal_mol"],
                    "unit": "kcal/mol",
                    "capability": "nampnn-rna-sequence-design@1",
                    "higher_is_better": False,
                })
                raw_meas["mfe_kcal_mol"] = float(vrna["mfe_kcal_mol"])
                raw_meas["ensemble_diversity"] = float(vrna["mean_bp_distance_ensemble_diversity"])
                if "target_ss_bp_f1" in vrna:
                    raw_meas["target_ss_bp_f1"] = float(vrna["target_ss_bp_f1"])

            seq_clean = re.sub(r"[^A-Za-z]", "", c["rna_sequence"] or "")
            cand_entry: dict[str, Any] = {
                "candidate_id": c["candidate_id"],
                "member_id": c["candidate_id"],
                "chemistry": "linear",
                "eval_role": "sequence_design",
                "binder_chain": primary_designed_chain,
                "designed_chains": list(designed_chain_ids),
                "chain_mapping": {
                    "receptor_chains": receptor_chain_ids,
                    "binder_chain": primary_designed_chain,
                },
                "provenance_routes": [{
                    "stage": "sequence_design",
                    "capability": "nampnn-rna-sequence-design@1",
                }],
                "scores": scores,
                "raw_measurements": raw_meas,
            }
            if seq_clean:
                cand_entry["sequence"] = seq_clean
                cand_entry["length"] = len(seq_clean)
                cand_entry["canonical_entity_key"] = seq_clean
            if c.get("backbone_rel_path") and c.get("backbone_sha256"):
                cand_entry["structure"] = {
                    "artifact_ref": c["backbone_rel_path"],
                    "format": "pdb",
                    "sha256": c["backbone_sha256"],
                    "derived_from_parent": True,
                    "parent_structure_sha256": input_sha,
                }
            if c.get("valid_backbone_fraction") is not None:
                cand_entry["valid_backbone_fraction"] = c["valid_backbone_fraction"]
            if c.get("valid_sidechain_atom_fraction") is not None:
                cand_entry["valid_sidechain_atom_fraction"] = c["valid_sidechain_atom_fraction"]
            cohort_candidates.append(cand_entry)

        cohort_doc = {
            "schema": COHORT_SCHEMA,
            "cohort_id": f"nampnn-{args.structure.stem}-{args.seed}",
            "target_id": args.structure.stem,
            "eval_role": "sequence_design",
            "chain_mapping": {
                "receptor_chains": receptor_chain_ids,
                "binder_chain": primary_designed_chain,
            },
            "produced_by": {
                "capability": "nampnn-rna-sequence-design@1",
                "env_id": "gx-rfdpoly",
                "model_identity": {
                    "checkpoint_key": args.checkpoint,
                    "checkpoint_filename": ckpt_meta["filename"],
                    "checkpoint_sha256": ckpt_sha,
                },
                "randomness": {
                    "mode": "seeded",
                    "seed": args.seed,
                },
            },
            "denominators": {
                "generated": len(cohort_candidates),
                "distinct_entities": len(unique_rnas),
                "evaluated": len(cohort_candidates),
                "passed": 0,
            },
            "candidates": cohort_candidates,
            "limitations": limitations_text,
        }
        (args.out / "candidate-cohort.json").write_text(json.dumps(cohort_doc, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
