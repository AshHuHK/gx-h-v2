"""Carry the mined parent and prospective panel into matched food-trehalase comparisons."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy


def json_bytes(document):
    return (json.dumps(document, indent=2, allow_nan=False) + "\n").encode("utf-8")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def make_materials(parent_path, panel_path, panel_module, activity_module, out):
    parent = json.loads(Path(parent_path).read_bytes())
    panel_bytes = Path(panel_path).read_bytes()
    panel = json.loads(panel_bytes)
    if (parent.get("schema") != "gx.food_trehalase_parent/1" or parent.get("rhea_id") != 32676
            or parent.get("accession") != panel.get("parent_id")
            or parent.get("parent_id", parent["accession"]) != parent["accession"]
            or any(parent.get(key) != panel.get(key) for key in ("chain", "sequence_sha256"))):
        raise ValueError("The mined trehalase and proposed panel must identify the same reaction, parent, sequence and chain.")
    registered = runpy.run_path(str(panel_module))["parse_panel"](panel)
    if not any(s["sha256"] == parent["structure_sha256"] and s["chain"] == parent["chain"]
               for s in registered["structures"]):
        raise ValueError("The selected structure must be registered for the mined parent and chain.")
    if any(v["id"] == "WT" for v in panel["variants"]):
        raise ValueError("WT is reserved for the unmodified sequence.")
    conditions = parent["conditions"]
    assay = {"schema": "gx.glycosidase_activity_assay/1", "parent_id": parent["accession"],
             "substrate_id": "CHEBI:16551", "temperature_c": conditions["target_temperature_c"],
             "ph": conditions["ph"], "duration_minutes": conditions["hold_minutes"]}
    runpy.run_path(str(activity_module))["validate_assay"](assay)
    assay_bytes = json_bytes(assay)
    common = {"parent_id": parent["accession"], "panel_sha256": sha256(panel_bytes)}
    stability = {**common, "schema": "gx.glycosidase_stability_measurements/1",
                 "sequence_sha256": panel["sequence_sha256"], "cohorts": []}
    activity = {**common, "schema": "gx.glycosidase_activity_measurements/1",
                "assay_sha256": sha256(assay_bytes), "cohorts": []}
    report = {**common, "schema": "gx.food_trehalase_assay_materials/1",
              "rhea_id": parent["rhea_id"], "conditions": conditions, "assay_sha256": sha256(assay_bytes),
              "n_variants": len(panel["variants"]), "n_observed_pairs": 0,
              "evidence": "No experimental WT–variant pairs were supplied for this prospective comparison."}
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "assay.json").write_bytes(assay_bytes)
    for name, document in (("stability-measurements.json", stability),
                           ("activity-measurements.json", activity), ("report.json", report)):
        (out / name).write_bytes(json_bytes(document))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("parent", "panel", "panel-module", "activity-module", "out"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    make_materials(args.parent, args.panel, args.panel_module, args.activity_module, args.out)
