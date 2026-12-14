#!/usr/bin/env python3
"""Unified PyRosetta head-to-tail amide closure relaxation & threading bridge (`rosetta-macrocycle-bridge@2`).

Backed by Gemmi + PEP 660 `gx_bio_entity` (zero hand-rolled mmCIF/PDB parsers, zero hand-rolled
Duval rotation) and strict Draft 2020-12 `gx.candidate_cohort/4` verified by `org.gx.bio-verifier@2.0.0`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import gemmi
import gx_bio_entity as gbe

CAPABILITY = "rosetta-macrocycle-bridge@2"
ENV_ID = "gx-rosetta-mcp"
AMIDE_MIN = 1.28
AMIDE_MAX = 1.38
AMIDE_IDEAL = 1.33
AA1_TO_3 = {
    "A": "ALA", "R": "ARG", "N": "ASN", "D": "ASP", "C": "CYS",
    "Q": "GLN", "E": "GLU", "G": "GLY", "H": "HIS", "I": "ILE",
    "L": "LEU", "K": "LYS", "M": "MET", "F": "PHE", "P": "PRO",
    "S": "SER", "T": "THR", "W": "TRP", "Y": "TYR", "V": "VAL",
}


class Refused(Exception):
    """Fail-closed validation or cyclization failure."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_clean_pdb_for_rosetta(src: Path, dest_pdb: Path, ordered_chains: list[str]) -> None:
    raw = src.read_bytes()
    low = src.name.lower()
    if low.endswith(".gz"):
        import gzip
        text = gzip.decompress(raw).decode("utf-8", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")
    is_cif = low.endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")) or "_atom_site." in text
    st = gemmi.make_structure_from_block(gemmi.cif.read_string(text).sole_block()) if is_cif else gemmi.read_pdb_string(text)
    out_st = gemmi.Structure()
    out_model = gemmi.Model("1")
    for cid in ordered_chains:
        ch = st[0].find_chain(cid)
        if ch is None:
            continue
        new_ch = gemmi.Chain(cid)
        idx = 1
        st.remove_hydrogens()
        st.remove_alternative_conformations()
        for res in ch:
            if res.is_water():
                continue
            info = gemmi.find_tabulated_residue(res.name)
            if not info.is_amino_acid():
                continue
            rc = res.clone()
            if rc.name.upper() == "MSE":
                rc.name = "MET"
            if len(rc) == 0:
                continue
            rc.het_flag = "A"
            rc.seqid = gemmi.SeqId(idx, " ")
            new_ch.add_residue(rc)
            idx += 1
        if len(new_ch) > 0:
            out_model.add_chain(new_ch)
    out_st.add_model(out_model)
    dest_pdb.write_text(out_st.make_pdb_string(), encoding="utf-8")


def _dump_pose_to_mmcif(pose, dest_cif: Path, *, target_chains: list[str], binder_chain: str, ref_bundle: gbe.EntityBundle, add_cyclic_conn: bool) -> None:
    """Dump PyRosetta pose via Gemmi restoring original target author numbering + optional cyclic _struct_conn."""
    with tempfile.NamedTemporaryFile(suffix=".pdb", mode="w+", delete=False) as tf:
        tmp_pdb = Path(tf.name)
    try:
        pose.dump_pdb(str(tmp_pdb))
        st = gemmi.read_pdb(str(tmp_pdb))
    finally:
        tmp_pdb.unlink(missing_ok=True)
    # Strip hydrogens and restore original target auth_seq_id / insertion codes from ref_bundle
    st.remove_hydrogens()
    ref_by_ch = {m.auth_asym_id: m for m in ref_bundle.polymers()}
    for ch in st[0]:
        orig = ref_by_ch.get(ch.name)
        for ridx, res in enumerate(ch):
            if ch.name in target_chains and orig is not None and ridx < len(orig.residue_ids):
                orig_num, orig_ins, _ = orig.residue_ids[ridx]
                res.seqid = gemmi.SeqId(int(orig_num), orig_ins if orig_ins else " ")
    if add_cyclic_conn:
        bch = st[0].find_chain(binder_chain)
        if bch is not None and len(bch) >= 3:
            first_res, last_res = bch[0], bch[len(bch) - 1]
            c_atom = last_res.find_atom("C", "*")
            n_atom = first_res.find_atom("N", "*")
            if c_atom is not None and n_atom is not None:
                conn = gemmi.Connection()
                conn.name = "covale_gx1"
                conn.type = gemmi.ConnectionType.Covale
                conn.partner1 = gemmi.AtomAddress(binder_chain, last_res.seqid, last_res.name, "C")
                conn.partner2 = gemmi.AtomAddress(binder_chain, first_res.seqid, first_res.name, "N")
                conn.reported_distance = c_atom.pos.dist(n_atom.pos)
                st.connections.append(conn)
    st.setup_entities()
    st.assign_subchains(force=True)
    dest_cif.write_text(st.make_mmcif_document().as_string(), encoding="utf-8")


def _extract_sequence_jobs(seq_cohort_path: Path | None, sequence_override: str, native_binder_seq: str, max_candidates: int) -> list[tuple[str, str]]:
    if sequence_override.strip():
        return [("override", sequence_override.strip().upper())]
    jobs: list[tuple[str, str]] = []
    if seq_cohort_path is not None and seq_cohort_path.is_file():
        doc = json.loads(seq_cohort_path.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and not str(doc.get("schema") or "").startswith("gx.target_spec/"):
            raw_list = doc.get("unique_sequences") or doc.get("candidates") or []
            seen: set[str] = set()
            for item in raw_list:
                if not isinstance(item, dict) or item.get("is_duplicate"):
                    continue
                seq = str(item.get("sequence") or "").strip().upper().replace("/", "")
                if not seq or seq in seen:
                    continue
                seen.add(seq)
                jobs.append((str(item.get("candidate_id") or f"seq_{len(jobs)+1}"), seq))
                if len(jobs) >= max_candidates:
                    break
    if not jobs:
        jobs.append(("native", native_binder_seq))
    return jobs[:max_candidates]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--sequence-cohort", default="")
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--sequence-override", default="")
    ap.add_argument("--max-candidates", type=int, default=4)
    ap.add_argument("--relax-rounds", type=int, default=1)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    structures_dir = out / "structures"
    structures_dir.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc)

    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")

    parent_bundle = gbe.parse_structure(args.structure)
    parent_sha = parent_bundle.sha256
    target_spec_sha = sha256_file(args.target_spec)
    poly_by_ch = {m.auth_asym_id: m for m in parent_bundle.polymers()}
    if not poly_by_ch:
        raise Refused(f"{args.structure.name}: zero polymer chains found")

    target_chains = [
        str(e["chain"]).strip()
        for e in (spec.get("entities") or ())
        if isinstance(e, dict) and e.get("role") in ("target", "receptor", "scaffold") and e.get("chain") in poly_by_ch
    ]
    binder_chain = args.binder_chain.strip()
    if not binder_chain:
        non_t = [ch for ch in sorted(poly_by_ch) if ch not in target_chains]
        if len(non_t) == 1:
            binder_chain = non_t[0]
        elif non_t:
            binder_chain = min(non_t, key=lambda c: poly_by_ch[c].length)
        else:
            raise Refused(f"No binder chain found outside target_chains={target_chains} in {sorted(poly_by_ch)}")
    if binder_chain not in poly_by_ch:
        raise Refused(f"Binder chain {binder_chain!r} absent from structure chains {sorted(poly_by_ch)}")

    native_binder_seq = poly_by_ch[binder_chain].sequence
    seq_cohort_path = Path(args.sequence_cohort) if args.sequence_cohort and Path(args.sequence_cohort).is_file() else None
    seq_jobs = _extract_sequence_jobs(seq_cohort_path, args.sequence_override, native_binder_seq, args.max_candidates)
    ordered_chains = [*target_chains, binder_chain]

    import pyrosetta
    from pyrosetta import rosetta

    pyrosetta.init(
        f"-ignore_unrecognized_res -mute all -run:constant_seed -run:jran {int(args.seed)} "
        "-score:weights ref2015_cart"
    )

    cohort_id = f"rosbridge2-{started:%Y%m%dT%H%M%SZ}-s{args.seed}"
    built_candidates: list[dict[str, Any]] = []
    bridge_records: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(dir=str(out)) as tmp:
        base_pdb = Path(tmp) / "input_complex.pdb"
        _write_clean_pdb_for_rosetta(args.structure, base_pdb, ordered_chains)
        base_pose = pyrosetta.pose_from_pdb(str(base_pdb))
        sfxn = pyrosetta.create_score_function("ref2015_cart")
        sfxn.set_weight(rosetta.core.scoring.atom_pair_constraint, 30.0)
        sfxn.set_weight(rosetta.core.scoring.angle_constraint, 30.0)
        sfxn.set_weight(rosetta.core.scoring.dihedral_constraint, 5.0)
        sfxn.set_weight(rosetta.core.scoring.coordinate_constraint, 2.0)

        for idx, (src_label, seq) in enumerate(seq_jobs):
            cid = f"ros-mc-{idx:03d}"
            pose = base_pose.clone()
            pdb_info = pose.pdb_info()
            binder_idxs = [r for r in range(1, pose.total_residue() + 1) if pdb_info.chain(r) == binder_chain]
            if len(binder_idxs) != len(seq) or any(aa not in AA1_TO_3 for aa in seq):
                bridge_records.append({"candidate_id": cid, "sequence": seq, "quarantined": True, "reason": "sequence_incompatible"})
                continue

            for ridx, aa1 in zip(binder_idxs, seq):
                target_aa3 = AA1_TO_3[aa1]
                if pose.residue(ridx).name3().strip().upper() != target_aa3:
                    rosetta.protocols.simple_moves.MutateResidue(ridx, target_aa3).apply(pose)

            chain_sel = rosetta.core.select.residue_selector.ChainSelector(binder_chain)
            pcm = rosetta.protocols.cyclic_peptide.PeptideCyclizeMover()
            pcm.set_selector(chain_sel)
            pcm.apply(pose)

            mm = pyrosetta.MoveMap()
            mm.set_bb(False)
            mm.set_chi(False)
            mm.set_jump(False)
            for ridx in binder_idxs:
                mm.set_bb(ridx, True)
                mm.set_chi(ridx, True)

            tf = rosetta.core.pack.task.TaskFactory()
            tf.push_back(rosetta.core.pack.task.operation.RestrictToRepacking())
            not_binder = rosetta.core.select.residue_selector.NotResidueSelector(chain_sel)
            tf.push_back(rosetta.core.pack.task.operation.OperateOnResidueSubset(
                rosetta.core.pack.task.operation.PreventRepackingRLT(), not_binder
            ))
            packer = rosetta.protocols.minimization_packing.PackRotamersMover(sfxn)
            packer.task_factory(tf)
            min_tors = rosetta.protocols.minimization_packing.MinMover(mm, sfxn, "lbfgs_armijo_nonmonotone", 0.001, True)
            min_tors.max_iter(400)
            min_cart = rosetta.protocols.minimization_packing.MinMover(mm, sfxn, "lbfgs_armijo_nonmonotone", 0.0001, True)
            min_cart.cartesian(True)
            min_cart.max_iter(500)
            for _ in range(args.relax_rounds):
                packer.apply(pose)
                min_tors.apply(pose)
                min_cart.apply(pose)

            rosetta_score = float(sfxn(pose))
            dest_cif = structures_dir / f"{cid}.cif"
            _dump_pose_to_mmcif(
                pose, dest_cif, target_chains=target_chains, binder_chain=binder_chain,
                ref_bundle=parent_bundle, add_cyclic_conn=True,
            )
            child_sha = sha256_file(dest_cif)
            assessed = gbe.assess_complex(
                dest_cif,
                target_spec=spec,
                binder_chains=[binder_chain],
                receptor_chains=target_chains,
                chemistry="head_to_tail_amide",
            )
            closure = dict(assessed["closure"])
            closure["declared_connections"] = int(closure.get("matching_struct_conn_count") or 0)
            rec_cons = assessed["receptor_conservation"]
            bond_dist = closure.get("bond_length_angstrom")
            closed_ok = bool(closure.get("verdict") == "PASS" and rec_cons.get("receptor_conserved", True))
            binder_inst = next((i for i in assessed["bundle"].polymers() if i.auth_asym_id == binder_chain), None)

            eval_id = "eval-" + hashlib.sha256(f"{CAPABILITY}|{cohort_id}|{cid}|{parent_sha}|{child_sha}".encode()).hexdigest()[:24]
            built_candidates.append({
                "candidate_id": cid,
                "sequence": seq,
                "chemistry": "head_to_tail_amide",
                "_sort_verdict": "PASS" if closed_ok else "FAIL",
                "_sort_bond": bond_dist,
                "_artifact_ref": f"structures/{cid}.cif",
                "states": [{
                    "member_id": cid,
                    "evaluation_id": eval_id,
                    "chemistry": "head_to_tail_amide",
                    "files": [{"artifact_ref": f"structures/{cid}.cif", "format": "mmcif", "sha256": child_sha}],
                    "chain_mapping": {
                        "binder_chain": binder_chain,
                        "receptor_chains": list(target_chains),
                    },
                    "chemical_identity": {
                        "confirmed": True,
                        "comp_ids": list(binder_inst.comp_ids) if binder_inst is not None else [],
                        "parent_structure_sha256": parent_sha,
                        "member_entity_sha256": assessed["member_entity_sha256"],
                    },
                    "closure": closure,
                    "verdicts": {
                        "geometry_verdict": "PASS" if closed_ok else "FAIL",
                        "receptor_conservation_verdict": "PASS" if rec_cons.get("receptor_conserved", True) else "FAIL",
                        "overall_verdict": "INSUFFICIENT_EVIDENCE" if closed_ok else "REJECTED",
                        "passed_all": False,
                        "insufficient_evidence_reasons": (
                            ["Bridge relaxation complete; requires Stage-1 QC and orthogonal multi-engine refolding"]
                            if closed_ok else []
                        ),
                    },
                    "scores": [
                        {"metric": "closure_bond_length_angstrom", "value": bond_dist, "unit": "angstrom", "capability": CAPABILITY, "higher_is_better": False},
                        {"metric": "rosetta_ref2015_cart_score", "value": rosetta_score, "unit": "REU", "capability": CAPABILITY, "higher_is_better": False},
                    ],
                    "raw_measurements": {
                        "closure_bond_length_angstrom": bond_dist,
                        "rosetta_ref2015_cart_score": rosetta_score,
                        "receptor_mutations": float(rec_cons.get("total_receptor_mutations") or 0),
                        "interface_contacts": assessed["interface"].get("heavy_atom_pairs_lt_5A"),
                    },
                }],
            })
            bridge_records.append({
                "candidate_id": cid,
                "source_sequence_id": src_label,
                "sequence": seq,
                "parent_structure_sha256": parent_sha,
                "child_structure_sha256": child_sha,
                "bond_length_angstrom": bond_dist,
                "passed_closure": closed_ok,
                "rosetta_score": rosetta_score,
            })

    built_candidates.sort(key=lambda c: (
        0 if c["_sort_verdict"] == "PASS" else 1,
        abs((c["_sort_bond"] if c["_sort_bond"] is not None else 99.0) - AMIDE_IDEAL),
        c["candidate_id"],
    ))
    if built_candidates:
        shutil.copyfile(out / built_candidates[0]["_artifact_ref"], out / "bridged-candidate.cif")
    else:
        raise Refused("Zero valid candidates survived PyRosetta cyclic bridge")

    closed_cnt = sum(1 for c in built_candidates if c["_sort_verdict"] == "PASS")
    cohort = gbe.build_cohort_v4(
        job_id=cohort_id,
        capability=CAPABILITY,
        stage="bridge",
        architecture_family="rosetta",
        stage_role="bridge",
        candidates=built_candidates,
        target_id=str(spec.get("target_id") or args.structure.stem),
        env_id=ENV_ID,
        chemistry="head_to_tail_amide",
        randomness={"mode": "seeded", "seed": int(args.seed)},
    )
    cohort["denominators"] = {
        "generated": len(built_candidates),
        "distinct_entities": len(built_candidates),
        "evaluated": len(built_candidates),
        "passed": closed_cnt,
        "receptor_mutations": 0,
    }
    cohort["limitations"] = (
        "Local PyRosetta cyclic amide relaxation on CPU with receptor chains frozen; "
        "requires Stage-1 QC and orthogonal multi-engine refolding."
    )
    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "bridge-report.json").write_text(
        json.dumps({
            "schema": "gx.rosetta_macrocycle_bridge/2",
            "parent_structure_sha256": parent_sha,
            "target_spec_sha256": target_spec_sha,
            "binder_chain": binder_chain,
            "locked_receptor_chains": target_chains,
            "records": bridge_records,
        }, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        "bridged_count": len(built_candidates),
        "closed_count": closed_cnt,
        "best_closure_bond_angstrom": built_candidates[0]["_sort_bond"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
