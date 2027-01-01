"""Peripheral reclaimable local Unix-socket hot-weights inference service (0 core LOC)."""
from __future__ import annotations

__all__ = ["HotWeightsClient", "HotWeightsServer", "normalize_socket_path"]


def __getattr__(name: str):
    if name == "HotWeightsClient":
        from .client import HotWeightsClient
        return HotWeightsClient
    if name in ("HotWeightsServer", "normalize_socket_path"):
        from . import server
        return getattr(server, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
