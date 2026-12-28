#!/usr/bin/env python3
"""TencentAI4S/IgGM v1.5 Unified Antibody Foundation Model (`iggm-antibody-design@3`).

Uses shared `gx_bio_entity` (>=1.2.0) TargetSpecV2 resolution + strict Draft 2020-12
`gx.candidate_cohort/4` emission verified by `org.gx.bio-verifier@3.1.0`.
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

import gemmi
import gx_bio_entity as gbe

CAPABILITY = "iggm-antibody-design@3"
ENV_ID = "gx-iggm"

WEIGHT_SHA = {
    "IgGM-v1.5.ckpt": "27df6ca22c07b0e8397ebf9fa375c6accf8892d24e29f73332a4c33c63987cf8",
    "esm2_t36_3B_UR50D.pt": "7de8b4082ba15891959ab368b77ce3886697af1efb16d3c9e9e7b0c5d3f07500",
    "igso3_buffer.pth": "7ca1a99c22f7a2770e41c5b310e95c289a2bf1eb27d39a221176dc4332cedbcf",
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_fasta(path: Path) -> dict[str, str]:
    out: dict[str, list[str]] = {}
    cur = None
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith(">"):
            cur = line[1:].split()[0]
            out[cur] = []
        elif cur is not None:
            out[cur].append(line)
    return {k: "".join(v).upper() for k, v in out.items() if v}


def _mask_cdrh3(seq: str) -> str:
    m = re.search(r"(Y[YFC]C[A-Z]{2})([A-Z]{4,24})(WG[QKR]G)", seq)
    if m:
        return seq[:m.start(2)] + ("X" * len(m.group(2))) + seq[m.end(2):]
    if len(seq) > 108:
        return seq[:96] + ("X" * 10) + seq[106:]
    return seq


def build_iggm_cohort_v4(
    *,
    cohort_id: str,
    target_id: str,
    mode: str,
    plm_backbone: str,
    binder_chains: list[str],
    records: list[dict[str, Any]],
    seed: int,
    requested_samples: int | None = None,
    target_chain_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build strict Draft 2020-12 `gx.candidate_cohort/4` via `gx_bio_entity.build_cohort_v4`."""
    stage = "evaluation" if mode == "seq2str" else "generation"
    stage_role = "evaluator" if mode == "seq2str" else "generator"
    v4_inputs: list[dict[str, Any]] = []
    for rec in records:
        cand_id = str(rec["candidate_id"])
        cm: dict[str, Any] = {
            "receptor_chains": ["A"],
            "binder_chains": list(binder_chains),
            "chain_sequences": dict(rec["chain_sequences"]),
            **({"target_chain_map": dict(target_chain_map)} if target_chain_map else {}),
            **({"binder_chain": binder_chains[0]} if len(binder_chains) == 1 else {}),
        }
        scores = []
        raw_meas: dict[str, Any] = {}
        for mkey in ("ranking_confidence", "iptm", "plddt_binder", "plddt_design", "ptm"):
            val = rec.get(mkey)
            if val is not None:
                scores.append({"metric": mkey, "value": float(val), "unit": "1", "capability": CAPABILITY, "higher_is_better": True})
                raw_meas[mkey] = float(val)
        v4_inputs.append({
            "candidate_id": cand_id,
            "chemistry": "linear",
            # Omit scalar sequence & length for paired VH+VL; preserve scalar sequence for single-chain VHH.
            "sequence": None if len(binder_chains) > 1 else str(rec["heavy_sequence"]),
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
                "scores": scores,
                "raw_measurements": raw_meas,
            }],
        })

    req_n = int(requested_samples) if requested_samples is not None else len(records)
    cohort = gbe.build_cohort_v4(
        job_id=cohort_id,
        capability=CAPABILITY,
        stage=stage,
        architecture_family="iggm_v1.5",
        stage_role=stage_role,
        candidates=v4_inputs,
        target_id=target_id,
        env_id=ENV_ID,
        chemistry="linear",
        randomness={"mode": "seeded", "seed": int(seed)},
        require_complete=True,
        chain_mapping={
            "receptor_chains": ["A"],
            "binder_chains": list(binder_chains),
            **({"target_chain_map": dict(target_chain_map)} if target_chain_map else {}),
        },
        denominators={
            "requested_samples": req_n,
            "generated": len(records),
            "missing_predictions": max(0, req_n - len(records)),
        },
        limitations="IgGM ConfidenceHead scores are internal to the IgGM v1.5 trunk; use orthogonal refolding (opendde-v2-cofold-eval, protenix-v2-fold, or af3-fold) to verify generated antibodies.",
    )
    cohort["produced_by"]["mode"] = mode
    cohort["produced_by"]["plm_backbone"] = plm_backbone
    cohort["produced_by"]["checkpoint"] = "IgGM-v1.5.ckpt"
    cohort["produced_by"]["checkpoint_sha256"] = WEIGHT_SHA["IgGM-v1.5.ckpt"]
    cohort["produced_by"]["requires_orthogonal_refolding"] = mode != "seq2str"
    return cohort


