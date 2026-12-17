"""Compute electrical feeder energy balance and conservation residual from normalized meter telemetry."""
from __future__ import annotations

import json
import pathlib
import sys


def _explicit_site_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.lower() == "unknown_site":
        return None
    return cleaned


def main() -> None:
    series_path = pathlib.Path(sys.argv[1])
    spec_path = pathlib.Path(sys.argv[2])
    out_dir = pathlib.Path(sys.argv[3])
    out_dir.mkdir(parents=True, exist_ok=True)

    series = json.loads(series_path.read_text(encoding="utf-8"))
    spec = json.loads(spec_path.read_text(encoding="utf-8"))

    series_site = _explicit_site_id(series.get("site_id"))
    spec_site = _explicit_site_id(spec.get("site_id"))
    site_id = series_site or "unknown_site"
    tolerance = float(spec.get("tolerance_kwh", 0.05))
    main_kwh = series.get("main_meter_kwh")
    submeters = dict(series.get("submeter_kwh_by_id") or {})
    sensor_dropout = bool(series.get("sensor_dropout", False))
    monotonic = bool(series.get("timestamps_monotonic", True))

    # Strictly distinguish an independently supplied, site-attributed reported_loss_kwh
    # from an inferred gap. Tolerance may be shared across sites, but a meter_spec
    # reported_loss_kwh observation is ONLY attributable when both site_ids are explicit & equal.
    if series.get("reported_loss_kwh") is not None:
        reported_loss: float | None = float(series["reported_loss_kwh"])
        reported_loss_source: str | None = "telemetry_series"
    elif (
        spec.get("reported_loss_kwh") is not None
        and series_site
        and spec_site
        and spec_site == series_site
    ):
        reported_loss = float(spec["reported_loss_kwh"])
        reported_loss_source = "meter_spec"
    else:
        reported_loss = None
        reported_loss_source = None

    missing_channel = (
        sensor_dropout
        or main_kwh is None
        or not submeters
        or any(v is None for v in submeters.values())
    )
    if missing_channel:
        balance = {
            "schema": "gx.meter_energy_balance/1",
            "site_id": site_id,
            "tolerance_kwh": tolerance,
            "timestamps_monotonic": monotonic,
            "sensor_dropout": True,
            "main_meter_kwh": round(float(main_kwh), 6) if main_kwh is not None else None,
            "submeter_kwh_by_id": {
                str(k): (round(float(v), 6) if v is not None else None) for k, v in sorted(submeters.items())
            },
            "submeter_total_kwh": None,
            "reported_loss_kwh": round(reported_loss, 6) if reported_loss is not None else None,
            "reported_loss_source": reported_loss_source,
            "inferred_unaccounted_gap_kwh": None,
            "conservation_residual_kwh": None,
            "status": "unassessable_sensor_dropout",
        }
    else:
        main_val = float(main_kwh)
        sub_vals = {str(k): round(float(v), 6) for k, v in sorted(submeters.items())}
        sub_total = round(sum(sub_vals.values()), 6)
        inferred_gap = round(main_val - sub_total, 6)
        has_negative = main_val < 0.0 or any(v < 0.0 for v in sub_vals.values())
        sub_exceeds_main = round(sub_total - main_val, 6) > tolerance

        if (not monotonic) or has_negative or sub_exceeds_main:
            residual = round((sub_total + reported_loss) - main_val, 6) if reported_loss is not None else None
            status = "conservation_anomaly"
        elif reported_loss is None:
            residual = None
            status = "unassessable_missing_loss_measurement"
        else:
            residual = round((sub_total + reported_loss) - main_val, 6)
            within_tol = (reported_loss >= -tolerance) and (abs(residual) <= tolerance)
            status = "conserved" if within_tol else "conservation_anomaly"

        balance = {
            "schema": "gx.meter_energy_balance/1",
            "site_id": site_id,
            "tolerance_kwh": tolerance,
            "timestamps_monotonic": monotonic,
            "sensor_dropout": False,
            "main_meter_kwh": round(main_val, 6),
            "submeter_kwh_by_id": sub_vals,
            "submeter_total_kwh": round(sub_total, 6),
            "reported_loss_kwh": round(reported_loss, 6) if reported_loss is not None else None,
            "reported_loss_source": reported_loss_source,
            "inferred_unaccounted_gap_kwh": inferred_gap,
            "conservation_residual_kwh": residual,
            "status": status,
        }

    (out_dir / "balance.json").write_text(
        json.dumps(balance, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
