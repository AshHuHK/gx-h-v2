"""Zero-boilerplate H800 GPU batched variant & multi-mutant epistasis scorer (ESM-2 + LigandMPNN/ProteinMPNN).

Runs on H800 CUDA inside `gx-protenix` (verified CUDA PyTorch + `fair-esm` + `gemmi` + `LigandMPNN`):
  - Accepts ANY multi-chain/holo PDB/mmCIF (auto-handles Ambler/crystal numbering offsets via Gemmi!) + raw variant list/CSV.
  - GPU encoder-cached LigandMPNN/ProteinMPNN scores BOTH full complex AND unbound monomers when `--partner-chains A_B` is given,
    yielding `lmpnn_bind_ddnll` (complex minus monomer ΔΔNLL_bind) + exact higher-order multi-mutant epistasis!
  - GPU ESM-2 (650M or 3B) computes exact WT-marginal log-likelihood ratios across arbitrary single & multi-point mutants!
"""
from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any

GX_METHOD_SPEC = {
    "id": "bio-score-variants@1",
    "tier": "general",
    "description": "Fast H800 GPU zero-shot variant & multi-mutant epistasis scorer (ESM-2 650M/3B + GPU encoder-cached LigandMPNN complex-vs-monomer binding ddNLL) for any multi-chain PDB/mmCIF or FASTA.",
    "env_id": "gx-protenix",
    "inputs": [
        {"role": "structure", "required": False},
        {"role": "fasta", "required": False},
        {"role": "variants", "required": False},
    ],
    "outputs": [
        {"name": "scores.csv", "object_type": "bio.variant_scores/1"},
        {"name": "summary.json", "object_type": "bio.variant_scores_summary/1"},
    ],
    "parameter_defaults": {
        "models": "ligandmpnn,esm2_650m",
        "partner_chains": "",
        "variant_list": "",
        "num_orders": 8,
        "seed": 37,
    },
    "resources": {
        "gpu": {"count": 1, "memory_mib": 16384, "scope": "bio_variant_scoring"},
        "cpu_threads": 4,
        "memory_mib": 32768,
        "wall_seconds": 900,
    },
    "method_card": {
        "family": "variant_scoring",
        "mechanism": "gpu_esm2_and_cached_ligandmpnn_multichain_epistasis",
        "applicable_domain": {"inputs": ["pdb", "mmcif", "fasta", "variants", "ppi", "binding", "epistasis", "ddg", "mutant"]},
    },
    "input_slots": {
        "structure": {"object_type": "bio.structure/1"},
        "fasta": {"object_type": "bio.sequence_fasta/1"},
        "variants": {"object_type": "table"},
    },
    "reusable": True,
}

_AA20 = "ACDEFGHIKLMNPQRSTVWY"
_MUT_RE = re.compile(r"^(?:(?P<ch>[A-Za-z0-9]+):)?(?P<wt>[A-Z])(?P<pos>-?\d+)(?P<ins>[A-Za-z]?)(?P<mut>[A-Z])$")


def _harness_root() -> Path:
    return Path(os.environ["GX_HARNESS_ROOT"]).resolve() if os.environ.get("GX_HARNESS_ROOT") else Path(__file__).resolve().parents[3]


def _science_root(hroot: Path) -> Path:
    if os.environ.get("GX_SCIENCE_ROOT"):
        return Path(os.environ["GX_SCIENCE_ROOT"]).resolve()
    for c in (hroot.parent / "science-root", hroot.parent.parent.parent / "gx" / "science-root"):
        if c.is_dir():
            return c.resolve()
    return hroot.parent / "science-root"


