"""Run the released DLTKcat network on one registered sugar and a matched variant panel."""
import argparse
from pathlib import Path
import sys


def temperature_features(temperature_c):
    # GetData and CaseStudy_PFOCT scale kelvin and its reciprocal independently
    # with the extrema of processed_data.csv, including its 0 and 100°C records.
    kelvin = temperature_c + 273.15
    cold, hot = 273.15, 373.15
    normalized_kelvin = (kelvin - cold) / (hot - cold)
    normalized_inverse = (1 / kelvin - 1 / hot) / (1 / cold - 1 / hot)
    return normalized_kelvin, normalized_inverse


def predict(root, checkpoint, sequences, smiles, temperature_c):
    import numpy as np
    import torch
    from rdkit import Chem

    sys.path.insert(0, str(root / "code"))
    from DLTKcat import DLTKcat
    import feature_functions as features
    from train_functions import batch2tensor

    def dictionary(name):
        return features.load_pickle(root / "data/dict" / f"{name}_dict.pkl")

    atoms, bonds, fingerprints, edges, words = (
        dictionary(name) for name in ("atom", "bond", "fingerprint", "edge", "word")
    )
    n_features, n_words = len(fingerprints), len(words)
    parameters = features.load_pickle(root / "data/hyparams/param_2.pkl")
    network = DLTKcat(n_features, n_words, **parameters)
    network.load_state_dict(torch.load(checkpoint, weights_only=True, map_location="cpu"), strict=True)
    network.eval()

    molecule = Chem.AddHs(Chem.MolFromSmiles(smiles))
    atom_indices = features.create_atoms(molecule, atoms)
    neighbors = features.create_ijbonddict(molecule, bonds)
    atom_features = features.atom_features(atom_indices, neighbors, 2, fingerprints, edges)
    chemical_fp, _ = features.get_fingerprints(molecule, 2)
    adjacency = features.create_adjacency(molecule)
    if len(fingerprints) != n_features:
        raise ValueError("The substrate creates unseen DLTKcat molecular fingerprint tokens.")
    peptides = []
    for key, sequence in sequences.items():
        peptides.append(features.split_sequence(sequence, 3, words))
        if len(words) != n_words:
            raise ValueError(f"{key} creates unseen DLTKcat sequence tokens.")

    # The upstream batch converter offsets atom and peptide token IDs by one,
    # reserving zero for padding even on same-length panels.
    t_norm, inv_norm = temperature_features(temperature_c)
    predictions = []
    with torch.inference_mode():
        for start in range(0, len(peptides), 16):
            batch = peptides[start:start + 16]
            count = len(batch)
            inputs = [[atom_features] * count, [adjacency] * count, [chemical_fp] * count, batch,
                      [np.array([inv_norm])] * count, [np.array([t_norm])] * count]
            atoms, atoms_mask, adj, fp, amino, amino_mask, inv_t, temp = batch2tensor(inputs, False, "cpu")
            pred = network(atoms, atoms_mask, adj, amino, amino_mask, fp, inv_t, temp)
            predictions.extend(pred.reshape(-1).tolist())
    return {name: 10 ** value for name, value in zip(sequences, predictions, strict=True)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("panel", "assay", "shared", "parents", "source", "checkpoint", "out"):
        parser.add_argument("--" + flag, type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.shared.parent))
    from activity import prepare, write_report
    import torch

    torch.set_num_threads(2)
    context, sequences = prepare(args.panel, args.assay, args.parents)
    temperature = context["temperature_c"]
    scores = predict(args.source.parent.parent, args.checkpoint, sequences, context["substrate_smiles"], temperature)
    overlap = {
        "P26208": "No exact wild-type sequence or any of the six published reference-panel sequences found in the released training CSV. Homolog and study overlap unknown.",
        "Q72LF2": "The wild-type sequence, trehalose and the 70 °C kcat of 343 s^-1 occur in both the released train and test tables. The three reference-panel substitutions have no exact training sequence match.",
    }
    write_report(args.out, context, method="dltkcat-activity@1", predictions={"kcat": scores},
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
