#!/usr/bin/env python3
"""OpenDDE-v2 1B Biomolecular Foundation Model runner backing two atomic GX capabilities:
  - `opendde-v2-generate@3`: Epitope-conditioned X-masked CDR/VHH/Fab backbone generation (`opendde_v2_co.pt`).
  - `opendde-v2-cofold-eval@3`: Full-sequence antibody-antigen co-folding & interface scoring (`opendde_v2.pt`).

Uses shared `gx_bio_entity` (>=1.2.0) TargetSpecV2 resolution + strict Draft 2020-12 `gx.candidate_cohort/4`
emission + V4 structured cohort handoff reader (supporting chain-ID remapping & lineage propagation),
verified by `org.gx.bio-verifier@3.1.0`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

import gx_bio_entity as gbe

CAPABILITY_GENERATE = "opendde-v2-generate@3"
CAPABILITY_COFOLD = "opendde-v2-cofold-eval@3"
ENV_ID = "gx-opendde2"

WEIGHT_SHA = {
    "opendde_v2_co.pt": "230f9e30e3075ab31d8ccc8fabc27042b78f82d4c58202d435ddd5681c82c27d",
    "opendde_v2.pt": "7befb64c6007abc3c76bad105e9bb9ab44130eab937e82b85d4f65d4662fe492",
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_fasta(path: Path) -> dict[str, str]:
    out: dict[str, list[str]] = {}
    cur = None
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith(">"):
            cur = line[1:].split()[0]
            out[cur] = []
        elif cur is not None:
            out[cur].append(line)
    return {k: "".join(v).upper() for k, v in out.items() if v}


def _mask_cdrh3_heuristic(seq: str) -> str:
    """Mask CDR-H3 between conserved Cys (Y[YF]C..) and WG[QK]G framework-4 motif with 'X'."""
    m = re.search(r"(Y[YFC]C[A-Z]{2})([A-Z]{4,24})(WG[QKR]G)", seq)
    if m:
        return seq[:m.start(2)] + ("X" * len(m.group(2))) + seq[m.end(2):]
    if len(seq) > 108:
        return seq[:96] + ("X" * 10) + seq[106:]
    return seq


def _is_cofold_sequence_available(h_s: str, l_s: str, ag_s: str) -> bool:
    """Unified cofold sequence availability check across cohort, FASTA, and structure routes.

    Preserves internal receptor 'X' (e.g. coordinate UNK in KVFXRCELA) while marking X-masked
    binder designs (requiring inverse folding) or all-X antigens unavailable before dispatch.
    """
    return bool(h_s and ag_s) and ("X" not in h_s) and ("X" not in l_s) and not (set(ag_s) <= {"X"})


def _bound_schema_id(raw: str, *, max_len: int = 128, suffix: str = "") -> str:
    """Deterministically bound an identifier + suffix to schema `maxLength` (<= 128 chars)."""
    full = f"{raw}{suffix}"
    if len(full) <= max_len:
        return full
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()[:10]
    keep = max(1, max_len - len(suffix) - len(digest) - 1)
    return f"{raw[:keep]}_{digest}{suffix}"


def _allocate_unique_member_and_eval_ids(
    raw_base: str,
    *,
    occ_idx: int,
    used_member_ids: set[str],
    used_eval_ids: set[str],
) -> tuple[str, str]:
    """Allocate deterministic, schema-bounded (`<=128` chars), guaranteed-terminating (member_id, evaluation_id)."""
    base = _bound_schema_id(raw_base, max_len=128)
    cand_mid = base
    cand_eid = _bound_schema_id(cand_mid, max_len=128, suffix="_eval")
    counter = 0
    while cand_mid in used_member_ids or cand_eid in used_eval_ids:
        counter += 1
        tag = f"__occ{occ_idx}" if counter == 1 else f"__occ{occ_idx}_{counter}"
        cand_mid = _bound_schema_id(raw_base, max_len=128, suffix=tag)
        cand_eid = _bound_schema_id(cand_mid, max_len=128, suffix="_eval")
    used_member_ids.add(cand_mid)
    used_eval_ids.add(cand_eid)
    return cand_mid, cand_eid


def extract_cofold_candidates_from_cohort(
    cohort_doc: Mapping[str, Any],
    *,
    default_ag: str = "",
    frozen_target_ag: str = "",
    frozen_target_ag_by_chain: Mapping[str, str] | None = None,
    declared_target_chains: Sequence[str] = (),
    preferred_receptor_chain: str = "",
    max_candidates: int = 4,
) -> list[dict[str, Any]]:
    """Extract co-fold evaluation candidates from a strict `gx.candidate_cohort/4` document.

    Supports:
      - V4 structured `chain_mapping` (`binder_chains`, `receptor_chains`, `chain_sequences`)
        with arbitrary chain IDs (e.g. `B/A/C` remapped to OpenDDE's `H/L/A`).
      - V4 `lineage_chain` and `produced_by.model_identity` provenance extraction.
      - Backward-compatible fallback to legacy flat `heavy_sequence` / `light_sequence` fields.
    """
    if not isinstance(cohort_doc, Mapping) or not isinstance(cohort_doc.get("candidates"), list):
        return []
    produced_by = cohort_doc.get("produced_by") if isinstance(cohort_doc.get("produced_by"), Mapping) else {}
    model_id = produced_by.get("model_identity") if isinstance(produced_by.get("model_identity"), Mapping) else {}
    top_cm = cohort_doc.get("chain_mapping") if isinstance(cohort_doc.get("chain_mapping"), Mapping) else {}
    top_lineage = cohort_doc.get("lineage_chain") if isinstance(cohort_doc.get("lineage_chain"), list) else []

    upstream_cap = str(produced_by.get("capability") or model_id.get("capability") or "")
    upstream_arch = str(
        produced_by.get("architecture_family")
        or model_id.get("architecture_family")
        or (top_lineage[-1].get("architecture_family") if top_lineage and isinstance(top_lineage[-1], Mapping) else "")
        or ""
    )

    items: list[dict[str, Any]] = []
    for idx, c in enumerate(cohort_doc["candidates"][:max_candidates]):
        if not isinstance(c, Mapping):
            continue
        # Resolve against PRIMARY candidate record first (exact parity with verify_cli._iter_member_records!),
        # and fail closed if inner role narrowing or conflicting conformer_members declarations exist!
        resolved_cm = gbe.resolve_cohort_member_chain_mapping(cohort_doc, c, None)
        if resolved_cm["contradictions"]:
            raise ValueError(
                f"Candidate {c.get('candidate_id')!r} has contradictory chain_mapping: {resolved_cm['contradictions']}"
            )
        for cm_member in (c.get("conformer_members") or ()) if isinstance(c.get("conformer_members"), list) else ():
            if not isinstance(cm_member, Mapping):
                continue
            alt_cm = gbe.resolve_cohort_member_chain_mapping(cohort_doc, c, cm_member)
            if alt_cm["contradictions"]:
                raise ValueError(
                    f"Candidate {c.get('candidate_id')!r} conformer has contradictory chain_mapping: {alt_cm['contradictions']}"
                )
            if (
                alt_cm["binder_chains"] != resolved_cm["binder_chains"]
                or alt_cm["receptor_chains"] != resolved_cm["receptor_chains"]
            ):
                raise ValueError(
                    f"Candidate {c.get('candidate_id')!r} conformer roles conflict with primary candidate roles"
                )
            for ck, cv in alt_cm["chain_sequences"].items():
                if ck in resolved_cm["chain_sequences"] and resolved_cm["chain_sequences"][ck] != cv:
                    raise ValueError(
                        f"Candidate {c.get('candidate_id')!r} conformer sequence conflicts on chain {ck!r}"
                    )
        cseqs = dict(resolved_cm["chain_sequences"])
        binder_ids = list(resolved_cm["binder_chains"])
        rec_ids = list(resolved_cm["receptor_chains"])

        h_s = ""
        l_s = ""
        ag_s = ""
        source_chain_map: dict[str, str] = {}

        if binder_ids and cseqs:
            h_cid = binder_ids[0]
            h_s = cseqs.get(h_cid, "").strip().upper()
            source_chain_map["H"] = h_cid
            if len(binder_ids) >= 2:
                l_cid = binder_ids[1]
                l_s = cseqs.get(l_cid, "").strip().upper()
                source_chain_map["L"] = l_cid
                if not l_s:
                    raise ValueError(
                        f"Candidate {c.get('candidate_id')!r} declares paired binder_chains={binder_ids} "
                        f"but resolved sequence for light chain {l_cid!r} is missing"
                    )

        pref_rc = preferred_receptor_chain.strip()
        # Unified source-to-output forward map (target_chain_map + receptor entries from source_chain_map)
        fwd_tmap = {
            str(k).strip(): str(v).strip()
            for k, v in (resolved_cm.get("effective_target_chain_map") or resolved_cm.get("target_chain_map") or {}).items()
            if str(k).strip() and str(v).strip()
        }
        target_map_rev = {v: k for k, v in fwd_tmap.items()}
        ft_by_chain = {
            str(k).strip(): str(v).strip().upper()
            for k, v in (frozen_target_ag_by_chain or {}).items()
            if str(k).strip() and str(v).strip()
        }
        decl_targets = [str(c).strip() for c in declared_target_chains if str(c).strip()]
        if not decl_targets and ft_by_chain:
            decl_targets = list(ft_by_chain.keys())
        has_declared_targets = bool(decl_targets)
        chosen_rcid = ""
        chosen_src_tc = ""
        if rec_ids:
            if pref_rc:
                # Honor --antigen-chain strictly in source/reference namespace FIRST (forward map before
                # literal output chain ID so swapped maps like C->A, S->C NEVER pick S when C is requested!).
                mapped_out = fwd_tmap.get(pref_rc)
                if mapped_out and mapped_out in rec_ids:
                    chosen_rcid = mapped_out
                    chosen_src_tc = pref_rc
                elif pref_rc in rec_ids and (pref_rc not in target_map_rev or target_map_rev[pref_rc] == pref_rc):
                    chosen_rcid = pref_rc
                    chosen_src_tc = pref_rc
                elif (
                    len(rec_ids) == 1
                    and frozen_target_ag
                    and cseqs.get(rec_ids[0], "").strip().upper() == frozen_target_ag.strip().upper()
                ):
                    # Uniquely sequence-confirmed single receptor (e.g. relabeled A with matching 129aa C)
                    chosen_rcid = rec_ids[0]
                    chosen_src_tc = pref_rc
                else:
                    raise ValueError(
                        f"Candidate {c.get('candidate_id')!r} receptor_chains={rec_ids} does not contain requested antigen_chain={pref_rc!r}"
                    )
            elif len(rec_ids) == 1:
                chosen_rcid = rec_ids[0]
                chosen_src_tc = target_map_rev.get(chosen_rcid, chosen_rcid)
                if len(decl_targets) > 1 and chosen_src_tc not in decl_targets:
                    # Multiple declared targets and single receptor with no explicit mapping -> ambiguous unless sequence matches uniquely
                    rseq_only = cseqs.get(chosen_rcid, "").strip().upper()
                    matches = [tc for tc, ts in ft_by_chain.items() if rseq_only and ts == rseq_only]
                    if len(matches) == 1:
                        chosen_src_tc = matches[0]
                    else:
                        raise ValueError(
                            f"Candidate {c.get('candidate_id')!r} single receptor {chosen_rcid!r} is ambiguous across multiple TargetSpec targets {decl_targets}"
                        )
            else:
                # Multiple receptors without explicit antigen_chain:
                # Decide from DECLARED targets first (NEVER from which optional sequence field happened to be populated!)
                if len(decl_targets) > 1:
                    raise ValueError(
                        f"Candidate {c.get('candidate_id')!r} declares multiple receptor_chains={rec_ids} "
                        f"against multiple TargetSpec targets {decl_targets} without --antigen-chain"
                    )
                if len(decl_targets) == 1:
                    only_tc = decl_targets[0]
                    mapped_only = fwd_tmap.get(only_tc, only_tc)
                    if mapped_only in rec_ids:
                        chosen_rcid = mapped_only
                        chosen_src_tc = only_tc
                    else:
                        raise ValueError(
                            f"Candidate {c.get('candidate_id')!r} receptor_chains={rec_ids} cannot unambiguously map TargetSpec target {only_tc!r}"
                        )
                else:
                    cand_seqs = [(rcid, cseqs[rcid].strip().upper()) for rcid in rec_ids if cseqs.get(rcid)]
                    if len(cand_seqs) == 1:
                        chosen_rcid = cand_seqs[0][0]
                        chosen_src_tc = target_map_rev.get(chosen_rcid, chosen_rcid)
                    elif not cand_seqs and not frozen_target_ag:
                        pass
                    else:
                        raise ValueError(
                            f"Candidate {c.get('candidate_id')!r} declares multiple receptor_chains={rec_ids} "
                            "without an unambiguous antigen_chain selection"
                        )

        if chosen_rcid:
            source_chain_map["A"] = chosen_src_tc or chosen_rcid
            if cseqs.get(chosen_rcid):
                ag_s = cseqs[chosen_rcid].strip().upper()

        # Resolve expected frozen target sequence strictly for chosen source target chain (NEVER delete 'X'!)
        eff_frozen_ag = frozen_target_ag.strip().upper()
        if ft_by_chain:
            if pref_rc and pref_rc in ft_by_chain:
                eff_frozen_ag = ft_by_chain[pref_rc]
            elif chosen_src_tc and chosen_src_tc in ft_by_chain:
                eff_frozen_ag = ft_by_chain[chosen_src_tc]
            elif len(decl_targets) == 1 and decl_targets[0] in ft_by_chain:
                eff_frozen_ag = ft_by_chain[decl_targets[0]]

        if ag_s and eff_frozen_ag and ag_s != eff_frozen_ag:
            raise ValueError(
                f"Candidate {c.get('candidate_id')!r} declared receptor sequence (len={len(ag_s)}) "
                f"disagrees with frozen target_spec receptor (len={len(eff_frozen_ag)})"
            )

        # Legacy flat-field fallback (for older cohorts or single-chain cohorts) — NEVER delete internal 'X'!
        if not h_s:
            h_s = str(c.get("heavy_sequence") or "").strip().upper()
            if not h_s and isinstance(c.get("sequence"), str) and c["sequence"].strip():
                h_s = c["sequence"].strip().upper()
        if not l_s:
            l_s = str(c.get("light_sequence") or "").strip().upper()
        if not ag_s:
            ab_seqs = {s for s in (h_s, l_s) if s}
            # When TargetSpec declares targets (even with optional sequences omitted!), NEVER fall back
            # to an unrelated FASTA default!
            resolved_default = (eff_frozen_ag if has_declared_targets else (eff_frozen_ag or default_ag)).strip().upper()
            if resolved_default and resolved_default not in ab_seqs:
                ag_s = resolved_default
            elif not rec_ids and not has_declared_targets and cseqs:
                binder_set = set(binder_ids) | {"H", "L"}
                unassigned = [
                    v.strip().upper()
                    for k, v in cseqs.items()
                    if k not in binder_set and v and v.strip().upper() not in ab_seqs
                ]
                if len(unassigned) == 1:
                    ag_s = unassigned[0]

        if not _is_cofold_sequence_available(h_s, l_s, ag_s):
            continue

        cand_lineage = c.get("lineage_chain") if isinstance(c.get("lineage_chain"), list) else top_lineage
        lineage_archs = [
            str(step.get("architecture_family") or "")
            for step in cand_lineage
            if isinstance(step, Mapping) and step.get("architecture_family")
        ]
        cand_arch = str(c.get("architecture_family") or (lineage_archs[-1] if lineage_archs else "") or upstream_arch)
        same_engine = (
            cand_arch == "opendde_v2"
            or "opendde_v2" in lineage_archs
            or upstream_cap.startswith("opendde-v2-")
        )
        items.append({
            "source_index": idx,
            "candidate_id": str(c.get("candidate_id") or f"cand_{idx+1}"),
            "upstream_member_id": str(c.get("member_id") or ""),
            "upstream_evaluation_id": str(c.get("evaluation_id") or ""),
            "ag_seq": ag_s,
            "h_seq": h_s,
            "l_seq": l_s,
            "source_chain_map": source_chain_map,
            "upstream_capability": upstream_cap,
            "upstream_architecture": cand_arch,
            "parent_lineage_chain": [dict(s) for s in cand_lineage if isinstance(s, Mapping)],
            "same_engine_self_eval": same_engine,
        })
    return items


def build_opendde_cohort_v4(
    *,
    capability: str,
    cohort_id: str,
    target_id: str,
    stage: str,
    stage_role: str,
    records: list[dict[str, Any]],
    binder_chains: list[str],
    ckpt_name: str,
    ckpt_sha: str,
    seed: int,
    denominators: dict[str, Any],
    limitations: str,
    parent_lineage_chain: list[dict[str, Any]] | None = None,
    extra_produced_by: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build strict Draft 2020-12 `gx.candidate_cohort/4` via `gx_bio_entity.build_cohort_v4`."""
    v4_inputs: list[dict[str, Any]] = []
    cand_id_counts: dict[str, int] = {}
    for rec in records:
        cid_k = str(rec["candidate_id"])
        cand_id_counts[cid_k] = cand_id_counts.get(cid_k, 0) + 1

    # Allocate member_id / evaluation_id STRICTLY independent of score rank order:
    # Pass 1 reserves explicit upstream_member_ids in ascending source_index order;
    # Pass 2 allocates fallbacks in ascending source_index order so ranking NEVER reassigns IDs!
    indexed_recs = list(enumerate(records))
    source_ordered = sorted(indexed_recs, key=lambda pair: (int(pair[1].get("source_index", pair[0])), pair[0]))
    used_member_ids: set[str] = set()
    used_eval_ids: set[str] = set()
    allocated_ids: dict[int, tuple[str, str]] = {}
    for ridx, rec in source_ordered:
        up_mid = str(rec.get("upstream_member_id") or "").strip()
        if up_mid:
            occ_idx = int(rec.get("source_index", ridx))
            allocated_ids[ridx] = _allocate_unique_member_and_eval_ids(
                up_mid,
                occ_idx=occ_idx,
                used_member_ids=used_member_ids,
                used_eval_ids=used_eval_ids,
            )
    for ridx, rec in source_ordered:
        if ridx in allocated_ids:
            continue
        cand_id = str(rec["candidate_id"])
        occ_idx = int(rec.get("source_index", ridx))
        raw_base = f"{cand_id}__occ{occ_idx}" if cand_id_counts.get(cand_id, 0) > 1 else cand_id
        allocated_ids[ridx] = _allocate_unique_member_and_eval_ids(
            raw_base,
            occ_idx=occ_idx,
            used_member_ids=used_member_ids,
            used_eval_ids=used_eval_ids,
        )

    for ridx, rec in enumerate(records):
        cand_id = str(rec["candidate_id"])
        member_id, evaluation_id = allocated_ids[ridx]
        rec_binders = list(rec["binder_chains"])
        smap_rec = dict(rec["source_chain_map"]) if rec.get("source_chain_map") else {}
        tmap_rec = {smap_rec["A"]: "A"} if smap_rec.get("A") else {}
        cm = {
            "receptor_chains": ["A"],
            "binder_chains": rec_binders,
            "chain_sequences": dict(rec["chain_sequences"]),
            **({"source_chain_map": smap_rec} if smap_rec else {}),
            **({"target_chain_map": tmap_rec} if tmap_rec else {}),
            **({"binder_chain": rec_binders[0]} if len(rec_binders) == 1 else {}),
        }
        scores = []
        raw_meas: dict[str, Any] = {}
        for mkey, hib in (
            ("iptm", True),
            ("plddt", True),
            ("ptm", True),
            ("ranking_score", True),
            ("gpde", False),
        ):
            val = rec.get(mkey)
            if val is not None:
                scores.append({"metric": mkey, "value": float(val), "unit": "1", "capability": capability, "higher_is_better": hib})
                raw_meas[mkey] = float(val)
        v4_inputs.append({
            "candidate_id": cand_id,
            "chemistry": "linear",
            # Omit scalar sequence & length for multi-chain VH+VL; preserve scalar sequence for single-chain VHH.
            "sequence": None if len(rec_binders) > 1 else str(rec["heavy_sequence"]),
            "states": [{
                "evaluation_id": evaluation_id,
                "member_id": member_id,
                "chemistry": "linear",
                "files": [{
                    "artifact_ref": rec["structure_rel_path"],
                    "format": "mmcif",
                    "sha256": rec["structure_sha256"],
                }],
                "chain_mapping": cm,
                "scores": scores,
                "raw_measurements": raw_meas,
            }],
        })

    unique_binder_sets = {tuple(rec["binder_chains"]) for rec in records if rec.get("binder_chains")}
    cohort_cm: dict[str, Any] = {"receptor_chains": ["A"]}
    if len(unique_binder_sets) == 1:
        cohort_cm["binder_chains"] = list(next(iter(unique_binder_sets)))
    elif not unique_binder_sets and binder_chains:
        cohort_cm["binder_chains"] = list(binder_chains)

    cohort = gbe.build_cohort_v4(
        job_id=cohort_id,
        capability=capability,
        stage=stage,
        architecture_family="opendde_v2",
        stage_role=stage_role,
        candidates=v4_inputs,
        target_id=target_id,
        env_id=ENV_ID,
        chemistry="linear",
        randomness={"mode": "seeded", "seed": int(seed)},
        parent_lineage_chain=parent_lineage_chain or (),
        require_complete=True,
        chain_mapping=cohort_cm,
        denominators=denominators,
        limitations=limitations,
    )
    cohort["produced_by"]["checkpoint"] = ckpt_name
    cohort["produced_by"]["checkpoint_sha256"] = ckpt_sha
    if extra_produced_by:
        cohort["produced_by"].update(extra_produced_by)
    return cohort


def _run_opendde_batch(
    code_dir: Path,
    weights_root: Path,
    ckpt_path: Path,
    jobs_json: Path,
    out_raw: Path,
    *,
    num_samples: int,
    steps: int,
    cycles: int,
    dtype: str,
) -> None:
    env = dict(os.environ)
    env["OPENDDE_ROOT_DIR"] = str(weights_root)
    env["OPENDDE_KERNEL"] = "0"
    env["LAYERNORM_TYPE"] = "torch"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    cmd = [
        sys.executable, "-B",
        str(code_dir / "runner" / "batch_inference.py"), "pred",
        "-i", str(jobs_json),
        "-o", str(out_raw),
        "-n", "opendde_v2",
        "--load_checkpoint_path", str(ckpt_path),
        "--dtype", dtype,
        "--use_msa", "false",
        "--use_template", "false",
        "--use_rna_msa", "false",
        "--triatt_kernel", "torch",
        "--trimul_kernel", "torch",
        "--sample", str(num_samples),
        "--step", str(steps),
        "--cycle", str(cycles),
    ]
    res = subprocess.run(cmd, env=env, cwd=str(code_dir), check=False)
    if res.returncode != 0:
        raise SystemExit(f"OpenDDE-v2 inference failed with exit code {res.returncode}")


def _opt_float(conf: Mapping[str, Any], key: str, ndigits: int = 4) -> float | None:
    raw = conf.get(key)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return round(val, ndigits) if (val == val and abs(val) != float("inf")) else None


def _opt_bool(conf: Mapping[str, Any], key: str) -> bool | None:
    raw = conf.get(key)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and raw in (0, 1):
        return bool(raw)
    return None


def _best_opt(records: list[dict[str, Any]], key: str) -> float | None:
    vals = [c[key] for c in records if c.get(key) is not None]
    return max(vals) if vals else None


def _collect_predictions(out_raw: Path, job_name: str, seed: int) -> list[tuple[int, Path, dict[str, Any]]]:
    pred_dir = out_raw / job_name / f"seed_{seed}" / "predictions"
    if not pred_dir.is_dir():
        return []
    found: list[tuple[int, Path, dict[str, Any]]] = []
    for cif in sorted(pred_dir.glob(f"{job_name}_sample_*.cif")):
        m = re.search(r"_sample_(\d+)\.cif$", cif.name)
        sidx = int(m.group(1)) if m else 0
        conf_p = pred_dir / f"{job_name}_summary_confidence_sample_{sidx}.json"
        conf = json.loads(conf_p.read_text(encoding="utf-8")) if conf_p.is_file() else {}
        found.append((sidx, cif, conf))
    return found


def run_generate(args: argparse.Namespace) -> None:
    t0 = time.time()
    out_dir = Path(args.out).resolve()
    structs_dir = out_dir / "structures"
    structs_dir.mkdir(parents=True, exist_ok=True)

    code_dir = Path(args.opendde_code).resolve()
    weights_root = Path(args.opendde_weights).resolve()
    ckpt_name = "opendde_v2_co.pt"
    ckpt_path = weights_root / "checkpoint" / ckpt_name
    got_sha = _sha256_file(ckpt_path)
    if got_sha != WEIGHT_SHA[ckpt_name]:
        raise SystemExit(f"OpenDDE-v2 {ckpt_name} SHA-256 mismatch: {got_sha}")

    spec_doc = json.loads(Path(args.target_spec).read_text(encoding="utf-8")) if (args.target_spec and Path(args.target_spec).is_file()) else {}
    struct_resolved = Path(args.structure).resolve() if (args.structure and Path(args.structure).is_file()) else None
    fasta_seqs = _parse_fasta(Path(args.antibody_fasta).resolve()) if (args.antibody_fasta and Path(args.antibody_fasta).is_file()) else {}

    resolved_target_seqs: dict[str, str] = {}
    if struct_resolved is not None:
        try:
            resolved_spec = gbe.resolve_target_spec_v2(
                struct_resolved,
                spec_doc,
                epitope_residues_override=args.epitope_residues,
                restrict_to_primary_target_chain=True,
                primary_target_chain=args.antigen_chain.strip() or None,
            )
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        struct_seqs = resolved_spec["chain_sequences"]
        target_id = resolved_spec["target_id"]
        epitope_idx = resolved_spec.get("epitope_1based_indices_in_declared_sequence") or resolved_spec["epitope_1based_indices"]
        ent_targets = resolved_spec["target_chains"]
        resolved_target_seqs = dict(resolved_spec.get("resolved_target_sequences") or {})
    else:
        struct_seqs = {}
        target_id = str(spec_doc.get("target_id") or "antibody_target")
        epitope_idx = (
            sorted(set(int(v) for v in re.findall(r"\d+", args.epitope_residues) if int(v) >= 1))
            if args.epitope_residues.strip()
            else [int(v) for v in (spec_doc.get("epitope_1based_indices") or []) if isinstance(v, int) and v >= 1]
        )
        ent_targets = [
            str(e.get("chain")) for e in (spec_doc.get("entities") or ())
            if isinstance(e, dict) and str(e.get("role", "")).lower() in ("target", "receptor", "antigen") and e.get("chain")
        ]
        for e in (spec_doc.get("entities") or ()) if isinstance(spec_doc, dict) else ():
            if isinstance(e, dict) and str(e.get("role", "")).lower() in ("target", "receptor", "antigen") and e.get("chain") and e.get("sequence"):
                resolved_target_seqs[str(e["chain"])] = str(e["sequence"]).strip().upper()

    ag_chains_spec = ent_targets or ((spec_doc.get("chain_roles") or {}).get("receptor_chains") or [])
    ag_ch = args.antigen_chain.strip()
    if ag_ch:
        if ag_chains_spec and ag_ch not in ag_chains_spec:
            raise SystemExit(
                f"Requested --antigen-chain={ag_ch!r} in opendde-v2-generate is not among TargetSpec target chains {ag_chains_spec}"
            )
    else:
        if len(ag_chains_spec) == 1:
            ag_ch = str(ag_chains_spec[0])
        elif len(ag_chains_spec) > 1:
            raise SystemExit(
                f"Ambiguous multi-target TargetSpec ({ag_chains_spec}) in opendde-v2-generate without --antigen-chain"
            )
        elif struct_seqs:
            ag_ch = next((c for c in struct_seqs if c not in ("H", "L")), next(iter(struct_seqs), ""))
    resolved_ag_seq = resolved_target_seqs.get(ag_ch, "") or struct_seqs.get(ag_ch, "")
    fasta_ag = fasta_seqs.get("A", "").strip().upper()
    if fasta_ag and resolved_ag_seq and fasta_ag != resolved_ag_seq:
        raise SystemExit(
            f"Conflicting antigen sequence in opendde-v2-generate: antibody_fasta >A (len={len(fasta_ag)}) "
            f"disagrees with resolved TargetSpec/structural chain {ag_ch!r} (len={len(resolved_ag_seq)})"
        )
    ag_seq = resolved_ag_seq or (fasta_ag if (not ag_chains_spec or ag_ch == "A") else "")
    h_seq = fasta_seqs.get("H") or struct_seqs.get("H", "")
    l_seq = fasta_seqs.get("L") or struct_seqs.get("L", "")
    if not ag_seq or not h_seq:
        raise SystemExit("opendde-v2-generate requires antigen sequence (structure/FASTA) and heavy-chain antibody sequence")
    if "X" not in h_seq and "X" not in l_seq:
        h_seq = _mask_cdrh3_heuristic(h_seq)

    epitope_idx = [i for i in epitope_idx if 1 <= i <= len(ag_seq)]

    seq_entries: list[dict[str, Any]] = [
        {"proteinChain": {"sequence": ag_seq, "count": 1, "id": ["A"]}},
        {"proteinChain": {"sequence": h_seq, "count": 1, "id": ["H"]}},
    ]
    binder_chains = ["H"]
    if l_seq:
        seq_entries.append({"proteinChain": {"sequence": l_seq, "count": 1, "id": ["L"]}})
        binder_chains.append("L")

    job_name = re.sub(r"[^A-Za-z0-9_]", "_", f"opendde_gen_{target_id}")[:48]
    job_entry: dict[str, Any] = {
        "name": job_name,
        "modelSeeds": [args.seed],
        "sequences": seq_entries,
    }
    if epitope_idx:
        job_entry["distance_constraint"] = {
            "site": [{
                "source": [{"entity": 2}],
                "site": [{"entity": 1, "positions": epitope_idx[:24]}],
                "max_distance": float(args.max_distance_angstrom),
            }]
        }

    with tempfile.TemporaryDirectory(prefix="gx_opendde_gen_") as td:
        work = Path(td)
        in_json = work / "input.json"
        in_json.write_text(json.dumps([job_entry], indent=2), encoding="utf-8")
        raw_out = work / "raw_out"
        _run_opendde_batch(
            code_dir, weights_root, ckpt_path, in_json, raw_out,
            num_samples=args.num_samples, steps=args.steps, cycles=args.cycles, dtype=args.dtype,
        )
        preds = _collect_predictions(raw_out, job_name, args.seed)
        if not preds:
            raise SystemExit("OpenDDE-v2 generate produced no prediction .cif files")

        records: list[dict[str, Any]] = []
        for sidx, cif_src, conf in preds:
            cand_id = f"opendde2_gen_s{args.seed}_m{sidx}"
            cif_rel = f"structures/{cand_id}.cif"
            cif_dst = out_dir / cif_rel
            shutil.copyfile(cif_src, cif_dst)
            out_seqs = gbe.extract_structure_chain_sequences(cif_dst)
            records.append({
                "source_index": sidx,
                "candidate_id": cand_id,
                "seed": args.seed,
                "sample_index": sidx,
                "heavy_sequence": out_seqs.get("H", h_seq),
                "light_sequence": out_seqs.get("L", l_seq) if l_seq else "",
                "masked_positions_count": h_seq.count("X") + l_seq.count("X"),
                "binder_chains": list(binder_chains),
                "source_chain_map": ({"A": ag_ch} if ag_ch else {}),
                "chain_sequences": {
                    "A": ag_seq,
                    "H": out_seqs.get("H", h_seq),
                    **({"L": out_seqs.get("L", l_seq)} if l_seq else {}),
                },
                "structure_rel_path": cif_rel,
                "structure_sha256": _sha256_file(cif_dst),
                "iptm": _opt_float(conf, "iptm", 4),
                "ptm": _opt_float(conf, "ptm", 4),
                "plddt": _opt_float(conf, "plddt", 2),
                "gpde": _opt_float(conf, "gpde", 4),
                "ranking_score": _opt_float(conf, "ranking_score", 4),
                "has_clash": _opt_bool(conf, "has_clash"),
            })

    records.sort(key=lambda c: (0 if c["has_clash"] is False else (1 if c["has_clash"] is None else 2), -(c["ranking_score"] if c["ranking_score"] is not None else -1.0), -(c["iptm"] if c["iptm"] is not None else -1.0)))
    shutil.copyfile(out_dir / records[0]["structure_rel_path"], out_dir / "top-candidate.cif")
    clash_free = sum(1 for c in records if c["has_clash"] is False)
    clash_assessed = sum(1 for c in records if c["has_clash"] is not None)
    missing_gen = max(0, int(args.num_samples) - len(records))

    cohort = build_opendde_cohort_v4(
        capability=CAPABILITY_GENERATE,
        cohort_id=f"opendde2_gen_{target_id}",
        target_id=target_id,
        stage="generation",
        stage_role="generation",
        records=records,
        binder_chains=binder_chains,
        ckpt_name=ckpt_name,
        ckpt_sha=got_sha,
        seed=args.seed,
        denominators={
            "requested_samples": int(args.num_samples),
            "generated": len(records),
            "missing_predictions": missing_gen,
            "clash_assessed": clash_assessed,
            "clash_free": clash_free,
        },
        limitations="X-masked residues are emitted as UNK all-atom backbones requiring external inverse folding (e.g. mpnn-sequence-design) and orthogonal non-OpenDDE refolding (protenix-v2-fold, af3-fold, or iggm seq2str).",
        extra_produced_by={"requires_inverse_folding": True, "requires_orthogonal_refolding": True},
    )
    (out_dir / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")

    top_gen = records[0]
    summary = {
        "schema": "gx.opendde2_generate_summary/1",
        "capability": CAPABILITY_GENERATE,
        "role": "generator",
        "architecture_family": "opendde_v2",
        "checkpoint": ckpt_name,
        "checkpoint_sha256": got_sha,
        "target_id": target_id,
        "binder_chains": binder_chains,
        "epitope_positions_used": len(epitope_idx),
        "requested_samples": int(args.num_samples),
        "generated": len(records),
        "missing_predictions_count": missing_gen,
        "clash_assessed": clash_assessed,
        "clash_free": clash_free,
        "top_candidate_id": top_gen["candidate_id"],
        "best_iptm": top_gen["iptm"],
        "best_plddt": top_gen["plddt"],
        "best_ranking_score": top_gen["ranking_score"],
        "candidates": records,
        "requires_inverse_folding": True,
        "requires_orthogonal_refolding": True,
        "elapsed_seconds": round(time.time() - t0, 2),
    }
    (out_dir / "opendde2-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


def run_cofold_eval(args: argparse.Namespace) -> None:
    t0 = time.time()
    out_dir = Path(args.out).resolve()
    structs_dir = out_dir / "structures"
    structs_dir.mkdir(parents=True, exist_ok=True)

    code_dir = Path(args.opendde_code).resolve()
    weights_root = Path(args.opendde_weights).resolve()
    ckpt_name = "opendde_v2.pt"
    ckpt_path = weights_root / "checkpoint" / ckpt_name
    got_sha = _sha256_file(ckpt_path)
    if got_sha != WEIGHT_SHA[ckpt_name]:
        raise SystemExit(f"OpenDDE-v2 {ckpt_name} SHA-256 mismatch: {got_sha}")

    struct_resolved = Path(args.structure).resolve() if (args.structure and Path(args.structure).is_file()) else None
    spec_doc = json.loads(Path(args.target_spec).read_text(encoding="utf-8")) if (args.target_spec and Path(args.target_spec).is_file()) else {}
    fasta_seqs = _parse_fasta(Path(args.antibody_fasta).resolve()) if (args.antibody_fasta and Path(args.antibody_fasta).is_file()) else {}
    cohort_doc = json.loads(Path(args.candidate_cohort).read_text(encoding="utf-8")) if (args.candidate_cohort and Path(args.candidate_cohort).is_file()) else {}

    ent_targets: list[str] = []
    ent_binders: set[str] = set()
    target_seqs_by_chain: dict[str, str] = {}
    req_ag_ch = args.antigen_chain.strip()
    if struct_resolved is not None and spec_doc:
        try:
            resolved_spec = gbe.resolve_target_spec_v2(
                struct_resolved,
                spec_doc,
                restrict_to_primary_target_chain=True,
                primary_target_chain=req_ag_ch or None,
            )
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        struct_seqs = resolved_spec["chain_sequences"]
        ent_targets = resolved_spec["target_chains"]
        ent_binders = set(resolved_spec.get("binder_chains") or ())
        target_seqs_by_chain = {
            k: v for k, v in (resolved_spec.get("resolved_target_sequences") or {}).items() if v
        }
    else:
        struct_seqs = gbe.extract_structure_chain_sequences(struct_resolved) if struct_resolved is not None else {}
        if isinstance(spec_doc, dict):
            for e in spec_doc.get("entities") or ():
                if not isinstance(e, dict):
                    continue
                ec = str(e.get("chain") or "").strip()
                er = str(e.get("role") or "").strip().lower()
                if er in ("target", "receptor", "antigen") and ec:
                    if ec not in ent_targets:
                        ent_targets.append(ec)
                    es = str(e.get("sequence") or "").strip().upper() or struct_seqs.get(ec, "")
                    if es:
                        target_seqs_by_chain[ec] = es
                elif er == "binder" and ec:
                    ent_binders.add(ec)

    target_id = str(cohort_doc.get("target_id") or spec_doc.get("target_id") or (struct_resolved.stem if struct_resolved else "antibody_target"))
    frozen_target_ag = ""
    if req_ag_ch:
        if ent_targets and req_ag_ch not in ent_targets:
            raise SystemExit(
                f"Requested --antigen-chain={req_ag_ch!r} is not among declared TargetSpec target chains {ent_targets}"
            )
        if req_ag_ch in target_seqs_by_chain:
            frozen_target_ag = target_seqs_by_chain[req_ag_ch]
        elif req_ag_ch in struct_seqs:
            frozen_target_ag = struct_seqs[req_ag_ch]
    elif len(ent_targets) == 1:
        frozen_target_ag = target_seqs_by_chain.get(ent_targets[0], "")
    elif not ent_targets and len(target_seqs_by_chain) == 1:
        frozen_target_ag = next(iter(target_seqs_by_chain.values()))

    # When TargetSpec declares target entities (even if optional sequences are omitted), NEVER fall back
    # to an unrelated FASTA >A sequence!
    has_spec_targets = bool(ent_targets or target_seqs_by_chain)
    default_ag = frozen_target_ag if has_spec_targets else (frozen_target_ag or fasta_seqs.get("A", "").strip().upper())
    chosen_ag_src_chain = req_ag_ch or (ent_targets[0] if len(ent_targets) == 1 else "")
    if not default_ag and not has_spec_targets:
        ag_ch = req_ag_ch
        if not ag_ch:
            ab_seqs = {s for s in (fasta_seqs.get("H"), fasta_seqs.get("L")) if s}
            ag_ch = next((c for c in struct_seqs if c not in ("H", "L") and c not in ent_binders and struct_seqs[c] not in ab_seqs), "")
        if not ag_ch:
            ag_ch = next((c for c in struct_seqs if c not in ("H", "L")), next(iter(struct_seqs), ""))
        default_ag = struct_seqs.get(ag_ch, "")
        if ag_ch:
            chosen_ag_src_chain = ag_ch

    eval_items: list[dict[str, Any]] = []
    skipped_unreadable_ids: list[str] = []
    requested_candidates = 0
    if cohort_doc and isinstance(cohort_doc.get("candidates"), list):
        raw_cands = cohort_doc["candidates"][: args.max_candidates]
        requested_candidates = len(raw_cands)
        try:
            eval_items = extract_cofold_candidates_from_cohort(
                cohort_doc,
                default_ag=default_ag,
                frozen_target_ag=frozen_target_ag,
                frozen_target_ag_by_chain=target_seqs_by_chain or None,
                declared_target_chains=ent_targets,
                preferred_receptor_chain=req_ag_ch,
                max_candidates=args.max_candidates,
            )
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        extracted_indices = {it["source_index"] for it in eval_items}
        for idx, rc in enumerate(raw_cands):
            if idx not in extracted_indices:
                cid = str(rc.get("candidate_id") if isinstance(rc, Mapping) else f"cand_{idx+1}")
                skipped_unreadable_ids.append(cid)
    elif fasta_seqs.get("H") and default_ag:
        requested_candidates = 1
        h_fa = fasta_seqs["H"].strip().upper()
        l_fa = fasta_seqs.get("L", "").strip().upper()
        ag_fa = default_ag.strip().upper()
        if _is_cofold_sequence_available(h_fa, l_fa, ag_fa):
            eval_items.append({
                "source_index": 0,
                "candidate_id": f"{target_id}_fasta",
                "upstream_member_id": "",
                "upstream_evaluation_id": "",
                "ag_seq": ag_fa,
                "h_seq": h_fa,
                "l_seq": l_fa,
                "source_chain_map": ({"A": chosen_ag_src_chain} if chosen_ag_src_chain else {}),
                "upstream_capability": "",
                "upstream_architecture": "external_fasta",
                "parent_lineage_chain": [],
                "same_engine_self_eval": False,
            })
    elif struct_seqs.get("H") and default_ag:
        requested_candidates = 1
        h_st = struct_seqs["H"].strip().upper()
        l_st = struct_seqs.get("L", "").strip().upper()
        ag_st = default_ag.strip().upper()
        if _is_cofold_sequence_available(h_st, l_st, ag_st):
            eval_items.append({
                "source_index": 0,
                "candidate_id": f"{target_id}_struct",
                "upstream_member_id": "",
                "upstream_evaluation_id": "",
                "ag_seq": ag_st,
                "h_seq": h_st,
                "l_seq": l_st,
                "source_chain_map": ({"A": chosen_ag_src_chain} if chosen_ag_src_chain else {}),
                "upstream_capability": "",
                "upstream_architecture": "input_structure",
                "parent_lineage_chain": [],
                "same_engine_self_eval": False,
            })
    if not eval_items:
        raise SystemExit("opendde-v2-cofold-eval found no full-sequence antibody-antigen candidates to co-fold")

    jobs_payload: list[dict[str, Any]] = []
    job_to_item: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(eval_items):
        jname = re.sub(r"[^A-Za-z0-9_]", "_", f"cofold_{idx}_{item['candidate_id']}")[:56]
        seqs_list = [
            {"proteinChain": {"sequence": item["ag_seq"], "count": 1, "id": ["A"]}},
            {"proteinChain": {"sequence": item["h_seq"], "count": 1, "id": ["H"]}},
        ]
        if item["l_seq"]:
            seqs_list.append({"proteinChain": {"sequence": item["l_seq"], "count": 1, "id": ["L"]}})
        jobs_payload.append({"name": jname, "modelSeeds": [args.seed], "sequences": seqs_list})
        job_to_item[jname] = item

    evaluated: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="gx_opendde_cofold_") as td:
        work = Path(td)
        in_json = work / "cofold_jobs.json"
        in_json.write_text(json.dumps(jobs_payload, indent=2), encoding="utf-8")
        raw_out = work / "raw_out"
        _run_opendde_batch(
            code_dir, weights_root, ckpt_path, in_json, raw_out,
            num_samples=1, steps=args.steps, cycles=args.cycles, dtype=args.dtype,
        )
        missing_candidates: list[str] = []
        for jname, item in job_to_item.items():
            preds = _collect_predictions(raw_out, jname, args.seed)
            if not preds:
                missing_candidates.append(item["candidate_id"])
                continue
            _, cif_src, conf = preds[0]
            cif_rel = f"structures/{jname}.cif"
            cif_dst = out_dir / cif_rel
            shutil.copyfile(cif_src, cif_dst)
            binder_chains = ["H", "L"] if item["l_seq"] else ["H"]
            evaluated.append({
                "source_index": item.get("source_index", 0),
                "candidate_id": item["candidate_id"],
                "upstream_member_id": item.get("upstream_member_id") or "",
                "heavy_sequence": item["h_seq"],
                "light_sequence": item["l_seq"],
                "binder_chains": binder_chains,
                "source_chain_map": item.get("source_chain_map") or {},
                "chain_sequences": {"A": item["ag_seq"], "H": item["h_seq"], **({"L": item["l_seq"]} if item["l_seq"] else {})},
                "structure_rel_path": cif_rel,
                "structure_sha256": _sha256_file(cif_dst),
                "upstream_capability": item["upstream_capability"],
                "upstream_architecture": item["upstream_architecture"],
                "same_engine_self_eval": item["same_engine_self_eval"],
                "orthogonal_to_generator": not item["same_engine_self_eval"],
                "iptm": _opt_float(conf, "iptm", 4),
                "ptm": _opt_float(conf, "ptm", 4),
                "plddt": _opt_float(conf, "plddt", 2),
                "gpde": _opt_float(conf, "gpde", 4),
                "ranking_score": _opt_float(conf, "ranking_score", 4),
                "has_clash": _opt_bool(conf, "has_clash"),
            })

    if not evaluated:
        raise SystemExit("OpenDDE-v2 cofold produced zero evaluated structures")

    evaluated.sort(key=lambda c: (0 if c["has_clash"] is False else (1 if c["has_clash"] is None else 2), -(c["iptm"] if c["iptm"] is not None else -1.0), -(c["ranking_score"] if c["ranking_score"] is not None else -1.0)))
    shutil.copyfile(out_dir / evaluated[0]["structure_rel_path"], out_dir / "top-candidate.cif")
    binder_chains = evaluated[0]["binder_chains"]
    clash_free = sum(1 for c in evaluated if c["has_clash"] is False)
    clash_assessed = sum(1 for c in evaluated if c["has_clash"] is not None)
    self_eval_cnt = sum(1 for c in evaluated if c["same_engine_self_eval"])
    parent_lineage = eval_items[0].get("parent_lineage_chain") or []

    all_missing_ids = [*skipped_unreadable_ids, *missing_candidates]
    top_ev = evaluated[0]
    cohort = build_opendde_cohort_v4(
        capability=CAPABILITY_COFOLD,
        cohort_id=f"opendde2_cofold_{target_id}",
        target_id=target_id,
        stage="evaluation",
        stage_role="evaluation",
        records=evaluated,
        binder_chains=binder_chains,
        ckpt_name=ckpt_name,
        ckpt_sha=got_sha,
        seed=args.seed,
        denominators={
            "requested_candidates": requested_candidates,
            "evaluated": len(evaluated),
            "missing_predictions": len(all_missing_ids),
            "clash_assessed": clash_assessed,
            "clash_free": clash_free,
            "same_engine_self_eval": self_eval_cnt,
        },
        limitations="Co-folding confidence (ipTM, pLDDT, pTM, gPDE) is computational evidence only. Candidates with same_engine_self_eval=true share the opendde_v2 architecture with their generator and require independent non-OpenDDE refolding.",
        parent_lineage_chain=parent_lineage,
        extra_produced_by={"same_engine_self_eval_count": self_eval_cnt},
    )
    (out_dir / "candidate-cohort.json").write_text(json.dumps(cohort, indent=2) + "\n", encoding="utf-8")

    summary = {
        "schema": "gx.opendde2_cofold_summary/1",
        "capability": CAPABILITY_COFOLD,
        "role": "evaluator",
        "architecture_family": "opendde_v2",
        "checkpoint": ckpt_name,
        "checkpoint_sha256": got_sha,
        "target_id": target_id,
        "requested_candidates": requested_candidates,
        "evaluated": len(evaluated),
        "missing_predictions_count": len(all_missing_ids),
        "missing_candidate_ids": all_missing_ids,
        "clash_assessed": clash_assessed,
        "clash_free": clash_free,
        "same_engine_self_eval_count": self_eval_cnt,
        "top_candidate_id": top_ev["candidate_id"],
        "best_iptm": top_ev["iptm"],
        "best_plddt": top_ev["plddt"],
        "best_ranking_score": top_ev["ranking_score"],
        "candidates": evaluated,
        "elapsed_seconds": round(time.time() - t0, 2),
    }
    (out_dir / "opendde2-cofold-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", required=True, choices=["generate", "cofold_eval"])
    ap.add_argument("--structure", default="")
    ap.add_argument("--antibody-fasta", default="")
    ap.add_argument("--target-spec", default="")
    ap.add_argument("--candidate-cohort", default="")
    ap.add_argument("--opendde-code", required=True)
    ap.add_argument("--opendde-weights", required=True)
    ap.add_argument("--antigen-chain", default="")
    ap.add_argument("--epitope-residues", default="")
    ap.add_argument("--max-distance-angstrom", type=float, default=8.0)
    ap.add_argument("--num-samples", type=int, default=2)
    ap.add_argument("--max-candidates", type=int, default=4)
    ap.add_argument("--steps", type=int, default=50)
    ap.add_argument("--cycles", type=int, default=3)
    ap.add_argument("--dtype", default="bf16", choices=["bf16", "fp32"])
    ap.add_argument("--seed", type=int, default=101)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    if args.task == "generate":
        run_generate(args)
    else:
        run_cofold_eval(args)


if __name__ == "__main__":
    main()
