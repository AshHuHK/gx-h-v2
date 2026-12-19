#!/usr/bin/env python3
"""Unified AlphaFold 2.3.2 cyclic-offset macrocycle refolder & interface evaluator (`af2-macrocycle-cofold-eval@6`).

Thin plugin shell over PEP 660 `gx_bio_entity` + Gemmi (zero `gx_struct_math`, zero hand-rolled parsers):
  1. Binds structure + TargetSpec via `gbe.parse_structure` & `gbe.select_bound_entities`.
  2. Validates canonical L-AA / head-to-tail chemistry via `gbe.serialize_af2_request` (hard-gates
     D-AA / non-canonical / non-protein cleanly without silent L-AA proxying).
  3. Checks tri-state lineage orthogonality via `gbe.check_orthogonality` and enforces cross-weight
     holdout (`multimer_v3` vs `ptm`) when parent originated from an AF2-family generator.
  4. Prepares receptor template PDB via `gbe.prepare_design_target`, invokes offline ColabDesign
     `mk_af_model` + cyclic relative-position offset strictly on `[T:, T:]` + `af.predict(...)`.
  5. Writes `refolded-complex.cif` via Gemmi, assesses complex via `gbe.assess_complex`, and emits
     strict Draft 2020-12 `gx.candidate_cohort/4` via `gbe.build_cohort_v4`.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import functools
import hashlib
import io
import json
import math
import os
import sys
import tempfile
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

CAPABILITY = "af2-macrocycle-cofold-eval@6"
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


def _load_optional_json(raw: str) -> tuple[dict[str, Any] | None, str | None, str | None]:
    p_str = str(raw or "").strip()
    if not p_str:
        return None, None, None
    p = Path(p_str)
    if not p.is_file():
        return None, None, None
    return json.loads(p.read_text(encoding="utf-8")), _sha256_file(p), p.name


def _make_cyclic_offset_matrix(n: int) -> np.ndarray:
    idx = np.arange(n, dtype=np.int32)
    raw = idx[:, None] - idx[None, :]
    half = n // 2
    cyc = np.where(raw > half, raw - n, raw)
    cyc = np.where(cyc < -half, cyc + n, cyc)
    return cyc.astype(np.int32)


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


def _verify_af2_weights(params_dir: Path, model_names: list[str]) -> list[dict[str, Any]]:
    verified = []
    for mn in model_names:
        fname = f"params_{mn}.npz"
        exp_sha, exp_bytes = AF2_WEIGHTS[fname]
        fpath = (params_dir / fname).resolve()
        if not fpath.is_file() or fpath.stat().st_size != exp_bytes:
            raise Refused(f"{fname} absent or wrong size at {params_dir / fname}")
        got = _sha256_file(fpath)
        if got != exp_sha:
            raise Refused(f"{fname} SHA-256 mismatch")
        verified.append({"file": fname, "sha256": got, "bytes": exp_bytes})
    return verified


def _infer_fmt(path: Path) -> str:
    n = path.name.lower()
    if n.endswith((".cif.gz", ".mmcif.gz")):
        return "cif.gz"
    if n.endswith((".cif", ".mmcif")):
        return "cif"
    if n.endswith(".pdb.gz"):
        return "pdb.gz"
    return "pdb"


def _atom37_to_cif(
    atom_positions: np.ndarray,
    atom_mask: np.ndarray,
    aatype: np.ndarray,
    plddt_01: np.ndarray,
    chain_specs: list[tuple[str, int, int, list[gbe.ResidueDetail] | None]],
    entry_id: str,
    cif_out: Path,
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
                atom.b_iso = float(plddt_01[global_i]) * 100.0
                res.add_atom(atom)
            ch.add_residue(res)
        model.add_chain(ch)
    st.add_model(model)
    st.setup_entities()
    st.assign_label_seq_id()
    st.make_mmcif_document().write_file(str(cif_out))


def _site_metrics(
    cif_path: Path,
    binder_chain: str,
    target_chains: list[str],
    spec: dict[str, Any],
    contact_cutoff: float,
    forb_threshold: float,
) -> dict[str, Any]:
    st = gemmi.read_structure(str(cif_path))
    model = st[0]
    bch = model.find_chain(binder_chain)
    b_pts = np.array([[a.pos.x, a.pos.y, a.pos.z] for r in (bch or ()) for a in r if not a.is_hydrogen()], dtype=np.float64)

    def _measure(refs: list[Any], cutoff: float) -> tuple[int, int, float | None]:
        req, hits, min_d = len(refs), 0, None
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            ch_id = str(ref.get("chain") or (target_chains[0] if target_chains else "")).strip()
            num = ref.get("number", ref.get("residue_number"))
            ch = model.find_chain(ch_id)
            if ch is None or num is None:
                continue
            poly = [r for r in ch if not r.is_water() and gemmi.find_tabulated_residue(r.name).is_amino_acid()]
            match = next((r for r in poly if r.seqid.num == int(num)), None)
            if match is None and 1 <= int(num) <= len(poly):
                match = poly[int(num) - 1]
            if match is None:
                continue
            pts = np.array([[a.pos.x, a.pos.y, a.pos.z] for a in match if not a.is_hydrogen()], dtype=np.float64)
            if b_pts.size == 0 or pts.size == 0:
                continue
            d = float(math.sqrt(float(np.min(np.sum((b_pts[:, None, :] - pts[None, :, :]) ** 2, axis=2)))))
            if math.isfinite(d):
                if min_d is None or d < min_d:
                    min_d = d
                if d <= cutoff:
                    hits += 1
        return req, hits, min_d

    hs_req, hs_hits, _ = _measure(list(spec.get("hotspot_residues") or ()), contact_cutoff)
    fb_req, fb_hits, fb_min = _measure(list(spec.get("forbidden_residues") or ()), forb_threshold)
    return {
        "hotspot_requested": hs_req,
        "hotspot_contacts_count": hs_hits,
        "hotspot_coverage_fraction": (hs_hits / hs_req) if hs_req > 0 else None,
        "forbidden_requested": fb_req,
        "forbidden_hits": fb_hits,
        "min_forbidden_clearance_angstrom": fb_min,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--evaluation-criteria", default="")
    ap.add_argument("--parent-cohort", default="")
    ap.add_argument("--data-dir", required=True, type=Path)
    ap.add_argument("--mode", default="auto", choices=("auto", "monomer", "complex"))
    ap.add_argument("--weight-profile", default="auto")
    ap.add_argument("--cyclic", default="inherit")
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--parent-member-id", default="")
    ap.add_argument("--num-models", type=int, default=2)
    ap.add_argument("--num-recycles", type=int, default=3)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--strict-holdout", default="true")
    ap.add_argument("--circular-shift-check", default="false")
    ap.add_argument("--hotspot-contact-cutoff", type=float, default=4.0)
    ap.add_argument("--forbidden-clearance-angstrom", type=float, default=-1.0)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    cohort_id = f"af2-mc-{started:%Y%m%dT%H%M%SZ}-s{args.seed}"

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise Refused("Target screening decision is not 'permitted'")

    ec_doc, ec_sha, _ = _load_optional_json(args.evaluation_criteria)
    if ec_doc is None and isinstance(spec.get("evaluation_criteria"), dict):
        ec_doc = spec["evaluation_criteria"]
    parent_doc, parent_sha, parent_name = _load_optional_json(args.parent_cohort)
    parent_lineage: list[dict[str, Any]] = []
    upstream_weight_family = None
    if isinstance(parent_doc, dict):
        if isinstance(parent_doc.get("lineage_chain"), list):
            parent_lineage = [dict(x) for x in parent_doc["lineage_chain"] if isinstance(x, dict)]
        upstream_weight_family = ((parent_doc.get("produced_by") or {}).get("model_identity") or {}).get("weight_family")

    input_structure_sha = _sha256_file(args.structure)
    target_spec_sha = _sha256_file(args.target_spec)
    bundle = gbe.parse_structure(args.structure)
    polys = bundle.polymers()
    if not polys:
        raise Refused(f"No polymer chains parsed in {args.structure.name}")
    poly_by_ch = {p.auth_asym_id: p for p in polys}

    spec_targets = [
        str(e["chain"]).strip() for e in (spec.get("entities") or [])
        if isinstance(e, dict) and e.get("role") in ("target", "receptor", "scaffold")
        and str(e["chain"]).strip() in poly_by_ch
    ]
    if args.binder_chain.strip():
        binder_chain = args.binder_chain.strip()
    else:
        non_t = [p for p in polys if p.auth_asym_id not in spec_targets]
        binder_chain = min(non_t or polys, key=lambda p: len(p.residue_details)).auth_asym_id
    target_chains = [] if args.mode == "monomer" else [c for c in (spec_targets or [p.auth_asym_id for p in polys if p.auth_asym_id != binder_chain]) if c != binder_chain]
    eff_mode = "complex" if target_chains else "monomer"

    cfg = gbe.extract_chemistry_and_thresholds(spec, ec_doc)
    chemistry = cfg["chemistry"]
    cyclic_enforced = (chemistry != "linear") if args.cyclic == "inherit" else (args.cyclic == "true")
    link_spec = gbe.CovalentLinkSpec(chemistry="head_to_tail_amide") if (cyclic_enforced and chemistry == "head_to_tail_amide") else cfg["link_spec"]

    sel = gbe.select_bound_entities(bundle, binder_chains=[binder_chain], target_chains=target_chains)
    af2_req, skip_reason = gbe.serialize_af2_request(
        sel,
        name=cohort_id,
        covalent_links={binder_chain: link_spec} if link_spec is not None else None,
    )
    if af2_req is None:
        raise Refused(f"AF2-cyclic cannot model input natively ({skip_reason}); route to Protenix / Boltz-2 / AF3")

    ortho = gbe.check_orthogonality(parent_lineage, evaluator_family="alphafold2")
    upstream_is_af2 = ortho.get("is_cross_architecture_orthogonal") is False
    strict_holdout = args.strict_holdout.strip().lower() == "true"

    wp = args.weight_profile
    if wp == "auto":
        if eff_mode == "monomer":
            wp = "monomer_ptm_5model"
        elif upstream_is_af2 and upstream_weight_family == "multimer_v3":
            wp = "complex_ptm_template_holdout"
        else:
            wp = "complex_multimer_default"

    if wp == "complex_multimer_default":
        use_multimer, weight_family = True, "multimer_v3"
        model_names = [f"model_{k}_multimer_v3" for k in range(1, min(args.num_models, 5) + 1)]
    elif wp == "complex_ptm_template_holdout":
        use_multimer, weight_family = False, "ptm"
        model_names = [f"model_{k}_ptm" for k in range(1, min(args.num_models, 2) + 1)]
    else:
        use_multimer, weight_family = False, "ptm"
        model_names = [f"model_{k}_ptm" for k in range(1, min(args.num_models, 5) + 1)]

    if upstream_is_af2 and upstream_weight_family == weight_family and strict_holdout:
        raise Refused(
            f"Anti-circular-validation holdout violation: parent used AF2 weight_family={weight_family!r}; "
            "switch weight_profile to cross-weight holdout or 'auto'"
        )

    verified_weights = _verify_af2_weights(args.data_dir / "params", model_names)
    apply_cyclic_offset = bool(cyclic_enforced and chemistry == "head_to_tail_amide")
    binder_inst = poly_by_ch[binder_chain]
    binder_seq = binder_inst.sequence
    binder_len = len(binder_seq)

    _install_jax_wraps_shim()
    from colabdesign import mk_af_model

    log_buf = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(log_buf), contextlib.redirect_stderr(log_buf):
        work = Path(tmp)
        if eff_mode == "complex":
            prep_t = gbe.prepare_design_target(args.structure.read_bytes(), fmt=_infer_fmt(args.structure), target_chains=target_chains)
            target_pdb = work / "target_only.pdb"
            target_pdb.write_text(prep_t["pdb_text"], encoding="utf-8")
            af = mk_af_model(protocol="binder", use_multimer=use_multimer, use_templates=True, initial_guess=False, data_dir=str(args.data_dir), model_names=model_names)
            af.prep_inputs(
                pdb_filename=str(target_pdb), chain=",".join(target_chains), binder_len=binder_len,
                rm_target=False, rm_target_seq=False, rm_target_sc=False,
                rm_binder=True, rm_binder_seq=True, rm_binder_sc=True,
            )
            target_len = int(af._target_len)
        else:
            af = mk_af_model(protocol="hallucination", use_multimer=False, use_templates=False, data_dir=str(args.data_dir), model_names=model_names)
            af.prep_inputs(length=binder_len)
            target_len = 0

        res_idx = np.asarray(af._inputs["residue_index"], dtype=np.int32)
        offset_mat = (res_idx[:, None] - res_idx[None, :]).astype(np.int32)
        if apply_cyclic_offset:
            offset_mat[target_len:, target_len:] = _make_cyclic_offset_matrix(binder_len)
        af._inputs["offset"] = offset_mat

        aux = af.predict(
            seq=binder_seq,
            num_models=len(af._model_names),
            num_recycles=args.num_recycles,
            sample_models=False,
            dropout=False,
            hard=True,
            soft=False,
            seed=args.seed,
            return_aux=True,
        )
        all_aux = aux["all"]
        # Pick highest-pLDDT model across ensemble
        model_plddts = [float(np.mean(np.asarray(all_aux["plddt"][k])[target_len:])) for k in range(len(af._model_names))]
        best_k = int(np.argmax(model_plddts))
        atom_pos = np.asarray(all_aux["atom_positions"][best_k])
        atom_msk = np.asarray(all_aux["atom_mask"][best_k])
        aatype_arr = np.asarray(all_aux["aatype"][best_k])
        plddt_arr = np.asarray(all_aux["plddt"][best_k], dtype=np.float64)
        pae_mat = np.asarray(all_aux["pae"][best_k], dtype=np.float64)
        ptm_val = float(all_aux["ptm"][best_k])
        iptm_val = float(all_aux["i_ptm"][best_k]) if eff_mode == "complex" and "i_ptm" in all_aux else None

        chain_specs: list[tuple[str, int, int, list[gbe.ResidueDetail] | None]] = []
        cursor = 0
        for tc in target_chains:
            rlist = list(poly_by_ch[tc].residue_details)
            chain_specs.append((tc, cursor, cursor + len(rlist), rlist))
            cursor += len(rlist)
        chain_specs.append((binder_chain, cursor, cursor + binder_len, None))

        refolded_cif = out / "refolded-complex.cif"
        _atom37_to_cif(atom_pos, atom_msk, aatype_arr, plddt_arr, chain_specs, f"af2_mc_{args.seed}", refolded_cif)
        structures_dir = out / "structures"
        structures_dir.mkdir(parents=True, exist_ok=True)
        for mk in range(len(af._model_names)):
            _atom37_to_cif(
                np.asarray(all_aux["atom_positions"][mk]),
                np.asarray(all_aux["atom_mask"][mk]),
                np.asarray(all_aux["aatype"][mk]),
                np.asarray(all_aux["plddt"][mk], dtype=np.float64),
                chain_specs,
                f"af2_mc_m{mk}",
                structures_dir / f"model_{mk}.cif",
            )

    (out / "upstream-run.log").write_text(log_buf.getvalue(), encoding="utf-8")
    refolded_sha = _sha256_file(refolded_cif)

    assessed = gbe.assess_complex(
        refolded_cif,
        target_spec=spec,
        evaluation_criteria=ec_doc,
        reference_structure_path=args.structure,
        binder_chains=[binder_chain],
        receptor_chains=target_chains,
        chemistry=chemistry,
    )
    closure = dict(assessed["closure"])
    closure["declared_connections"] = int(closure.get("matching_struct_conn_count") or 0)
    bond_dist = closure.get("bond_length_angstrom")
    closed_ok = bool(bond_dist is not None and AMIDE_AF2_RANGE[0] <= float(bond_dist) <= AMIDE_AF2_RANGE[1]) if apply_cyclic_offset else True
    rmsd_info = assessed.get("rmsd") or {}
    binder_rmsd = rmsd_info.get("ligand_ca_rmsd_self_aligned_A")
    pose_rmsd = rmsd_info.get("ligand_ca_rmsd_receptor_aligned_A")
    clashes = int((assessed["interface"] or {}).get("cross_interface_severe_clashes") or 0)

    binder_mean_plddt = float(np.mean(plddt_arr[target_len:])) * 100.0
    complex_plddt = float(np.mean(plddt_arr)) * 100.0
    mean_ipae_a = (
        float(0.5 * (np.mean(pae_mat[:target_len, target_len:]) + np.mean(pae_mat[target_len:, :target_len])))
        if eff_mode == "complex" else None
    )
    forb_thr = float(args.forbidden_clearance_angstrom if args.forbidden_clearance_angstrom > 0 else (spec.get("forbidden_clearance_angstrom") or 4.0))
    site_m = _site_metrics(refolded_cif, binder_chain, target_chains, spec, args.hotspot_contact_cutoff, forb_thr)

    rej_reasons: list[str] = []
    insuff_reasons: list[str] = []
    if apply_cyclic_offset and not closed_ok:
        rej_reasons.append(f"Post-refold C-N bond {bond_dist} A outside {AMIDE_AF2_RANGE}")
    if site_m["forbidden_hits"] > 0:
        rej_reasons.append(f"Forbidden clearance violated (min={site_m['min_forbidden_clearance_angstrom']} A < {forb_thr} A)")
    if upstream_is_af2:
        insuff_reasons.append("Parent originated from AF2 family; non-AF2 orthogonal refolder required before PROMOTABLE")

    ov = "REJECTED" if rej_reasons else ("INSUFFICIENT_EVIDENCE" if insuff_reasons else "PROMOTABLE")
    cid = args.parent_member_id.strip() or "af2-mc-000"
    eval_id = "eval-" + hashlib.sha256(f"{CAPABILITY}|{cohort_id}|{cid}|{input_structure_sha}|{refolded_sha}".encode()).hexdigest()[:24]

    scores = [
        {"metric": "post_refold_closed", "value": 1.0 if closed_ok else 0.0, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "binder_backbone_rmsd_angstrom", "value": binder_rmsd, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "binder_mean_plddt", "value": binder_mean_plddt, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "iptm", "value": iptm_val, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "mean_ipae_angstrom", "value": mean_ipae_a, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "hotspot_coverage_fraction", "value": site_m["hotspot_coverage_fraction"], "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "post_refold_min_forbidden_clearance_angstrom", "value": site_m["min_forbidden_clearance_angstrom"], "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "complex_binder_pose_rmsd_angstrom", "value": pose_rmsd, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
        {"metric": "complex_plddt", "value": complex_plddt, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "ptm", "value": ptm_val, "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "hotspot_contacts_count", "value": float(site_m["hotspot_contacts_count"]), "unit": "1", "capability": CAPABILITY, "higher_is_better": True},
        {"metric": "intra_ring_clash_count", "value": float(clashes), "unit": "1", "capability": CAPABILITY, "higher_is_better": False},
    ]

    cohort = gbe.build_cohort_v4(
        job_id=cohort_id,
        capability=CAPABILITY,
        stage="refolding",
        architecture_family="alphafold2",
        stage_role="stage2",
        target_id=str(spec.get("target_id") or args.structure.stem),
        env_id=ENV_ID,
        chemistry=chemistry,
        randomness={"mode": "seeded", "seed": int(args.seed)},
        parent_lineage_chain=parent_lineage,
        candidates=[{
            "candidate_id": cid,
            "sequence": binder_seq,
            "chemistry": chemistry,
            "canonical_entity_key": assessed["canonical_key"],
            "states": [{
                "member_id": cid,
                "evaluation_id": eval_id,
                "chemistry": chemistry,
                "files": [{"artifact_ref": "refolded-complex.cif", "format": "mmcif", "sha256": refolded_sha}],
                "chain_mapping": {"binder_chain": binder_chain, "receptor_chains": list(target_chains)},
                "chemical_identity": {
                    "confirmed": True,
                    "comp_ids": list(binder_inst.comp_ids),
                    "member_entity_sha256": assessed["member_entity_sha256"],
                    "input_structure_sha256": input_structure_sha,
                    "target_spec_sha256": target_spec_sha,
                },
                "closure": closure,
                "chirality_verification": assessed["chirality"],
                "verdicts": {
                    "geometry_verdict": "PASS" if closed_ok else "FAIL",
                    "overall_verdict": ov,
                    "passed_all": ov == "PROMOTABLE",
                    "rejection_reasons": rej_reasons,
                    "insufficient_evidence_reasons": insuff_reasons,
                    "orthogonality": ortho,
                },
                "scores": scores,
                "raw_measurements": {
                    "closure_bond_length_angstrom": bond_dist,
                    "binder_backbone_rmsd_angstrom": binder_rmsd,
                    "complex_binder_pose_rmsd_angstrom": pose_rmsd,
                    "binder_mean_plddt": binder_mean_plddt,
                    "complex_plddt": complex_plddt,
                    "iptm": iptm_val,
                    "ptm": ptm_val,
                    "mean_ipae_angstrom": mean_ipae_a,
                    "mean_ipae_normalized": (mean_ipae_a / 31.0) if mean_ipae_a is not None else None,
                    "hotspot_coverage_fraction": site_m["hotspot_coverage_fraction"],
                    "min_forbidden_clearance_angstrom": site_m["min_forbidden_clearance_angstrom"],
                    "intra_ring_clash_count": float(clashes),
                    "chemical_identity_confirmed_flag": 1.0,
                    "proxy_substitution_count": 0.0,
                    "orthogonality_non_af2_required_flag": 1.0 if upstream_is_af2 else 0.0,
                },
            }],
        }],
    )
    cohort["produced_by"]["model_identity"].update({
        "weight_profile": wp,
        "weight_family": weight_family,
        "models_used": ",".join(af._model_names),
        "best_model_index": best_k,
    })
    cohort["denominators"] = {
        "generated": 1,
        "distinct_entities": 1,
        "evaluated": 1,
        "passed": 1 if ov == "PROMOTABLE" else 0,
        "promotable": 1 if ov == "PROMOTABLE" else 0,
        "rejected": 1 if ov == "REJECTED" else 0,
        "insufficient_evidence": 1 if ov == "INSUFFICIENT_EVIDENCE" else 0,
        "interface_passed": 1 if (eff_mode == "complex" and ov == "PROMOTABLE") else 0,
    }
    cohort["limitations"] = (
        "Offline AF2 cyclic-offset refolding for canonical L-AA head-to-tail macrocycles. "
        "Non-canonical / D-AA inputs are refused cleanly for routing to Protenix / Boltz-2 / AF3."
    )
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "interface-metrics.json").write_text(json.dumps({
        "schema": "gx.af2_macrocycle_metrics/2",
        "capability": CAPABILITY,
        "mode": eff_mode,
        "weight_profile": wp,
        "weight_family": weight_family,
        "models_used": af._model_names,
        "verified_weights": verified_weights,
        "parent_cohort": parent_name,
        "parent_cohort_sha256": parent_sha,
        "evaluation_criteria_sha256": ec_sha,
        "orthogonality": ortho,
        "closure": closure,
        "rmsd": rmsd_info,
        "site_metrics": site_m,
        "binder_mean_plddt": binder_mean_plddt,
        "iptm": iptm_val,
        "mean_ipae_angstrom": mean_ipae_a,
        "overall_verdict": ov,
    }, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "overall_verdict": ov,
        "weight_family": weight_family,
        "post_refold_closed": closed_ok,
        "closure_bond_angstrom": bond_dist,
        "iptm": iptm_val,
        "binder_mean_plddt": binder_mean_plddt,
        "orthogonality_status": ortho.get("orthogonality_status"),
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
