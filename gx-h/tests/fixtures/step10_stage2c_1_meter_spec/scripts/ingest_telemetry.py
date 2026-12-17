"""Normalize raw electrical meter time-series readings into a structured series summary."""
from __future__ import annotations

import json
import pathlib
import sys


def main() -> None:
    raw_path = pathlib.Path(sys.argv[1])
    out_dir = pathlib.Path(sys.argv[2])
    out_dir.mkdir(parents=True, exist_ok=True)

    raw = json.loads(raw_path.read_text(encoding="utf-8"))
    raw_site = raw.get("site_id")
    site_id = raw_site.strip() if isinstance(raw_site, str) and raw_site.strip() else None
    intervals = list(raw.get("intervals") or ())

    timestamps = [str(row.get("ts") or "") for row in intervals]
    monotonic = all(timestamps[i] <= timestamps[i + 1] for i in range(len(timestamps) - 1))

    main_total: float | None = 0.0
    sub_totals: dict[str, float | None] = {}
    dropout = bool(raw.get("sensor_dropout", False))
    for row in intervals:
        m = row.get("main_kwh")
        if m is None:
            main_total = None
            dropout = True
        elif main_total is not None:
            main_total += float(m)
        for sub_id, val in (row.get("submeters") or {}).items():
            sid = str(sub_id)
            if val is None:
                sub_totals[sid] = None
                dropout = True
            elif sub_totals.get(sid, 0.0) is not None:
                sub_totals[sid] = float(sub_totals.get(sid, 0.0)) + float(val)

    summary = {
        "schema": "gx.meter_telemetry_series/1",
        "site_id": site_id,
        "interval_count": len(intervals),
        "timestamps_monotonic": monotonic,
        "sensor_dropout": dropout,
        "main_meter_kwh": round(main_total, 6) if main_total is not None else None,
        "submeter_kwh_by_id": {
            k: (round(v, 6) if v is not None else None) for k, v in sorted(sub_totals.items())
        },
        "reported_loss_kwh": raw.get("reported_loss_kwh"),
    }
    (out_dir / "telemetry_series.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
