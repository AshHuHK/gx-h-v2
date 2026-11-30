"""Compare two stability predictors on identical variants and matched assay endpoints."""

import argparse
import json
import math
import re
from itertools import groupby
from pathlib import Path


METHODS = ("sa-mpnn-stability@1", "thermompnn-stability@1")
DIRECTIONS = {"higher_is_more_stable": 1, "lower_is_more_stable": -1}
IDENTITY = ("position", "wild_type", "mutant", "model_index")
PARENT = ("parent_id", "sequence_sha256", "panel_sha256")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def ranks(values):
    """Return average ranks, with the largest value in first place."""
    result = {}
    start = 1
    for _, ids in groupby(sorted(values, key=values.get, reverse=True), key=values.get):
        group = list(ids)
        rank = start + (len(group) - 1) / 2
        result.update(dict.fromkeys(group, rank))
        start += len(group)
    return result


def spearman(first, second):
    """Inputs share exactly the observations to be ranked in this comparison."""
    require(first.keys() == second.keys(), "Spearman inputs have different variants")
    n = len(first)
    result = {"n": n, "rho": None}
    if n < 2:
        return dict(result, reason="fewer_than_two_pairs")
    a, b = ranks(first), ranks(second)
    mean = (n + 1) / 2
    aa = sum((r - mean) ** 2 for r in a.values())
    bb = sum((r - mean) ** 2 for r in b.values())
    if aa == 0 or bb == 0:
        return dict(result, reason="constant_ranks")
    ab = sum((a[k] - mean) * (b[k] - mean) for k in a)
    return dict(result, rho=ab / math.sqrt(aa * bb))


def index_rows(rows, key):
    require(isinstance(rows, list), f"expected a list of records keyed by {key}")
    indexed = {}
    for row in rows:
        k = row[key]
        require(isinstance(k, str) and k.strip() and k not in indexed,
                f"empty or duplicate {key}: {k!r}")
        indexed[k] = row
    return indexed


def measured_change(row):
    status = row["status"]
    require(status in {"measured", "unmeasured", "ineligible"}, f"unknown measurement status {status}")
    values = [row.get(k) for k in ("parent_value", "variant_value", "delta")]
    require(all(x is None or number(x) for x in values), "measurements must be finite numbers or null")
    if status != "measured":
        return None, status
    parent, variant, direct = values
    derived = variant - parent if None not in (parent, variant) else None
    if direct is not None:
        if derived is not None and not math.isclose(direct, derived, abs_tol=1e-8, rel_tol=1e-8):
            return None, "reported_delta_disagrees_with_pair"
        return direct, "reported_delta"
    if derived is None:
        return None, "incomplete_pair"
    require(number(derived), "paired difference out of range")
    return derived, "paired_absolute_values"


def compare_cohort(cohort, preferences):
    ids = preferences[METHODS[0]].keys()
    for key in ("endpoint", "unit", "source", "conditions", "selection"):
        require(key in cohort, f"assay cohort needs {key}")
    endpoint = cohort["endpoint"]
    direction = cohort.get("desirable_direction")
    if direction is None and endpoint in {"Tm", "target_temperature_activity"}:
        direction = "higher"
    require(direction in {"higher", "lower"}, f"specify desirable_direction for endpoint {endpoint}")
    require(cohort["unit"] and cohort["source"], "a cohort must identify its units and source")
    readings = index_rows(cohort["measurements"], "variant_id")
    require(readings.keys() <= ids, "measurement refers to a variant outside the scored panel")
    observations, observed_preferences = [], {}
    for k in ids:
        row = readings.get(k)
        if row is None:
            observations.append({"variant_id": k, "status": "absent", "paired_delta": None})
            continue
        delta, basis = measured_change(row)
        observations.append(dict(row, paired_delta=delta, comparison_basis=basis))
        if delta is not None:
            require(row.get("locator"), f"missing source locator for observed change of {k}")
            observed_preferences[k] = delta if direction == "higher" else -delta
    correlations = {
        method: spearman({k: preferences[method][k] for k in observed_preferences}, observed_preferences)
        for method in METHODS
    }
    return {
        **{k: v for k, v in cohort.items() if k != "measurements"},
        "desirable_direction": direction, "n_requested": len(ids), "n_reported": len(readings),
        "n_paired": len(observed_preferences), "n_without_pair": len(ids) - len(observed_preferences),
        "observations": observations, "spearman_vs_measured_change": correlations,
    }, set(observed_preferences)


