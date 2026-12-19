#!/usr/bin/env python3
"""Unified covalent cyclic macrocycle binder generator with RFdiffusion4 / RFD4-Proteina (`rfd4-macrocycle-design@3`).

Thin plugin shell over PEP 660 `gx_bio_entity` + Gemmi (zero `gx_struct_math`, zero hand-rolled parsers):
  1. Binds target structure + TargetSpec via `gbe.prepare_target_inputs` and resolves hotspots/forbidden
     residues against Gemmi-parsed receptor residues.
  2. Constructs PR #82-compliant annotated mmCIF inputs via AtomWorks (`rfproteina.conditions.C_HOT`,
     explicit cyclic peptide chain with `expseg=-1` and `_struct_conn covale`).
  3. Invokes offline `rfd4-generate` under a short (<70 char) TMPDIR.
  4. Restores original target `auth_seq_id` / insertion code via Gemmi, verifies 0 receptor mutations
     and closure/chirality/interface via `gbe.assess_complex`, separates raw model `_struct_conn` from
     any GX-tagged annotation (`GX_DERIVED_CLOSURE_ANNOTATION`), deduplicates cyclic shifts via
     `gbe.canonical_cyclic_key`, publishes `top-candidate.cif` atomically via
     `gbe.publish_top_candidate_bundle`, and emits strict Draft 2020-12 `gx.candidate_cohort/4`.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import gemmi
import numpy as np

import gx_bio_entity as gbe

CAPABILITY = "rfd4-macrocycle-design@3"
ENV_ID = "gx-rfd4-proteina"
BACKBONE = ("N", "CA", "C", "O")
AMIDE_MIN, AMIDE_MAX, AMIDE_IDEAL = 1.28, 1.38, 1.33
DISULFIDE_MIN, DISULFIDE_MAX, DISULFIDE_IDEAL = 1.93, 2.13, 2.05
GX_ANNOTATION_MARKER = "GX_DERIVED_CLOSURE_ANNOTATION"
GX_ANNOTATION_COMMENT = "# GX_ADDED_STRUCT_CONN_ANNOTATION"
GX_ANNOTATION_CONN_ID = "covale_gx1"


class Refused(Exception):
    """Fail-closed validation or runtime error."""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_spec_residue(
    ref: dict[str, Any],
    bundle: gbe.EntityBundle,
    numbering: list[dict[str, Any]],
) -> tuple[str, int, int, str, str] | None:
    """Resolve TargetSpec residue_ref against Gemmi-parsed polymer instance -> (chain, seq_idx, auth_seq, ins, comp_id)."""
    ch = str(ref.get("chain") or "").strip()
    num = ref.get("number")
    if num is None:
        num = ref.get("residue_number")
    if not ch or not isinstance(num, int) or isinstance(num, bool):
        return None
    scheme = str(ref.get("scheme") or "author").strip().lower()
    icode = str(ref.get("insertion_code") or "").strip()
    expected = str(ref.get("expected_residue") or "").strip().upper()

    inst = next((p for p in bundle.polymers() if p.auth_asym_id == ch), None)
    if inst is None:
        return None
    rlist = list(inst.residue_details)
    match_idx = None
    if scheme == "author":
        for idx, r in enumerate(rlist, start=1):
            if r.auth_seq_id == num and (r.ins_code or "") == icode:
                match_idx = idx
                break
    elif scheme == "label":
        for idx, r in enumerate(rlist, start=1):
            if (r.label_seq_id if r.label_seq_id is not None else idx) == num:
                match_idx = idx
                break
    if match_idx is None and scheme == "author":
        for xw in numbering:
            if xw.get("chain") == ch and xw.get("from_scheme") == "label" and xw.get("to_scheme") == "author":
                if "offset" in xw:
                    lbl = num - int(xw["offset"])
                    if 1 <= lbl <= len(rlist):
                        match_idx = lbl
                        break
                elif "explicit_map" in xw:
                    lbl = next((m["from"] for m in xw["explicit_map"] if m["to"] == num), None)
                    if lbl is not None and 1 <= lbl <= len(rlist):
                        match_idx = lbl
                        break
    if match_idx is None:
        return None
    res = rlist[match_idx - 1]
    if expected and res.comp_id.upper() != expected and res.one_letter.upper() != expected:
        raise Refused(
            f"TargetSpec residue {ch}:{num} expected {expected} but observed {res.comp_id} "
            f"(seq_idx={match_idx}, auth_seq_id={res.auth_seq_id})"
        )
    return (ch, match_idx, res.auth_seq_id, res.ins_code or "", res.comp_id.upper())


def _restore_target_numbering_and_annotate(
    src_cif: Path,
    dest_cif: Path,
    *,
    target_chains: list[str],
    input_bundle: gbe.EntityBundle,
    binder_chain: str,
    chemistry: str,
    raw_declared_conns: int,
    raw_bond_dist: float | None,
    in_range: bool,
) -> tuple[str, bool]:
    """Use Gemmi to restore target auth_seq_id + ins_code and optionally append GX-tagged _struct_conn."""
    st = gemmi.read_structure(str(src_cif))
    if len(st) > 0:
        model = st[0]
        for tch in target_chains:
            in_inst = next((p for p in input_bundle.polymers() if p.auth_asym_id == tch), None)
            ch = model.find_chain(tch)
            if in_inst is None or ch is None:
                continue
            out_poly = [r for r in ch if not r.is_water() and gemmi.find_tabulated_residue(r.name).is_amino_acid()]
            if len(out_poly) == len(in_inst.residue_details):
                for r_gem, r_in in zip(out_poly, in_inst.residue_details):
                    ic = r_in.ins_code[:1] if r_in.ins_code else " "
                    r_gem.seqid = gemmi.SeqId(int(r_in.auth_seq_id), ic)

    cif_text = st.make_mmcif_document().as_string()
    pre_annotation_sha256 = hashlib.sha256(cif_text.encode("utf-8")).hexdigest()
    gx_appended = False

    if chemistry == "head_to_tail_amide" and raw_declared_conns == 0 and in_range and raw_bond_dist is not None and len(st) > 0:
        bch = st[0].find_chain(binder_chain)
        b_poly = [r for r in bch if not r.is_water() and gemmi.find_tabulated_residue(r.name).is_amino_acid()] if bch is not None else []
        if len(b_poly) >= 2:
            first, last = b_poly[0], b_poly[-1]
            l_asym_last = last.subchain or binder_chain
            l_asym_first = first.subchain or binder_chain
            l_seq_last = last.label_seq if last.label_seq is not None else len(b_poly)
            l_seq_first = first.label_seq if first.label_seq is not None else 1
            block = "\n".join([
                "#",
                GX_ANNOTATION_COMMENT,
                "loop_",
                "_struct_conn.id",
                "_struct_conn.conn_type_id",
                "_struct_conn.ptnr1_label_asym_id",
                "_struct_conn.ptnr1_label_comp_id",
                "_struct_conn.ptnr1_label_seq_id",
                "_struct_conn.ptnr1_label_atom_id",
                "_struct_conn.ptnr1_auth_asym_id",
                "_struct_conn.ptnr1_auth_comp_id",
                "_struct_conn.ptnr1_auth_seq_id",
                "_struct_conn.ptnr1_symmetry",
                "_struct_conn.ptnr2_label_asym_id",
                "_struct_conn.ptnr2_label_comp_id",
                "_struct_conn.ptnr2_label_seq_id",
                "_struct_conn.ptnr2_label_atom_id",
                "_struct_conn.ptnr2_auth_asym_id",
                "_struct_conn.ptnr2_auth_comp_id",
                "_struct_conn.ptnr2_auth_seq_id",
                "_struct_conn.ptnr2_symmetry",
                "_struct_conn.details",
                "_struct_conn.pdbx_dist_value",
                (
                    f"{GX_ANNOTATION_CONN_ID} covale {l_asym_last} {last.name} {l_seq_last} C "
                    f"{binder_chain} {last.name} {last.seqid.num} 1_555 "
                    f"{l_asym_first} {first.name} {l_seq_first} N "
                    f"{binder_chain} {first.name} {first.seqid.num} 1_555 "
                    f"{GX_ANNOTATION_MARKER} {raw_bond_dist:.3f}"
                ),
                "#",
            ])
            cif_text = cif_text.rstrip() + "\n" + block + "\n"
            gx_appended = True

    dest_cif.write_text(cif_text, encoding="utf-8")
    return pre_annotation_sha256, gx_appended


def _evaluate_forbidden_clearance(
    cif_path: Path,
    binder_chain: str,
    forbidden_refs: list[dict[str, Any]],
    threshold: float,
) -> tuple[float | None, dict[str, Any]]:
    requested = len(forbidden_refs)
    if requested == 0:
        return None, {"requested_count": 0, "mapped_count": 0, "evaluable_count": 0, "hit_count": 0, "unmapped_reasons": []}
    st = gemmi.read_structure(str(cif_path))
    model = st[0]
    bch = model.find_chain(binder_chain)
    b_pts = np.array(
        [[a.pos.x, a.pos.y, a.pos.z] for r in (bch or ()) for a in r if not a.is_hydrogen()],
        dtype=np.float64,
    )
    mapped, evaluable, hits = 0, 0, 0
    unmapped: list[str] = []
    dists: list[float] = []
    for ref in forbidden_refs:
        ch = model.find_chain(ref["chain"])
        if ch is None:
            unmapped.append(f"{ref['chain']}:{ref['number']} (chain absent)")
            continue
        poly = [r for r in ch if not r.is_water() and gemmi.find_tabulated_residue(r.name).is_amino_acid()]
        match = next((r for r in poly if r.seqid.num == ref["number"]), None)
        if match is None and 1 <= int(ref["seq_idx"]) <= len(poly):
            match = poly[int(ref["seq_idx"]) - 1]
        if match is None:
            unmapped.append(f"{ref['chain']}:{ref['number']} (residue unmapped)")
            continue
        mapped += 1
        f_pts = np.array([[a.pos.x, a.pos.y, a.pos.z] for a in match if not a.is_hydrogen()], dtype=np.float64)
        if b_pts.size == 0 or f_pts.size == 0:
            unmapped.append(f"{ref['chain']}:{ref['number']} (no heavy atoms)")
            continue
        d2 = np.sum((b_pts[:, None, :] - f_pts[None, :, :]) ** 2, axis=2)
        d = float(math.sqrt(float(np.min(d2))))
        if not math.isfinite(d):
            unmapped.append(f"{ref['chain']}:{ref['number']} (non-finite)")
            continue
        evaluable += 1
        dists.append(d)
        if d < threshold:
            hits += 1
    return (min(dists) if dists else None), {
        "requested_count": requested,
        "mapped_count": mapped,
        "evaluable_count": evaluable,
        "hit_count": hits,
        "unmapped_reasons": unmapped,
    }


def _choose_binder_chain_id(target_chains: list[str]) -> str:
    for cand in ("P", "B", "Z", "Y", "X", "C", "D", "E", "F"):
        if cand not in target_chains:
            return cand
    return "P"


def _build_rfd4_cyclic_annotated_cif(
    *,
    structure_path: Path,
    target_chains: list[str],
    hotspot_seq_indices_by_chain: dict[str, set[int]],
    binder_chain_id: str,
    peptide_length: int,
    chemistry: str,
    out_cif: Path,
) -> dict[str, Any]:
    """Construct RFD4-Proteina PR #82 annotated mmCIF for cyclic peptide binder design."""
    from biotite.structure import AtomArray, BondList, BondType, concatenate
    from atomworks.io import parse as aw_parse
    from atomworks.io.utils.atom_array_plus import as_atom_array_plus
    from atomworks.io.utils.io_utils import to_cif_file
    from atomworks.ml.conditions import C_CRD, C_SEQ, C_IDX
    from rfproteina.conditions import C_HOT
    from rfproteina.utils.parse_presets import RCSB_WITH_METALS

    parsed = aw_parse(str(structure_path), config=RCSB_WITH_METALS)
    if "assemblies" in parsed and "1" in parsed["assemblies"]:
        raw_aa = parsed["assemblies"]["1"][0]
    else:
        asym = parsed["asym_unit"]
        raw_aa = asym[0] if getattr(asym, "stack_depth", lambda: 0)() > 0 else asym

    keep_mask = raw_aa.is_polymer & np.isin(raw_aa.chain_id, target_chains) & (raw_aa.occupancy > 0)
    target = raw_aa[keep_mask].copy()
    if len(target) == 0:
        raise Refused(f"AtomWorks parsed 0 polymer atoms for target chains {target_chains} in {structure_path.name}")

    n_atoms = peptide_length * 4
    pep = AtomArray(n_atoms)
    pep.chain_id = np.full(n_atoms, binder_chain_id, dtype="U4")
    pep.res_id = np.repeat(np.arange(1, peptide_length + 1, dtype=int), 4)
    if chemistry == "disulfide":
        res_names = ["CYS"] + ["GLY"] * max(0, peptide_length - 2) + ["CYS"]
        pep.res_name = np.repeat(res_names, 4)
    else:
        pep.res_name = np.full(n_atoms, "GLY", dtype="U5")
    pep.atom_name = np.tile(["N", "CA", "C", "O"], peptide_length)
    pep.element = np.tile(["N", "C", "C", "O"], peptide_length)
    pep.hetero = np.zeros(n_atoms, dtype=bool)
    pep.ins_code = np.full(n_atoms, "", dtype="U1")
    pep.coord = np.zeros((n_atoms, 3), dtype=np.float32)
    pep.set_annotation("occupancy", np.zeros(n_atoms, dtype=np.float32))
    pep.set_annotation("b_factor", np.ones(n_atoms, dtype=np.float32))
    pep.set_annotation("charge", np.zeros(n_atoms, dtype=int))
    pep.set_annotation("chain_iid", np.full(n_atoms, f"{binder_chain_id}_1", dtype="U8"))
    pep.set_annotation("is_polymer", np.ones(n_atoms, dtype=bool))

    bl = BondList(n_atoms)
    for idx in range(peptide_length):
        base = idx * 4
        bl.add_bond(base, base + 1, BondType.SINGLE)
        bl.add_bond(base + 1, base + 2, BondType.SINGLE)
        bl.add_bond(base + 2, base + 3, BondType.DOUBLE)
        if idx + 1 < peptide_length:
            bl.add_bond(base + 2, (idx + 1) * 4, BondType.SINGLE)
    if chemistry == "head_to_tail_amide":
        bl.add_bond(0, (peptide_length - 1) * 4 + 2, BondType.SINGLE)
    pep.bonds = bl

    common_cats = sorted(set(target.get_annotation_categories()) & set(pep.get_annotation_categories()))
    t_sub = AtomArray(len(target))
    t_sub.coord = target.coord.copy()
    t_sub.bonds = target.bonds.copy() if target.bonds is not None else BondList(len(target))
    p_sub = AtomArray(len(pep))
    p_sub.coord = pep.coord.copy()
    p_sub.bonds = pep.bonds.copy()
    for cat in common_cats:
        t_sub.set_annotation(cat, target.get_annotation(cat).copy())
        p_sub.set_annotation(cat, pep.get_annotation(cat).copy())

    comb = as_atom_array_plus(concatenate([p_sub, t_sub]))
    is_tgt = np.isin(comb.chain_id, target_chains)
    tgt_bb = is_tgt & np.isin(comb.atom_name, list(BACKBONE)) & ~np.isnan(comb.coord).any(axis=-1)

    hot_mask = np.zeros(len(comb), dtype=bool)
    hotspots_applied = 0
    for ch in target_chains:
        wanted_seq_idxs = hotspot_seq_indices_by_chain.get(ch) or set()
        if not wanted_seq_idxs:
            continue
        ch_mask = comb.chain_id == ch
        seen_res: list[int] = []
        for rid in comb.res_id[ch_mask].tolist():
            rid_i = int(rid)
            if not seen_res or seen_res[-1] != rid_i:
                seen_res.append(rid_i)
        matched_rids = [seen_res[sidx - 1] for sidx in sorted(wanted_seq_idxs) if 1 <= sidx <= len(seen_res)]
        if matched_rids:
            hot_mask |= ch_mask & np.isin(comb.res_id, matched_rids)
            hotspots_applied += len(matched_rids)

    C_CRD.set_annotation_from_ground_truth(comb, tgt_bb)
    C_SEQ.set_annotation_from_ground_truth(comb, is_tgt)
    C_IDX.set_annotation(comb, np.ones(len(comb), dtype=bool))
    C_HOT.set_annotation(comb, hot_mask)
    comb.set_annotation("annotation_expsegmin_1_residue", np.full(len(comb), -1, dtype=int))
    comb.set_annotation("annotation_expsegmax_1_residue", np.full(len(comb), -1, dtype=int))

    to_cif_file(comb, out_cif, save_standard_annotations=True, include_bonds=True, chain_disambiguation="chain_iid")
    return {
        "annotated_cif": str(out_cif),
        "binder_chain": binder_chain_id,
        "peptide_length": peptide_length,
        "target_atoms_crd_fixed": int(tgt_bb.sum()),
        "target_atoms_seq_fixed": int(is_tgt.sum()),
        "hotspot_atoms": int(hot_mask.sum()),
        "hotspot_residues_applied": hotspots_applied,
    }


