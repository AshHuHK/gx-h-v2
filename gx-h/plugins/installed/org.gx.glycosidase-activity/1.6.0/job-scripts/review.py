"""Stage-aware CPU joint review (@7) for registered food glycosidases.

Preserves all @6 stage-aware semantics while unifying cohorts and stage_cohorts under
a single endpoint-domain validator and comparator:
1. Both `cohorts` and `stage_cohorts` pass through the exact same validation and
   comparison rules determined solely by endpoint, stage, unit, reference, and conditions.
2. Strictly positive endpoints (Km) exclude non-positive / non-finite / fit-failed
   observations from valid denominators without failing the job, retaining raw values
   and explicit reasons for traceability.
3. Valid measured zero activities (e.g. 0% residual activity, 0 s^-1 kcat), below-LOQ
   censored observations, and invalid / fit-failed observations each retain distinct status.
4. Target-endpoint status and the three denominators (absolute / WT-paired / finite log2)
   count only validly observed and validly paired entries, never raw dict key presence.
"""
import argparse
import hashlib
import json
import math
import re
import runpy
from fractions import Fraction
from itertools import combinations
from pathlib import Path

MODEL_GENERATIONS = {
    "v2": {
        "full_kinetics": ("catapro-activity@2", "catpred-activity@2"),
        "temperature_model": "dltkcat-activity@2",
        "stability": ("sa-mpnn-stability@2", "thermompnn-stability@2"),
    },
    "v1": {
        "full_kinetics": ("catapro-activity@1", "catpred-activity@1"),
        "temperature_model": "dltkcat-activity@1",
        "stability": ("sa-mpnn-stability@1", "thermompnn-stability@1"),
    },
}
UNITS = {"kcat": "s^-1", "Km": "mM", "kcat_over_Km": "mM^-1 s^-1"}
STRICTLY_POSITIVE_ENDPOINTS = frozenset({"Km"})
CONDITIONS = ("temperature_c", "ph", "duration_minutes")
CONTEXT = (
    "parent_id", "sequence_sha256", "panel_sha256", "assay_sha256",
    "substrate_id", "substrate_name", *CONDITIONS,
)
IDENTITY = ("position", "wild_type", "mutant")

STAGE_INITIAL_RATE = "initial_rate_kinetics"
STAGE_PREHEAT_RESIDUAL = "post_preheat_residual_activity"
STAGE_CONTINUOUS_RATE = "continuous_reaction_timepoint_rate"
STAGE_CUMULATIVE_YIELD = "cumulative_yield_through_timepoint"
VALID_STAGES = frozenset({
    STAGE_INITIAL_RATE,
    STAGE_PREHEAT_RESIDUAL,
    STAGE_CONTINUOUS_RATE,
    STAGE_CUMULATIVE_YIELD,
})

# (stage, endpoint) -> (canonical_dimension, allowed_units, required_reference_key_if_pct_or_fraction)
STAGE_ENDPOINT_SPECS = {
    (STAGE_INITIAL_RATE, "kcat"): ("turnover_rate_initial", ("s^-1",), None),
    (STAGE_INITIAL_RATE, "Km"): ("substrate_affinity_concentration", ("mM",), None),
    (STAGE_INITIAL_RATE, "kcat_over_Km"): ("catalytic_efficiency_initial", ("mM^-1 s^-1",), None),
    (STAGE_INITIAL_RATE, "specific_activity"): ("specific_activity_initial", ("U/mg", "umol min^-1 mg^-1"), None),
    (STAGE_PREHEAT_RESIDUAL, "residual_activity_pct"): ("post_preheat_residual_ratio", ("%",), "residual_reference"),
    (STAGE_PREHEAT_RESIDUAL, "residual_activity_fraction"): ("post_preheat_residual_ratio", ("fraction",), "residual_reference"),
    (STAGE_PREHEAT_RESIDUAL, "post_preheat_rate"): ("post_preheat_turnover_rate", ("s^-1",), None),
    (STAGE_PREHEAT_RESIDUAL, "residual_kcat"): ("post_preheat_turnover_rate", ("s^-1",), None),
    (STAGE_PREHEAT_RESIDUAL, "residual_specific_activity"): ("post_preheat_specific_activity", ("U/mg", "umol min^-1 mg^-1"), None),
    (STAGE_CONTINUOUS_RATE, "kcat"): ("continuous_timepoint_turnover_rate", ("s^-1",), None),
    (STAGE_CONTINUOUS_RATE, "timepoint_kcat"): ("continuous_timepoint_turnover_rate", ("s^-1",), None),
    (STAGE_CONTINUOUS_RATE, "rate_at_timepoint"): ("continuous_timepoint_turnover_rate", ("s^-1",), None),
    (STAGE_CONTINUOUS_RATE, "timepoint_specific_activity"): ("continuous_timepoint_specific_activity", ("U/mg", "umol min^-1 mg^-1"), None),
    (STAGE_CONTINUOUS_RATE, "relative_timepoint_rate_pct"): ("continuous_timepoint_relative_rate_pct", ("%",), "residual_reference"),
    (STAGE_CUMULATIVE_YIELD, "cumulative_yield_pct"): ("cumulative_conversion_pct", ("%",), "yield_reference"),
    (STAGE_CUMULATIVE_YIELD, "conversion_pct"): ("cumulative_conversion_pct", ("%",), "yield_reference"),
    (STAGE_CUMULATIVE_YIELD, "cumulative_product_mM"): ("cumulative_product_concentration", ("mM",), None),
    (STAGE_CUMULATIVE_YIELD, "cumulative_product_g_L"): ("cumulative_product_mass_concentration", ("g/L",), None),
    (STAGE_CUMULATIVE_YIELD, "total_turnover_number"): ("cumulative_turnover_number", ("mol_product/mol_enzyme", "1"), None),
}

STAGE_REQUIRED_CONDITIONS = {
    STAGE_INITIAL_RATE: ("substrate_id", "temperature_c", "ph", "duration_minutes"),
    STAGE_PREHEAT_RESIDUAL: (
        "preheat_temperature_c", "preheat_ph", "preheat_duration_minutes",
        "assay_temperature_c", "assay_ph", "assay_substrate_id",
    ),
    STAGE_CONTINUOUS_RATE: ("substrate_id", "temperature_c", "ph", "timepoint_minutes"),
    STAGE_CUMULATIVE_YIELD: ("substrate_id", "temperature_c", "ph", "timepoint_minutes"),
}

SENTINEL_SCHEMAS = frozenset({
    "gx.glycosidase_activity_measurements/1",
    "gx.glycosidase_activity_scores/1",
})
CONTEXT_SCHEMAS = frozenset({
    "gx.enzyme_review_context/1",
    "gx.food_trehalase_assay_materials/1",
    "gx.food_trehalase_parent/1",
    "gx.glycosidase_activity_assay/1",
})


def require(test, message):
    if not test:
        raise ValueError(message)


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def read_bytes_and_json(path):
    raw = Path(path).read_bytes()
    return raw, json.loads(raw)


