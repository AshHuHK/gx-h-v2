#!/usr/bin/env python3
"""Unified ColabDesign / AfCycDesign cyclic macrocycle generator (`colabdesign-macrocycle-design@2`).

Thin plugin shell over PEP 660 `gx_bio_entity` + Gemmi (zero `gx_struct_math`, zero hand-rolled parsers):
  1. Uses `gbe.prepare_target_inputs` and `gbe.prepare_design_target` for Gemmi-native target prep,
     insertion-code preservation, and exact hotspot crosswalk.
  2. Runs ColabDesign 1.1.3 strictly offline inside `colabdesign` using verified AF2 weights with
     cyclic relative-position offset strictly on `[T:, T:]` (zero receptor mutations verified).
  3. Serializes `best-design.cif` and `best-design.pdb` via Gemmi, assesses complex via
     `gbe.assess_complex`, and emits strict Draft 2020-12 `gx.candidate_cohort/4` via
     `gbe.build_cohort_v4` (both CIF and PDB bound to one `evaluation_id`, with `raw_measurements`
     written once on the primary CIF and omitted on the PDB format copy so frozen eval cards count 1=1).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import functools
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import types
from pathlib import Path
from typing import Any

os.environ.setdefault("XLA_PYTHON_CLIENT_PREALLOCATE", "false")
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")
os.environ.setdefault("MPLBACKEND", "Agg")
os.environ.setdefault("NUMPY_MADVISE_HUGEPAGE", "0")

import gemmi
import numpy as np

import gx_bio_entity as gbe

CAPABILITY = "colabdesign-macrocycle-design@2"
ENV_ID = "colabdesign"
AMIDE_AF2_RANGE = (1.15, 1.80)

AF2_WEIGHTS: dict[str, tuple[str, int]] = {
    "params_model_1_ptm.npz": ("5e564f79af5bcd54ccef6e2a6bb0ff01015d01650ebc41d4575e35f0de9ecc84", 373103340),
    "params_model_2_ptm.npz": ("23645d9a82c4af2ed54cd48a7b3c1c2575dc6aa9fe931adb4d7203ca5f0dc398", 373103340),
    "params_model_3_ptm.npz": ("b53a724294cdd46a45d530b306bced8e429ffee74a4f9a2a897551b30966c415", 371746284),
    "params_model_4_ptm.npz": ("07d0e285ad1406ce3d91a2f6633a8ce9ee99155a53d24ee7783f8fd1e89f5d3a", 371746284),
    "params_model_5_ptm.npz": ("2f8d0bd193e7d6e837958ba92acdc3f02b23b61bf841fa043fc076ee0e1996a5", 371746284),
    "params_model_1_multimer_v3.npz": ("611da8fc7478928f68de12e8b226260ef1f4ce62bcc29b008572e52f4f212959", 373043148),
    "params_model_2_multimer_v3.npz": ("51362b0844382ae0f5720c59b81dd13a43eea40fbf9995dd2573bdab88865378", 373043148),
    "params_model_3_multimer_v3.npz": ("46d9bcad288edc7ad5a6362ee8e5f84307a69712e00e6c36b1ef9daf96ebc9ce", 373043148),
    "params_model_4_multimer_v3.npz": ("59bdabd2d69c07fe26b37882d544acbd1b9f89f196828f4220da49e0610b572c", 373043148),
    "params_model_5_multimer_v3.npz": ("917742be5a105d6b80f13f1f13f20459f27ec3fdcd34ea088b359f4502d6177f", 373043148),
}


class Refused(Exception):
    pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _bool(val: str) -> bool:
    low = str(val).strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise Refused(f"Expected boolean string 'true' or 'false', got {val!r}")


def _make_cyclic_offset_matrix(n: int) -> np.ndarray:
    idx = np.arange(n, dtype=np.int32)
    raw = idx[:, None] - idx[None, :]
    half = n // 2
    cyc = np.where(raw > half, raw - n, raw)
    cyc = np.where(cyc < -half, cyc + n, cyc)
    return cyc.astype(np.int32)


def _verify_all_af2_weights(params_dir: Path) -> list[dict[str, Any]]:
    verified = []
    for fname, (exp_sha, exp_bytes) in AF2_WEIGHTS.items():
        fpath = (params_dir / fname).resolve()
        if not fpath.is_file() or fpath.stat().st_size != exp_bytes:
            raise Refused(f"{fname} absent or wrong size at {params_dir / fname}")
        got = _sha256_file(fpath)
        if got != exp_sha:
            raise Refused(f"{fname} SHA-256 mismatch ({got} != {exp_sha})")
        verified.append({"file": fname, "sha256": got, "bytes": exp_bytes})
    return verified


def _install_jax_wraps_shim() -> None:
    import jax
    import jax._src.util as _jax_src_util
    if not hasattr(jax, "util"):
        jax.util = types.SimpleNamespace(wraps=_jax_src_util.wraps)
    elif not hasattr(jax.util, "wraps"):
        try:
            setattr(jax.util, "wraps", _jax_src_util.wraps)
        except (AttributeError, TypeError):
            def _fallback(wrapped, namestr="{fun}", docstr="{doc}", **kwargs):
                return functools.wraps(wrapped)
            jax.util = types.SimpleNamespace(wraps=_fallback)


def _atom37_to_gemmi_files(
    atom_positions: np.ndarray,
    atom_mask: np.ndarray,
    aatype: np.ndarray,
    plddt_01: np.ndarray,
    chain_specs: list[tuple[str, int, int, list[gbe.ResidueDetail] | None]],
    entry_id: str,
    cif_out: Path,
    pdb_out: Path,
) -> None:
    from colabdesign.af.alphafold.common import residue_constants as rc

    st = gemmi.Structure()
    st.name = entry_id
    model = gemmi.Model("1")
    for chain_id, start, end, ref_list in chain_specs:
        ch = gemmi.Chain(chain_id)
        for local_i, global_i in enumerate(range(start, end), start=1):
            aa_idx = int(aatype[global_i])
            aa1 = rc.restypes[aa_idx] if 0 <= aa_idx < len(rc.restypes) else "A"
            comp = rc.restype_1to3.get(aa1, "ALA")
            bfac = float(plddt_01[global_i]) * 100.0
            res = gemmi.Residue()
            res.name = comp
            if ref_list is not None and (local_i - 1) < len(ref_list):
                auth_seq = int(ref_list[local_i - 1].auth_seq_id)
                ins = (ref_list[local_i - 1].ins_code or " ")[:1] or " "
            else:
                auth_seq = local_i
                ins = " "
            res.seqid = gemmi.SeqId(auth_seq, ins)
            res.subchain = chain_id
            for atom_i, atom_name in enumerate(rc.atom_types):
                if float(atom_mask[global_i, atom_i]) <= 0.5:
                    continue
                atom = gemmi.Atom()
                atom.name = atom_name
                atom.element = gemmi.Element(atom_name[0])
                atom.pos = gemmi.Position(
                    float(atom_positions[global_i, atom_i, 0]),
                    float(atom_positions[global_i, atom_i, 1]),
                    float(atom_positions[global_i, atom_i, 2]),
                )
                atom.occ = 1.0
                atom.b_iso = bfac
                res.add_atom(atom)
            ch.add_residue(res)
        model.add_chain(ch)
    st.add_model(model)
    st.setup_entities()
    st.assign_label_seq_id()
    st.make_mmcif_document().write_file(str(cif_out))
    st.write_pdb(str(pdb_out))


def _infer_fmt(path: Path) -> str:
    n = path.name.lower()
    if n.endswith((".cif.gz", ".mmcif.gz")):
        return "cif.gz"
    if n.endswith((".cif", ".mmcif")):
        return "cif"
    if n.endswith(".pdb.gz"):
        return "pdb.gz"
    return "pdb"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--data-dir", required=True, type=Path)
    ap.add_argument("--protocol", required=True, choices=("cyclic_binder_hallucination", "cyclic_monomer_hallucination", "cyclic_fixbb_redesign"))
    ap.add_argument("--design-mode", required=True, choices=("pssm_semigreedy", "3stage"))
    ap.add_argument("--use-multimer", required=True)
    ap.add_argument("--target-chain", default="")
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--ring-length", required=True, type=int)
    ap.add_argument("--hotspots", default="")
    ap.add_argument("--linear-priming-iters", required=True, type=int)
    ap.add_argument("--soft-iters", required=True, type=int)
    ap.add_argument("--temp-iters", required=True, type=int)
    ap.add_argument("--hard-iters", required=True, type=int)
    ap.add_argument("--num-recycles", required=True, type=int)
    ap.add_argument("--num-models", required=True, type=int)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--rm-aa", default="C")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    use_multimer = _bool(args.use_multimer)
    if args.ring_length < 3:
        raise Refused(f"ring_length must be >= 3, got {args.ring_length}")

    verified_weights = _verify_all_af2_weights(args.data_dir / "params")
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise Refused("Target screening decision is not 'permitted'")

    target_spec_sha = _sha256_file(args.target_spec)
    input_structure_sha = _sha256_file(args.structure) if args.structure.is_file() else target_spec_sha
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    t0 = time.monotonic()

    _install_jax_wraps_shim()
    from colabdesign import mk_af_model

    log_buf = io.StringIO()
    receptor_mutation_count = 0
    is_complex = args.protocol == "cyclic_binder_hallucination"
    target_chains: list[str] = []
    out_binder_chain = "B"
    resolved_hotspots: str | None = None
    weight_family = "multimer_v3" if (use_multimer and is_complex) else "ptm"

    with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(log_buf), contextlib.redirect_stderr(log_buf):
        work = Path(tmp)
        bundle = gbe.parse_structure(args.structure) if args.protocol in ("cyclic_binder_hallucination", "cyclic_fixbb_redesign") else None
        poly_by_ch = {p.auth_asym_id: p for p in (bundle.polymers() if bundle is not None else ())}
        orig_receptor_seq = ""
        target_len = 0
        binder_len = args.ring_length

        spec_target_chains = [
            str(e["chain"]).strip() for e in (spec.get("entities") or [])
            if isinstance(e, dict) and e.get("role") in ("target", "receptor") and e.get("chain") in poly_by_ch
        ]

        if args.protocol == "cyclic_binder_hallucination":
            if not poly_by_ch:
                raise Refused(f"Input structure {args.structure.name} contains no canonical protein chains")
            target_chains = (
                [c.strip() for c in args.target_chain.split(",") if c.strip()]
                if args.target_chain.strip()
                else (spec_target_chains or [max(poly_by_ch, key=lambda c: len(poly_by_ch[c].residue_details))])
            )
            for tc in target_chains:
                if tc not in poly_by_ch:
                    raise Refused(f"target_chain {tc!r} absent from structure chains {sorted(poly_by_ch)}")
            hs_inputs = [t.strip() for t in args.hotspots.split(",") if t.strip()] if args.hotspots.strip() else list(spec.get("hotspot_residues") or ())
            prep_t = gbe.prepare_design_target(
                args.structure.read_bytes(),
                fmt=_infer_fmt(args.structure),
                target_chains=target_chains,
                hotspots=hs_inputs,
            )
            pdb_in = work / "target_in.pdb"
            pdb_in.write_text(prep_t["pdb_text"], encoding="utf-8")
            orig_receptor_seq = "".join(prep_t["sequences"][tc] for tc in target_chains)
            resolved_hotspots = ",".join(prep_t["remapped_hotspots"]) or None
            out_binder_chain = next(c for c in "BCDEFGHIJKLMNOPQRSTUVWXYZA" if c not in target_chains)

            if use_multimer:
                model_names = [f"model_{k}_multimer_v3" for k in range(1, min(args.num_models, 5) + 1)]
                weight_family = "multimer_v3"
            else:
                model_names = [f"model_{k}_ptm" for k in range(1, min(args.num_models, 2) + 1)]
                weight_family = "ptm"

            af = mk_af_model(protocol="binder", use_multimer=use_multimer, use_templates=True, initial_guess=False, data_dir=str(args.data_dir), model_names=model_names)
            prep_kw: dict[str, Any] = {
                "pdb_filename": str(pdb_in),
                "chain": ",".join(target_chains),
                "binder_len": binder_len,
                "rm_target": False,
                "rm_target_seq": False,
                "rm_target_sc": False,
            }
            if resolved_hotspots:
                prep_kw["hotspot"] = resolved_hotspots
            af.prep_inputs(**prep_kw)
            target_len = int(af._target_len)

        elif args.protocol == "cyclic_fixbb_redesign":
            if not poly_by_ch:
                raise Refused(f"Input structure {args.structure.name} contains no canonical protein chains")
            if len(poly_by_ch) >= 2:
                is_complex = True
                target_chains = (
                    [c.strip() for c in args.target_chain.split(",") if c.strip()]
                    if args.target_chain.strip()
                    else (spec_target_chains or [max(poly_by_ch, key=lambda c: len(poly_by_ch[c].residue_details))])
                )
                non_t = [c for c in poly_by_ch if c not in target_chains]
                b_ch = args.binder_chain.strip() or (min(non_t, key=lambda c: len(poly_by_ch[c].residue_details)) if non_t else "")
                if not b_ch or b_ch not in poly_by_ch or b_ch in target_chains:
                    raise Refused("cyclic_fixbb_redesign in complex requires binder_chain distinct from target_chains")
                out_binder_chain = b_ch
                binder_len = len(poly_by_ch[b_ch].residue_details)
                prep_t = gbe.prepare_design_target(args.structure.read_bytes(), fmt=_infer_fmt(args.structure), target_chains=target_chains + [b_ch])
                pdb_in = work / "complex_in.pdb"
                pdb_in.write_text(prep_t["pdb_text"], encoding="utf-8")
                orig_receptor_seq = "".join(prep_t["sequences"][tc] for tc in target_chains)
                model_names = (
                    [f"model_{k}_multimer_v3" for k in range(1, min(args.num_models, 5) + 1)]
                    if use_multimer else [f"model_{k}_ptm" for k in range(1, min(args.num_models, 2) + 1)]
                )
                weight_family = "multimer_v3" if use_multimer else "ptm"
                af = mk_af_model(protocol="binder", use_multimer=use_multimer, use_templates=True, data_dir=str(args.data_dir), model_names=model_names)
                af.prep_inputs(
                    pdb_filename=str(pdb_in), chain=",".join(target_chains), binder_chain=b_ch,
                    rm_target=False, rm_target_seq=False, rm_target_sc=False,
                    use_binder_template=True, rm_binder_seq=True, rm_binder_sc=True,
                )
                target_len = int(af._target_len)
            else:
                is_complex = False
                b_ch = args.binder_chain.strip() if args.binder_chain.strip() in poly_by_ch else next(iter(poly_by_ch))
                out_binder_chain = b_ch
                binder_len = len(poly_by_ch[b_ch].residue_details)
                prep_t = gbe.prepare_design_target(args.structure.read_bytes(), fmt=_infer_fmt(args.structure), target_chains=[b_ch])
                pdb_in = work / "monomer_in.pdb"
                pdb_in.write_text(prep_t["pdb_text"], encoding="utf-8")
                model_names = [f"model_{k}_ptm" for k in range(1, min(args.num_models, 5) + 1)]
                weight_family = "ptm"
                af = mk_af_model(protocol="fixbb", use_multimer=False, use_templates=False, data_dir=str(args.data_dir), model_names=model_names)
                af.prep_inputs(pdb_filename=str(pdb_in), chain=b_ch)
                target_len = 0
        else:
            is_complex = False
            out_binder_chain = "A"
            model_names = [f"model_{k}_ptm" for k in range(1, min(args.num_models, 5) + 1)]
            weight_family = "ptm"
            af = mk_af_model(protocol="hallucination", use_multimer=False, use_templates=False, data_dir=str(args.data_dir), model_names=model_names)
            af.prep_inputs(length=binder_len)
            target_len = 0

        res_idx = np.asarray(af._inputs["residue_index"], dtype=np.int32)
        linear_offset = (res_idx[:, None] - res_idx[None, :]).astype(np.int32)
        cyclic_offset = linear_offset.copy()
        cyclic_offset[target_len:, target_len:] = _make_cyclic_offset_matrix(binder_len)

        restart_kw: dict[str, Any] = {"seed": args.seed}
        if args.rm_aa.strip():
            restart_kw["rm_aa"] = args.rm_aa.strip()
        af.restart(**restart_kw)
        eff_models = len(af._model_names)

        if args.linear_priming_iters > 0 and args.protocol in ("cyclic_monomer_hallucination", "cyclic_binder_hallucination"):
            af._inputs["offset"] = linear_offset
            af.design_logits(iters=args.linear_priming_iters, num_recycles=args.num_recycles, num_models=eff_models, ramp_recycles=False, verbose=1)
            af.clear_best()

        af._inputs["offset"] = cyclic_offset
        if args.design_mode == "pssm_semigreedy":
            af.design_pssm_semigreedy(
                soft_iters=args.soft_iters, hard_iters=max(args.hard_iters, 1), tries=8,
                num_recycles=args.num_recycles, num_models=eff_models, ramp_recycles=False, ramp_models=False, verbose=1,
            )
        else:
            if args.soft_iters + args.temp_iters + args.hard_iters <= 0:
                raise Refused("3stage requires soft_iters + temp_iters + hard_iters > 0")
            af.design_3stage(
                soft_iters=args.soft_iters, temp_iters=args.temp_iters, hard_iters=args.hard_iters,
                num_recycles=args.num_recycles, num_models=eff_models, ramp_recycles=False, verbose=1,
            )

        best_aux = af._tmp["best"]["aux"] if ("aux" in af._tmp.get("best", {})) else af.aux
        traj_steps = len(af._tmp.get("log") or [])
        all_aux = best_aux["all"]
        atom_pos = np.asarray(all_aux["atom_positions"][0])
        atom_msk = np.asarray(all_aux["atom_mask"][0])
        aatype_arr = np.asarray(all_aux["aatype"][0])
        plddt_arr = np.asarray(all_aux["plddt"][0], dtype=np.float64)
        pae_mat = np.asarray(best_aux["pae"], dtype=np.float64)

        from colabdesign.af.alphafold.common import residue_constants as rc
        if is_complex:
            out_t_aa = "".join(rc.restypes[int(a)] for a in aatype_arr[:target_len])
            receptor_mutation_count = sum(1 for a, b in zip(orig_receptor_seq, out_t_aa) if a != b) + abs(len(orig_receptor_seq) - len(out_t_aa))
            if receptor_mutation_count != 0:
                raise Refused(f"Receptor immutability violation: {receptor_mutation_count} mutation(s)")
        binder_seq = "".join(rc.restypes[int(a)] for a in aatype_arr[target_len:target_len + binder_len])

        chain_specs: list[tuple[str, int, int, list[gbe.ResidueDetail] | None]] = []
        cursor = 0
        if is_complex:
            for tc in target_chains:
                rlist = list(poly_by_ch[tc].residue_details)
                chain_specs.append((tc, cursor, cursor + len(rlist), rlist))
                cursor += len(rlist)
        chain_specs.append((out_binder_chain, cursor, cursor + binder_len, None))

        best_cif = out / "best-design.cif"
        best_pdb = out / "best-design.pdb"
        _atom37_to_gemmi_files(atom_pos, atom_msk, aatype_arr, plddt_arr, chain_specs, f"cd_mc_{args.seed}", best_cif, best_pdb)
        cif_sha = _sha256_file(best_cif)
        pdb_sha = _sha256_file(best_pdb)

    (out / "upstream-run.log").write_text(log_buf.getvalue(), encoding="utf-8")
    (out / "sequences.fasta").write_text(f">colabdesign_{args.protocol}_seed{args.seed}\n{binder_seq}\n", encoding="utf-8")

    assessed = gbe.assess_complex(
        best_cif,
        target_spec=spec,
        reference_structure_path=args.structure if is_complex else None,
        binder_chains=[out_binder_chain],
        receptor_chains=target_chains if is_complex else [],
        chemistry="head_to_tail_amide",
    )
    closure = dict(assessed["closure"])
    closure["declared_connections"] = int(closure.get("matching_struct_conn_count") or 0)
    bond_dist = closure.get("bond_length_angstrom")
    in_range = bool(bond_dist is not None and AMIDE_AF2_RANGE[0] <= float(bond_dist) <= AMIDE_AF2_RANGE[1])
    clashes = int((assessed["interface"] or {}).get("cross_interface_severe_clashes") or 0)
    binder_inst = next((p for p in assessed["bundle"].polymers() if p.auth_asym_id == out_binder_chain), None)

    binder_mean_plddt = float(np.mean(plddt_arr[target_len:])) * 100.0
    complex_plddt = float(np.mean(plddt_arr)) * 100.0
    ptm_val = float(best_aux["ptm"])
    iptm_val = float(best_aux["i_ptm"]) if is_complex else None
    mean_ipae_a = (
        float(0.5 * (np.mean(pae_mat[:target_len, target_len:]) + np.mean(pae_mat[target_len:, :target_len])))
        if is_complex else None
    )
    canon_key = gbe.canonical_cyclic_key(binder_seq, "head_to_tail_amide", comp_ids=binder_inst.comp_ids if binder_inst else ())
    cohort_id = f"cd-mc-{started:%Y%m%dT%H%M%SZ}"
    member_id = f"cd-mc-seed{args.seed}-000"
    eval_id = "eval-" + hashlib.sha256(f"{CAPABILITY}|{cohort_id}|{canon_key}|{cif_sha}".encode()).hexdigest()[:24]

    rej_reasons: list[str] = []
    if not in_range:
        rej_reasons.append(f"Generated closing C-N={bond_dist} A outside AF2 window {AMIDE_AF2_RANGE}")
    if clashes > 0:
        rej_reasons.append(f"Intra-ring heavy-atom clashes={clashes}")
    geom_v = "PASS" if not rej_reasons else "FAIL"
    ov = "REJECTED" if rej_reasons else "INSUFFICIENT_EVIDENCE"

    raw_measurements: dict[str, float | None] = {
        "closure_bond_length_angstrom": bond_dist,
        "binder_mean_plddt": binder_mean_plddt,
        "complex_plddt": complex_plddt,
        "iptm": iptm_val,
        "ptm": ptm_val,
        "mean_ipae_angstrom": mean_ipae_a,
        "mean_ipae_normalized": (mean_ipae_a / 31.0) if mean_ipae_a is not None else None,
        "intra_ring_clash_count": float(clashes),
        "receptor_mutation_count": float(receptor_mutation_count),
    }
    scores = [
        {"metric": "binder_mean_plddt", "value": binder_mean_plddt, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "iptm", "value": iptm_val, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "mean_ipae_angstrom", "value": mean_ipae_a, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "closure_bond_length_angstrom", "value": bond_dist, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "ptm", "value": ptm_val, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "intra_ring_clash_count", "value": float(clashes), "unit": "1", "capability": CAPABILITY, "higher_is_better": False},
    ]

    cohort = gbe.build_cohort_v4(
        job_id=cohort_id,
        capability=CAPABILITY,
        stage="generation",
        architecture_family="alphafold2",
        stage_role="generation",
        target_id=str(spec.get("target_id") or "macrocycle_target"),
        env_id=ENV_ID,
        chemistry="head_to_tail_amide",
        randomness={"mode": "seeded", "seed": int(args.seed)},
        candidates=[{
            "candidate_id": member_id,
            "sequence": binder_seq,
            "chemistry": "head_to_tail_amide",
            "canonical_entity_key": canon_key,
            "provenance_routes": [{
                "stage": "generation",
                "capability": CAPABILITY,
                "note": f"ColabDesign {args.protocol} mode={args.design_mode} weight_family={weight_family} ring_len={binder_len} seed={args.seed}",
            }],
            "states": [{
                "member_id": member_id,
                "evaluation_id": eval_id,
                "chemistry": "head_to_tail_amide",
                # Both CIF and PDB share one evaluation_id; build_cohort_v4 omits raw_measurements on PDB copy (1=1).
                "files": [
                    {"artifact_ref": "best-design.cif", "format": "mmcif", "sha256": cif_sha},
                    {"artifact_ref": "best-design.pdb", "format": "pdb", "sha256": pdb_sha},
                ],
                "chain_mapping": {"binder_chain": out_binder_chain, "receptor_chains": list(target_chains)},
                "chemical_identity": {
                    "confirmed": True,
                    "comp_ids": list(binder_inst.comp_ids) if binder_inst is not None else [],
                    "member_entity_sha256": assessed["member_entity_sha256"],
                    "input_structure_sha256": input_structure_sha,
                    "target_spec_sha256": target_spec_sha,
                },
                "closure": closure,
                "chirality_verification": assessed["chirality"],
                "verdicts": {
                    "geometry_verdict": geom_v,
                    "overall_verdict": ov,
                    "passed_all": False,
                    "rejection_reasons": rej_reasons,
                    "insufficient_evidence_reasons": (
                        [] if rej_reasons else [
                            "Generation output only: requires covalent bridge, Stage-1 QC, held-out AF2 refold, and >=1 non-AF2 orthogonal refolder"
                        ]
                    ),
                },
                "scores": scores,
                "raw_measurements": raw_measurements,
            }],
        }],
    )
    cohort["produced_by"]["model_identity"].update({
        "model_family": "colabdesign_af2_cyclic",
        "protocol": args.protocol,
        "design_mode": args.design_mode,
        "use_multimer": use_multimer and is_complex,
        "weight_family": weight_family,
        "models_used": ",".join(af._model_names),
        "receptor_mutation_count": receptor_mutation_count,
    })
    cohort["denominators"] = {
        "generated": 1,
        "distinct_entities": 1,
        "evaluated": 1,
        "passed": 0,
        "promotable": 0,
        "rejected": 1 if rej_reasons else 0,
        "insufficient_evidence": 0 if rej_reasons else 1,
    }
    cohort["limitations"] = (
        f"ColabDesign / AfCycDesign cyclic generation ({args.protocol}, weight_family={weight_family}). "
        "Sequences are optimized directly through AF2 gradients; validation requires held-out AF2 weights "
        "plus at least one non-AF2 orthogonal refolder."
    )
    report = {
        "schema": "gx.colabdesign_macrocycle_design/2",
        "capability": CAPABILITY,
        "protocol": args.protocol,
        "design_mode": args.design_mode,
        "weight_family": weight_family,
        "models_used": af._model_names,
        "verified_weights": verified_weights,
        "target_chains": target_chains,
        "binder_chain": out_binder_chain,
        "binder_sequence": binder_seq,
        "canonical_entity_key": canon_key,
        "receptor_mutation_count": receptor_mutation_count,
        "hotspots_resolved": resolved_hotspots,
        "best_design_cif": {"file": "best-design.cif", "sha256": cif_sha},
        "best_design_pdb": {"file": "best-design.pdb", "sha256": pdb_sha},
        "raw_measurements": raw_measurements,
        "trajectory_steps": traj_steps,
        "elapsed_seconds": round(time.monotonic() - t0, 2),
    }
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "design-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "capability": CAPABILITY,
        "weight_family": weight_family,
        "binder_sequence": binder_seq,
        "closure_bond_angstrom": bond_dist,
        "binder_mean_plddt": binder_mean_plddt,
        "iptm": iptm_val,
        "mean_ipae_angstrom": mean_ipae_a,
        "receptor_mutation_count": receptor_mutation_count,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
