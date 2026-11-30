"""Score matched enzyme–substrate pairs with the released CatPred ensembles."""
import argparse
import os
from pathlib import Path
import runpy
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "assay", "shared", "scorer", "parents", "source", "checkpoint", "esm", "out"):
        parser.add_argument("--" + name, required=True, type=lambda value: Path(value).absolute())
    args = parser.parse_args()
    sys.path.insert(0, str(args.shared.parent))
    from activity import prepare, write_report

    score = runpy.run_path(str(args.scorer))["score"]
    context, sequences = prepare(args.panel, args.assay, args.parents)
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.out.resolve()) as scratch:
        # create_csv_sh writes an unused shell script into the current directory.
        previous = Path.cwd()
        try:
            os.chdir(scratch)
            predictions, uncertainty = score(sequences, context["substrate_smiles"], args, Path(scratch))
        finally:
            os.chdir(previous)
    overlap = {
        "P32356": "No exact P32356 wild-type sequence or P32356 accession in the released production kcat and Km tables. Variant, homolog and study overlap are unaudited.",
        "P26208": "No exact P26208 WT or any of the six published variant sequences in the released production kcat and Km tables. Homolog overlap remains unknown.",
        "Q72LF2": "Production training includes this WT with a stereochemically unspecified trehalose representation: kcat 343 s^-1 and Km 4.9 mM. No exact sequence hit for any of the three reference-panel variants.",
    }
    write_report(
        args.out, context, method="catpred-activity@2", predictions=predictions, conditioned_on=[],
        metadata={"release": "CatPred 1.0.1", "source_commit": "fabdf38c32a005acf3af916456a4727128bc10ef",
                  "model_members_per_endpoint": 10, "device": "cpu",
                  "training_overlap": overlap[context["parent_id"]],
                  "reactant_smiles_by_endpoint": {"kcat": context["substrate_smiles"] + ".O",
                                                  "Km": context["substrate_smiles"]},
                  "kcat_over_Km_estimator": "Ratio of the two linear ensemble point estimates: published kcat_max and Km_mean targets. Derived proxy for efficiency across aggregated records.",
                  "native_uncertainty_scale": "Individual-construct log10 kinetic parameter standard deviations from the author MVE postprocessing. Pairwise and ratio intervals unavailable.",
                  "native_uncertainty": uncertainty,
                  "unmodeled_conditions": ["temperature", "pH", "exposure duration", "reaction duration"]},
    )


if __name__ == "__main__":
    main()
