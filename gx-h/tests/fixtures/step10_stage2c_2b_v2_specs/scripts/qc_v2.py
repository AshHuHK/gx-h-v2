"""Thin @2.0.0 worker script for `deposited-backbone-qc@2` and `deposited-macrocycle-qc@2`.

Backed strictly by shared read-only `gx_bio_entity.load_deposited_mmcif` (Gemmi 0.7.5 + NumPy).
Zero Bio.PDB.MMCIF2Dict, zero hand-rolled mmCIF parsing.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from gx_bio_entity import load_deposited_mmcif, runtime_observation_payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("backbone", "macrocycle"), required=True)
    parser.add_argument("--structure", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    view = load_deposited_mmcif(args.structure)
    result = view.backbone_summary() if args.mode == "backbone" else view.macrocycle_summary()
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "qc.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    (args.out / "gx-runtime-observation.json").write_text(
        json.dumps(runtime_observation_payload(), sort_keys=True) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
