"""Canonical pure-stdlib electrical meter domain object reader and normalizer.

Design boundary (strict):
- Handles ONLY schema/object-type constants, strict timestamp/window parsing,
  lossless interval representation, explicit 3-way channel coverage
  (missing key vs explicit null vs true zero), expected-channel metadata,
  and unit/operating-condition preservation.
- Contains ZERO conservation residual math, loss attribution, or
  VERIFIED / CONTRADICTED / ELIGIBLE verdict logic (those live exclusively
  in the method executable and the independent OutputVerifier).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
from typing import Any, Mapping

RAW_TELEMETRY_OBJECT_TYPE = "meter.raw_telemetry/1"
TIME_SERIES_OBJECT_TYPE = "meter.time_series/1"
SPEC_OBJECT_TYPE = "meter.spec/1"
BALANCE_REPORT_OBJECT_TYPE = "meter.balance_report/1"

SERIES_SCHEMA_V2 = "gx.meter_telemetry_series/2"
BALANCE_SCHEMA_V2 = "gx.meter_energy_balance/2"


def explicit_site_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.lower() == "unknown_site":
        return None
    return cleaned


def normalize_unit(value: Any) -> tuple[str | None, bool]:
    """Return `(unit_str, explicit_flag)`. Preserves non-kWh units verbatim; never coerces."""
    if value is None:
        return None, False
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"unit must be a non-empty string when provided, got {value!r}")
    return value.strip(), True


def _resolve_explicit_flag(doc: Mapping[str, Any], *, flag_key: str) -> bool | None:
    """Validate optional boolean explicitness flag strictly (rejects non-bool such as 'false' or 1)."""
    if flag_key not in doc or doc[flag_key] is None:
        return None
    raw_flag = doc[flag_key]
    if not isinstance(raw_flag, bool):
        raise ValueError(f"{flag_key} must be a boolean when provided, got {raw_flag!r}")
    return raw_flag


def _resolve_unit(doc: Mapping[str, Any]) -> tuple[str, bool]:
    """Idempotent unit resolution: explicitness requires a real valid unit and preserves explicit False."""
    flag = _resolve_explicit_flag(doc, flag_key="unit_explicit")
    unit_val, has_valid_unit = normalize_unit(doc.get("unit"))
    if flag is False:
        return (unit_val if has_valid_unit else "kWh"), False
    if not has_valid_unit:
        return "kWh", False
    return unit_val, True


def _resolve_tolerance(doc: Mapping[str, Any]) -> tuple[float, bool]:
    """Idempotent tolerance resolution: explicitness requires a real non-negative value and preserves explicit False."""
    flag = _resolve_explicit_flag(doc, flag_key="tolerance_explicit")
    raw_tol = doc.get("tolerance_kwh")
    if raw_tol is None:
        return 0.05, False
    tolerance = _finite_number(raw_tol, field="tolerance_kwh")
    if tolerance < 0.0:
        raise ValueError("tolerance_kwh must be non-negative")
    if flag is False:
        return round(tolerance, 6), False
    return round(tolerance, 6), True


def _finite_number(value: Any, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number, got {value!r}")
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"{field} must be finite, got {value!r}")
    return val


def parse_iso_timestamp(value: Any) -> tuple[datetime, bool]:
    """Parse an ISO-8601 timestamp string and report whether it carries an explicit timezone offset."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"timestamp must be a non-empty ISO-8601 string, got {value!r}")
    raw = value.strip()
    iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    dt = datetime.fromisoformat(iso)
    tz_aware = dt.tzinfo is not None and dt.utcoffset() is not None
    return dt, tz_aware


