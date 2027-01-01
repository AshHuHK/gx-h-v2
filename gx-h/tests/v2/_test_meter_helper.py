"""Test-only helper registering the real meter-telemetry-ingest@3 & meter-energy-balance@3 verifier pipeline."""
from __future__ import annotations

import hashlib
from pathlib import Path
import sys
from typing import Any

from gx_core.v3.catalog import MethodSpec, harness_root

_METER_DIR = harness_root() / "plugins" / "installed" / "org.gx.meter-energy-audit" / "1.2.1"


def register_meter_test_methods(catalog: Any) -> None:
    """Register real meter-telemetry-ingest@3 and meter-energy-balance@3 directly on a test catalog."""
    ing_p = (_METER_DIR / "scripts" / "ingest_telemetry.py").resolve()
    bal_p = (_METER_DIR / "scripts" / "evaluate_balance.py").resolve()
    ing_sha = hashlib.sha256(ing_p.read_bytes()).hexdigest()
    bal_sha = hashlib.sha256(bal_p.read_bytes()).hexdigest()
    catalog.register_method(MethodSpec(
        method_id="meter-telemetry-ingest@3",
        capability_version="meter-telemetry-ingest@3",
        description="Deterministic lossless meter telemetry normalization",
        argv_template=("{env.python}", "-I", "-B", "{entry_script}", "{in.raw_telemetry}", "{out.dir}"),
        entry_script=ing_p,
        env_python=sys.executable,
        input_roles=("raw_telemetry",),
        expected_outputs=("telemetry_series.json",),
        output_types={"telemetry_series.json": "meter.time_series/1"},
        resources={"cpu_threads": 1, "wall_seconds": 60, "memory_mib": 256},
        code_closure=ing_sha,
        source_mode="library",
        package_id="org.gx.meter-energy-audit",
        package_version="1.2.1",
        package_sha=ing_sha,
        reusable=True,
    ))
    catalog.register_method(MethodSpec(
        method_id="meter-energy-balance@3",
        capability_version="meter-energy-balance@3",
        description="Deterministic windowed feeder-to-submeter electrical energy conservation audit",
        argv_template=("{env.python}", "-I", "-B", "{entry_script}", "{in.telemetry_series}", "{in.meter_spec}", "{out.dir}"),
        entry_script=bal_p,
        env_python=sys.executable,
        input_roles=("telemetry_series", "meter_spec"),
        expected_outputs=("balance.json",),
        output_types={"balance.json": "meter.balance_report/1"},
        resources={"cpu_threads": 1, "wall_seconds": 60, "memory_mib": 256},
        code_closure=bal_sha,
        source_mode="library",
        package_id="org.gx.meter-energy-audit",
        package_version="1.2.1",
        package_sha=bal_sha,
        verifier={
            "id": "org.gx.meter_energy.conservation_verifier/2",
            "digest": "32e0d9a72fe76f2dc85fe53828f3f726cc64f11fffdbe6691c23c05170253b63",
        },
        reusable=True,
    ))
