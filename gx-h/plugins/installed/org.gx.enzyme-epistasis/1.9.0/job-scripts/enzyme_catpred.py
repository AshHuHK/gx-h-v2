"""Run the CatPred 1.0.1 ensemble on any parent, substrate SMILES, and 1..K mutant sequences."""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import runpy
import sys
import tempfile
from pathlib import Path


def _resolve_kcat_reactant_smiles(assay: dict) -> str:
    explicit = assay.get("kcat_reactant_smiles")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    rxn = assay.get("reaction_smiles")
    if isinstance(rxn, str) and ">>" in rxn:
        lhs = rxn.split(">>", 1)[0].strip()
        if lhs:
            return lhs
    return str(assay["substrate_smiles"]).strip()


def _score_generic(sequences: dict[str, str], kcat_smiles: str, km_smiles: str, args: argparse.Namespace, work: Path):
    source = args.source.parent
    sys.path.insert(0, str(source))
    from demo_run import create_csv_sh, get_predictions

    run_native = runpy.run_path(str(args.scorer))["run_native"]
    env = dict(
        os.environ,
        TORCH_HOME=str(args.esm.parents[2]),
        CATPRED_CACHE_PATH=str(work / "embeddings"),
        PROTEIN_EMBED_USE_CPU="1",
        OMP_NUM_THREADS="2",
        MKL_NUM_THREADS="2",
        OPENBLAS_NUM_THREADS="2",
        CUDA_VISIBLE_DEVICES="",
        PYTHONDONTWRITEBYTECODE="1",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
    )
    by_name = {f"enzyme_{i}": variant for i, variant in enumerate(sequences)}
    records = work / "records.json.gz"
    predictions, uncertainty = {}, {}
    model_root = args.checkpoint.parents[3]
    for endpoint, folder, column, molecule in (
        ("kcat", "kcat", "Prediction_(s^(-1))", kcat_smiles),
        ("Km", "km", "Prediction_(mM)", km_smiles),
    ):
        original = work / f"input_{folder}.csv"
        with original.open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("SMILES", "sequence", "pdbpath"))
            for name, variant in by_name.items():
                writer.writerow((molecule, sequences[variant], name))
        if create_csv_sh(folder, str(original)) is None:
            raise ValueError(f"CatPred rejected enzyme or substrate input for {endpoint} (SMILES={molecule!r}).")
        prepared = work / f"input_{folder}_input.csv"
        if not records.exists():
            run_native(source / "scripts/create_pdbrecords.py", ["--data_file", prepared, "--out_file", records], work, env)
        output = work / f"{folder}.csv"
        run_native(
            source / "predict.py",
            [
                "--test_path", prepared,
                "--preds_path", output,
                "--checkpoint_dir", model_root / folder,
                "--uncertainty_method", "mve",
                "--smiles_column", "SMILES",
                "--individual_ensemble_predictions",
                "--protein_records_path", records,
                "--no_cuda",
                "--num_workers", "0",
            ],
            work,
            env,
        )
        rows = get_predictions(folder, str(output))
        members = [c for c in rows.columns if c.startswith(f"log10{folder}_") and "_model_" in c]
        if len(members) != 10 or len(rows) != len(by_name) or set(rows["pdbpath"]) != set(by_name):
            raise ValueError(f"Incomplete native CatPred {folder} ensemble or sequence alignment.")
        predictions[endpoint], uncertainty[endpoint] = {}, {}
        for row in rows.to_dict(orient="records"):
            variant = by_name[row["pdbpath"]]
            if row["sequence"] != sequences[variant]:
                raise ValueError("CatPred returned a different sequence for a submitted variant.")
            predictions[endpoint][variant] = float(row[column])
            uncertainty[endpoint][variant] = {
                key: float(row[key]) if math.isfinite(row[key]) else None
                for key in ("SD_total", "SD_aleatoric", "SD_epistemic")
            }
    predictions["kcat_over_Km"] = {
        variant: predictions["kcat"][variant] / predictions["Km"][variant] for variant in sequences
    }
    return predictions, uncertainty


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "substrate", "shared", "scorer", "source", "checkpoint", "esm", "out"):
        parser.add_argument("--" + name, required=True, type=lambda v: Path(v).absolute())
    parser.add_argument("--kinetics-lib", type=Path, required=True)
    parser.add_argument("--report-writer", type=Path, required=True)
    args = parser.parse_args()

    sys.path.insert(0, str(args.shared.parent))
    kinetics = runpy.run_path(str(args.kinetics_lib))
    from enzyme_panel_lib import load_panel_and_verify_sequences, sha256_bytes
    _write_activity_report = runpy.run_path(str(args.report_writer))["_write_activity_report"]

    panel, sequences = load_panel_and_verify_sequences(args.panel)
    substrate_bytes = args.substrate.read_bytes()
    assay = kinetics["substrate"](json.loads(substrate_bytes), panel["parent_id"])
    input_digests = {"substrate_sha256": sha256_bytes(substrate_bytes)}

    kcat_mol = _resolve_kcat_reactant_smiles(assay)
    km_mol = assay["substrate_smiles"]

    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.out.resolve()) as scratch:
        prev = Path.cwd()
        try:
            os.chdir(scratch)
            predictions, uncertainty = _score_generic(sequences, kcat_mol, km_mol, args, Path(scratch))
        finally:
            os.chdir(prev)

    _write_activity_report(
        args.out,
        panel,
        assay,
        input_digests,
        sequences,
        method="enzyme-catpred@5",
        predictions=predictions,
        conditioned_on=[],
        metadata={
            "release": "CatPred 1.0.1",
            "source_commit": "fabdf38c32a005acf3af916456a4727128bc10ef",
            "model_members_per_endpoint": 10,
            "device": "cpu",
            "multi_mutation_input": "full_reconstructed_sha256_verified_sequence",
            "training_overlap": "General arbitrary-parent invocation; exact sequence, variant, and homolog overlap against CatPred-DB training tables is unaudited unless explicitly checked.",
            "reactant_smiles_by_endpoint": {
                "kcat": kcat_mol,
                "Km": km_mol,
            },
            "kcat_over_Km_estimator": "Ratio of linear ensemble point estimates (kcat_max / Km_mean).",
            "native_uncertainty_scale": "Individual-construct log10 kinetic parameter standard deviations from author MVE postprocessing.",
            "native_uncertainty": uncertainty,
            "unmodeled_conditions": ["temperature", "pH", "exposure duration", "reaction duration"],
        },
    )


if __name__ == "__main__":
    main()
