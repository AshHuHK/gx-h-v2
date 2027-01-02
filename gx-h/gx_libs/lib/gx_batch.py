"""Domain-general stdlib batch-manifest (`gx.batch/1` JSON/JSONL/`.tar`) helpers exposed to all packs & scripts."""
from __future__ import annotations

from pathlib import Path
import sys

_BIO_DIR = str((Path(__file__).resolve().parents[1] / "methods" / "bio").resolve())
if _BIO_DIR not in sys.path:
    sys.path.append(_BIO_DIR)

from _batch_utils import (  # noqa: E402, F401
    derive_item_seed,
    item_out_dir,
    parse_batch_manifest,
    write_batch_outputs,
    write_batch_tar,
)

__all__ = [
    "derive_item_seed",
    "item_out_dir",
    "parse_batch_manifest",
    "write_batch_outputs",
    "write_batch_tar",
]
