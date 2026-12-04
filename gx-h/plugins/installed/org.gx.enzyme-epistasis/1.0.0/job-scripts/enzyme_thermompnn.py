"""Run ThermoMPNN on any parent enzyme backbone with strict single-site model boundary protection."""
from __future__ import annotations

import argparse
import runpy
import sys
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "structure", "shared", "implementation", "out", "source", "config", "backbone", "checkpoint"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()

    sys.path.insert(0, str(args.shared.parent))
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from enzyme_sa_mpnn import _prepare_generic_backbone, _write_single_site_bounded_report

    panel, native_pdb, single_items = _prepare_generic_backbone(args.panel, args.structure, args.out)
    engine = runpy.run_path(str(args.implementation))
    raw_scores = engine["score"](native_pdb, single_items, args)
    by_key = {
        (int(it["model_index"]), str(it["wild_type"]), str(it["mutant"])): float(raw_scores[it["id"]])
        for it in single_items
    }
    _write_single_site_bounded_report(
        args.out,
        panel,
        by_key,
        method="enzyme-thermompnn@1",
        unit="kcal/mol",
        direction="lower_is_more_stable",
        metadata={
            "native_quantity": "ddG_pred",
            "quantity_definition": "ThermoMPNN single-substitution folding ddG (mutant minus WT); multi-mutant rows are strictly UNASSESSED (single_site_model_scope) with additive_reference_only kept separate.",
            "checkpoint": "thermoMPNN_default.pt",
            "checkpoint_sha256": "af449118ccfb4e34971d802321907ed82a8a035ae80f055bf8fc56009a4a838a",
            "backbone": "v_48_020.pt",
            "source_commit": "370f76ec62bd929f7425e311d8df04a0d094990f",
            "device": "cpu",
        },
    )


if __name__ == "__main__":
    main()
