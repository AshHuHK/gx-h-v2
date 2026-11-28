"""Extract deposit-level crosswalk summaries from signed GX Job output files and check local RCSB totals."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path


def ranges(values):
    result = []
    for value in sorted(values):
        if result and value == result[-1][1] + 1:
            result[-1][1] = value
        else:
            result.append([value, value])
    return result


def chain_summary(chain):
    positions = chain["positions"]
    observed = [p for p in positions if p["observed"]]
    missing = [p for p in positions if not p["observed"]]
    offsets = Counter()
    for row in observed:
        endpoint = row["atom_site_author"]
        seq_id = endpoint["auth_seq_id"]
        if endpoint["pdbx_PDB_ins_code"] in {"?", "."} and seq_id.lstrip("-").isdigit():
            offsets[int(seq_id) - row["label_seq_id"]] += 1
    alt_sets = Counter(" ".join(r["named_alt_ids"]) for r in observed if r["named_alt_ids"])
    return {"label_asym_id": chain["label_asym_id"], "entity_id": chain["entity_id"],
            "declared": len(positions), "observed": len(observed),
            "observed_label_ranges": ranges(r["label_seq_id"] for r in observed),
            "missing_label_ranges": ranges(r["label_seq_id"] for r in missing),
            "missing_with_unknown_scheme_auth_number": sum(p["auth_seq_num"] == "?" for p in missing),
            "model1_atom_auth_minus_label_counts": dict(offsets), "named_alt_sets": dict(alt_sets)}


def summarize(receipt, source_dir):
    results = {}
    for job in receipt["samples"]:
        path = Path(job["state"]) / "artifacts" / job["run_id"] / "jobs" / job["job_id"] / "files/polymer-records.json"
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != job["output_sha256"]:
            raise ValueError(f"Named output mismatch in {job['job_id']}")
        result = json.loads(raw)
        entry = result["entry"]
        metadata = (source_dir / (entry + ".json")).read_bytes()
        info = json.loads(metadata)
        counts = info["rcsb_entry_info"]
        archived = (counts["deposited_polymer_monomer_count"], counts["deposited_modeled_polymer_monomer_count"])
        if info["rcsb_id"] != entry or archived != (result["declared_positions"], result["observed_positions"]):
            raise ValueError(f"RCSB counts disagree for {entry}")
        results[entry] = {"job_id": job["job_id"], "output_ref": job["output_ref"], "metrics": job["metric_refs"],
                          "rcsb_metadata_sha256": hashlib.sha256(metadata).hexdigest(),
                          "rcsb_declared_modeled": list(archived), "chains": [chain_summary(c) for c in result["chains"]],
                          "disulfide_rows": [{"id": d["id"], "partners": [
                              [p["label_asym_id"], p["label_seq_id"], p["auth_seq_id"], p["label_atom_id"],
                               p["model_1_atom_alt_ids"], p["symmetry"]] for p in d["partners"]]}
                              for d in result["disulfides"]]}
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipt", type=Path)
    parser.add_argument("source_dir", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    result = summarize(json.loads(args.receipt.read_bytes()), args.source_dir)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
