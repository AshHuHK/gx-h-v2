"""Run the ten published CataPro folds on a GX glycosidase and its matched substitutions."""

import argparse
import csv
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch


def predict_panel(sequences, smiles, upstream):
    import numpy as np
    import torch

    sys.path.insert(0, str(upstream / "inference"))
    import act_model
    import predict

    models = upstream / "models"
    with tempfile.TemporaryDirectory() as scratch:
        input_csv = Path(scratch) / "panel.csv"
        with input_csv.open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["", "Enzyme_id", "type", "sequence", "smiles"])
            for index, (variant_id, sequence) in enumerate(sequences.items()):
                kind = "wild" if variant_id == "WT" else "mutant"
                writer.writerow([index, variant_id, kind, sequence, smiles])
        keys, _, loader = predict.get_datasets(
            str(input_csv), str(models / "prot_t5_xl_uniref50"), str(models / "molt5-base-smiles2caption")
        )
    expected_keys = [key + ("_wild" if key == "WT" else "_mutant") for key in sequences]
    if keys != expected_keys:
        raise ValueError("CataPro returned a different variant order from the paired panel.")

    folds = []
    # The author's ActivityModel forgets to forward its device to two child constructors.
    # Bind only their default device. Both use the original classes, checkpoint and forward.
    with (
        patch.object(act_model.KcatModel.__init__, "__defaults__", (0.0, "cpu")),
        patch.object(act_model.KmModel.__init__, "__defaults__", (0.0, "cpu")),
    ):
        for fold in range(10):
            heads = [predict.KcatModel(device="cpu"), predict.KmModel(device="cpu"),
                     act_model.ActivityModel(device="cpu")]
            for name, head in zip(("kcat", "Km", "act"), heads):
                checkpoint = models / f"{name}_models" / f"{fold}_bestmodel.pth"
                state = torch.load(checkpoint, map_location="cpu", weights_only=True)
                head.load_state_dict(state, strict=True)
            folds.append(predict.inference(*heads, loader, device="cpu"))
    # The CLI averages on the log10 scale before converting any results into physical units.
    mean_logs = np.mean(np.stack(folds), axis=0)
    if mean_logs.shape != (len(sequences), 3) or not np.isfinite(mean_logs).all():
        raise ValueError("CataPro returned an invalid kinetic prediction.")
    return {name: {key: 10.0 ** float(value) for key, value in zip(sequences, mean_logs[:, i])}
            for i, name in enumerate(("kcat", "Km", "kcat_over_Km"))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "assay", "shared", "parents", "source", "out"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.shared.parent))
    from activity import prepare, write_report
    import torch

    # The pinned Transformers version uses torch.load for both original T5 encoders.
    os.environ["TORCH_FORCE_WEIGHTS_ONLY_LOAD"] = "1"
    torch.set_num_threads(4)
    context, sequences = prepare(args.panel, args.assay, args.parents)
    scores = predict_panel(sequences, context["substrate_smiles"], args.source.parent.parent)
    overlap = {
        "P26208": "No exact P26208 parent or one of the six published panel variant sequences in the three released training CSVs. "
                  "Homolog and study overlap have not been excluded.",
        "Q72LF2": "The parent sequence and trehalose kcat 343 s^-1 occur in CataPro training data. "
                  "Use that WT measurement as a known overlap. None of the three reference panel substitutions "
                  "matched the training sequences. The training substrate notation omits stereochemistry.",
    }
    write_report(
        args.out, context, method="catapro-activity@1", predictions=scores, conditioned_on=[],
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
