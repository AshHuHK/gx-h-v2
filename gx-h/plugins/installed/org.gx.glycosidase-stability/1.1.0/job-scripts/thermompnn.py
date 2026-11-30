"""Run the authors' single-mutant ThermoMPNN head on the agreed glycosidase panel."""

import argparse
from pathlib import Path
import runpy
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "structure", "shared", "out", "source", "config", "backbone", "checkpoint"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--implementation", type=Path, required=True)
    args = parser.parse_args()
    engine = runpy.run_path(str(args.implementation))
    sys.path.insert(0, str(args.shared.parent))
    from panel import prepare, write_report

    panel, structure, variants = prepare(args.panel, args.structure, args.out)
    scores = engine["score"](structure, variants, args)
    write_report(
        args.out, panel, variants, scores, method="thermompnn-stability@2",
        unit="kcal/mol", direction="lower_is_more_stable",
        metadata={
            "native_quantity": "ddG_pred",
            "quantity_definition": "Predicted mutant minus wild-type folding free energy",
            "checkpoint": "thermoMPNN_default.pt",
            "checkpoint_sha256": "af449118ccfb4e34971d802321907ed82a8a035ae80f055bf8fc56009a4a838a",
            "backbone": "v_48_020.pt",
            "source_commit": "370f76ec62bd929f7425e311d8df04a0d094990f",
            "device": "cpu",
        },
    )


if __name__ == "__main__":
    main()
