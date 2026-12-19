"""Independent non-biology OutputVerifier v2 for lossless windowed meter conservation audits.

Strict GX in-process sandbox compliance:
- Imports ONLY Python standard library and relative `meter_object` (zero verdict logic in reader).
- Independently recomputes conservation, unit matching, tz-aware window alignment,
  3-way channel coverage (missing key vs explicit null vs true zero), expected-channel
  completeness, and site+window-attributed reported loss directly from frozen `admission.inputs`.
"""
from __future__ import annotations

import json
from typing import Any, Mapping

from . import meter_object

VERIFIER_ID = "org.gx.meter_energy.conservation_verifier/2"
OPERATOR_VERSION = "meter-energy-verifier/2.0"


def _input_ref_by_role(admission: Mapping[str, Any] | None, role: str) -> str | None:
    if not isinstance(admission, Mapping):
        return None
    for item in admission.get("inputs") or ():
        if isinstance(item, Mapping) and item.get("role") == role and item.get("artifact_ref"):
            return str(item["artifact_ref"])
    return None


def _close(a: Any, b: Any, eps: float = 1e-5) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, bool) or isinstance(b, bool):
        return False
    if not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
        return False
    return abs(float(a) - float(b)) <= eps


def _submeters_match(actual: Any, expected: Mapping[str, float | None], eps: float = 1e-5) -> bool:
    if not isinstance(actual, Mapping):
        return False
    if set(str(k) for k in actual.keys()) != set(expected.keys()):
        return False
    return all(_close(actual.get(k), v, eps=eps) for k, v in expected.items())


