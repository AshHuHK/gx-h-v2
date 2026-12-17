"""Independent 2nd-author single-file 1A plugin: sensor drift calibration (Benchmark 1b).

Co-locates pure-literal `GX_METHOD_SPEC` and deterministic CLI algorithm in one script.
Optional `calibration_table` precedes required `raw_readings`; small `drift-diagnostics.json`
is declared FIRST so `result_ref` exercises declarative `summary_projection`, while
`calibrated-readings.json` co-exists as a second verified output in the same Job.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

# Top-level side-effect sentinel (Claude R02 §7 Trap 2): MUST NOT fire during compile,
# indexing, cold catalog query, plugin digest, plugin verify, or verify-catalog.
if os.environ.get("GX_2C1_SENTINEL_FILE"):
    Path(os.environ["GX_2C1_SENTINEL_FILE"]).write_text("EXECUTED_TOP_LEVEL\n", encoding="utf-8")

GX_METHOD_SPEC = {
    "id": "org.gx.sensor-drift-calibration",
    "version": "1.0.0",
    "description": "Independent non-biology dual-output sensor drift diagnostics and baseline calibration.",
    "labels": {
        "gx_capability_collections": "sensor_calibration",
    },
    "capability_id": "sensor-drift-calibration",
    "capability_version": "1",
    "args": [
        "--calibration-table={in.calibration_table?}",
        "--raw-readings",
        "{in.raw_readings}",
        "--baseline-offset={param.baseline_offset}",
        "--window-size",
        "{param.window_size}",
        "--mode",
        "{param.mode}",
        "--out",
        "{out.dir}",
    ],
    "parameter_defaults": {
        "window_size": 3,
        "mode": "linear",
    },
    "outputs": [
        {
            "name": "drift-diagnostics.json",
            "kind": "file:json_report",
            "media_type": "application/json",
            "required": True,
            "nature": "analysis",
            "source_roles": ["raw_readings"],
        },
        {
            "name": "calibrated-readings.json",
            "kind": "file:json_report",
            "media_type": "application/json",
            "required": True,
            "nature": "analysis",
            "source_roles": ["raw_readings"],
        },
    ],
    "method_card": {
        "family": "sensor_drift_calibration",
        "mechanism": "deterministic baseline offset and optional slope-table drift compensation",
        "objective": "quantify sensor baseline drift diagnostics and produce calibrated reading series",
        "estimator": "deterministic_linear_calibration",
        "training_data_lineage": "none (deterministic analytical calibration)",
    },
    "contract": {
        "input_slots": {
            "calibration_table": {"object_type": "sensor.calibration_table/1"},
            "raw_readings": {"object_type": "sensor.raw_readings/1"},
        },
        "output_slots": {
            "drift-diagnostics.json": {"object_type": "sensor.drift_diagnostics/1"},
            "calibrated-readings.json": {"object_type": "sensor.calibrated_series/1"},
        },
        "parameter_specs": {
            "baseline_offset": {
                "type": "float",
                "min": -50.0,
                "max": 50.0,
                "description": "Required additive baseline offset (supports negative values, no default).",
            },
            "window_size": {
                "type": "int",
                "min": 1,
                "max": 32,
                "description": "Rolling window size for drift smoothing.",
            },
            "mode": {
                "type": "str",
                "choices": ["linear", "offset_only"],
                "description": "Apply slope+offset (linear) or offset only.",
            },
        },
        "summary_projection": {
            "match_schema_prefix": "gx.sensor_drift_diagnostics/",
            "copy_keys": [
                "schema",
                "sensor_id",
                "mode",
                "baseline_offset",
                "sample_count",
                "mean_drift",
                "max_abs_drift",
                "calibration_applied",
            ],
            "pluck_lists": {
                "channel_ids": {"source": "channels", "field": "channel_id"},
            },
            "first_item_fields": {
                "primary_channel": {"source": "channels", "field": "channel_id"},
            },
            "static_fields": {
                "read_full_diagnostics_with": "gx_read_artifact",
            },
        },
    },
    "limitations": "Deterministic linear/offset calibration only; nonlinear sensor saturation is not modeled.",
    "taxonomy": {
        "plugin_category": "small_module",
        "views": ["data_processing", "evaluation"],
        "resource_form": "data_processing",
        "implementation_mode": "deterministic_calibration",
        "taxonomy_paths": [
            {
                "domain": "instrumentation",
                "domain_zh": "仪器校准",
                "activity": "drift_calibration",
                "activity_zh": "传感器漂移校准",
                "task": "sensor_drift_compensation",
                "task_zh": "传感器基线漂移诊断与校准",
            },
        ],
        "object_tags": ["sensor_drift", "calibration", "漂移校准"],
    },
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sensor drift diagnostics & calibration")
    parser.add_argument("--calibration-table", default="")
    parser.add_argument("--raw-readings", required=True)
    parser.add_argument("--baseline-offset", type=float, required=True)
    parser.add_argument("--window-size", type=int, required=True)
    parser.add_argument("--mode", required=True, choices=["linear", "offset_only"])
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)

    try:
        raw_doc = json.loads(Path(args.raw_readings).read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"MALFORMED_SENSOR_READINGS: unreadable JSON ({exc})", file=sys.stderr)
        return 2
    if not isinstance(raw_doc, dict) or not isinstance(raw_doc.get("readings"), list) or not raw_doc["readings"]:
        print("MALFORMED_SENSOR_READINGS: expected object with non-empty 'readings' list", file=sys.stderr)
        return 2

    gain = 1.0
    table_offset = 0.0
    cal_applied = False
    if args.calibration_table:
        cal_path = Path(args.calibration_table)
        if not cal_path.is_file():
            print(f"MALFORMED_CALIBRATION_TABLE: missing {cal_path}", file=sys.stderr)
            return 2
        cal_doc = json.loads(cal_path.read_text(encoding="utf-8"))
        if not isinstance(cal_doc, dict) or "gain" not in cal_doc or "table_offset" not in cal_doc:
            print("MALFORMED_CALIBRATION_TABLE: requires numeric gain and table_offset", file=sys.stderr)
            return 2
        gain = float(cal_doc["gain"])
        table_offset = float(cal_doc["table_offset"])
        cal_applied = True

    calibrated = []
    drifts = []
    channels_seen: list[str] = []
    for idx, row in enumerate(raw_doc["readings"]):
        if not isinstance(row, dict) or not isinstance(row.get("raw_value"), (int, float)) or isinstance(row.get("raw_value"), bool):
            print(f"MALFORMED_SENSOR_READINGS: readings[{idx}].raw_value must be numeric", file=sys.stderr)
            return 2
        ch = str(row.get("channel_id") or "ch0")
        if ch not in channels_seen:
            channels_seen.append(ch)
        raw_v = float(row["raw_value"])
        if args.mode == "linear":
            cal_v = round(raw_v * gain + table_offset + args.baseline_offset, 6)
        else:
            cal_v = round(raw_v + args.baseline_offset, 6)
        drift = round(cal_v - raw_v, 6)
        drifts.append(drift)
        calibrated.append({
            "index": idx,
            "channel_id": ch,
            "raw_value": raw_v,
            "value": cal_v,
            "drift": drift,
        })

    mean_drift = round(sum(drifts) / len(drifts), 6)
    max_abs_drift = round(max(abs(d) for d in drifts), 6)
    mean_cal = round(sum(c["value"] for c in calibrated) / len(calibrated), 6)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    diagnostics_doc = {
        "schema": "gx.sensor_drift_diagnostics/1",
        "sensor_id": str(raw_doc.get("sensor_id") or "S-UNKNOWN"),
        "mode": args.mode,
        "baseline_offset": args.baseline_offset,
        "window_size": args.window_size,
        "sample_count": len(calibrated),
        "mean_drift": mean_drift,
        "max_abs_drift": max_abs_drift,
        "calibration_applied": cal_applied,
        "calibration_applied_flag": 1 if cal_applied else 0,
        "channels": [{"channel_id": ch, "count": sum(1 for c in calibrated if c["channel_id"] == ch)} for ch in channels_seen],
        "verbose_audit_trace": [{"step": i, "delta": d} for i, d in enumerate(drifts)],
    }
    calibrated_doc = {
        "schema": "gx.sensor_calibrated_series/1",
        "sensor_id": str(raw_doc.get("sensor_id") or "S-UNKNOWN"),
        "mode": args.mode,
        "mean_calibrated": mean_cal,
        "calibrated_values": calibrated,
    }
    (out_dir / "drift-diagnostics.json").write_text(
        json.dumps(diagnostics_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )
    (out_dir / "calibrated-readings.json").write_text(
        json.dumps(calibrated_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
