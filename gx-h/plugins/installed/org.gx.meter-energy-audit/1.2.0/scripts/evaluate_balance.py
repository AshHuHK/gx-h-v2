"""Compute electrical feeder energy balance and conservation residual from lossless meter.time_series/1 + meter.spec/1."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import sys
from typing import Any

EXPECTED_READER_SHA256 = "2357072112f7dfff19349f38ed2b109d47ed1f1a4e36c3b96db4f99b0db3053a"


def _load_verified_reader() -> Any:
    reader_path = pathlib.Path(__file__).resolve().parent / "meter_object.py"
    digest = hashlib.sha256(reader_path.read_bytes()).hexdigest()
    if digest != EXPECTED_READER_SHA256:
        raise RuntimeError(
            f"meter_object.py SHA-256 mismatch: expected {EXPECTED_READER_SHA256}, got {digest}"
        )
    spec = importlib.util.spec_from_file_location("gx_meter_object_verified", str(reader_path))
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load verified meter_object.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> None:
    series_path = pathlib.Path(sys.argv[1])
    spec_path = pathlib.Path(sys.argv[2])
    out_dir = pathlib.Path(sys.argv[3])
    out_dir.mkdir(parents=True, exist_ok=True)

    meter_object = _load_verified_reader()
    series_doc = json.loads(series_path.read_text(encoding="utf-8"))
    spec_doc = json.loads(spec_path.read_text(encoding="utf-8"))

    series = meter_object.parse_telemetry_series(series_doc)
    spec = meter_object.parse_meter_spec(spec_doc)

    series_site = series["site_id"]
    spec_site = spec["site_id"]
    site_id = series_site or "unknown_site"
    tolerance = spec["tolerance_kwh"]
    win_aligned = meter_object.windows_aligned(series["window"], spec["window"])

    series_loss = series["reported_loss_kwh"]
    spec_loss = spec["reported_loss_kwh"]
    spec_loss_applicable = (
        spec_loss is not None
        and bool(series_site)
        and bool(spec_site)
        and spec_site == series_site
        and win_aligned is True
    )
    conflicting_losses: dict[str, float] | None = None
    if series_loss is not None and spec_loss_applicable:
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
    elif spec_loss_applicable:
        reported_loss = spec_loss
        reported_loss_source = "meter_spec"
    else:
        reported_loss = None
        reported_loss_source = None

    subs = dict(series["submeter_kwh_by_id"])
    main_kwh = series["main_meter_kwh"]
    expected_ch = sorted(set(series["expected_channels"] or ()) | set(spec["expected_channels"] or ()))
    missing_expected_ch = [ch for ch in expected_ch if ch not in subs]

    balance: dict[str, Any] = {
        "schema": meter_object.BALANCE_SCHEMA_V2,
        "object_type": meter_object.BALANCE_REPORT_OBJECT_TYPE,
        "site_id": site_id,
        "unit": series["unit"],
        "spec_unit": spec["unit"],
        "window": series["window"],
        "spec_window": spec["window"],
        "window_aligned": win_aligned,
        "tolerance_kwh": tolerance,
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
    }

    unit_mismatch = series["unit"] != spec["unit"]
    missing_window = (not series["has_explicit_window"]) or (not spec["has_explicit_window"])
    invalid_window = (
        (series["has_explicit_window"] and not series["window_valid"])
        or (spec["has_explicit_window"] and not spec["window_valid"])
        or (not series["timestamps_valid"])
        or (series["has_explicit_window"] and not series["all_timestamps_tz_aware"])
        or series["intervals_out_of_window_count"] > 0
    )
    window_mismatch = (
        series["has_explicit_window"]
        and spec["has_explicit_window"]
        and series["window_valid"]
        and spec["window_valid"]
        and win_aligned is not True
    )

    if unit_mismatch:
        balance["status"] = "unassessable_unit_mismatch"
    elif missing_window:
        balance["status"] = "unassessable_missing_window"
    elif invalid_window:
        balance["status"] = "unassessable_invalid_window"
    elif window_mismatch:
        balance["status"] = "unassessable_window_mismatch"
    else:
        interval_neg = any(
            (row.get("main_kwh") is not None and float(row["main_kwh"]) < 0.0)
            or any(v is not None and float(v) < 0.0 for v in (row.get("submeters") or {}).values())
            for row in series.get("intervals") or ()
        )
        has_nonnull_neg = interval_neg or (main_kwh is not None and main_kwh < 0.0) or any(
            v is not None and v < 0.0 for v in subs.values()
        ) or (reported_loss is not None and reported_loss < -tolerance)

        if (not series["timestamps_monotonic"]) or series["duplicate_timestamps"] or has_nonnull_neg:
            balance["status"] = "conservation_anomaly"
        elif missing_expected_ch:
            balance["status"] = "unassessable_missing_expected_channel"
        elif series["incomplete_channel_coverage"]:
            balance["status"] = "unassessable_incomplete_channel_coverage"
        elif series["sensor_dropout"] or main_kwh is None or not subs or any(v is None for v in subs.values()):
            balance["status"] = "unassessable_sensor_dropout"
        else:
            main_val = float(main_kwh)
            sub_vals = {k: float(v) for k, v in subs.items() if v is not None}
            sub_total = round(sum(sub_vals.values()), 6)
            inferred_gap = round(main_val - sub_total, 6)
            sub_exceeds_main = round(sub_total - main_val, 6) > tolerance
            balance["submeter_total_kwh"] = sub_total
            balance["inferred_unaccounted_gap_kwh"] = inferred_gap
            if sub_exceeds_main:
                balance["conservation_residual_kwh"] = (
                    round((sub_total + reported_loss) - main_val, 6) if reported_loss is not None else None
                )
                balance["status"] = "conservation_anomaly"
            elif conflicting_losses is not None:
                balance["status"] = "unassessable_conflicting_loss_measurements"
            elif reported_loss is None:
                balance["status"] = "unassessable_missing_loss_measurement"
            else:
                residual = round((sub_total + reported_loss) - main_val, 6)
                balance["conservation_residual_kwh"] = residual
                within_tol = (reported_loss >= -tolerance) and (abs(residual) <= tolerance)
                balance["status"] = "conserved" if within_tol else "conservation_anomaly"

    (out_dir / "balance.json").write_text(
        json.dumps(balance, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