def read(path):
    return json.loads(Path(path).read_bytes())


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


def _num_close(a, b):
    if finite(a) and finite(b):
        return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-9)
    return a == b


def _classify_observation(endpoint, raw_value):
    """Classify one assay observation strictly by endpoint domain semantics."""
    if raw_value is None:
        return "missing", None, None
    if isinstance(raw_value, dict):
        status = str(raw_value.get("status") or "").strip().lower()
        if status == "below_loq":
            return "below_loq", None, dict(raw_value)
        if status in ("fit_failed", "invalid", "unfit", "unfitted"):
            return "invalid", None, {
                "raw_value": raw_value,
                "status": status,
                "reason": str(raw_value.get("reason") or f"Observation marked {status}."),
            }
        val = raw_value.get("value")
        if val is None:
            return "invalid", None, {
                "raw_value": raw_value,
                "status": status or "invalid_value",
                "reason": f"Structured observation for {endpoint!r} missing numeric value or valid qualifier.",
            }
    else:
        val = raw_value
    if not finite(val) or val < 0:
        return "invalid", None, {
            "raw_value": raw_value,
            "status": "invalid_value",
            "reason": f"Non-finite or negative observation for {endpoint!r}.",
        }
    if endpoint in STRICTLY_POSITIVE_ENDPOINTS and val <= 0:
        return "invalid", None, {
            "raw_value": raw_value,
            "status": "invalid_km",
            "reason": "Km requires a strictly positive finite value (> 0); non-positive value excluded from valid Km denominators.",
        }
    return "valid", val, None


def _extract_numeric_value(raw_value):
    val = raw_value.get("value") if isinstance(raw_value, dict) else raw_value
    return val if finite(val) else None


def _detect_generation(reports, stability):
    methods = {r.get("method") for r in reports}
    stab_models = set((stability.get("models") or {}).keys())
    for gen_name, spec in MODEL_GENERATIONS.items():
        act_set = {*spec["full_kinetics"], spec["temperature_model"]}
        if methods == act_set:
            require(
                stab_models == set(spec["stability"]),
                f"Expected stability models {sorted(spec['stability'])} matching activity generation {gen_name}.",
            )
            return gen_name, spec
    raise ValueError("Expected matched CataPro, CatPred and DLTKcat score reports from the same version generation.")


def endpoint_methods(endpoint, full_kinetics, activity_all):
    return activity_all if endpoint == "kcat" else full_kinetics


def model_metrics(predicted, observed_values, wt, spearman):
    """Match variants before ranking; exact inactive rates have a direction and rank."""
    ids = list(observed_values)
    finite_errors = [abs(predicted[k] - paired_effect(v, wt)) for k, v in observed_values.items() if v > 0 and wt > 0]
    correct = sum(sign(predicted[k]) == sign(observed_values[k] - wt) for k in ids)
    return {
        "n_paired": len(ids), "n_direction_correct": correct,
        "direction_accuracy": correct / len(ids) if ids else None,
        "spearman": spearman({k: predicted[k] for k in ids}, observed_values),
        "n_log_errors": len(finite_errors),
        "mean_absolute_log2_error": sum(finite_errors) / len(finite_errors) if finite_errors else None,
    }


def _classify_stage_spec(record, *, is_target=False):
    """Classify and validate an enzyme stage declaration (either target_endpoint or measured cohort)."""
    conds = record.get("conditions") if isinstance(record.get("conditions"), dict) else {}
    explicit_stage = record.get("measurement_stage") or conds.get("measurement_stage")
    stage = None
    stage_source = None
    if explicit_stage is not None:
        if explicit_stage in VALID_STAGES:
            stage = explicit_stage
            stage_source = "explicit_measurement_stage"
        else:
            return {
                "stage": "invalid",
                "stage_verified": False,
                "stage_source": "invalid_measurement_stage",
                "endpoint": record.get("endpoint"),
                "unit": record.get("unit"),
                "dimension": None,
                "reference_key": None,
                "reference_value": None,
                "conditions": conds,
                "issues": [f"Unknown measurement_stage {explicit_stage!r}; expected one of {sorted(VALID_STAGES)}."],
            }
    else:
        return {
            "stage": "unverified",
            "stage_verified": False,
            "stage_source": "missing_stage_declaration",
            "endpoint": record.get("endpoint"),
            "unit": record.get("unit"),
            "dimension": None,
            "reference_key": None,
            "reference_value": None,
            "conditions": conds,
            "issues": [
                "time_stage_unverified: measurement stage not explicitly declared "
                "(same unit or numeric duration alone cannot verify experimental stage)."
            ],
        }

    endpoint = record.get("endpoint")
    unit = record.get("unit")
    issues = []
    spec = STAGE_ENDPOINT_SPECS.get((stage, endpoint))
    dimension = None
    ref_key = None
    ref_val = None
    if spec is None:
        issues.append(f"Endpoint {endpoint!r} is not valid for stage {stage!r}.")
    else:
        dimension, allowed_units, ref_key = spec
        if not any(unit_scale(unit)[0] == unit_scale(u)[0] for u in allowed_units):
            issues.append(f"Unit {unit!r} is incompatible with ({stage}, {endpoint}); expected {list(allowed_units)}.")
        if ref_key is not None:
            ref_val = record.get(ref_key) or conds.get(ref_key)
            if not isinstance(ref_val, str) or not ref_val.strip():
                issues.append(f"Missing required {ref_key} for ({stage}, {endpoint}, unit={unit!r}).")
    if ref_val is None:
        for opt_k in ("residual_reference", "yield_reference"):
            val = record.get(opt_k) or conds.get(opt_k)
            if isinstance(val, str) and val.strip():
                ref_key = opt_k
                ref_val = val.strip()
                break

    for req_cond in STAGE_REQUIRED_CONDITIONS[stage]:
        if req_cond not in conds or conds[req_cond] is None or conds[req_cond] == "":
            issues.append(f"Missing required stage condition {req_cond!r} for stage {stage!r}.")

    if is_target:
        prov = record.get("provenance")
        has_prov = (
            (isinstance(prov, dict) and bool(prov.get("source") or prov.get("goal_ref") or prov.get("declared_by")))
            or (isinstance(record.get("source"), str) and bool(record["source"].strip()))
        )
        if not has_prov:
            issues.append("Target endpoint declaration is missing provenance/source.")
    else:
        if not (isinstance(record.get("source"), str) and record["source"].strip()):
            issues.append("Measured cohort is missing source provenance.")

    return {
        "stage": stage,
        "stage_verified": len(issues) == 0,
        "stage_source": stage_source,
        "endpoint": endpoint,
        "unit": unit,
        "dimension": dimension,
        "reference_key": ref_key,
        "reference_value": ref_val,
        "conditions": conds,
        "issues": issues,
    }