def _recompute_expected(series_doc: Mapping[str, Any], spec_doc: Mapping[str, Any]) -> dict[str, Any]:
    series = meter_object.parse_telemetry_series(series_doc)
    spec = meter_object.parse_meter_spec(spec_doc)
    app = meter_object.spec_applicability(series, spec)

    series_site = app["series_site_id"]
    spec_site = app["spec_site_id"]
    site_id = series_site or "unknown_site"
    tolerance = app["applicable_tolerance_kwh"]
    tolerance_source = app["tolerance_source"]
    win_aligned = app["window_aligned"]

    series_loss = series["reported_loss_kwh"]
    spec_loss = app["applicable_spec_reported_loss_kwh"]
    unattributed_spec_loss = app["unattributed_spec_loss"]
    conflicting_losses: dict[str, float] | None = None
    if series_loss is not None and spec_loss is not None:
        if abs(series_loss - spec_loss) <= 1e-5:
            reported_loss: float | None = round((series_loss + spec_loss) / 2.0, 6)
            reported_loss_source: str | None = "telemetry_series_and_meter_spec"
        else:
            reported_loss = None
            reported_loss_source = "conflicting_telemetry_and_spec"
            conflicting_losses = {"telemetry_series": series_loss, "meter_spec": spec_loss}
    elif series_loss is not None:
        reported_loss = series_loss
        reported_loss_source = "telemetry_series"
    elif spec_loss is not None:
        reported_loss = spec_loss
        reported_loss_source = "meter_spec"
    else:
        reported_loss = None
        reported_loss_source = None

    subs = dict(series["submeter_kwh_by_id"])
    main_kwh = series["main_meter_kwh"]
    expected_ch = sorted(
        set(series["expected_channels"] or ()) | set(app["applicable_spec_expected_channels"] or ())
    )
    missing_expected_ch = [ch for ch in expected_ch if ch not in subs]

    base: dict[str, Any] = {
        "schema": meter_object.BALANCE_SCHEMA_V2,
        "object_type": meter_object.BALANCE_REPORT_OBJECT_TYPE,
        "site_id": site_id,
        "spec_site_id": spec_site,
        "spec_applicable": app["spec_applicable"],
        "unit": series["unit"],
        "unit_explicit": series["unit_explicit"],
        "spec_unit": spec["unit"],
        "spec_unit_explicit": spec["unit_explicit"],
        "window": series["window"],
        "spec_window": spec["window"],
        "window_aligned": win_aligned,
        "cadence_minutes": series["cadence_minutes"],
        "cadence_valid": series["cadence_valid"],
        "expected_interval_count": series["expected_interval_count"],
        "missing_interval_timestamps": list(series["missing_interval_timestamps"]),
        "unexpected_interval_timestamps": list(series["unexpected_interval_timestamps"]),
        "incomplete_interval_coverage": series["incomplete_interval_coverage"],
        "tolerance_kwh": tolerance,
        "tolerance_source": tolerance_source,
        "timestamps_monotonic": series["timestamps_monotonic"],
        "duplicate_timestamps": series["duplicate_timestamps"],
        "all_timestamps_tz_aware": series["all_timestamps_tz_aware"],
        "intervals_out_of_window_count": series["intervals_out_of_window_count"],
        "sensor_dropout": series["sensor_dropout"],
        "incomplete_channel_coverage": series["incomplete_channel_coverage"],
        "missing_expected_channels": missing_expected_ch,
        "main_meter_kwh": main_kwh,
        "submeter_kwh_by_id": subs,
        "submeter_total_kwh": None,
        "reported_loss_kwh": reported_loss,
        "reported_loss_source": reported_loss_source,
        "conflicting_reported_losses": conflicting_losses,
        "inferred_unaccounted_gap_kwh": None,
        "conservation_residual_kwh": None,
        "_spec_site": spec_site,
        "_site_mismatch": app["site_mismatch"],
        "_unattributed_spec_loss": unattributed_spec_loss,
        "_unit_mismatch": series["unit_explicit"] and spec["unit_explicit"] and (series["unit"] != spec["unit"]),
        "_missing_unit": (not series["unit_explicit"]) or (not spec["unit_explicit"]),
        "_missing_window": (not series["has_explicit_window"]) or (not spec["has_explicit_window"]),
        "_invalid_window": (
            (series["has_explicit_window"] and not series["window_valid"])
            or (spec["has_explicit_window"] and not spec["window_valid"])
            or (not series["timestamps_valid"])
            or (series["has_explicit_window"] and not series["all_timestamps_tz_aware"])
            or series["intervals_out_of_window_count"] > 0
        ),
        "_window_mismatch": (
            series["has_explicit_window"]
            and spec["has_explicit_window"]
            and series["window_valid"]
            and spec["window_valid"]
            and win_aligned is not True
        ),
    }

    if base["_unit_mismatch"]:
        base["status"] = "unassessable_unit_mismatch"
        return base
    if base["_missing_window"]:
        base["status"] = "unassessable_missing_window"
        return base
    if base["_invalid_window"]:
        base["status"] = "unassessable_invalid_window"
        return base
    if base["_window_mismatch"]:
        base["status"] = "unassessable_window_mismatch"
        return base
    if base["_missing_unit"]:
        base["status"] = "unassessable_missing_unit"
        return base

    neg_tol = tolerance if tolerance is not None else 0.0
    interval_neg = any(
        (row.get("main_kwh") is not None and float(row["main_kwh"]) < 0.0)
        or any(v is not None and float(v) < 0.0 for v in (row.get("submeters") or {}).values())
        for row in series.get("intervals") or ()
    )
    has_nonnull_neg = interval_neg or (main_kwh is not None and main_kwh < 0.0) or any(
        v is not None and v < 0.0 for v in subs.values()
    ) or (reported_loss is not None and reported_loss < -neg_tol)
    base["_has_nonnull_neg"] = has_nonnull_neg
    if (not series["timestamps_monotonic"]) or series["duplicate_timestamps"] or has_nonnull_neg:
        base["status"] = "conservation_anomaly"
        return base

    if missing_expected_ch:
        base["status"] = "unassessable_missing_expected_channel"
        return base
    if series["incomplete_interval_coverage"] or (not series["cadence_valid"]):
        base["status"] = "unassessable_incomplete_interval_coverage"
        return base
    if series["incomplete_channel_coverage"]:
        base["status"] = "unassessable_incomplete_channel_coverage"
        return base
    if series["sensor_dropout"] or main_kwh is None or not subs or any(v is None for v in subs.values()):
        base["status"] = "unassessable_sensor_dropout"
        return base

    main_val = float(main_kwh)
    sub_vals = {k: float(v) for k, v in subs.items() if v is not None}
    sub_total = round(sum(sub_vals.values()), 6)
    inferred_gap = round(main_val - sub_total, 6)
    base["submeter_total_kwh"] = sub_total
    base["inferred_unaccounted_gap_kwh"] = inferred_gap
    if reported_loss is not None:
        base["conservation_residual_kwh"] = round((sub_total + reported_loss) - main_val, 6)

    if not app["spec_applicable"] or tolerance is None:
        base["status"] = (
            "unassessable_spec_site_mismatch"
            if app["site_mismatch"]
            else "unassessable_missing_applicable_spec"
        )
        return base

    sub_exceeds_main = round(sub_total - main_val, 6) > tolerance
    base["_sub_exceeds_main"] = sub_exceeds_main
    if sub_exceeds_main:
        base["status"] = "conservation_anomaly"
        return base
    if conflicting_losses is not None:
        base["status"] = "unassessable_conflicting_loss_measurements"
        return base
    if reported_loss is None:
        base["status"] = "unassessable_missing_loss_measurement"
        return base

    residual = base["conservation_residual_kwh"]
    within_tol = (reported_loss >= -tolerance) and (abs(residual) <= tolerance)
    base["status"] = "conserved" if within_tol else "conservation_anomaly"
    return base


