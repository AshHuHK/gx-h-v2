"""Independent non-biology OutputVerifier for meter telemetry & energy conservation.

Strict GX in-process sandbox compliance:
- Imports ONLY Python standard library.
- Independently recomputes the complete expected balance outcome directly from frozen
  `admission.inputs` via read-only `MethodContext(writable=False)` (`ctx.read_json`):
  1) Tolerance config may be shared across sites, but a `meter_spec.reported_loss_kwh`
     observation is ONLY accepted when both explicit `site_id`s match.
  2) Every conclusion-bearing field of the delivered `balance.json` (site, tolerance, flags,
     main/submeters/total, loss & source, inferred gap, residual, status) MUST match the
     frozen-input recomputation before ELIGIBLE is granted.
"""
from __future__ import annotations

import json
from typing import Any, Mapping

VERIFIER_ID = "org.gx.meter_energy.conservation_verifier/1"
OPERATOR_VERSION = "meter-energy-verifier/1.0"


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


def _explicit_site_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.lower() == "unknown_site":
        return None
    return cleaned


def _recompute_expected(series_doc: Mapping[str, Any], spec_doc: Mapping[str, Any]) -> dict[str, Any]:
    series_site = _explicit_site_id(series_doc.get("site_id"))
    spec_site = _explicit_site_id(spec_doc.get("site_id"))
    site_id = series_site or "unknown_site"
    tolerance = float(spec_doc.get("tolerance_kwh", 0.05))
    frozen_main = series_doc.get("main_meter_kwh")
    raw_subs = dict(series_doc.get("submeter_kwh_by_id") or {}) if isinstance(series_doc.get("submeter_kwh_by_id"), Mapping) else {}
    frozen_dropout = bool(series_doc.get("sensor_dropout", False))
    frozen_monotonic = bool(series_doc.get("timestamps_monotonic", True))

    unattributed_spec_loss = False
    if series_doc.get("reported_loss_kwh") is not None:
        frozen_loss: float | None = float(series_doc["reported_loss_kwh"])
        frozen_loss_source: str | None = "telemetry_series"
    elif spec_doc.get("reported_loss_kwh") is not None:
        if series_site and spec_site and spec_site == series_site:
            frozen_loss = float(spec_doc["reported_loss_kwh"])
            frozen_loss_source = "meter_spec"
        else:
            frozen_loss = None
            frozen_loss_source = None
            unattributed_spec_loss = True
    else:
        frozen_loss = None
        frozen_loss_source = None

    missing_channel = (
        frozen_dropout
        or frozen_main is None
        or not raw_subs
        or any(v is None for v in raw_subs.values())
    )
    norm_subs = {
        str(k): (round(float(v), 6) if v is not None else None) for k, v in sorted(raw_subs.items())
    }
    if missing_channel:
        return {
            "site_id": site_id,
            "tolerance_kwh": tolerance,
            "timestamps_monotonic": frozen_monotonic,
            "sensor_dropout": True,
            "main_meter_kwh": round(float(frozen_main), 6) if frozen_main is not None else None,
            "submeter_kwh_by_id": norm_subs,
            "submeter_total_kwh": None,
            "reported_loss_kwh": round(frozen_loss, 6) if frozen_loss is not None else None,
            "reported_loss_source": frozen_loss_source,
            "inferred_unaccounted_gap_kwh": None,
            "conservation_residual_kwh": None,
            "status": "unassessable_sensor_dropout",
            "_missing_channel": True,
            "_unattributed_spec_loss": unattributed_spec_loss,
            "_spec_site": spec_site or None,
        }

    main_val = float(frozen_main)
    sub_vals = {k: float(v) for k, v in norm_subs.items() if v is not None}
    sub_total = round(sum(sub_vals.values()), 6)
    inferred_gap = round(main_val - sub_total, 6)
    has_negative = main_val < 0.0 or any(v < 0.0 for v in sub_vals.values())
    sub_exceeds_main = round(sub_total - main_val, 6) > tolerance

    if (not frozen_monotonic) or has_negative or sub_exceeds_main:
        residual = round((sub_total + frozen_loss) - main_val, 6) if frozen_loss is not None else None
        status = "conservation_anomaly"
    elif frozen_loss is None:
        residual = None
        status = "unassessable_missing_loss_measurement"
    else:
        residual = round((sub_total + frozen_loss) - main_val, 6)
        within_tol = (frozen_loss >= -tolerance) and (abs(residual) <= tolerance)
        status = "conserved" if within_tol else "conservation_anomaly"

    return {
        "site_id": site_id,
        "tolerance_kwh": tolerance,
        "timestamps_monotonic": frozen_monotonic,
        "sensor_dropout": False,
        "main_meter_kwh": round(main_val, 6),
        "submeter_kwh_by_id": norm_subs,
        "submeter_total_kwh": sub_total,
        "reported_loss_kwh": round(frozen_loss, 6) if frozen_loss is not None else None,
        "reported_loss_source": frozen_loss_source,
        "inferred_unaccounted_gap_kwh": inferred_gap,
        "conservation_residual_kwh": residual,
        "status": status,
        "_missing_channel": False,
        "_unattributed_spec_loss": unattributed_spec_loss,
        "_spec_site": spec_site or None,
        "_has_negative": has_negative,
        "_sub_exceeds_main": sub_exceeds_main,
    }


