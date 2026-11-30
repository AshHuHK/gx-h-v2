"""Propose an unlabeled Nth1 panel using two distinct sources of sequence compatibility."""
import argparse
import hashlib
import importlib.util
import json
import math
import sys
from pathlib import Path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return (json.dumps(value, indent=2, allow_nan=False) + "\n").encode()


def read_module(file, name):
    spec = importlib.util.spec_from_file_location(name, file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def first_distinct_sites(rows):
    """Take at most three different positions with positive support per strategy."""
    picked = set()
    choices = []
    for rank, row in enumerate(rows, 1):
        if not math.isfinite(row["score"]):
            raise ValueError("Nonfinite proposal score.")
        pos = row["position"]
        if row["score"] <= 0 or pos in picked:
            continue
        choices.append((rank, row))
        picked.add(pos)
        if len(choices) == 3:
            break
    return choices


def variant_id(row):
    return f"{row['wild_type']}{row['position']}{row['mutant']}"


def propose(args):
    helpers = Path(args.geometry)
    sys.path.insert(0, str(helpers.parent))
    from geometry import site_evidence
    from homolog import rank_homologs
    from proteinmpnn import rank_structure
    mapping_owner = read_module(args.panel_helper, "registered_panel")
    parent_bytes = Path(args.parent).read_bytes()
    parent = json.loads(parent_bytes)
    if (parent.get("schema"), parent.get("accession"), parent.get("rhea_id")) != (
        "gx.food_trehalase_parent/1", "P32356", 32676,
    ):
        raise ValueError("Expected the selected S288C Nth1 parent for alpha,alpha-trehalose hydrolysis.")
    source = json.loads(Path(args.parents).read_bytes())["parents"][parent["accession"]]
    sequence, structure = source["sequence"], Path(args.structure).read_bytes()
    sequence_sha, structure_sha = digest(sequence.encode("ascii")), digest(structure)
    if (sequence_sha, structure_sha) != (parent.get("sequence_sha256"), parent.get("structure_sha256")):
        raise ValueError("The supplied sequence or structure differs from the selected parent.")
    mapping = next((s for s in source["structures"]
                    if s["sha256"] == structure_sha and s["chain"] == parent["chain"]), None)
    if not mapping:
        raise ValueError("The chain and structure digest have no registered Nth1 residue map.")
    normalized = mapping_owner.backbone(structure, mapping, sequence)
    coords, sites, geometry = site_evidence(normalized, mapping, sequence, args.sugar, args.complex, mapping_owner.AMINO)
    natural, natural_meta = rank_homologs(sequence, set(sites))
    mpnn, mpnn_meta = rank_structure(sequence, coords, set(sites), args.source, args.checkpoint)
    strategies = {"homolog_consensus": (natural, natural_meta), "proteinmpnn": (mpnn, mpnn_meta)}
    variants = {}
    nominated = {}
    strategy_summaries = {}
    for strategy, (rows, metadata) in strategies.items():
        if not rows:
            raise ValueError(f"{strategy} returned no scorable substitutions for this Nth1 backbone.")
        ranked_ids = [variant_id(r) for r in rows]
        selections = first_distinct_sites(rows)
        strategy_summaries[strategy] = {
            "metadata": metadata, "n_ranked": len(rows), "ranking_sha256": digest(encode(rows)),
            "selected": [ranked_ids[rank - 1] for rank, _ in selections],
        }
        for rank, row in selections:
            pos = row["position"]
            if pos not in sites or row["wild_type"] != sequence[pos-1]:
                raise ValueError("Proposal coordinates do not match the filtered parent sequence.")
            name = variant_id(row)
            variants[name] = dict(id=name, position=pos, wild_type=row["wild_type"], mutant=row["mutant"])
            nominated.setdefault(name, {})[strategy] = {"rank": rank, **row}
    if not variants:
        raise ValueError("No single substitution had positive support under either proposal rule.")
    panel = {"schema": "gx.glycosidase_stability_panel/1", "parent_id": parent["accession"],
             "chain": parent["chain"], "sequence_sha256": sequence_sha, "variants": list(variants.values())}
    # A mutation can have evidence from both sources even if only one nominated it.
    cross_scores = {name: {} for name in variants}
    for strategy, (rows, _) in strategies.items():
        for rank, row in enumerate(rows, 1):
            name = variant_id(row)
            if name in cross_scores:
                cross_scores[name][strategy] = {"rank": rank, "score": row["score"]}
    panel_bytes = encode(panel)
    report = {
        "schema": "gx.food_trehalase_proposal/1", "parent_id": parent["accession"],
        "chain": parent["chain"], "sequence_sha256": sequence_sha, "structure_sha256": structure_sha,
        "parent_sha256": digest(parent_bytes), "panel_sha256": digest(panel_bytes),
        "rhea_id": parent["rhea_id"], "conditions": parent["conditions"], "n_variants": len(variants),
        "selection_rule": "Top three positive-scoring distinct positions separately in each route, then union identical substitutions. Rankings are computed before thermal or activity models.",
        "claim_scope": "Hypotheses for screening. Neither proposal score estimates temperature tolerance or activity. Related species are phylogenetically correlated. ThermoMPNN and SA-MPNN both reuse ProteinMPNN representations.",
        "eligibility": geometry, "strategies": strategy_summaries,
        "rows": [dict(**v, structure_evidence=sites[v["position"]], nominations=nominated[n],
                      all_available_proposal_scores=cross_scores[n]) for n, v in variants.items()],
    }
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "panel.json").write_bytes(panel_bytes)
    (out / "report.json").write_bytes(encode(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for argument in ("parent", "structure", "parents", "geometry", "panel-helper", "sugar", "complex", "source", "checkpoint", "out"):
        parser.add_argument("--" + argument, required=True)
    propose(parser.parse_args())
