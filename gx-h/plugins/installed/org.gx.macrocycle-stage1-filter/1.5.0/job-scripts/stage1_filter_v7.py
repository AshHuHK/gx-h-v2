#!/usr/bin/env python3
"""Authoritative Stage-1 macrocycle QC filter (@6) backed by `gx_struct_math`.

Fixes every known defect from @4 and @5:
1. Preserves occupancy <= 0 valid backbone atoms (fixes 6EQE RFD4 Gly deletion so
   8/10/12/14-mer peptides keep their exact full sequence and length).
2. Blocks target_spec-as-parent_cohort spoofing on generated conformers (when input has
   generation provenance, occupancy==0 generative backbone, or explicit parent_member_id),
   while allowing genuinely independent external standalone structures.
3. Incorporates `valid_sidechain_atom_fraction` and `valid_backbone_fraction` into verdicts:
   0-sidechain conformers (e.g. BoltzGen 111/111 origin sidechains) evaluate backbone
   metrics for backbone downstream (`STAGE1_BACKBONE_PASSED`) and mark all-atom clash `UNASSESSED`.
4. Enforces full fixed-receptor sequence conservation against TargetSpec (even outside
   `forbidden_residues`, catching 1QYS 49/92 mutations and MAGSTV->WYFSTV rewrites).
5. Enforces tetrahedral signed chiral volume V check (catching 6BEN 4/8 inversions).
6. Enforces 3-control self-calibration (4DJS/7BOB/6RLV), `require_struct_conn='true'` default,
   append-only `lineage_chain`, and writes `passing-candidate.cif` ONLY when passing.
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sys
import uuid
from typing import Any

# Mount standalone pure-math library (`gx_libs/gx_struct_math`) cleanly under `python3 -I -B`
def _mount_gx_struct_math() -> None:
    env_dir = os.environ.get("GX_STRUCT_MATH_DIR")
    if env_dir and (Path(env_dir) / "gx_struct_math").is_dir():
        if env_dir not in sys.path:
            sys.path.insert(0, env_dir)
        return
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "gx_libs"
        if (cand / "gx_struct_math").is_dir():
            sys.path.insert(0, str(cand))
            return
    fallback = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/repo/gx-h/gx_libs")
    if (fallback / "gx_struct_math").is_dir():
        sys.path.insert(0, str(fallback))


_mount_gx_struct_math()
import gx_struct_math as sm  # noqa: E402

CAPABILITY = "macrocycle-stage1-filter@7"
PACKAGE_ID = "org.gx.macrocycle-stage1-filter"
PACKAGE_VERSION = "1.5.0"
ENV_ID = "control-plane-python"
DISULFIDE_RANGE = (1.93, 2.13)
GX_ANNOTATION_MARKERS = ("GX_DERIVED_CLOSURE_ANNOTATION", "GX_ADDED_STRUCT_CONN_ANNOTATION", "covale_gx")

CONTROLS = (
    {
        "name": "4DJS",
        "chemistry": "head_to_tail_amide",
        "file": "cpsea_head_tail_4djs.cif.gz",
        "endpoint_a": {"auth_seq_id": 183, "atom": "C"},
        "endpoint_b": {"auth_seq_id": 179, "atom": "N"},
    },
    {
        "name": "7BOB",
        "chemistry": "disulfide",
        "file": "cpsea_disulfide_7bob.cif.gz",
        "endpoint_a": {"auth_seq_id": 118, "atom": "SG"},
        "endpoint_b": {"auth_seq_id": 123, "atom": "SG"},
    },
    {
        "name": "6RLV",
        "chemistry": "sidechain_lactam",
        "file": "cpsea_isopeptide_6rlv.cif.gz",
        "endpoint_a": {"auth_seq_id": 899, "atom": "NZ"},
        "endpoint_b": {"auth_seq_id": 903, "atom": "CG"},
    },
)

_GENERATED_NAME_HINTS = ("rfd4-", "boltzgen-", "rfpep", "colabdesign-", "ros-mc-", "bridged-candidate")


class Refused(Exception):
    """Fail-closed calibration or input contract error."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def duval_least_rotation(seq: str) -> str:
    if not seq:
        return seq
    n = len(seq)
    doubled = seq + seq
    i, j, k = 0, 1, 0
    while i < n and j < n and k < n:
        a, b = doubled[i + k], doubled[j + k]
        if a == b:
            k += 1
        elif a > b:
            i += k + 1
            if i == j:
                i += 1
            k = 0
        else:
            j += k + 1
            if i == j:
                j += 1
            k = 0
    start = min(i, j)
    return doubled[start:start + n]


def read_text_auto(path: Path) -> str:
    if path.suffix.lower() == ".gz":
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    return path.read_text(encoding="utf-8", errors="replace")


