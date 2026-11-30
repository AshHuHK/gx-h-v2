"""Score matched enzyme–substrate pairs with the released CatPred ensembles."""
import argparse
import csv
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def run_native(script, arguments, work, env):
    command = [sys.executable, "-B", str(script), *map(str, arguments)]
    with (work / "catpred.log").open("a+") as log:
        result = subprocess.run(command, cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT)
        if result.returncode:
            log.seek(0)
            raise RuntimeError(f"CatPred {script.name} failed ({result.returncode}): {log.read()[-4000:]}")


def score(sequences, smiles, args, work):
    source = args.source.parent
    sys.path.insert(0, str(source))
    from demo_run import create_csv_sh, get_predictions

    env = dict(os.environ, TORCH_HOME=str(args.esm.parents[2]),
               CATPRED_CACHE_PATH=str(work / "embeddings"), PROTEIN_EMBED_USE_CPU="1",
               OMP_NUM_THREADS="2", MKL_NUM_THREADS="2", OPENBLAS_NUM_THREADS="2",
               CUDA_VISIBLE_DEVICES="", PYTHONDONTWRITEBYTECODE="1", HF_HUB_OFFLINE="1",
               TRANSFORMERS_OFFLINE="1")
    by_name = {f"enzyme_{i}": variant for i, variant in enumerate(sequences)}
    records = work / "records.json.gz"
    predictions, uncertainty = {}, {}
    # Keep the declared path: weights may be symlinked individually by restoration.
    model_root = args.checkpoint.parents[3]
    for endpoint, folder, column in (("kcat", "kcat", "Prediction_(s^(-1))"), ("Km", "km", "Prediction_(mM)")):
        # The CatPred-DB hydrolysis turnover target uses all reactants, including
        # water. The Michaelis constant refers to the sugar shown in the assay.
        molecule = smiles + ".O" if endpoint == "kcat" else smiles
        original = work / f"input_{folder}.csv"
        with original.open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("SMILES", "sequence", "pdbpath"))
            for name, variant in by_name.items():
                writer.writerow((molecule, sequences[variant], name))
        if create_csv_sh(folder, str(original)) is None:
            raise ValueError("CatPred rejected a registered enzyme or substrate.")
        prepared = work / f"input_{folder}_input.csv"
        if not records.exists():
            run_native(source / "scripts/create_pdbrecords.py", ["--data_file", prepared, "--out_file", records], work, env)
        output = work / f"{folder}.csv"
        run_native(source / "predict.py", [
            "--test_path", prepared, "--preds_path", output, "--checkpoint_dir", model_root / folder,
            "--uncertainty_method", "mve", "--smiles_column", "SMILES", "--individual_ensemble_predictions",
            "--protein_records_path", records, "--no_cuda", "--num_workers", "0",
        ], work, env)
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "assay", "shared", "parents", "source", "checkpoint", "esm", "out"):
        parser.add_argument("--" + name, required=True, type=lambda value: Path(value).absolute())
    args = parser.parse_args()
    sys.path.insert(0, str(args.shared.parent))
    from activity import prepare, write_report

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
        "P26208": "No exact P26208 WT or any of the six published variant sequences in the released production kcat and Km tables. Homolog overlap remains unknown.",
        "Q72LF2": "Production training includes this WT with a stereochemically unspecified trehalose representation: kcat 343 s^-1 and Km 4.9 mM. No exact sequence hit for any of the three reference-panel variants.",
    }
    write_report(
        args.out, context, method="catpred-activity@1", predictions=predictions, conditioned_on=[],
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
