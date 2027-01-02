"""Single dependency-free cgroup/affinity-aware CPU pool cap shared by v2 and v3."""
from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any, Mapping

from .. import config
from ..errors import SchemaInvalid

CGROUP = Path("/sys/fs/cgroup")


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def cpu_state() -> dict[str, Any]:
    """Effective logical, affinity, and cgroup quota CPUs for this process."""
    if config.deterministic_test_resources():
        aff = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
        return {"logical_cpus": 2, "affinity_cpus": min(2, aff), "cgroup_quota_cpus": 2.0}
    logical = os.cpu_count() or 1
    aff = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else logical
    quota_cpus: float | None = None
    raw = _read(CGROUP / "cpu.max")
    if raw:
        q_s, _, p_s = raw.partition(" ")
        if q_s != "max" and q_s.isdigit() and p_s.isdigit() and int(p_s) > 0:
            quota_cpus = round(int(q_s) / int(p_s), 2)
    else:
        q1, p1 = _read(CGROUP / "cpu/cpu.cfs_quota_us"), _read(CGROUP / "cpu/cpu.cfs_period_us")
        if q1 and p1 and q1.lstrip("-").isdigit() and p1.isdigit() and int(q1) > 0 and int(p1) > 0:
            quota_cpus = round(int(q1) / int(p1), 2)
    return {"logical_cpus": logical, "affinity_cpus": aff, "cgroup_quota_cpus": quota_cpus}


def effective_cpu_cap(
    cpu_limits: Mapping[str, Any],
    *,
    cpu: Mapping[str, Any] | None = None,
) -> tuple[int, str]:
    """Single effective CPU thread pool limit shared across auto sizing, admission, and launch."""
    info = cpu_state() if cpu is None else cpu
    quota = info.get("cgroup_quota_cpus") or info.get("logical_cpus") or 1
    frac = float(cpu_limits.get("max_quota_fraction", 0.85))
    by_fraction = int(math.floor(float(quota) * frac))
    affinity = int(info.get("affinity_cpus") or info.get("logical_cpus") or 1)
    raw_cap = cpu_limits.get("max_pool_workers")
    if raw_cap is None:
        return max(1, min(by_fraction, affinity)), "cpu.effective_pool_limit"
    if isinstance(raw_cap, bool) or not isinstance(raw_cap, int) or raw_cap < 1:
        raise SchemaInvalid(f"cpu.max_pool_workers must be positive int, got {raw_cap!r}")
    return max(1, min(int(raw_cap), by_fraction, affinity)), "cpu.max_pool_workers"
