"""Generate test-channel descriptions or screen them using supplied calibration errors."""
import importlib.util
import json
from pathlib import Path
import sys


def generate(plan, canonical_member):
    descriptors = []
    for channel in plan["channels"]:
        label = {"symbol": f"sensor-row-{channel}", "stereochemistry": "fixture", "modifications": []}
        member = {"closure": {"kind": "head_tail"}, "monomers": [label]}
        descriptors.append((f"sample-{channel}", member))
    for tile in plan["tiles"]:
        units = [{"symbol": symbol, "stereochemistry": "instrument-tile"} for symbol in tile["pattern"]]
        closure = {"kind": "head_tail"}
        if "ports" in tile:
            closure = {"kind": "side_chain", "bond_class": tile["type"],
                       "endpoints": [{"position": p, "site": "symmetric-port"} for p in tile["ports"]]}
        descriptors.append((tile["name"], {"monomers": units, "closure": closure}))
    rows = [{"record_id": name, "member": member, "member_key": canonical_member(member)[0],
             "technical_status": "succeeded", "scientific_status": "unassessed"} for name, member in descriptors]
    return {"schema": "gx.candidate-cohort-batch/1", "stage": "issued", "route": plan["route"], "records": rows}


def screen(batch, errors):
    rows = []
    for row in batch["records"]:
        error = errors.get(row["record_id"])
        if error is None:
            rows.append(dict(row, technical_status="failed", scientific_status="unassessed"))
        else:
            rows.append(dict(row, technical_status="succeeded", scientific_status="positive" if abs(error) <= 3 else "negative"))
    return {**batch, "stage": "calibration", "records": rows}


if __name__ == "__main__":
    mode, *files, destination = sys.argv[1:]
    if mode == "generate":
        plan_path, identity_library = map(Path, files)
        spec = importlib.util.spec_from_file_location("cohort_identity", identity_library)
        identity = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(identity)
        batch = generate(json.loads(plan_path.read_bytes()), identity.canonical_member)
    else:
        batch = screen(*(json.loads(Path(path).read_bytes()) for path in files))
    (Path(destination) / "channels.json").write_text(json.dumps(batch))
