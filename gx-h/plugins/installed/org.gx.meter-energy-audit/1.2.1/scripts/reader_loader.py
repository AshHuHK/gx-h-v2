"""Single verified reader loader shared by ingest_telemetry.py and evaluate_balance.py."""
from __future__ import annotations

import hashlib
import importlib.util
import pathlib
from typing import Any

EXPECTED_READER_SHA256 = "30cdcff0724dae8eee922ca8933a5ed1b028fc06c59107b392d64199c064cd49"


def load_verified_reader() -> Any:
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
