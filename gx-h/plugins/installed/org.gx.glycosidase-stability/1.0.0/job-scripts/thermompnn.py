"""Run the authors' single-mutant ThermoMPNN head on the agreed glycosidase panel."""

import argparse
import os
import sys
from pathlib import Path


def score(structure, variants, args):
    import torch
    import yaml

    sys.path.insert(0, str(args.source.parent))
    from protein_mpnn_utils import alt_parse_PDB
    from transfer_model import TransferModel

    # The published Lightning checkpoint wraps the inference model under "model.".
    # Use the same TransferModel directly to avoid needing the training environment.
    cfg = argparse.Namespace(
        platform=argparse.Namespace(thermompnn_dir=str(args.source.parent)),
        model=argparse.Namespace(**yaml.safe_load(args.config.read_bytes())["model"]),
    )
    if args.backbone.resolve() != (args.source.parent / "vanilla_model_weights/v_48_020.pt").resolve():
        raise ValueError("Upstream loader requires the registered v_48_020.pt backbone")
    torch.set_num_threads(min(2, max(1, int(os.environ.get("OMP_NUM_THREADS", 2)))))
    model = TransferModel(cfg)
    checkpoint = torch.load(str(args.checkpoint), map_location="cpu", weights_only=True)
    state = {k.removeprefix("model."): v for k, v in checkpoint["state_dict"].items()}
    model.load_state_dict(state, strict=True)
    model.eval()

    pdb = alt_parse_PDB(str(structure), "A")
    sequence = pdb[0]["seq"]
    mutations = []
    for variant in variants:
        index = variant["model_index"]
        wt = variant["wild_type"]
        if not 0 <= index < len(sequence) or sequence[index] != wt:
            raise ValueError(f"ThermoMPNN parser disagrees on the parent residue for {variant['id']}")
        mutations.append(argparse.Namespace(position=index, wildtype=wt, mutation=variant["mutant"]))
    with torch.inference_mode():
        outputs, _ = model(pdb, mutations)
    if len(outputs) != len(variants):
        raise ValueError("ThermoMPNN returned an incomplete panel")
    return {v["id"]: out["ddG"].item() for v, out in zip(variants, outputs)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "structure", "shared", "out", "source", "config", "backbone", "checkpoint"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.shared.parent))
    from panel import prepare, write_report

    panel, structure, variants = prepare(args.panel, args.structure, args.out)
    scores = score(structure, variants, args)
    write_report(
        args.out, panel, variants, scores, method="thermompnn-stability@1",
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