def normalize_window(raw_window: Any) -> dict[str, Any] | None:
    """Parse an optional time window `{start, end, timezone?}` without fabricating missing windows."""
    if raw_window is None:
        return None
    if not isinstance(raw_window, Mapping):
        return {"valid": False, "error": "window_not_object"}
    start_raw = raw_window.get("start")
    end_raw = raw_window.get("end")
    if not isinstance(start_raw, str) or not isinstance(end_raw, str):
        return {"valid": False, "error": "window_missing_start_or_end"}
    try:
        dt_start, start_tz = parse_iso_timestamp(start_raw)
        dt_end, end_tz = parse_iso_timestamp(end_raw)
    except ValueError:
        return {"valid": False, "error": "window_invalid_timestamp", "start": start_raw, "end": end_raw}
    if not (start_tz and end_tz):
        return {"valid": False, "error": "window_naive_timestamp", "start": start_raw, "end": end_raw}
    start_utc = dt_start.astimezone(timezone.utc)
    end_utc = dt_end.astimezone(timezone.utc)
    if end_utc <= start_utc:
        return {"valid": False, "error": "window_non_positive_duration", "start": start_raw, "end": end_raw}
    tz_label = raw_window.get("timezone")
    if not isinstance(tz_label, str) or not tz_label.strip():
        tz_label = str(dt_start.tzinfo)
    return {
        "valid": True,
        "start": start_raw.strip(),
        "end": end_raw.strip(),
        "start_utc": start_utc.isoformat().replace("+00:00", "Z"),
        "end_utc": end_utc.isoformat().replace("+00:00", "Z"),
        "duration_seconds": round((end_utc - start_utc).total_seconds(), 6),
        "timezone": tz_label.strip(),
    }


def _normalize_expected_channels(raw_channels: Any) -> list[str] | None:
    if raw_channels is None:
        return None
    if not isinstance(raw_channels, list) or not all(isinstance(c, str) and c.strip() for c in raw_channels):
        raise ValueError("expected_channels must be a list of non-empty channel id strings")
    return sorted({c.strip() for c in raw_channels})


def _normalize_conditions(raw_conditions: Any) -> dict[str, Any]:
    if raw_conditions is None:
        return {}
    if not isinstance(raw_conditions, Mapping):
        raise ValueError("conditions must be an object when provided")
    return {str(k): v for k, v in sorted(raw_conditions.items())}