def main() -> None:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--structure", required=True)
    ap.add_argument("--antibody-fasta", default="")
    ap.add_argument("--target-spec", default="")
    ap.add_argument("--iggm-code", required=True)
    ap.add_argument("--iggm-weights", required=True)
    ap.add_argument("--mode", default="design", choices=["design", "denovo", "seq2str", "inverse_design", "fr_design", "affinity_maturation"])
    ap.add_argument("--plm-backbone", default="esm_3b", choices=["esm_3b"])
    ap.add_argument("--epitope-residues", default="")
    ap.add_argument("--num-samples", type=int, default=2)
    ap.add_argument("--steps", type=int, default=10)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--precision", default="bf16", choices=["bf16", "fp32"])
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    out_dir = Path(args.out).resolve()
    structs_dir = out_dir / "structures"
    structs_dir.mkdir(parents=True, exist_ok=True)

    code_dir = Path(args.iggm_code).resolve()
    weights_dir = Path(args.iggm_weights).resolve()
    ckpt_path = weights_dir / "IgGM-v1.5.ckpt"
    buf_path = weights_dir / "igso3_buffer.pth"
    plm_file = "esm2_t36_3B_UR50D.pt" if args.plm_backbone == "esm_3b" else "esm_ppi_650m_ab.pth"
    plm_path = weights_dir / plm_file

    for fpath, fname in ((ckpt_path, "IgGM-v1.5.ckpt"), (buf_path, "igso3_buffer.pth"), (plm_path, plm_file)):
        if not fpath.is_file():
            raise SystemExit(f"IgGM weight missing: {fpath}")
        if _sha256_file(fpath) != WEIGHT_SHA[fname]:
            raise SystemExit(f"IgGM weight SHA-256 mismatch for {fname}")

    src_struct = Path(args.structure).resolve()
    spec_doc = json.loads(Path(args.target_spec).read_text(encoding="utf-8")) if (args.target_spec and Path(args.target_spec).is_file()) else {}
    try:
        resolved_spec = gbe.resolve_target_spec_v2(
            src_struct,
            spec_doc,
            epitope_residues_override=args.epitope_residues,
            restrict_to_primary_target_chain=True,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    target_id = resolved_spec["target_id"]
    struct_seqs = resolved_spec["chain_sequences"]
    epitope_list = resolved_spec["epitope_1based_indices"]

    with tempfile.TemporaryDirectory(prefix="gx_iggm_") as td:
        work = Path(td)
        in_pdb = work / f"{re.sub(r'[^A-Za-z0-9_]', '_', target_id)}.pdb"
        st_in = gemmi.read_structure(str(src_struct))
        st_in.write_pdb(str(in_pdb))

        in_fasta = work / "design_input.fasta"
        fasta_map: dict[str, str] = {}
        if args.antibody_fasta and Path(args.antibody_fasta).is_file():
            fasta_map = _parse_fasta(Path(args.antibody_fasta).resolve())
        else:
            if "H" in struct_seqs:
                fasta_map["H"] = struct_seqs["H"]
            if "L" in struct_seqs:
                fasta_map["L"] = struct_seqs["L"]
        if "H" not in fasta_map:
            raise SystemExit("iggm-antibody-design requires a heavy chain (>H in antibody_fasta or chain H in structure)")

        # Resolve antigen chain ID, sequence, and epitope numbering TOGETHER (never pick VL as antigen!).
        ent_targets = resolved_spec["target_chains"]
        ent_binders = set(resolved_spec.get("binder_chains") or ())
        rec_chains_spec = ent_targets or ((spec_doc.get("chain_roles") or {}).get("receptor_chains") if isinstance(spec_doc, dict) else None)
        if isinstance(rec_chains_spec, list) and rec_chains_spec and str(rec_chains_spec[0]) in struct_seqs:
            ag_pdb_chain = str(rec_chains_spec[0])
        else:
            ab_seqs = {s for s in (fasta_map.get("H"), fasta_map.get("L")) if s}
            ag_pdb_chain = next(
                (c for c in struct_seqs if c not in ("H", "L") and c not in ent_binders and struct_seqs[c] not in ab_seqs),
                "",
            )
            if not ag_pdb_chain:
                ag_pdb_chain = next((c for c in struct_seqs if c not in ("H", "L")), next(iter(struct_seqs), ""))
        spec_ag_seq = ""
        for ent in (spec_doc.get("entities") or ()) if isinstance(spec_doc, dict) else ():
            if isinstance(ent, dict) and str(ent.get("role") or "").lower() in ("target", "receptor", "antigen"):
                if (not ag_pdb_chain or str(ent.get("chain") or "") == ag_pdb_chain) and ent.get("sequence"):
                    spec_ag_seq = str(ent["sequence"]).strip().upper()
                    break
        resolved_ag_seq = spec_ag_seq or (struct_seqs.get(ag_pdb_chain, "") if ag_pdb_chain else "")
        if fasta_map.get("A") and resolved_ag_seq and fasta_map["A"].strip().upper() != resolved_ag_seq:
            raise SystemExit(
                f"Conflicting antigen sequence: antibody_fasta >A (len={len(fasta_map['A'])}) disagrees with "
                f"resolved structural/TargetSpec antigen chain {ag_pdb_chain!r} (len={len(resolved_ag_seq)})"
            )
        if not fasta_map.get("A") and resolved_ag_seq:
            fasta_map["A"] = resolved_ag_seq
        expected_ag_seq = resolved_ag_seq or fasta_map.get("A", "")
        target_chain_map = {ag_pdb_chain: "A"} if ag_pdb_chain else {}

        if args.mode in ("design", "inverse_design", "fr_design", "affinity_maturation"):
            if "X" not in fasta_map["H"] and "X" not in fasta_map.get("L", ""):
                fasta_map["H"] = _mask_cdrh3(fasta_map["H"])
        elif args.mode == "seq2str":
            fasta_map["H"] = fasta_map["H"].replace("X", "A")
            if "L" in fasta_map:
                fasta_map["L"] = fasta_map["L"].replace("X", "A")

        fa_lines: list[str] = []
        for ch_key in ("H", "L", "A"):
            if ch_key in fasta_map and fasta_map[ch_key]:
                fa_lines.extend([f">{ch_key}", fasta_map[ch_key]])
        in_fasta.write_text("\n".join(fa_lines) + "\n", encoding="utf-8")

        raw_out = work / "iggm_out"
        raw_out.mkdir()

        if args.mode != "affinity_maturation" and fasta_map.get("A"):
            seqs_list: list[dict[str, Any]] = [
                {"protein": {"id": "H", "sequence": fasta_map["H"]}},
            ]
            if fasta_map.get("L"):
                seqs_list.append({"protein": {"id": "L", "sequence": fasta_map["L"]}})
            ag_entry: dict[str, Any] = {
                "id": "A",
                "sequence": fasta_map["A"],
                "antigen_path": str(in_pdb),
                "antigen_id": ag_pdb_chain,
            }
            if epitope_list:
                ag_entry["antigen_epitope"] = epitope_list
            seqs_list.append({"protein": ag_entry})
            batch_json = work / "iggm_batch.json"
            batch_json.write_text(json.dumps([{
                "name": re.sub(r"[^A-Za-z0-9_]", "_", target_id) or "target",
                "modelSeeds": [int(args.seed) + i for i in range(int(args.num_samples))],
                "sequences": seqs_list,
            }], indent=2), encoding="utf-8")
            cmd = [
                sys.executable, "-B", str(code_dir / "design.py"), args.mode,
                "--version", "v1.5",
                "--ckpt_path", str(ckpt_path),
                "--plm_path", str(plm_path),
                "--igso3_buffer_path", str(buf_path),
                "--json", str(batch_json),
                "--steps", str(args.steps),
                "--num_samples", "1",
                "--precision", args.precision,
                "--no_resume",
                "--output", str(raw_out),
            ]
        else:
            cmd = [
                sys.executable, "-B", str(code_dir / "design.py"), args.mode,
                "--version", "v1.5",
                "--ckpt_path", str(ckpt_path),
                "--plm_path", str(plm_path),
                "--igso3_buffer_path", str(buf_path),
                "--fasta", str(in_fasta),
                "--antigen", str(in_pdb),
                "--steps", str(args.steps),
                "--num_samples", str(args.num_samples),
                "--precision", args.precision,
                "--no_resume",
                "--output", str(raw_out),
            ]
            if epitope_list:
                cmd.extend(["--epitope", *(str(i) for i in epitope_list)])
        if args.plm_backbone == "esm_ppi":
            cmd.append("--use_ppi_pt")
        if args.mode == "affinity_maturation":
            orig_fa = work / "origin.fasta"
            orig_lines = []
            for ch_key in ("H", "L", "A"):
                if ch_key in struct_seqs:
                    orig_lines.extend([f">{ch_key}", struct_seqs[ch_key]])
            orig_fa.write_text("\n".join(orig_lines) + "\n", encoding="utf-8")
            cmd.extend(["--fasta_origin", str(orig_fa)])

        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        res = subprocess.run(cmd, env=env, cwd=str(code_dir), check=False)
        if res.returncode != 0:
            raise SystemExit(f"IgGM inference failed with exit code {res.returncode}")

        pdb_files = sorted(raw_out.rglob("*.pdb"))
        if not pdb_files:
            raise SystemExit("IgGM produced zero output PDB structures")

        def _opt_float(d: dict[str, Any], key: str, ndigits: int = 4) -> float | None:
            raw = d.get(key)
            if raw is None or isinstance(raw, bool):
                return None
            try:
                val = float(raw)
            except (TypeError, ValueError):
                return None
            return round(val, ndigits) if (val == val and abs(val) != float("inf")) else None

        binder_chains = ["H", "L"] if fasta_map.get("L") else ["H"]
        records: list[dict[str, Any]] = []
        for idx, pdb_p in enumerate(pdb_files):
            stem = pdb_p.stem
            conf_p = pdb_p.with_name(f"{stem}_conf.json")
            fa_p = pdb_p.with_suffix(".fasta")
            conf = json.loads(conf_p.read_text(encoding="utf-8")) if conf_p.is_file() else {}
            out_fa = _parse_fasta(fa_p) if fa_p.is_file() else gbe.extract_structure_chain_sequences(pdb_p)
            cand_id = f"iggm_{args.mode}_m{idx}"
            cif_rel = f"structures/{cand_id}.cif"
            cif_dst = out_dir / cif_rel
            st_out = gemmi.read_structure(str(pdb_p))
            st_out.make_mmcif_document().write_file(str(cif_dst))
            out_struct_seqs = gbe.extract_structure_chain_sequences(cif_dst)

            h_seq = out_struct_seqs.get("H") or out_fa.get("H", "")
            l_seq = out_struct_seqs.get("L") or out_fa.get("L", "")
            # Declare antigen sequence strictly from resolved frozen input antigen (NEVER self-echo a mismatched output chain!).
            ag_seq = expected_ag_seq or out_struct_seqs.get("A") or out_fa.get("A", "")
            records.append({
                "candidate_id": cand_id,
                "mode": args.mode,
                "heavy_sequence": h_seq,
                "light_sequence": l_seq,
                "chain_sequences": {"H": h_seq, **({"L": l_seq} if l_seq else {}), **({"A": ag_seq} if ag_seq else {})},
                "structure_rel_path": cif_rel,
                "structure_sha256": _sha256_file(cif_dst),
                "iptm": _opt_float(conf, "iptm"),
                "ptm": _opt_float(conf, "ptm"),
                "plddt_binder": _opt_float(conf, "plddt_binder"),
                "plddt_design": _opt_float(conf, "plddt_design"),
                "ranking_confidence": _opt_float(conf, "ranking_confidence"),
            })

    def _rank_key(c: dict[str, Any]) -> tuple[int, float, float, float]:
        rc = c.get("ranking_confidence")
        ip = c.get("iptm")
        pb = c.get("plddt_binder")
        return (
            0 if rc is not None else 1,
            -(rc if rc is not None else -1.0),
            -(ip if ip is not None else -1.0),
            -(pb if pb is not None else -1.0),
        )

    records.sort(key=_rank_key)
    shutil.copyfile(out_dir / records[0]["structure_rel_path"], out_dir / "top-candidate.cif")

    cohort = build_iggm_cohort_v4(
        cohort_id=f"iggm_{target_id}_{args.mode}",
        target_id=target_id,
        mode=args.mode,
        plm_backbone=args.plm_backbone,
        binder_chains=binder_chains,
        records=records,
        seed=args.seed,
        requested_samples=int(args.num_samples),
        target_chain_map=target_chain_map,
    )
    (out_dir / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")

    top_rec = records[0]
    summary = {
        "schema": "gx.iggm_design_summary/1",
        "capability": CAPABILITY,
        "mode": args.mode,
        "plm_backbone": args.plm_backbone,
        "target_id": target_id,
        "antigen_source_chain": ag_pdb_chain,
        "binder_chains": binder_chains,
        "requested_samples": int(args.num_samples),
        "generated": len(records),
        "missing_predictions_count": max(0, int(args.num_samples) - len(records)),
        "top_candidate_id": top_rec["candidate_id"],
        "best_iptm": top_rec["iptm"],
        "best_plddt_binder": top_rec["plddt_binder"],
        "best_plddt_design": top_rec["plddt_design"],
        "best_ptm": top_rec["ptm"],
        "best_ranking_confidence": top_rec["ranking_confidence"],
        "candidates": records,
        "architecture_family": "iggm_v1.5",
        "requires_orthogonal_refolding": args.mode != "seq2str",
        "elapsed_seconds": round(time.time() - t0, 2),
    }
    (out_dir / "iggm-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
