"""Project natural substitutions onto baker's yeast Nth1 using a frozen yeast panel."""

import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path


def rank_homologs(sequence, eligible_positions):
    """Rank majority alternate residues at caller-selected canonical P32356 positions."""
    data = json.loads(Path(__file__).with_name("nth1_homologs.json").read_text())
    if hashlib.sha256(sequence.encode("ascii")).hexdigest() != data["parent"]["sequence_sha256"]:
        raise ValueError("The frozen homolog alignment requires canonical P32356 sequence version 3.")
    eligible = set(eligible_positions)
    if any(type(pos) is not int or not 1 <= pos <= len(sequence) for pos in eligible):
        raise ValueError("Eligible positions must be 1-based integer positions on canonical P32356.")

    observations = defaultdict(list)
    for homolog in data["homologs"]:
        donor = homolog["sequence"]
        if hashlib.sha256(donor.encode("ascii")).hexdigest() != homolog["sequence_sha256"]:
            raise ValueError(f"Frozen UniProt sequence checksum mismatch for {homolog['accession']}")
        for parent_start, donor_start, length in homolog["alignment_blocks"]:
            for pos in range(parent_start, parent_start + length):
                if pos in eligible:
                    donor_pos = donor_start + pos - parent_start
                    observations[pos].append({
                        "accession": homolog["accession"],
                        "donor_position": donor_pos,
                        "residue": donor[donor_pos - 1],
                    })

    n_species = len(data["homologs"])
    rows = []
    complete = 0
    for pos, observed in observations.items():
        if len(observed) != n_species:
            continue
        complete += 1
        counts = Counter(item["residue"] for item in observed)
        mutant, votes = counts.most_common(1)[0]
        if mutant != sequence[pos - 1] and votes * 2 > n_species:
            rows.append({
                "position": pos,
                "wild_type": sequence[pos - 1],
                "mutant": mutant,
                "score": votes / n_species,
                "support_count": votes,
                "species_count": n_species,
                "residue_counts": dict(sorted(counts.items())),
                "alignment_observations": observed,
            })
    rows.sort(key=lambda row: (-row["score"], row["position"], row["mutant"]))
    metadata = {
        "source_dataset": "nth1_homologs.json",
        "uniref_cluster": data["cluster"],
        "homolog_accessions": [h["accession"] for h in data["homologs"]],
        "eligible_positions": len(eligible),
        "fully_covered_positions": complete,
        "ranked_alternates": len(rows),
        "ranking": "Strict alternative-residue majority in all five aligned species. Score is species fraction. Ties use ascending P32356 position.",
        "interpretation": "These closely related Saccharomyces sequences identify naturally observed hypotheses. The panel is not temperature-selected and the fraction is not a predicted stability or activity.",
    }
    return rows, metadata