def normalize_raw_telemetry(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Build a lossless canonical `gx.meter_telemetry_series/2` object from raw telemetry."""
    if not isinstance(raw, Mapping):
        raise ValueError("raw telemetry must be a JSON object")
    site_id = explicit_site_id(raw.get("site_id"))
    unit, unit_explicit = _resolve_unit(raw)
    conditions = _normalize_conditions(raw.get("conditions"))
    window = normalize_window(raw.get("window"))
    expected_channels = _normalize_expected_channels(raw.get("expected_channels"))

    raw_intervals = raw.get("intervals")
    if not isinstance(raw_intervals, list):
        raise ValueError("raw telemetry 'intervals' must be a list")

    # Collect full channel universe across expected_channels and observed submeter keys.
    observed_channels: set[str] = set()
    for idx, row in enumerate(raw_intervals):
        if not isinstance(row, Mapping):
            raise ValueError(f"intervals[{idx}] must be an object")
        subs = row.get("submeters")
        if subs is not None:
            if not isinstance(subs, Mapping):
                raise ValueError(f"intervals[{idx}].submeters must be an object")
            for k in subs.keys():
                observed_channels.add(str(k))
    channel_universe = sorted(observed_channels | set(expected_channels or ()))

    win_start_utc = None
    win_end_utc = None
    if window is not None and window.get("valid") is True:
        win_start_utc = datetime.fromisoformat(window["start_utc"].replace("Z", "+00:00"))
        win_end_utc = datetime.fromisoformat(window["end_utc"].replace("Z", "+00:00"))

    norm_intervals: list[dict[str, Any]] = []
    parsed_dts: list[tuple[bool, datetime | None, str]] = []
    observed_in_win_utc: set[str] = set()
    all_tz_aware = bool(raw_intervals)
    all_ts_valid = True
    out_of_window = 0

    main_cov = {"present_nonzero_count": 0, "present_zero_count": 0, "null_count": 0, "missing_key_count": 0}
    main_sum = 0.0
    sub_cov: dict[str, dict[str, int]] = {
        ch: {"present_nonzero_count": 0, "present_zero_count": 0, "null_count": 0, "missing_key_count": 0}
        for ch in channel_universe
    }
    sub_sums: dict[str, float] = {ch: 0.0 for ch in channel_universe}
    dropout_flag = bool(raw.get("sensor_dropout", False))

    for idx, row in enumerate(raw_intervals):
        ts_raw = row.get("ts")
        ts_str = ts_raw.strip() if isinstance(ts_raw, str) else ""
        dt_obj: datetime | None = None
        tz_ok = False
        ts_ok = False
        in_win: bool | None = None
        if ts_str:
            try:
                dt_obj, tz_ok = parse_iso_timestamp(ts_str)
                ts_ok = True
            except ValueError:
                ts_ok = False
        if not ts_ok:
            all_ts_valid = False
            all_tz_aware = False
        elif not tz_ok:
            all_tz_aware = False
        if win_start_utc is not None and win_end_utc is not None:
            if ts_ok and tz_ok and dt_obj is not None:
                dt_u = dt_obj.astimezone(timezone.utc)
                in_win = (win_start_utc <= dt_u < win_end_utc)
                if in_win:
                    observed_in_win_utc.add(dt_u.isoformat().replace("+00:00", "Z"))
            else:
                in_win = False
            if not in_win:
                out_of_window += 1
        parsed_dts.append((tz_ok, dt_obj.astimezone(timezone.utc) if (ts_ok and tz_ok and dt_obj) else dt_obj, ts_str))

        # Main reading: 3-way distinction (missing key vs explicit null vs numeric including true 0.0)
        main_present = "main_kwh" in row
        main_raw = row.get("main_kwh")
        main_clean: float | None
        if not main_present:
            main_cov["missing_key_count"] += 1
            main_clean = None
        elif main_raw is None:
            main_cov["null_count"] += 1
            main_clean = None
        else:
            val = _finite_number(main_raw, field=f"intervals[{idx}].main_kwh")
            main_clean = round(val, 6)
            if val == 0.0:
                main_cov["present_zero_count"] += 1
            else:
                main_cov["present_nonzero_count"] += 1
            main_sum += val

        # Submeter readings: 3-way distinction per channel (missing key vs explicit null vs true 0.0)
        subs_raw = row.get("submeters") if isinstance(row.get("submeters"), Mapping) else {}
        subs_clean: dict[str, float | None] = {}
        for ch in channel_universe:
            if ch not in subs_raw:
                sub_cov[ch]["missing_key_count"] += 1
            else:
                sv = subs_raw[ch]
                if sv is None:
                    sub_cov[ch]["null_count"] += 1
                    subs_clean[ch] = None
                else:
                    sval = _finite_number(sv, field=f"intervals[{idx}].submeters.{ch}")
                    subs_clean[ch] = round(sval, 6)
                    if sval == 0.0:
                        sub_cov[ch]["present_zero_count"] += 1
                    else:
                        sub_cov[ch]["present_nonzero_count"] += 1
                    sub_sums[ch] += sval

        norm_intervals.append({
            "ts": ts_str,
            "tz_aware": tz_ok,
            **({"in_window": in_win} if in_win is not None else {}),
            **({"main_kwh": main_clean} if main_present else {}),
            "submeters": subs_clean,
        })

    # Monotonicity and duplicate-timestamp detection
    monotonic = True
    duplicate_ts = False
    for i in range(len(parsed_dts) - 1):
        tz_a, dt_a, s_a = parsed_dts[i]
        tz_b, dt_b, s_b = parsed_dts[i + 1]
        if dt_a is not None and dt_b is not None and tz_a == tz_b:
            if dt_a > dt_b:
                monotonic = False
            elif dt_a == dt_b:
                duplicate_ts = True
        else:
            if s_a > s_b:
                monotonic = False
            elif s_a == s_b:
                duplicate_ts = True

    n_int = len(norm_intervals)
    main_complete = (n_int > 0 and main_cov["null_count"] == 0 and main_cov["missing_key_count"] == 0)
    main_total = round(main_sum, 6) if main_complete else None

    channel_coverage: dict[str, dict[str, Any]] = {}
    sub_totals: dict[str, float | None] = {}
    any_null = main_cov["null_count"] > 0
    any_missing_key = main_cov["missing_key_count"] > 0

    for ch in channel_universe:
        c = sub_cov[ch]
        has_null = c["null_count"] > 0
        has_missing = c["missing_key_count"] > 0
        any_null = any_null or has_null
        any_missing_key = any_missing_key or has_missing
        if n_int == 0:
            st = "empty"
        elif has_null and has_missing:
            st = "null_and_missing_key"
        elif has_null:
            st = "has_null"
        elif has_missing:
            st = "missing_key"
        else:
            st = "complete"
        channel_coverage[ch] = {**c, "status": st}
        sub_totals[ch] = round(sub_sums[ch], 6) if st == "complete" else None

    main_status = (
        "empty" if n_int == 0
        else "null_and_missing_key" if (main_cov["null_count"] > 0 and main_cov["missing_key_count"] > 0)
        else "has_null" if main_cov["null_count"] > 0
        else "missing_key" if main_cov["missing_key_count"] > 0
        else "complete"
    )

    rep_loss_raw = raw.get("reported_loss_kwh")
    rep_loss = round(_finite_number(rep_loss_raw, field="reported_loss_kwh"), 6) if rep_loss_raw is not None else None

    # Optional declared sampling cadence -> objective expected vs actual UTC timestamp grid coverage.
    # Irregular series without cadence_minutes never fabricate a schedule.
    cadence_minutes: int | float | None = None
    cadence_valid = True
    expected_interval_count: int | None = None
    missing_interval_timestamps: list[str] = []
    unexpected_interval_timestamps: list[str] = []
    incomplete_interval_coverage = False
    if "cadence_minutes" in conditions and conditions["cadence_minutes"] is not None:
        raw_cad = conditions["cadence_minutes"]
        if isinstance(raw_cad, bool) or not isinstance(raw_cad, (int, float)) or not math.isfinite(float(raw_cad)) or float(raw_cad) <= 0.0:
            cadence_valid = False
            incomplete_interval_coverage = True
        else:
            cad_f = float(raw_cad)
            cadence_minutes = int(cad_f) if cad_f.is_integer() else round(cad_f, 6)
            if win_start_utc is not None and win_end_utc is not None:
                step_sec = cad_f * 60.0
                span_sec = (win_end_utc - win_start_utc).total_seconds()
                if step_sec < 1.0 or (span_sec / step_sec) > 100_000:
                    cadence_valid = False
                    incomplete_interval_coverage = True
                else:
                    n_steps = round(span_sec / step_sec)
                    if n_steps < 1 or abs(n_steps * step_sec - span_sec) > 1e-3:
                        cadence_valid = False
                        incomplete_interval_coverage = True
                    else:
                        expected_ts = {
                            (win_start_utc + timedelta(seconds=i * step_sec)).isoformat().replace("+00:00", "Z")
                            for i in range(n_steps)
                        }
                        expected_interval_count = n_steps
                        missing_interval_timestamps = sorted(expected_ts - observed_in_win_utc)
                        unexpected_interval_timestamps = sorted(observed_in_win_utc - expected_ts)
                        incomplete_interval_coverage = bool(missing_interval_timestamps or unexpected_interval_timestamps)

    return {
        "schema": SERIES_SCHEMA_V2,
        "object_type": TIME_SERIES_OBJECT_TYPE,
        "site_id": site_id,
        "unit": unit,
        "unit_explicit": unit_explicit,
        "conditions": conditions,
        "window": window,
        "has_explicit_window": window is not None,
        "window_valid": bool(window is not None and window.get("valid") is True),
        "cadence_minutes": cadence_minutes,
        "cadence_valid": cadence_valid,
        "expected_interval_count": expected_interval_count,
        "missing_interval_timestamps": missing_interval_timestamps,
        "unexpected_interval_timestamps": unexpected_interval_timestamps,
        "incomplete_interval_coverage": incomplete_interval_coverage,
        "expected_channels": expected_channels,
        "interval_count": n_int,
        "timestamps_valid": all_ts_valid,
        "timestamps_monotonic": monotonic,
        "duplicate_timestamps": duplicate_ts,
        "all_timestamps_tz_aware": all_tz_aware,
        "intervals_out_of_window_count": out_of_window,
        "sensor_dropout": bool(dropout_flag or any_null),
        "incomplete_channel_coverage": bool(any_missing_key),
        "main_channel_coverage": {**main_cov, "status": main_status},
        "channel_coverage": channel_coverage,
        "main_meter_kwh": main_total,
        "submeter_kwh_by_id": sub_totals,
        "reported_loss_kwh": rep_loss,
        "intervals": norm_intervals,
    }


def parse_telemetry_series(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Strictly parse a canonical `gx.meter_telemetry_series/2` (or raw-like) document for downstream readers.

    Re-derives coverage and totals directly from lossless `intervals` when present so callers never
    trust stale summary totals over raw interval rows. Contains ZERO conservation or verdict logic.
    """
    if not isinstance(doc, Mapping):
        raise ValueError("telemetry_series must be a JSON object")
    schema_val = doc.get("schema")
    if schema_val == SERIES_SCHEMA_V2 and isinstance(doc.get("intervals"), list):
        return normalize_raw_telemetry({
            "site_id": doc.get("site_id"),
            "unit": doc.get("unit"),
            "unit_explicit": doc.get("unit_explicit"),
            "conditions": doc.get("conditions"),
            "window": doc.get("window"),
            "expected_channels": doc.get("expected_channels"),
            "sensor_dropout": bool(doc.get("sensor_dropout", False)),
            "reported_loss_kwh": doc.get("reported_loss_kwh"),
            "intervals": doc.get("intervals"),
        })
    if schema_val == "gx.meter_telemetry_series/1":
        # Legacy v1 summary without intervals/window: parse strictly without fabricating window or coverage.
        subs_in = doc.get("submeter_kwh_by_id")
        if subs_in is not None and not isinstance(subs_in, Mapping):
            raise ValueError("submeter_kwh_by_id must be an object")
        norm_subs: dict[str, float | None] = {}
        for k, v in sorted((subs_in or {}).items()):
            norm_subs[str(k)] = None if v is None else round(_finite_number(v, field=f"submeter_kwh_by_id.{k}"), 6)
        main_v = doc.get("main_meter_kwh")
        main_clean = None if main_v is None else round(_finite_number(main_v, field="main_meter_kwh"), 6)
        rep_v = doc.get("reported_loss_kwh")
        rep_clean = None if rep_v is None else round(_finite_number(rep_v, field="reported_loss_kwh"), 6)
        return {
            "schema": "gx.meter_telemetry_series/1",
            "object_type": TIME_SERIES_OBJECT_TYPE,
            "site_id": explicit_site_id(doc.get("site_id")),
            "unit": "kWh",
            "unit_explicit": False,
            "conditions": {},
            "window": None,
            "has_explicit_window": False,
            "window_valid": False,
            "cadence_minutes": None,
            "cadence_valid": True,
            "expected_interval_count": None,
            "missing_interval_timestamps": [],
            "unexpected_interval_timestamps": [],
            "incomplete_interval_coverage": False,
            "expected_channels": None,
            "interval_count": int(doc.get("interval_count") or 0),
            "timestamps_valid": True,
            "timestamps_monotonic": bool(doc.get("timestamps_monotonic", True)),
            "duplicate_timestamps": False,
            "all_timestamps_tz_aware": False,
            "intervals_out_of_window_count": 0,
            "sensor_dropout": bool(doc.get("sensor_dropout", False)),
            "incomplete_channel_coverage": False,
            "main_channel_coverage": {"status": "unknown_legacy_v1"},
            "channel_coverage": {},
            "main_meter_kwh": main_clean,
            "submeter_kwh_by_id": norm_subs,
            "reported_loss_kwh": rep_clean,
            "intervals": [],
        }
    raise ValueError(f"Unsupported telemetry_series schema: {schema_val!r}")


def parse_meter_spec(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Strictly parse a `meter.spec/1` document without attribution or verdict logic."""
    if not isinstance(doc, Mapping):
        raise ValueError("meter_spec must be a JSON object")
    site_id = explicit_site_id(doc.get("site_id"))
    tolerance, tol_explicit = _resolve_tolerance(doc)
    unit, unit_explicit = _resolve_unit(doc)
    window = normalize_window(doc.get("window"))
    expected_channels = _normalize_expected_channels(doc.get("expected_channels"))
    conditions = _normalize_conditions(doc.get("conditions"))
    rep_raw = doc.get("reported_loss_kwh")
    rep_loss = round(_finite_number(rep_raw, field="reported_loss_kwh"), 6) if rep_raw is not None else None
    return {
        "site_id": site_id,
        "tolerance_kwh": tolerance,
        "tolerance_explicit": tol_explicit,
        "unit": unit,
        "unit_explicit": unit_explicit,
        "window": window,
        "has_explicit_window": window is not None,
        "window_valid": bool(window is not None and window.get("valid") is True),
        "expected_channels": expected_channels,
        "conditions": conditions,
        "reported_loss_kwh": rep_loss,
    }


def windows_aligned(win_a: Mapping[str, Any] | None, win_b: Mapping[str, Any] | None) -> bool | None:
    """Three-state UTC window comparison: True if both valid & identical UTC span, False if invalid/mismatched, None if both absent."""
    if win_a is None and win_b is None:
        return None
    if win_a is None or win_b is None:
        return False
    if win_a.get("valid") is not True or win_b.get("valid") is not True:
        return False
    return (
        win_a.get("start_utc") == win_b.get("start_utc")
        and win_a.get("end_utc") == win_b.get("end_utc")
    )


def spec_applicability(series: Mapping[str, Any], spec: Mapping[str, Any]) -> dict[str, Any]:
    """Extract pure scope/applicability facts binding a meter_spec to a telemetry_series.

    Contains ZERO conservation residual or verdict logic; both calculation and independent
    verification consume these identical objective scope facts before judging conservation.
    """
    series_site = explicit_site_id(series.get("site_id"))
    spec_site = explicit_site_id(spec.get("site_id"))
    site_matched = bool(series_site and spec_site and spec_site == series_site)
    site_mismatch = bool(series_site and spec_site and spec_site != series_site)
    win_aligned = windows_aligned(series.get("window"), spec.get("window"))
    spec_applicable = bool(site_matched and win_aligned is True)
    tol_explicit = bool(spec.get("tolerance_explicit", False))
    tol_applicable = bool(spec_applicable and tol_explicit)
    return {
        "series_site_id": series_site,
        "spec_site_id": spec_site,
        "site_matched": site_matched,
        "site_mismatch": site_mismatch,
        "window_aligned": win_aligned,
        "spec_applicable": spec_applicable,
        "tolerance_explicit": tol_explicit,
        "applicable_tolerance_kwh": spec.get("tolerance_kwh") if tol_applicable else None,
        "tolerance_source": "meter_spec" if tol_applicable else None,
        "applicable_spec_expected_channels": (
            list(spec["expected_channels"])
            if (spec_applicable and spec.get("expected_channels") is not None)
            else None
        ),
        "applicable_spec_reported_loss_kwh": spec.get("reported_loss_kwh") if spec_applicable else None,
        "unattributed_spec_loss": bool(spec.get("reported_loss_kwh") is not None and not spec_applicable),
    }