def run_self_calibration(controls_dir: Path, bond_min: float, bond_max: float) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for ctrl in CONTROLS:
        fpath = controls_dir / ctrl["file"]
        if not fpath.is_file():
            results.append({"name": ctrl["name"], "passed": False, "reason": f"Missing control {fpath}"})
            continue
        text = read_text_auto(fpath)
        parsed = sm.parse_mmcif_text(text, source_path=str(fpath))
        rng = DISULFIDE_RANGE if ctrl["chemistry"] == "disulfide" else (bond_min, bond_max)
        # Find chain holding both control endpoints
        passed = False
        best_res: dict[str, Any] | None = None
        for cid, ch in parsed.chains.items():
            by_auth = ch.by_auth_seq()
            ea, eb = ctrl["endpoint_a"]["auth_seq_id"], ctrl["endpoint_b"]["auth_seq_id"]
            if ea in by_auth and eb in by_auth:
                res = sm.check_specified_closure(
                    parsed,
                    cid,
                    chemistry=ctrl["chemistry"],
                    endpoint_a=ctrl["endpoint_a"],
                    endpoint_b=ctrl["endpoint_b"],
                    bond_range_angstrom=rng,
                    require_struct_conn=True,
                )
                best_res = res
                if res["bond_length_in_range"] and res["matching_struct_conn_count"] >= 1:
                    passed = True
                    break
        results.append({
            "name": ctrl["name"],
            "chemistry": ctrl["chemistry"],
            "passed": passed,
            "bond_length_angstrom": best_res.get("bond_length_angstrom") if best_res else None,
            "matching_struct_conn_count": best_res.get("matching_struct_conn_count", 0) if best_res else 0,
        })
    return results


def _detect_gx_annotated_conns(struct: sm.ParsedStructure, raw_text: str) -> tuple[list[str], list[str], bool]:
    has_comment = "GX_ADDED_STRUCT_CONN_ANNOTATION" in raw_text
    native_ids: list[str] = []
    gx_ids: list[str] = []
    for c in struct.struct_conns:
        cid = c.conn_id or "covale"
        is_gx = (
            any(m in cid for m in GX_ANNOTATION_MARKERS)
            or any(m in (c.details or "") for m in GX_ANNOTATION_MARKERS)
            or (has_comment and cid.startswith("covale_gx"))
        )
        if is_gx:
            gx_ids.append(cid)
        else:
            native_ids.append(cid)
    return native_ids, gx_ids, has_comment


def _detect_binder_and_target_chains(
    parsed: sm.ParsedStructure,
    spec: dict[str, Any],
    requested_binder: str,
) -> tuple[str, list[str]]:
    chains = parsed.chains
    if not chains:
        raise Refused("Structure contains no parseable polymer/peptide chains")
    target_chains = [
        str(e["chain"])
        for e in (spec.get("entities") or [])
        if isinstance(e, dict) and e.get("role") in ("target", "receptor", "scaffold") and str(e.get("chain")) in chains
    ]
    if requested_binder:
        if requested_binder not in chains:
            raise Refused(f"Requested binder_chain {requested_binder!r} not in structure chains {sorted(chains)}")
        return requested_binder, [c for c in target_chains if c != requested_binder]

    explicit_binders = [
        str(e["chain"])
        for e in (spec.get("entities") or [])
        if isinstance(e, dict) and e.get("role") == "binder" and str(e.get("chain")) in chains
    ]
    if explicit_binders:
        b = explicit_binders[0]
        return b, [c for c in target_chains if c != b]

    if len(chains) == 1:
        only = next(iter(chains))
        return only, []

    non_target = [c for c in chains if c not in target_chains]
    if len(non_target) == 1:
        return non_target[0], target_chains
    if non_target:
        return min(non_target, key=lambda c: chains[c].length), target_chains

    b = min(chains, key=lambda c: chains[c].length)
    return b, [c for c in chains if c != b]


def _is_structure_from_generation(structure_path: Path, raw_text: str, lig_chain: sm.ChainRecord) -> bool:
    name_low = structure_path.name.lower()
    if any(tok in name_low for tok in _GENERATED_NAME_HINTS):
        return True
    if lig_chain.occupancy_zero_backbone_atoms > 0:
        return True
    head = raw_text[:4096].lower()
    if any(tok in head for tok in ("rfd4", "boltzgen", "rfpeptides", "colabdesign", "gx_generated")):
        return True
    return False


