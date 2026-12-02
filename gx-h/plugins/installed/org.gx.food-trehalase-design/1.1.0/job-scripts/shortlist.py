"""Intersect a complete Horizyn reaction ranking with the reviewed S288C proteome."""
import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
import runpy
import sys


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def yeast_sequences(args, search, contract):
    sys.path.insert(0, str(args.fasta_reader.resolve().parents[3]))
    fasta = runpy.run_path(str(args.fasta_reader))["fasta"]
    source = json.loads(args.yeast_source.read_bytes())
    expected_id, expected_digest = contract["POOLS"]["s288c"]
    if (source["taxid"] != 559292 or source["pool_id"] != expected_id
            or source["pool_sha256"] != expected_digest or digest(args.yeast_fasta) != expected_digest):
        raise ValueError("The local S288C reference differs from the EzHit input pool.")
    author_digest = digest(args.author_fasta)
    if author_digest != search["pool_sha256"] or author_digest != contract["POOLS"]["horizyn_author"][1]:
        raise ValueError("The author FASTA differs from the scored Horizyn pool.")
    yeast = {title.split()[0]: sequence for title, sequence in fasta(args.yeast_fasta)}
    if len(yeast) != source["pool_count"]:
        raise ValueError("Wrong number of distinct accessions in the S288C pool.")

    identifiers = set()
    identical = set()
    mismatch = []
    for title, sequence in fasta(args.author_fasta):
        accession = title.split()[0]
        if accession in identifiers:
            raise ValueError(f"Duplicate accession in the author pool: {accession}")
        identifiers.add(accession)
        if accession in yeast:
            if sequence == yeast[accession]:
                identical.add(accession)
            else:
                mismatch.append(accession)
    return source, yeast, identifiers, identical, mismatch


def shortlist(args):
    search = json.loads(args.search.read_bytes())
    if (search["schema"] != "gx.enzyme_horizyn/1" or search["source_pool"] != "horizyn_author"
            or search["direction"] != "LR" or search["reaction"]["lr"] != search["query_rhea_id"]):
        raise ValueError("Expected the directed food-reaction report from a full Horizyn author search.")
    contract = runpy.run_path(str(args.ezhit_contract))
    source, yeast, unranked, identical, mismatch = yeast_sequences(args, search, contract)
    n_author = len(unranked)
    requested = search["top_k"]
    if (type(requested) is not int or not 1 <= requested <= n_author
            or len(search["ranking"]) != requested
            or n_author != search["n_scored"] or n_author != search["n_pool"]):
        raise ValueError("Incomplete author search or invalid requested shortlist size.")

    limit = min(requested, contract["MAX_BATCH"])
    previous = math.inf
    selected = []
    with args.ranking.open(encoding="ascii", newline="") as stream:
        reader = csv.DictReader(stream, delimiter="\t")
        if reader.fieldnames != ["rank", "accession", "score"]:
            raise ValueError("Expected the native rank, accession and score columns.")
        for rank, row in enumerate(reader, 1):
            accession = row["accession"]
            score = float(row["score"])
            if (rank != int(row["rank"]) or not math.isfinite(score) or score > previous
                    or accession not in unranked):
                raise ValueError(f"Invalid, duplicate or unsorted author ranking row {rank}.")
            unranked.remove(accession)
            previous = score
            if rank <= requested:
                prefix = search["ranking"][rank - 1]
                if (prefix["rank"], prefix["accession"], prefix["score"]) != (rank, accession, score):
                    raise ValueError("The ranked file and the author search report disagree.")
            if accession in identical and len(selected) < limit:
                sequence = yeast[accession]
                selected.append({
                    "rank": len(selected) + 1, "global_rank": rank, "accession": accession,
                    "score": score, "length": len(sequence),
                    "sequence_sha256": hashlib.sha256(sequence.encode("ascii")).hexdigest(),
                })
    if unranked:
        raise ValueError(f"The ranked file omits {len(unranked)} author proteins.")
    if not selected:
        raise ValueError("No sequence-identical S288C proteins in the scored author pool.")

    query = {"rhea_id": search["query_rhea_id"], "source_pool": "s288c",
             "accessions": [row["accession"] for row in selected], "top_k": len(selected)}
    contract["validate_query"](query)
    overlap = len(identical) + len(mismatch)
    report = {
        "schema": "gx.glycosidase_yeast_shortlist/1", "source_pool": "s288c",
        "taxid": source["taxid"], "reference": source["pool_id"], "pool_sha256": source["pool_sha256"],
        "author_pool_sha256": search["pool_sha256"], "ranking_tsv_sha256": digest(args.ranking),
        "search_report_sha256": digest(args.search), "query_rhea_id": query["rhea_id"],
        "reaction": search["reaction"], "direction": search["direction"],
        "n_author_scored": n_author, "n_author_outside_s288c": n_author - overlap,
        "n_s288c_reference": len(yeast), "n_s288c_absent_from_author": len(yeast) - overlap,
        "n_s288c_accession_matches": overlap, "n_s288c_exact_sequence_matches": len(identical),
        "n_s288c_sequence_mismatch": len(mismatch), "sequence_mismatch_accessions": sorted(mismatch),
        "requested_top_k": requested, "top_k": len(selected), "n_selected": len(selected),
        "ranking": selected,
        "selection": "First exact accession and full-length sequence matches in native rank order, capped at the downstream EzHit batch size.",
        "interpretation": "Horizyn scores estimate compatibility with the directed reaction. Enzyme annotation, pH, temperature and activity require separate evidence.",
    }
    args.out.mkdir(parents=True, exist_ok=True)
    for name, document in (("query.json", query), ("report.json", report)):
        (args.out / name).write_text(json.dumps(document, indent=2, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("ranking", "search", "yeast-fasta", "author-fasta", "yeast-source",
                 "fasta-reader", "ezhit-contract", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    shortlist(parser.parse_args())
