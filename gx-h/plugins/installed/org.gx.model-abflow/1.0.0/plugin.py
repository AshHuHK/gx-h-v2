"""Compiled GX thin plugin org.gx.model-abflow@1.0.0."""
from __future__ import annotations

from typing import Any


def register(ctx: Any) -> None:
    ctx.capabilities.add_manifest("methods/abflow-cdr-redesign.json")
