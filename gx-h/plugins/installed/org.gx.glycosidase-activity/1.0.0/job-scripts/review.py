"""Compare same-parent kinetic changes and folding predictions for registered glycosidases."""
import argparse
import hashlib
import json
import math
import runpy
from pathlib import Path
from itertools import combinations

FULL_KINETICS = ("catapro-activity@1", "catpred-activity@1")
TEMPERATURE_MODEL = "dltkcat-activity@1"
ACTIVITY = (*FULL_KINETICS, TEMPERATURE_MODEL)
STABILITY = ("sa-mpnn-stability@1", "thermompnn-stability@1")
UNITS = {"kcat": "s^-1", "Km": "mM", "kcat_over_Km": "mM^-1 s^-1"}
CONDITIONS = ("temperature_c", "ph", "duration_minutes")
CONTEXT = ("parent_id", "sequence_sha256", "panel_sha256", "assay_sha256",
           "substrate_id", "substrate_name", *CONDITIONS)
IDENTITY = ("position", "wild_type", "mutant")


def require(test, message):
    if not test:
        raise ValueError(message)


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def read(path):
    return json.loads(path.read_bytes())


def digest(sequence):
    return hashlib.sha256(sequence.encode("ascii")).hexdigest()


def indexed(rows, field):
    table = {r[field]: r for r in rows}
    require(len(table) == len(rows), f"Duplicate {field} in comparison input.")
    return table


def paired_effect(value, wt):
    return math.log2(value) - math.log2(wt)


def sign(value):
    return (value > 0) - (value < 0)


def model_metrics(predicted, observed_values, wt, spearman):
    """Match variants before ranking; exact inactive rates have a direction and rank."""
    ids = list(observed_values)
    finite_errors = [abs(predicted[k] - paired_effect(v, wt)) for k, v in observed_values.items() if v > 0]
    correct = sum(sign(predicted[k]) == sign(observed_values[k] - wt) for k in ids)
    return {
        "n_paired": len(ids), "n_direction_correct": correct,
        "direction_accuracy": correct / len(ids) if ids else None,
        "spearman": spearman({k: predicted[k] for k in ids}, observed_values),
        "n_log_errors": len(finite_errors),
        "mean_absolute_log2_error": sum(finite_errors) / len(finite_errors) if finite_errors else None,
    }


def compare_cohort(cohort, row_effects, context, spearman):
    endpoint = cohort["endpoint"]
    require(endpoint in UNITS and cohort["unit"] == UNITS[endpoint], "Unknown assay endpoint or unit.")
    conditions = cohort["conditions"]
    require(all(conditions.get(k) == context[k] for k in ("substrate_id", *CONDITIONS)),
            "Experimental substrate, temperature, pH, or duration differs from the requested assay.")
    require(cohort["source"] and cohort["selection"], "Experimental observations need source and selection.")
    wt = cohort["wt"]
    require(finite(wt) and wt > 0, "WT assay value must be finite and positive.")
    raw = cohort["variants"]
    require(isinstance(raw, dict) and raw.keys() <= row_effects.keys(), "Assay variant outside frozen panel.")
    observed = {k: v for k, v in raw.items() if v is not None}
    require(all(finite(v) and v >= 0 and (endpoint != "Km" or v > 0) for v in observed.values()),
            "Invalid experimental kinetic value.")
    summary = {}
    for method in endpoint_methods(endpoint):
        predicted = {k: row_effects[k][method][endpoint] for k in observed}
        summary[method] = model_metrics(predicted, observed, wt, spearman)
    return {
        **cohort, "n_paired": len(observed),
        "missing_ids": [k for k in row_effects if k not in observed],
        "observed_log2_ratio_to_wt": {k: paired_effect(v, wt) if v else None for k, v in observed.items()},
        "observed_zero_ids": [k for k, v in observed.items() if v == 0],
        "by_method": summary,
        "wt_baseline": model_metrics(dict.fromkeys(observed, 0.0), observed, wt, spearman),
    }