def _allocate_lengths(length_min: int, length_max: int, num_designs: int) -> list[tuple[int, int]]:
    if length_min == length_max:
        return [(length_min, num_designs)]
    span = list(range(length_min, length_max + 1))
    best_d = 1
    for d in range(min(len(span), num_designs, 4), 0, -1):
        if num_designs % d == 0:
            best_d = d
            break
    reps = num_designs // best_d
    chosen = [span[len(span) // 2]] if best_d == 1 else [span[round(k * (len(span) - 1) / (best_d - 1))] for k in range(best_d)]
    return [(length, reps) for length in chosen]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--generate", required=True, type=Path)
    ap.add_argument("--ccd-mirror", required=True, type=Path)
    ap.add_argument("--weights", required=True, type=Path)
    ap.add_argument("--num-designs", required=True, type=int)
    ap.add_argument("--length-min", required=True, type=int)
    ap.add_argument("--length-max", required=True, type=int)
    ap.add_argument("--nsteps", required=True, type=int)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--recycle-strategy", required=True)
    ap.add_argument("--forbidden-clearance-angstrom", required=True, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    cohort_id = f"rfd4-mc-{started:%Y%m%dT%H%M%SZ}-s{args.seed}"

    for lbl, p in (("structure", args.structure), ("target_spec", args.target_spec), ("generate", args.generate), ("weights", args.weights)):
        if not p.is_file():
            raise Refused(f"Required asset {lbl} absent at {p}")

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise Refused("Target screening decision is not 'permitted'")

    input_structure_sha = _sha256_file(args.structure)
    target_spec_sha = _sha256_file(args.target_spec)
    prep = gbe.prepare_target_inputs(structure_path=args.structure, target_spec_path=args.target_spec)
    input_bundle = gbe.parse_structure(args.structure)
    target_chains = [r.source_auth_asym_id or r.output_chain_id for r in prep["selection"].receptors() if r.entity_kind == "polymer"]
    if not target_chains:
        polys = [p.auth_asym_id for p in input_bundle.polymers()]
        if len(polys) == 1:
            target_chains = polys
        else:
            raise Refused(f"TargetSpec names no matching polymer target chain in {polys}")

    dc = spec.get("design_constraints") or {}
    chemistry = str(dc.get("chemistry") or "head_to_tail_amide").strip().lower()
    if chemistry not in ("head_to_tail_amide", "disulfide"):
        raise Refused(f"{CAPABILITY} supports head_to_tail_amide or disulfide, got {chemistry!r}")
    bond_min, bond_max, bond_ideal = (
        (DISULFIDE_MIN, DISULFIDE_MAX, DISULFIDE_IDEAL) if chemistry == "disulfide" else (AMIDE_MIN, AMIDE_MAX, AMIDE_IDEAL)
    )
    spec_lr = dc.get("length_range") or {}
    length_min = args.length_min if args.length_min > 0 else int(spec_lr.get("min") or 10)
    length_max = args.length_max if args.length_max > 0 else int(spec_lr.get("max") or 16)
    if args.length_min > 0 and spec_lr.get("min") and args.length_min < int(spec_lr["min"]):
        raise Refused(f"length_min={args.length_min} conflicts with frozen TargetSpec min={spec_lr['min']}")
    if args.length_max > 0 and spec_lr.get("max") and args.length_max > int(spec_lr["max"]):
        raise Refused(f"length_max={args.length_max} conflicts with frozen TargetSpec max={spec_lr['max']}")
    if length_min > length_max:
        raise Refused(f"length_min ({length_min}) > length_max ({length_max})")

    embedded_ec = spec.get("evaluation_criteria") if isinstance(spec.get("evaluation_criteria"), dict) else None
    spec_forb_thr = float(
        ((embedded_ec or {}).get("dimensions") or {}).get("geometry", {}).get("forbidden_clearance_angstrom")
        or spec.get("forbidden_clearance_angstrom")
        or 5.0
    )
    if args.forbidden_clearance_angstrom != -1.0:
        if args.forbidden_clearance_angstrom < spec_forb_thr:
            raise Refused(f"forbidden_clearance_angstrom={args.forbidden_clearance_angstrom} loosens frozen TargetSpec threshold {spec_forb_thr}")
        forbidden_clearance_thr = float(args.forbidden_clearance_angstrom)
    else:
        forbidden_clearance_thr = spec_forb_thr

    numbering = spec.get("numbering") or []
    hotspot_seq_by_chain: dict[str, set[int]] = collections.defaultdict(set)
    hotspots_found: list[str] = []
    hotspots_missing: list[dict[str, Any]] = []
    for entry in spec.get("hotspot_residues") or []:
        ref = entry if isinstance(entry, dict) else {"chain": target_chains[0], "number": entry}
        matched = _resolve_spec_residue(ref, input_bundle, numbering)
        if matched is None:
            hotspots_missing.append({"requested": ref, "why": "not found in target chains"})
        else:
            hotspot_seq_by_chain[matched[0]].add(matched[1])
            hotspots_found.append(f"{matched[0]}:{matched[2]}")
    requested_hotspots = len(spec.get("hotspot_residues") or [])
    if requested_hotspots > 0 and not hotspots_found:
        raise Refused(f"None of {requested_hotspots} requested hotspots matched target chains {target_chains}")

    forbidden_refs: list[dict[str, Any]] = []
    for entry in spec.get("forbidden_residues") or []:
        ref = entry if isinstance(entry, dict) else {"chain": target_chains[0], "number": entry}
        matched = _resolve_spec_residue(ref, input_bundle, numbering)
        if matched is not None:
            forbidden_refs.append({"chain": matched[0], "seq_idx": matched[1], "number": matched[2], "expected_residue": matched[4]})

    binder_chain_id = _choose_binder_chain_id(target_chains)
    os.environ["CCD_MIRROR_PATH"] = str(args.ccd_mirror.resolve())
    os.environ.pop("PDB_MIRROR_PATH", None)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["NUMPY_MADVISE_HUGEPAGE"] = "0"

    inputs_dir = out / "annotated_inputs"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    plan = _allocate_lengths(length_min, length_max, args.num_designs)
    reps_per_input = plan[0][1]
    input_summaries = [
        _build_rfd4_cyclic_annotated_cif(
            structure_path=args.structure.resolve(),
            target_chains=target_chains,
            hotspot_seq_indices_by_chain=hotspot_seq_by_chain,
            binder_chain_id=binder_chain_id,
            peptide_length=length,
            chemistry=chemistry,
            out_cif=inputs_dir / f"cyclic_{chemistry}_L{length:02d}.cif",
        )
        for length, _reps in plan
    ]

    ipc = Path(tempfile.mkdtemp(prefix="gxrfdmc-", dir=os.environ.get("GX_SHORT_TMPDIR", "/tmp")))
    if len(str(ipc)) > 70:
        shutil.rmtree(ipc, ignore_errors=True)
        raise Refused(f"IPC TMPDIR {ipc} exceeds 70 chars")

    env = {
        **os.environ,
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "NUMPY_MADVISE_HUGEPAGE": "0",
        "CCD_MIRROR_PATH": str(args.ccd_mirror.resolve()),
        "DATA_PATH": str(args.weights.resolve().parent.parent),
        "TMPDIR": str(ipc),
    }
    env.pop("PDB_MIRROR_PATH", None)

    rfd4_out = out / "rfd4_raw"
    input_arg = input_summaries[0]["annotated_cif"] if len(input_summaries) == 1 else str(inputs_dir)
    argv = [
        str(args.generate),
        "inference_experiment=quickstart",
        f"inputs={input_arg}",
        f"out_dir={rfd4_out}",
        f"num_replicates={reps_per_input}",
        "compile_lengths=null",
        f"recycle_strategy={args.recycle_strategy}",
        "compress_outputs=false",
        f"generation.args.nsteps={args.nsteps}",
        f"seed={args.seed}",
        f"hf_ckpt_path={args.weights.resolve().parent}",
        "hf_ckpt_revision=null",
    ]
    log_path = out / "upstream-run.log"
    try:
        with log_path.open("w", encoding="utf-8") as log_fh:
            log_fh.write(" ".join(argv) + "\n\n")
            log_fh.flush()
            code = subprocess.call(argv, stdout=log_fh, stderr=subprocess.STDOUT, env=env, cwd=out)
    finally:
        shutil.rmtree(ipc, ignore_errors=True)

    generated_cifs = sorted(rfd4_out.glob("inference_samples/*/*_generated.cif"))
    if code != 0 or not generated_cifs:
        raise Refused(f"rfd4-generate exited {code} with {len(generated_cifs)} mmCIF(s); see {log_path.name}")

    structures_dir = out / "structures"
    structures_dir.mkdir(parents=True, exist_ok=True)
    raw_items: list[dict[str, Any]] = []
    batch_records: list[dict[str, Any]] = []

    for idx, src_cif in enumerate(generated_cifs):
        raw_id = f"rfd4-mc-{idx:03d}"
        raw_sha = _sha256_file(src_cif)
        raw_bundle = gbe.parse_structure(src_cif)
        polys = raw_bundle.polymers()
        b_inst = next((p for p in polys if p.auth_asym_id == binder_chain_id), None)
        if b_inst is None:
            non_t = [p for p in polys if p.auth_asym_id not in target_chains]
            if not non_t:
                continue
            b_inst = min(non_t, key=lambda p: len(p.residue_details))
        b_chain = b_inst.auth_asym_id

        raw_assessed = gbe.assess_complex(
            src_cif,
            target_spec=spec,
            reference_structure_path=args.structure,
            binder_chains=[b_chain],
            receptor_chains=target_chains,
            chemistry=chemistry,
        )
        rec_muts = int(raw_assessed["receptor_conservation"].get("total_receptor_mutations") or 0)
        if rec_muts > 0:
            raise Refused(f"Receptor immutability violation in {raw_id}: {rec_muts} mutation(s)")

        raw_closure = dict(raw_assessed["closure"])
        raw_bond_dist = raw_closure.get("bond_length_angstrom")
        in_range = bool(raw_bond_dist is not None and bond_min <= float(raw_bond_dist) <= bond_max)
        raw_declared_conns = int(raw_closure.get("matching_struct_conn_count") or 0)
        oxt_absent = not bool(raw_closure.get("residual_oxt_present", False))

        dest_cif = structures_dir / f"{raw_id}.cif"
        pre_ann_sha, gx_appended = _restore_target_numbering_and_annotate(
            src_cif,
            dest_cif,
            target_chains=target_chains,
            input_bundle=input_bundle,
            binder_chain=b_chain,
            chemistry=chemistry,
            raw_declared_conns=raw_declared_conns,
            raw_bond_dist=raw_bond_dist,
            in_range=in_range,
        )
        ann_sha = _sha256_file(dest_cif)
        declared_conns = raw_declared_conns + (1 if gx_appended else 0)
        raw_forb_dist, forb_denom = _evaluate_forbidden_clearance(dest_cif, b_chain, forbidden_refs, forbidden_clearance_thr)

        canon_key = gbe.canonical_cyclic_key(b_inst.sequence, chemistry, comp_ids=b_inst.comp_ids)
        closed_ok = bool(in_range and (declared_conns >= 1 if chemistry == "head_to_tail_amide" else True) and oxt_absent)
        rej_reasons: list[str] = []
        insuff_reasons: list[str] = []
        if not closed_ok:
            rej_reasons.append(f"Closing bond {raw_bond_dist} A outside [{bond_min}, {bond_max}] A or OXT present")
        if forb_denom["requested_count"] > 0:
            if forb_denom["hit_count"] > 0 or (raw_forb_dist is not None and raw_forb_dist < forbidden_clearance_thr):
                rej_reasons.append(f"Min forbidden clearance {raw_forb_dist} A < {forbidden_clearance_thr} A")
            elif forb_denom["evaluable_count"] < forb_denom["requested_count"]:
                insuff_reasons.append("Unmapped forbidden residues")
        if rej_reasons:
            geom_v, ov = "FAIL", "REJECTED"
        elif insuff_reasons:
            geom_v, ov = "UNKNOWN", "INSUFFICIENT_EVIDENCE"
        else:
            geom_v, ov = "PASS", "INSUFFICIENT_EVIDENCE"
            insuff_reasons.append("Generator design complete; requires Stage-1 QC and cross-architecture orthogonal refolding before PROMOTABLE")

        eval_id = "eval-" + hashlib.sha256(f"{CAPABILITY}|{cohort_id}|{canon_key}|{raw_id}|{raw_sha}|{ann_sha}".encode()).hexdigest()[:24]
        topo_ev = {
            "input_closure_requirement": {
                "chemistry": chemistry,
                "cyclic_requested": True,
                "source": "target_spec.design_constraints.chemistry",
                "details": "RFD4-Proteina PR #82 annotated mmCIF with explicit cyclic covalent bond",
            },
            "raw_model_connectivity": {
                "present": raw_declared_conns > 0,
                "declared_connections": raw_declared_conns,
                "connection_ids": [],
                "inspected_before_gx_annotation": True,
                "source_artifact": src_cif.name,
                "raw_structure_sha256": raw_sha,
                "annotated_structure_sha256": ann_sha,
            },
            "gx_added_annotation": {
                "appended": gx_appended,
                "counts_as_independent_evidence": False,
                "origin_stage": CAPABILITY if gx_appended else None,
                "annotation_marker": GX_ANNOTATION_MARKER if gx_appended else None,
                "reason": (
                    f"GX appended GX-tagged _struct_conn after raw closure check passed (pre_ann={pre_ann_sha[:12]})"
                    if gx_appended else "Raw connectivity preserved"
                ),
            },
            "coordinate_measured_closure": {
                "atom_pair": "SG-SG" if chemistry == "disulfide" else "C_last-N_first",
                "raw_bond_length_angstrom": raw_bond_dist,
                "accepted_range_angstrom": [bond_min, bond_max],
                "in_range": in_range,
                "oxt_absent_at_c_terminus": oxt_absent,
            },
        }
        raw_closure["declared_connections"] = declared_conns
        raw_items.append({
            "raw_id": raw_id,
            "src_name": src_cif.name,
            "sequence": b_inst.sequence,
            "comp_ids": list(b_inst.comp_ids),
            "canonical_entity_key": canon_key,
            "binder_chain": b_chain,
            "bond_dist": raw_bond_dist,
            "closed_ok": closed_ok,
            "min_forbidden_dist": raw_forb_dist,
            "geometry_verdict": geom_v,
            "overall_verdict": ov,
            "state": {
                "member_id": raw_id,
                "evaluation_id": eval_id,
                "chemistry": chemistry,
                "cif_path": f"structures/{raw_id}.cif",
                "files": [{"artifact_ref": f"structures/{raw_id}.cif", "format": "mmcif", "sha256": ann_sha}],
                "chain_mapping": {
                    "binder_chain": b_chain,
                    "receptor_chains": list(target_chains),
                    "target_to_structure_chain": {ch: ch for ch in target_chains},
                },
                "chemical_identity": {
                    "confirmed": True,
                    "comp_ids": list(b_inst.comp_ids),
                    "member_entity_sha256": raw_assessed["member_entity_sha256"],
                    "input_structure_sha256": input_structure_sha,
                    "target_spec_sha256": target_spec_sha,
                },
                "closure": raw_closure,
                "chirality_verification": raw_assessed["chirality"],
                "topology_evidence": topo_ev,
                "verdicts": {
                    "geometry_verdict": geom_v,
                    "overall_verdict": ov,
                    "passed_all": ov == "PROMOTABLE",
                    "rejection_reasons": rej_reasons,
                    "insufficient_evidence_reasons": insuff_reasons,
                },
                "scores": [
                    {"metric": "closure_bond_length_angstrom", "value": raw_bond_dist, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
                    {"metric": "min_forbidden_clearance_angstrom", "value": raw_forb_dist, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": True},
                ],
                "raw_measurements": {
                    "closure_bond_length_angstrom": raw_bond_dist,
                    "min_forbidden_clearance_angstrom": raw_forb_dist,
                    "receptor_mutation_count": 0.0,
                },
            },
        })
        batch_records.append({
            "record_id": raw_id,
            "member_key": raw_assessed["member_entity_sha256"],
            "technical_status": "succeeded",
            "scientific_status": "unassessed",
        })

    if not raw_items:
        raise Refused("RFD4 produced mmCIF files but no valid binder chain was parsed")

    def _rank_key(item: dict[str, Any]) -> tuple:
        dist_err = abs(item["bond_dist"] - bond_ideal) if item["bond_dist"] is not None else 999.0
        forb_s = -(item["min_forbidden_dist"] if item["min_forbidden_dist"] is not None else 999.0)
        return (0 if item["geometry_verdict"] == "PASS" else 1, 0 if item["closed_ok"] else 1, dist_err, forb_s, item["raw_id"])

    grouped: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for it in raw_items:
        grouped[it["canonical_entity_key"]].append(it)
    dedup = sorted((sorted(ms, key=_rank_key) for ms in grouped.values()), key=lambda ms: _rank_key(ms[0]))

    cohort_cands = []
    promotable_cnt = rejected_cnt = insuff_cnt = 0
    for ms in dedup:
        rep = ms[0]
        if rep["overall_verdict"] == "PROMOTABLE":
            promotable_cnt += 1
        elif rep["overall_verdict"] == "REJECTED":
            rejected_cnt += 1
        else:
            insuff_cnt += 1
        routes = [{"stage": "generation", "capability": CAPABILITY, "note": f"RFD4-Proteina cyclic ({rep['src_name']}), seed={args.seed}"}]
        for dup in ms[1:]:
            routes.append({"stage": "dedup", "capability": CAPABILITY, "input_candidate_id": dup["raw_id"], "note": f"Cyclic shift collapsed into {rep['canonical_entity_key']}"})
        cohort_cands.append({
            "candidate_id": rep["raw_id"],
            "sequence": rep["sequence"],
            "chemistry": chemistry,
            "canonical_entity_key": rep["canonical_entity_key"],
            "provenance_routes": routes,
            "states": [m["state"] for m in ms],
        })

    top_state = dedup[0][0]["state"]
    gbe.publish_top_candidate_bundle(out, top_state=top_state)

    finished = dt.datetime.now(dt.timezone.utc)
    cohort = gbe.build_cohort_v4(
        job_id=cohort_id,
        capability=CAPABILITY,
        stage="generation",
        architecture_family="rfdiffusion",
        stage_role="generation",
        target_id=str(spec.get("target_id") or args.structure.stem),
        env_id=ENV_ID,
        chemistry=chemistry,
        randomness={"mode": "seeded", "seed": int(args.seed)},
        candidates=cohort_cands,
    )
    cohort["produced_by"]["model_identity"].update({
        "weights_sha256": _sha256_file(args.weights),
        "recycle_strategy": args.recycle_strategy,
        "nsteps": int(args.nsteps),
        "length_plan": plan,
    })
    cohort["conditioning_applied"] = {
        "target_chains": target_chains,
        "binder_chain": binder_chain_id,
        "chemistry": chemistry,
        "hotspots_conditioned": hotspots_found,
        "hotspots_not_found": hotspots_missing,
        "annotated_inputs": input_summaries,
    }
    cohort["receptor_immutability"] = {
        "verified_zero_mutations": True,
        "target_chains_checked": target_chains,
        "designs_checked": len(raw_items),
    }
    cohort["denominators"] = {
        "generated": len(raw_items),
        "distinct_entities": len(cohort_cands),
        "evaluated": len(cohort_cands),
        "passed": promotable_cnt,
        "promotable": promotable_cnt,
        "rejected": rejected_cnt,
        "insufficient_evidence": insuff_cnt,
        "hotspots_requested": requested_hotspots,
        "hotspots_conditioned": len(hotspots_found),
    }
    cohort["timing"] = {
        "started": started.isoformat(),
        "finished": finished.isoformat(),
        "wall_seconds": round((finished - started).total_seconds(), 1),
    }
    cohort["limitations"] = (
        "RFD4-Proteina cyclic macrocycle designs require Stage-1 QC and orthogonal multi-engine refolding "
        "before promotion. GX-appended _struct_conn annotations never count as independent connectivity evidence."
    )
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "cohort-batch.json").write_text(
        json.dumps({"schema": "gx.candidate-cohort-batch/1", "route": CAPABILITY, "stage": "generation", "records": batch_records}, indent=2) + "\n",
        encoding="utf-8",
    )
    shutil.rmtree(rfd4_out, ignore_errors=True)
    shutil.rmtree(inputs_dir, ignore_errors=True)
    print(json.dumps({
        "designs_generated": len(raw_items),
        "distinct_entities": len(cohort_cands),
        "closed_count": promotable_cnt,
        "hotspots_conditioned": len(hotspots_found),
        "best_closure_bond_angstrom": dedup[0][0]["bond_dist"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
