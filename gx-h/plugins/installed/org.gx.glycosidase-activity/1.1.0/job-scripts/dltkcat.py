"""Run the released DLTKcat network on one registered sugar and a matched variant panel."""
import argparse
from pathlib import Path
import runpy
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("panel", "assay", "shared", "scorer", "parents", "source", "checkpoint", "out"):
        parser.add_argument("--" + flag, type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.shared.parent))
    from activity import prepare, write_report
    import torch

    torch.set_num_threads(2)
    predict = runpy.run_path(str(args.scorer))["predict"]
    context, sequences = prepare(args.panel, args.assay, args.parents)
    temperature = context["temperature_c"]
    scores = predict(args.source.parent.parent, args.checkpoint, sequences, context["substrate_smiles"], temperature)
    overlap = {
        "P32356": "No exact P32356 wild-type sequence or P32356 accession in the released training or test CSV. Variant, homolog and study overlap are unaudited.",
        "P26208": "No exact wild-type sequence or any of the six published reference-panel sequences found in the released training CSV. Homolog and study overlap unknown.",
        "Q72LF2": "The wild-type sequence, trehalose and the 70 °C kcat of 343 s^-1 occur in both the released train and test tables. The three reference-panel substitutions have no exact training sequence match.",
    }
    write_report(args.out, context, method="dltkcat-activity@2", predictions={"kcat": scores},
                 conditioned_on=["temperature_c"], metadata={
                     "source_commit": "42fb1d0112137810acc1b68ab20f3be11a4718ee",
                     "checkpoint": args.checkpoint.name, "device": "cpu",
                     "estimator": "10 raised to the native log10 turnover-number prediction, in s^-1.",
                     "temperature_training_range_c": [0, 100],
                     "temperature_extrapolation": not 0 <= temperature <= 100,
                     "conditioning": "The native model receives sequence, substrate graph, chiral Morgan fingerprint, and min-max scaled kelvin and inverse kelvin.",
                     "training_overlap": overlap[context["parent_id"]],
                 })


if __name__ == "__main__":
    main()
