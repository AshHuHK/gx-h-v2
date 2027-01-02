"""Zero-boilerplate H800 GPU generative sequence design primitive (LigandMPNN / ProteinMPNN / SolubleMPNN).

Runs directly on H800 CUDA inside `gx-protenix` via Gemmi (zero prody, native `.pdb` & `.cif`, ZERO `target_spec`!).
Outputs `designs.fasta`, `design_table.csv`, and `summary.json` directly consumable by `bio-fold@1` for orthogonal refolding.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any

GX_METHOD_SPEC = {
    "id": "bio-design@1",
    "tier": "general",
    "description": "General H800 GPU generative sequence designer (LigandMPNN, ProteinMPNN, SolubleMPNN) from raw PDB/mmCIF + design/fixed positions.",
    "env_id": "gx-protenix",
    "inputs": [
        {"role": "structure", "required": True},
    ],
    "outputs": [
        {"name": "designs.fasta", "object_type": "bio.sequence_fasta/1"},
        {"name": "designs_batch.json", "object_type": "gx.batch/1"},
        {"name": "design_table.csv", "object_type": "table"},
        {"name": "summary.json", "object_type": "bio.design_summary/1"},
    ],
    "parameter_defaults": {
        "backend": "ligandmpnn",
        "chains_to_design": "",
        "design_residues": "",
        "fixed_residues": "",
        "n_designs": 8,
        "temperature": 0.1,
        "seed": 42,
    },
    "resources": {
        "gpu": {"count": 1, "memory_mib": 16384, "scope": "generative_protein_design"},
        "cpu_threads": 4,
        "memory_mib": 32768,
        "wall_seconds": 900,
    },
    "method_card": {
        "family": "protein_design",
        "mechanism": "gpu_ligandmpnn_and_proteinmpnn_sequence_design",
        "applicable_domain": {"inputs": ["pdb", "mmcif", "protein", "binder", "mpnn", "proteinmpnn", "ligandmpnn", "enzyme", "antibody"]},
    },
    "input_slots": {
        "structure": {"object_type": "bio.structure/1"},
    },
    "reusable": True,
}


def _harness_root() -> Path:
    return Path(os.environ["GX_HARNESS_ROOT"]).resolve() if os.environ.get("GX_HARNESS_ROOT") else Path(__file__).resolve().parents[3]


def _parse_res_set(spec: str) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for tok in re.split(r"[,;\s]+", spec.strip()):
        if not tok:
            continue
        if ":" in tok:
            ch, pos = tok.split(":", 1)
            out.add((ch.strip(), pos.strip()))
        else:
            m = re.match(r"^([A-Za-z])(-?\d+[A-Za-z]?)$", tok)
            if m:
                out.add((m.group(1), m.group(2)))
    return out


def _chains_from_seq(seq_ints: list[int], chain_letters: list[str], int_to_aa: dict[int, str]) -> list[dict[str, str]]:
    chains: list[dict[str, str]] = []
    cur_ch: str | None = None
    buf: list[str] = []
    for si, ch in zip(seq_ints, chain_letters):
        if cur_ch is not None and ch != cur_ch:
            chains.append({"id": cur_ch, "seq": "".join(buf), "type": "protein"})
            buf = []
        cur_ch = ch
        buf.append(int_to_aa.get(int(si), "X"))
    if cur_ch is not None and buf:
        chains.append({"id": cur_ch, "seq": "".join(buf), "type": "protein"})
    return chains


def _format_seq_by_chain(seq_ints: list[int], chain_letters: list[str], int_to_aa: dict[int, str]) -> str:
    return ":".join(c["seq"] for c in _chains_from_seq(seq_ints, chain_letters, int_to_aa))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--backend", default="ligandmpnn", choices=("ligandmpnn", "proteinmpnn", "solublempnn"))
    ap.add_argument("--chains-to-design", default="")
    ap.add_argument("--design-residues", default="")
    ap.add_argument("--fixed-residues", default="")
    ap.add_argument("--n-designs", type=int, default=8)
    ap.add_argument("--temperature", type=float, default=0.1)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    import torch
    from _mpnn_gemmi import INT_TO_AA, featurize_mpnn, load_mpnn_model, parse_structure_for_mpnn

    t0 = time.monotonic()
    args.out.mkdir(parents=True, exist_ok=True)
    device = "cuda" if torch.cuda.is_available() else "cpu"
    torch.manual_seed(int(args.seed))
    if device == "cuda":
        torch.cuda.manual_seed_all(int(args.seed))

    hroot = _harness_root()
    mpnn_dir = hroot / "var/science-code/ligandmpnn"
    ckpt_map = {
        "ligandmpnn": ("ligand_mpnn", mpnn_dir / "model_params/ligandmpnn_v_32_020_25.pt"),
        "proteinmpnn": ("protein_mpnn", mpnn_dir / "model_params/proteinmpnn_v_48_020.pt"),
        "solublempnn": ("soluble_mpnn", mpnn_dir / "model_params/solublempnn_v_48_020.pt"),
    }
    mtype, ckpt = ckpt_map[args.backend]

    pdict = parse_structure_for_mpnn(args.structure, device=device)
    model, atom_ctx = load_mpnn_model(mpnn_dir, ckpt, model_type=mtype, device=device)

    L = int(pdict["S"].shape[0])
    r_orig = pdict["R_idx"].cpu().tolist()
    c_letters = pdict["chain_letters"]
    icodes = pdict["icodes"]
    res_keys = [(c_letters[i], f"{int(r_orig[i])}{icodes[i]}") for i in range(L)]

    design_set = _parse_res_set(args.design_residues)
    fixed_set = _parse_res_set(args.fixed_residues)
    chains_set = {t.strip() for t in re.split(r"[,;\s]+", args.chains_to_design.strip()) if t.strip()}

    cm = []
    for i, rk in enumerate(res_keys):
        if design_set:
            flag = 1.0 if rk in design_set else 0.0
        elif chains_set:
            flag = 1.0 if (rk[0] in chains_set and rk not in fixed_set) else 0.0
        else:
            flag = 0.0 if rk in fixed_set else 1.0
        cm.append(flag)
    chain_mask = torch.tensor(cm, dtype=torch.float32, device=device)
    n_designed = int(chain_mask.sum().item())
    if n_designed == 0:
        raise ValueError("Zero residues selected for design; check --chains-to-design / --design-residues / --fixed-residues")

    fdict = featurize_mpnn(pdict, chain_mask=chain_mask, model_type=mtype, atom_context_num=atom_ctx)
    n_des = max(1, int(args.n_designs))
    fdict["batch_size"] = n_des
    fdict["temperature"] = float(args.temperature)
    fdict["bias"] = torch.zeros((1, L, 21), dtype=torch.float32, device=device)
    fdict["randn"] = torch.randn((n_des, L), dtype=torch.float32, device=device)
    fdict["symmetry_residues"] = [[]]
    fdict["symmetry_weights"] = [[]]

    # Sample `n_des` sequences in parallel on H800 GPU (different decoding order per batch chunk if needed)
    wt_S = pdict["S"].cpu().tolist()
    designed_idx = [i for i, v in enumerate(cm) if v > 0.5]
    rows: list[dict[str, Any]] = []
    batch_items: list[dict[str, Any]] = []
    fasta_lines: list[str] = []
    with torch.inference_mode():
        out_d = model.sample(fdict)
        S_samp = out_d["S"].cpu().tolist()
        lp_samp = out_d["log_probs"].cpu()

    for b in range(n_des):
        seq_b = S_samp[b]
        n_match = sum(1 for i in designed_idx if seq_b[i] == wt_S[i])
        rec = n_match / max(1, len(designed_idx))
        mean_lp = sum(float(lp_samp[b, i, seq_b[i]].item()) for i in designed_idx) / max(1, len(designed_idx))
        conf = math.exp(mean_lp)
        chain_objs = _chains_from_seq(seq_b, c_letters, INT_TO_AA)
        seq_str = ":".join(c["seq"] for c in chain_objs)
        muts = [f"{c_letters[i]}:{INT_TO_AA[wt_S[i]]}{r_orig[i]}{icodes[i]}{INT_TO_AA[seq_b[i]]}" for i in designed_idx if seq_b[i] != wt_S[i]]
        did = f"design_{b + 1:03d}"
        mut_str = "+".join(muts) if muts else "WT"
        rows.append({
            "design_id": did,
            "overall_confidence": round(conf, 4),
            "seq_recovery": round(rec, 4),
            "n_designed_positions": n_designed,
            "n_mutations": len(muts),
            "mutations": mut_str,
            "sequence": seq_str,
        })
        batch_items.append({
            "item_id": did,
            "chains": chain_objs,
            "mutations": mut_str,
            "metrics": {
                "overall_confidence": round(conf, 4),
                "seq_recovery": round(rec, 4),
                "n_mutations": len(muts),
            },
        })
        fasta_lines.append(f">{did} confidence={conf:.4f} seq_rec={rec:.4f} muts={mut_str}\n{seq_str}\n")

    elapsed = round(time.monotonic() - t0, 2)
    (args.out / "designs.fasta").write_text("".join(fasta_lines), encoding="utf-8")
    (args.out / "designs_batch.json").write_text(
        json.dumps({"schema": "gx.batch/1", "producer": "bio-design@1", "items": batch_items}, indent=2) + "\n",
        encoding="utf-8",
    )
    with (args.out / "design_table.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["design_id", "overall_confidence", "seq_recovery", "n_designed_positions", "n_mutations", "mutations", "sequence"])
        w.writeheader()
        w.writerows(rows)

    summary = {
        "schema": "bio.design_summary/1",
        "method": "bio-design@1",
        "backend": args.backend,
        "device": device,
        "n_designed_positions": n_designed,
        "gx_metrics": {
            "n_designs": len(rows),
            "mean_confidence": round(sum(r["overall_confidence"] for r in rows) / len(rows), 4),
            "mean_recovery": round(sum(r["seq_recovery"] for r in rows) / len(rows), 4),
            "gpu_used": device == "cuda",
            "elapsed_s": elapsed,
        },
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
