"""Choose an experimentally characterized neutral trehalase from a jointly ranked yeast panel."""

import argparse
import hashlib
import json
import math
from pathlib import Path
import sys


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_json(path):
    return json.loads(path.read_bytes())


def check_join(shortlist, rerank, thermal, conditions, literature, args, contract):
    if (shortlist.get("schema") != "gx.glycosidase_yeast_shortlist/1"
            or shortlist.get("direction") != "LR" or shortlist.get("source_pool") != "s288c"
            or shortlist.get("taxid") != literature["taxid"] or shortlist.get("reference") != literature["reference"]
            or shortlist["query_rhea_id"] != literature["rhea_id"] or shortlist["reaction"]["lr"] != literature["rhea_id"]):
        raise ValueError("The shortlist must rank S288C sequences for forward trehalose hydrolysis.")
    if rerank.get("schema") != "gx.enzyme_ezhit/1":
        raise ValueError("Expected a complete EzHit reranking report.")
    rhea_id, selected = contract.parse_candidates(rerank)
    rows = shortlist["ranking"]
    shortlist_ids = [r["accession"] for r in rows]
    if (len(rows) < 2 or len(rows) != len(set(shortlist_ids))
            or [r["rank"] for r in rows] != list(range(1, len(rows) + 1))
            or len(rows) != shortlist["top_k"] or len(rows) != shortlist["n_selected"]):
        raise ValueError("Supply a comparative shortlist with consecutive ranks for distinct proteins.")
    if (rhea_id != literature["rhea_id"] or shortlist["reaction"]["smiles"] != rerank["reaction"]["smiles"]
            or rerank["query"].get("source_pool", "s288c") != "s288c" or rerank["source_pool"] != shortlist["reference"]
            or rerank["preserve_direction"] is not True or rerank["pool_sha256"] != shortlist["pool_sha256"]
            or rerank["query"]["accessions"] != shortlist_ids or rerank["requested"] != shortlist_ids
            or rerank["unscored"] or len(selected) != len(rows)):
        raise ValueError("EzHit must score the complete submitted yeast shortlist for the same directed reaction.")
    hashes = {row["accession"]: row["sequence_sha256"] for row in rows}
    if {row["accession"]: row["sequence_sha256"] for row in selected} != hashes:
        raise ValueError("EzHit and the yeast shortlist identify different proteins or sequences.")
    if (thermal.get("schema") != "gx.enzyme_thermal_evidence/1" or thermal["rhea_id"] != rhea_id
            or thermal["conditions"] != conditions or thermal["candidate_input_sha256"] != digest(args.rerank.read_bytes())
            or thermal["conditions_input_sha256"] != digest(args.conditions.read_bytes())
            or thermal["n_candidates"] != len(selected)
            or [{"accession": r["accession"], "sequence_sha256": r["sequence_sha256"]} for r in thermal["candidates"]] != selected):
        raise ValueError("Thermal evidence must refer to this exact reranking, conditions artifact and candidate set.")


def examine(shortlist, rerank, thermal, records):
    ezhit = {r["accession"]: r for r in rerank["ranking"]}
    assays = {r["accession"]: r for r in thermal["candidates"]}
    examined = []
    for row in shortlist["ranking"]:
        accession = row["accession"]
        score = ezhit[accession]
        if score["length"] != row["length"] or not 0 < score["encoded_residues"] <= row["length"]:
            raise ValueError(f"EzHit and Horizyn sequence lengths disagree for {accession}.")
        if not math.isfinite(row["score"]) or not 0 <= score["EZHit_probability"] <= 1:
            raise ValueError(f"Invalid model score for {accession}.")
        ref = records.get(accession)
        if ref is not None and ref["sequence_sha256"] != row["sequence_sha256"]:
            raise ValueError(f"{accession} sequence differs from the curated taxon reference.")
        if ref is None:
            reason = "The supplied literature records do not establish a characterized neutral trehalase."
        elif ref["enzyme_class"] != "cytosolic_neutral_trehalase":
            reason = "The identified enzyme is an acid trehalase; the requested parent is a cytosolic neutral isoenzyme."
        elif ref["preparation"] != "purified_protein":
            reason = "Gene-linked evidence supports trehalase function; the requested purified-enzyme characterization is unresolved."
        else:
            reason = None
        assay = assays[accession]
        coverage = {key: assay[key] for key in (
            "activity_support", "reference_sequence_check", "n_observations", "n_at_target_rate_observations",
            "activity_evidence", "n_stability_observations", "n_matching_hold_observations", "hold_evidence")}
        examined.append({
            "accession": accession, "sequence_sha256": row["sequence_sha256"], "length": row["length"],
            "horizyn_rank_s288c": row["rank"], "horizyn_rank_global": row["global_rank"], "horizyn_score": row["score"],
            "ezhit_rank": score["rank"], "ezhit_probability": score["EZHit_probability"],
            "ezhit_encoded_residues": score["encoded_residues"], "ezhit_truncated": score["encoded_residues"] < row["length"],
            "literature": ref, "target_condition_evidence": coverage, "meets_parent_criteria": reason is None,
            "exclusion_reason": reason,
        })
    return examined


