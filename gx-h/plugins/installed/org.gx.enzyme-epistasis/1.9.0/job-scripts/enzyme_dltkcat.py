"""Run DLTKcat on any parent, substrate SMILES, target temperature, and 1..K mutant sequences."""
from __future__ import annotations

import argparse
import json
import runpy
import sys
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "substrate", "shared", "scorer", "source", "checkpoint", "out"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--temperature", type=Path)
    parser.add_argument("--kinetics-lib", type=Path, required=True)
    parser.add_argument("--report-writer", type=Path, required=True)
    args = parser.parse_args()

    sys.path.insert(0, str(args.shared.parent))
    kinetics = runpy.run_path(str(args.kinetics_lib))
    from enzyme_panel_lib import load_panel_and_verify_sequences, sha256_bytes
    _write_activity_report = runpy.run_path(str(args.report_writer))["_write_activity_report"]
    import torch

    torch.set_num_threads(2)
    panel, sequences = load_panel_and_verify_sequences(args.panel)
    substrate_bytes = args.substrate.read_bytes()
    assay = kinetics["substrate"](json.loads(substrate_bytes), panel["parent_id"])
    input_digests = {"substrate_sha256": sha256_bytes(substrate_bytes)}
    temperature_bytes = args.temperature.read_bytes() if args.temperature else substrate_bytes
    assay["temperature_c"] = kinetics["temperature"](json.loads(temperature_bytes))
    input_digests["temperature_sha256"] = sha256_bytes(temperature_bytes)

    predict_fn = runpy.run_path(str(args.scorer))["predict"]
    temp = assay["temperature_c"]
    scores = predict_fn(args.source.parent.parent, args.checkpoint, sequences, assay["substrate_smiles"], temp)

    _write_activity_report(
        args.out,
        panel,
        assay,
        input_digests,
        sequences,
        method="enzyme-dltkcat@5",
        predictions={"kcat": scores},
        conditioned_on=["temperature_c"],
        metadata={
            "source_commit": "42fb1d0112137810acc1b68ab20f3be11a4718ee",
            "checkpoint": args.checkpoint.name,
            "device": "cpu",
            "multi_mutation_input": "full_reconstructed_sha256_verified_sequence",
            "estimator": "10 raised to the native log10 turnover-number prediction, in s^-1.",
            "temperature_training_range_c": [0, 100],
            "temperature_extrapolation": not (0.0 <= temp <= 100.0),
            "conditioning": "Full protein sequence (WT, single, or multi-mutant), substrate graph, chiral Morgan fingerprint, and scaled Kelvin / inverse Kelvin.",
            "training_overlap": "General arbitrary-parent invocation; exact sequence and homolog overlap against DLTKcat train/test CSVs is unaudited unless explicitly checked.",
        },
    )


if __name__ == "__main__":
    main()