def endpoint_methods(endpoint):
    return ACTIVITY if endpoint == "kcat" else FULL_KINETICS


def prediction_rows(report, variants, parent_sequence, context):
    require(report["schema"] == "gx.glycosidase_activity_scores/1", "Unknown activity score schema.")
    require(all(report[k] == context[k] for k in CONTEXT), "Models used different parents, assays or panels.")
    units = {"kcat": UNITS["kcat"]} if report["method"] == TEMPERATURE_MODEL else UNITS
    require(report["units"] == units, "Kinetic output units differ from the comparison contract.")
    rows = indexed(report["rows"], "id")
    require(rows.keys() == {"WT", *variants} and report["n_scored"] == len(variants),
            "Expected WT and all single variants of the stability panel.")
    wt = rows["WT"]
    require(wt["sequence_sha256"] == context["sequence_sha256"], "WT differs from reference sequence.")
    require(isinstance(report["conditioned_on"], list) and set(report["conditioned_on"]) <= set(CONDITIONS),
            "Unknown modeled assay condition.")
    for label, row in rows.items():
        if label != "WT":
            mutation = variants[label]
            require(all(row[k] == mutation[k] for k in IDENTITY), f"Mutation identity mismatch for {label}.")
            position = mutation["position"]
            require(type(position) is int and 1 <= position <= len(parent_sequence) and
                    parent_sequence[position - 1] == mutation["wild_type"], "Invalid mapped parent position.")
            seq = parent_sequence[:position - 1] + mutation["mutant"] + parent_sequence[position:]
            require(row["sequence_sha256"] == digest(seq), f"Variant sequence mismatch for {label}.")
        values, effects = row["values"], row["log2_ratio_to_wt"]
        require(values.keys() == effects.keys() == units.keys(), "Kinetic endpoint coverage mismatch.")
        require(all(finite(v) and v > 0 for v in values.values()), "Invalid model kinetic parameter.")
        for endpoint, value in values.items():
            require(finite(effects[endpoint]) and math.isclose(effects[endpoint], paired_effect(value, wt["values"][endpoint]),
                                                               rel_tol=1e-8, abs_tol=1e-8),
                    f"WT-normalized effect disagrees with absolute {endpoint} values for {label}.")
    return rows


def pattern(folding, kinetics):
    """Descriptive signs of point estimates, never calibrated performance labels."""
    functional = [effects[k] for effects in kinetics.values() for k in ("kcat", "kcat_over_Km") if k in effects]
    if all(s < 0 for s in folding.values()) and all(s >= 0 for s in functional):
        return "concordant_favorable"
    if all(s > 0 for s in folding.values()) and all(s < 0 for s in functional):
        return "concordant_unfavorable"
    return "mixed_or_tied"


