"""Calculate errors for a batch of physical voltage readings and emit two deliberate negative controls."""
import csv
import hashlib
import json
from pathlib import Path
import sys


def fixture_key(member):
    # Each test entity is a single instrument label. Its directed canonical form has one possible rotation.
    monomer, = member["monomers"]
    descriptor = dict(member, monomers=[dict(monomer, modifications=monomer.get("modifications", []))])
    data = json.dumps(descriptor, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def main(batch_path, sample_path, stage, destination):
    raw = Path(batch_path).read_bytes()
    batch = json.loads(raw)
    with Path(sample_path).open(newline="") as stream:
        samples = list(csv.DictReader(stream))
    wanted = {"signed": (0, 1, 2, 3), "absolute": (1, 2, 3, 0)}[stage]
    entities = {row["record_id"]: fixture_key(row["member"]) for row in batch["records"]}
    metrics = []
    for slot, index in enumerate(wanted):
        record_id = f"sample-{index + 1}"
        sample = samples[index]
        error = float(sample["reading_mV"]) - float(sample["reference_mV"])
        row = {"record_id": record_id, "member_key": entities[record_id],
               "error": error if stage == "signed" else abs(error)}
        if slot == 2:
            # The numeric measurement exists, but this participant belongs to a different source row.
            row["member_key"] = entities["sample-5"]
        if slot == 3:
            # The archive output declared the endpoint but contains no numeric measurement.
            row["error"] = None
        metrics.append(row)
    result = {"input_sha256": hashlib.sha256(raw).hexdigest(), "cohort_stage": stage, "rows": metrics}
    (Path(destination) / "error.json").write_text(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main(*sys.argv[1:])
