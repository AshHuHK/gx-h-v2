#!/usr/bin/env python3
"""Unified Cyclic Macrocycle Backbone Generator with RFpeptides (`rfpeptides-macrocycle-design@3`).

Thin plugin shell over PEP 660 `gx_bio_entity` + Gemmi (zero `gx_struct_math` imports):
  1. Binds target structure + TargetSpec via `gbe.prepare_target_inputs` and reads coordinates via Gemmi.
  2. Writes a chain-break-preserving positive-integer temporary target PDB (preserving physical
     CA-CA > 4.5 A breaks via intra-chain jump contigs) and maps `hotspot_residues` synchronously.
  3. Invokes `RFdiffusion-rfpeptides/scripts/run_inference.py` (`inference.cyclic=True`,
     `inference.cyc_chains=a`) strictly offline against local `Complex_base_ckpt.pt`.
  4. Restores exact original target chain ID, `auth_seq_id`, insertion code, and residue identity
     per design from `.trb` via Gemmi, verifies 0 receptor mutations via `gbe.assess_complex`,
     serializes Protenix/AF3 handoff requests, atomically publishes `top-candidate.cif` via
     `gbe.publish_top_candidate_bundle`, and emits strict Draft 2020-12 `candidate-cohort.json`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import pickle
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import gemmi

import gx_bio_entity as gbe

CAPABILITY = "rfpeptides-macrocycle-design@3"
ENV_ID = "gx-rfpeptides"
CA_BREAK_ANGSTROM = 4.5


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _atom_pos(res: gemmi.Residue, name: str) -> tuple[float, float, float] | None:
    for atom in res:
        if atom.name.strip().upper() == name:
            p = atom.pos
            if math.isfinite(p.x) and math.isfinite(p.y) and math.isfinite(p.z):
                return (float(p.x), float(p.y), float(p.z))
    return None


def _build_temp_target_pdb(
    src_structure: Path,
    tchain: str,
    out_pdb: Path,
) -> dict[str, Any]:
    st = gemmi.read_structure(str(src_structure))
    if len(st) == 0:
        raise SystemExit(f"No models in {src_structure}")
    src_ch = next((c for c in st[0] if c.name.strip() == tchain), None)
    if src_ch is None:
        raise SystemExit(f"Target chain {tchain!r} absent in {src_structure}")

    poly_res: list[gemmi.Residue] = []
    for res in src_ch:
        if res.is_water() or res.het_flag == "H":
            continue
        info = gemmi.find_tabulated_residue(res.name.strip().upper())
        if info.is_amino_acid() or _atom_pos(res, "CA") is not None:
            poly_res.append(res)
    if not poly_res:
        raise SystemExit(f"Target chain {tchain!r} has no protein residues")

    out_st = gemmi.Structure()
    out_st.name = "rfpep_target"
    model = gemmi.Model("1")
    new_ch = gemmi.Chain(tchain)

    orig_to_temp: dict[tuple[str, int, str], int] = {}
    temp_to_orig: dict[int, dict[str, Any]] = {}
    segments: list[tuple[int, int]] = []
    seg_start = 1
    temp_num = 0
    prev_ca: tuple[float, float, float] | None = None

    for idx, res in enumerate(poly_res):
        ca = _atom_pos(res, "CA")
        has_break = (
            idx > 0
            and prev_ca is not None
            and ca is not None
            and math.dist(prev_ca, ca) > CA_BREAK_ANGSTROM
        )
        if has_break:
            segments.append((seg_start, temp_num))
            temp_num += 5  # explicit index jump so RFdiffusion preserves chain break
            seg_start = temp_num + 1
        temp_num += 1
        prev_ca = ca

        auth_seq = int(res.seqid.num)
        icode = (res.seqid.icode or "").strip()
        comp = res.name.strip().upper()
        orig_to_temp[(tchain, auth_seq, icode)] = temp_num
        temp_to_orig[temp_num] = {
            "chain": tchain,
            "auth_seq_id": auth_seq,
            "ins_code": icode,
            "comp_id": comp,
        }

        clone = res.clone()
        clone.seqid = gemmi.SeqId(temp_num, " ")
        clone.subchain = tchain
        new_ch.add_residue(clone)

    segments.append((seg_start, temp_num))
    model.add_chain(new_ch)
    out_st.add_model(model)
    out_st.write_pdb(str(out_pdb))

    target_contig = "/".join(f"{tchain}{s}-{e}" for s, e in segments)
    return {
        "orig_to_temp": orig_to_temp,
        "temp_to_orig": temp_to_orig,
        "target_contig": target_contig,
        "target_length": len(poly_res),
    }


def _remap_design_to_cif(
    design_pdb: Path,
    trb: dict[str, Any],
    temp_plan: dict[str, Any],
    *,
    tchain: str,
    binder_chain_id: str,
    entry_id: str,
    out_cif: Path,
) -> dict[str, Any]:
    st = gemmi.read_structure(str(design_pdb))
    if len(st) == 0:
        raise SystemExit(f"Empty RFpeptides PDB {design_pdb}")

    ref_idxs = trb.get("complex_con_ref_pdb_idx") or trb.get("con_ref_pdb_idx") or []
    hal_idxs = trb.get("complex_con_hal_pdb_idx") or trb.get("con_hal_pdb_idx") or []
    if len(ref_idxs) != len(hal_idxs) or not ref_idxs:
        raise SystemExit(f"{entry_id}: invalid .trb mapping ({len(ref_idxs)} vs {len(hal_idxs)})")

    hal_to_ref: dict[tuple[str, int], tuple[str, int]] = {
        (str(h[0]).strip(), int(h[1])): (str(r[0]).strip(), int(r[1]))
        for r, h in zip(ref_idxs, hal_idxs)
    }
    temp_to_orig = temp_plan["temp_to_orig"]

    out_st = gemmi.Structure()
    out_st.name = entry_id
    out_model = gemmi.Model("1")
    rec_chain = gemmi.Chain(tchain)
    bind_chain = gemmi.Chain(binder_chain_id)

    b_seq = 0
    rec_count = 0
    for ch in st[0]:
        cname = ch.name.strip()
        for res in ch:
            if res.is_water():
                continue
            hkey = (cname, int(res.seqid.num))
            if hkey in hal_to_ref:
                _ref_ch, tnum = hal_to_ref[hkey]
                orig = temp_to_orig.get(tnum)
                if orig is None:
                    raise SystemExit(f"{entry_id}: .trb mapped {hkey} -> temp {tnum} absent from target plan")
                clone = res.clone()
                clone.name = orig["comp_id"]
                clone.seqid = gemmi.SeqId(int(orig["auth_seq_id"]), orig["ins_code"] or " ")
                clone.subchain = tchain
                rec_chain.add_residue(clone)
                rec_count += 1
            else:
                b_seq += 1
                clone = res.clone()
                clone.seqid = gemmi.SeqId(b_seq, " ")
                clone.subchain = binder_chain_id
                bind_chain.add_residue(clone)

    if b_seq < 2:
        raise SystemExit(f"{entry_id}: diffused binder chain has <2 residues ({b_seq})")
    if rec_count != temp_plan["target_length"]:
        raise SystemExit(f"{entry_id}: remapped receptor length {rec_count} != input {temp_plan['target_length']}")

    out_model.add_chain(bind_chain)
    out_model.add_chain(rec_chain)
    out_st.add_model(out_model)
    out_st.setup_entities()
    out_st.assign_subchains(force=False)
    out_st.make_mmcif_document().write_file(str(out_cif))
    return {"binder_length": b_seq, "receptor_length": rec_count}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--rfpeptides-repo", required=True, type=Path)
    ap.add_argument("--weights-dir", required=True, type=Path)
    ap.add_argument("--num-designs", type=int, default=4)
    ap.add_argument("--length-min", type=int, default=0)
    ap.add_argument("--length-max", type=int, default=0)
    ap.add_argument("--diffuser-t", type=int, default=50)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--forbidden-clearance-angstrom", type=float, default=-1.0)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)

    run_script = args.rfpeptides_repo / "scripts" / "run_inference.py"
    if not run_script.is_file():
        raise SystemExit(f"RFpeptides run_inference.py absent at {run_script}")
    if not (args.weights_dir / "Complex_base_ckpt.pt").is_file():
        raise SystemExit(f"Complex_base_ckpt.pt absent in {args.weights_dir}")

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise SystemExit(f"Unsupported target_spec schema {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise SystemExit("Target screening decision is not 'permitted'")

    prep = gbe.prepare_target_inputs(structure_path=args.structure, target_spec_path=args.target_spec)
    receptors = prep["selection"].receptors() if prep["selection"] is not None else []
    if len(receptors) != 1 or receptors[0].entity_kind != "polymer":
        raise SystemExit(f"{CAPABILITY} requires exactly 1 protein receptor chain; found {[r.output_chain_id for r in receptors]}")
    tchain = receptors[0].source_auth_asym_id or receptors[0].output_chain_id
    dc = spec.get("design_constraints") or {}
    chemistry = str(dc.get("chemistry") or "head_to_tail_amide").strip().lower()
    spec_lr = dc.get("length_range") or {}
    length_min = args.length_min if args.length_min > 0 else int(spec_lr.get("min") or 10)
    length_max = args.length_max if args.length_max > 0 else int(spec_lr.get("max") or 16)
    if length_min > length_max:
        raise SystemExit(f"length_min ({length_min}) > length_max ({length_max})")

    work_dir = Path(tempfile.mkdtemp(prefix="gxrfpep3-", dir=os.environ.get("GX_SHORT_TMPDIR", "/tmp")))
    try:
        input_pdb = work_dir / "target.pdb"
        temp_plan = _build_temp_target_pdb(args.structure, tchain, input_pdb)
        orig_to_temp = temp_plan["orig_to_temp"]

        hotspot_author: list[str] = []
        hotspot_temp: list[str] = []
        seen_hs: set[int] = set()
        for entry in prep.get("hotspots") or ():
            if isinstance(entry, dict):
                ch = str(entry.get("chain") or entry.get("chain_id") or tchain).strip()
                num = entry.get("number") if entry.get("number") is not None else entry.get("auth_seq_id")
                ins = str(entry.get("ins_code") or "").strip()
            else:
                tok = str(entry).strip()
                ch = tok[0] if tok and tok[0].isalpha() else tchain
                num = int("".join(c for c in tok if c.isdigit() or c == "-")) if any(c.isdigit() for c in tok) else None
                ins = ""
            if ch != tchain or num is None:
                continue
            tnum = orig_to_temp.get((tchain, int(num), ins))
            if tnum is None or tnum in seen_hs:
                continue
            seen_hs.add(tnum)
            hotspot_author.append(f"{tchain}{num}{ins}")
            hotspot_temp.append(f"{tchain}{tnum}")

        binder_chain_id = "P" if tchain != "P" else "Z"
        contig_str = f"[{length_min}-{length_max} {temp_plan['target_contig']}/0]"

        sched_dir = work_dir / "schedules"
        sched_dir.mkdir(parents=True, exist_ok=True)
        raw_out = work_dir / "rfpep_out"
        raw_out.mkdir(parents=True, exist_ok=True)
        prefix = raw_out / "design"

        argv = [
            sys.executable, "-B", str(run_script),
            "--config-name", "base",
            f"inference.input_pdb={input_pdb}",
            f"inference.output_prefix={prefix}",
            f"inference.num_designs={args.num_designs}",
            f"inference.design_startnum={args.seed}",
            "inference.cyclic=True",
            "inference.cyc_chains=a",
            f"diffuser.T={args.diffuser_t}",
            "inference.write_trajectory=False",
            "inference.deterministic=True",
            f"inference.model_directory_path={args.weights_dir.resolve()}",
            f"inference.schedule_directory_path={sched_dir}",
            f"contigmap.contigs={contig_str}",
            f"hydra.run.dir={work_dir / 'hydra'}",
        ]
        if hotspot_temp:
            argv.append("ppi.hotspot_res=[" + ",".join(hotspot_temp) + "]")

        env = {
            **os.environ,
            "PYTHONPATH": str(args.rfpeptides_repo.resolve()) + (":" + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
            "DGLBACKEND": "pytorch",
            "HYDRA_FULL_ERROR": "1",
            "TMPDIR": str(work_dir),
        }
        log_path = out / "upstream-run.log"
        with log_path.open("w", encoding="utf-8") as log_fh:
            log_fh.write(" ".join(argv) + "\n\n")
            log_fh.flush()
            rc = subprocess.call(argv, stdout=log_fh, stderr=subprocess.STDOUT, env=env, cwd=work_dir)

        pdbs = sorted(raw_out.glob("design_*.pdb"))
        if rc != 0 or not pdbs:
            raise SystemExit(f"RFpeptides exited {rc} with {len(pdbs)} PDB(s); see {log_path.name}")

        structures_dir = out / "structures"
        handoff_dir = out / "handoff-requests"
        structures_dir.mkdir(parents=True, exist_ok=True)
        handoff_dir.mkdir(parents=True, exist_ok=True)

        candidates_for_cohort: list[dict[str, Any]] = []
        trb_summaries: list[dict[str, Any]] = []
        ranked_states: list[tuple[tuple[int, float, str], dict[str, Any]]] = []

        for idx, pdb_path in enumerate(pdbs):
            cid = f"rfpep-{idx:03d}"
            trb_path = pdb_path.with_suffix(".trb")
            if not trb_path.is_file():
                raise SystemExit(f"Missing per-design .trb file for {pdb_path.name}")
            with trb_path.open("rb") as tfh:
                trb = pickle.load(tfh)

            dest_cif = structures_dir / f"{cid}.cif"
            remap_info = _remap_design_to_cif(
                pdb_path, trb, temp_plan,
                tchain=tchain, binder_chain_id=binder_chain_id, entry_id=cid, out_cif=dest_cif,
            )
            dest_sha = _sha256_file(dest_cif)

            assessed = gbe.assess_complex(
                dest_cif,
                target_spec=spec,
                reference_structure_path=args.structure,
                binder_chains=[binder_chain_id],
                receptor_chains=[tchain],
                chemistry=chemistry,
            )
            rec_muts = int(assessed["receptor_conservation"].get("total_receptor_mutations") or 0)
            if rec_muts > 0:
                raise SystemExit(f"{cid}: receptor mutated after .trb restoration (mutations={rec_muts})")

            closure = dict(assessed["closure"])
            closure["declared_connections"] = int(closure.get("matching_struct_conn_count") or 0)
            iface = assessed["interface"] or {}
            binder_inst = next(i for i in assessed["bundle"].polymers() if i.auth_asym_id == binder_chain_id)

            ptx_req, ptx_skip = gbe.serialize_protenix_request(
                assessed["selection"],
                name=cid,
                covalent_links={binder_chain_id: gbe.CovalentLinkSpec(chemistry=chemistry)} if chemistry != "linear" else None,
            )
            handoff_meta: dict[str, Any] = {}
            if ptx_req is not None:
                ptx_rel = f"handoff-requests/{cid}-protenix-request.json"
                (out / ptx_rel).write_text(json.dumps(ptx_req, indent=2) + "\n", encoding="utf-8")
                handoff_meta["protenix_path"] = ptx_rel
            elif ptx_skip:
                handoff_meta["protenix_skip_reason"] = ptx_skip

            raw_bond = closure.get("bond_length_angstrom")
            contacts = int(iface.get("heavy_atom_pairs_lt_5A") or 0)
            clashes = int(iface.get("cross_interface_severe_clashes") or 0)

            cand_state = {
                "member_id": cid,
                "evaluation_id": f"{cid}:rfpep_s{args.seed}",
                "chemistry": chemistry,
                "cif_path": f"structures/{cid}.cif",
                "handoff_requests": handoff_meta,
                "files": [{"artifact_ref": f"structures/{cid}.cif", "format": "mmcif", "sha256": dest_sha}],
                "chain_mapping": {
                    "binder_chain": binder_chain_id,
                    "receptor_chains": [tchain],
                },
                "chemical_identity": {
                    "confirmed": True,
                    "comp_ids": list(binder_inst.comp_ids),
                    "d_aa_count": assessed["chirality"].get("d_aa_count", 0),
                },
                "closure": closure,
                "verdicts": {
                    "geometry_verdict": closure.get("verdict") if closure.get("verdict") in ("PASS", "FAIL", "UNASSESSED") else "UNASSESSED",
                    "receptor_conservation_verdict": "PASS",
                    "overall_verdict": "INSUFFICIENT_EVIDENCE",
                    "passed_all": False,
                    "insufficient_evidence_reasons": ["poly_gly_backbone_requires_mpnn_and_cyclic_closure_bridge"],
                },
                "scores": [
                    {"metric": "raw_terminal_cn_angstrom", "value": raw_bond, "capability": CAPABILITY, "unit": "angstrom"},
                    {"metric": "cross_interface_contacts", "value": contacts, "capability": CAPABILITY, "unit": "1"},
                    {"metric": "cross_interface_severe_clashes", "value": clashes, "capability": CAPABILITY, "unit": "1"},
                ],
                "raw_measurements": {
                    "raw_terminal_cn_angstrom": raw_bond,
                    "cross_interface_contacts": contacts,
                    "cross_interface_severe_clashes": clashes,
                    "receptor_mutation_count": rec_muts,
                    "binder_length": remap_info["binder_length"],
                },
            }
            candidates_for_cohort.append({
                "candidate_id": cid,
                "sequence": binder_inst.sequence,
                "chemistry": chemistry,
                "canonical_entity_key": f"{assessed['canonical_key']}#{cid}",
                "states": [cand_state],
            })
            trb_summaries.append({
                "candidate_id": cid,
                "trb_file": trb_path.name,
                "cif_path": f"structures/{cid}.cif",
                "structure_sha256": dest_sha,
                "member_entity_sha256": assessed["member_entity_sha256"],
                "binder_length": remap_info["binder_length"],
                "receptor_length": remap_info["receptor_length"],
                "receptor_mutations": rec_muts,
                "raw_terminal_cn_angstrom": raw_bond,
                "cross_interface_contacts": contacts,
                "cross_interface_severe_clashes": clashes,
            })
            rank_key = (clashes, float(raw_bond) if isinstance(raw_bond, (int, float)) else 999.0, cid)
            ranked_states.append((rank_key, cand_state))

        ranked_states.sort(key=lambda item: item[0])
        top_state = ranked_states[0][1] if ranked_states else None
        published_top = gbe.publish_top_candidate_bundle(out, top_state=top_state)

        cohort = gbe.build_cohort_v4(
            job_id=f"rfpep-s{args.seed}-{len(candidates_for_cohort)}",
            capability=CAPABILITY,
            stage="generation",
            architecture_family="rfdiffusion",
            stage_role="generation",
            target_id=str(spec.get("target_id") or "unspecified"),
            env_id=ENV_ID,
            chemistry=chemistry,
            randomness={"mode": "seeded", "seed": int(args.seed)},
            candidates=candidates_for_cohort,
        )
        (out / "candidate-cohort.json").write_text(
            json.dumps(cohort, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

        summary_doc = {
            "schema": "gx.rfpeptides_trb_remapping/3",
            "capability": CAPABILITY,
            "target_id": spec.get("target_id"),
            "target_chain": tchain,
            "binder_chain": binder_chain_id,
            "contig": contig_str,
            "denominators": {
                "generated": len(candidates_for_cohort),
                "hotspots_conditioned": len(hotspot_author),
            },
            "hotspots_conditioned": hotspot_author,
            "hotspots_temp_mapped": hotspot_temp,
            "published_top": published_top,
            "designs": trb_summaries,
        }
        (out / "trb-remapping-summary.json").write_text(
            json.dumps(summary_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        return 0
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
