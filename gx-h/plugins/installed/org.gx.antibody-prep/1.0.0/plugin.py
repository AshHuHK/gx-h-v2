"""Compiled GX thin plugin org.gx.antibody-prep@1.0.0."""
from __future__ import annotations

from typing import Any


def register(ctx: Any) -> None:
    ctx.capabilities.add_manifest("methods/antibody-prep-developability.json")