def compare(score_reports, measurements):
    by_method = index_rows(score_reports, "method")
    require(set(by_method) == set(METHODS), "requires one SA-MPNN and one ThermoMPNN report")
    reference = by_method[METHODS[0]]
    keys = (*PARENT, "chain", "structure_sha256")
    for key in keys:
        value = reference[key]
        require(isinstance(value, str) and value.strip(), f"missing score reference {key}")
        if key.endswith("_sha256"):
            require(re.fullmatch("[0-9a-f]{64}", value), f"invalid {key}")
    require(measurements["schema"] == "gx.glycosidase_stability_measurements/1",
            "unknown measurement schema")
    require(all(measurements[k] == reference[k] for k in PARENT),
            "measurement parent or panel does not match predictions")
    rows, preferences, native = {}, {}, {}
    for method in METHODS:
        report = by_method[method]
        require(report["schema"] == "gx.glycosidase_stability_scores/1", "unknown score schema")
        require(all(report[k] == reference[k] for k in keys), "score panel, structure, chain or parent mismatch")
        rows[method] = indexed = index_rows(report["rows"], "id")
        require(indexed and len(indexed) == report["n_requested"] == report["n_scored"],
                "model did not score every requested variant")
        require(report["direction"] in DIRECTIONS and report["unit"], "unknown native score scale")
        require(all(number(row["score"]) for row in indexed.values()), "invalid native score")
        preferences[method] = {k: row["score"] * DIRECTIONS[report["direction"]] for k, row in indexed.items()}
        native[method] = {"unit": report["unit"], "direction": report["direction"]}
    a, b = METHODS
    require(rows[a].keys() == rows[b].keys(), "different declared variants across methods")
    for k in rows[a]:
        require(all(rows[a][k][field] == rows[b][k][field] for field in IDENTITY),
                f"variant identity or mapped residue differs for {k}")
    # Older score reports only include the original coordinate hash.
    structure = {}
    for field in ("structure_kind", "structure_source"):
        present = {report[field] for report in score_reports if field in report}
        require(len(present) <= 1, "conflicting coordinate provenance across methods")
        if present:
            structure[field] = present.pop()
    model_ranks = {method: ranks(preferences[method]) for method in METHODS}
    scores = [{
        "id": k, **{field: row[field] for field in IDENTITY},
        "models": {m: {"score": rows[m][k]["score"], "rank": model_ranks[m][k]} for m in METHODS}
    } for k, row in rows[a].items()]
    cohorts, observed = [], set()
    for cohort in index_rows(measurements["cohorts"], "id").values():
        evaluation, paired = compare_cohort(cohort, preferences)
        cohorts.append(evaluation)
        observed.update(paired)
    return {
        "schema": "gx.glycosidase_stability_comparison/1",
        **{key: reference[key] for key in keys}, **structure, "models": native,
        "n_requested": len(scores), "n_common_scored": len(scores), "n_cohorts": len(cohorts),
        "n_variants_with_paired_measurement": len(observed),
        "model_rank_agreement": spearman(preferences[a], preferences[b]),
        "rows": scores, "cohorts": cohorts,
        "interpretation": "Rank 1 favors stability. Model agreement measures consistency between predictions. "
                          "Empirical correlations describe only paired variants within each assay. Published "
                          "selection of variants and possible training overlap limit generalization. A Tm "
                          "change measures a thermal transition. Catalysis at a target temperature requires "
                          "a catalytic measurement at that temperature.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scores-a", required=True, type=Path)
    parser.add_argument("--scores-b", required=True, type=Path)
    parser.add_argument("--measurements", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    reports = [json.loads(path.read_text()) for path in (args.scores_a, args.scores_b)]
    result = compare(reports, json.loads(args.measurements.read_text()))
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
