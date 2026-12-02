"""Score natural protein panels with the versioned EzHit and ProtT5 implementations."""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys


def select_sequences(path, query, expected_digest, fasta):
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected_digest:
            raise ValueError("Selected FASTA differs from the registered source pool")
    window = query.get("pool_slice")
    requested = list(query.get("accessions", []))
    selected = set(requested)
    sequences = {}
    pool_size = 0
    for offset, (header, sequence) in enumerate(fasta(path)):
        pool_size += 1
        accession, *metadata = header.split()
        if window and window["offset"] <= offset < window["offset"] + window["limit"]:
            requested.append(accession)
        elif accession not in selected:
            continue
        version = next((int(v[3:]) for v in metadata if v.startswith("SV=")), None)
        sequences[accession] = (version, sequence)
    return requested, sequences, pool_size


def write_json(path, doc):
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                    encoding="utf-8")


def run(args):
    sys.path.insert(0, str(args.features.resolve().parents[3]))
    contract = runpy.run_path(str(args.contract))
    doc = json.loads(args.query.read_bytes())
    contract["validate_query"](doc)
    source = doc.get("source_pool", "s288c")
    pool_id, pool_digest = contract["POOLS"][source]
    pool_path = args.yeast_fasta if source == "s288c" else args.author_fasta
    requested, sequences, pool_size = select_sequences(
        pool_path, doc, pool_digest, runpy.run_path(str(args.fasta_reader))["fasta"])
    present = [ac for ac in requested if ac in sequences]
    reaction = json.loads(args.reactions.read_bytes())["reactions"][str(doc["rhea_id"])]
    direction = doc.get("preserve_direction", True)
    rows = []
    seeds = [40, 41, 42, 43, 44]
    probabilities = [f"seed_{seed}" for seed in seeds]
    summary = ["EZHit_probability", "EZHit_probability_std", "EZHit_ensemble_MI"]
    fields = ["rank", "accession", "sequence_sha256", "sequence_version", "length",
              "encoded_residues", *summary, *probabilities]
    if present:
        import torch
        torch.set_num_threads(min(2, max(1, int(os.environ.get("OMP_NUM_THREADS", 2)))))
        torch.set_num_interop_threads(1)
        vectors, details = runpy.run_path(str(args.features))["protein_vectors"](
            [sequences[ac][1] for ac in present], args.cache_dir, args.prott5.parent)
        scores = runpy.run_path(str(args.scoring))["score_batch"](
            args.predict.parent, args.heads, [reaction["smiles"]] * len(present), vectors,
            preserve_direction=direction)
        for ac, features, score in zip(present, details, scores, strict=True):
            version, seq = sequences[ac]
            rows.append({"accession": ac, "sequence_sha256": features["sequence_sha256"],
                         "sequence_version": version, "length": len(seq),
                         "encoded_residues": features["encoded_residues"],
                         **{key: score[key] for key in summary},
                         **dict(zip(probabilities, score["seed_probabilities"], strict=True))})
    rows.sort(key=lambda row: (-row["EZHit_probability"], row["accession"]))
    for rank, row in enumerate(rows, 1):
        row["rank"] = rank

    args.out.mkdir(parents=True, exist_ok=True)
    top_k = doc.get("top_k", 20)
    missing = [{"accession": ac, "reason": "outside_source_pool"} for ac in requested if ac not in sequences]
    report = {
        "schema": "gx.enzyme_ezhit/1", "query": doc, "reaction": reaction, "rhea_release": json.loads(args.reactions.read_bytes())["release"],
        "preserve_direction": direction, "source_pool": pool_id, "pool_sha256": pool_digest,
        "pool_size": pool_size, "requested": requested, "n_requested": len(requested),
        "n_scored": len(rows), "unscored": missing, "top_k": top_k,
        "top": [row["accession"] for row in rows[:top_k]], "ranking": rows,
        "unique_scored_sequences": len({row["sequence_sha256"] for row in rows}),
        "n_truncated": sum(row["encoded_residues"] < row["length"] for row in rows),
        "source_commit": "fc8f7db48548d4b7ab2874e48db476020dc28516",
        "bundle_id": "public-20261202",
        "checkpoint_revision": "bdf191340a19aef46d92b641508915e0fa29b6e0",
        "seeds": seeds, "device": "cpu",
        "limits": "Predicted reaction compatibility for the scored panel. Temperature, catalytic kinetics and activity were unmeasured."
    }
    if "pool_slice" in doc:
        end = doc["pool_slice"]["offset"] + len(requested)
        report["next_offset"] = end if end < pool_size else None
    write_json(args.out / "report.json", report)
    write_json(args.out / "ranking.json", {
        "schema": "gx.enzyme_ranking/1", "method": contract["METHOD"], "rhea_id": doc["rhea_id"],
        "direction": reaction["direction"], "preserve_direction": direction,
        "source_pool": pool_id, "pool_sha256": pool_digest, "pool_size": pool_size,
        "scored_count": len(rows), "k": top_k, "unscored": missing,
        "ranked": [{"accession": row["accession"], "sequence_sha256": row["sequence_sha256"],
                    "score": row["EZHit_probability"]} for row in rows]
    })
    with (args.out / "ranked.tsv").open("w", encoding="ascii", newline="") as f:
        table = csv.DictWriter(f, delimiter="\t", lineterminator="\n", fieldnames=fields)
        table.writeheader()
        table.writerows(rows)
    with (args.out / "selected.fasta").open("w", encoding="ascii") as f:
        for ac in present:
            version, seq = sequences[ac]
            suffix = f" SV={version}" if version is not None else ""
            f.write(f">{ac}{suffix}\n{seq}\n")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("query", "out", "contract", "reactions", "yeast-fasta", "author-fasta",
                 "fasta-reader", "features", "scoring", "predict", "prott5", "cache-dir"):
        cli.add_argument("--" + name, type=Path, required=True)
    cli.add_argument("--heads", type=Path, nargs=5, required=True)
    run(cli.parse_args())
