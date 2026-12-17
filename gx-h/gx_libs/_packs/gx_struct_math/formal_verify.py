"""Isolated subprocess CLI for formal metric verification via gx_struct_math.

Lives under `gx_libs/_packs/gx_struct_math` outside the frozen `gx_libs/gx_struct_math`
algorithm tree so the Step 5 frozen gate (`git diff b4fa0133 -- gx-h/gx_libs/gx_struct_math == ""`)
stays 0 bytes. Invoked via `python -I -B`; keeps domain math out of the gx_core host process.
"""
from __future__ import annotations

import json
import sys

from gx_struct_math import OPERATOR_VERSION, REGISTERED_OPERATORS


def main() -> int:
    raw = sys.stdin.read()
    try:
        req = json.loads(raw)
    except ValueError as exc:
        sys.stderr.write(f"invalid request JSON: {exc}\n")
        return 2
    op_name = str(req.get("operator_name") or "").strip()
    op_ver = str(req.get("operator_version") or "").strip()
    if op_ver != OPERATOR_VERSION:
        sys.stderr.write(
            f"operator_version mismatch: got {op_ver!r}, expected {OPERATOR_VERSION!r}\n"
        )
        return 3
    if op_name not in REGISTERED_OPERATORS:
        sys.stderr.write(f"unknown operator: {op_name!r}\n")
        return 4
    input_path = req.get("input_path")
    reference_path = req.get("reference_path")
    params = req.get("params") or {}
    recomputed = REGISTERED_OPERATORS[op_name](input_path, reference_path, params)
    sys.stdout.write(
        json.dumps(
            {"operator_version": OPERATOR_VERSION, "recomputed": recomputed},
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