def _output_contradictions(doc: Mapping[str, Any], exp: Mapping[str, Any]) -> list[str]:
    mismatches: list[str] = []
    if doc.get("schema") != meter_object.BALANCE_SCHEMA_V2:
        mismatches.append("schema_mismatch")
    for k in (
        "object_type", "site_id", "spec_site_id", "spec_applicable",
        "unit", "unit_explicit", "spec_unit", "spec_unit_explicit",
        "window", "spec_window", "window_aligned",
        "cadence_minutes", "cadence_valid", "expected_interval_count",
        "missing_interval_timestamps", "unexpected_interval_timestamps", "incomplete_interval_coverage",
        "tolerance_source",
        "timestamps_monotonic", "duplicate_timestamps", "all_timestamps_tz_aware",
        "intervals_out_of_window_count", "sensor_dropout", "incomplete_channel_coverage",
        "missing_expected_channels", "reported_loss_source", "status",
    ):
        if doc.get(k) != exp[k]:
            mismatches.append(f"{k}_mismatch")
    for k in ("tolerance_kwh", "main_meter_kwh", "submeter_total_kwh", "inferred_unaccounted_gap_kwh", "conservation_residual_kwh"):
        if not _close(doc.get(k), exp[k]):
            mismatches.append(f"{k}_mismatch")
    if not _submeters_match(doc.get("submeter_kwh_by_id"), exp["submeter_kwh_by_id"]):
        mismatches.append("submeter_readings_mismatch")
    exp_conflict = exp.get("conflicting_reported_losses")
    doc_conflict = doc.get("conflicting_reported_losses")
    if exp_conflict is None:
        if doc_conflict is not None:
            mismatches.append("conflicting_reported_losses_mismatch")
    elif not _submeters_match(doc_conflict, exp_conflict):
        mismatches.append("conflicting_reported_losses_mismatch")
    if exp["reported_loss_kwh"] is None and doc.get("reported_loss_kwh") is not None:
        mismatches.append("fabricated_reported_loss_without_input")
    elif not _close(doc.get("reported_loss_kwh"), exp["reported_loss_kwh"]):
        mismatches.append("reported_loss_mismatch")
    return mismatches


