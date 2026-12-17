#!/usr/bin/env python3
"""Offline SSD GPU OTeam-AI4S/NACraft protein binder & multistate design job script for GX."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import nacraft_common  # noqa: E402


def _opt_path(raw: str) -> Path | None:
    s = str(raw or "").strip()
    return Path(s) if s else None


def main() -> int:
    ap = argparse.ArgumentParser(description="NACraft all-atom protein binder/multistate design (GX isolated GPU job)")
    ap.add_argument("--structure", type=_opt_path, default=None)
    ap.add_argument("--target-spec", type=_opt_path, default=None)
    ap.add_argument("--msa-data", type=_opt_path, default=None)
    ap.add_argument("--structure-lib", type=Path, required=True)
    ap.add_argument("--nacraft-repo", type=Path, required=True)
    ap.add_argument("--weights-dir", type=Path, required=True)
    ap.add_argument(
        "--mode",
        required=True,
        choices=["de_novo", "similarity_guided", "target_selective", "motif_scaffold", "conf_change"],
    )
    ap.add_argument("--length", type=int, default=65)
    ap.add_argument("--target-chain", default="")
    ap.add_argument("--target-entities", default="")
    ap.add_argument("--negative-target-entities", default="")
    ap.add_argument("--init-seq", default="")
    ap.add_argument("--similarity-strength", type=float, default=0.3)
    ap.add_argument("--contact-target-asym-id", type=int, default=0)
    ap.add_argument("--anti-contact-target-asym-id", type=int, default=0)
    ap.add_argument("--contact-strength", type=float, default=1.0)
    ap.add_argument("--anti-contact-strength", type=float, default=1.0)
    ap.add_argument("--contact-loss", default="true")
    ap.add_argument("--helix-bias-strength", type=float, default=0.0)
    ap.add_argument("--sheet-bias-strength", type=float, default=0.0)
    ap.add_argument("--conf-change-strength", type=float, default=1.0)
    ap.add_argument("--radius-gyr-strength", type=float, default=0.0)
    ap.add_argument("--early-stopping", default="true")
    ap.add_argument("--recycles", type=int, default=0)
    ap.add_argument("--num-designs", type=int, default=1)
    ap.add_argument("--refold-samples", type=int, default=5)
    ap.add_argument("--redesign-seqs", type=int, default=0)
    ap.add_argument("--redesign-temperature", type=float, default=0.1)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    return nacraft_common.run_nacraft_job(
        capability_id="nacraft-protein-design@2",
        summary_schema="gx.nacraft_protein_design/1",
        polymer_type="protein",
        args=args,
    )


if __name__ == "__main__":
    raise SystemExit(main())
