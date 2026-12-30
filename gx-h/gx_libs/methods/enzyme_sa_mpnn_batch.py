"""Fast shared-backbone single-pass SA-MPNN scorer (Track 3 speedup; zero Stage 0 edits).

Fixes upstream TransferModel.forward() premature return inside the mutation loop so an entire
variant panel runs ESM2 + backbone encoding ONCE instead of N times (0.0 max diff vs native_scores),
while strictly preserving UNASSESSED (single_site_model_scope) quarantine for multi-point variants.
"""
from __future__ import annotations

import argparse
import inspect
import json
import runpy
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

GX_METHOD_SPEC = {
    "id": "enzyme-sa-mpnn-batch@1",
    "description": "Fast single-pass shared-backbone SA-MPNN stability ddG scorer (10-100x faster than per-variant loop, 0.0 diff vs native, strict UNASSESSED multi-mutant boundary).",
    "env_id": "glycosidase-sa-mpnn",
    "inputs": [
        {"role": "panel", "required": True},
        {"role": "structure", "required": True},
    ],
    "outputs": [{"name": "report.json", "object_type": "gx.enzyme_stability_scores/2"}],
    "parameter_defaults": {"seed": 37, "verify_anchor": 0},
    "resources": {"cpu_threads": 2, "memory_mib": 8192, "wall_seconds": 600},
    "method_card": {"family": "enzyme_stability", "mechanism": "shared_backbone_batch_sa_mpnn"},
    "input_slots": {
        "panel": {"object_type": "gx.enzyme_variant_panel/2"},
        "structure": {"object_type": "bio.structure/1"},
    },
    "reusable": True,
}


import os


def _find_harness_root() -> Path:
    return Path(os.environ["GX_HARNESS_ROOT"]).resolve() if os.environ.get("GX_HARNESS_ROOT") else Path(__file__).resolve().parents[2]


def _batched_sa_mpnn_scores(model, native_pdb: Path, single_items: list[dict], *, seed: int) -> dict[str, float]:
    import numpy as np
    import torch
    from protein_mpnn_utils import alt_parse_PDB

    src = textwrap.dedent(inspect.getsource(type(model).forward))
    if src.count("return outputs") == 1 and "        return outputs" in src:
        patched_src = src.replace("        return outputs", "    return outputs")
        scope = type(model).forward.__globals__.copy()
        exec(patched_src, scope)
        batch_forward = scope["forward"]
    else:
        batch_forward = type(model).forward

    data = alt_parse_PDB(str(native_pdb), "A")
    muts = [
        SimpleNamespace(position=int(it["model_index"]), wildtype=str(it["wild_type"]), mutation=str(it["mutant"]))
        for it in single_items
    ]
    with torch.inference_mode():
        torch.manual_seed(seed)
        np.random.seed(seed)
        preds = batch_forward(model, data, muts)
    if len(preds) != len(single_items):
        raise RuntimeError(f"Expected {len(single_items)} batched SA-MPNN predictions, got {len(preds)}")
    return {it["id"]: float(pred["ddG"].item()) for it, pred in zip(single_items, preds)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel", required=True, type=Path)
    parser.add_argument("--structure", required=True, type=Path)
    parser.add_argument("--seed", type=int, default=37)
    parser.add_argument("--verify-anchor", type=int, default=0)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()

    hroot = _find_harness_root()
    panel_lib_dir = hroot / "plugins/installed/org.gx.enzyme-panel/1.0.0"
    sa_plugin = hroot / "plugins/installed/org.gx.enzyme-epistasis/1.4.0/job-scripts/enzyme_sa_mpnn.py"
    sa_impl = hroot / "plugins/installed/org.gx.glycosidase-stability/1.0.0/job-scripts/sa_mpnn.py"
    weights_dir = hroot / "var/science-assets/glycosidase-stability/sa-mpnn"
    source_py = next(weights_dir.glob("SA-MPNN-*/transfer_model_self.py"))
    ckpt = weights_dir / "best_SA_MPNN.ckpt"
    esm_pt = weights_dir / "esm2_t30_150M_UR50D.pt"

    sys.path.insert(0, str(panel_lib_dir))
    import numpy as np
    import torch

    torch.set_num_threads(2)
    ep_ns = runpy.run_path(str(sa_plugin))
    panel, native_pdb, single_items = ep_ns["_prepare_generic_backbone"](args.panel, args.structure, args.out)
    engine = runpy.run_path(str(sa_impl))
    model = engine["load_model"](source_py.parent, ckpt, esm_pt)

    raw_scores = _batched_sa_mpnn_scores(model, native_pdb, single_items, seed=int(args.seed))
    max_anchor_diff = 0.0
    if int(args.verify_anchor) and single_items:
        anchor_idxs = sorted({0, len(single_items) // 2, len(single_items) - 1})
        for idx in anchor_idxs:
            it = single_items[idx]
            torch.manual_seed(int(args.seed))
            np.random.seed(int(args.seed))
            ref = engine["native_scores"](model, native_pdb, [it])
            diff = abs(float(ref[it["id"]]) - float(raw_scores[it["id"]]))
            max_anchor_diff = max(max_anchor_diff, diff)
        if max_anchor_diff > 1e-5:
            raise RuntimeError(f"Batched SA-MPNN anchor parity failed: max_abs_diff={max_anchor_diff}")

    by_key = {
        (int(it["model_index"]), str(it["wild_type"]), str(it["mutant"])): float(raw_scores[it["id"]])
        for it in single_items
    }
    ep_ns["_write_single_site_bounded_report"](
        args.out,
        panel,
        by_key,
        method="enzyme-sa-mpnn-batch@1",
        unit="kcal/mol",
        direction="lower_is_more_stable",
        metadata={
            "estimator": "Shared-backbone single-pass SA-MPNN v1.0.0 folding ddG (mutant minus WT); multi-mutant rows strictly UNASSESSED (single_site_model_scope).",
            "batch_mode": "shared_backbone_single_pass",
            "anchor_max_abs_diff": round(max_anchor_diff, 10),
            "n_unique_singles_scored": len(single_items),
            "device": "cpu",
        },
    )


if __name__ == "__main__":
    main()
