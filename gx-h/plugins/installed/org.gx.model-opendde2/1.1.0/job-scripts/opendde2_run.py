#!/usr/bin/env python3
"""OpenDDE-v2 1B Biomolecular Foundation Model runner backing two atomic GX capabilities:
  - `opendde-v2-generate@1`: Epitope-conditioned X-masked CDR/VHH/Fab backbone generation (`opendde_v2_co.pt`).
  - `opendde-v2-cofold-eval@1`: Full-sequence antibody-antigen co-folding & interface scoring (`opendde_v2.pt`).

Runs strictly offline (`--use_msa false --use_template false --use_rna_msa false`) with pinned SHA-256 checkpoints,
explicit `same_engine_self_eval` transparency when co-folding upstream OpenDDE candidates, and plural `binder_chains`.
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

WEIGHT_SHA = {
    "opendde_v2_co.pt": "230f9e30e3075ab31d8ccc8fabc27042b78f82d4c58202d435ddd5681c82c27d",
    "opendde_v2.pt": "7befb64c6007abc3c76bad105e9bb9ab44130eab937e82b85d4f65d4662fe492",
}
AA3_TO_1 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V", "MSE": "M",
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract_struct_chains(path: Path) -> dict[str, str]:
    st = gemmi.read_structure(str(path))
    out: dict[str, str] = {}
    for ch in st[0]:
        seq = "".join(AA3_TO_1[r.name] for r in ch if r.het_flag == "A" and r.name in AA3_TO_1)
        if seq:
            out[ch.name] = seq
    return out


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


def _mask_cdrh3_heuristic(seq: str) -> str:
    """Mask CDR-H3 between conserved Cys (Y[YF]C..) and WG[QK]G framework-4 motif with 'X'."""
    m = re.search(r"(Y[YFC]C[A-Z]{2})([A-Z]{4,24})(WG[QKR]G)", seq)
    if m:
        return seq[:m.start(2)] + ("X" * len(m.group(2))) + seq[m.end(2):]
    # Fallback: mask 10 residues near typical CDR-H3 region (residues 95-105)
    if len(seq) > 108:
        return seq[:96] + ("X" * 10) + seq[106:]
    return seq


def _parse_epitope_indices(raw: str, spec_doc: dict[str, Any], struct_path: Path | None = None) -> list[int]:
    if raw and raw.strip():
        vals = [int(tok) for tok in re.findall(r"\d+", raw)]
        return sorted(set(v for v in vals if v >= 1))
    ep = spec_doc.get("epitope_1based_indices")
    if isinstance(ep, list) and ep:
        return sorted(set(int(v) for v in ep if isinstance(v, int) and v >= 1))
    hotspots = spec_doc.get("hotspot_residues")
    if isinstance(hotspots, list) and hotspots and struct_path is not None and struct_path.is_file():
        st_map = gemmi.read_structure(str(struct_path))
        ent_targets = [
            str(e.get("chain")) for e in (spec_doc.get("entities") or ())
            if isinstance(e, dict) and str(e.get("role", "")).lower() in ("target", "receptor") and e.get("chain")
        ]
        primary_ag = ent_targets[0] if ent_targets else None
        author_map: dict[tuple[str, int, str], tuple[int, str, str]] = {}
        label_map: dict[tuple[str, int, str], tuple[int, str, str]] = {}
        for ch in st_map[0]:
            pos = 0
            for res in ch:
                if res.het_flag == "A" and res.name in AA3_TO_1:
                    pos += 1
                    aa3 = res.name
                    aa1 = AA3_TO_1[aa3]
                    author_map[(ch.name, int(res.seqid.num), (res.seqid.icode or "").strip())] = (pos, aa3, aa1)
                    if res.label_seq is not None:
                        label_map[(ch.name, int(res.label_seq), "")] = (pos, aa3, aa1)

        offsets_raw = spec_doc.get("numbering") or spec_doc.get("numbering_offsets") or []

        def _apply_crosswalk(chain: str, from_scheme: str, num: int, to_scheme: str) -> int | None:
            for entry in offsets_raw:
                if not isinstance(entry, dict) or str(entry.get("chain") or "") != chain:
                    continue
                fs = str(entry.get("from_scheme") or "")
                ts = str(entry.get("to_scheme") or "")
                vo = entry.get("valid_over")
                if fs == from_scheme and ts == to_scheme:
                    if isinstance(vo, list) and vo:
                        if not any(isinstance(r, dict) and int(r["start"]) <= num <= int(r["end"]) for r in vo):
                            continue
                    if isinstance(entry.get("explicit_map"), list):
                        for pair in entry["explicit_map"]:
                            if isinstance(pair, dict) and int(pair["from"]) == num:
                                return int(pair["to"])
                    elif entry.get("offset") is not None:
                        return num + int(entry["offset"])
                elif fs == to_scheme and ts == from_scheme:
                    if isinstance(entry.get("explicit_map"), list):
                        for pair in entry["explicit_map"]:
                            if isinstance(pair, dict) and int(pair["to"]) == num:
                                cand = int(pair["from"])
                                if isinstance(vo, list) and vo:
                                    if not any(isinstance(r, dict) and int(r["start"]) <= cand <= int(r["end"]) for r in vo):
                                        continue
                                return cand
                    elif entry.get("offset") is not None:
                        cand = num - int(entry["offset"])
                        if isinstance(vo, list) and vo:
                            if not any(isinstance(r, dict) and int(r["start"]) <= cand <= int(r["end"]) for r in vo):
                                continue
                        return cand
            return None

        mapped: list[int] = []
        for hr in hotspots:
            if not isinstance(hr, dict) or not hr.get("chain") or hr.get("number") is None:
                raise SystemExit(f"Invalid hotspot_residues entry in TargetSpec: {hr!r}")
            ch_name = str(hr["chain"])
            if primary_ag and ch_name != primary_ag:
                continue
            num = int(hr["number"])
            ic = str(hr.get("insertion_code") or "").strip()
            raw_scheme = hr.get("scheme")
            if not raw_scheme:
                if any(
                    res.het_flag == "A" and res.name in AA3_TO_1 and res.label_seq is not None and int(res.seqid.num) != int(res.label_seq)
                    for ch in st_map[0] if ch.name == ch_name for res in ch
                ):
                    raise SystemExit(
                        f"Hotspot residue {ch_name}:{num}{ic} omits 'scheme' although author and label numbering disagree on chain {ch_name}"
                    )
                scheme = "author"
            else:
                scheme = str(raw_scheme).strip().lower()
            hit = None
            if scheme == "author":
                hit = author_map.get((ch_name, num, ic))
            elif scheme == "label":
                if ic:
                    raise SystemExit(f"Label-scheme hotspot cannot carry insertion_code={ic!r} ({ch_name}:{num}{ic})")
                x_auth = _apply_crosswalk(ch_name, "label", num, "author")
                hit_x = author_map.get((ch_name, x_auth, "")) if x_auth is not None else None
                hit_l = label_map.get((ch_name, num, "")) if label_map else None
                if hit_x is not None and hit_l is not None and hit_x[0] != hit_l[0]:
                    raise SystemExit(
                        f"Conflicting label numbering for {ch_name}:{num}: crosswalk gives pos {hit_x[0]} vs coordinate label_seq pos {hit_l[0]}"
                    )
                if hit_x is not None:
                    hit = hit_x
                elif hit_l is not None:
                    hit = hit_l
                else:
                    raise SystemExit(
                        f"Cannot resolve scheme='label' hotspot {ch_name}:{num} without coordinate label_seq or numbering_offsets"
                    )
            elif scheme in ("uniprot", "imgt"):
                x_auth = _apply_crosswalk(ch_name, scheme, num, "author")
                if x_auth is not None:
                    hit = author_map.get((ch_name, x_auth, ic))
                else:
                    x_lbl = _apply_crosswalk(ch_name, scheme, num, "label")
                    if x_lbl is not None and not ic:
                        hit = label_map.get((ch_name, x_lbl, ""))
                    else:
                        raise SystemExit(
                            f"Cannot resolve scheme={scheme!r} hotspot {ch_name}:{num}{ic} without a matching numbering_offsets crosswalk"
                        )
            else:
                raise SystemExit(f"Unsupported hotspot numbering scheme {scheme!r}")
            if hit is None:
                raise SystemExit(
                    f"Hotspot residue {ch_name}:{num}{ic} (scheme={scheme}) not found in structure {struct_path.name}"
                )
            pos, aa3, aa1 = hit
            exp = hr.get("expected_residue")
            if isinstance(exp, str) and exp.strip():
                exp_u = exp.strip().upper()
                if exp_u not in (aa1, aa3):
                    raise SystemExit(
                        f"Hotspot expected_residue mismatch at {ch_name}:{num}{ic} (scheme={scheme}): expected {exp_u}, observed {aa3} ({aa1})"
                    )
            mapped.append(pos)
        if mapped:
            return sorted(set(mapped))
    return []


def _run_opendde_batch(
    code_dir: Path,
    weights_root: Path,
    ckpt_path: Path,
    jobs_json: Path,
    out_raw: Path,
    *,
    num_samples: int,
    steps: int,
    cycles: int,
    dtype: str,
) -> None:
    env = dict(os.environ)
    env["OPENDDE_ROOT_DIR"] = str(weights_root)
    env["OPENDDE_KERNEL"] = "0"
    env["LAYERNORM_TYPE"] = "torch"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    cmd = [
        sys.executable, "-B",
        str(code_dir / "runner" / "batch_inference.py"), "pred",
        "-i", str(jobs_json),
        "-o", str(out_raw),
        "-n", "opendde_v2",
        "--load_checkpoint_path", str(ckpt_path),
        "--dtype", dtype,
        "--use_msa", "false",
        "--use_template", "false",
        "--use_rna_msa", "false",
        "--triatt_kernel", "torch",
        "--trimul_kernel", "torch",
        "--sample", str(num_samples),
        "--step", str(steps),
        "--cycle", str(cycles),
    ]
    res = subprocess.run(cmd, env=env, cwd=str(code_dir), check=False)
    if res.returncode != 0:
        raise SystemExit(f"OpenDDE-v2 inference failed with exit code {res.returncode}")


def _collect_predictions(out_raw: Path, job_name: str, seed: int) -> list[tuple[int, Path, dict[str, Any]]]:
    pred_dir = out_raw / job_name / f"seed_{seed}" / "predictions"
    if not pred_dir.is_dir():
        return []
    found: list[tuple[int, Path, dict[str, Any]]] = []
    for cif in sorted(pred_dir.glob(f"{job_name}_sample_*.cif")):
        m = re.search(r"_sample_(\d+)\.cif$", cif.name)
        sidx = int(m.group(1)) if m else 0
        conf_p = pred_dir / f"{job_name}_summary_confidence_sample_{sidx}.json"
        conf = json.loads(conf_p.read_text(encoding="utf-8")) if conf_p.is_file() else {}
        found.append((sidx, cif, conf))
    return found


def run_generate(args: argparse.Namespace) -> None:
    t0 = time.time()
    out_dir = Path(args.out).resolve()
    structs_dir = out_dir / "structures"
    structs_dir.mkdir(parents=True, exist_ok=True)

    code_dir = Path(args.opendde_code).resolve()
    weights_root = Path(args.opendde_weights).resolve()
    ckpt_name = "opendde_v2_co.pt"
    ckpt_path = weights_root / "checkpoint" / ckpt_name
    got_sha = _sha256_file(ckpt_path)
    if got_sha != WEIGHT_SHA[ckpt_name]:
        raise SystemExit(f"OpenDDE-v2 {ckpt_name} SHA-256 mismatch: {got_sha}")

    spec_doc = json.loads(Path(args.target_spec).read_text(encoding="utf-8")) if (args.target_spec and Path(args.target_spec).is_file()) else {}
    struct_seqs = _extract_struct_chains(Path(args.structure).resolve()) if (args.structure and Path(args.structure).is_file()) else {}
    fasta_seqs = _parse_fasta(Path(args.antibody_fasta).resolve()) if (args.antibody_fasta and Path(args.antibody_fasta).is_file()) else {}
    target_id = str(spec_doc.get("target_id") or (Path(args.structure).stem if args.structure else "antibody_target"))

    # Resolve antigen & masked antibody sequences
    ag_seq = fasta_seqs.get("A", "")
    if not ag_seq:
        ent_targets = [
            str(e.get("chain")) for e in (spec_doc.get("entities") or ())
            if isinstance(e, dict) and str(e.get("role", "")).lower() in ("target", "receptor") and e.get("chain")
        ]
        ag_chains_spec = ent_targets or ((spec_doc.get("chain_roles") or {}).get("receptor_chains") or [])
        ag_ch = args.antigen_chain.strip() or (ag_chains_spec[0] if ag_chains_spec else "")
        if not ag_ch:
            ag_ch = next((c for c in struct_seqs if c not in ("H", "L")), next(iter(struct_seqs), ""))
        ag_seq = struct_seqs.get(ag_ch, "")
    h_seq = fasta_seqs.get("H") or struct_seqs.get("H", "")
    l_seq = fasta_seqs.get("L") or struct_seqs.get("L", "")
    if not ag_seq or not h_seq:
        raise SystemExit("opendde-v2-generate requires antigen sequence (structure/FASTA) and heavy-chain antibody sequence")
    if "X" not in h_seq and "X" not in l_seq:
        h_seq = _mask_cdrh3_heuristic(h_seq)

    struct_resolved = Path(args.structure).resolve() if (args.structure and Path(args.structure).is_file()) else None
    epitope_idx = _parse_epitope_indices(args.epitope_residues, spec_doc, struct_resolved)
    # Trim indices to antigen sequence length
    epitope_idx = [i for i in epitope_idx if 1 <= i <= len(ag_seq)]

    seq_entries: list[dict[str, Any]] = [
        {"proteinChain": {"sequence": ag_seq, "count": 1, "id": ["A"]}},
        {"proteinChain": {"sequence": h_seq, "count": 1, "id": ["H"]}},
    ]
    binder_chains = ["H"]
    if l_seq:
        seq_entries.append({"proteinChain": {"sequence": l_seq, "count": 1, "id": ["L"]}})
        binder_chains.append("L")

    job_name = re.sub(r"[^A-Za-z0-9_]", "_", f"opendde_gen_{target_id}")[:48]
    job_entry: dict[str, Any] = {
        "name": job_name,
        "modelSeeds": [args.seed],
        "sequences": seq_entries,
    }
    if epitope_idx:
        job_entry["distance_constraint"] = {
            "site": [{
                "source": [{"entity": 2}],
                "site": [{"entity": 1, "positions": epitope_idx[:24]}],
                "max_distance": float(args.max_distance_angstrom),
            }]
        }

    with tempfile.TemporaryDirectory(prefix="gx_opendde_gen_") as td:
        work = Path(td)
        in_json = work / "input.json"
        in_json.write_text(json.dumps([job_entry], indent=2), encoding="utf-8")
        raw_out = work / "raw_out"
        _run_opendde_batch(
            code_dir, weights_root, ckpt_path, in_json, raw_out,
            num_samples=args.num_samples, steps=args.steps, cycles=args.cycles, dtype=args.dtype,
        )
        preds = _collect_predictions(raw_out, job_name, args.seed)
        if not preds:
            raise SystemExit("OpenDDE-v2 generate produced no prediction .cif files")

        candidates: list[dict[str, Any]] = []
        for sidx, cif_src, conf in preds:
            cand_id = f"opendde2_gen_s{args.seed}_m{sidx}"
            cif_rel = f"structures/{cand_id}.cif"
            cif_dst = out_dir / cif_rel
            shutil.copyfile(cif_src, cif_dst)
            iptm = float(conf.get("iptm", 0.0))
            ptm = float(conf.get("ptm", 0.0))
            plddt = float(conf.get("plddt", 0.0))
            gpde = float(conf.get("gpde", 0.0))
            rank_score = float(conf.get("ranking_score", 0.0))
            has_clash = bool(conf.get("has_clash", False))
            candidates.append({
                "candidate_id": cand_id,
                "seed": args.seed,
                "sample_index": sidx,
                "sequence": f"{h_seq}:{l_seq}" if l_seq else h_seq,
                "heavy_sequence": h_seq,
                "light_sequence": l_seq,
                "masked_positions_count": h_seq.count("X") + l_seq.count("X"),
                "chain_sequences": {"A": ag_seq, "H": h_seq, **({"L": l_seq} if l_seq else {})},
                "structure_rel_path": cif_rel,
                "structure_sha256": _sha256_file(cif_dst),
                "chain_mapping": {"receptor_chains": ["A"], "binder_chains": binder_chains},
                "architecture_family": "opendde_v2",
                "requires_inverse_folding": True,
                "requires_orthogonal_refolding": True,
                "iptm": round(iptm, 4),
                "ptm": round(ptm, 4),
                "plddt": round(plddt, 2),
                "gpde": round(gpde, 4),
                "ranking_score": round(rank_score, 4),
                "has_clash": has_clash,
                "scores": [
                    {"metric": "iptm", "value": round(iptm, 4), "unit": "1"},
                    {"metric": "plddt", "value": round(plddt, 2), "unit": "1"},
                    {"metric": "ptm", "value": round(ptm, 4), "unit": "1"},
                    {"metric": "ranking_score", "value": round(rank_score, 4), "unit": "1"},
                ],
            })

    candidates.sort(key=lambda c: (c["has_clash"], -c["ranking_score"], -c["iptm"]))
    shutil.copyfile(out_dir / candidates[0]["structure_rel_path"], out_dir / "top-candidate.cif")

    clash_free = sum(1 for c in candidates if not c["has_clash"])
    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": f"opendde2_gen_{target_id}",
        "target_id": target_id,
        "produced_by": {
            "capability": "opendde-v2-generate@2",
            "role": "generator",
            "architecture_family": "opendde_v2",
            "checkpoint": ckpt_name,
            "checkpoint_sha256": got_sha,
        },
        "chain_mapping": {"receptor_chains": ["A"], "binder_chains": binder_chains},
        "scoring_protocol": {
            "chain_mapping": {"receptor_chains": ["A"], "binder_chains": binder_chains},
            "requires_inverse_folding": True,
            "requires_orthogonal_refolding": True,
        },
        "denominators": {
            "generated": len(candidates),
            "clash_free": clash_free,
        },
        "best": {
            "candidate_id": candidates[0]["candidate_id"],
            "iptm": candidates[0]["iptm"],
            "plddt": candidates[0]["plddt"],
            "ranking_score": candidates[0]["ranking_score"],
        },
        "candidates": candidates,
        "limitations": "X-masked residues are emitted as UNK all-atom backbones requiring external inverse folding (e.g. mpnn-sequence-design) and orthogonal non-OpenDDE refolding (protenix-v2-fold, af3-fold, or iggm seq2str).",
    }
    (out_dir / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")

    summary = {
        "schema": "gx.opendde2_generate_summary/1",
        "capability": "opendde-v2-generate@2",
        "role": "generator",
        "architecture_family": "opendde_v2",
        "checkpoint": ckpt_name,
        "checkpoint_sha256": got_sha,
        "target_id": target_id,
        "binder_chains": binder_chains,
        "epitope_positions_used": len(epitope_idx),
        "generated": len(candidates),
        "clash_free": clash_free,
        "top_candidate_id": candidates[0]["candidate_id"],
        "best_iptm": candidates[0]["iptm"],
        "best_plddt": candidates[0]["plddt"],
        "best_ranking_score": candidates[0]["ranking_score"],
        "requires_inverse_folding": True,
        "requires_orthogonal_refolding": True,
        "elapsed_seconds": round(time.time() - t0, 2),
    }
    (out_dir / "opendde2-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


def run_cofold_eval(args: argparse.Namespace) -> None:
    t0 = time.time()
    out_dir = Path(args.out).resolve()
    structs_dir = out_dir / "structures"
    structs_dir.mkdir(parents=True, exist_ok=True)

    code_dir = Path(args.opendde_code).resolve()
    weights_root = Path(args.opendde_weights).resolve()
    ckpt_name = "opendde_v2.pt"
    ckpt_path = weights_root / "checkpoint" / ckpt_name
    got_sha = _sha256_file(ckpt_path)
    if got_sha != WEIGHT_SHA[ckpt_name]:
        raise SystemExit(f"OpenDDE-v2 {ckpt_name} SHA-256 mismatch: {got_sha}")

    struct_seqs = _extract_struct_chains(Path(args.structure).resolve()) if (args.structure and Path(args.structure).is_file()) else {}
    fasta_seqs = _parse_fasta(Path(args.antibody_fasta).resolve()) if (args.antibody_fasta and Path(args.antibody_fasta).is_file()) else {}
    cohort_doc = json.loads(Path(args.candidate_cohort).read_text(encoding="utf-8")) if (args.candidate_cohort and Path(args.candidate_cohort).is_file()) else {}

    upstream_cap = str((cohort_doc.get("produced_by") or {}).get("capability") or "")
    upstream_arch = str((cohort_doc.get("produced_by") or {}).get("architecture_family") or "")
    target_id = str(cohort_doc.get("target_id") or (Path(args.structure).stem if args.structure else "antibody_target"))

    default_ag = fasta_seqs.get("A", "")
    if not default_ag:
        ag_ch = args.antigen_chain.strip() or next((c for c in struct_seqs if c not in ("H", "L")), next(iter(struct_seqs), ""))
        default_ag = struct_seqs.get(ag_ch, "")

    eval_items: list[dict[str, Any]] = []
    if cohort_doc and isinstance(cohort_doc.get("candidates"), list):
        for idx, c in enumerate(cohort_doc["candidates"][: args.max_candidates]):
            h_s = (c.get("heavy_sequence") or "").replace("X", "")
            l_s = (c.get("light_sequence") or "").replace("X", "")
            c_ag = ""
            if isinstance(c.get("chain_sequences"), dict):
                c_ag = next((v for k, v in c["chain_sequences"].items() if k not in ("H", "L") and v), "")
            ag_s = c_ag or default_ag
            if h_s and ag_s:
                cand_arch = str(c.get("architecture_family") or upstream_arch)
                eval_items.append({
                    "candidate_id": str(c.get("candidate_id") or f"cand_{idx+1}"),
                    "ag_seq": ag_s,
                    "h_seq": h_s,
                    "l_seq": l_s,
                    "upstream_capability": upstream_cap,
                    "upstream_architecture": cand_arch,
                    "same_engine_self_eval": (cand_arch == "opendde_v2" or upstream_cap.startswith("opendde-v2-")),
                })
    elif fasta_seqs.get("H") and default_ag:
        eval_items.append({
            "candidate_id": f"{target_id}_fasta",
            "ag_seq": default_ag,
            "h_seq": fasta_seqs["H"].replace("X", ""),
            "l_seq": fasta_seqs.get("L", "").replace("X", ""),
            "upstream_capability": "",
            "upstream_architecture": "external_fasta",
            "same_engine_self_eval": False,
        })
    elif struct_seqs.get("H") and default_ag:
        eval_items.append({
            "candidate_id": f"{target_id}_struct",
            "ag_seq": default_ag,
            "h_seq": struct_seqs["H"],
            "l_seq": struct_seqs.get("L", ""),
            "upstream_capability": "",
            "upstream_architecture": "input_structure",
            "same_engine_self_eval": False,
        })
    if not eval_items:
        raise SystemExit("opendde-v2-cofold-eval found no full-sequence antibody-antigen candidates to co-fold")

    jobs_payload: list[dict[str, Any]] = []
    job_to_item: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(eval_items):
        jname = re.sub(r"[^A-Za-z0-9_]", "_", f"cofold_{idx}_{item['candidate_id']}")[:56]
        seqs_list = [
            {"proteinChain": {"sequence": item["ag_seq"], "count": 1, "id": ["A"]}},
            {"proteinChain": {"sequence": item["h_seq"], "count": 1, "id": ["H"]}},
        ]
        if item["l_seq"]:
            seqs_list.append({"proteinChain": {"sequence": item["l_seq"], "count": 1, "id": ["L"]}})
        jobs_payload.append({"name": jname, "modelSeeds": [args.seed], "sequences": seqs_list})
        job_to_item[jname] = item

    evaluated: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="gx_opendde_cofold_") as td:
        work = Path(td)
        in_json = work / "cofold_jobs.json"
        in_json.write_text(json.dumps(jobs_payload, indent=2), encoding="utf-8")
        raw_out = work / "raw_out"
        _run_opendde_batch(
            code_dir, weights_root, ckpt_path, in_json, raw_out,
            num_samples=1, steps=args.steps, cycles=args.cycles, dtype=args.dtype,
        )
        for jname, item in job_to_item.items():
            preds = _collect_predictions(raw_out, jname, args.seed)
            if not preds:
                continue
            _, cif_src, conf = preds[0]
            cif_rel = f"structures/{jname}.cif"
            cif_dst = out_dir / cif_rel
            shutil.copyfile(cif_src, cif_dst)
            binder_chains = ["H", "L"] if item["l_seq"] else ["H"]
            iptm = float(conf.get("iptm", 0.0))
            ptm = float(conf.get("ptm", 0.0))
            plddt = float(conf.get("plddt", 0.0))
            gpde = float(conf.get("gpde", 0.0))
            rank_score = float(conf.get("ranking_score", 0.0))
            has_clash = bool(conf.get("has_clash", False))
            evaluated.append({
                "candidate_id": item["candidate_id"],
                "sequence": f"{item['h_seq']}:{item['l_seq']}" if item["l_seq"] else item["h_seq"],
                "heavy_sequence": item["h_seq"],
                "light_sequence": item["l_seq"],
                "chain_sequences": {"A": item["ag_seq"], "H": item["h_seq"], **({"L": item["l_seq"]} if item["l_seq"] else {})},
                "structure_rel_path": cif_rel,
                "structure_sha256": _sha256_file(cif_dst),
                "chain_mapping": {"receptor_chains": ["A"], "binder_chains": binder_chains},
                "evaluator_architecture_family": "opendde_v2",
                "upstream_capability": item["upstream_capability"],
                "upstream_architecture": item["upstream_architecture"],
                "same_engine_self_eval": item["same_engine_self_eval"],
                "orthogonal_to_generator": not item["same_engine_self_eval"],
                "iptm": round(iptm, 4),
                "ptm": round(ptm, 4),
                "plddt": round(plddt, 2),
                "gpde": round(gpde, 4),
                "ranking_score": round(rank_score, 4),
                "has_clash": has_clash,
                "scores": [
                    {"metric": "iptm", "value": round(iptm, 4), "unit": "1"},
                    {"metric": "plddt", "value": round(plddt, 2), "unit": "1"},
                    {"metric": "ptm", "value": round(ptm, 4), "unit": "1"},
                    {"metric": "ranking_score", "value": round(rank_score, 4), "unit": "1"},
                ],
            })

    if not evaluated:
        raise SystemExit("OpenDDE-v2 cofold produced zero evaluated structures")

    evaluated.sort(key=lambda c: (c["has_clash"], -c["iptm"], -c["ranking_score"]))
    shutil.copyfile(out_dir / evaluated[0]["structure_rel_path"], out_dir / "top-candidate.cif")
    binder_chains = evaluated[0]["chain_mapping"]["binder_chains"]
    clash_free = sum(1 for c in evaluated if not c["has_clash"])
    self_eval_cnt = sum(1 for c in evaluated if c["same_engine_self_eval"])

    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": f"opendde2_cofold_{target_id}",
        "target_id": target_id,
        "produced_by": {
            "capability": "opendde-v2-cofold-eval@2",
            "role": "evaluator",
            "architecture_family": "opendde_v2",
            "checkpoint": ckpt_name,
            "checkpoint_sha256": got_sha,
        },
        "chain_mapping": {"receptor_chains": ["A"], "binder_chains": binder_chains},
        "scoring_protocol": {
            "chain_mapping": {"receptor_chains": ["A"], "binder_chains": binder_chains},
            "same_engine_self_eval_count": self_eval_cnt,
        },
        "denominators": {
            "evaluated": len(evaluated),
            "clash_free": clash_free,
            "same_engine_self_eval": self_eval_cnt,
        },
        "best": {
            "candidate_id": evaluated[0]["candidate_id"],
            "iptm": evaluated[0]["iptm"],
            "plddt": evaluated[0]["plddt"],
            "ranking_score": evaluated[0]["ranking_score"],
            "same_engine_self_eval": evaluated[0]["same_engine_self_eval"],
        },
        "candidates": evaluated,
        "limitations": "Co-folding confidence (ipTM, pLDDT, pTM, gPDE) is computational evidence only. Candidates with same_engine_self_eval=true share the opendde_v2 architecture with their generator and require independent non-OpenDDE refolding.",
    }
    (out_dir / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")

    summary = {
        "schema": "gx.opendde2_cofold_summary/1",
        "capability": "opendde-v2-cofold-eval@2",
        "role": "evaluator",
        "architecture_family": "opendde_v2",
        "checkpoint": ckpt_name,
        "checkpoint_sha256": got_sha,
        "target_id": target_id,
        "evaluated": len(evaluated),
        "clash_free": clash_free,
        "same_engine_self_eval_count": self_eval_cnt,
        "top_candidate_id": evaluated[0]["candidate_id"],
        "best_iptm": evaluated[0]["iptm"],
        "best_plddt": evaluated[0]["plddt"],
        "best_ranking_score": evaluated[0]["ranking_score"],
        "elapsed_seconds": round(time.time() - t0, 2),
    }
    (out_dir / "opendde2-cofold-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", required=True, choices=["generate", "cofold_eval"])
    ap.add_argument("--structure", default="")
    ap.add_argument("--antibody-fasta", default="")
    ap.add_argument("--target-spec", default="")
    ap.add_argument("--candidate-cohort", default="")
    ap.add_argument("--opendde-code", required=True)
    ap.add_argument("--opendde-weights", required=True)
    ap.add_argument("--antigen-chain", default="")
    ap.add_argument("--epitope-residues", default="")
    ap.add_argument("--max-distance-angstrom", type=float, default=8.0)
    ap.add_argument("--num-samples", type=int, default=2)
    ap.add_argument("--max-candidates", type=int, default=4)
    ap.add_argument("--steps", type=int, default=50)
    ap.add_argument("--cycles", type=int, default=3)
    ap.add_argument("--dtype", default="bf16", choices=["bf16", "fp32"])
    ap.add_argument("--seed", type=int, default=101)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    if args.task == "generate":
        run_generate(args)
    else:
        run_cofold_eval(args)


if __name__ == "__main__":
    main()
