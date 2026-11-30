"""Rank single substitutions on the registered Nth1 backbone with native ProteinMPNN."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import numpy as np


ALPHABET = "ACDEFGHIKLMNPQRSTVWY"
SEED = 37
MAX_SITES = 16


def rank_structure(sequence, coords, eligible_positions, source_path, weights_path):
    """Use native site-conditional log odds on one fixed decoding order per position."""
    source, weights = Path(source_path).resolve(), Path(weights_path).resolve()
    mapped_positions = sorted(coords)
    if not mapped_positions:
        raise ValueError("ProteinMPNN requires a mapped backbone.")
    first, last = mapped_positions[0], mapped_positions[-1]
    if mapped_positions != list(range(first, last + 1)) or not 1 <= first <= last <= len(sequence):
        raise ValueError("Expected one contiguous backbone in the parent sequence numbering.")
    eligible = sorted(set(eligible_positions))
    if not eligible or not set(eligible).issubset(coords):
        raise ValueError("Expected mapped eligible Nth1 positions.")
    # Equal-count strata spread the CPU budget across eligible positions with no model-score selection.
    site_count = min(MAX_SITES, len(eligible))
    sites = [eligible[(2 * i + 1) * len(eligible) // (2 * site_count)] for i in range(site_count)]
    indices = {pos - first for pos in sites}
    wt = sequence[first - 1:last]
    name = "Nth1"
    record = {
        "name": name, "num_of_chains": 1, "seq": wt, "seq_chain_A": wt,
        "coords_chain_A": {
            atom + "_chain_A": [list(coords[pos][atom]) for pos in mapped_positions]
            for atom in ("N", "CA", "C", "O")
        },
    }
    with tempfile.TemporaryDirectory(prefix="nth1-proteinmpnn-") as tmp:
        folder = Path(tmp)
        structure, fixed = folder / "structure.jsonl", folder / "fixed.jsonl"
        structure.write_text(json.dumps(record, allow_nan=False) + "\n")
        fixed.write_text(json.dumps({name: {"A": [i+1 for i in range(len(wt)) if i not in indices]}}) + "\n")
        command = [
            sys.executable, "-B", str(source), "--jsonl_path", str(structure),
            "--fixed_positions_jsonl", str(fixed), "--out_folder", tmp,
            "--path_to_model_weights", str(weights.parent), "--model_name", weights.stem,
            "--conditional_probs_only", "1", "--seed", str(SEED), "--suppress_print", "1",
        ]
        env = os.environ.copy()
        env["CUDA_VISIBLE_DEVICES"] = ""
        env.setdefault("OMP_NUM_THREADS", "2")
        env.setdefault("MKL_NUM_THREADS", env["OMP_NUM_THREADS"])
        subprocess.run(command, check=True, env=env)
        with np.load(folder / "conditional_probs_only" / (name + ".npz"), allow_pickle=False) as native:
            if set(np.flatnonzero(native["design_mask"])) != indices:
                raise ValueError("Native ProteinMPNN mapped different design positions.")
            if "".join((ALPHABET + "X")[i] for i in native["S"]) != wt:
                raise ValueError("Native ProteinMPNN sequence disagrees with the mapped parent.")
            log_p = native["log_p"][0]
    rows = []
    for pos in sites:
        index = pos - first
        native = wt[index]
        values = log_p[index]
        if not np.all(np.isfinite(values)) or not np.isclose(np.exp(values).sum(), 1.0):
            raise ValueError(f"Native ProteinMPNN returned invalid probabilities at position {pos}.")
        for aa_index, mutant in enumerate(ALPHABET):
            if mutant != native:
                rows.append({
                    "position": pos, "wild_type": native, "mutant": mutant,
                    "score": float(values[aa_index] - values[ALPHABET.index(native)]),
                })
    rows.sort(key=lambda row: (-row["score"], row["position"], row["mutant"]))
    metadata = {
        "model": "ProteinMPNN", "checkpoint": weights.name,
        "source_url": "https://github.com/dauparas/ProteinMPNN",
        "upstream_files_sha256": {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (source, source.with_name("protein_mpnn_utils.py"), weights)
        },
        "estimator": "native conditional_probs_only, ln P(mutant | WT context, backbone) - ln P(WT | WT context, backbone)",
        "claim": "sequence compatibility with the supplied single-chain backbone",
        "seed": SEED, "decoding_orders": 1, "device": "cpu", "inference_backbone_noise_angstrom": 0.0,
        "first_mapped_position": first, "last_mapped_position": last, "eligible_site_count": len(eligible),
        "site_sampling": "middle index of each of up to 16 equal-count strata of eligible canonical positions",
        "scored_positions": sites, "substitutions_scored": len(rows),
    }
    return rows, metadata