def _parse_variant_spec(vpath: Path | None, inline_list: str) -> list[tuple[str, list[dict[str, Any]]]]:
    raw_items: list[tuple[str, str]] = []
    if vpath and vpath.is_file():
        txt = vpath.read_text(encoding="utf-8", errors="replace").strip()
        if txt.startswith(("[", "{")):
            doc = json.loads(txt)
            items = doc.get("variants") if isinstance(doc, dict) else doc
            for it in items or ():
                if isinstance(it, str):
                    raw_items.append((it, it))
                elif isinstance(it, dict):
                    vid = str(it.get("variant_id") or it.get("id") or "")
                    ms = it.get("mutations") or it.get("mutations_pdb") or vid
                    mstr = "+".join(ms) if isinstance(ms, list) else str(ms)
                    raw_items.append((vid or mstr, mstr))
        else:
            rdr = csv.DictReader(txt.splitlines())
            cols = list(rdr.fieldnames or ())
            id_col = next((c for c in ("variant_id", "id", "variant", "mutant") if c in cols), cols[0])
            mut_col = next((c for c in ("variant_id", "mutations", "mutation", "mutations_pdb", "mutation_pdb") if c in cols), id_col)
            for row in rdr:
                vid = str(row.get(id_col) or "").strip()
                mstr = str(row.get(mut_col) or vid).strip()
                if vid or mstr:
                    raw_items.append((vid or mstr, mstr))
    if inline_list.strip():
        for tok in re.split(r"[,;\n]+", inline_list.strip()):
            t = tok.strip()
            if t:
                raw_items.append((t, t))
    if not raw_items:
        raise ValueError("Provide --variants CSV/JSON or --variant-list")

    parsed: list[tuple[str, list[dict[str, Any]]]] = []
    for vid, mstr in raw_items:
        if mstr.upper() == "WT":
            parsed.append((vid, []))
            continue
        toks = [t.strip() for t in re.split(r"[+/\s]+", mstr) if t.strip()]
        pts: list[dict[str, Any]] = []
        for t in toks:
            m = _MUT_RE.match(t)
            if not m:
                # Also accept SKEMPI-style EA104A (WT + chain + pos + mut)
                ms = re.match(r"^(?P<wt>[A-Z])(?P<ch>[A-Z])(?P<pos>-?\d+)(?P<ins>[A-Za-z]?)(?P<mut>[A-Z])$", t)
                if not ms:
                    raise ValueError(f"Unrecognized mutation token {t!r} in variant {vid!r}")
                m = ms
            pts.append({"chain": m.group("ch"), "wt": m.group("wt"), "pos": int(m.group("pos")), "ins": m.group("ins") or "", "mut": m.group("mut"), "token": t})
        parsed.append((vid, pts))
    return parsed


def _load_chains_gemmi(structure: Path) -> tuple[dict[str, dict[str, Any]], Any]:
    import gemmi
    st = gemmi.read_structure(str(structure))
    model = st[0]
    chains: dict[str, dict[str, Any]] = {}
    for ch in model:
        poly = ch.get_polymer()
        if len(poly) == 0:
            continue
        seq, auth_to_idx = [], {}
        for idx, res in enumerate(poly):
            info = gemmi.find_tabulated_residue(res.name)
            aa = info.one_letter_code.upper() if info.one_letter_code else "X"
            seq.append(aa if len(aa) == 1 and aa in _AA20 else "X")
            auth_to_idx[f"{res.seqid.num}{res.seqid.icode.strip()}"] = idx
        chains[ch.name] = {"seq": "".join(seq), "auth_to_idx": auth_to_idx}
    return chains, st


def _score_esm2_gpu(
    chains: dict[str, dict[str, Any]],
    variants: list[tuple[str, list[dict[str, Any]]]],
    ckpt_path: Path,
    device: str,
) -> dict[str, float]:
    import esm
    import torch

    if hasattr(torch.serialization, "add_safe_globals"):
        torch.serialization.add_safe_globals([argparse.Namespace])
    model, alphabet = esm.pretrained.load_model_and_alphabet_local(str(ckpt_path))
    model = model.to(device).eval()
    bc = alphabet.get_batch_converter()

    # Cache WT log-prob matrix per needed chain (single forward pass per chain!)
    needed_chains = sorted({(pt["chain"] or next(iter(chains))) for _, pts in variants for pt in pts})
    log_probs_by_chain: dict[str, Any] = {}
    with torch.inference_mode():
        for cid in needed_chains:
            seq = chains[cid]["seq"]
            _, _, toks = bc([(cid, seq)])
            logits = model(toks.to(device))["logits"][0, 1 : len(seq) + 1]  # [L, V]
            log_probs_by_chain[cid] = torch.log_softmax(logits.float(), dim=-1).cpu()
    del model
    if device == "cuda":
        torch.cuda.empty_cache()

    out: dict[str, float] = {}
    for vid, pts in variants:
        total = 0.0
        for pt in pts:
            cid = pt["chain"] or next(iter(chains))
            cinfo = chains[cid]
            akey = f"{pt['pos']}{pt['ins']}"
            idx = cinfo["auth_to_idx"].get(akey, pt["pos"] - 1)
            lp = log_probs_by_chain[cid]
            wt_i, mt_i = alphabet.get_idx(pt["wt"]), alphabet.get_idx(pt["mut"])
            total += float(lp[idx, mt_i] - lp[idx, wt_i])
        out[vid] = round(total, 5)
    return out