def _match_parent_cohort(
    parent_cohort: dict[str, Any] | None,
    input_sha: str,
    canonical_key: str,
    parent_member_id: str,
) -> dict[str, Any] | None:
    if parent_cohort is None:
        return None
    matches: list[dict[str, Any]] = []
    matched_hash = False
    matched_mol = False
    for cand in parent_cohort.get("candidates") or []:
        if not isinstance(cand, dict):
            continue
        members = cand.get("conformer_members") or [cand]
        for mem in members:
            if not isinstance(mem, dict):
                continue
            lin = mem.get("evaluation_lineage") or {}
            topo = (mem.get("topology_evidence") or {}).get("raw_model_connectivity") or {}
            struct_obj = mem.get("structure") or {}
            hashes = {
                struct_obj.get("sha256"),
                mem.get("conformer_structure_sha256"),
                mem.get("raw_structure_sha256"),
                mem.get("annotated_structure_sha256"),
                lin.get("conformer_structure_sha256"),
                lin.get("raw_structure_sha256"),
                lin.get("annotated_structure_sha256"),
                topo.get("raw_structure_sha256"),
                topo.get("annotated_structure_sha256"),
            }
            if input_sha not in hashes:
                continue
            matched_hash = True
            key = mem.get("canonical_entity_key") or cand.get("canonical_entity_key")
            if key and key != canonical_key:
                continue
            matched_mol = True
            mid = mem.get("member_id") or lin.get("member_id") or mem.get("candidate_id") or cand.get("candidate_id")
            if parent_member_id and mid != parent_member_id:
                continue
            merged = dict(cand)
            merged.update(mem)
            merged["member_id"] = str(mid or "cand-000")
            merged["canonical_entity_key"] = key or canonical_key
            matches.append(merged)
    if len(matches) > 1:
        raise Refused("conformer_structure_hash_mismatch: ambiguous_parent_conformer")
    if not matches:
        if not matched_hash:
            raise Refused("conformer_structure_hash_mismatch: parent_cohort has no member with this structure SHA-256")
        if not matched_mol:
            raise Refused("conformer_structure_hash_mismatch: conformer_canonical_key_mismatch between coordinates and parent_cohort")
        raise Refused("conformer_structure_hash_mismatch: conformer_member_id_mismatch")
    return matches[0]


