"""Zero-boilerplate H800 GPU batched variant & multi-mutant epistasis scorer (ESM-2 + LigandMPNN/ProteinMPNN).

Runs on H800 CUDA inside `gx-protenix` (verified CUDA PyTorch + `fair-esm` + `gemmi` + `LigandMPNN`):
  - Single-item mode: accepts multi-chain/holo PDB/mmCIF (auto-handles Ambler/crystal numbering offsets via Gemmi)
    + raw variant list/CSV, writing `scores.csv` + `summary.json`.
  - Batch-warm mode (`--batch` with `gx.batch/1` JSON or JSONL): loads each ESM-2 / LigandMPNN checkpoint ONCE per job,
    reuses WT chain log-probs and GPU backbone encoder embeddings across all items, derives deterministic `gx.item_seed/1`
    seeds (order-invariant), isolates per-item failures, and emits `items/000000/scores.csv`, combined `scores.csv`,
    `results.jsonl`, and `summary.json`.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

from _batch_utils import derive_item_seed, item_out_dir, parse_batch_manifest, write_batch_outputs

GX_METHOD_SPEC = {
    "id": "bio-score-variants@1",
    "tier": "general",
    "description": "Fast H800 GPU zero-shot variant & multi-mutant epistasis scorer (ESM-2 650M/3B + GPU encoder-cached LigandMPNN complex-vs-monomer binding ddNLL) with single-load batch-warm mode.",
    "env_id": "gx-protenix",
    "inputs": [
        {"role": "structure", "required": False},
        {"role": "fasta", "required": False},
        {"role": "variants", "required": False},
        {"role": "batch", "required": False},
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
        "applicable_domain": {"inputs": ["pdb", "mmcif", "fasta", "variants", "batch", "ppi", "binding", "epistasis", "ddg", "mutant"]},
        "batch": {
            "input_role": "batch",
            "schema": "gx.batch/1",
            "warm_state": "warm_verified",
            "reused_assets": ["esm2_weights", "ligandmpnn_weights", "wt_chain_logprobs", "backbone_encoder"],
        },
    },
    "input_slots": {
        "structure": {"object_type": "bio.structure/1"},
        "fasta": {"object_type": "bio.sequence_fasta/1"},
        "variants": {"object_type": "table"},
        "batch": {"object_type": "gx.batch/1"},
    },
    "reusable": True,
}

_AA20 = "ACDEFGHIKLMNPQRSTVWY"
_MUT_RE = re.compile(r"^(?:(?P<ch>[A-Za-z0-9]+):)?(?P<wt>[A-Z])(?P<pos>-?\d+)(?P<ins>[A-Za-z]?)(?P<mut>[A-Z])$")
_SKEMPI_MUT_RE = re.compile(r"^(?P<wt>[A-Z])(?P<ch>[A-Z])(?P<pos>-?\d+)(?P<ins>[A-Za-z]?)(?P<mut>[A-Z])$")


def _harness_root() -> Path:
    return Path(os.environ["GX_HARNESS_ROOT"]).resolve() if os.environ.get("GX_HARNESS_ROOT") else Path(__file__).resolve().parents[3]


def _science_root(hroot: Path) -> Path:
    if os.environ.get("GX_SCIENCE_ROOT"):
        return Path(os.environ["GX_SCIENCE_ROOT"]).resolve()
    for c in (hroot.parent / "science-root", hroot.parent.parent.parent / "gx" / "science-root"):
        if c.is_dir():
            return c.resolve()
    return hroot.parent / "science-root"


def _parse_variant_entries(raw_items: list[tuple[str, str]]) -> list[tuple[str, list[dict[str, Any]]]]:
    if not raw_items:
        raise ValueError("Provide variants list or --variant-list")
    parsed: list[tuple[str, list[dict[str, Any]]]] = []
    seen_vids: set[str] = set()
    for vid, mstr in raw_items:
        if vid in seen_vids:
            raise ValueError(f"Duplicate variant_id {vid!r} in variant list")
        seen_vids.add(vid)
        if mstr.upper() == "WT":
            parsed.append((vid, []))
            continue
        toks = [t.strip() for t in re.split(r"[+/\s]+", mstr) if t.strip()]
        pts: list[dict[str, Any]] = []
        for t in toks:
            m = _MUT_RE.match(t) or _SKEMPI_MUT_RE.match(t)
            if not m:
                raise ValueError(f"Unrecognized mutation token {t!r} in variant {vid!r}")
            pts.append({"chain": m.group("ch"), "wt": m.group("wt"), "pos": int(m.group("pos")), "ins": m.group("ins") or "", "mut": m.group("mut"), "token": t})
        parsed.append((vid, pts))
    return parsed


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
            if tok.strip():
                raw_items.append((tok.strip(), tok.strip()))
    return _parse_variant_entries(raw_items)


def _parse_fasta_text(raw_text: str) -> dict[str, dict[str, Any]]:
    chains: dict[str, dict[str, Any]] = {}
    cid, buf = None, []
    for ln in raw_text.splitlines():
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
    return chains


def _load_chains_gemmi(structure: Path) -> tuple[dict[str, dict[str, Any]], Any]:
    import gemmi
    st = gemmi.read_structure(str(structure))
    chains: dict[str, dict[str, Any]] = {}
    for ch in st[0]:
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


def _load_esm2_model(ckpt_path: Path, device: str) -> tuple[Any, Any]:
    import esm
    import torch
    if hasattr(torch.serialization, "add_safe_globals"):
        torch.serialization.add_safe_globals([argparse.Namespace])
    model, alphabet = esm.pretrained.load_model_and_alphabet_local(str(ckpt_path))
    return model.to(device).eval(), alphabet


def _score_esm2_loaded(
    model: Any,
    alphabet: Any,
    chains: dict[str, dict[str, Any]],
    variants: list[tuple[str, list[dict[str, Any]]]],
    device: str,
    *,
    lp_cache: dict[str, Any] | None = None,
) -> dict[str, float]:
    import torch
    bc = alphabet.get_batch_converter()
    cache = lp_cache if lp_cache is not None else {}
    needed_chains = sorted({(pt["chain"] or next(iter(chains))) for _, pts in variants for pt in pts})
    with torch.inference_mode():
        for cid in needed_chains:
            if cid not in chains:
                raise ValueError(f"Chain {cid!r} not found in {sorted(chains)}")
            seq = chains[cid]["seq"]
            if not seq or any(ch not in _AA20 and ch != "X" for ch in seq):
                raise ValueError(f"Invalid protein sequence on chain {cid!r}")
            skey = hashlib.sha256(seq.encode("utf-8")).hexdigest()
            if skey not in cache:
                _, _, toks = bc([(cid, seq)])
                logits = model(toks.to(device))["logits"][0, 1 : len(seq) + 1]
                cache[skey] = torch.log_softmax(logits.float(), dim=-1).cpu()

    out: dict[str, float] = {}
    for vid, pts in variants:
        total = 0.0
        for pt in pts:
            cid = pt["chain"] or next(iter(chains))
            cinfo = chains[cid]
            akey = f"{pt['pos']}{pt['ins']}"
            if akey not in cinfo["auth_to_idx"]:
                raise ValueError(f"Mutation {pt['token']!r} author residue {akey!r} not found on chain {cid}")
            idx = cinfo["auth_to_idx"][akey]
            if not (0 <= idx < len(cinfo["seq"])):
                raise ValueError(f"Mutation {pt['token']!r} out of range for chain {cid} (len={len(cinfo['seq'])})")
            if cinfo["seq"][idx] != pt["wt"]:
                raise ValueError(f"WT mismatch on {pt['token']!r}: chain {cid} pos {akey} has {cinfo['seq'][idx]!r}")
            skey = hashlib.sha256(cinfo["seq"].encode("utf-8")).hexdigest()
            lp = cache[skey]
            wt_i, mt_i = alphabet.get_idx(pt["wt"]), alphabet.get_idx(pt["mut"])
            total += float(lp[idx, mt_i] - lp[idx, wt_i])
        out[vid] = round(total, 5)
    return out


def _score_ligandmpnn_loaded(
    model: Any, atom_ctx: int, structure: Path, keep_chains: list[str],
    variants: list[tuple[str, list[dict[str, Any]]]], *, model_type: str, num_orders: int, seed: int,
    device: str, enc_cache: dict[tuple[str, tuple[str, ...], str], dict[str, Any]] | None = None,
    allow_other_chains: bool = False,
) -> dict[str, float]:
    """GPU encoder-cached multi-chain LigandMPNN/ProteinMPNN joint-NLL delta scorer reusing loaded model & backbone encoding."""
    import numpy as np
    import torch
    from _mpnn_gemmi import AA_TO_INT, featurize_mpnn, parse_structure_for_mpnn

    st_sha = hashlib.sha256(structure.read_bytes()).hexdigest()
    ekey = (st_sha, tuple(keep_chains), model_type)
    ecache = enc_cache if enc_cache is not None else {}
    if ekey not in ecache:
        pdict = parse_structure_for_mpnn(structure, keep_chains=keep_chains, device=device)
        chain_mask = torch.ones_like(pdict["mask"], dtype=torch.float32)
        fdict = featurize_mpnn(pdict, chain_mask=chain_mask, model_type=model_type, atom_context_num=atom_ctx)
        L = int(fdict["S"].shape[1])
        r_orig = fdict["R_idx_original"][0].cpu().numpy().tolist()
        c_letters, icodes = pdict["chain_letters"], pdict["icodes"]
        pos_to_flat = {(str(c_letters[i]), f"{int(r_orig[i])}{icodes[i]}"): i for i in range(L)}
        with torch.inference_mode():
            h_V, h_E, E_idx = model.encode(fdict)
        ecache[ekey] = {"fdict": fdict, "L": L, "pos_to_flat": pos_to_flat, "h_V": h_V, "h_E": h_E, "E_idx": E_idx}

    ent = ecache[ekey]
    fdict, L, pos_to_flat, h_V, h_E, E_idx = ent["fdict"], ent["L"], ent["pos_to_flat"], ent["h_V"], ent["h_E"], ent["E_idx"]
    rng = np.random.default_rng(int(seed))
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
                    lp = model.score(fd, use_sequence=True)["log_probs"][0]
                    vals.append(-float((lp[ar_idx, S_tensor[0].long()] * m_mask).sum().item()))
        finally:
            model.encode = orig_enc
        return float(sum(vals) / len(vals))

    keep_set = set(keep_chains)
    wt_S = fdict["S"].clone()
    wt_nll = _joint_nll(wt_S)
    INT_TO_AA = {v: k for k, v in AA_TO_INT.items()}
    scores: dict[str, float] = {}
    for vid, pts in variants:
        rel_pts = []
        for pt in pts:
            cid = pt["chain"] or (keep_chains[0] if len(keep_chains) == 1 else None)
            if cid is None:
                raise ValueError(f"Mutation {pt['token']!r} requires explicit chain ID for multi-chain scoring ({keep_chains})")
            if cid in keep_set:
                rel_pts.append((cid, pt))
            elif not allow_other_chains:
                raise ValueError(f"Mutation {pt['token']!r} targets chain {cid!r} not in scored chains {sorted(keep_set)}")
        if not rel_pts:
            if not allow_other_chains:
                raise ValueError(f"Variant {vid!r} has no mutations in scored chains {sorted(keep_set)}")
            scores[vid] = 0.0
            continue
        mut_S = wt_S.clone()
        for cid, pt in rel_pts:
            fi = pos_to_flat.get((cid, f"{pt['pos']}{pt['ins']}"))
            if fi is None:
                raise ValueError(f"Residue {cid}:{pt['pos']}{pt['ins']} not found in structure for {vid!r}")
            actual_wt = INT_TO_AA.get(int(wt_S[0, fi].item()), "X")
            if actual_wt != pt["wt"]:
                raise ValueError(f"WT mismatch on {pt['token']!r}: structure chain {cid} pos {pt['pos']}{pt['ins']} has {actual_wt!r}")
            mut_S[0, fi] = AA_TO_INT[pt["mut"]]
        scores[vid] = round(_joint_nll(mut_S) - wt_nll, 5)
    return scores


def _score_one_item(
    *,
    chains: dict[str, dict[str, Any]],
    structure: Path | None,
    variants: list[tuple[str, list[dict[str, Any]]]],
    req_models: list[str],
    partner_chains: str,
    num_orders: int,
    seed: int,
    device: str,
    hroot: Path,
    sroot: Path,
    esm_pool: dict[str, tuple[Any, Any, dict[str, Any]]],
    mpnn_pool: dict[str, tuple[Any, int, dict[tuple[str, tuple[str, ...], str], dict[str, Any]]]],
    ckpt_loads: dict[str, int],
) -> dict[str, dict[str, float]]:
    results: dict[str, dict[str, float]] = {}
    esm_ckpts = {
        "esm2_650m": sroot / "GX-harness/models/esm/esm2_t33_650M_UR50D/esm2_t33_650M_UR50D.pt",
        "esm2_3b": sroot / "GX-harness/models/iggm/esm2_t36_3B_UR50D.pt",
    }
    for em in ("esm2_650m", "esm2_3b"):
        if em in req_models:
            if em not in esm_pool:
                m, alp = _load_esm2_model(esm_ckpts[em], device)
                esm_pool[em] = (m, alp, {})
                ckpt_loads[em] = ckpt_loads.get(em, 0) + 1
            m, alp, lpc = esm_pool[em]
            results[f"{em}_llr"] = _score_esm2_loaded(m, alp, chains, variants, device, lp_cache=lpc)

    want_mpnn = [m for m in req_models if m in ("ligandmpnn", "proteinmpnn")]
    if want_mpnn and not (structure and structure.is_file()):
        raise ValueError(f"Requested structure-based model(s) {want_mpnn} require a valid --structure file")
    unknown_models = [m for m in req_models if m not in ("esm2_650m", "esm2_3b", "ligandmpnn", "proteinmpnn")]
    if unknown_models:
        raise ValueError(f"Unsupported model(s) requested: {unknown_models}")
    if want_mpnn and structure and structure.is_file():
        from _mpnn_gemmi import load_mpnn_model
        mpnn_dir = hroot / "var/science-code/ligandmpnn"
        for mreq in want_mpnn:
            use_lig = mreq == "ligandmpnn"
            mtype = "ligand_mpnn" if use_lig else "protein_mpnn"
            ck = mpnn_dir / ("model_params/ligandmpnn_v_32_020_25.pt" if use_lig else "model_params/proteinmpnn_v_48_020.pt")
            prefix = "lmpnn" if use_lig else "pmpnn"
            if mtype not in mpnn_pool:
                mm, actx = load_mpnn_model(mpnn_dir, ck, model_type=mtype, device=device)
                mpnn_pool[mtype] = (mm, actx, {})
                ckpt_loads[mtype] = ckpt_loads.get(mtype, 0) + 1
            mm, actx, ecache = mpnn_pool[mtype]
            if partner_chains.strip() and "_" in partner_chains:
                for vid, pts in variants:
                    for pt in pts:
                        if not pt.get("chain"):
                            raise ValueError(f"Mutation {pt['token']!r} in {vid!r} requires explicit chain ID when partner_chains={partner_chains!r}")
                g1_s, g2_s = partner_chains.strip().split("_", 1)
                g1 = [c for c in list(g1_s) if c in chains]
                g2 = [c for c in list(g2_s) if c in chains]
                both = g1 + [c for c in g2 if c not in g1]
                c_sc = _score_ligandmpnn_loaded(mm, actx, structure, both, variants, model_type=mtype, num_orders=num_orders, seed=seed, device=device, enc_cache=ecache, allow_other_chains=False)
                m1_sc = _score_ligandmpnn_loaded(mm, actx, structure, g1, variants, model_type=mtype, num_orders=num_orders, seed=seed, device=device, enc_cache=ecache, allow_other_chains=True)
                m2_sc = _score_ligandmpnn_loaded(mm, actx, structure, g2, variants, model_type=mtype, num_orders=num_orders, seed=seed, device=device, enc_cache=ecache, allow_other_chains=True)
                results[f"{prefix}_complex_dnll"] = c_sc
                results[f"{prefix}_monomer_dnll"] = {vid: round(m1_sc[vid] + m2_sc[vid], 5) for vid, _ in variants}
                results[f"{prefix}_bind_ddnll"] = {vid: round(c_sc[vid] - (m1_sc[vid] + m2_sc[vid]), 5) for vid, _ in variants}
            else:
                keep = sorted({(pt["chain"] or next(iter(chains))) for _, pts in variants for pt in pts}) or list(chains)[:1]
                results[f"{prefix}_dnll"] = _score_ligandmpnn_loaded(mm, actx, structure, keep, variants, model_type=mtype, num_orders=num_orders, seed=seed, device=device, enc_cache=ecache, allow_other_chains=False)
    if not results:
        raise ValueError(f"No requested models ({req_models}) were applicable to provided inputs (structure={structure is not None})")
    return results


def _run_batch(args: argparse.Namespace, *, base_chains: dict[str, dict[str, Any]], device: str, hroot: Path, sroot: Path) -> None:
    import torch
    t0 = time.monotonic()
    items = parse_batch_manifest(args.batch)
    esm_pool: dict[str, tuple[Any, Any, dict[str, Any]]] = {}
    mpnn_pool: dict[str, tuple[Any, int, dict[tuple[str, tuple[str, ...], str], dict[str, Any]]]] = {}
    ckpt_loads: dict[str, int] = {}
    records: list[dict[str, Any]] = []
    all_score_rows: list[dict[str, Any]] = []
    all_score_cols: set[str] = set()

    for it in items:
        idx, iid = int(it["_index"]), str(it["item_id"])
        idir = item_out_dir(args.out, idx)
        t_it = time.monotonic()
        try:
            it_chains = dict(base_chains)
            if isinstance(it.get("sequences"), dict) and it["sequences"]:
                it_chains = {
                    str(cid): {"seq": str(sq).strip().upper(), "auth_to_idx": {str(i + 1): i for i in range(len(str(sq).strip()))}}
                    for cid, sq in it["sequences"].items()
                }
            elif isinstance(it.get("fasta"), str) and it["fasta"].strip():
                it_chains = _parse_fasta_text(it["fasta"])
            if not it_chains:
                raise ValueError("Item has no sequences/fasta and no job-level --structure/--fasta")
            raw_v: list[tuple[str, str]] = []
            if isinstance(it.get("variants"), list):
                for v in it["variants"]:
                    if isinstance(v, str):
                        raw_v.append((v, v))
                    elif isinstance(v, dict):
                        vid = str(v.get("variant_id") or v.get("id") or "")
                        ms = v.get("mutations") or v.get("mutations_pdb") or vid
                        mstr = "+".join(ms) if isinstance(ms, list) else str(ms)
                        raw_v.append((vid or mstr, mstr))
            if isinstance(it.get("variant_list"), str) and it["variant_list"].strip():
                for tok in re.split(r"[,;\n]+", it["variant_list"].strip()):
                    if tok.strip():
                        raw_v.append((tok.strip(), tok.strip()))
            variants = _parse_variant_entries(raw_v)
            req_models = [m.strip().lower() for m in str(it.get("models") or args.models).split(",") if m.strip()]
            partners = str(it.get("partner_chains") if it.get("partner_chains") is not None else args.partner_chains)
            n_ord = int(it.get("num_orders") or args.num_orders)
            canon_pay = {
                "seqs": {k: v["seq"] for k, v in sorted(it_chains.items())},
                "variants": [vid for vid, _ in variants],
                "models": req_models, "partner_chains": partners, "num_orders": n_ord,
            }
            it_seed = derive_item_seed(args.seed, iid, canon_pay)
            use_struct = args.structure if (args.structure and args.structure.is_file() and not it.get("sequences") and not it.get("fasta")) else None
            res = _score_one_item(
                chains=it_chains, structure=use_struct, variants=variants, req_models=req_models,
                partner_chains=partners, num_orders=n_ord, seed=it_seed, device=device,
                hroot=hroot, sroot=sroot, esm_pool=esm_pool, mpnn_pool=mpnn_pool, ckpt_loads=ckpt_loads,
            )
            sc_cols = sorted(res.keys())
            all_score_cols.update(sc_cols)
            with (idir / "scores.csv").open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["variant_id", "n_mutations", *sc_cols])
                for vid, pts in variants:
                    row_vals = [res[k].get(vid, "") for k in sc_cols]
                    w.writerow([vid, len(pts), *row_vals])
                    all_score_rows.append({"item_id": iid, "variant_id": vid, "n_mutations": len(pts), **{k: res[k].get(vid, "") for k in sc_cols}})
            records.append({
                "item_id": iid, "index": idx, "status": "SUCCEEDED", "seed": it_seed,
                "item_dir": f"items/{idx:06d}", "elapsed_s": round(time.monotonic() - t_it, 3),
                "metrics": {"n_variants": len(variants), "scores": {k: res[k] for k in sc_cols}},
            })
        except Exception as exc:
            records.append({
                "item_id": iid, "index": idx, "status": "FAILED",
                "item_dir": f"items/{idx:06d}", "elapsed_s": round(time.monotonic() - t_it, 3),
                "error": f"{type(exc).__name__}: {exc}",
            })

    esm_pool.clear()
    mpnn_pool.clear()
    if device == "cuda":
        torch.cuda.empty_cache()

    comb_cols = ["item_id", "variant_id", "n_mutations", *sorted(all_score_cols)]
    with (args.out / "scores.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=comb_cols)
        w.writeheader()
        for r in all_score_rows:
            w.writerow({c: r.get(c, "") for c in comb_cols})

    elapsed = round(time.monotonic() - t0, 2)
    summary = write_batch_outputs(
        args.out, method="bio-score-variants@1", protocol="batch_variant_scoring",
        warm_state="warm_verified", records=records,
        extra_summary={
            "device": device, "ckpt_loads": ckpt_loads, "columns": comb_cols,
            "gx_metrics": {"gpu_used": device == "cuda", "elapsed_s": elapsed, "total_ckpt_loads": sum(ckpt_loads.values())},
        },
    )
    if summary["n_succeeded"] == 0:
        raise SystemExit(1)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", type=Path, default=None)
    ap.add_argument("--fasta", type=Path, default=None)
    ap.add_argument("--variants", type=Path, default=None)
    ap.add_argument("--batch", type=Path, default=None)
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

    chains: dict[str, dict[str, Any]] = {}
    if args.structure and args.structure.is_file():
        chains, _ = _load_chains_gemmi(args.structure)
    elif args.fasta and args.fasta.is_file():
        chains = _parse_fasta_text(args.fasta.read_text(encoding="utf-8", errors="replace"))

    if args.batch and args.batch.is_file():
        _run_batch(args, base_chains=chains, device=device, hroot=hroot, sroot=sroot)
        return

    variants = _parse_variant_spec(args.variants, args.variant_list)
    if not chains:
        raise ValueError("Provide --structure or --fasta")
    req_models = [m.strip().lower() for m in args.models.split(",") if m.strip()]
    esm_pool: dict[str, tuple[Any, Any, dict[str, Any]]] = {}
    mpnn_pool: dict[str, tuple[Any, int, dict[tuple[str, tuple[str, ...], str], dict[str, Any]]]] = {}
    ckpt_loads: dict[str, int] = {}
    results = _score_one_item(
        chains=chains, structure=args.structure, variants=variants, req_models=req_models,
        partner_chains=args.partner_chains, num_orders=args.num_orders, seed=args.seed,
        device=device, hroot=hroot, sroot=sroot, esm_pool=esm_pool, mpnn_pool=mpnn_pool, ckpt_loads=ckpt_loads,
    )
    esm_pool.clear()
    mpnn_pool.clear()
    if device == "cuda":
        torch.cuda.empty_cache()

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
        "device": device, "models": req_models, "partner_chains": args.partner_chains or None,
        "columns": cols, "ckpt_loads": ckpt_loads,
        "gx_metrics": {"n_variants": len(variants), "n_score_cols": len(results), "gpu_used": device == "cuda", "elapsed_s": elapsed},
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