def _evaluate(
    *,
    run_id: str,
    job_id: str,
    capability: str,
    staged_files: dict[str, tuple[Any, str]],
    admission: Mapping[str, Any] | None = None,
    ctx: Any = None,
    **_extra: Any,
) -> dict[str, Any]:
    if ctx is not None and getattr(ctx, "_writable", False):
        raise AssertionError("plugin verifier must receive read-only MethodContext(writable=False)")

    published_outputs = [
        {"output_name": name, "sha256": sha} for name, (_, sha) in sorted(staged_files.items())
    ]

    if "balance.json" not in staged_files:
        return {
            "schema": "gx.sci_verification_receipt/1",
            "job_id": job_id,
            "run_id": run_id,
            "capability": capability,
            "operator_version": OPERATOR_VERSION,
            "overall_scientific_verdict": "UNASSESSED",
            "published_outputs": published_outputs,
            "layer1_frozen_intent": {"required_output": "balance.json"},
            "layer2_model_actual_read": {"present_outputs": sorted(staged_files)},
            "layer3_coordinate_recomputation": {"assessable": False, "reason": "missing_balance_output"},
            "schema_validation": {"valid": False, "checked_count": 1, "errors": ["missing balance.json"]},
            "consumption_eligibility": [],
        }

    balance_path, balance_sha = staged_files["balance.json"]
    doc = json.loads(balance_path.read_text(encoding="utf-8"))
    if not isinstance(doc, Mapping):
        return {
            "schema": "gx.sci_verification_receipt/1",
            "job_id": job_id,
            "run_id": run_id,
            "capability": capability,
            "operator_version": OPERATOR_VERSION,
            "overall_scientific_verdict": "CONTRADICTED",
            "published_outputs": published_outputs,
            "layer1_frozen_intent": {"required_output": "balance.json"},
            "layer2_model_actual_read": {"json_type": type(doc).__name__},
            "layer3_coordinate_recomputation": {"assessable": True, "output_contradictions": ["non_object_balance_json"]},
            "schema_validation": {"valid": False, "checked_count": 1, "errors": ["balance.json must be a JSON object"]},
            "consumption_eligibility": [{
                "output_name": "balance.json",
                "member_id": "unknown_site",
                "structure_sha256": balance_sha,
                "eligibility_status": "INELIGIBLE_CONTRADICTED",
                "reason": "output_contradicts_frozen_inputs",
            }],
        }

    series_ref = _input_ref_by_role(admission, "telemetry_series")
    spec_ref = _input_ref_by_role(admission, "meter_spec")
    if ctx is None or not series_ref or not spec_ref:
        return {
            "schema": "gx.sci_verification_receipt/1",
            "job_id": job_id,
            "run_id": run_id,
            "capability": capability,
            "operator_version": OPERATOR_VERSION,
            "overall_scientific_verdict": "UNASSESSED",
            "published_outputs": published_outputs,
            "layer1_frozen_intent": {"telemetry_series_ref": series_ref, "meter_spec_ref": spec_ref},
            "layer2_model_actual_read": {"site_id": doc.get("site_id")},
            "layer3_coordinate_recomputation": {"assessable": False, "reason": "missing_frozen_inputs_unassessable"},
            "schema_validation": {"valid": True, "checked_count": 1, "errors": []},
            "consumption_eligibility": [{
                "output_name": "balance.json",
                "member_id": str(doc.get("site_id") or "unknown_site"),
                "structure_sha256": balance_sha,
                "eligibility_status": "INELIGIBLE_UNASSESSED",
                "reason": "missing_frozen_inputs_unassessable",
            }],
        }

    try:
        series_doc = ctx.read_json(series_ref)
        spec_doc = ctx.read_json(spec_ref)
        exp = _recompute_expected(series_doc, spec_doc)
    except Exception as exc:
        return {
            "schema": "gx.sci_verification_receipt/1",
            "job_id": job_id,
            "run_id": run_id,
            "capability": capability,
            "operator_version": OPERATOR_VERSION,
            "overall_scientific_verdict": "UNASSESSED",
            "published_outputs": published_outputs,
            "layer1_frozen_intent": {"telemetry_series_ref": series_ref, "meter_spec_ref": spec_ref},
            "layer2_model_actual_read": {"site_id": doc.get("site_id")},
            "layer3_coordinate_recomputation": {"assessable": False, "reason": "frozen_input_parse_error", "error": str(exc)},
            "schema_validation": {"valid": False, "checked_count": 1, "errors": [str(exc)]},
            "consumption_eligibility": [{
                "output_name": "balance.json",
                "member_id": str(doc.get("site_id") or "unknown_site"),
                "structure_sha256": balance_sha,
                "eligibility_status": "INELIGIBLE_UNASSESSED",
                "reason": "frozen_input_parse_error",
            }],
        }

    site_id = exp["site_id"]
    layer1 = {
        "object_type": exp["object_type"],
        "site_id": site_id,
        "spec_site_id": exp["_spec_site"],
        "spec_applicable": exp["spec_applicable"],
        "unit": exp["unit"],
        "unit_explicit": exp["unit_explicit"],
        "spec_unit": exp["spec_unit"],
        "spec_unit_explicit": exp["spec_unit_explicit"],
        "window": exp["window"],
        "spec_window": exp["spec_window"],
        "window_aligned": exp["window_aligned"],
        "cadence_minutes": exp["cadence_minutes"],
        "expected_interval_count": exp["expected_interval_count"],
        "missing_interval_timestamps": exp["missing_interval_timestamps"],
        "tolerance_kwh": exp["tolerance_kwh"],
        "tolerance_source": exp["tolerance_source"],
        "telemetry_series_ref": series_ref,
        "meter_spec_ref": spec_ref,
        "reported_loss_source": exp["reported_loss_source"],
        "independent_reported_loss_kwh": exp["reported_loss_kwh"],
        "conflicting_reported_losses": exp["conflicting_reported_losses"],
        "unattributed_spec_loss_ignored": exp["_unattributed_spec_loss"],
    }
    layer2 = {
        "output_object_type": doc.get("object_type"),
        "output_site_id": doc.get("site_id"),
        "output_unit": doc.get("unit"),
        "output_window": doc.get("window"),
        "output_spec_window": doc.get("spec_window"),
        "output_window_aligned": doc.get("window_aligned"),
        "output_main_meter_kwh": doc.get("main_meter_kwh"),
        "output_submeter_total_kwh": doc.get("submeter_total_kwh"),
        "output_reported_loss_kwh": doc.get("reported_loss_kwh"),
        "output_reported_loss_source": doc.get("reported_loss_source"),
        "output_conflicting_reported_losses": doc.get("conflicting_reported_losses"),
        "output_conservation_residual_kwh": doc.get("conservation_residual_kwh"),
        "output_status": doc.get("status"),
    }

    def _receipt(verdict: str, elig: str, reason: str, layer3: dict[str, Any]) -> dict[str, Any]:
        return {
            "schema": "gx.sci_verification_receipt/1",
            "job_id": job_id,
            "run_id": run_id,
            "capability": capability,
            "operator_version": OPERATOR_VERSION,
            "overall_scientific_verdict": verdict,
            "published_outputs": published_outputs,
            "layer1_frozen_intent": layer1,
            "layer2_model_actual_read": layer2,
            "layer3_coordinate_recomputation": layer3,
            "schema_validation": {"valid": True, "checked_count": 1, "errors": []},
            "consumption_eligibility": [{
                "output_name": "balance.json",
                "member_id": site_id,
                "structure_sha256": balance_sha,
                "eligibility_status": elig,
                "reason": reason,
            }],
        }

    contradictions = _output_contradictions(doc, exp)
    if contradictions:
        return _receipt(
            "CONTRADICTED",
            "INELIGIBLE_CONTRADICTED",
            "output_contradicts_frozen_inputs",
            {
                "assessable": True,
                "output_contradictions": contradictions,
                "recomputed_submeter_total_kwh": exp["submeter_total_kwh"],
                "recomputed_residual_kwh": exp["conservation_residual_kwh"],
                "recomputed_status": exp["status"],
            },
        )

    status = exp["status"]
    if status == "conserved":
        return _receipt(
            "VERIFIED",
            "ELIGIBLE",
            "energy_conservation_verified",
            {
                "assessable": True,
                "timestamps_monotonic": exp["timestamps_monotonic"],
                "window_aligned": True,
                "recomputed_submeter_total_kwh": exp["submeter_total_kwh"],
                "independent_reported_loss_kwh": exp["reported_loss_kwh"],
                "reported_loss_source": exp["reported_loss_source"],
                "inferred_unaccounted_gap_kwh": exp["inferred_unaccounted_gap_kwh"],
                "recomputed_residual_kwh": exp["conservation_residual_kwh"],
            },
        )
    if status == "conservation_anomaly":
        return _receipt(
            "CONTRADICTED",
            "INELIGIBLE_CONTRADICTED",
            "energy_conservation_violated",
            {
                "assessable": True,
                "timestamps_monotonic": exp["timestamps_monotonic"],
                "duplicate_timestamps": exp["duplicate_timestamps"],
                "has_negative_reading": bool(exp.get("_has_nonnull_neg")),
                "sub_exceeds_main": bool(exp.get("_sub_exceeds_main")),
                "recomputed_submeter_total_kwh": exp["submeter_total_kwh"],
                "recomputed_residual_kwh": exp["conservation_residual_kwh"],
            },
        )
    # Explicit unassessable categories (unit, missing/invalid/mismatched window, missing expected channel,
    # missing key incomplete coverage, explicit null dropout, missing/unattributed loss)
    reason = (
        "unattributed_spec_loss_ignored_unassessable"
        if status == "unassessable_missing_loss_measurement" and exp["_unattributed_spec_loss"]
        else status
    )
    return _receipt(
        "UNASSESSED",
        "INELIGIBLE_UNASSESSED",
        reason,
        {
            "assessable": False,
            "reason": reason,
            "unit": exp["unit"],
            "unit_explicit": exp["unit_explicit"],
            "spec_unit": exp["spec_unit"],
            "spec_unit_explicit": exp["spec_unit_explicit"],
            "spec_applicable": exp["spec_applicable"],
            "tolerance_source": exp["tolerance_source"],
            "window_aligned": exp["window_aligned"],
            "cadence_minutes": exp["cadence_minutes"],
            "missing_interval_timestamps": exp["missing_interval_timestamps"],
            "incomplete_interval_coverage": exp["incomplete_interval_coverage"],
            "incomplete_channel_coverage": exp["incomplete_channel_coverage"],
            "sensor_dropout": exp["sensor_dropout"],
            "missing_expected_channels": exp["missing_expected_channels"],
            "conflicting_reported_losses": exp["conflicting_reported_losses"],
            "recomputed_residual_kwh": exp["conservation_residual_kwh"],
        },
    )


def register(ctx: Any) -> None:
    ctx.verifiers.register(
        VERIFIER_ID,
        operator_version=OPERATOR_VERSION,
        evaluate=_evaluate,
    )
