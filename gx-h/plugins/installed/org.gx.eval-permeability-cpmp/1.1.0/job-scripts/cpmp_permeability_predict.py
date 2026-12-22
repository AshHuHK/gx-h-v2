#!/usr/bin/env python3
"""CPMP cyclic peptide passive membrane permeability prediction plugin (`cpmp-permeability-predict@2`, CPU-pool).

Single-source GX thin-compiled capability over upstream `panda1103/CPMP` (Apache-2.0)
Molecular Attention Transformer checkpoints (`PAMPA`, `Caco-2`, `RRCK`, `MDCK`):
  - Drops the exclusive GPU lease of `@1` for these tiny 667 KB checkpoints so CPMP runs
    on the CPU worker pool (`cpu_threads=4`, `device='cpu'` default) concurrently alongside
    `macrocycle-chem-prepare@1` and `gnina-ligand-dock@2` with zero GPU contention.
  - Bounds PyTorch CPU threads via `os.sched_getaffinity(0)` for container cgroup safety.
  - Uses exact upstream `CPMP/predict.py` featurization and MAT architecture parameters
    (`one_hot_formal_charge=True`, `aggregation_type='dummy_node'`, `weights_only=True`,
    `ff='uff'`, `ignoreInterfragInteractions=True`).
  - Pins all 4 checkpoints by SHA-256 and byte length in manifest `weights[]`.
  - Consumes `bio.macrocycle_candidates/1` (or raw SMILES CSV) and emits enriched
    `bio.macrocycle_candidates/1` with an explicit narrow-panel computational-ranking disclaimer.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import pandas as pd
import torch

CAPABILITY = "cpmp-permeability-predict@2"
ENV_ID = "gx-cycpep-tools"

CPMP_WEIGHTS: dict[str, tuple[str, str, int]] = {
    "pampa": (
        "pampa.best_wegiht.pth",
        "112e06188199eb9aee30590cddb0de46a87f076e6f84782377b95771364147ff",
        667622,
    ),
    "caco2": (
        "caco2.best_wegiht.pth",
        "8c8abb1db4e4fd56a2f04f23136c8b837eff4e39ca105db2dd5b66669b5d4667",
        667622,
    ),
    "rrck": (
        "rrck.best_wegiht.pth",
        "723b069d3a134795dce08224709f10ec909ca087be8e1ac0a82674190b4658e2",
        667622,
    ),
    "mdck": (
        "mdck.best_wegiht.pth",
        "b9b1a9329b6e32311ad9361a1ae74602cc057987d5275d78e307a7518e10994d",
        667622,
    ),
}

PERMITTED_ASSAYS = tuple(sorted(CPMP_WEIGHTS))

GX_METHOD_SPEC = {
    "id": "org.gx.eval-permeability-cpmp",
    "version": "1.1.0",
    "description": "CPMP (panda1103/CPMP, Apache-2.0) CPU-pool Molecular Attention Transformer passive membrane permeability prediction across PAMPA, Caco-2, RRCK, and MDCK for cyclic peptide SMILES (bio.macrocycle_candidates/1) without an exclusive GPU lease.",
    "api_version": "1.0",
    "gx_compat": ">=3.0,<4.0",
    "dependencies": [],
    "labels": {
        "gx_capability_collections": "macrocycle_design,cpu_analysis",
        "gx_capability_tags": "macrocycle_design,cyclic_peptide,permeability,cpmp,pampa,caco2,rrck,mdck,adme,developability,cpu_pool",
        "gx_capability_tags_zh": "环肽膜渗透性预测,CPMP,PAMPA,Caco-2,RRCK,MDCK,成药性评估,CPU池并行",
    },
    "capability_id": "cpmp-permeability-predict",
    "capability_version": "2",
    "env_id": "gx-cycpep-tools",
    "entry_script": "job-scripts/cpmp_permeability_predict.py",
    "argv_template": [
        "{env.python}",
        "-I",
        "-B",
        "{entry_script}",
        "--candidates",
        "{in.candidates}",
        "--cpmp-code",
        "{data.0}",
        "--cpmp-weights",
        "{data.1}",
        "--assays",
        "{param.assays}",
        "--batch-size",
        "{param.batch_size}",
        "--device",
        "{param.device}",
        "--cpu-threads",
        "{param.cpu_threads}",
        "--out",
        "{out.dir}",
    ],
    "parameter_defaults": {
        "assays": "pampa,caco2,rrck,mdck",
        "batch_size": 8,
        "device": "cpu",
        "cpu_threads": 4,
    },
    "resources": {
        "cpu_threads": 4,
        "wall_seconds": 600,
        "memory_mib": 8192,
    },
    "weights": [
        {
            "path": "{harness}/var/science-weights/cpmp/pampa.best_wegiht.pth",
            "sha256": "112e06188199eb9aee30590cddb0de46a87f076e6f84782377b95771364147ff",
            "bytes": 667622,
            "load_mode": "WEIGHTS_ONLY",
            "upstream_digest": "Observed SHA-256 of panda1103/CPMP saved_model/pampa.best_wegiht.pth.",
        },
        {
            "path": "{harness}/var/science-weights/cpmp/caco2.best_wegiht.pth",
            "sha256": "8c8abb1db4e4fd56a2f04f23136c8b837eff4e39ca105db2dd5b66669b5d4667",
            "bytes": 667622,
            "load_mode": "WEIGHTS_ONLY",
            "upstream_digest": "Observed SHA-256 of panda1103/CPMP saved_model/caco2.best_wegiht.pth.",
        },
        {
            "path": "{harness}/var/science-weights/cpmp/rrck.best_wegiht.pth",
            "sha256": "723b069d3a134795dce08224709f10ec909ca087be8e1ac0a82674190b4658e2",
            "bytes": 667622,
            "load_mode": "WEIGHTS_ONLY",
            "upstream_digest": "Observed SHA-256 of panda1103/CPMP saved_model/rrck.best_wegiht.pth.",
        },
        {
            "path": "{harness}/var/science-weights/cpmp/mdck.best_wegiht.pth",
            "sha256": "b9b1a9329b6e32311ad9361a1ae74602cc057987d5275d78e307a7518e10994d",
            "bytes": 667622,
            "load_mode": "WEIGHTS_ONLY",
            "upstream_digest": "Observed SHA-256 of panda1103/CPMP saved_model/mdck.best_wegiht.pth.",
        },
    ],
    "required_data": [
        "{harness}/var/science-code/cpmp",
        "{harness}/var/science-weights/cpmp",
    ],
    "outputs": [
        {
            "name": "permeability-predictions.json",
            "kind": "file:json_report",
            "required": True,
            "nature": "model_prediction",
            "source_roles": ["candidates"],
            "metric_specs": {
                "scored_count": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/counts/scored",
                    "unit": "1",
                    "places": 0,
                    "scope": {"capability": "/capability"},
                },
                "failed_count": {
                    "reader": "json/1",
                    "op": "integer/1",
                    "pointer": "/counts/failed",
                    "unit": "1",
                    "places": 0,
                    "scope": {"capability": "/capability"},
                },
            },
        },
        {
            "name": "permeability-predictions.csv",
            "kind": "file:csv_table",
            "required": True,
            "nature": "model_prediction",
            "source_roles": ["candidates"],
        },
    ],
    "method_card": {
        "family": "macrocycle_permeability_prediction",
        "objective": "Predict log10(cm/s) passive membrane permeability across PAMPA, Caco-2, RRCK, and MDCK assays for cyclic peptide SMILES using upstream panda1103/CPMP MAT checkpoints on the CPU worker pool (zero GPU lease).",
        "mechanism": "Generates UFF 3D conformers and atom/distance features via upstream CPMP featurization.data_utils (one_hot_formal_charge=True) and runs PyTorch CPU MAT inference (aggregation_type='dummy_node', weights_only=True, 667 KB checkpoints) across the requested assays with affinity-bounded CPU threads.",
        "estimator": "Predicted log10(P_app, cm/s) per assay (pampa, caco2, rrck, mdck); higher (less negative) values indicate higher predicted passive permeability. Computational ranking signal only.",
        "training_data_lineage": "Upstream panda1103/CPMP pretrained MAT weights (Apache-2.0) trained on CycPeptMPDB cyclic peptide permeability datasets; all 4 checkpoints pinned by SHA-256.",
        "applicable_domain": {
            "candidates": {
                "accepts": "bio.macrocycle_candidates/1 JSON (from macrocycle-chem-prepare) or CSV with a smiles column.",
                "randomness": {"mode": "deterministic"},
            },
        },
    },
    "applicable_domain": {
        "gx.science_handoff/1": {
            "port_purposes": {
                "candidates": "general_downstream",
                "default": "general_downstream",
            },
        },
    },
    "contract": {
        "runtime_dependencies": {
            "requirements": {
                "torch": "==2.5.1+cu124",
                "rdkit": ">=2024.3.2",
                "pandas": "*",
            },
        },
        "input_slots": {
            "candidates": {"object_type": "bio.macrocycle_candidates/1"},
        },
        "output_slots": {
            "permeability-predictions.json": {"object_type": "bio.macrocycle_candidates/1"},
        },
        "parameter_specs": {
            "assays": {
                "type": "str",
                "description": "Comma-separated subset of CPMP assays to run (allowed: caco2, mdck, pampa, rrck; default: 'pampa,caco2,rrck,mdck').",
            },
            "batch_size": {
                "type": "int",
                "min": 1,
                "description": "PyTorch DataLoader batch size (>= 1).",
            },
            "device": {
                "type": "str",
                "choices": ["cpu", "auto", "cuda"],
                "description": "Execution device (default 'cpu' for zero-GPU-contention CPU-pool concurrency; 'auto' or 'cuda' only when explicitly requested).",
            },
            "cpu_threads": {
                "type": "int",
                "min": 1,
                "max": 16,
                "description": "Bounded PyTorch CPU thread count clamped to process sched_getaffinity (default: 4).",
            },
        },
        "summary_projection": {
            "match_schema_prefix": "gx.bio.macrocycle_candidates/",
            "copy_keys": [
                "schema",
                "object_type",
                "capability",
                "assays_run",
                "device_used",
                "cpu_threads_used",
                "counts",
                "assay_summary",
                "computational_prediction_disclaimer",
                "elapsed_seconds",
            ],
            "static_fields": {
                "summary_projected": True,
            },
        },
    },
    "licence": "GX release source driving panda1103/CPMP (Apache-2.0) code and checkpoints.",
    "licence_basis": "panda1103/CPMP is licensed under Apache-2.0.",
    "limitations": "Narrow-panel computational permeability predictor trained on CycPeptMPDB cyclic peptides. Predictions are log10(cm/s) passive-permeability ranking signals (not experimental permeability, cellular uptake, efflux resistance, or oral bioavailability) and degrade for chemistries far outside CycPeptMPDB (e.g. large charged polar canonical peptides without N-methylation or intramolecular H-bonding).",
}


class Refused(Exception):
    pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _effective_cpu_threads(requested: int) -> int:
    try:
        avail = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        avail = os.cpu_count() or 1
    return max(1, min(int(requested), max(1, int(avail))))


def _load_candidates(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    raw = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json" or raw.lstrip().startswith(("{", "[")):
        doc = json.loads(raw)
        if isinstance(doc, dict) and isinstance(doc.get("candidates"), list):
            return [dict(c) for c in doc["candidates"]], doc
        if isinstance(doc, list):
            return [dict(c) if isinstance(c, dict) else {"candidate_id": f"cand_{i + 1:04d}", "canonical_smiles": str(c)} for i, c in enumerate(doc)], {}
        raise Refused("JSON candidates input must contain a 'candidates' list or be a list")
    reader = csv.DictReader(raw.splitlines())
    if not reader.fieldnames:
        raise Refused("CSV candidates input has no header")
    low = {f.strip().lower(): f for f in reader.fieldnames if f}
    smi_col = low.get("canonical_smiles") or low.get("smiles")
    if not smi_col:
        raise Refused("CSV candidates input requires a 'smiles' or 'canonical_smiles' column")
    id_col = low.get("candidate_id") or low.get("id") or low.get("name")
    out: list[dict[str, Any]] = []
    for idx, r in enumerate(reader):
        smi = str(r.get(smi_col) or "").strip()
        cid = str(r.get(id_col) or "").strip() if id_col else f"cand_{idx + 1:04d}"
        out.append({"candidate_id": cid or f"cand_{idx + 1:04d}", "canonical_smiles": smi})
    return out, {}


def _verify_weights(weights_dir: Path, assays: list[str]) -> dict[str, dict[str, Any]]:
    verified: dict[str, dict[str, Any]] = {}
    for assay in assays:
        fname, exp_sha, exp_bytes = CPMP_WEIGHTS[assay]
        fpath = (weights_dir / fname).resolve()
        if not fpath.is_file() or fpath.stat().st_size != exp_bytes:
            raise Refused(f"CPMP weight {fname} missing or wrong size under {weights_dir}")
        got = _sha256_file(fpath)
        if got != exp_sha:
            raise Refused(f"CPMP weight {fname} SHA-256 mismatch ({got} != {exp_sha})")
        verified[assay] = {"path": str(fpath), "file": fname, "sha256": got, "bytes": exp_bytes}
    return verified


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--candidates", required=True, type=Path)
    ap.add_argument("--cpmp-code", required=True, type=Path)
    ap.add_argument("--cpmp-weights", required=True, type=Path)
    ap.add_argument("--assays", default="pampa,caco2,rrck,mdck")
    ap.add_argument("--batch-size", type=int, default=8)
    ap.add_argument("--device", default="cpu", choices=("cpu", "auto", "cuda"))
    ap.add_argument("--cpu-threads", type=int, default=4)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    t0 = time.monotonic()
    assays = [a.strip().lower() for a in str(args.assays or "").split(",") if a.strip()]
    if not assays:
        raise Refused(f"parameter 'assays' must be non-empty; allowed choices: {list(PERMITTED_ASSAYS)}")
    bad = [a for a in assays if a not in CPMP_WEIGHTS]
    if bad:
        raise Refused(f"parameter 'assays' got unsupported value(s) {bad!r}; allowed choices: {list(PERMITTED_ASSAYS)}")
    if args.batch_size < 1:
        raise Refused(f"batch_size must be >= 1, got {args.batch_size}")
    if args.cpu_threads < 1:
        raise Refused(f"cpu_threads must be >= 1, got {args.cpu_threads}")
    if not args.candidates.is_file():
        raise Refused(f"candidates file not found: {args.candidates}")

    cpu_threads = _effective_cpu_threads(args.cpu_threads)
    torch.set_num_threads(cpu_threads)

    verified_weights = _verify_weights(args.cpmp_weights.resolve(), assays)
    candidates, _parent_doc = _load_candidates(args.candidates)
    if not candidates:
        raise Refused("Input contains zero candidates")

    if args.device == "cpu":
        device = torch.device("cpu")
    elif args.device == "cuda":
        if not torch.cuda.is_available():
            raise Refused("device='cuda' requested but no CUDA device is available")
        device = torch.device("cuda:0")
    else:
        device = torch.device("cuda:0") if torch.cuda.is_available() else torch.device("cpu")

    cpmp_root = str(args.cpmp_code.resolve())
    if cpmp_root not in sys.path:
        sys.path.insert(0, cpmp_root)
    from featurization.data_utils import construct_loader, load_data_from_df
    from model.transformer import make_model

    model_params = {
        "d_atom": 28,
        "d_model": 64,
        "N": 6,
        "h": 64,
        "N_dense": 2,
        "lambda_attention": 0.1,
        "lambda_distance": 0.6,
        "leaky_relu_slope": 0.16,
        "dense_output_nonlinearity": "relu",
        "distance_matrix_kernel": "exp",
        "dropout": 0.1,
        "aggregation_type": "dummy_node",
    }

    valid_indices: list[int] = []
    valid_smiles: list[str] = []
    failed_records: list[dict[str, Any]] = []
    for idx, cand in enumerate(candidates):
        smi = str(cand.get("canonical_smiles") or cand.get("smiles") or "").strip()
        if not smi:
            failed_records.append({"candidate_id": cand.get("candidate_id"), "error": "missing_smiles"})
            continue
        valid_indices.append(idx)
        valid_smiles.append(smi)

    preds_by_assay: dict[str, list[float]] = {a: [] for a in assays}
    if valid_smiles:
        with tempfile.TemporaryDirectory(prefix="gx-cpmp-") as tmp:
            in_csv = Path(tmp) / "cpmp_input.csv"
            pd.DataFrame({"smiles": valid_smiles}).to_csv(in_csv, index=False)
            X, y = load_data_from_df(
                str(in_csv),
                ff="uff",
                ignoreInterfragInteractions=True,
                one_hot_formal_charge=True,
                use_data_saving=False,
            )
            loader = construct_loader(X, y, batch_size=min(args.batch_size, max(1, len(X))), shuffle=False)
            with torch.no_grad():
                for assay in assays:
                    ckpt_path = verified_weights[assay]["path"]
                    state = torch.load(ckpt_path, weights_only=True, map_location=device)
                    model = make_model(**model_params)
                    ms = model.state_dict()
                    for name, param in state.items():
                        ms[name].copy_(param.data if isinstance(param, torch.nn.Parameter) else param)
                    model = model.to(device).eval()
                    outputs: list[float] = []
                    for batch in loader:
                        adj, node_feat, dist, _yb = batch
                        mask = torch.sum(torch.abs(node_feat), dim=-1) != 0
                        out_t = model(
                            node_feat.to(device),
                            mask.to(device),
                            adj.to(device),
                            dist.to(device),
                            None,
                        )
                        outputs.extend(float(v) for v in out_t.view(-1).detach().cpu().numpy().tolist())
                    preds_by_assay[assay] = outputs

    enriched: list[dict[str, Any]] = []
    for pos, orig_idx in enumerate(valid_indices):
        item = dict(candidates[orig_idx])
        perm = dict(item.get("permeability_cpmp") or {})
        for assay in assays:
            perm[f"{assay}_log10_cm_s"] = round(float(preds_by_assay[assay][pos]), 6)
        item["permeability_cpmp"] = perm
        enriched.append(item)

    assay_summary: dict[str, Any] = {}
    for assay in assays:
        vals = preds_by_assay[assay]
        assay_summary[assay] = {
            "unit": "log10(cm/s)",
            "count": len(vals),
            "mean": round(float(statistics.fmean(vals)), 4) if vals else None,
            "max": round(float(max(vals)), 4) if vals else None,
            "min": round(float(min(vals)), 4) if vals else None,
        }

    out_dir = args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    elapsed = round(time.monotonic() - t0, 3)
    disclaimer = (
        "Computational passive-permeability ranking signal (log10 cm/s) from narrow-panel CycPeptMPDB "
        "CPMP MAT checkpoints (one_hot_formal_charge=True, aggregation_type='dummy_node'). "
        "Does not constitute experimental permeability, efflux clearance, or oral bioavailability."
    )
    counts = {
        "input_rows": len(candidates),
        "scored": len(enriched),
        "failed": len(failed_records),
    }
    doc = {
        "schema": "gx.bio.macrocycle_candidates/1",
        "object_type": "bio.macrocycle_candidates/1",
        "capability": CAPABILITY,
        "env_id": ENV_ID,
        "created_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "input_sha256": _sha256_file(args.candidates),
        "assays_run": assays,
        "device_used": str(device),
        "cpu_threads_used": cpu_threads,
        "model_hyperparameters": {
            "one_hot_formal_charge": True,
            "aggregation_type": "dummy_node",
            "ff": "uff",
            "ignoreInterfragInteractions": True,
            "weights_only": True,
        },
        "verified_weights": [
            {"assay": a, "file": verified_weights[a]["file"], "sha256": verified_weights[a]["sha256"], "bytes": verified_weights[a]["bytes"]}
            for a in assays
        ],
        "counts": counts,
        "assay_summary": assay_summary,
        "computational_prediction_disclaimer": disclaimer,
        "candidates": enriched,
        "failed_records": failed_records,
        "elapsed_seconds": elapsed,
    }
    (out_dir / "permeability-predictions.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    csv_cols = ["candidate_id", "canonical_smiles"] + [f"{a}_log10_cm_s" for a in assays]
    with (out_dir / "permeability-predictions.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=csv_cols)
        w.writeheader()
        for c in enriched:
            row = {"candidate_id": c.get("candidate_id"), "canonical_smiles": c.get("canonical_smiles") or c.get("smiles")}
            for a in assays:
                row[f"{a}_log10_cm_s"] = c["permeability_cpmp"].get(f"{a}_log10_cm_s")
            w.writerow(row)

    print(json.dumps({
        "capability": CAPABILITY,
        "device_used": str(device),
        "cpu_threads_used": cpu_threads,
        "counts": counts,
        "assay_summary": assay_summary,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
