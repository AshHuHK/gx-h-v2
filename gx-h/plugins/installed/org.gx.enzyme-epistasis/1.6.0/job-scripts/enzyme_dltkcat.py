"""Run DLTKcat on any parent, substrate SMILES, target temperature, and 1..K mutant sequences."""
from __future__ import annotations

import argparse
import json
import runpy
import sys
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "assay", "shared", "scorer", "source", "checkpoint", "out"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()

    sys.path.insert(0, str(args.shared.parent))
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from enzyme_panel_lib import load_panel_and_verify_sequences, sha256_bytes, validate_generic_assay
    from enzyme_catapro import _write_activity_report
    import torch

    torch.set_num_threads(2)
    panel, sequences = load_panel_and_verify_sequences(args.panel)
    assay_bytes = args.assay.read_bytes()
    assay = validate_generic_assay(json.loads(assay_bytes))
    if assay["parent_id"] and assay["parent_id"] != panel["parent_id"]:
        raise ValueError(f"Assay parent_id ({assay['parent_id']!r}) differs from panel parent_id ({panel['parent_id']!r}).")

    predict_fn = runpy.run_path(str(args.scorer))["predict"]
    temp = assay["temperature_c"]
    scores = predict_fn(args.source.parent.parent, args.checkpoint, sequences, assay["substrate_smiles"], temp)

    _write_activity_report(
        args.out,
        panel,
        assay,
        sha256_bytes(assay_bytes),
        sequences,
        method="enzyme-dltkcat@4",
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
