"""Run SA-MPNN on any parent enzyme backbone with strict single-site model boundary protection.

Single-site substitutions (n_mutations == 1) are scored natively by SA-MPNN.
Multi-point combinations (n_mutations >= 2, e.g. AB) are NEVER assigned a fake additive sum
as a coupled model score: `score` is strictly null, `model_scope_status` is
`UNASSESSED (single_site_model_scope)`, and any sum of single-site components is quarantined
under `additive_reference_only` with `is_coupled_prediction: false`.
"""
from __future__ import annotations

import argparse
import json
import math
import runpy
import sys
from itertools import groupby
from pathlib import Path


def _prepare_generic_backbone(panel_path: Path, structure_path: Path, out: Path) -> tuple[dict, Path, list[dict]]:
    from enzyme_panel_lib import (
        build_normalized_backbone_pdb,
        load_panel_and_verify_sequences,
        parse_structure_coords,
        resolve_construct_crosswalk,
        sha256_bytes,
    )

    panel, _ = load_panel_and_verify_sequences(panel_path)
    struct_bytes = structure_path.read_bytes()
    struct_sha = sha256_bytes(struct_bytes)
    parsed = parse_structure_coords(struct_bytes, filename=structure_path.name)

    # Accept either the original structure (matching structure_sha256) or the normalized parent-backbone.pdb
    if struct_sha == panel.get("normalized_backbone_sha256"):
        chain_residues = parsed["chains"].get("A") or next(iter(parsed["chains"].values()))
        backbone_bytes = struct_bytes
    else:
        if panel.get("structure_sha256") and struct_sha != panel["structure_sha256"]:
            raise ValueError(
                f"Structure SHA-256 ({struct_sha}) matches neither panel.structure_sha256 "
                f"({panel.get('structure_sha256')}) nor panel.normalized_backbone_sha256 "
                f"({panel.get('normalized_backbone_sha256')})."
            )
        ch = panel["chain"]
        if ch not in parsed["chains"]:
            raise ValueError(f"Chain {ch!r} not found in supplied structure.")
        chain_residues = parsed["chains"][ch]
        cw = resolve_construct_crosswalk(
            panel["parent_sequence"], chain_residues, (panel.get("construct_crosswalk") or {}).get("spec")
        )
        # Re-verify every mutation's model_index
        for v in panel["variants"]:
            for m in v["mutations"]:
                pos = int(m["pos"])
                if pos not in cw["parent_to_model"]:
                    raise ValueError(f"Mutated position {pos} in {v['id']} is not resolved in structure.")
                m["model_index"] = cw["parent_to_model"][pos]["model_index"]
        backbone_bytes = build_normalized_backbone_pdb(chain_residues, include_all_atoms=False, target_chain="A")

    out.mkdir(parents=True, exist_ok=True)
    native_pdb = out / "parent-backbone.pdb"
    native_pdb.write_bytes(backbone_bytes)

    # Collect unique single-site components to score natively
    singles_to_score: dict[tuple[int, str, str], dict] = {}
    for v in panel["variants"]:
        for m in v["mutations"]:
            key = (int(m["model_index"]), str(m["wt"]), str(m["mut"]))
            if key not in singles_to_score:
                singles_to_score[key] = {
                    "id": f"__single__:{m['wt']}{m['pos']}{m['mut']}",
                    "position": int(m["pos"]),
                    "wild_type": str(m["wt"]),
                    "mutant": str(m["mut"]),
                    "model_index": int(m["model_index"]),
                }
    return panel, native_pdb, list(singles_to_score.values())


