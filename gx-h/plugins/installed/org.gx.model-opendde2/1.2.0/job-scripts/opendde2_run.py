#!/usr/bin/env python3
"""OpenDDE-v2 1B Biomolecular Foundation Model runner backing two atomic GX capabilities:
  - `opendde-v2-generate@3`: Epitope-conditioned X-masked CDR/VHH/Fab backbone generation (`opendde_v2_co.pt`).
  - `opendde-v2-cofold-eval@3`: Full-sequence antibody-antigen co-folding & interface scoring (`opendde_v2.pt`).

Uses shared `gx_bio_entity` (>=1.2.0) TargetSpecV2 resolution + strict Draft 2020-12 `gx.candidate_cohort/4`
emission + V4 structured cohort handoff reader (supporting chain-ID remapping & lineage propagation),
verified by `org.gx.bio-verifier@3.1.0`.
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
from typing import Any, Mapping

import gx_bio_entity as gbe

CAPABILITY_GENERATE = "opendde-v2-generate@3"
CAPABILITY_COFOLD = "opendde-v2-cofold-eval@3"
ENV_ID = "gx-opendde2"

WEIGHT_SHA = {
    "opendde_v2_co.pt": "230f9e30e3075ab31d8ccc8fabc27042b78f82d4c58202d435ddd5681c82c27d",
    "opendde_v2.pt": "7befb64c6007abc3c76bad105e9bb9ab44130eab937e82b85d4f65d4662fe492",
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


def _mask_cdrh3_heuristic(seq: str) -> str:
    """Mask CDR-H3 between conserved Cys (Y[YF]C..) and WG[QK]G framework-4 motif with 'X'."""
    m = re.search(r"(Y[YFC]C[A-Z]{2})([A-Z]{4,24})(WG[QKR]G)", seq)
    if m:
        return seq[:m.start(2)] + ("X" * len(m.group(2))) + seq[m.end(2):]
    if len(seq) > 108:
        return seq[:96] + ("X" * 10) + seq[106:]
    return seq


def extract_cofold_candidates_from_cohort(
    cohort_doc: Mapping[str, Any],
    *,
    default_ag: str = "",
    max_candidates: int = 4,
) -> list[dict[str, Any]]:
    """Extract co-fold evaluation candidates from a strict `gx.candidate_cohort/4` document.

    Supports:
      - V4 structured `chain_mapping` (`binder_chains`, `receptor_chains`, `chain_sequences`)
        with arbitrary chain IDs (e.g. `B/A/C` remapped to OpenDDE's `H/L/A`).
      - V4 `lineage_chain` and `produced_by.model_identity` provenance extraction.
      - Backward-compatible fallback to legacy flat `heavy_sequence` / `light_sequence` fields.
    """
    if not isinstance(cohort_doc, Mapping) or not isinstance(cohort_doc.get("candidates"), list):
        return []
    produced_by = cohort_doc.get("produced_by") if isinstance(cohort_doc.get("produced_by"), Mapping) else {}
    model_id = produced_by.get("model_identity") if isinstance(produced_by.get("model_identity"), Mapping) else {}
    top_cm = cohort_doc.get("chain_mapping") if isinstance(cohort_doc.get("chain_mapping"), Mapping) else {}
    top_lineage = cohort_doc.get("lineage_chain") if isinstance(cohort_doc.get("lineage_chain"), list) else []

    upstream_cap = str(produced_by.get("capability") or model_id.get("capability") or "")
    upstream_arch = str(
        produced_by.get("architecture_family")
        or model_id.get("architecture_family")
        or (top_lineage[-1].get("architecture_family") if top_lineage and isinstance(top_lineage[-1], Mapping) else "")
        or ""
    )

    items: list[dict[str, Any]] = []
    for idx, c in enumerate(cohort_doc["candidates"][:max_candidates]):
        if not isinstance(c, Mapping):
            continue
        # Use ONE shared chain-mapping merger from gx_bio_entity (identical to /4 verifier!)
        # so cohort-inherited chain_sequences (e.g. Light chain L) are NEVER silently discarded.
        first_member = (c.get("conformer_members") or [None])[0] if isinstance(c.get("conformer_members"), list) and c.get("conformer_members") else None
        resolved_cm = gbe.resolve_cohort_member_chain_mapping(cohort_doc, c, first_member)
        cseqs = dict(resolved_cm["chain_sequences"])
        binder_ids = list(resolved_cm["binder_chains"])
        rec_ids = list(resolved_cm["receptor_chains"])

        h_s = ""
        l_s = ""
        ag_s = ""
        source_chain_map: dict[str, str] = {}

        if binder_ids and cseqs:
            h_cid = binder_ids[0]
            h_s = cseqs.get(h_cid, "").replace("X", "")
            source_chain_map["H"] = h_cid
            if len(binder_ids) >= 2:
                l_cid = binder_ids[1]
                l_s = cseqs.get(l_cid, "").replace("X", "")
                source_chain_map["L"] = l_cid
                if not l_s:
                    raise ValueError(
                        f"Candidate {c.get('candidate_id')!r} declares paired binder_chains={binder_ids} "
                        f"but resolved sequence for light chain {l_cid!r} is missing"
                    )
        if rec_ids and cseqs:
            for rcid in rec_ids:
                if cseqs.get(rcid):
                    ag_s = cseqs[rcid].replace("X", "")
                    source_chain_map["A"] = rcid
                    break

        # Legacy flat-field fallback (for older cohorts or single-chain cohorts)
        if not h_s:
            h_s = str(c.get("heavy_sequence") or "").replace("X", "").strip().upper()
            if not h_s and isinstance(c.get("sequence"), str) and c["sequence"].strip():
                h_s = c["sequence"].replace("X", "").strip().upper()
        if not l_s:
            l_s = str(c.get("light_sequence") or "").replace("X", "").strip().upper()
        if not ag_s:
            if cseqs:
                binder_set = set(binder_ids) | {"H", "L"}
                ag_s = next((v.replace("X", "") for k, v in cseqs.items() if k not in binder_set and v), "")
            ag_s = ag_s or default_ag

        if not (h_s and ag_s):
            continue

        cand_lineage = c.get("lineage_chain") if isinstance(c.get("lineage_chain"), list) else top_lineage
        lineage_archs = [
            str(step.get("architecture_family") or "")
            for step in cand_lineage
            if isinstance(step, Mapping) and step.get("architecture_family")
        ]
        cand_arch = str(c.get("architecture_family") or (lineage_archs[-1] if lineage_archs else "") or upstream_arch)
        same_engine = (
            cand_arch == "opendde_v2"
            or "opendde_v2" in lineage_archs
            or upstream_cap.startswith("opendde-v2-")
        )
        items.append({
            "candidate_id": str(c.get("candidate_id") or f"cand_{idx+1}"),
            "ag_seq": ag_s,
            "h_seq": h_s,
            "l_seq": l_s,
            "source_chain_map": source_chain_map,
            "upstream_capability": upstream_cap,
            "upstream_architecture": cand_arch,
            "parent_lineage_chain": [dict(s) for s in cand_lineage if isinstance(s, Mapping)],
            "same_engine_self_eval": same_engine,
        })
    return items


def build_opendde_cohort_v4(
    *,
    capability: str,
    cohort_id: str,
    target_id: str,
    stage: str,
    stage_role: str,
    records: list[dict[str, Any]],
    binder_chains: list[str],
    ckpt_name: str,
    ckpt_sha: str,
    seed: int,
    denominators: dict[str, Any],
    limitations: str,
    parent_lineage_chain: list[dict[str, Any]] | None = None,
    extra_produced_by: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build strict Draft 2020-12 `gx.candidate_cohort/4` via `gx_bio_entity.build_cohort_v4`."""
    v4_inputs: list[dict[str, Any]] = []
    for rec in records:
        cand_id = str(rec["candidate_id"])
        rec_binders = list(rec["binder_chains"])
        cm = {
            "receptor_chains": ["A"],
            "binder_chains": rec_binders,
            "chain_sequences": dict(rec["chain_sequences"]),
            **({"source_chain_map": dict(rec["source_chain_map"])} if rec.get("source_chain_map") else {}),
            **({"binder_chain": rec_binders[0]} if len(rec_binders) == 1 else {}),
        }
        scores = []
        raw_meas: dict[str, Any] = {}
        for mkey, hib in (
            ("iptm", True),
            ("plddt", True),
            ("ptm", True),
            ("ranking_score", True),
            ("gpde", False),
        ):
            val = rec.get(mkey)
            if val is not None:
                scores.append({"metric": mkey, "value": float(val), "unit": "1", "capability": capability, "higher_is_better": hib})
                raw_meas[mkey] = float(val)
        v4_inputs.append({
            "candidate_id": cand_id,
            "chemistry": "linear",
            # Omit scalar sequence & length for multi-chain VH+VL; preserve scalar sequence for single-chain VHH.
            "sequence": None if len(rec_binders) > 1 else str(rec["heavy_sequence"]),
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

    cohort = gbe.build_cohort_v4(
        job_id=cohort_id,
        capability=capability,
        stage=stage,
        architecture_family="opendde_v2",
        stage_role=stage_role,
        candidates=v4_inputs,
        target_id=target_id,
        env_id=ENV_ID,
        chemistry="linear",
        randomness={"mode": "seeded", "seed": int(seed)},
        parent_lineage_chain=parent_lineage_chain or (),
        require_complete=True,
        chain_mapping={"receptor_chains": ["A"], "binder_chains": list(binder_chains)},
        denominators=denominators,
        limitations=limitations,
    )
    cohort["produced_by"]["checkpoint"] = ckpt_name
    cohort["produced_by"]["checkpoint_sha256"] = ckpt_sha
    if extra_produced_by:
        cohort["produced_by"].update(extra_produced_by)
    return cohort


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


def _opt_float(conf: Mapping[str, Any], key: str, ndigits: int = 4) -> float | None:
    raw = conf.get(key)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return round(val, ndigits) if (val == val and abs(val) != float("inf")) else None


def _opt_bool(conf: Mapping[str, Any], key: str) -> bool | None:
    raw = conf.get(key)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and raw in (0, 1):
        return bool(raw)
    return None


def _best_opt(records: list[dict[str, Any]], key: str) -> float | None:
    vals = [c[key] for c in records if c.get(key) is not None]
    return max(vals) if vals else None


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
    struct_resolved = Path(args.structure).resolve() if (args.structure and Path(args.structure).is_file()) else None
    fasta_seqs = _parse_fasta(Path(args.antibody_fasta).resolve()) if (args.antibody_fasta and Path(args.antibody_fasta).is_file()) else {}

    if struct_resolved is not None:
        try:
            resolved_spec = gbe.resolve_target_spec_v2(
                struct_resolved,
                spec_doc,
                epitope_residues_override=args.epitope_residues,
                restrict_to_primary_target_chain=True,
            )
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        struct_seqs = resolved_spec["chain_sequences"]
        target_id = resolved_spec["target_id"]
        epitope_idx = resolved_spec["epitope_1based_indices"]
        ent_targets = resolved_spec["target_chains"]
    else:
        struct_seqs = {}
        target_id = str(spec_doc.get("target_id") or "antibody_target")
        epitope_idx = (
            sorted(set(int(v) for v in re.findall(r"\d+", args.epitope_residues) if int(v) >= 1))
            if args.epitope_residues.strip()
            else [int(v) for v in (spec_doc.get("epitope_1based_indices") or []) if isinstance(v, int) and v >= 1]
        )
        ent_targets = [
            str(e.get("chain")) for e in (spec_doc.get("entities") or ())
            if isinstance(e, dict) and str(e.get("role", "")).lower() in ("target", "receptor") and e.get("chain")
        ]

    ag_seq = fasta_seqs.get("A", "")
    if not ag_seq:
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

        records: list[dict[str, Any]] = []
        for sidx, cif_src, conf in preds:
            cand_id = f"opendde2_gen_s{args.seed}_m{sidx}"
            cif_rel = f"structures/{cand_id}.cif"
            cif_dst = out_dir / cif_rel
            shutil.copyfile(cif_src, cif_dst)
            out_seqs = gbe.extract_structure_chain_sequences(cif_dst)
            records.append({
                "candidate_id": cand_id,
                "seed": args.seed,
                "sample_index": sidx,
                "heavy_sequence": out_seqs.get("H", h_seq),
                "light_sequence": out_seqs.get("L", l_seq) if l_seq else "",
                "masked_positions_count": h_seq.count("X") + l_seq.count("X"),
                "binder_chains": list(binder_chains),
                "chain_sequences": {
                    "A": ag_seq,
                    "H": out_seqs.get("H", h_seq),
                    **({"L": out_seqs.get("L", l_seq)} if l_seq else {}),
                },
                "structure_rel_path": cif_rel,
                "structure_sha256": _sha256_file(cif_dst),
                "iptm": _opt_float(conf, "iptm", 4),
                "ptm": _opt_float(conf, "ptm", 4),
                "plddt": _opt_float(conf, "plddt", 2),
                "gpde": _opt_float(conf, "gpde", 4),
                "ranking_score": _opt_float(conf, "ranking_score", 4),
                "has_clash": _opt_bool(conf, "has_clash"),
            })

    records.sort(key=lambda c: (0 if c["has_clash"] is False else (1 if c["has_clash"] is None else 2), -(c["ranking_score"] if c["ranking_score"] is not None else -1.0), -(c["iptm"] if c["iptm"] is not None else -1.0)))
    shutil.copyfile(out_dir / records[0]["structure_rel_path"], out_dir / "top-candidate.cif")
    clash_free = sum(1 for c in records if c["has_clash"] is False)
    clash_assessed = sum(1 for c in records if c["has_clash"] is not None)
    missing_gen = max(0, int(args.num_samples) - len(records))

    cohort = build_opendde_cohort_v4(
        capability=CAPABILITY_GENERATE,
        cohort_id=f"opendde2_gen_{target_id}",
        target_id=target_id,
        stage="generation",
        stage_role="generation",
        records=records,
        binder_chains=binder_chains,
        ckpt_name=ckpt_name,
        ckpt_sha=got_sha,
        seed=args.seed,
        denominators={
            "requested_samples": int(args.num_samples),
            "generated": len(records),
            "missing_predictions": missing_gen,
            "clash_assessed": clash_assessed,
            "clash_free": clash_free,
        },
        limitations="X-masked residues are emitted as UNK all-atom backbones requiring external inverse folding (e.g. mpnn-sequence-design) and orthogonal non-OpenDDE refolding (protenix-v2-fold, af3-fold, or iggm seq2str).",
        extra_produced_by={"requires_inverse_folding": True, "requires_orthogonal_refolding": True},
    )
    (out_dir / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")

    summary = {
        "schema": "gx.opendde2_generate_summary/1",
        "capability": CAPABILITY_GENERATE,
        "role": "generator",
        "architecture_family": "opendde_v2",
        "checkpoint": ckpt_name,
        "checkpoint_sha256": got_sha,
        "target_id": target_id,
        "binder_chains": binder_chains,
        "epitope_positions_used": len(epitope_idx),
        "requested_samples": int(args.num_samples),
        "generated": len(records),
        "missing_predictions_count": missing_gen,
        "clash_assessed": clash_assessed,
        "clash_free": clash_free,
        "top_candidate_id": records[0]["candidate_id"],
        "best_iptm": _best_opt(records, "iptm"),
        "best_plddt": _best_opt(records, "plddt"),
        "best_ranking_score": _best_opt(records, "ranking_score"),
        "candidates": records,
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

    struct_seqs = gbe.extract_structure_chain_sequences(Path(args.structure).resolve()) if (args.structure and Path(args.structure).is_file()) else {}
    fasta_seqs = _parse_fasta(Path(args.antibody_fasta).resolve()) if (args.antibody_fasta and Path(args.antibody_fasta).is_file()) else {}
    cohort_doc = json.loads(Path(args.candidate_cohort).read_text(encoding="utf-8")) if (args.candidate_cohort and Path(args.candidate_cohort).is_file()) else {}

    target_id = str(cohort_doc.get("target_id") or (Path(args.structure).stem if args.structure else "antibody_target"))
    default_ag = fasta_seqs.get("A", "")
    if not default_ag:
        ag_ch = args.antigen_chain.strip() or next((c for c in struct_seqs if c not in ("H", "L")), next(iter(struct_seqs), ""))
        default_ag = struct_seqs.get(ag_ch, "")

    eval_items: list[dict[str, Any]] = []
    if cohort_doc and isinstance(cohort_doc.get("candidates"), list):
        eval_items = extract_cofold_candidates_from_cohort(
            cohort_doc, default_ag=default_ag, max_candidates=args.max_candidates
        )
    elif fasta_seqs.get("H") and default_ag:
        eval_items.append({
            "candidate_id": f"{target_id}_fasta",
            "ag_seq": default_ag,
            "h_seq": fasta_seqs["H"].replace("X", ""),
            "l_seq": fasta_seqs.get("L", "").replace("X", ""),
            "source_chain_map": {},
            "upstream_capability": "",
            "upstream_architecture": "external_fasta",
            "parent_lineage_chain": [],
            "same_engine_self_eval": False,
        })
    elif struct_seqs.get("H") and default_ag:
        eval_items.append({
            "candidate_id": f"{target_id}_struct",
            "ag_seq": default_ag,
            "h_seq": struct_seqs["H"],
            "l_seq": struct_seqs.get("L", ""),
            "source_chain_map": {},
            "upstream_capability": "",
            "upstream_architecture": "input_structure",
            "parent_lineage_chain": [],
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
        missing_candidates: list[str] = []
        for jname, item in job_to_item.items():
            preds = _collect_predictions(raw_out, jname, args.seed)
            if not preds:
                missing_candidates.append(item["candidate_id"])
                continue
            _, cif_src, conf = preds[0]
            cif_rel = f"structures/{jname}.cif"
            cif_dst = out_dir / cif_rel
            shutil.copyfile(cif_src, cif_dst)
            binder_chains = ["H", "L"] if item["l_seq"] else ["H"]
            evaluated.append({
                "candidate_id": item["candidate_id"],
                "heavy_sequence": item["h_seq"],
                "light_sequence": item["l_seq"],
                "binder_chains": binder_chains,
                "source_chain_map": item.get("source_chain_map") or {},
                "chain_sequences": {"A": item["ag_seq"], "H": item["h_seq"], **({"L": item["l_seq"]} if item["l_seq"] else {})},
                "structure_rel_path": cif_rel,
                "structure_sha256": _sha256_file(cif_dst),
                "upstream_capability": item["upstream_capability"],
                "upstream_architecture": item["upstream_architecture"],
                "same_engine_self_eval": item["same_engine_self_eval"],
                "orthogonal_to_generator": not item["same_engine_self_eval"],
                "iptm": _opt_float(conf, "iptm", 4),
                "ptm": _opt_float(conf, "ptm", 4),
                "plddt": _opt_float(conf, "plddt", 2),
                "gpde": _opt_float(conf, "gpde", 4),
                "ranking_score": _opt_float(conf, "ranking_score", 4),
                "has_clash": _opt_bool(conf, "has_clash"),
            })

    if not evaluated:
        raise SystemExit("OpenDDE-v2 cofold produced zero evaluated structures")

    evaluated.sort(key=lambda c: (0 if c["has_clash"] is False else (1 if c["has_clash"] is None else 2), -(c["iptm"] if c["iptm"] is not None else -1.0), -(c["ranking_score"] if c["ranking_score"] is not None else -1.0)))
    shutil.copyfile(out_dir / evaluated[0]["structure_rel_path"], out_dir / "top-candidate.cif")
    binder_chains = evaluated[0]["binder_chains"]
    clash_free = sum(1 for c in evaluated if c["has_clash"] is False)
    clash_assessed = sum(1 for c in evaluated if c["has_clash"] is not None)
    self_eval_cnt = sum(1 for c in evaluated if c["same_engine_self_eval"])
    parent_lineage = eval_items[0].get("parent_lineage_chain") or []

    cohort = build_opendde_cohort_v4(
        capability=CAPABILITY_COFOLD,
        cohort_id=f"opendde2_cofold_{target_id}",
        target_id=target_id,
        stage="evaluation",
        stage_role="evaluation",
        records=evaluated,
        binder_chains=binder_chains,
        ckpt_name=ckpt_name,
        ckpt_sha=got_sha,
        seed=args.seed,
        denominators={
            "requested_candidates": len(eval_items),
            "evaluated": len(evaluated),
            "missing_predictions": len(missing_candidates),
            "clash_assessed": clash_assessed,
            "clash_free": clash_free,
            "same_engine_self_eval": self_eval_cnt,
        },
        limitations="Co-folding confidence (ipTM, pLDDT, pTM, gPDE) is computational evidence only. Candidates with same_engine_self_eval=true share the opendde_v2 architecture with their generator and require independent non-OpenDDE refolding.",
        parent_lineage_chain=parent_lineage,
        extra_produced_by={"same_engine_self_eval_count": self_eval_cnt},
    )
    (out_dir / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")

    summary = {
        "schema": "gx.opendde2_cofold_summary/1",
        "capability": CAPABILITY_COFOLD,
        "role": "evaluator",
        "architecture_family": "opendde_v2",
        "checkpoint": ckpt_name,
        "checkpoint_sha256": got_sha,
        "target_id": target_id,
        "requested_candidates": len(eval_items),
        "evaluated": len(evaluated),
        "missing_predictions_count": len(missing_candidates),
        "missing_candidate_ids": missing_candidates,
        "clash_assessed": clash_assessed,
        "clash_free": clash_free,
        "same_engine_self_eval_count": self_eval_cnt,
        "top_candidate_id": evaluated[0]["candidate_id"],
        "best_iptm": _best_opt(evaluated, "iptm"),
        "best_plddt": _best_opt(evaluated, "plddt"),
        "best_ranking_score": _best_opt(evaluated, "ranking_score"),
        "candidates": evaluated,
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
