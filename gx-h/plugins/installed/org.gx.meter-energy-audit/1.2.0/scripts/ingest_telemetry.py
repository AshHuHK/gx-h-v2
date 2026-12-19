"""Normalize raw electrical meter telemetry into a lossless canonical meter.time_series/1 JSON object."""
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
    raw_path = pathlib.Path(sys.argv[1])
    out_dir = pathlib.Path(sys.argv[2])
    out_dir.mkdir(parents=True, exist_ok=True)

    meter_object = _load_verified_reader()
    raw = json.loads(raw_path.read_text(encoding="utf-8"))
    series = meter_object.normalize_raw_telemetry(raw)
    (out_dir / "telemetry_series.json").write_text(
        json.dumps(series, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
