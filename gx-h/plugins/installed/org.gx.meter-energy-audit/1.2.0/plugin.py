"""Independent non-biology meter telemetry & energy conservation plugin v1.2.0 (@3 typed lossless objects)."""
from __future__ import annotations

from typing import Any


def register(ctx: Any) -> None:
    ctx.capabilities.add_manifest("methods/meter-telemetry-ingest.json")
    ctx.capabilities.add_manifest("methods/meter-energy-balance.json")