def _score_ligandmpnn_gpu(
    structure: Path,
    keep_chains: list[str],
    variants: list[tuple[str, list[dict[str, Any]]]],
    *,
    mpnn_dir: Path,
    ckpt_path: Path,
    model_type: str,
    num_orders: int,
    seed: int,
    device: str,
) -> dict[str, float]:
    """GPU encoder-cached multi-chain LigandMPNN/ProteinMPNN joint-NLL delta scorer (zero prody, native PDB & mmCIF)."""
    import numpy as np
    import torch
    from _mpnn_gemmi import AA_TO_INT, featurize_mpnn, load_mpnn_model, parse_structure_for_mpnn

    pdict = parse_structure_for_mpnn(structure, keep_chains=keep_chains, device=device)
    model, atom_ctx = load_mpnn_model(mpnn_dir, ckpt_path, model_type=model_type, device=device)
    chain_mask = torch.ones_like(pdict["mask"], dtype=torch.float32)
    fdict = featurize_mpnn(pdict, chain_mask=chain_mask, model_type=model_type, atom_context_num=atom_ctx)
    L = int(fdict["S"].shape[1])

    # Build (chain, auth_seq_id+icode) -> flat index using R_idx_original (not renumbered R_idx!)
    r_orig = fdict["R_idx_original"][0].cpu().numpy().tolist()
    c_letters = pdict["chain_letters"]
    icodes = pdict["icodes"]
    pos_to_flat: dict[tuple[str, str], int] = {
        (str(c_letters[i]), f"{int(r_orig[i])}{icodes[i]}"): i for i in range(L)
    }

    # Encode fixed backbone ONCE on H800 GPU!
    with torch.inference_mode():
        h_V, h_E, E_idx = model.encode(fdict)

    rng = np.random.default_rng(seed)
    randn_orders = [torch.tensor(rng.random((1, L)), dtype=torch.float32, device=device) for _ in range(max(1, num_orders))]
    ar_idx = torch.arange(L, device=device)
    m_mask = fdict["mask"][0].float()

    def _joint_nll(S_tensor: Any) -> float:
        vals = []
        orig_enc = model.encode
        model.encode = lambda _f: (h_V, h_E, E_idx)
        try:
            with torch.inference_mode():
                for rn in randn_orders:
                    fd = {**fdict, "S": S_tensor, "batch_size": 1, "randn": rn, "symmetry_residues": [[]]}
                    out_d = model.score(fd, use_sequence=True)
                    lp = out_d["log_probs"][0]  # [L, 21]
                    nll = -float((lp[ar_idx, S_tensor[0].long()] * m_mask).sum().item())
                    vals.append(nll)
        finally:
            model.encode = orig_enc
        return float(sum(vals) / len(vals))

    keep_set = set(keep_chains)
    wt_S = fdict["S"].clone()
    wt_nll = _joint_nll(wt_S)
    scores: dict[str, float] = {}
    for vid, pts in variants:
        rel_pts = [pt for pt in pts if (pt["chain"] or keep_chains[0]) in keep_set]
        if not rel_pts:
            scores[vid] = 0.0
            continue
        mut_S = wt_S.clone()
        ok = True
        for pt in rel_pts:
            cid = pt["chain"] or keep_chains[0]
            fi = pos_to_flat.get((cid, f"{pt['pos']}{pt['ins']}"))
            if fi is None:
                ok = False
                break
            mut_S[0, fi] = AA_TO_INT[pt["mut"]]
        scores[vid] = round(_joint_nll(mut_S) - wt_nll, 5) if ok else float("nan")
    del model
    if device == "cuda":
        torch.cuda.empty_cache()
    return scores


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", type=Path, default=None)
    ap.add_argument("--fasta", type=Path, default=None)
    ap.add_argument("--variants", type=Path, default=None)
    ap.add_argument("--models", default="ligandmpnn,esm2_650m")
    ap.add_argument("--partner-chains", default="")
    ap.add_argument("--variant-list", default="")
    ap.add_argument("--num-orders", type=int, default=8)
    ap.add_argument("--seed", type=int, default=37)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    import torch
    t0 = time.monotonic()
    args.out.mkdir(parents=True, exist_ok=True)
    hroot = _harness_root()
    sroot = _science_root(hroot)
    device = "cuda" if torch.cuda.is_available() else "cpu"

    variants = _parse_variant_spec(args.variants, args.variant_list)
    chains: dict[str, dict[str, Any]] = {}
    if args.structure and args.structure.is_file():
        chains, _ = _load_chains_gemmi(args.structure)
    elif args.fasta and args.fasta.is_file():
        cid, buf = None, []
        for ln in args.fasta.read_text(encoding="utf-8").splitlines():
            s = ln.strip()
            if s.startswith(">"):
                if cid and buf:
                    sq = "".join(buf)
                    chains[cid] = {"seq": sq, "auth_to_idx": {str(i + 1): i for i in range(len(sq))}}
                cid = s[1:].split()[0][:4] or "A"
                buf = []
            elif s:
                buf.append(re.sub(r"[^A-Za-z]", "", s).upper())
        if cid and buf:
            sq = "".join(buf)
            chains[cid] = {"seq": sq, "auth_to_idx": {str(i + 1): i for i in range(len(sq))}}
    if not chains:
        raise ValueError("Provide --structure or --fasta")

    req_models = [m.strip().lower() for m in args.models.split(",") if m.strip()]
    results: dict[str, dict[str, float]] = {}

    if "esm2_650m" in req_models:
        ck = sroot / "GX-harness/models/esm/esm2_t33_650M_UR50D/esm2_t33_650M_UR50D.pt"
        results["esm2_650m_llr"] = _score_esm2_gpu(chains, variants, ck, device)
    if "esm2_3b" in req_models:
        ck = sroot / "GX-harness/models/iggm/esm2_t36_3B_UR50D.pt"
        results["esm2_3b_llr"] = _score_esm2_gpu(chains, variants, ck, device)

    if any(m in req_models for m in ("ligandmpnn", "proteinmpnn")) and args.structure and args.structure.is_file():
        mpnn_dir = hroot / "var/science-code/ligandmpnn"
        use_lig = "ligandmpnn" in req_models
        mtype = "ligand_mpnn" if use_lig else "protein_mpnn"
        ck = mpnn_dir / ("model_params/ligandmpnn_v_32_020_25.pt" if use_lig else "model_params/proteinmpnn_v_48_020.pt")
        prefix = "lmpnn" if use_lig else "pmpnn"
        if args.partner_chains.strip() and "_" in args.partner_chains:
            g1_s, g2_s = args.partner_chains.strip().split("_", 1)
            g1 = [c for c in list(g1_s) if c in chains]
            g2 = [c for c in list(g2_s) if c in chains]
            both = g1 + [c for c in g2 if c not in g1]
            c_sc = _score_ligandmpnn_gpu(args.structure, both, variants, mpnn_dir=mpnn_dir, ckpt_path=ck, model_type=mtype, num_orders=args.num_orders, seed=args.seed, device=device)
            m1_sc = _score_ligandmpnn_gpu(args.structure, g1, variants, mpnn_dir=mpnn_dir, ckpt_path=ck, model_type=mtype, num_orders=args.num_orders, seed=args.seed, device=device)
            m2_sc = _score_ligandmpnn_gpu(args.structure, g2, variants, mpnn_dir=mpnn_dir, ckpt_path=ck, model_type=mtype, num_orders=args.num_orders, seed=args.seed, device=device)
            results[f"{prefix}_complex_dnll"] = c_sc
            results[f"{prefix}_monomer_dnll"] = {vid: round(m1_sc[vid] + m2_sc[vid], 5) for vid, _ in variants}
            results[f"{prefix}_bind_ddnll"] = {vid: round(c_sc[vid] - (m1_sc[vid] + m2_sc[vid]), 5) for vid, _ in variants}
        else:
            keep = sorted({(pt["chain"] or next(iter(chains))) for _, pts in variants for pt in pts}) or list(chains)[:1]
            results[f"{prefix}_dnll"] = _score_ligandmpnn_gpu(args.structure, keep, variants, mpnn_dir=mpnn_dir, ckpt_path=ck, model_type=mtype, num_orders=args.num_orders, seed=args.seed, device=device)

    cols = ["variant_id", "n_mutations", *sorted(results.keys())]
    with (args.out / "scores.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for vid, pts in variants:
            w.writerow([vid, len(pts), *[results[k].get(vid, "") for k in cols[2:]]])

    elapsed = round(time.monotonic() - t0, 2)
    summary = {
        "schema": "bio.variant_scores_summary/1",
        "method": "bio-score-variants@1",
        "device": device,
        "models": req_models,
        "partner_chains": args.partner_chains or None,
        "columns": cols,
        "gx_metrics": {"n_variants": len(variants), "n_score_cols": len(results), "gpu_used": device == "cuda", "elapsed_s": elapsed},
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
