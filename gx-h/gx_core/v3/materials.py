"""Compatibility alias to peripheral `gx_libs.services.materials` (preserves monkeypatch identity)."""
from __future__ import annotations

import sys as _sys

from gx_libs.services import materials as _impl

_sys.modules[__name__] = _impl
