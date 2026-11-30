"""Score the registered glycosidase panel with SJGLAB's frozen SA-MPNN."""
import argparse
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch


def load_model(source, checkpoint, esm_weights):
    import esm
    from omegaconf import OmegaConf
    import torch

    sys.path.insert(0, str(source))
    from transfer_model_self import TransferModel

    # Mirror custom_inference.py. Its constructor embeds the authors' absolute
    # ESM path. Redirect only that load to the pinned official file in this Job.
    cfg = OmegaConf.create({
        "platform": {"thermompnn_dir": str(source)},
        "model": {
            "hidden_dims": [64, 32], "subtract_mut": True, "num_final_layers": 2,
            "freeze_weights": True, "load_pretrained": True, "lightattn": True,
            "dropout": 0.3,
        },
        "esm": {"enabled": True, "freeze": True, "layer": -1, "hidden_size": 640},
    })
    load_local = esm.pretrained.load_model_and_alphabet_local
    with patch.object(esm.pretrained, "load_model_and_alphabet_local",
                      lambda _author_path: load_local(str(esm_weights))):
        model = TransferModel(cfg)
    state = torch.load(checkpoint, weights_only=True, map_location="cpu", mmap=True)["state_dict"]
    model.load_state_dict({key.removeprefix("model."): value for key, value in state.items()}, strict=True)
    return model.eval()


def native_scores(model, native_pdb, variants):
    from protein_mpnn_utils import alt_parse_PDB
    import torch

    pdb = alt_parse_PDB(str(native_pdb), "A")
    scores = {}
    with torch.inference_mode():
        for variant in variants:
            index = variant["model_index"]
            if pdb[0]["seq"][index] != variant["wild_type"]:
                raise ValueError(f"SA-MPNN structure mapping disagrees with {variant['id']}")
            mutation = SimpleNamespace(position=index, wildtype=variant["wild_type"], mutation=variant["mutant"])
            # The author's forward returns inside its mutation loop. A singleton
            # call for each requested site preserves the native score for every ID.
            result, = model(pdb, [mutation])
            scores[variant["id"]] = result["ddG"].item()
    return scores


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "structure", "shared", "source", "checkpoint", "esm", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.shared.parent))
    from panel import prepare, write_report
    import torch

    panel, native_pdb, variants = prepare(args.panel, args.structure, args.out)
    torch.set_num_threads(2)
    model = load_model(args.source.parent, args.checkpoint, args.esm)
    scores = native_scores(model, native_pdb, variants)
    write_report(
        args.out, panel, variants, scores, method="sa-mpnn-stability@1",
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
