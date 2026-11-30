"""Score the registered glycosidase panel with SJGLAB's frozen SA-MPNN."""

import argparse
from pathlib import Path
import runpy
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "structure", "shared", "source", "checkpoint", "esm", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--implementation", type=Path, required=True)
    args = parser.parse_args()
    engine = runpy.run_path(str(args.implementation))
    sys.path.insert(0, str(args.shared.parent))
    from panel import prepare, write_report
    import torch

    panel, native_pdb, variants = prepare(args.panel, args.structure, args.out)
    torch.set_num_threads(2)
    model = engine["load_model"](args.source.parent, args.checkpoint, args.esm)
    scores = engine["native_scores"](model, native_pdb, variants)
    write_report(
        args.out, panel, variants, scores, method="sa-mpnn-stability@2",
        unit="kcal/mol", direction="lower_is_more_stable",
        metadata={
            "estimator": "SA-MPNN v1.0.0 single-substitution folding ddG, mutant minus wild type",
            "source_revision": "0a2200122905a616c577a0782265772dee78028a",
            "checkpoint_sha256": "6057efcc166a15d7dcfdd7673da03de75aa6f7a5d5801c70bb235d8e5144e70b",
            "engine": "author TransferModel.forward, one requested substitution per invocation",
            "device": "cpu",
        },
    )


if __name__ == "__main__":
    main()