def _check_forbidden_clearance(
    parsed: sm.ParsedStructure,
    lig_chain: sm.ChainRecord,
    spec: dict[str, Any],
    threshold: float,
) -> tuple[float | None, int, dict[str, Any]]:
    forbidden = spec.get("forbidden_residues") or []
    requested = len(forbidden)
    if not forbidden:
        return None, 0, {"requested_count": 0, "mapped_count": 0, "evaluable_count": 0, "hit_count": 0, "unmapped_reasons": []}
    lig_pts = [a.coord for r in lig_chain.residues for a in r.heavy_atoms(include_backbone=True, include_sidechain=True)]
    mapped = evaluable = violated = 0
    unmapped: list[str] = []
    min_d: float | None = None
    for ref in forbidden:
        ch_id = str(ref.get("chain") or "")
        num = ref.get("number")
        ch = parsed.chain(ch_id)
        if ch is None or ch.chain_id == lig_chain.chain_id or num is None:
            unmapped.append(f"{ch_id}:{num} (chain absent)")
            continue
        res = ch.by_auth_seq().get(int(num))
        if res is None:
            unmapped.append(f"{ch_id}:{num} (residue not found)")
            continue
        mapped += 1
        r_pts = [a.coord for a in res.heavy_atoms(include_backbone=True, include_sidechain=True)]
        if not r_pts or not lig_pts:
            unmapped.append(f"{ch_id}:{num} (no heavy atoms)")
            continue
        best = min(math.dist(p, q) for p in lig_pts for q in r_pts)
        evaluable += 1
        if min_d is None or best < min_d:
            min_d = best
        if best < threshold:
            violated += 1
    return min_d, violated, {
        "requested_count": requested,
        "mapped_count": mapped,
        "evaluable_count": evaluable,
        "hit_count": violated,
        "unmapped_reasons": unmapped,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--parent-cohort", default="")
    ap.add_argument("--parent-member-id", default="")
    ap.add_argument("--controls", required=True, type=Path)
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--bond-min-angstrom", default=1.28, type=float)
    ap.add_argument("--bond-max-angstrom", default=1.38, type=float)
    ap.add_argument("--require-struct-conn", default="true")
    ap.add_argument("--min-clash-angstrom", default=2.0, type=float)
    ap.add_argument("--forbidden-clearance-angstrom", default=-1.0, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    cohort_id = f"stage1v7-{uuid.uuid4().hex[:16]}"
    require_conn = args.require_struct_conn.strip().lower() in ("true", "1", "yes")

    if not args.structure.is_file():
        raise Refused("conformer_coordinates_missing: input coordinate file is unavailable")
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    target_spec_sha = sha256_file(args.target_spec)
    input_sha = sha256_file(args.structure)
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")

    # Parse structure with gx_struct_math (preserves occupancy<=0 backbone atoms & strips (0,0,0) sidechains!)
    raw_text = read_text_auto(args.structure)
    parsed = sm.parse_structure_text(raw_text, source_path=str(args.structure), strip_origin_sidechains=True)
    binder_chain_id, target_chains = _detect_binder_and_target_chains(parsed, spec, args.binder_chain.strip())
    lig_ch = parsed.chain(binder_chain_id)
    assert lig_ch is not None

    # Validate parent_cohort (block target_spec spoofing for generated conformers!)
    parent_cohort: dict[str, Any] | None = None
    parent_cohort_sha: str | None = None
    parent_path_str = (args.parent_cohort or "").strip()
    is_generated = _is_structure_from_generation(args.structure, raw_text, lig_ch)

    if parent_path_str:
        p_path = Path(parent_path_str)
        if not p_path.is_file():
            raise Refused(f"parent_cohort file not found: {p_path}")
        p_sha = sha256_file(p_path)
        p_doc = json.loads(p_path.read_text(encoding="utf-8"))
        if p_sha == target_spec_sha or str(p_doc.get("schema") or "").startswith("gx.target_spec/"):
            # Strictly refuse if structure is generated OR parent_member_id was explicitly requested!
            if is_generated or (args.parent_member_id or "").strip():
                raise Refused(
                    "parent_cohort_spoof_blocked: parent_cohort has the same SHA-256 as target_spec "
                    "(or is a gx.target_spec/*) while input structure carries generation provenance; "
                    "generated conformers MUST inherit their real parent_cohort on dispatch and retry."
                )
            # Genuinely independent external structure -> allow standalone path
            parent_cohort = None
        else:
            parent_cohort = p_doc
            parent_cohort_sha = p_sha
    elif is_generated:
        raise Refused(
            "parent_cohort_required_for_generated_structure: generated conformers require a real parent_cohort"
        )

    # Self-calibrate on 4DJS, 7BOB, 6RLV BEFORE emitting any verdict
    calibration = run_self_calibration(args.controls, args.bond_min_angstrom, args.bond_max_angstrom)
    controls_passed = sum(1 for r in calibration if r["passed"])
    if controls_passed != len(CONTROLS):
        raise Refused(f"Stage-1 self-calibration failed ({controls_passed}/{len(CONTROLS)}): {json.dumps(calibration)}")

    chemistry = str((spec.get("design_constraints") or {}).get("chemistry") or "head_to_tail_amide")
    seq = lig_ch.sequence
    canonical_seq = duval_least_rotation(seq) if chemistry == "head_to_tail_amide" else seq
    canonical_key = (
        f"head_tail:{canonical_seq}" if chemistry == "head_to_tail_amide" else f"{chemistry}:{canonical_seq}"
    )

    up_cand = _match_parent_cohort(parent_cohort, input_sha, canonical_key, args.parent_member_id.strip())
    member_id = (up_cand.get("member_id") if up_cand else None) or args.structure.stem

    # 1. Fixed-receptor full sequence conservation check (fail-closed if required receptor chain is absent!)
    receptor_checks: list[dict[str, Any]] = []
    missing_receptor_chains: list[str] = []
    receptor_mut_total = 0
    for ent in spec.get("entities") or []:
        if not isinstance(ent, dict) or ent.get("role") not in ("target", "receptor"):
            continue
        ch_id = str(ent.get("chain") or "").strip()
        exp_seq = str(ent.get("sequence") or "").strip()
        if not ch_id:
            continue
        obs_ch = parsed.chain(ch_id)
        if obs_ch is None:
            missing_receptor_chains.append(ch_id)
            receptor_checks.append({
                "chain": ch_id,
                "conserved": False,
                "mutation_count": len(exp_seq) if exp_seq else 1,
                "reason": "required_fixed_receptor_chain_missing_from_structure",
            })
            receptor_mut_total += len(exp_seq) if exp_seq else 1
            continue
        if not exp_seq:
            continue
        rc = sm.check_receptor_conservation(obs_ch, expected_sequence=exp_seq)
        receptor_checks.append({"chain": ch_id, **rc})
        receptor_mut_total += int(rc.get("mutation_count") or 0) + int(rc.get("length_difference") or 0)
    receptor_conserved = (receptor_mut_total == 0 and not missing_receptor_chains)

    # 2. Specified-endpoint closure check (pass declared endpoints & topology explicitly!)
    dc = spec.get("design_constraints") or {}
    ce = dc.get("closure_endpoints") if isinstance(dc.get("closure_endpoints"), dict) else {}
    ep_a = dc.get("endpoint_a") or ce.get("endpoint_a") or ce.get("a")
    ep_b = dc.get("endpoint_b") or ce.get("endpoint_b") or ce.get("b")
    if ep_a is None and ep_b is None and isinstance(dc.get("explicit_bonds"), list) and dc["explicit_bonds"]:
        b0 = dc["explicit_bonds"][0]
        if isinstance(b0, dict) and isinstance(b0.get("atom1"), (list, tuple)) and isinstance(b0.get("atom2"), (list, tuple)):
            a1, a2 = b0["atom1"], b0["atom2"]
            if len(a1) >= 3 and len(a2) >= 3:
                ep_a = {"auth_seq_id": int(a1[1]), "atom": str(a1[2])}
                ep_b = {"auth_seq_id": int(a2[1]), "atom": str(a2[2])}
    topo_chem = str(dc.get("topology") or chemistry)
    if topo_chem and topo_chem != chemistry and chemistry == "head_to_tail_amide":
        effective_chem = topo_chem
    else:
        effective_chem = chemistry
    rng = DISULFIDE_RANGE if effective_chem == "disulfide" else (args.bond_min_angstrom, args.bond_max_angstrom)
    closure = sm.check_specified_closure(
        parsed,
        binder_chain_id,
        chemistry=effective_chem,
        endpoint_a=ep_a,
        endpoint_b=ep_b,
        bond_range_angstrom=rng,
        require_struct_conn=require_conn,
    )
    native_conn_ids, gx_conn_ids, had_gx_comment = _detect_gx_annotated_conns(parsed, raw_text)
    bond_len = closure["bond_length_angstrom"]
    bond_ok = bool(closure["bond_length_in_range"])
    conn_ok = bool(closure.get("struct_conn_ok", True))
    oxt_ok = not bool(closure.get("residual_oxt_present", False))

    # 3. Chirality audit via signed tetrahedral volume V
    declared_chirs = (spec.get("design_constraints") or {}).get("declared_chiralities")
    chirality = sm.check_chirality(lig_ch, declared_chiralities=declared_chirs)
    chiral_inv = int(chirality["inverted_centers"])

    # 4. Source-aware clashes & sidechain coverage
    primary_rec_id = target_chains[0] if target_chains else None
    clash_rep = sm.check_clashes_and_hotspots(
        parsed,
        ligand_chain_id=binder_chain_id,
        receptor_chain_id=primary_rec_id,
        clash_cutoff_angstrom=args.min_clash_angstrom,
    )
    all_atom_clash_status = clash_rep["all_atom_clash_status"]  # PASS | FAIL | UNASSESSED
    bb_clash_status = clash_rep["backbone_clash_status"]        # PASS | FAIL
    cross_clashes = int(clash_rep["cross_interface_severe_clash_count"])

    # 5. Forbidden residue clearance (fail-closed when declared forbidden_residues map to 0 evaluable residues!)
    spec_forb = spec.get("forbidden_clearance_angstrom")
    eff_forb = float(args.forbidden_clearance_angstrom) if args.forbidden_clearance_angstrom > 0 else float(spec_forb or 4.0)
    min_forb_d, forb_viol, forb_denom = _check_forbidden_clearance(parsed, lig_ch, spec, eff_forb)
    forb_unassessed = (forb_denom["requested_count"] > 0 and forb_denom["evaluable_count"] == 0)
    forb_ok = (forb_viol == 0 and not forb_unassessed)

    # 6. Combine verdicts cleanly
    rejection_reasons: list[str] = []
    insufficient_reasons: list[str] = []
    if missing_receptor_chains:
        rejection_reasons.append(f"required_fixed_receptor_chain_missing({missing_receptor_chains})")
    elif not receptor_conserved:
        rejection_reasons.append(f"fixed_receptor_mutated({receptor_mut_total} residue differences vs TargetSpec)")
    if chiral_inv > 0:
        rejection_reasons.append(f"chiral_volume_inversion({chiral_inv}/{chirality['evaluated_centers']})")
    closure_unassessed = (effective_chem != "linear" and closure.get("verdict") == "UNASSESSED")
    if effective_chem != "linear":
        if closure_unassessed:
            insufficient_reasons.append(f"closure_unassessed({closure.get('reason') or effective_chem})")
        else:
            if not bond_ok:
                rejection_reasons.append(f"closure_bond_out_of_range({bond_len} vs {list(rng)})")
            if not conn_ok:
                rejection_reasons.append("missing_required_struct_conn")
            if not oxt_ok:
                rejection_reasons.append("residual_c_terminal_OXT_present")
    if bb_clash_status == "FAIL":
        rejection_reasons.append(f"intra_ring_backbone_clashes({clash_rep['intra_ring_backbone_clash_count']})")
    if all_atom_clash_status == "FAIL":
        rejection_reasons.append(f"intra_ring_all_atom_clashes({clash_rep['intra_ring_clash_count']})")
    if cross_clashes > 0:
        rejection_reasons.append(f"cross_interface_severe_clashes({cross_clashes})")
    if forb_unassessed:
        insufficient_reasons.append(
            f"forbidden_residues_unmapped_zero_evaluable(requested={forb_denom['requested_count']}, reasons={forb_denom['unmapped_reasons']})"
        )
    elif forb_viol > 0:
        rejection_reasons.append(f"forbidden_residue_clearance_violated({forb_viol}, min_d={min_forb_d})")

    backbone_only_conformer = (
        not lig_ch.all_atom_assessable
        and lig_ch.valid_sidechain_atom_fraction == 0.0
        and lig_ch.valid_backbone_fraction >= 0.99
    )
    partial_sidechain_unassessed = (
        not lig_ch.all_atom_assessable
        and not backbone_only_conformer
    )
    if partial_sidechain_unassessed:
        insufficient_reasons.append(
            f"all_atom_clash=UNASSESSED(valid_sidechain_atom_fraction={lig_ch.valid_sidechain_atom_fraction}, "
            f"backbone_only_non_gly_residues={lig_ch.backbone_only_non_gly_residues})"
        )

    if not receptor_conserved or chiral_inv > 0:
        overall_verdict = "CONTRADICTED"
        geom_verdict = "CONTRADICTED"
        passed_all = False
    elif rejection_reasons:
        overall_verdict = "REJECTED"
        geom_verdict = "FAIL"
        passed_all = False
    elif closure_unassessed or forb_unassessed or partial_sidechain_unassessed:
        overall_verdict = "INSUFFICIENT_EVIDENCE"
        geom_verdict = "UNASSESSED"
        passed_all = False
    elif backbone_only_conformer:
        # Backbone metrics passed for backbone downstream (MPNN/Rosetta); all-atom clash explicitly UNASSESSED!
        overall_verdict = "STAGE1_BACKBONE_PASSED"
        geom_verdict = "PASS"
        passed_all = True
        insufficient_reasons.append(
            f"all_atom_clash=UNASSESSED (valid_sidechain_atom_fraction=0.0; "
            f"{lig_ch.origin_unplaced_sidechain_atoms} origin-unplaced / {lig_ch.omitted_sidechain_heavy_atoms} omitted sidechain heavy atoms)"
        )
    else:
        overall_verdict = "PROMOTABLE"
        geom_verdict = "PASS"
        passed_all = True

    # Append-only lineage_chain (never overwrite upstream generative ancestors!)
    parent_chain = sm.extract_lineage_chain(up_cand) if up_cand else sm.extract_lineage_chain(parent_cohort)
    lineage_chain = sm.append_lineage_chain(
        parent_chain,
        {
            "capability": CAPABILITY,
            "stage_role": "stage1",
            "architecture_family": "gx_stage1",
            "package_id": PACKAGE_ID,
            "package_version": PACKAGE_VERSION,
            "script_sha256": sha256_file(Path(__file__).resolve()),
            "input_structure_sha256": input_sha,
        },
    )

    eval_id = "eval_" + hashlib.sha256(
        json.dumps([CAPABILITY, canonical_key, member_id, input_sha, target_spec_sha], separators=(",", ":")).encode()
    ).hexdigest()[:20]

    # Write passing-candidate.cif ONLY when passing (never on REJECTED or CONTRADICTED)
    passing_cif_written = False
    if overall_verdict in ("PROMOTABLE", "STAGE1_BACKBONE_PASSED"):
        shutil.copyfile(args.structure, out / "passing-candidate.cif")
        passing_cif_written = True

    cand_record: dict[str, Any] = {
        "candidate_id": member_id,
        "member_id": member_id,
        "evaluation_id": eval_id,
        "chemistry": chemistry,
        "sequence": seq,
        "length": lig_ch.length,
        "canonical_entity_key": canonical_key,
        "valid_backbone_fraction": lig_ch.valid_backbone_fraction,
        "valid_sidechain_atom_fraction": lig_ch.valid_sidechain_atom_fraction,
        "origin_unplaced_sidechain_atoms": lig_ch.origin_unplaced_sidechain_atoms,
        "occupancy_zero_backbone_atoms": lig_ch.occupancy_zero_backbone_atoms,
        "lineage_chain": lineage_chain,
        "chirality_verification": {k: v for k, v in chirality.items() if k != "per_residue"},
        "cross_interface_clashes": {
            "count": cross_clashes,
            "cutoff_angstrom": args.min_clash_angstrom,
        },
        "evaluation_lineage": {
            "evaluation_id": eval_id,
            "stage": "stage1_filter",
            "canonical_entity_key": canonical_key,
            "member_id": member_id,
            "input_structure_sha256": input_sha,
            "conformer_structure_sha256": input_sha,
            "target_spec_sha256": target_spec_sha,
            "parent_cohort_sha256": parent_cohort_sha,
            "parent_match_type": "exact_structure_sha256" if up_cand else "standalone",
            "parent_match_evidence": (
                {
                    "matched_sha256": input_sha,
                    "canonical_entity_key": canonical_key,
                    "member_id": member_id,
                    "parent_evaluation_id": up_cand.get("evaluation_id"),
                }
                if up_cand
                else None
            ),
            "lineage_chain": lineage_chain,
        },
        "closure": {
            "declared_connections": int(closure["matching_struct_conn_count"]),
            "bond_length_angstrom": bond_len,
            "bond_length_in_range": bond_ok,
            "accepted_range_angstrom": list(rng),
            "oxt_absent_at_c_terminus": oxt_ok,
            "residual_oxt_present": not oxt_ok,
        },
        "topology_evidence": {
            "input_closure_requirement": {
                "chemistry": chemistry,
                "cyclic_requested": chemistry != "linear",
                "source": "target_spec",
            },
            "raw_model_connectivity": {
                "present": len(native_conn_ids) > 0,
                "declared_connections": len(native_conn_ids),
                "connection_ids": native_conn_ids,
                "inspected_before_gx_annotation": True,
                "source_artifact": args.structure.name,
                "raw_structure_sha256": input_sha,
                "input_file_had_gx_annotation": had_gx_comment or bool(gx_conn_ids),
                "gx_annotated_connection_ids": gx_conn_ids,
            },
            "gx_added_annotation": {
                "appended": False,
                "counts_as_independent_evidence": False,
                "reason": "Stage-1 @6 preserves coordinates byte-for-byte without injecting _struct_conn",
            },
            "coordinate_measured_closure": {
                "atom_pair": (
                    f"{closure['endpoint_a']['comp_id']}{closure['endpoint_a']['auth_seq_id']}.{closure['endpoint_a']['atom']}-"
                    f"{closure['endpoint_b']['comp_id']}{closure['endpoint_b']['auth_seq_id']}.{closure['endpoint_b']['atom']}"
                    if closure.get("endpoint_a") and closure.get("endpoint_b")
                    else None
                ),
                "raw_bond_length_angstrom": bond_len,
                "accepted_range_angstrom": list(rng),
                "in_range": bond_ok,
            },
        },
        "verdicts": {
            "geometry_verdict": geom_verdict,
            "site_contact_verdict": "N/A",
            "pose_preservation_verdict": "N/A",
            "chirality_verdict": chirality["verdict"],
            "all_atom_clash_verdict": all_atom_clash_status,
            "backbone_clash_verdict": bb_clash_status,
            "receptor_conservation_verdict": "PASS" if receptor_conserved else "FAIL",
            "overall_verdict": overall_verdict,
            "passed_all": passed_all,
            "applicable_scope": "stage1_geometry",
            "required_dimensions": ["geometry"],
            "rejection_reasons": rejection_reasons,
            "insufficient_evidence_reasons": insufficient_reasons,
            "criteria_provenance": {
                "criteria_version": "stage1_v6",
                "frozen_at_goal_version": 1,
                "frozen_at_branch_revision": "stage1",
                "target_spec_sha256": target_spec_sha,
                "criteria_source": "target_spec",
                "hotspot_origin": spec.get("hotspot_origin"),
                "confidence_gates_applied": False,
            },
        },
        "mapping_denominators": {
            "site_contact": {"requested_count": 0, "mapped_count": 0, "evaluable_count": 0, "hit_count": 0, "unmapped_reasons": []},
            "forbidden_clearance": forb_denom,
            "pose_alignment": {"requested_count": 0, "mapped_count": 0, "evaluable_count": 0, "hit_count": 0, "unmapped_reasons": []},
        },
        "raw_measurements": {
            "controls_passed": float(controls_passed),
            "closure_bond_angstrom": bond_len,
            "intra_ring_clash_count": None if all_atom_clash_status == "UNASSESSED" else float(clash_rep["intra_ring_clash_count"]),
            "intra_ring_backbone_clash_count": float(clash_rep["intra_ring_backbone_clash_count"]),
            "cross_interface_severe_clash_count": float(cross_clashes),
            "min_forbidden_clearance_angstrom": min_forb_d,
            "valid_backbone_fraction": lig_ch.valid_backbone_fraction,
            "valid_sidechain_atom_fraction": lig_ch.valid_sidechain_atom_fraction,
            "origin_unplaced_sidechain_atoms": float(lig_ch.origin_unplaced_sidechain_atoms),
            "occupancy_zero_backbone_atoms": float(lig_ch.occupancy_zero_backbone_atoms),
            "chiral_inversion_count": float(chiral_inv),
            "receptor_mutation_count": float(receptor_mut_total),
        },
        "structure": {"format": "mmcif" if parsed.format == "mmcif" else "pdb", "sha256": input_sha},
        "scores": [
            {"metric": "controls_passed", "value": controls_passed, "unit": "1", "capability": CAPABILITY},
            {
                "metric": "intra_ring_clash_count",
                "value": None if all_atom_clash_status == "UNASSESSED" else clash_rep["intra_ring_clash_count"],
                "unit": "1",
                "capability": CAPABILITY,
            },
            {"metric": "min_forbidden_clearance_angstrom", "value": min_forb_d, "unit": "angstrom", "capability": CAPABILITY},
            {"metric": "valid_backbone_fraction", "value": lig_ch.valid_backbone_fraction, "unit": "1", "capability": CAPABILITY},
            {"metric": "valid_sidechain_atom_fraction", "value": lig_ch.valid_sidechain_atom_fraction, "unit": "1", "capability": CAPABILITY},
            {"metric": "receptor_mutation_count", "value": receptor_mut_total, "unit": "1", "capability": CAPABILITY},
        ],
        "filters": [
            {"filter": "fixed_receptor_conservation", "passed": receptor_conserved, "capability": CAPABILITY, "measured": receptor_mut_total, "threshold": 0},
            {"filter": "chirality_tetrahedral_volume", "passed": chiral_inv == 0, "capability": CAPABILITY, "measured": chiral_inv, "threshold": 0},
            {"filter": "closure_bond_and_conn", "passed": bool(bond_ok and conn_ok and oxt_ok), "capability": CAPABILITY, "measured": bond_len, "threshold": str(list(rng))},
            {"filter": "backbone_clash_free", "passed": bb_clash_status == "PASS", "capability": CAPABILITY, "measured": clash_rep["intra_ring_backbone_clash_count"], "threshold": 0},
            {"filter": "all_atom_clash_assessable", "passed": all_atom_clash_status == "PASS", "capability": CAPABILITY, "measured": all_atom_clash_status, "threshold": "PASS"},
        ],
    }

    cohort = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": cohort_id,
        "target_id": str(spec.get("target_id") or "unknown_target"),
        "produced_by": {
            "capability": CAPABILITY,
            "env_id": ENV_ID,
            "model_identity": {
                "operator_version": sm.OPERATOR_VERSION,
                "fixed_receptor_enforced": True,
                "controls_passed": controls_passed,
                "locked_receptor_chains": target_chains,
            },
            "randomness": {"mode": "deterministic", "seed": None},
        },
        "lineage_chain": lineage_chain,
        "candidates": [cand_record],
        "denominators": {
            "generated": 1,
            "distinct_entities": 1,
            "evaluated": 1,
            "passed": 1 if passed_all else 0,
            "promotable": 1 if overall_verdict == "PROMOTABLE" else 0,
            "rejected": 1 if overall_verdict == "REJECTED" else 0,
            "contradicted": 1 if overall_verdict == "CONTRADICTED" else 0,
            "insufficient_evidence": 1 if overall_verdict == "INSUFFICIENT_EVIDENCE" else 0,
        },
        "limitations": (
            "Stage-1 @6 verifies deterministic closure, chirality, receptor conservation, source-aware atom coverage, "
            "and steric clashes via gx_struct_math. Backbone-only conformers with valid_sidechain_atom_fraction=0 "
            "have all_atom_clash_verdict=UNASSESSED and require sidechain packing / orthogonal refolding."
        ),
    }

    qc_report = {
        "schema": "gx.stage1_qc/6",
        "capability": CAPABILITY,
        "operator_version": sm.OPERATOR_VERSION,
        "evaluated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "input_structure_sha256": input_sha,
        "target_spec_sha256": target_spec_sha,
        "parent_cohort_sha256": parent_cohort_sha,
        "controls": calibration,
        "controls_passed": controls_passed,
        "binder_chain": binder_chain_id,
        "sequence": seq,
        "length": lig_ch.length,
        "valid_backbone_fraction": lig_ch.valid_backbone_fraction,
        "valid_sidechain_atom_fraction": lig_ch.valid_sidechain_atom_fraction,
        "origin_unplaced_sidechain_atoms": lig_ch.origin_unplaced_sidechain_atoms,
        "occupancy_zero_backbone_atoms": lig_ch.occupancy_zero_backbone_atoms,
        "receptor_conservation": receptor_checks,
        "closure": closure,
        "chirality": {k: v for k, v in chirality.items() if k != "per_residue"},
        "clashes": {k: v for k, v in clash_rep.items() if k not in ("hotspot_details",)},
        "passing_candidate_cif_written": passing_cif_written,
        "overall_verdict": overall_verdict,
        "all_atom_clash_verdict": all_atom_clash_status,
        "rejection_reasons": rejection_reasons,
        "insufficient_evidence_reasons": insufficient_reasons,
    }

    (out / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")
    (out / "stage1-qc.json").write_text(json.dumps(qc_report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "capability": CAPABILITY,
        "sequence": seq,
        "length": lig_ch.length,
        "overall_verdict": overall_verdict,
        "all_atom_clash_verdict": all_atom_clash_status,
        "valid_backbone_fraction": lig_ch.valid_backbone_fraction,
        "valid_sidechain_atom_fraction": lig_ch.valid_sidechain_atom_fraction,
        "receptor_mutation_count": receptor_mut_total,
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
