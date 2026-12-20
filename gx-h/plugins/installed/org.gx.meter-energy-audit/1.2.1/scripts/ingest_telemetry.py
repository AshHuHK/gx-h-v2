"""Normalize raw electrical meter telemetry into a lossless canonical meter.time_series/1 JSON object."""
from __future__ import annotations

import json
import pathlib
import runpy
import sys


def main() -> None:
    raw_path = pathlib.Path(sys.argv[1])
    out_dir = pathlib.Path(sys.argv[2])
    out_dir.mkdir(parents=True, exist_ok=True)

    loader = runpy.run_path(str(pathlib.Path(__file__).resolve().parent / "reader_loader.py"))
    meter_object = loader["load_verified_reader"]()
    raw = json.loads(raw_path.read_text(encoding="utf-8"))
    series = meter_object.normalize_raw_telemetry(raw)
    (out_dir / "telemetry_series.json").write_text(
        json.dumps(series, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
