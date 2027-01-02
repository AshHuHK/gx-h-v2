"""Compatibility shim re-exporting canonical `gx_libs/lib/gx_item_cache.py`."""
from __future__ import annotations

from pathlib import Path
import sys

_LIB_DIR = str(Path(__file__).resolve().parents[2] / "lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from gx_item_cache import (  # noqa: E402, F401
    code_fingerprint,
    compute_item_key,
    current_job_origin,
    file_fingerprint,
    item_cache_read_enabled,
    item_cache_root,
    item_cache_status,
    lookup_items,
    merge_origins,
    store_items,
)
