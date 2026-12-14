#!/usr/bin/env python3
"""Unified cyclic macrocycle generator with BoltzGen (`macrocycle-boltzgen-generate@5`).

Thin plugin shell over PEP 660 `gx_bio_entity` + Gemmi (zero `gx_struct_math`, zero hand-rolled parsers):
  1. Binds target structure + TargetSpec via `gbe.prepare_target_inputs` and maps hotspots / forbidden
     residues to 1-based chain positions via Gemmi.
  2. Emits BoltzGen `peptide-anything` YAML and invokes `boltzgen run --steps design inverse_folding`
     strictly offline under a short (<70 char) TMPDIR.
  3. Restores target `auth_seq_id` / insertion code via Gemmi, separates raw model `_struct_conn` from
     any GX-tagged annotation (`GX_DERIVED_CLOSURE_ANNOTATION`), assesses closure/chirality/conservation
     via `gbe.assess_complex`, deduplicates cyclic shifts via `gbe.canonical_cyclic_key`, publishes
     `top-candidate.cif` atomically via `gbe.publish_top_candidate_bundle`, and emits strict Draft 2020-12
     `gx.candidate_cohort/4` declaring `architecture_family='boltzgen'` (Boltz ecosystem).
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import gzip
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import gemmi
import numpy as np

import gx_bio_entity as gbe

CAPABILITY = "macrocycle-boltzgen-generate@5"
ENV_ID = "gx-boltzgen"
BOND_MIN, BOND_MAX, BOND_IDEAL = 1.28, 1.38, 1.33
GX_ANNOTATION_MARKER = "GX_DERIVED_CLOSURE_ANNOTATION"
GX_ANNOTATION_COMMENT = "# GX_ADDED_STRUCT_CONN_ANNOTATION"
GX_ANNOTATION_CONN_ID = "covale_gx1"


class Refused(Exception):
    """Fail-closed validation or runtime fault."""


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
) -> tuple[str, int, int, str]:
    ch = str(ref.get("chain") or "").strip()
    num = ref.get("number")
    if num is None:
        num = ref.get("residue_number")
    if not ch or not isinstance(num, int) or isinstance(num, bool):
        raise Refused(f"TargetSpec residue {ch}:{num} is invalid")
    scheme = str(ref.get("scheme") or "author").strip().lower()
    icode = str(ref.get("insertion_code") or "").strip()
    expected = str(ref.get("expected_residue") or "").strip().upper()
    inst = next((p for p in bundle.polymers() if p.auth_asym_id == ch), None)
    if inst is None:
        raise Refused(f"TargetSpec residue {ch}:{num} chain absent from structure")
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
        raise Refused(f"TargetSpec residue {ch}:{num}{icode} ({scheme}) could not be mapped")
    res = rlist[match_idx - 1]
    if expected and res.comp_id.upper() != expected and res.one_letter.upper() != expected:
        raise Refused(f"TargetSpec residue {ch}:{num} expected {expected} but observed {res.comp_id}")
    return (ch, match_idx, res.auth_seq_id, res.comp_id.upper())


def _build_boltzgen_yaml(
    structure_path: Path,
    target_chains: list[str],
    hotspots_by_chain: dict[str, list[int]],
    forbidden_by_chain: dict[str, list[int]],
    binder_chain_id: str,
    length_min: int,
    length_max: int,
    is_cyclic: bool,
) -> str:
    lines: list[str] = [
        "entities:",
        "  - file:",
        f"      path: {structure_path.resolve()}",
        "      include:",
    ]
    for ch in target_chains:
        lines.extend(["        - chain:", f"            id: {ch}"])
    binding_entries = []
    for ch in target_chains:
        hots = sorted(set(hotspots_by_chain.get(ch, [])))
        forbs = sorted(set(forbidden_by_chain.get(ch, [])))
        if hots or forbs:
            binding_entries.append((ch, hots, forbs))
    if binding_entries:
        lines.append("      binding_types:")
        for ch, hots, forbs in binding_entries:
            lines.extend(["        - chain:", f"            id: {ch}"])
            if hots:
                lines.append(f'            binding: "{",".join(str(x) for x in hots)}"')
            if forbs:
                lines.append(f'            not_binding: "{",".join(str(x) for x in forbs)}"')
    seq_spec = f"{length_min}" if length_min == length_max else f"{length_min}..{length_max}"
    lines.extend([
        "  - protein:",
        f"      id: {binder_chain_id}",
        f"      sequence: {seq_spec}",
        f"      cyclic: {'true' if is_cyclic else 'false'}",
    ])
    return "\n".join(lines) + "\n"


def _probe_boltzgen_flags(boltzgen_bin: Path, env: dict[str, str]) -> set[str]:
    try:
        proc = subprocess.run([sys.executable, str(boltzgen_bin), "run", "--help"], capture_output=True, text=True, env=env, timeout=60)
        return set(re.findall(r"--[a-zA-Z0-9_-]+", (proc.stdout or "") + "\n" + (proc.stderr or "")))
    except Exception:
        return set()


def _restore_and_annotate_cif(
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
    pre_ann_sha = hashlib.sha256(cif_text.encode("utf-8")).hexdigest()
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
    return pre_ann_sha, gx_appended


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
    b_pts = np.array([[a.pos.x, a.pos.y, a.pos.z] for r in (bch or ()) for a in r if not a.is_hydrogen()], dtype=np.float64)
    mapped = evaluable = hits = 0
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--moldir", required=True, type=Path)
    ap.add_argument("--design-ckpt", required=True, type=Path)
    ap.add_argument("--ifold-ckpt", required=True, type=Path)
    ap.add_argument("--folding-ckpt", required=True, type=Path)
    ap.add_argument("--affinity-ckpt", required=True, type=Path)
    ap.add_argument("--boltzgen-bin", required=True, type=Path)
    ap.add_argument("--num-designs", required=True, type=int)
    ap.add_argument("--length-min", required=True, type=int)
    ap.add_argument("--length-max", required=True, type=int)
    ap.add_argument("--seed", required=True, type=int)
    ap.add_argument("--inverse-fold-avoid", required=True)
    ap.add_argument("--step-scale", required=True, type=float)
    ap.add_argument("--noise-scale", required=True, type=float)
    ap.add_argument("--forbidden-clearance-angstrom", default=-1.0, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)
    cohort_id = f"boltzgen-{started:%Y%m%dT%H%M%SZ}-s{args.seed}"

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise Refused("target_spec.screening.decision must be 'permitted'")

    for label, p in (
        ("moldir", args.moldir),
        ("design_ckpt", args.design_ckpt),
        ("ifold_ckpt", args.ifold_ckpt),
        ("folding_ckpt", args.folding_ckpt),
        ("affinity_ckpt", args.affinity_ckpt),
        ("boltzgen_bin", args.boltzgen_bin),
    ):
        if not p.exists():
            raise Refused(f"Required offline asset {label} missing at {p}")

    input_structure_sha = _sha256_file(args.structure)
    target_spec_sha = _sha256_file(args.target_spec)
    prep = gbe.prepare_target_inputs(structure_path=args.structure, target_spec_path=args.target_spec)
    input_bundle = gbe.parse_structure(args.structure)
    target_chains = list(dict.fromkeys(
        r.source_auth_asym_id or r.output_chain_id for r in prep["selection"].receptors() if r.entity_kind == "polymer"
    ))
    if not target_chains:
        target_chains = [p.auth_asym_id for p in input_bundle.polymers()]

    dc = spec.get("design_constraints") or {}
    lr = dc.get("length_range") or {}
    spec_lmin = int(lr["min"]) if lr.get("min") is not None else None
    spec_lmax = int(lr["max"]) if lr.get("max") is not None else None
    if args.length_min > 0 and spec_lmin is not None and args.length_min != spec_lmin:
        raise Refused(f"length_min={args.length_min} conflicts with frozen TargetSpec min={spec_lmin}")
    if args.length_max > 0 and spec_lmax is not None and args.length_max != spec_lmax:
        raise Refused(f"length_max={args.length_max} conflicts with frozen TargetSpec max={spec_lmax}")
    length_min = args.length_min if args.length_min > 0 else (spec_lmin if spec_lmin is not None else 8)
    length_max = args.length_max if args.length_max > 0 else (spec_lmax if spec_lmax is not None else 14)
    if length_min < 3 or length_min > length_max:
        raise Refused(f"Invalid resolved macrocycle length range {length_min}..{length_max}")
    chemistry = str(dc.get("chemistry") or "head_to_tail_amide").strip().lower()
    is_cyclic = chemistry != "linear"

    embedded_ec = spec.get("evaluation_criteria") if isinstance(spec.get("evaluation_criteria"), dict) else None
    ec_forb_thr = (((embedded_ec or {}).get("dimensions") or {}).get("geometry") or {}).get("forbidden_clearance_angstrom")
    spec_forb_thr = float(spec["forbidden_clearance_angstrom"]) if spec.get("forbidden_clearance_angstrom") is not None else (
        float(ec_forb_thr) if ec_forb_thr is not None else None
    )
    if args.forbidden_clearance_angstrom > 0.0:
        if spec_forb_thr is not None and not math.isclose(args.forbidden_clearance_angstrom, spec_forb_thr, abs_tol=1e-9):
            raise Refused(f"forbidden_clearance_angstrom={args.forbidden_clearance_angstrom} conflicts with TargetSpec {spec_forb_thr}")
        forbidden_clearance_thr = float(args.forbidden_clearance_angstrom)
    else:
        forbidden_clearance_thr = float(spec_forb_thr) if spec_forb_thr is not None else 4.0

    numbering = spec.get("numbering") or []
    hotspots_by_chain: dict[str, list[int]] = collections.defaultdict(list)
    for ref in spec.get("hotspot_residues") or []:
        if isinstance(ref, dict) and ref.get("chain") in target_chains:
            ch, sidx, _an, _comp = _resolve_spec_residue(ref, input_bundle, numbering)
            hotspots_by_chain[ch].append(sidx)

    forbidden_refs: list[dict[str, Any]] = []
    forbidden_by_chain: dict[str, list[int]] = collections.defaultdict(list)
    for ref in spec.get("forbidden_residues") or []:
        if isinstance(ref, dict) and ref.get("chain") in target_chains:
            ch, sidx, an, comp = _resolve_spec_residue(ref, input_bundle, numbering)
            forbidden_by_chain[ch].append(sidx)
            forbidden_refs.append({"chain": ch, "number": an, "seq_idx": sidx, "expected_residue": comp})

    binder_chain_id = next((c for c in "BCDEFGHIJKLMNOPQRSTUVWXYZA" if c not in target_chains), "Z")

    ipc = Path(tempfile.mkdtemp(prefix="gxbg-", dir=os.environ.get("GX_SHORT_TMPDIR", "/tmp")))
    if len(str(ipc)) > 70:
        shutil.rmtree(ipc, ignore_errors=True)
        raise Refused(f"IPC TMPDIR {ipc} exceeds 70 chars")

    work_dir = out / ".boltzgen_work"
    work_dir.mkdir(parents=True, exist_ok=True)
    raw_bytes = gzip.decompress(args.structure.read_bytes()) if args.structure.suffix.lower() == ".gz" else args.structure.read_bytes()
    raw_text = raw_bytes.decode("utf-8", errors="replace")
    is_cif_in = args.structure.name.lower().endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")) or "_atom_site." in raw_text
    staged_target = work_dir / ("target.cif" if is_cif_in else "target.pdb")
    staged_target.write_text(raw_text, encoding="utf-8")

    spec_yaml = work_dir / "boltzgen_spec.yaml"
    yaml_text = _build_boltzgen_yaml(
        staged_target, target_chains, hotspots_by_chain, forbidden_by_chain, binder_chain_id, length_min, length_max, is_cyclic
    )
    spec_yaml.write_text(yaml_text, encoding="utf-8")

    env = {
        **os.environ,
        "TMPDIR": str(ipc),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "WANDB_MODE": "disabled",
        "PYTHONHASHSEED": str(args.seed),
        "PL_GLOBAL_SEED": str(args.seed),
    }

    log_path = out / "upstream-run.log"
    supported_flags = _probe_boltzgen_flags(args.boltzgen_bin, env)
    argv = [
        sys.executable,
        str(args.boltzgen_bin),
        "run",
        str(spec_yaml),
        "--protocol", "peptide-anything",
        "--output", str(work_dir),
        "--num_designs", str(args.num_designs),
        "--diffusion_batch_size", str(min(args.num_designs, 4)),
        "--devices", "1",
        "--num_workers", "0",
        "--moldir", str(args.moldir.resolve()),
        "--design_checkpoints", str(args.design_ckpt.resolve()),
        "--inverse_fold_model", "boltzif",
        "--inverse_fold_checkpoint", str(args.ifold_ckpt.resolve()),
        "--folding_checkpoint", str(args.folding_ckpt.resolve()),
        "--affinity_checkpoint", str(args.affinity_ckpt.resolve()),
        "--steps", "design", "inverse_folding",
    ]
    applied_optional: list[str] = []
    if args.inverse_fold_avoid.strip() and "--inverse_fold_avoid" in supported_flags:
        argv += ["--inverse_fold_avoid", args.inverse_fold_avoid.strip()]
        applied_optional.append("inverse_fold_avoid")
    for flg, val in (("--seed", str(args.seed)), ("--step_scale", str(args.step_scale)), ("--noise_scale", str(args.noise_scale))):
        if flg in supported_flags:
            argv += [flg, val]
            applied_optional.append(flg.lstrip("-"))

    try:
        with log_path.open("w", encoding="utf-8") as log_fh:
            log_fh.write("# BoltzGen YAML spec:\n" + yaml_text + "\n# Command:\n" + " ".join(argv) + "\n\n")
            log_fh.flush()
            code = subprocess.call(argv, stdout=log_fh, stderr=subprocess.STDOUT, env=env, cwd=out)
    finally:
        shutil.rmtree(ipc, ignore_errors=True)

    ifold_dir = work_dir / "intermediate_designs_inverse_folded"
    generated_cifs = sorted(p for p in ifold_dir.glob("*.cif") if not p.name.startswith(".")) if ifold_dir.is_dir() else []
    if not generated_cifs and ifold_dir.is_dir():
        generated_cifs = sorted(p for p in ifold_dir.rglob("*.cif") if not p.name.startswith("."))
    if code != 0 or not generated_cifs:
        raise Refused(f"boltzgen exited {code} with {len(generated_cifs)} inverse-folded mmCIF(s); see {log_path.name}")

    structures_dir = out / "structures"
    structures_dir.mkdir(parents=True, exist_ok=True)
    raw_items: list[dict[str, Any]] = []
    batch_records: list[dict[str, Any]] = []

    for idx, src_cif in enumerate(generated_cifs):
        raw_id = f"boltzgen-{idx:03d}"
        raw_sha = _sha256_file(src_cif)
        raw_bundle = gbe.parse_structure(src_cif)
        polys = raw_bundle.polymers()
        b_inst = next((p for p in polys if p.auth_asym_id == binder_chain_id and p.auth_asym_id not in target_chains), None)
        if b_inst is None:
            non_t = [p for p in polys if p.auth_asym_id not in target_chains]
            b_inst = min(non_t or polys, key=lambda p: len(p.residue_details))
        b_chain = b_inst.auth_asym_id

        raw_assessed = gbe.assess_complex(
            src_cif,
            target_spec=spec,
            reference_structure_path=args.structure,
            binder_chains=[b_chain],
            receptor_chains=target_chains,
            chemistry=chemistry,
        )
        raw_closure = dict(raw_assessed["closure"])
        raw_bond_dist = raw_closure.get("bond_length_angstrom")
        in_range = bool(raw_bond_dist is not None and BOND_MIN <= float(raw_bond_dist) <= BOND_MAX)
        raw_declared_conns = int(raw_closure.get("matching_struct_conn_count") or 0)

        dest_cif = structures_dir / f"{raw_id}.cif"
        pre_ann_sha, gx_appended = _restore_and_annotate_cif(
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
        closed_ok = bool(in_range and (declared_conns >= 1 if is_cyclic else True)) if is_cyclic else True

        rej_reasons: list[str] = []
        insuff_reasons: list[str] = []
        if is_cyclic and not closed_ok:
            rej_reasons.append(f"Closing C_last-N_first distance {raw_bond_dist} A outside [{BOND_MIN}, {BOND_MAX}] A")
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
                "cyclic_requested": is_cyclic,
                "source": "target_spec.design_constraints.chemistry",
                "details": f"BoltzGen peptide-anything YAML cyclic={'true' if is_cyclic else 'false'}",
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
                    f"GX appended GX-tagged _struct_conn after closure check passed (pre_ann={pre_ann_sha[:12]})"
                    if gx_appended else "Raw connectivity preserved"
                ),
            },
            "coordinate_measured_closure": {
                "atom_pair": "C_last-N_first" if chemistry == "head_to_tail_amide" else None,
                "raw_bond_length_angstrom": raw_bond_dist,
                "accepted_range_angstrom": [BOND_MIN, BOND_MAX] if is_cyclic else None,
                "in_range": in_range if is_cyclic else True,
            },
        }
        raw_closure["declared_connections"] = declared_conns
        raw_items.append({
            "raw_id": raw_id,
            "src_name": src_cif.name,
            "sequence": b_inst.sequence,
            "canonical_entity_key": canon_key,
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
        raise Refused("BoltzGen produced mmCIF files but no valid binder polymer chain was parsed")

    def _rank_key(item: dict[str, Any]) -> tuple:
        dist_err = abs(item["bond_dist"] - BOND_IDEAL) if item["bond_dist"] is not None else 999.0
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
        routes = [{"stage": "generation", "capability": CAPABILITY, "note": f"BoltzGen peptide-anything ({rep['src_name']}), seed={args.seed}"}]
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

    best_top = next((ms[0]["state"] for ms in dedup if ms[0]["geometry_verdict"] == "PASS"), None)
    if best_top is None:
        best_top = next((ms[0]["state"] for ms in dedup if ms[0]["closed_ok"]), None)
    gbe.publish_top_candidate_bundle(out, top_state=best_top)

    cohort = gbe.build_cohort_v4(
        job_id=cohort_id,
        capability=CAPABILITY,
        stage="generation",
        architecture_family="boltzgen",
        stage_role="generation",
        target_id=str(spec.get("target_id") or args.structure.stem),
        env_id=ENV_ID,
        chemistry=chemistry,
        randomness={"mode": "seeded", "seed": int(args.seed)},
        candidates=cohort_cands,
    )
    cohort["produced_by"]["model_identity"].update({
        "protocol": "peptide-anything",
        "design_checkpoint": args.design_ckpt.name,
        "inverse_fold_checkpoint": args.ifold_ckpt.name,
        "folding_checkpoint": args.folding_ckpt.name,
        "affinity_checkpoint": args.affinity_ckpt.name,
        "length_range": f"{length_min}..{length_max}",
        "optional_cli_flags_applied": ",".join(applied_optional),
    })
    cohort["denominators"] = {
        "generated": len(raw_items),
        "distinct_entities": len(cohort_cands),
        "evaluated": len(cohort_cands),
        "passed": promotable_cnt,
        "promotable": promotable_cnt,
        "rejected": rejected_cnt,
        "insufficient_evidence": insuff_cnt,
    }
    cohort["limitations"] = (
        "BoltzGen cyclic designs share the Boltz ecosystem with Boltz-2; orthogonal cross-architecture "
        "validation requires non-Boltz refolders (e.g., Protenix, AF3, or AF2-cyclic) after Stage-1 QC."
    )
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "cohort-batch.json").write_text(
        json.dumps({"schema": "gx.candidate-cohort-batch/1", "route": CAPABILITY, "stage": "generation", "records": batch_records}, indent=2) + "\n",
        encoding="utf-8",
    )
    shutil.rmtree(work_dir, ignore_errors=True)
    print(json.dumps({
        "designs_generated": len(raw_items),
        "distinct_entities": len(cohort_cands),
        "closed_count": promotable_cnt,
        "best_closure_bond_angstrom": dedup[0][0]["bond_dist"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