def review(reports, stability, measurements, parents, substrates, spearman):
    models = indexed(reports, "method")
    require(models.keys() == set(ACTIVITY), "Expected CataPro, CatPred and DLTKcat score reports.")
    first = models[ACTIVITY[0]]
    context = {k: first[k] for k in CONTEXT}
    parent_id = context["parent_id"]
    require(parent_id in substrates["parents"] and parent_id in parents["parents"], "Unknown glycosidase parent.")
    parent = parents["parents"][parent_id]["sequence"]
    substrate = substrates["parents"][parent_id]
    require(context["sequence_sha256"] == digest(parent) and context["substrate_id"] == substrate["substrate_id"],
            "Release parent or registered substrate disagrees with activity report.")
    require(stability["schema"] == "gx.glycosidase_stability_comparison/1" and
            all(stability[k] == context[k] for k in ("parent_id", "panel_sha256", "sequence_sha256")),
            "Different stability panel or parent.")
    require(set(stability["models"]) == set(STABILITY) and all(
        m["unit"] == "kcal/mol" and m["direction"] == "lower_is_more_stable" for m in stability["models"].values()
    ), "Expected signed mutant-minus-WT folding predictions in kcal/mol.")
    require(measurements["schema"] == "gx.glycosidase_activity_measurements/1" and
            all(measurements[k] == context[k] for k in ("parent_id", "panel_sha256", "assay_sha256")),
            "Different measurement assay, panel or parent.")
    variants = indexed(stability["rows"], "id")
    require(variants and "WT" not in variants and len(variants) == stability["n_common_scored"],
            "Incomplete stability variant panel.")
    scores = {m: prediction_rows(models[m], variants, parent, context) for m in ACTIVITY}
    row_effects, rows = {}, []
    for label, st in variants.items():
        folding = {m: st["models"][m]["score"] for m in STABILITY}
        require(all(finite(v) for v in folding.values()), "Invalid folding estimate.")
        effects = {m: scores[m][label]["log2_ratio_to_wt"] for m in ACTIVITY}
        row_effects[label] = effects
        rows.append({
            "id": label, **{k: st[k] for k in IDENTITY}, "stability_ddg": folding,
            "activity_log2_ratio_to_wt": effects, "point_estimate_pattern": pattern(folding, effects),
        })
    cohorts = [compare_cohort(c, row_effects, context, spearman) for c in measurements["cohorts"]]
    observed_ids = {k for c in cohorts for k in c["observed_log2_ratio_to_wt"]}
    return {
        "schema": "gx.glycosidase_activity_review/1", **context,
        "n_variants": len(variants), "n_observed_variants": len(observed_ids), "n_cohorts": len(cohorts),
        "conditioned_on_by_method": {m: models[m]["conditioned_on"] for m in ACTIVITY},
        "method_notes": {m: {k: models[m]["metadata"][k] for k in (
            "estimator", "efficiency_head", "kcat_over_Km_estimator", "native_uncertainty_scale",
            "training_overlap", "conditioning") if k in models[m]["metadata"]} for m in ACTIVITY},
        "units": UNITS, "wt_predictions": {m: scores[m]["WT"]["values"] for m in ACTIVITY},
        "model_rank_agreement": {
            endpoint: [{"methods": [a, b], **spearman({k: row_effects[k][a][endpoint] for k in variants},
                                                     {k: row_effects[k][b][endpoint] for k in variants})}
                       for a, b in combinations(endpoint_methods(endpoint), 2)]
            for endpoint in UNITS
        },
        "endpoints_by_method": {m: list(models[m]["units"]) for m in ACTIVITY},
        "structure_sha256": stability["structure_sha256"], "rows": rows, "cohorts": cohorts,
        "interpretation": [
            "All kinetic directions describe numerical shifts in each parameter. At a fixed substrate, larger kcat and kcat/Km favor turnover and low-substrate efficiency. Km alone cannot determine activity.",
            "Concordant favorable means both folding estimates are negative and all three turnover estimates and both efficiency estimates reach or exceed their own WT predictions. Concordant unfavorable requires both folding estimates to be positive and all five functional estimates to decrease. Other patterns are mixed or tied.",
            "Signs describe point estimates, including changes arbitrarily close to zero. Effect-size calibration for a predictive pass threshold and the performance at the end of the requested duration remain unknown.",
            "Direction accuracy compares increase, ties and decrease against matched WT. The baseline always predicts WT. Reported assay selections, uncertainty, possible training overlap and small cohorts limit retrospective comparisons.",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("activity-a", "activity-b", "temperature-model", "stability", "measurements", "parents", "substrates", "statistics", "out"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    spearman = runpy.run_path(str(args.statistics))["spearman"]
    temperature_report = read(args.temperature_model)
    require(temperature_report["method"] == TEMPERATURE_MODEL, "Third report must come from DLTKcat.")
    result = review([read(args.activity_a), read(args.activity_b), temperature_report], read(args.stability), read(args.measurements),
                    read(args.parents), read(args.substrates), spearman)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(json.dumps(result, allow_nan=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
