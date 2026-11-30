"""Run the ten published CataPro folds on a GX glycosidase and its matched substitutions."""
import argparse
import os
from pathlib import Path
import runpy
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "assay", "shared", "scorer", "parents", "source", "out"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.shared.parent))
    from activity import prepare, write_report
    import torch

    # The pinned Transformers version uses torch.load for both original T5 encoders.
    os.environ["TORCH_FORCE_WEIGHTS_ONLY_LOAD"] = "1"
    torch.set_num_threads(4)
    predict_panel = runpy.run_path(str(args.scorer))["predict_panel"]
    context, sequences = prepare(args.panel, args.assay, args.parents)
    scores = predict_panel(sequences, context["substrate_smiles"], args.source.parent.parent)
    overlap = {
        "P32356": "No exact P32356 wild-type sequence or P32356 accession in the released kcat, Km and kcat/Km training tables. Variant, homolog and study overlap are unaudited.",
        "P26208": "No exact P26208 parent or one of the six published panel variant sequences in the three released training CSVs. "
                  "Homolog and study overlap have not been excluded.",
        "Q72LF2": "The parent sequence and trehalose kcat 343 s^-1 occur in CataPro training data. "
                  "Use that WT measurement as a known overlap. None of the three reference panel substitutions "
                  "matched the training sequences. The training substrate notation omits stereochemistry.",
    }
    write_report(
        args.out, context, method="catapro-activity@2", predictions=scores, conditioned_on=[],
        metadata={
            "source_commit": "cc89b2c81768665cf6fd76dfda607ce88691f601",
            "device": "cpu", "folds": 10,
            "estimator": "10 raised to the mean of the ten native fold log10 predictions per endpoint.",
            "efficiency_head": "Direct CataPro activity head in s^-1 mM^-1.",
            "conditioning": "Protein sequence and substrate SMILES only.",
            "training_overlap": overlap[context["parent_id"]],
        },
    )


if __name__ == "__main__":
    main()
