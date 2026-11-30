"""Prepare a wild-type and its registered food-glycosidase variants on the same sugar."""
import hashlib
import json
import math
from pathlib import Path
import runpy

UNITS = {"kcat": "s^-1", "Km": "mM", "kcat_over_Km": "mM^-1 s^-1"}
CONDITIONS = ("temperature_c", "ph", "duration_minutes")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def validate_assay(assay):
    keys = {"schema", "parent_id", "substrate_id", *CONDITIONS}
    if not isinstance(assay, dict) or set(assay) != keys or assay["schema"] != "gx.glycosidase_activity_assay/1":
        raise ValueError("Supply a substrate and target conditions in a gx.glycosidase_activity_assay/1 attachment.")
    substrates = json.loads(Path(__file__).with_name("substrates.json").read_bytes())["parents"]
    substrate = substrates.get(assay["parent_id"])
    if not substrate or assay["substrate_id"] != substrate["substrate_id"]:
        raise ValueError("No registered food-glycosidase and substrate pair for this assay.")
    for key in CONDITIONS:
        x = assay[key]
        if type(x) not in (float, int) or not math.isfinite(x):
            raise ValueError(f"Expected a finite numeric {key}.")
    if assay["temperature_c"] <= -273.15 or not 0 <= assay["ph"] <= 14 or assay["duration_minutes"] <= 0:
        raise ValueError("Invalid assay temperature, pH or duration.")
    return substrate


def prepare(panel_path, assay_path, parents_path):
    panel_bytes, assay_bytes = Path(panel_path).read_bytes(), Path(assay_path).read_bytes()
    panel, assay = json.loads(panel_bytes), json.loads(assay_bytes)
    substrate = validate_assay(assay)
    if panel.get("parent_id") != assay["parent_id"]:
        raise ValueError("The assay and substitution panel refer to different parents.")
    # Reuse the stability package's exact reference, variant identity and numbering checks.
    # Its parser reads parents.json beside panel.py. Both are declared Job inputs.
    if Path(parents_path).name != "parents.json":
        raise ValueError("Expected the registered parents.json from the stability package.")
    parent = runpy.run_path(str(Path(parents_path).with_name("panel.py")))["parse_panel"](panel)
    wt = parent["sequence"]
    sequences = {"WT": wt}
    for row in panel["variants"]:
        if row["id"] == "WT":
            raise ValueError("WT is reserved for the unmodified reference.")
        i = row["position"] - 1
        sequences[row["id"]] = wt[:i] + row["mutant"] + wt[i + 1:]
    context = {
        **{key: assay[key] for key in ("parent_id", "substrate_id", *CONDITIONS)},
        "chain": panel["chain"], "sequence_sha256": panel["sequence_sha256"],
        "panel_sha256": digest(panel_bytes), "assay_sha256": digest(assay_bytes),
        "substrate_smiles": substrate["smiles"], "substrate_name": substrate["name"],
        "substrate_source": substrate["source"],
        "sequence_rows": [
            {"id": "WT", "sequence_sha256": panel["sequence_sha256"]},
            *(dict(row, sequence_sha256=digest(sequences[row["id"]].encode("ascii"))) for row in panel["variants"]),
        ],
    }
    return context, sequences


def write_report(out, context, *, method, predictions, conditioned_on, metadata):
    if not predictions or not predictions.keys() <= UNITS.keys():
        raise ValueError("Each model head must map to a registered native kinetic endpoint.")
    if not isinstance(conditioned_on, (tuple, list)) or not set(conditioned_on) <= set(CONDITIONS):
        raise ValueError("Specify the subset of assay conditions consumed in inference.")
    ids = {row["id"] for row in context["sequence_rows"]}
    for endpoint, values in predictions.items():
        if values.keys() != ids:
            raise ValueError(f"Need a WT and one value per submitted variant for {endpoint}.")
        if any(type(v) not in (float, int) or not math.isfinite(v) or v <= 0 for v in values.values()):
            raise ValueError(f"Need positive finite predictions in the stated linear unit for {endpoint}.")
    rows = []
    for identity in context["sequence_rows"]:
        variant = identity["id"]
        rows.append({
            **identity, "values": {endpoint: v[variant] for endpoint, v in predictions.items()},
            "log2_ratio_to_wt": {
                endpoint: math.log2(v[variant]) - math.log2(v["WT"]) for endpoint, v in predictions.items()
            },
        })
    report = {
        **{k: v for k, v in context.items() if k != "sequence_rows"},
        "schema": "gx.glycosidase_activity_scores/1", "method": method, "conditioned_on": list(conditioned_on),
        "units": {k: UNITS[k] for k in predictions}, "n_scored": len(rows) - 1,
        "rows": rows, "metadata": metadata,
    }
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
