"""Compute true coupled multi-mutation delta-Joint-NLL via LigandMPNN/ProteinMPNN autoregressive scoring.

Uses real LigandMPNN/ProteinMPNN `model.score(feature_dict, use_sequence=True)` over paired,
order-balanced autoregressive decoding permutations across mutated sites:
- Background (unmutated) residues have chain_mask=0 and are fully conditioned in context;
- Mutated sites have chain_mask=1 and are decoded autoregressively in strictly balanced forward/reverse
  orders (u and 1.1 - u) so P(A, B | bg, X, ligand) genuinely couples mutations at A and B;
- When ligand/metal HETATMs are present in the input structure, activates `ligand_mpnn` atomic context;
- Outputs delta_joint_nll(v vs WT) (lower is more favorable, in nats), exact pairwise 3D distances,
  and non-additive epistatic coupling epsilon = dNLL(AB) - [dNLL(A) + dNLL(B)].
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from itertools import groupby
from pathlib import Path


def _epistasis_class_lower_better(eps: float, tol: float = 0.05) -> str:
    if eps < -tol:
        return "positive_epistasis"
    if eps > tol:
        return "negative_epistasis"
    return "additive"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel", required=True, type=Path)
    parser.add_argument("--structure", required=True, type=Path)
    parser.add_argument("--shared", required=True, type=Path)
    parser.add_argument("--ligandmpnn-dir", required=True, type=Path)
    parser.add_argument("--checkpoint-ligand", required=True, type=Path)
    parser.add_argument("--checkpoint-protein", required=True, type=Path)
    parser.add_argument("--model-type", default="auto", choices=("auto", "ligand_mpnn", "protein_mpnn"))
    parser.add_argument("--num-orders", type=int, default=8)
    parser.add_argument("--seed", type=int, default=37)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()

    sys.path.insert(0, str(args.shared.parent))
    sys.path.insert(0, str(args.ligandmpnn_dir))

    from enzyme_panel_lib import (
        build_normalized_backbone_pdb,
        load_panel_and_verify_sequences,
        parse_structure_coords,
        resolve_construct_crosswalk,
        sha256_bytes,
    )
    import numpy as np
    import torch
    from data_utils import featurize, parse_PDB, restype_str_to_int
    from model_utils import ProteinMPNN

    torch.set_num_threads(2)
    device = torch.device("cpu")

    panel, sequences = load_panel_and_verify_sequences(args.panel)
    struct_bytes = args.structure.read_bytes()
    struct_sha = sha256_bytes(struct_bytes)
    parsed = parse_structure_coords(struct_bytes, filename=args.structure.name)

    if struct_sha in (panel.get("normalized_holo_sha256"), panel.get("normalized_backbone_sha256")):
        chain_residues = parsed["chains"].get("A") or next(iter(parsed["chains"].values()))
        hetatms = parsed["hetatms"]
        holo_bytes = struct_bytes
    else:
        if panel.get("structure_sha256") and struct_sha != panel["structure_sha256"]:
            raise ValueError(
                f"Structure SHA-256 ({struct_sha}) disagrees with panel.structure_sha256 ({panel.get('structure_sha256')})."
            )
        ch = panel["chain"]
        if ch not in parsed["chains"]:
            raise ValueError(f"Chain {ch!r} not found in structure.")
        chain_residues = parsed["chains"][ch]
        cw = resolve_construct_crosswalk(
            panel["parent_sequence"], chain_residues, (panel.get("construct_crosswalk") or {}).get("spec")
        )
        for v in panel["variants"]:
            for m in v["mutations"]:
                pos = int(m["pos"])
                if pos not in cw["parent_to_model"]:
                    raise ValueError(f"Mutated position {pos} in {v['id']} is not resolved in structure.")
                m["model_index"] = cw["parent_to_model"][pos]["model_index"]
        hetatms = parsed["hetatms"]
        holo_bytes = build_normalized_backbone_pdb(
            chain_residues, include_all_atoms=True, hetatms=hetatms, target_chain="A"
        )

    args.out.mkdir(parents=True, exist_ok=True)
    work_pdb = args.out / "scoring-input.pdb"
    work_pdb.write_bytes(holo_bytes)

    has_ligand_atoms = len(hetatms) > 0
    if args.model_type == "auto":
        effective_model = "ligand_mpnn" if has_ligand_atoms else "protein_mpnn"
    else:
        effective_model = args.model_type

    ckpt_path = args.checkpoint_ligand if effective_model == "ligand_mpnn" else args.checkpoint_protein
    checkpoint = torch.load(str(ckpt_path), map_location=device, weights_only=False)
    atom_context_num = int(checkpoint.get("atom_context_num", 25)) if effective_model == "ligand_mpnn" else 1
    k_neighbors = int(checkpoint["num_edges"])

    model = ProteinMPNN(
        node_features=128,
        edge_features=128,
        hidden_dim=128,
        num_encoder_layers=3,
        num_decoder_layers=3,
        k_neighbors=k_neighbors,
        device=device,
        atom_context_num=atom_context_num,
        model_type=effective_model,
        ligand_mpnn_use_side_chain_context=0,
    )
    model.load_state_dict(checkpoint["model_state_dict"])
    model.to(device)
    model.eval()

    protein_dict, _, _, _, _ = parse_PDB(
        str(work_pdb),
        device=device,
        chains=[],
        parse_all_atoms=False,
        parse_atoms_with_zero_occupancy=True,
    )
    L = int(protein_dict["X"].shape[0])
    if L != len(chain_residues):
        raise ValueError(f"LigandMPNN parsed {L} residues vs {len(chain_residues)} expected chain residues.")

    mutated_indices = sorted({
        int(m["model_index"])
        for v in panel["variants"]
        for m in v["mutations"]
    })
    if not mutated_indices:
        raise ValueError("Panel contains no mutated sites to score.")

    # Verify WT sequence at all mutated indices
    wt_s_list = [int(x) for x in protein_dict["S"].cpu().numpy().tolist()]
    for v in panel["variants"]:
        for m in v["mutations"]:
            midx = int(m["model_index"])
            expected_tok = restype_str_to_int[str(m["wt"])]
            if wt_s_list[midx] != expected_tok:
                raise ValueError(
                    f"LigandMPNN structure residue at model_index={midx} disagrees with declared WT {m['wt']} in {v['id']}."
                )

    chain_mask = torch.zeros(L, dtype=torch.float32, device=device)
    for midx in mutated_indices:
        chain_mask[midx] = 1.0
    protein_dict["chain_mask"] = chain_mask

    atom_context_parsed = int(protein_dict["Y_m"].sum().item()) if "Y_m" in protein_dict else 0
    feature_dict = featurize(
        protein_dict,
        cutoff_for_score=8.0,
        use_atom_context=1 if effective_model == "ligand_mpnn" else 0,
        number_of_ligand_atoms=atom_context_num,
        model_type=effective_model,
    )
    feature_dict["batch_size"] = 1
    feature_dict["symmetry_residues"] = [[]]

    # Build balanced forward/reverse decoding orders (note: model_utils uses abs(randn))
    n_orders = max(2, int(args.num_orders))
    if n_orders % 2 != 0:
        n_orders += 1
    rng = np.random.default_rng(int(args.seed))
    order_tensors: list[torch.Tensor] = []
    for _ in range(n_orders // 2):
        u = rng.uniform(0.1, 1.0, size=(1, L)).astype(np.float32)
        order_tensors.append(torch.from_numpy(u).to(device))
        order_tensors.append(torch.from_numpy(1.1 - u).to(device))

    base_s = feature_dict["S"].clone()
    site_idx_tensor = torch.tensor(mutated_indices, dtype=torch.long, device=device)

    def _eval_joint_nll(muts: list[dict]) -> tuple[float, float]:
        s_var = base_s.clone()
        for m in muts:
            s_var[0, int(m["model_index"])] = restype_str_to_int[str(m["mut"])]
        feature_dict["S"] = s_var
        per_order: list[float] = []
        with torch.inference_mode():
            for r in order_tensors:
                feature_dict["randn"] = r
                out_d = model.score(feature_dict, use_sequence=True)
                lp = out_d["log_probs"][0]  # [L, 21]
                site_toks = s_var[0, site_idx_tensor]
                site_lps = lp[site_idx_tensor, site_toks]
                nll = float((-site_lps.sum()).item())
                if not math.isfinite(nll):
                    raise ValueError("Non-finite Joint-NLL encountered in LigandMPNN scoring.")
                per_order.append(nll)
        mean_nll = float(np.mean(per_order))
        std_nll = float(np.std(per_order, ddof=1)) if len(per_order) > 1 else 0.0
        return mean_nll, std_nll

    wt_nll, wt_std = _eval_joint_nll([])
    scores_map: dict[str, float] = {}
    rows: list[dict] = []
    for v in panel["variants"]:
        vnll, vstd = _eval_joint_nll(v["mutations"])
        dnll = vnll - wt_nll
        scores_map[v["id"]] = dnll
        rows.append({
            "id": v["id"],
            "canonical_variant_id": v["canonical_variant_id"],
            "n_mutations": v["n_mutations"],
            "mutations": v["mutations"],
            "sequence_sha256": v["sequence_sha256"],
            "joint_nll": round(vnll, 6),
            "joint_nll_std_across_orders": round(vstd, 6),
            "score": round(dnll, 6),
            "delta_joint_nll": round(dnll, 6),
            "model_scope_status": "ASSESSED_COUPLED_JOINT_NLL",
            "is_coupled_prediction": True,
        })

    ordered = sorted(scores_map, key=scores_map.get)
    ranks: dict[str, float] = {}
    start = 1
    for _, grp in groupby(ordered, scores_map.get):
        ids = list(grp)
        ranks.update(dict.fromkeys(ids, start + (len(ids) - 1) / 2))
        start += len(ids)
    for r in rows:
        r["rank"] = ranks[r["id"]]

    # Compute per-quad non-additive epistasis on delta_joint_nll (WT delta = 0.0)
    quad_epistasis: list[dict] = []
    for g in panel.get("epistasis_groups") or ():
        if not g.get("complete_quad"):
            continue
        ab_id = g["combined_id"]
        a_id, b_id = g["component_single_ids"][0], g["component_single_ids"][1]
        d_a, d_b, d_ab = scores_map[a_id], scores_map[b_id], scores_map[ab_id]
        eps = d_ab - (d_a + d_b)
        best_single = min(d_a, d_b)  # lower delta_joint_nll is more favorable
        quad_epistasis.append({
            "group_id": g["group_id"],
            "wt_id": "WT",
            "single_a_id": a_id,
            "single_b_id": b_id,
            "combined_id": ab_id,
            "min_pair_distance_angstrom": g.get("min_pair_distance_angstrom"),
            "spatial_proximity_class": g.get("spatial_proximity_class"),
            "delta_a": round(d_a, 6),
            "delta_b": round(d_b, 6),
            "delta_ab": round(d_ab, 6),
            "additive_expectation": round(d_a + d_b, 6),
            "epsilon": round(eps, 6),
            "epistasis_class": _epistasis_class_lower_better(eps),
            "beats_best_single": bool(d_ab < best_single),
            "margin_vs_best_single": round(best_single - d_ab, 6),
        })

    report = {
        "schema": "gx.enzyme_stability_scores/2",
        "method": "enzyme-mpnn-epistasis@1",
        "model_scope": "multi_mutation_coupled_autoregressive",
        "multi_mutation_coupled": True,
        "parent_id": panel["parent_id"],
        "parent_sequence_sha256": panel["parent_sequence_sha256"],
        "sequence_sha256": panel["parent_sequence_sha256"],
        "panel_sha256": panel["panel_sha256"],
        "structure_sha256": panel["structure_sha256"],
        "chain": panel["chain"],
        "unit": "nats",
        "direction": "lower_is_more_stable",
        "wt_joint_nll": round(wt_nll, 6),
        "wt_joint_nll_std_across_orders": round(wt_std, 6),
        "n_requested": len(panel["variants"]),
        "n_scored": len(rows),
        "n_multi_scored": sum(1 for r in rows if r["n_mutations"] >= 2),
        "n_epistasis_quads_scored": len(quad_epistasis),
        "epistasis_quads": quad_epistasis,
        "rows": rows,
        "metadata": {
            "effective_model_type": effective_model,
            "checkpoint": ckpt_path.name,
            "atom_context_enabled": effective_model == "ligand_mpnn",
            "atom_context_atoms_parsed": atom_context_parsed,
            "hetatm_resnames": sorted({h["resname"] for h in hetatms}),
            "metal_ions": sorted({h["resname"] for h in hetatms if h["is_metal"]}),
            "num_balanced_decoding_orders": n_orders,
            "seed": int(args.seed),
            "mutated_site_count_in_chain_mask": len(mutated_indices),
            "estimator": "Autoregressive conditional negative log-likelihood difference (Joint-NLL(variant) - Joint-NLL(WT)) over mutated sites conditioned on fixed background and ligand/metal atoms, averaged across order-balanced forward/reverse permutations.",
            "device": "cpu",
        },
    }
    (args.out / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
