"""Compatibility shim re-exporting canonical `gx_libs/lib/gx_batch.py`."""
from __future__ import annotations

from pathlib import Path
import sys

_LIB_DIR = str(Path(__file__).resolve().parents[2] / "lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from gx_batch import (  # noqa: E402, F401
    derive_item_seed,
    extract_files_tar,
    item_out_dir,
    parse_batch_manifest,
    write_batch_outputs,
    write_batch_tar,
    write_files_tar,
)
