"""Batched & embedding-cached 10-fold CataPro enzyme kinetics scorer (Track 3 speedup).

Speeds up `enzyme-catapro` by:
  1. Batching ProtT5 sequence encoding with exact attention-mask float64 mean pooling (supporting both
     equal-length and variable-length panels; auto-uses CUDA with TF32 disabled when GPU is available).
  2. Deduplicating unique protein sequences & caching ProtT5 embeddings across multiple substrates.
  3. Computing MolT5 substrate embedding ONCE per unique SMILES instead of N times.
Preserves the exact upstream 10-fold CataPro heads and `gx.enzyme_activity_scores/2` report schema.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import runpy
import sys
from pathlib import Path

GX_METHOD_SPEC = {
    "id": "enzyme-catapro-batch@1",
    "description": "Fast batched ProtT5 + cached MolT5 10-fold CataPro kinetics scorer (kcat, Km, kcat/Km) supporting single or multi-substrate panels.",
    "env_id": "glycosidase-catapro",
    "inputs": [
        {"role": "panel", "required": True},
        {"role": "assay", "required": False},
        {"role": "substrate", "required": False},
    ],
    "outputs": [{"name": "report.json", "object_type": "gx.enzyme_activity_scores/2"}],
    "parameter_defaults": {"batch_size": 8, "device": "cpu", "verify_anchor": 0},
    "resources": {"cpu_threads": 4, "memory_mib": 24576, "wall_seconds": 1200},
    "method_card": {"family": "enzyme_activity", "mechanism": "batched_prott5_cached_molt5_catapro"},
    "input_slots": {
        "panel": {"object_type": "gx.enzyme_variant_panel/2"},
        "assay": {"object_type": "gx.enzyme_assay/2"},
        "substrate": {"object_type": "gx.enzyme_substrate/1"},
    },
    "reusable": True,
}


def _find_harness_root() -> Path:
    return Path(os.environ["GX_HARNESS_ROOT"]).resolve() if os.environ.get("GX_HARNESS_ROOT") else Path(__file__).resolve().parents[2]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel", required=True, type=Path)
    parser.add_argument("--assay", type=Path, default=None)
    parser.add_argument("--substrate", type=Path, default=None)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--device", default="cpu", choices=("cpu", "cuda", "auto"))
    parser.add_argument("--verify-anchor", type=int, default=0)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    sub_path = args.substrate or args.assay
    if sub_path is None:
        raise ValueError("Provide either --substrate or --assay input JSON")

    hroot = _find_harness_root()
    panel_lib_dir = hroot / "plugins/installed/org.gx.enzyme-panel/1.0.0"
    catapro_plugin = hroot / "plugins/installed/org.gx.enzyme-epistasis/1.9.0/job-scripts/enzyme_catapro.py"
    kinetics_lib = hroot / "plugins/installed/org.gx.enzyme-epistasis/1.9.0/kinetic_inputs.py"
    catapro_scorer = hroot / "plugins/installed/org.gx.glycosidase-activity/1.0.0/job-scripts/catapro.py"
    upstream_dir = hroot / "var/science-assets/enzyme-activity/catapro/upstream"

    sys.path.insert(0, str(panel_lib_dir))
    sys.path.insert(0, str(upstream_dir / "inference"))

    import numpy as np
    import torch
    from transformers import T5EncoderModel, T5Tokenizer
    from enzyme_panel_lib import load_panel_and_verify_sequences, sha256_bytes
    import predict

    os.environ["TORCH_FORCE_WEIGHTS_ONLY_LOAD"] = "1"
    torch.set_num_threads(4)
    torch.manual_seed(37)

    cuda_env = os.environ.get("CUDA_VISIBLE_DEVICES")
    use_cuda = (args.device == "cuda") or (args.device == "auto" and bool(cuda_env and cuda_env.strip()) and torch.cuda.is_available())
    if args.device == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("--device cuda requested but CUDA is unavailable in this environment")
    if use_cuda:
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cudnn.allow_tf32 = False
    eff_device = "cuda" if use_cuda else "cpu"

    panel, sequences = load_panel_and_verify_sequences(args.panel)
    sub_bytes = sub_path.read_bytes()
    sub_doc = json.loads(sub_bytes)
    kinetics = runpy.run_path(str(kinetics_lib))
    if isinstance(sub_doc, list):
        raw_sub_items = [x for x in sub_doc if isinstance(x, dict)]
    elif isinstance(sub_doc, dict) and isinstance(sub_doc.get("substrates"), list):
        raw_sub_items = [x for x in sub_doc["substrates"] if isinstance(x, dict)]
    else:
        raw_sub_items = [sub_doc]
    if not raw_sub_items:
        raise ValueError("Substrate/assay JSON contains no substrate entries")
    assays = [kinetics["substrate"](item, panel["parent_id"]) for item in raw_sub_items]
    input_digests = {"substrate_sha256": sha256_bytes(sub_bytes)}

    orig_seq_to_vec = predict.Seq_to_vec
    orig_mol_embed = predict.get_molT5_embed
    seq_cache: dict[str, np.ndarray] = {}
    mol_cache: dict[str, np.ndarray] = {}
    anchor_diff = {"max_abs": 0.0}
    bsz = max(1, int(args.batch_size))

    def _norm_prott5_seq(seq: str) -> str:
        # Match upstream catapro/inference/utils.py Seq_to_vec preprocessing (>1000 residue truncation & [UZOB]->X)
        s = seq[:500] + seq[-500:] if len(seq) > 1000 else seq
        return re.sub(r"[UZOB]", "X", s)

    def _batched_seq_to_vec(seq_list, model_path):
        norm_list = [_norm_prott5_seq(s) for s in seq_list]
        missing = list(dict.fromkeys(s for s in norm_list if s not in seq_cache))
        if missing:
            tok = T5Tokenizer.from_pretrained(model_path, do_lower_case=False)
            enc = T5EncoderModel.from_pretrained(model_path)
            if use_cuda:
                enc = enc.cuda()
            enc.eval()
            try:
                for i in range(0, len(missing), bsz):
                    chunk = missing[i : i + bsz]
                    spaced = [" ".join(list(s)) for s in chunk]
                    batch = tok.batch_encode_plus(spaced, add_special_tokens=True, padding=True, return_tensors="pt")
                    ids_t = batch["input_ids"].cuda() if use_cuda else batch["input_ids"]
                    mask_t = batch["attention_mask"].cuda() if use_cuda else batch["attention_mask"]
                    with torch.no_grad():
                        hidden = enc(input_ids=ids_t, attention_mask=mask_t).last_hidden_state.cpu().numpy()
                    lengths = batch["attention_mask"].sum(dim=1).numpy()
                    for j, s in enumerate(chunk):
                        # Exclude trailing EOS token just like upstream `[:seq_len - 1]`
                        n_res = max(1, int(lengths[j]) - 1)
                        seq_cache[s] = hidden[j, :n_res, :].mean(axis=0, dtype=np.float64)
            finally:
                del enc
                if use_cuda:
                    torch.cuda.empty_cache()
            if int(args.verify_anchor) and missing:
                ref_vec = orig_seq_to_vec([missing[0]], model_path)
                diff = float(np.abs(ref_vec[0] - seq_cache[missing[0]]).max())
                anchor_diff["max_abs"] = max(anchor_diff["max_abs"], diff)
                if diff > 1e-4:
                    raise RuntimeError(f"Batched ProtT5 anchor parity failed: max_abs_diff={diff}")
        return np.stack([seq_cache[s] for s in norm_list], axis=0)

    def _cached_mol_embed(smiles_list, model_path):
        missing = list(dict.fromkeys(sm for sm in smiles_list if sm not in mol_cache))
        if missing:
            # Upstream get_molT5_embed expects a list; pass >=1 unique SMILES once
            vecs = orig_mol_embed(missing, model_path)
            for sm, vec in zip(missing, vecs):
                mol_cache[sm] = np.asarray(vec)
        return np.stack([mol_cache[sm] for sm in smiles_list], axis=0)

    predict.Seq_to_vec = _batched_seq_to_vec
    predict.get_molT5_embed = _cached_mol_embed
    all_scores: list[tuple[dict, dict]] = []
    try:
        predict_panel = runpy.run_path(str(catapro_scorer))["predict_panel"]
        for asy in assays:
            all_scores.append((asy, predict_panel(sequences, asy["substrate_smiles"], upstream_dir)))
    finally:
        predict.Seq_to_vec = orig_seq_to_vec
        predict.get_molT5_embed = orig_mol_embed

    ep_ns = runpy.run_path(str(catapro_plugin))
    base_meta = {
        "device": eff_device,
        "batch_size": bsz,
        "folds": 10,
        "n_substrates": len(assays),
        "unique_sequences_encoded": len(seq_cache),
        "unique_smiles_encoded": len(mol_cache),
        "prott5_anchor_max_abs_diff": round(anchor_diff["max_abs"], 8),
        "estimator": "Batched ProtT5 + cached MolT5 10-fold CataPro ensemble (mean log10 predictions).",
    }
    first_assay, first_scores = all_scores[0]
    ep_ns["_write_activity_report"](
        args.out,
        panel,
        first_assay,
        input_digests,
        sequences,
        method="enzyme-catapro-batch@1",
        predictions=first_scores,
        conditioned_on=[],
        metadata=base_meta,
    )
    if len(all_scores) > 1:
        multi_entries = []
        for idx_s, (asy, scs) in enumerate(all_scores, start=1):
            sid_safe = re.sub(r"[^A-Za-z0-9._-]+", "_", str(asy.get("substrate_id") or f"sub_{idx_s}")).strip("_") or f"sub_{idx_s}"
            sub_dir = args.out / "substrates" / f"{idx_s:02d}_{sid_safe}"
            sub_dir.mkdir(parents=True, exist_ok=True)
            ep_ns["_write_activity_report"](
                sub_dir,
                panel,
                asy,
                input_digests,
                sequences,
                method="enzyme-catapro-batch@1",
                predictions=scs,
                conditioned_on=[],
                metadata={**base_meta, "substrate_index": idx_s},
            )
            multi_entries.append({
                "index": idx_s,
                "substrate_id": asy.get("substrate_id"),
                "substrate_name": asy.get("substrate_name"),
                "substrate_smiles": asy.get("substrate_smiles"),
                "report_relpath": f"substrates/{idx_s:02d}_{sid_safe}/report.json",
                "n_variants": len(scs),
            })
        (args.out / "multi_substrate_report.json").write_text(
            json.dumps({"schema": "gx.enzyme_activity_multi_substrate/1", "method": "enzyme-catapro-batch@1", "metadata": base_meta, "substrates": multi_entries}, indent=2) + "\n",
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()
