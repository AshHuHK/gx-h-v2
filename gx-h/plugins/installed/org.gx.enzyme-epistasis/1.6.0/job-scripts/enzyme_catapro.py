"""Run the 10-fold CataPro ensemble on any parent, substrate SMILES, and 1..K mutant sequences."""
from __future__ import annotations

import argparse
import json
import math
import os
import runpy
import sys
from pathlib import Path

UNITS = {"kcat": "s^-1", "Km": "mM", "kcat_over_Km": "mM^-1 s^-1"}


def _write_activity_report(
    out: Path,
    panel: dict,
    assay: dict,
    assay_sha: str,
    sequences: dict[str, str],
    *,
    method: str,
    predictions: dict[str, dict[str, float]],
    conditioned_on: list[str],
    metadata: dict,
) -> None:
    expected_ids = {"WT", *(v["id"] for v in panel["variants"])}
    for ep, vals in predictions.items():
        if vals.keys() != expected_ids:
            raise ValueError(f"Expected WT plus every variant ID for {ep}; missing/extra keys.")
        if any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in vals.values()):
            raise ValueError(f"Non-positive or non-finite prediction encountered in {ep}.")

    rows = [
        {
            "id": "WT",
            "canonical_variant_id": "WT",
            "n_mutations": 0,
            "mutations": [],
            "sequence_sha256": panel["parent_sequence_sha256"],
            "values": {ep: float(predictions[ep]["WT"]) for ep in predictions},
            "log2_ratio_to_wt": {ep: 0.0 for ep in predictions},
        }
    ]
    for v in panel["variants"]:
        vid = v["id"]
        rows.append({
            "id": vid,
            "canonical_variant_id": v["canonical_variant_id"],
            "n_mutations": v["n_mutations"],
            "mutations": v["mutations"],
            "sequence_sha256": v["sequence_sha256"],
            "values": {ep: float(predictions[ep][vid]) for ep in predictions},
            "log2_ratio_to_wt": {
                ep: math.log2(float(predictions[ep][vid])) - math.log2(float(predictions[ep]["WT"]))
                for ep in predictions
            },
        })

    report = {
        "schema": "gx.enzyme_activity_scores/2",
        "method": method,
        "multi_mutation_native": True,
        "parent_id": panel["parent_id"],
        "parent_sequence_sha256": panel["parent_sequence_sha256"],
        "sequence_sha256": panel["parent_sequence_sha256"],
        "panel_sha256": panel["panel_sha256"],
        "assay_sha256": assay_sha,
        "chain": panel["chain"],
        "substrate_id": assay["substrate_id"],
        "substrate_name": assay["substrate_name"],
        "substrate_smiles": assay["substrate_smiles"],
        "substrate_inchikey": assay.get("substrate_inchikey"),
        "reaction_direction": assay.get("reaction_direction", "forward"),
        "temperature_c": assay["temperature_c"],
        "ph": assay["ph"],
        "duration_minutes": assay["duration_minutes"],
        "conditioned_on": conditioned_on,
        "units": {ep: UNITS[ep] for ep in predictions},
        "n_scored": len(panel["variants"]),
        "n_single_scored": panel["n_single_variants"],
        "n_multi_scored": panel["n_multi_variants"],
        "rows": rows,
        "metadata": metadata,
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "assay", "shared", "scorer", "source", "out"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()

    sys.path.insert(0, str(args.shared.parent))
    from enzyme_panel_lib import load_panel_and_verify_sequences, sha256_bytes, validate_generic_assay
    import torch

    os.environ["TORCH_FORCE_WEIGHTS_ONLY_LOAD"] = "1"
    torch.set_num_threads(4)

    panel, sequences = load_panel_and_verify_sequences(args.panel)
    assay_bytes = args.assay.read_bytes()
    assay = validate_generic_assay(json.loads(assay_bytes))
    if assay["parent_id"] and assay["parent_id"] != panel["parent_id"]:
        raise ValueError(f"Assay parent_id ({assay['parent_id']!r}) differs from panel parent_id ({panel['parent_id']!r}).")

    predict_panel = runpy.run_path(str(args.scorer))["predict_panel"]
    scores = predict_panel(sequences, assay["substrate_smiles"], args.source.parent.parent)

    _write_activity_report(
        args.out,
        panel,
        assay,
        sha256_bytes(assay_bytes),
        sequences,
        method="enzyme-catapro@4",
        predictions=scores,
        conditioned_on=[],
        metadata={
            "source_commit": "cc89b2c81768665cf6fd76dfda607ce88691f601",
            "device": "cpu",
            "folds": 10,
            "multi_mutation_input": "full_reconstructed_sha256_verified_sequence",
            "estimator": "10 raised to the mean of ten native fold log10 predictions per endpoint.",
            "efficiency_head": "Direct CataPro activity head in s^-1 mM^-1.",
            "conditioning": "Full protein sequence (WT, single, or multi-mutant) and substrate SMILES only.",
            "training_overlap": "General arbitrary-parent invocation; exact sequence, variant, and homolog overlap against BRENDA/SABIO-RK training tables is unaudited unless explicitly checked.",
        },
    )


if __name__ == "__main__":
    main()