def _write_single_site_bounded_report(
    out: Path,
    panel: dict,
    single_scores_by_key: dict[tuple[int, str, str], float],
    *,
    method: str,
    unit: str,
    direction: str,
    metadata: dict,
) -> None:
    single_rows_scores: dict[str, float] = {}
    rows: list[dict] = []
    for v in panel["variants"]:
        if v["n_mutations"] == 1:
            m0 = v["mutations"][0]
            sc = single_scores_by_key[(int(m0["model_index"]), str(m0["wt"]), str(m0["mut"]))]
            if type(sc) not in (int, float) or not math.isfinite(sc):
                raise ValueError(f"Non-finite single-site score for {v['id']}.")
            single_rows_scores[v["id"]] = float(sc)
            rows.append({
                "id": v["id"],
                "canonical_variant_id": v["canonical_variant_id"],
                "n_mutations": 1,
                "mutations": v["mutations"],
                "sequence_sha256": v["sequence_sha256"],
                "score": float(sc),
                "model_scope_status": "ASSESSED_SINGLE_SITE",
                "is_coupled_prediction": False,
                "additive_reference_only": None,
            })
        else:
            comp_vals = [
                float(single_scores_by_key[(int(m["model_index"]), str(m["wt"]), str(m["mut"]))])
                for m in v["mutations"]
            ]
            rows.append({
                "id": v["id"],
                "canonical_variant_id": v["canonical_variant_id"],
                "n_mutations": v["n_mutations"],
                "mutations": v["mutations"],
                "sequence_sha256": v["sequence_sha256"],
                "score": None,
                "rank": None,
                "model_scope_status": "UNASSESSED (single_site_model_scope)",
                "is_coupled_prediction": False,
                "additive_reference_only": round(sum(comp_vals), 6),
                "component_single_scores": [
                    {
                        "mutation": f"{m['wt']}{m['pos']}{m['mut']}",
                        "score": round(val, 6),
                    }
                    for m, val in zip(v["mutations"], comp_vals)
                ],
                "scope_note": "Underlying model only performs single-site inference. additive_reference_only is NOT a coupled multi-mutation model prediction.",
            })

    # Rank strictly over natively assessed single-site rows
    ordered = sorted(single_rows_scores, key=single_rows_scores.get, reverse=(direction == "higher_is_more_stable"))
    ranks: dict[str, float] = {}
    start = 1
    for _, grp in groupby(ordered, single_rows_scores.get):
        ids = list(grp)
        ranks.update(dict.fromkeys(ids, start + (len(ids) - 1) / 2))
        start += len(ids)
    for r in rows:
        if r["n_mutations"] == 1:
            r["rank"] = ranks[r["id"]]

    report = {
        "schema": "gx.enzyme_stability_scores/2",
        "method": method,
        "model_scope": "single_site_only",
        "multi_mutation_coupled": False,
        "parent_id": panel["parent_id"],
        "parent_sequence_sha256": panel["parent_sequence_sha256"],
        "sequence_sha256": panel["parent_sequence_sha256"],
        "panel_sha256": panel["panel_sha256"],
        "structure_sha256": panel["structure_sha256"],
        "chain": panel["chain"],
        "unit": unit,
        "direction": direction,
        "n_requested": len(panel["variants"]),
        "n_scored": len(single_rows_scores),
        "n_unassessed_multi_variants": sum(1 for v in panel["variants"] if v["n_mutations"] >= 2),
        "rows": rows,
        "metadata": metadata,
    }
    (out / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "structure", "shared", "implementation", "source", "checkpoint", "esm", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()

    sys.path.insert(0, str(args.shared.parent))
    import torch

    panel, native_pdb, single_items = _prepare_generic_backbone(args.panel, args.structure, args.out)
    engine = runpy.run_path(str(args.implementation))
    torch.set_num_threads(2)
    model = engine["load_model"](args.source.parent, args.checkpoint, args.esm)
    raw_scores = engine["native_scores"](model, native_pdb, single_items)
    by_key = {
        (int(it["model_index"]), str(it["wild_type"]), str(it["mutant"])): float(raw_scores[it["id"]])
        for it in single_items
    }
    _write_single_site_bounded_report(
        args.out,
        panel,
        by_key,
        method="enzyme-sa-mpnn@3",
        unit="kcal/mol",
        direction="lower_is_more_stable",
        metadata={
            "estimator": "SA-MPNN v1.0.0 single-substitution folding ddG (mutant minus WT); multi-mutant rows are strictly UNASSESSED (single_site_model_scope) with additive_reference_only kept separate.",
            "source_revision": "0a2200122905a616c577a0782265772dee78028a",
            "checkpoint_sha256": "6057efcc166a15d7dcfdd7673da03de75aa6f7a5d5801c70bb235d8e5144e70b",
            "device": "cpu",
        },
    )


if __name__ == "__main__":
    main()