# Concentrations in mM. A bare number has no unit unless its field explicitly names one.
CONCENTRATION_UNITS = {"M": 1000, "mM": 1, "µM": .001, "uM": .001, "nM": .000001}
UNIT_SCALES = {
    "%": ("fraction", 0.01), "fraction": ("fraction", 1),
    **{k: ("mM", v) for k, v in CONCENTRATION_UNITS.items()},
    "s^-1": ("s^-1", 1), "min^-1": ("s^-1", Fraction(1, 60)), "h^-1": ("s^-1", Fraction(1, 3600)),
    "U/mg": ("U/mg", 1), "umol min^-1 mg^-1": ("U/mg", 1),
    "mM^-1 s^-1": ("mM^-1 s^-1", 1), "M^-1 s^-1": ("mM^-1 s^-1", .001),
}


def unit_scale(unit):
    text = str(unit or "").strip().replace("μ", "µ")
    return UNIT_SCALES.get(text, (text, 1))


def comparable_conditions(conditions):
    comparable = {}
    for key, value in conditions.items():
        if value is None or value == "" or key in ("duration_meaning", "measurement_stage", "provenance", "note", "notes",
                                                    "source", "source_ref", "locator", "selection", "description",
                                                    "substrate_concentration_unit", "residual_reference", "yield_reference"):
            continue
        if key == "substrate_concentration" or key.startswith("substrate_concentration_"):
            unit = key.removeprefix("substrate_concentration_") if key.startswith("substrate_concentration_") else None
            unit = conditions.get("substrate_concentration_unit") or unit
            if isinstance(value, dict):
                value, unit = value.get("value"), value.get("unit")
            elif isinstance(value, str):
                quantity = re.fullmatch(r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([µμunm]?M)\s*", value)
                if quantity:
                    value, unit = float(quantity[1]), quantity[2]
            unit = str(unit or "").replace("μ", "µ")
            if finite(value) and unit in CONCENTRATION_UNITS:
                comparable["substrate_concentration_mM"] = value * CONCENTRATION_UNITS[unit]
            else:
                comparable[key] = conditions[key]
        else:
            comparable[key] = value
    return comparable


def _match_target_vs_measured(target_cls, meas_cls):
    """Compare declared target endpoint vs a measured cohort across stage, dimension, unit, reference, conditions."""
    diffs = []
    if not target_cls["stage_verified"]:
        diffs.append(f"target_unverified: {'; '.join(target_cls['issues'])}")
    if not meas_cls["stage_verified"]:
        diffs.append(f"measured_unverified: {'; '.join(meas_cls['issues'])}")
    if target_cls["stage"] != meas_cls["stage"]:
        diffs.append(f"stage mismatch: target={target_cls['stage']!r} vs measured={meas_cls['stage']!r}")
    if target_cls["dimension"] != meas_cls["dimension"]:
        diffs.append(f"dimension mismatch: target={target_cls['dimension']!r} vs measured={meas_cls['dimension']!r}")
    if unit_scale(target_cls["unit"])[0] != unit_scale(meas_cls["unit"])[0]:
        diffs.append(f"unit mismatch: target={target_cls['unit']!r} vs measured={meas_cls['unit']!r}")
    if target_cls["reference_key"] or meas_cls["reference_key"]:
        if target_cls["reference_value"] != meas_cls["reference_value"]:
            diffs.append(
                f"reference mismatch ({target_cls['reference_key'] or meas_cls['reference_key']}): "
                f"target={target_cls['reference_value']!r} vs measured={meas_cls['reference_value']!r}"
            )
    if target_cls["stage"] in STAGE_REQUIRED_CONDITIONS and target_cls["stage"] == meas_cls["stage"]:
        t_conds = comparable_conditions(target_cls["conditions"])
        m_conds = comparable_conditions(meas_cls["conditions"])
        for key in t_conds:
            tv = t_conds.get(key)
            mv = m_conds.get(key)
            if not _num_close(tv, mv):
                diffs.append(f"condition {key} mismatch: target={tv!r} vs measured={mv!r}")
    return len(diffs) == 0, diffs


def compare_cohort(cohort, row_effects, context, spearman, full_kinetics, activity_all):
    """Validate and compare one observation cohort identically regardless of input container."""
    endpoint = cohort["endpoint"]
    conditions = cohort.get("conditions") if isinstance(cohort.get("conditions"), dict) else {}
    require(cohort.get("source") and cohort.get("selection"), "Experimental observations need source and selection.")
    raw = cohort["variants"]
    require(isinstance(raw, dict) and raw.keys() <= row_effects.keys(), "Assay variant outside frozen panel.")

    stage_cls = _classify_stage_spec(cohort, is_target=False)

    wt_kind, wt_val, wt_detail = _classify_observation(endpoint, cohort.get("wt"))
    wt_valid = wt_val if wt_kind == "valid" else None
    wt_issue = {"status": wt_kind, "detail": wt_detail} if wt_kind in ("invalid", "below_loq") else None

    observed = {}
    invalid_observations = {}
    below_loq_observations = {}
    for k, raw_v in raw.items():
        kind, val, detail = _classify_observation(endpoint, raw_v)
        if kind == "valid":
            observed[k] = val
        elif kind == "invalid":
            invalid_observations[k] = detail
        elif kind == "below_loq":
            below_loq_observations[k] = detail

    paired = observed if wt_valid is not None else {}
    log2_ratios = {k: paired_effect(v, wt_valid) if wt_valid and v else None for k, v in paired.items()}
    summary = {"not_modeled_by_predictors": True, "predictors_coverage": "none"}
    baseline = {}

    modeled_by_predictors = (
        endpoint in UNITS
        and unit_scale(cohort.get("unit"))[0] == unit_scale(UNITS[endpoint])[0]
        and cohort.get("measurement_stage") in (None, STAGE_INITIAL_RATE)
        and all(_num_close(conditions.get(k), context.get(k)) for k in ("substrate_id", *CONDITIONS))
    )
    if modeled_by_predictors and spearman is not None and full_kinetics and activity_all:
        summary = {}
        for method in endpoint_methods(endpoint, full_kinetics, activity_all):
            predicted = {k: row_effects[k][method][endpoint] for k in paired}
            summary[method] = model_metrics(predicted, paired, wt_valid, spearman)
        baseline["wt_baseline"] = model_metrics(dict.fromkeys(paired, 0.0), paired, wt_valid, spearman)

    return {
        **cohort,
        **baseline,
        "n_observed": len(observed),
        "n_paired": len(paired),
        "n_log2_effects": sum(v is not None for v in log2_ratios.values()),
        "valid_observed_ids": sorted(observed),
        "missing_ids": [
            k for k in row_effects
            if k not in observed and k not in invalid_observations and k not in below_loq_observations
        ],
        "observed_log2_ratio_to_wt": log2_ratios,
        "observed_zero_ids": [k for k, v in observed.items() if v == 0],
        **({"invalid_observations": invalid_observations} if invalid_observations else {}),
        **({"below_loq_observations": below_loq_observations} if below_loq_observations else {}),
        **({"wt_observation_issue": wt_issue} if wt_issue is not None else {}),
        "by_method": summary,
        "stage_classification": {
            "measurement_stage": stage_cls["stage"],
            "stage_verified": stage_cls["stage_verified"],
            "stage_source": stage_cls["stage_source"],
            "dimension": stage_cls["dimension"],
            "unit": stage_cls["unit"],
            "reference_key": stage_cls["reference_key"],
            "reference_value": stage_cls["reference_value"],
            "issues": stage_cls["issues"],
            "provenance": {
                "source": cohort.get("source"),
                "locator": cohort.get("locator"),
                "selection": cohort.get("selection"),
            },
        },
    }


def summarize_observations(cohorts):
    groups = {}
    for cohort in cohorts:
        classification = cohort["stage_classification"]
        stage = classification["measurement_stage"]
        endpoint = cohort["endpoint"]
        dimension = classification["dimension"] or endpoint
        reference = {classification["reference_key"]: classification["reference_value"]} if classification["reference_key"] else {}
        unit, factor = unit_scale(cohort["unit"])
        scale = Fraction(str(factor))
        conditions = json.dumps({**comparable_conditions(cohort["conditions"]), **reference}, sort_keys=True, ensure_ascii=False)
        invalid_keys = set(cohort.get("invalid_observations") or ())
        below_loq_keys = set(cohort.get("below_loq_observations") or ())
        wt_val = None if cohort.get("wt_observation_issue") is not None else _extract_numeric_value(cohort.get("wt"))
        for subject, raw_value in cohort["variants"].items():
            if raw_value is None or subject in invalid_keys or subject in below_loq_keys:
                continue
            value = _extract_numeric_value(raw_value)
            if value is None:
                continue
            original = cohort.get("source")
            row_id = next((cohort[k] for k in ("source_row_id", "row_id", "locator")
                           if cohort.get(k) not in (None, "")), None)
            measurement_id = next((cohort[k] for k in ("measurement_id", "replicate_id")
                                   if cohort.get(k) not in (None, "")), None)
            where = {k: v for k, v in (("source_ref", original), ("row_id", row_id),
                                        ("measurement_id", measurement_id)) if v is not None}
            entry = {"endpoint": endpoint, "variant": value, "wt": wt_val, "unit": cohort["unit"],
                     "assay_reference": reference,
                     "source": original, "source_row": where, "conditions": cohort["conditions"],
                     "measurement_stage": stage, "ratio_to_wt": value / wt_val if wt_val else None,
                     "log2_ratio_to_wt": cohort["observed_log2_ratio_to_wt"].get(subject)}
            canonical_value = float(Fraction(str(value)) * scale)
            canonical_wt = float(Fraction(str(wt_val)) * scale) if wt_val is not None else None
            key = (subject, dimension, stage, conditions, unit)
            groups.setdefault(key, []).append((canonical_value, canonical_wt, entry))
    by_subject = {}
    statistics = []
    for (subject, dimension, stage, condition, unit), group in sorted(groups.items()):
        seen = {}
        used = []
        references = set()
        directions = set()
        controls = set()
        unlocated = 0
        conflict = False
        for value, wt, item in sorted(group, key=lambda row: json.dumps(row[2], sort_keys=True)):
            where = item["source_row"]
            if "measurement_id" in where or (where.get("source_ref") and "row_id" in where):
                identity = json.dumps(where, sort_keys=True)
                readings = seen.setdefault(identity, set())
                if (value, wt) in readings:
                    continue
                conflict |= bool(readings)
                readings.add((value, wt))
            else:
                unlocated += 1
            used.append((value, item))
            references.add(json.dumps(where, sort_keys=True))
            detail = by_subject.setdefault(subject, {}).setdefault(item["endpoint"], {"observations": [], "directions": set()})
            detail["observations"].append(item)
            if wt is not None:
                controls.add(wt)
                direction = "above" if value > wt else "below" if value < wt else "equal"
                directions.add(direction)
                detail["directions"].add(direction)
        data = [value for value, _ in used]
        endpoint_names = {item["endpoint"] for _, _, item in group}
        stat = {"statistic": "mean", "subject": subject, "stage": stage,
                "metric": next(iter(endpoint_names)) if len(endpoint_names) == 1 else dimension,
                "dimension": dimension, "assay_reference": group[0][2]["assay_reference"],
                "condition_key": condition, "unit": unit, "n_received": len(group), "n_located": len(seen),
                "n_used": len(data), "value": math.fsum(data) / len(data), "min": min(data), "max": max(data),
                "directions": sorted(directions), "independence": "unknown", "n_unlocated": unlocated,
                "source_rows": [json.loads(ref) for ref in sorted(references)]}
        if len(controls) == 1:
            stat["reference"] = {"subject": "WT", "value": next(iter(controls)), "unit": unit}
        if conflict or (unlocated and len(data) > 1):
            stat["judgment_note"] = ("Different values claim the same original source row." if conflict
                                     else "Unknown row identities may change the weight of these readings.")
        statistics.append(stat)
    for endpoints in by_subject.values():
        for detail in endpoints.values():
            detail["directions"] = sorted(detail["directions"])
            if len(detail["observations"]) == 1:
                detail.update(detail["observations"][0])
    statistics.sort(key=lambda s: (-len(s["directions"]), -s["n_received"], s["subject"], s["metric"], s["condition_key"]))
    return by_subject, statistics


def prediction_rows(report, variants, parent_sequence, context, temperature_model):
    require(report["schema"] == "gx.glycosidase_activity_scores/1", "Unknown activity score schema.")
    require(all(_num_close(report[k], context[k]) for k in CONTEXT), "Models used different parents, assays or panels.")
    units = {"kcat": UNITS["kcat"]} if report["method"] == temperature_model else UNITS
    require(report["units"] == units, "Kinetic output units differ from the comparison contract.")
    rows = indexed(report["rows"], "id")
    require(
        rows.keys() == {"WT", *variants} and report["n_scored"] == len(variants),
        "Expected WT and all single variants of the stability panel.",
    )
    wt = rows["WT"]
    require(wt["sequence_sha256"] == context["sequence_sha256"], "WT differs from reference sequence.")
    require(
        isinstance(report["conditioned_on"], list) and set(report["conditioned_on"]) <= set(CONDITIONS),
        "Unknown modeled assay condition.",
    )
    for label, row in rows.items():
        if label != "WT":
            mutation = variants[label]
            require(all(row[k] == mutation[k] for k in IDENTITY), f"Mutation identity mismatch for {label}.")
            position = mutation["position"]
            require(
                type(position) is int and 1 <= position <= len(parent_sequence)
                and parent_sequence[position - 1] == mutation["wild_type"],
                "Invalid mapped parent position.",
            )
            seq = parent_sequence[:position - 1] + mutation["mutant"] + parent_sequence[position:]
            require(row["sequence_sha256"] == digest(seq), f"Variant sequence mismatch for {label}.")
        values, effects = row["values"], row["log2_ratio_to_wt"]
        require(values.keys() == effects.keys() == units.keys(), "Kinetic endpoint coverage mismatch.")
        require(all(finite(v) and v > 0 for v in values.values()), "Invalid model kinetic parameter.")
        for endpoint, value in values.items():
            require(
                finite(effects[endpoint])
                and math.isclose(effects[endpoint], paired_effect(value, wt["values"][endpoint]), rel_tol=1e-8, abs_tol=1e-8),
                f"WT-normalized effect disagrees with absolute {endpoint} values for {label}.",
            )
    return rows


def pattern(folding, kinetics):
    """Descriptive signs of point estimates, never calibrated performance labels."""
    functional = [effects[k] for effects in kinetics.values() for k in ("kcat", "kcat_over_Km") if k in effects]
    if all(s < 0 for s in folding.values()) and all(s >= 0 for s in functional):
        return "concordant_favorable"
    if all(s > 0 for s in folding.values()) and all(s < 0 for s in functional):
        return "concordant_unfavorable"
    return "mixed_or_tied"


def _verify_assay_bytes(assay_doc, assay_raw, context):
    if assay_doc is None:
        return {
            "received_raw_assay": False,
            "formal_assay_sha256": context["assay_sha256"],
            "verified_via_formal_digests": True,
            "sha_proves_identity_only": True,
            "note": "Original assay.json was not supplied; verified identity via formal member digests.",
        }
    require(assay_doc.get("schema") == "gx.glycosidase_activity_assay/1", "Invalid assay schema.")
    raw_sha = hashlib.sha256(assay_raw).hexdigest()
    require(
        raw_sha == context["assay_sha256"],
        f"Assay raw bytes SHA-256 conflict: supplied {raw_sha} != formal assay_sha256 {context['assay_sha256']}.",
    )
    require(
        assay_doc.get("parent_id") == context["parent_id"],
        f"Assay parent_id conflict: supplied {assay_doc.get('parent_id')!r} != {context['parent_id']!r}.",
    )
    require(
        assay_doc.get("substrate_id") == context["substrate_id"],
        f"Assay substrate_id conflict: supplied {assay_doc.get('substrate_id')!r} != {context['substrate_id']!r}.",
    )
    for k in CONDITIONS:
        require(
            _num_close(assay_doc.get(k), context[k]),
            f"Assay {k} conflict: supplied {assay_doc.get(k)!r} != {context[k]!r}.",
        )
    return {
        "received_raw_assay": True,
        "raw_bytes_sha256": raw_sha,
        "matches_formal_assay_sha256": True,
        "sha_proves_identity_only": True,
        "note": "Raw assay.json bytes verified against formal assay_sha256; matching SHA proves identity only, not experimental stage.",
    }


def _verify_review_context(ctx_doc, context):
    if ctx_doc is None:
        return None, {
            "supplied": False,
            "schema": None,
            "identity_verified": True,
            "notes": ["No optional review_context supplied; target stage verification remains UNASSESSED / time_stage_unverified."],
        }
    schema = ctx_doc.get("schema")
    require(schema in CONTEXT_SCHEMAS, f"Unsupported review_context schema {schema!r}.")
    ctx_parent = ctx_doc.get("parent_id") or ctx_doc.get("accession")
    if ctx_parent is not None:
        require(
            ctx_parent == context["parent_id"],
            f"Context parent_id conflict: supplied {ctx_parent!r} != formal parent_id {context['parent_id']!r}.",
        )
    for field in ("panel_sha256", "assay_sha256", "sequence_sha256", "substrate_id"):
        if field in ctx_doc and ctx_doc[field] is not None:
            require(
                ctx_doc[field] == context[field],
                f"Context {field} conflict: supplied {ctx_doc[field]!r} != formal {field} {context[field]!r}.",
            )
    notes = []
    if schema in ("gx.food_trehalase_assay_materials/1", "gx.food_trehalase_parent/1"):
        conds = ctx_doc.get("conditions") or {}
        if "hold_minutes" in conds:
            notes.append(
                "Historical conditions.hold_minutes in trehalase materials does not specify experimental measurement stage."
            )
    return ctx_doc, {
        "supplied": True,
        "schema": schema,
        "identity_verified": True,
        "source": ctx_doc.get("source") or ctx_doc.get("provenance"),
        "notes": notes,
    }


def _classify_training_overlap(models, activity_all, review_ctx):
    ctx_evidence = (review_ctx or {}).get("training_overlap_evidence") or {}
    out = {}
    for method in activity_all:
        note = str((models[method].get("metadata") or {}).get("training_overlap") or "").strip()
        override = ctx_evidence.get(method) if isinstance(ctx_evidence, dict) else None
        status = "unconfirmed"
        sources = []
        supports_holdout = False

        supported = ("confirmed_overlap", "exact_sequence_absent_homolog_unaudited", "verified_disjoint", "unconfirmed")
        audit_note = None
        for declared in (override, (models[method].get("metadata") or {}).get("training_overlap_evidence")):
            if not isinstance(declared, dict):
                continue
            audit_note = audit_note or declared.get("note")
            raw_sources = declared.get("evidence_sources")
            if not isinstance(raw_sources, list) or declared.get("status") not in supported:
                continue
            located = [source for source in raw_sources if isinstance(source, str) and source.strip()]
            if located:
                sources = located
                status = declared["status"]
                supports_holdout = status == "verified_disjoint"
                break
        out[method] = {
            "status": status,
            "recorded_note": note or None,
            "reported_audit_note": audit_note,
            "evidence_sources": sources,
            "supports_prospective_holdout": supports_holdout,
        }
    return out


def _evaluate_exploratory_analyses(review_ctx, rows):
    if not isinstance(review_ctx, dict):
        return []
    raw_list = review_ctx.get("exploratory_analyses")
    if not raw_list:
        return []
    require(isinstance(raw_list, list), "review_context.exploratory_analyses must be a list.")
    results = []
    for idx, item in enumerate(raw_list):
        require(isinstance(item, dict), f"exploratory_analyses[{idx}] must be an object.")
        analysis_id = str(item.get("analysis_id") or f"exploratory_{idx + 1}")
        prov = item.get("provenance") or item.get("source")
        require(bool(prov), f"exploratory_analyses[{idx}] ({analysis_id}) requires explicit provenance/source.")
        rule = item.get("rule") if isinstance(item.get("rule"), dict) else {}
        min_frac = rule.get("min_functional_fraction_of_wt")
        req_neg_ddg = bool(rule.get("require_negative_ddg", True))

        if min_frac is not None:
            require(finite(min_frac) and 0 < float(min_frac) <= 2.0, "Invalid exploratory min_functional_fraction_of_wt.")
            min_frac_f = float(min_frac)
            matched = []
            per_variant = {}
            for row in rows:
                ddg_ok = (not req_neg_ddg) or all(v < 0 for v in row["stability_ddg"].values())
                ratios = [
                    2.0 ** val
                    for eff in row["activity_log2_ratio_to_wt"].values()
                    for k, val in eff.items()
                    if k in ("kcat", "kcat_over_Km")
                ]
                weakest = min(ratios) if ratios else 0.0
                passed = ddg_ok and weakest >= min_frac_f
                per_variant[row["id"]] = {
                    "ddg_all_negative": all(v < 0 for v in row["stability_ddg"].values()),
                    "weakest_functional_ratio_to_wt": round(weakest, 6),
                    "meets_exploratory_rule": passed,
                }
                if passed:
                    matched.append(row["id"])
            results.append({
                "analysis_id": analysis_id,
                "label": item.get("label") or analysis_id,
                "formal_gate": False,
                "exploratory_only": True,
                "calibrated": bool(item.get("calibrated", False)),
                "rule": {"min_functional_fraction_of_wt": min_frac_f, "require_negative_ddg": req_neg_ddg},
                "n_variants": len(rows),
                "n_matching": len(matched),
                "matching_ids": matched,
                "per_variant": per_variant,
                "provenance": prov,
                "note": item.get("note") or "Exploratory post-hoc sensitivity analysis; does not modify formal joint model counts.",
            })
        else:
            results.append({
                "analysis_id": analysis_id,
                "label": item.get("label") or analysis_id,
                "formal_gate": False,
                "exploratory_only": True,
                "calibrated": bool(item.get("calibrated", False)),
                "summary": item.get("summary"),
                "n_variants": len(rows),
                "n_matching": item.get("n_matching"),
                "matching_ids": list(item.get("matching_ids") or ()),
                "provenance": prov,
                "note": item.get("note") or "External exploratory analysis attached with provenance; does not modify formal counts.",
            })
    return results


def _evaluate_prospective_holdout(review_ctx, target_paired_ids, all_observed_ids, overlap_by_method):
    if not isinstance(review_ctx, dict):
        return {
            "applicable": False,
            "status": "NOT_APPLICABLE",
            "n_verifiable_holdout_variants": 0,
            "verifiable_holdout_ids": [],
            "excluded_reasons": {},
        }
    holdout_cfg = review_ctx.get("prospective_holdout")
    if not isinstance(holdout_cfg, dict) and review_ctx.get("evaluation_purpose") != "prospective_holdout":
        return {
            "applicable": False,
            "status": "NOT_APPLICABLE",
            "n_verifiable_holdout_variants": 0,
            "verifiable_holdout_ids": [],
            "excluded_reasons": {},
        }
    holdout_cfg = holdout_cfg if isinstance(holdout_cfg, dict) else {}
    use_target_pool = bool(holdout_cfg.get("require_target_endpoint_match", True))
    eligible_observed = set(target_paired_ids) if use_target_pool else set(all_observed_ids)
    records = holdout_cfg.get("variant_evidence") if isinstance(holdout_cfg.get("variant_evidence"), dict) else {}
    any_confirmed_overlap = any(v["status"] == "confirmed_overlap" for v in overlap_by_method.values())

    verifiable = []
    excluded = {}
    for vid in sorted(eligible_observed):
        ev = records.get(vid)
        if not isinstance(ev, dict):
            excluded[vid] = "missing_holdout_evidence"
            continue
        if not ev.get("holdout_verified"):
            excluded[vid] = ev.get("reason") or "holdout_not_verified"
            continue
        if not (ev.get("evidence_source") or ev.get("blinding_receipt") or ev.get("cutoff_date")):
            excluded[vid] = "missing_holdout_provenance"
            continue
        if ev.get("training_overlap_detected") or (any_confirmed_overlap and not ev.get("model_overlap_cleared")):
            excluded[vid] = "training_overlap_not_cleared"
            continue
        verifiable.append(vid)

    if not eligible_observed:
        status = "NO_PAIRED_OBSERVATIONS"
    elif verifiable:
        status = "VERIFIED_HOLDOUT"
    elif any_confirmed_overlap or any(r == "training_overlap_not_cleared" for r in excluded.values()):
        status = "OVERLAP_CONTAMINATED"
    else:
        status = "UNVERIFIED_HOLDOUT"

    return {
        "applicable": True,
        "status": status,
        "require_target_endpoint_match": use_target_pool,
        "n_paired_denominator": len(eligible_observed),
        "n_verifiable_holdout_variants": len(verifiable),
        "verifiable_holdout_ids": verifiable,
        "excluded_reasons": excluded,
        "provenance": holdout_cfg.get("provenance"),
    }


def review(
    reports,
    stability,
    measurements,
    parents,
    substrates,
    spearman,
    *,
    review_context=None,
    assay_doc=None,
    assay_raw=None,
):
    gen_name, gen = _detect_generation(reports, stability)
    full_kinetics = gen["full_kinetics"]
    temperature_model = gen["temperature_model"]
    activity_all = (*full_kinetics, temperature_model)
    stability_models = gen["stability"]

    models = indexed(reports, "method")
    first = models[activity_all[0]]
    context = {k: first[k] for k in CONTEXT}
    parent_id = context["parent_id"]
    require(parent_id in substrates["parents"] and parent_id in parents["parents"], "Unknown glycosidase parent.")
    parent = parents["parents"][parent_id]["sequence"]
    substrate = substrates["parents"][parent_id]
    require(
        context["sequence_sha256"] == digest(parent) and context["substrate_id"] == substrate["substrate_id"],
        "Release parent or registered substrate disagrees with activity report.",
    )
    require(
        stability["schema"] == "gx.glycosidase_stability_comparison/1"
        and all(stability[k] == context[k] for k in ("parent_id", "panel_sha256", "sequence_sha256")),
        "Different stability panel or parent.",
    )
    require(
        set(stability["models"]) == set(stability_models)
        and all(m["unit"] == "kcal/mol" and m["direction"] == "lower_is_more_stable" for m in stability["models"].values()),
        "Expected signed mutant-minus-WT folding predictions in kcal/mol.",
    )
    require(
        measurements["schema"] == "gx.glycosidase_activity_measurements/1"
        and all(measurements[k] == context[k] for k in ("parent_id", "panel_sha256", "assay_sha256")),
        "Different measurement assay, panel or parent.",
    )

    assay_verification = _verify_assay_bytes(assay_doc, assay_raw, context)
    verified_ctx, context_provenance = _verify_review_context(review_context, context)

    variants = indexed(stability["rows"], "id")
    require(variants and "WT" not in variants and len(variants) == stability["n_common_scored"], "Incomplete stability variant panel.")
    scores = {m: prediction_rows(models[m], variants, parent, context, temperature_model) for m in activity_all}

    row_effects = {}
    rows = []
    for label, st in variants.items():
        folding = {m: st["models"][m]["score"] for m in stability_models}
        require(all(finite(v) for v in folding.values()), "Invalid folding estimate.")
        effects = {m: scores[m][label]["log2_ratio_to_wt"] for m in activity_all}
        row_effects[label] = effects
        rows.append({
            "id": label,
            **{k: st[k] for k in IDENTITY},
            "stability_ddg": folding,
            "activity_log2_ratio_to_wt": effects,
            "point_estimate_pattern": pattern(folding, effects),
        })

    # Normalize both cohorts and stage_cohorts through the exact same domain comparator.
    cohorts = [
        compare_cohort(c, row_effects, context, spearman, full_kinetics, activity_all)
        for c in (measurements.get("cohorts") or ())
    ]
    stage_cohorts = [
        compare_cohort(sc, row_effects, context, spearman, full_kinetics, activity_all)
        for sc in (measurements.get("stage_cohorts") or ())
    ]
    all_cohorts_for_target = [*cohorts, *stage_cohorts]

    observed_by_variant, evidence_summary = summarize_observations(all_cohorts_for_target)
    for row in rows:
        row["observed_measurements"] = observed_by_variant.get(row["id"], {})

    observed_ids = {k for c in all_cohorts_for_target for k in c["valid_observed_ids"]}
    paired_ids = {
        k
        for c in all_cohorts_for_target
        for k in c["observed_log2_ratio_to_wt"]
        if k in c["valid_observed_ids"]
    }
    observed_zero_ids_all = sorted({k for c in all_cohorts_for_target for k in c["observed_zero_ids"]})

    # Target endpoint evaluation (separate provenance for declared target vs measured cohorts)
    declared_target = (verified_ctx or {}).get("target_endpoint") if isinstance(verified_ctx, dict) else None
    if not isinstance(declared_target, dict):
        target_eval = {
            "status": "UNASSESSED",
            "reason_code": "time_stage_unverified",
            "target_endpoint": None,
            "target_provenance": None,
            "n_target_absolute_variants": 0,
            "n_target_log2_effect_variants": 0,
            "n_target_paired_variants": 0,
            "n_target_observed_zero_variants": 0,
            "target_observed_zero_ids": [],
            "n_target_invalid_variants": 0,
            "target_invalid_ids": [],
            "n_target_below_loq_variants": 0,
            "target_below_loq_ids": [],
            "n_target_unmeasured_variants": len(variants),
            "target_unmeasured_ids": list(variants.keys()),
            "matched_cohorts": [],
            "unmatched_cohorts": [
                {
                    "endpoint": c["endpoint"],
                    "unit": c["unit"],
                    "measurement_stage": c["stage_classification"]["measurement_stage"],
                    "n_paired": c["n_paired"],
                    "differences": ["target_endpoint_not_declared: time_stage_unverified"],
                    "provenance": c["stage_classification"]["provenance"],
                }
                for c in all_cohorts_for_target
            ],
            "note": (
                "No explicit target_endpoint stage declaration provided; "
                "all original endpoint observations and model scores are preserved while target matching is UNASSESSED / time_stage_unverified."
            ),
        }
        target_paired_ids = set()
    else:
        t_cls = _classify_stage_spec(declared_target, is_target=True)
        matched_cohorts = []
        unmatched_cohorts = []
        target_paired_ids = set()
        target_zero_ids = set()
        target_absolute_ids = set()
        target_effect_ids = set()
        target_invalid_ids = set()
        target_below_loq_ids = set()
        for c in all_cohorts_for_target:
            c_cls = _classify_stage_spec(c, is_target=False)
            ok, diffs = _match_target_vs_measured(t_cls, c_cls)
            entry = {
                "endpoint": c["endpoint"],
                "unit": c["unit"],
                "measurement_stage": c_cls["stage"],
                "dimension": c_cls["dimension"],
                "reference_key": c_cls["reference_key"],
                "reference_value": c_cls["reference_value"],
                "n_observed": c["n_observed"],
                "n_paired": c["n_paired"],
                "n_log2_effects": c["n_log2_effects"],
                "observed_zero_ids": list(c["observed_zero_ids"]),
                **({"invalid_observations": c["invalid_observations"]} if c.get("invalid_observations") else {}),
                **({"below_loq_observations": c["below_loq_observations"]} if c.get("below_loq_observations") else {}),
                "provenance": c["stage_classification"]["provenance"],
                "conditions": c["conditions"],
            }
            if ok:
                matched_cohorts.append(entry)
                valid_set = set(c["valid_observed_ids"])
                target_absolute_ids.update(valid_set)
                target_paired_ids.update(k for k in c["observed_log2_ratio_to_wt"] if k in valid_set)
                target_effect_ids.update(
                    k for k, v in c["observed_log2_ratio_to_wt"].items()
                    if v is not None and k in valid_set
                )
                target_zero_ids.update(c["observed_zero_ids"])
                target_invalid_ids.update(c.get("invalid_observations") or ())
                target_below_loq_ids.update(c.get("below_loq_observations") or ())
            else:
                unmatched_cohorts.append({**entry, "differences": diffs})

        if not t_cls["stage_verified"]:
            t_status, t_reason = "UNASSESSED", "time_stage_unverified"
        elif target_paired_ids:
            t_status, t_reason = "ASSESSED", "matched"
        elif target_absolute_ids:
            t_status, t_reason = "UNASSESSED", "no_paired_observations"
        elif target_invalid_ids:
            t_status, t_reason = "UNASSESSED", "invalid_target_observations"
        elif target_below_loq_ids:
            t_status, t_reason = "UNASSESSED", "below_loq_only"
        elif unmatched_cohorts:
            if all(any("measured_unverified" in d for d in u["differences"]) for u in unmatched_cohorts):
                t_status, t_reason = "UNASSESSED", "time_stage_unverified"
            else:
                t_status, t_reason = "UNASSESSED", "endpoint_stage_mismatch"
        else:
            t_status, t_reason = "UNASSESSED", "no_target_observations"

        target_eval = {
            "status": t_status,
            "reason_code": t_reason,
            "target_endpoint": {
                "measurement_stage": t_cls["stage"],
                "stage_verified": t_cls["stage_verified"],
                "endpoint": t_cls["endpoint"],
                "dimension": t_cls["dimension"],
                "unit": t_cls["unit"],
                "reference_key": t_cls["reference_key"],
                "reference_value": t_cls["reference_value"],
                "conditions": t_cls["conditions"],
                "issues": t_cls["issues"],
            },
            "target_provenance": declared_target.get("provenance") or {"source": declared_target.get("source")},
            "n_target_absolute_variants": len(target_absolute_ids),
            "n_target_log2_effect_variants": len(target_effect_ids),
            "n_target_paired_variants": len(target_paired_ids),
            "n_target_observed_zero_variants": len(target_zero_ids),
            "target_observed_zero_ids": sorted(target_zero_ids),
            "n_target_invalid_variants": len(target_invalid_ids),
            "target_invalid_ids": sorted(target_invalid_ids),
            "n_target_below_loq_variants": len(target_below_loq_ids),
            "target_below_loq_ids": sorted(target_below_loq_ids),
            "n_target_unmeasured_variants": len(variants) - len(target_absolute_ids),
            "target_unmeasured_ids": [k for k in variants if k not in target_absolute_ids],
            "matched_cohorts": matched_cohorts,
            "unmatched_cohorts": unmatched_cohorts,
        }

    pattern_counts = {
        "concordant_favorable": sum(1 for r in rows if r["point_estimate_pattern"] == "concordant_favorable"),
        "concordant_unfavorable": sum(1 for r in rows if r["point_estimate_pattern"] == "concordant_unfavorable"),
        "mixed_or_tied": sum(1 for r in rows if r["point_estimate_pattern"] == "mixed_or_tied"),
    }
    favorable_ids = [r["id"] for r in rows if r["point_estimate_pattern"] == "concordant_favorable"]
    favorable_vs_observed = []
    for row in rows:
        if row["point_estimate_pattern"] == "concordant_favorable":
            obs = row["observed_measurements"]
            contradicted_eps = [
                ep for ep in ("kcat", "kcat_over_Km")
                if ep in obs and "below" in obs[ep]["directions"]
            ]
            favorable_vs_observed.append({
                "id": row["id"],
                "point_estimate_pattern": row["point_estimate_pattern"],
                "observed_measurements": obs,
                "reversed_by_observed_endpoints": contradicted_eps,
            })

    overlap_by_method = _classify_training_overlap(models, activity_all, verified_ctx)
    holdout_eval = _evaluate_prospective_holdout(verified_ctx, target_paired_ids, paired_ids, overlap_by_method)
    exploratory_analyses = _evaluate_exploratory_analyses(verified_ctx, rows)

    return {
        "schema": "gx.glycosidase_activity_review/3",
        "capability_version": "glycosidase-activity-review@7",
        "evidence_summary": evidence_summary,
        "model_generation": gen_name,
        **context,
        "n_variants": len(variants),
        "n_observed_variants": len(observed_ids),
        "n_observed_zero_variants": len(observed_zero_ids_all),
        "observed_zero_ids": observed_zero_ids_all,
        "n_target_observed_variants": target_eval["n_target_paired_variants"],
        "n_cohorts": len(cohorts),
        "n_stage_cohorts": len(stage_cohorts),
        "stability_metadata": {
            "models": {m: {k: stability["models"][m][k] for k in ("unit", "direction")} for m in stability_models},
            "unit": "kcal/mol",
            "direction": "lower_is_more_stable",
        },
        "conditioned_on_by_method": {m: models[m]["conditioned_on"] for m in activity_all},
        "method_notes": {
            m: {
                k: models[m]["metadata"][k]
                for k in (
                    "estimator", "efficiency_head", "kcat_over_Km_estimator",
                    "native_uncertainty_scale", "training_overlap", "conditioning",
                )
                if k in models[m]["metadata"]
            }
            for m in activity_all
        },
        "training_overlap_by_method": overlap_by_method,
        "units": UNITS,
        "wt_predictions": {m: scores[m]["WT"]["values"] for m in activity_all},
        "model_rank_agreement": {
            endpoint: [
                {
                    "methods": [a, b],
                    **spearman(
                        {k: row_effects[k][a][endpoint] for k in variants},
                        {k: row_effects[k][b][endpoint] for k in variants},
                    ),
                }
                for a, b in combinations(endpoint_methods(endpoint, full_kinetics, activity_all), 2)
            ]
            for endpoint in UNITS
        },
        "endpoints_by_method": {m: list(models[m]["units"]) for m in activity_all},
        "structure_sha256": stability["structure_sha256"],
        "assay_verification": assay_verification,
        "context_provenance": context_provenance,
        "formal_model_summary": {
            "n_variants": len(variants),
            **pattern_counts,
            "concordant_favorable_ids": favorable_ids,
            "favorable_vs_observed": favorable_vs_observed,
        },
        "target_endpoint_evaluation": target_eval,
        "prospective_holdout_evaluation": holdout_eval,
        "exploratory_analyses": exploratory_analyses,
        "rows": rows,
        "cohorts": cohorts,
        "stage_cohorts": stage_cohorts,
        "interpretation": [
            "All kinetic directions describe numerical shifts in each parameter. At a fixed substrate, larger kcat and kcat/Km favor turnover and low-substrate efficiency. Km alone cannot determine activity.",
            "Concordant favorable means both folding estimates are negative and all three turnover estimates and both efficiency estimates reach or exceed their own WT predictions. Concordant unfavorable requires both folding estimates to be positive and all five functional estimates to decrease. Other patterns are mixed or tied.",
            "Signs describe point estimates, including changes arbitrarily close to zero. Initial-rate kinetics, post-preheat residual activity, continuous timepoint rate, and cumulative yield are distinct experimental stages; same unit or same duration alone never establishes pairing.",
            "Cohorts and stage_cohorts follow identical endpoint-domain rules: strictly positive endpoints (Km) exclude invalid non-positive values with raw provenance retained, while valid zero activity, below-LOQ entries, and fit failures remain distinct.",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in (
        "activity-a", "activity-b", "temperature-model", "stability", "measurements",
        "review-context", "assay", "parents", "substrates", "statistics", "out",
    ):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    spearman = runpy.run_path(str(args.statistics))["spearman"]
    temperature_report = read(args.temperature_model)
    require(
        temperature_report.get("method") in ("dltkcat-activity@2", "dltkcat-activity@1"),
        "Third report must come from DLTKcat.",
    )

    rc_raw, rc_doc = read_bytes_and_json(args.review_context)
    assay_raw, assay_doc = read_bytes_and_json(args.assay)

    effective_ctx = None
    effective_assay_doc = None
    effective_assay_raw = None

    if rc_doc.get("schema") == "gx.glycosidase_activity_assay/1":
        effective_assay_doc, effective_assay_raw = rc_doc, rc_raw
    elif rc_doc.get("schema") not in SENTINEL_SCHEMAS:
        effective_ctx = rc_doc

    if assay_doc.get("schema") == "gx.glycosidase_activity_assay/1":
        if effective_assay_doc is not None:
            require(
                hashlib.sha256(effective_assay_raw).hexdigest() == hashlib.sha256(assay_raw).hexdigest(),
                "Conflicting assay.json attachments supplied at review_context and assay.",
            )
        effective_assay_doc, effective_assay_raw = assay_doc, assay_raw
    elif assay_doc.get("schema") not in SENTINEL_SCHEMAS:
        raise ValueError(f"Expected gx.glycosidase_activity_assay/1 at assay, got {assay_doc.get('schema')!r}.")

    result = review(
        [read(args.activity_a), read(args.activity_b), temperature_report],
        read(args.stability),
        read(args.measurements),
        read(args.parents),
        read(args.substrates),
        spearman,
        review_context=effective_ctx,
        assay_doc=effective_assay_doc,
        assay_raw=effective_assay_raw,
    )
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(json.dumps(result, allow_nan=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
