"""Peripheral reclaimable local Unix-socket hot-weights inference service (0 core LOC)."""
from __future__ import annotations

__all__ = ["HotWeightsClient", "HotWeightsServer", "connect_station_hot_weights", "ensure_method_hot_weights", "normalize_socket_path"]


def __getattr__(name: str):
    if name in ("HotWeightsClient", "connect_station_hot_weights", "ensure_method_hot_weights"):
        from . import client
        return getattr(client, name)
    if name in ("HotWeightsServer", "normalize_socket_path"):
        from . import server
        return getattr(server, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
