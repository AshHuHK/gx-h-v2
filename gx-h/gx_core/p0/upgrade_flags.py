"""Three independent Wave 3 release switches (formal version routing, evidence table + async audit, cross-run RSI).

All three flags are independently controllable via:
1. Run-level inputs (`inputs.feature_flags` or `inputs.p0_spec.feature_flags`),
2. Environment variables (`GX_ENABLE_FORMAL_VERSION_ROUTING`, `GX_ENABLE_EVIDENCE_TABLE_AND_ASYNC_AUDIT`,
   `GX_ENABLE_CROSS_RUN_RSI`, `GX_RSI_MODE`, `GX_SITE_RSI_DB`),
3. Site release config (`config/feature_flags.json`).

Defaulting site config to off/shadow guarantees zero surprise regressions on existing suites
while permitting independent progressive rollout of each module.
"""
from __future__ import annotations

from functools import lru_cache
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from .. import config

FLAG_FORMAL_VERSION_ROUTING = "enable_formal_version_routing"
FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT = "enable_evidence_table_and_async_audit"
FLAG_CROSS_RUN_RSI = "enable_cross_run_rsi"

ALL_FLAGS = (
    FLAG_FORMAL_VERSION_ROUTING,
    FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT,
    FLAG_CROSS_RUN_RSI,
)

RSI_MODES = ("off", "shadow", "canary", "on")

_ENV_MAP = {
    FLAG_FORMAL_VERSION_ROUTING: "GX_ENABLE_FORMAL_VERSION_ROUTING",
    FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: "GX_ENABLE_EVIDENCE_TABLE_AND_ASYNC_AUDIT",
    FLAG_CROSS_RUN_RSI: "GX_ENABLE_CROSS_RUN_RSI",
}


def _parse_bool(raw: Any) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return bool(raw)
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return None


@lru_cache(maxsize=4)
def _load_site_flags_cached(path_str: str, stat_key: tuple[int, int, int]) -> dict[str, Any]:
    del stat_key
    try:
        doc = json.loads(Path(path_str).read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def site_config() -> dict[str, Any]:
    path = config.CONFIG_DIR / "feature_flags.json"
    if not path.is_file():
        return {}
    st = path.stat()
    return _load_site_flags_cached(str(path), (st.st_ino, st.st_size, st.st_mtime_ns))


def _run_flag_map(conn: sqlite3.Connection | None, run_id: str | None) -> dict[str, Any]:
    if conn is None or not run_id:
        return {}
    try:
        row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    except sqlite3.Error:
        return {}
    if row is None or not row[0]:
        return {}
    try:
        doc = json.loads(row[0])
    except ValueError:
        return {}
    inputs = doc.get("inputs") if isinstance(doc, dict) else None
    if not isinstance(inputs, dict):
        return {}
    out: dict[str, Any] = {}
    p0_spec = inputs.get("p0_spec")
    if isinstance(p0_spec, dict) and isinstance(p0_spec.get("feature_flags"), dict):
        out.update(p0_spec["feature_flags"])
    if isinstance(inputs.get("feature_flags"), dict):
        out.update(inputs["feature_flags"])
    return out


def is_enabled(
    flag: str,
    conn: sqlite3.Connection | None = None,
    run_id: str | None = None,
    *,
    overrides: dict[str, Any] | None = None,
) -> bool:
    if flag not in ALL_FLAGS:
        return False
    if isinstance(overrides, dict) and flag in overrides:
        parsed = _parse_bool(overrides[flag])
        if parsed is not None:
            return parsed
    run_map = _run_flag_map(conn, run_id)
    if flag in run_map:
        parsed = _parse_bool(run_map[flag])
        if parsed is not None:
            return parsed
    env_key = _ENV_MAP.get(flag)
    if env_key and env_key in os.environ:
        parsed = _parse_bool(os.environ.get(env_key))
        if parsed is not None:
            return parsed
    site = site_config()
    if flag in site:
        parsed = _parse_bool(site[flag])
        if parsed is not None:
            return parsed
    return False


def formal_version_routing(conn=None, run_id=None, *, overrides=None) -> bool:
    return is_enabled(FLAG_FORMAL_VERSION_ROUTING, conn, run_id, overrides=overrides)


def evidence_table_and_async_audit(conn=None, run_id=None, *, overrides=None) -> bool:
    return is_enabled(FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT, conn, run_id, overrides=overrides)


def cross_run_rsi(conn=None, run_id=None, *, overrides=None) -> bool:
    return is_enabled(FLAG_CROSS_RUN_RSI, conn, run_id, overrides=overrides)


def rsi_rollout_policy(conn=None, run_id=None, *, overrides=None) -> dict[str, Any]:
    """Return effective RSI rollout mode (`off` | `shadow` | `canary` | `on`) and canary allowlist."""
    enabled = cross_run_rsi(conn, run_id, overrides=overrides)
    if not enabled:
        return {"enabled": False, "mode": "off", "canary_rules": [], "site_db_path": None}
    run_map = _run_flag_map(conn, run_id)
    site = site_config()
    ov = overrides if isinstance(overrides, dict) else {}
    raw_mode = (
        ov.get("rsi_mode")
        or run_map.get("rsi_mode")
        or os.environ.get("GX_RSI_MODE")
        or site.get("rsi_mode")
        or "shadow"
    )
    mode = str(raw_mode).strip().lower()
    if mode not in RSI_MODES:
        mode = "shadow"
    canary_rules = (
        ov.get("rsi_canary_rules")
        if "rsi_canary_rules" in ov
        else (
            run_map.get("rsi_canary_rules")
            if "rsi_canary_rules" in run_map
            else site.get("rsi_canary_rules", [])
        )
    )
    if not isinstance(canary_rules, list):
        canary_rules = []
    site_db_path = (
        ov.get("site_rsi_db_path")
        or run_map.get("site_rsi_db_path")
        or os.environ.get("GX_SITE_RSI_DB")
        or site.get("site_rsi_db_path")
    )
    return {
        "enabled": True,
        "mode": mode,
        "canary_rules": list(canary_rules),
        "site_db_path": str(site_db_path) if site_db_path else None,
    }


def snapshot(conn=None, run_id=None, *, overrides=None) -> dict[str, Any]:
    rsi = rsi_rollout_policy(conn, run_id, overrides=overrides)
    return {
        FLAG_FORMAL_VERSION_ROUTING: formal_version_routing(conn, run_id, overrides=overrides),
        FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: evidence_table_and_async_audit(conn, run_id, overrides=overrides),
        FLAG_CROSS_RUN_RSI: rsi["enabled"],
        "rsi_mode": rsi["mode"],
    }