def selection_key(candidate):
    evidence = candidate["target_condition_evidence"]["activity_support"]
    # Only activity attributable to this sequence or accession can strengthen the choice.
    support_order = {"assayed_sequence": 0, "wild_type_accession": 1,
                     "preparation_only": 2, "insufficient_evidence": 2}
    return support_order[evidence], candidate["ezhit_rank"], candidate["horizyn_rank_s288c"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("shortlist", "rerank", "thermal", "conditions", "literature", "parents", "structure", "contract", "out"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.contract.resolve().parent))
    import contract

    shortlist, rerank, thermal = (read_json(path) for path in (args.shortlist, args.rerank, args.thermal))
    conditions = contract.parse_conditions(read_json(args.conditions))
    if conditions.get("ph") != 7 or "hold_minutes" not in conditions:
        raise ValueError("This neutral-pH selection requires pH 7 and a specified hold time.")
    literature = read_json(args.literature)
    check_join(shortlist, rerank, thermal, conditions, literature, args, contract)
    comparisons = examine(shortlist, rerank, thermal, literature["entries"])
    eligible = sorted((c for c in comparisons if c["meets_parent_criteria"]), key=selection_key)
    if not eligible:
        raise ValueError("No shortlisted enzyme has the required purified neutral-trehalase evidence.")
    best = eligible[0]
    accession = best["accession"]
    parent = read_json(args.parents)["parents"].get(accession)
    if parent is None:
        raise ValueError(f"Selected {accession} has no registered structure. Register coordinates for this parent.")
    if digest(parent["sequence"].encode("ascii")) != best["sequence_sha256"]:
        raise ValueError(f"Selected {accession} differs from the registered full-length sequence.")
    coordinates = args.structure.read_bytes()
    structure_sha256 = digest(coordinates)
    mapping = next((s for s in parent["structures"] if s["sha256"] == structure_sha256), None)
    if mapping is None:
        raise ValueError(f"Supplied coordinates do not match the selected parent {accession}.")
    output = {
        "schema": "gx.food_trehalase_parent/1", "accession": accession, "parent_id": accession, "gene": best["literature"]["gene"],
        "rhea_id": literature["rhea_id"], "taxid": literature["taxid"], "reaction": shortlist["reaction"],
        "conditions": conditions, "sequence_sha256": best["sequence_sha256"], "sequence_source": parent["source"],
        "sequence_reference": shortlist["reference"], "chain": mapping["chain"], "structure_sha256": structure_sha256,
        "structure_source": mapping["source"], "structure_kind": mapping["structure_kind"], "structure_mapping": mapping,
        "n_candidates_examined": len(comparisons), "n_purified_neutral_candidates": len(eligible),
        "rationale": "Selected from the actual S288C panel using purified cytosolic neutral trehalase activity. "
                     "Among eligible proteins, prefer target-condition activity attributable to the sequence or accession, "
                     "then the EzHit rank and the yeast-restricted Horizyn rank. Coordinate availability is checked after selection.",
        "selected_evidence": best["literature"], "target_condition_evidence": best["target_condition_evidence"],
        "target_condition_interpretation": "Rate observations refer to assay temperature and pH. Post-hold observations "
                                           "refer to the recorded preparation and readout. Missing measurements leave activity unknown.",
        "comparisons": comparisons, "source_sha256": {name: digest(getattr(args, name).read_bytes())
            for name in ("shortlist", "rerank", "thermal", "conditions", "literature", "parents")},
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "structure.pdb").write_bytes(coordinates)
    (args.out / "parent.json").write_text(json.dumps(output, indent=2, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
