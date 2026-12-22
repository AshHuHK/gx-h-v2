"""Compiled GX thin plugin org.gx.model-opendde2@1.0.0."""
from __future__ import annotations

from typing import Any


def register(ctx: Any) -> None:
    ctx.capabilities.add_manifest("methods/opendde-v2-generate.json")
    ctx.capabilities.add_manifest("methods/opendde-v2-cofold-eval.json")
