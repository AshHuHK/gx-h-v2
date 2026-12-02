"""Compare measured sugar hydrolysis and post-incubation evidence with the requested conditions."""
import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import sys


SNAPSHOTS = {
    "kinetics": ("BRENDA 2026.1 and SABIO-RK 2026-12-02 public kinetic index",
                 "1d1b2156e7698581e1b1ba42d9f19f4e1a6b3a38e1aa9e12eb8b85c48038d0e6"),
    "catlog": ("CatLog 2026-10-30", "f1dcc9087f9c27e81d4d8bcf4b34c2eb95a141354ba4f7ca0e9beac93e6a3c1d"),
    "stability": ("BRENDA 2026.1 temperature_stability",
                  "f58eb18241837fda0c9f8c2009ae593b101fb81fbd8398858329a969f15f6cd3"),
}


def same_point(value, target):
    # Only absorb floating-point conversion noise, never extrapolate between measurements.
    return type(value) in (float, int) and math.isclose(value, target, rel_tol=0, abs_tol=1e-8)


def assess_candidate(candidate, conditions, observations):
    digest = candidate["sequence_sha256"]
    catalog_hashes = {row["sequence_sha256"] for row in observations
                      if row.get("canonical_sequence_reference") and row.get("sequence_sha256")}
    if not catalog_hashes:
        identity = "no_reference_sequence_in_matched_records"
    elif digest in catalog_hashes:
        identity = "matches_reference_sequence"
    else:
        identity = "reference_sequence_mismatch"

    for row in observations:
        ph_matches = "ph" not in conditions or same_point(row.get("ph"), conditions["ph"])
        row["at_requested_assay_conditions"] = (
            ph_matches and same_point(row.get("temperature_c"), conditions["target_temperature_c"]))
        row["activity_support"] = "context_only"
        if row["at_requested_assay_conditions"] and row.get("measured_catalytic_rate"):
            row["activity_support"] = "preparation_only"
            if row.get("activity_at_assay_temperature") and row.get("attribution") == "accession_linked_assay":
                if row.get("sequence_verified") and row.get("sequence_sha256") == digest:
                    row["activity_support"] = "assayed_sequence"
                elif (identity != "reference_sequence_mismatch" and not row.get("sequence_verified")
                      and row.get("sequence_sha256") in (None, digest)):
                    row["activity_support"] = "wild_type_accession"
        # A holding pH, when requested, must be known for the incubation itself.
        row["matches_requested_hold"] = bool(
            "hold_minutes" in conditions
            and same_point(row.get("hold_temperature_c"), conditions["target_temperature_c"])
            and same_point(row.get("hold_minutes"), conditions["hold_minutes"])
            and ("ph" not in conditions or same_point(row.get("hold_ph"), conditions["ph"])))

    levels = Counter(row["activity_support"] for row in observations)
    level = next((key for key in ("assayed_sequence", "wild_type_accession", "preparation_only")
                  if levels[key]), "insufficient_evidence")
    supporting = [row for row in observations if row["activity_support"] != "context_only"]
    relevant = sorted(observations, key=lambda row: (
        row["activity_support"] == "context_only", not row["matches_requested_hold"],
        not row.get("substrate_match"), row.get("temperature_c") is None, not row["at_requested_assay_conditions"],
        row["source"], row["source_record_id"]))
    holds = [row for row in observations if row.get("measurement_kind") in ("thermal_stability", "residual_activity")]
    matched_holds = [row for row in holds if row["matches_requested_hold"]]
    fields = ("source", "source_record_id", "measurement_kind", "value", "unit", "temperature_c", "ph",
              "substrate", "reaction_identity", "reaction_evidence", "construct", "attribution",
              "activity_support", "pmid", "doi", "modifiers", "hold_temperature_c", "hold_ph", "hold_minutes",
              "residual_percent", "residual_relation", "residual_bound_percent", "residual_approximate_percent",
              "qualitative_outcome")

    def summary(row):
        return {key: row[key] for key in fields if row.get(key) is not None}

    records = sorted({(row["source"], row["source_record_id"]) for row in observations})
    return {
        **candidate, "reference_sequence_check": identity, "reference_sequence_hashes": sorted(catalog_hashes),
        "activity_support": level, "n_observations": len(observations),
        "records_by_source": dict(Counter(source for source, _ in records)),
        "n_at_target_rate_observations": len(supporting),
        "activity_evidence": [summary(row) for row in supporting],
        "context_examples": [summary(row) for row in relevant if row["activity_support"] == "context_only"][:5],
        "n_stability_observations": len(holds), "n_matching_hold_observations": len(matched_holds),
        "hold_evidence": [summary(row) for row in matched_holds],
    }


def digest_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("candidates", "conditions", "kinetics", "catlog", "stability", "contract", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.contract.resolve().parent))
    import catlog
    import kinetics
    import thermal_stability
    from contract import parse_candidates, parse_conditions

    rhea_id, candidates = parse_candidates(json.loads(args.candidates.read_bytes()))
    conditions = parse_conditions(json.loads(args.conditions.read_bytes()))
    accessions = [row["accession"] for row in candidates]
    observations = {accession: [] for accession in accessions}
    sources = []
    for key, reader in (("kinetics", kinetics), ("catlog", catlog), ("stability", thermal_stability)):
        path = getattr(args, key)
        label, expected = SNAPSHOTS[key]
        if digest_file(path) != expected:
            raise ValueError(f"Unexpected version of {label}: {path.name}")
        records = reader.search(path, rhea_id, accessions)
        for accession in accessions:
            observations[accession].extend(records[accession])
        sources.append({"snapshot": label, "file": path.name, "sha256": expected})

    summaries = [assess_candidate(row, conditions, observations[row["accession"]]) for row in candidates]
    args.out.mkdir(exist_ok=True, parents=True)
    rows_path = args.out / "evidence.jsonl"
    with rows_path.open("w", encoding="utf-8") as output:
        for rows in observations.values():
            for row in rows:
                output.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
    report = {
        "schema": "gx.enzyme_thermal_evidence/1", "rhea_id": rhea_id, "conditions": conditions,
        "candidate_input_sha256": digest_file(args.candidates), "conditions_input_sha256": digest_file(args.conditions),
        "sources": sources, "n_candidates": len(summaries),
        "n_sequence_supported": sum(row["activity_support"] == "assayed_sequence" for row in summaries),
        "n_accession_supported": sum(row["activity_support"] == "wild_type_accession" for row in summaries),
        "candidates": summaries, "evidence_file": rows_path.name, "evidence_sha256": digest_file(rows_path),
        "interpretation": [
            "Positive rates support the stated substrate and measured preparation at the recorded assay conditions. "
            "Product stereochemistry is only established where the source resolves it.",
            "Candidate counts are exclusive. A wild-type accession link can support a parent while the sequence "
            "of the physical preparation remains unverified. A curated reference sequence is identified separately.",
            "Rows are source observations. Multiple parameters, or multiple databases citing the same experiment, "
            "do not provide independent replications. Missing evidence leaves activity unknown.",
            "Post-incubation observations describe the reported preparation and readout. A matched hold alone "
            "does not establish that hydrolysis continued at that temperature throughout the hold.",
        ],
    }
    (args.out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                                          encoding="utf-8")


if __name__ == "__main__":
    main()