def _output_contradictions(doc: Mapping[str, Any], exp: Mapping[str, Any]) -> list[str]:
    mismatches: list[str] = []
    if doc.get("schema") != "gx.meter_energy_balance/1":
        mismatches.append("schema_mismatch")
    if doc.get("site_id") != exp["site_id"]:
        mismatches.append("site_id_mismatch")
    if not _close(doc.get("tolerance_kwh"), exp["tolerance_kwh"]):
        mismatches.append("tolerance_mismatch")
    if type(doc.get("timestamps_monotonic")) is not bool or doc.get("timestamps_monotonic") != exp["timestamps_monotonic"]:
        mismatches.append("timestamps_monotonic_mismatch")
    if type(doc.get("sensor_dropout")) is not bool or doc.get("sensor_dropout") != exp["sensor_dropout"]:
        mismatches.append("sensor_dropout_mismatch")
    if not _close(doc.get("main_meter_kwh"), exp["main_meter_kwh"]):
        mismatches.append("main_meter_mismatch")
    if not _submeters_match(doc.get("submeter_kwh_by_id"), exp["submeter_kwh_by_id"]):
        mismatches.append("submeter_readings_mismatch")
    if not _close(doc.get("submeter_total_kwh"), exp["submeter_total_kwh"]):
        mismatches.append("submeter_total_mismatch")
    if exp["reported_loss_kwh"] is None and doc.get("reported_loss_kwh") is not None:
        mismatches.append("fabricated_reported_loss_without_input")
    elif not _close(doc.get("reported_loss_kwh"), exp["reported_loss_kwh"]):
        mismatches.append("reported_loss_mismatch")
    if doc.get("reported_loss_source") != exp["reported_loss_source"]:
        mismatches.append("reported_loss_source_mismatch")
    if not _close(doc.get("inferred_unaccounted_gap_kwh"), exp["inferred_unaccounted_gap_kwh"]):
        mismatches.append("inferred_gap_mismatch")
    if not _close(doc.get("conservation_residual_kwh"), exp["conservation_residual_kwh"]):
        mismatches.append("conservation_residual_mismatch")
    if doc.get("status") != exp["status"]:
        mismatches.append("status_mismatch")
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
            "consumption_eligibility": [
                {
                    "output_name": "balance.json",
                    "member_id": "unknown_site",
                    "structure_sha256": balance_sha,
                    "eligibility_status": "INELIGIBLE_CONTRADICTED",
                    "reason": "output_contradicts_frozen_inputs",
                }
            ],
        }

    # Read frozen upstream telemetry_series & meter_spec independently from admission.inputs via read-only ctx.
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
            "layer3_coordinate_recomputation": {
                "assessable": False,
                "reason": "missing_frozen_inputs_unassessable",
            },
            "schema_validation": {"valid": True, "checked_count": 1, "errors": []},
            "consumption_eligibility": [
                {
                    "output_name": "balance.json",
                    "member_id": str(doc.get("site_id") or "unknown_site"),
                    "structure_sha256": balance_sha,
                    "eligibility_status": "INELIGIBLE_UNASSESSED",
                    "reason": "missing_frozen_inputs_unassessable",
                }
            ],
        }

    series_doc = ctx.read_json(series_ref)
    spec_doc = ctx.read_json(spec_ref)
    exp = _recompute_expected(series_doc, spec_doc)
    site_id = exp["site_id"]
    tolerance = exp["tolerance_kwh"]

    layer1 = {
        "site_id": site_id,
        "spec_site_id": exp["_spec_site"],
        "tolerance_kwh": tolerance,
        "telemetry_series_ref": series_ref,
        "meter_spec_ref": spec_ref,
        "reported_loss_source": exp["reported_loss_source"],
        "independent_reported_loss_kwh": exp["reported_loss_kwh"],
        "unattributed_spec_loss_ignored": exp["_unattributed_spec_loss"],
    }
    layer2 = {
        "output_site_id": doc.get("site_id"),
        "output_tolerance_kwh": doc.get("tolerance_kwh"),
        "output_main_meter_kwh": doc.get("main_meter_kwh"),
        "output_submeter_total_kwh": doc.get("submeter_total_kwh"),
        "output_reported_loss_kwh": doc.get("reported_loss_kwh"),
        "output_reported_loss_source": doc.get("reported_loss_source"),
        "output_inferred_unaccounted_gap_kwh": doc.get("inferred_unaccounted_gap_kwh"),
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
            "consumption_eligibility": [
                {
                    "output_name": "balance.json",
                    "member_id": site_id,
                    "structure_sha256": balance_sha,
                    "eligibility_status": elig,
                    "reason": reason,
                }
            ],
        }

    # 1. Full delivered-output fidelity check against frozen-input recomputation (C2).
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

    # 2. Independent physical refutation on non-null readings (even when reported_loss_kwh is absent!).
    nonnull_neg = (exp["main_meter_kwh"] is not None and exp["main_meter_kwh"] < 0.0) or any(
        v is not None and v < 0.0 for v in exp["submeter_kwh_by_id"].values()
    ) or (exp["reported_loss_kwh"] is not None and exp["reported_loss_kwh"] < -tolerance)

    if (not exp["timestamps_monotonic"]) or nonnull_neg:
        return _receipt(
            "CONTRADICTED",
            "INELIGIBLE_CONTRADICTED",
            "energy_conservation_violated",
            {
                "assessable": True,
                "timestamps_monotonic": exp["timestamps_monotonic"],
                "has_negative_reading": nonnull_neg,
            },
        )

    if exp["_missing_channel"]:
        return _receipt(
            "UNASSESSED",
            "INELIGIBLE_UNASSESSED",
            "missing_telemetry_channel_unassessable",
            {
                "assessable": False,
                "sensor_dropout": True,
                "reason": "missing_telemetry_channel_unassessable",
            },
        )

    if exp["_sub_exceeds_main"]:
        return _receipt(
            "CONTRADICTED",
            "INELIGIBLE_CONTRADICTED",
            "energy_conservation_violated",
            {
                "assessable": True,
                "timestamps_monotonic": exp["timestamps_monotonic"],
                "recomputed_submeter_total_kwh": exp["submeter_total_kwh"],
                "inferred_unaccounted_gap_kwh": exp["inferred_unaccounted_gap_kwh"],
                "sub_exceeds_main": True,
            },
        )

    # 3. Missing site-attributed independent reported_loss_kwh (C1 + C): UNASSESSED!
    if exp["reported_loss_kwh"] is None:
        reason = (
            "unattributed_spec_loss_ignored_unassessable"
            if exp["_unattributed_spec_loss"]
            else "missing_independent_loss_measurement_unassessable"
        )
        return _receipt(
            "UNASSESSED",
            "INELIGIBLE_UNASSESSED",
            reason,
            {
                "assessable": False,
                "timestamps_monotonic": exp["timestamps_monotonic"],
                "recomputed_submeter_total_kwh": exp["submeter_total_kwh"],
                "inferred_unaccounted_gap_kwh": exp["inferred_unaccounted_gap_kwh"],
                "reported_loss_source": None,
                "unattributed_spec_loss_ignored": exp["_unattributed_spec_loss"],
                "reason": reason,
            },
        )

    # 4. Site-attributed independent reported_loss_kwh present: enforce conservation tolerance.
    residual_violated = abs(exp["conservation_residual_kwh"]) > tolerance
    verdict = "CONTRADICTED" if residual_violated else "VERIFIED"
    elig = "INELIGIBLE_CONTRADICTED" if residual_violated else "ELIGIBLE"
    reason = "energy_conservation_violated" if residual_violated else "energy_conservation_verified"

    return _receipt(
        verdict,
        elig,
        reason,
        {
            "assessable": True,
            "timestamps_monotonic": exp["timestamps_monotonic"],
            "recomputed_submeter_total_kwh": exp["submeter_total_kwh"],
            "independent_reported_loss_kwh": exp["reported_loss_kwh"],
            "reported_loss_source": exp["reported_loss_source"],
            "inferred_unaccounted_gap_kwh": exp["inferred_unaccounted_gap_kwh"],
            "recomputed_residual_kwh": exp["conservation_residual_kwh"],
            "sub_exceeds_main": False,
            "has_negative_reading": False,
        },
    )


def register(ctx: Any) -> None:
    ctx.verifiers.register(
        VERIFIER_ID,
        operator_version=OPERATOR_VERSION,
        evaluate=_evaluate,
    )
