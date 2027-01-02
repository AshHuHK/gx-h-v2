"""Shared job runtime helpers: detached process resource guard and cgroup-aware CPU cap."""
from __future__ import annotations

from .cpu_cap import cpu_state, effective_cpu_cap

__all__ = ["cpu_state", "effective_cpu_cap"]
