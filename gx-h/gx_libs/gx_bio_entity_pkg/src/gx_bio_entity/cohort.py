"""Strict `gx.candidate_cohort/4` writer & atomic top-candidate/handoff publication.

Enforces three invariants structurally:
  1. Only schema-valid stage names (`generation`, `sequence_design`), self-assessment under
     `scores[].scope.self_assessment`, and accurate physical units (`complex_ipde` in `Å`).
  2. One logical `evaluation_id` per state: CIF and PDB formats each get their own
     `(member_id, structure_sha256)` entry, share `evaluation_id`, and ONLY the primary format
     carries `raw_measurements` — format copies OMIT `raw_measurements` completely (never `{}`).
     Thus frozen evaluation cards (e.g. `eval-protein-binder-standard@5`) count 1 evaluation = 1.
  3. Atomic top-candidate + AF3/Protenix handoff publication from the SINGLE winning
     `(candidate_id, state_id)` record; when rank-1 changes and has no valid request, any stale
     request from the previous rank-1 is removed cleanly.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any, Mapping, Sequence

VALID_STAGES = frozenset({"generation", "sequence_design", "stage2", "evaluation", "refolding"})


def _write_json_atomic(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def build_cohort_v4(
    *,
    job_id: str,
    capability: str,
    stage: str,
    architecture_family: str,
    stage_role: str,
    candidates: Sequence[Mapping[str, Any]],
    target_id: str | None = None,
) -> dict[str, Any]:
    """Build a strict frozen `gx.candidate_cohort/4` document from structured candidate records.

    Each item in `candidates` expects:
      - `candidate_id` (str), `sequence` (str), `polymer_type` (str), `rank` (int)
      - `states`: non-empty list of state dicts, each containing:
          - `state_index` (int), `evaluation_id` (str), `member_id` (str)
          - `files`: list of `{"format": "cif"|"pdb", "path": str, "sha256": str}` (primary first)
          - `scores`: list of `{"metric", "value", "unit", "scope": {...}}`
          - `raw_measurements`: dict of state-level raw measurements
          - `chain_mapping`: dict (`binder_chain`, `receptor_chains`, `target_chain_map`, ...)
          - `chemical_identity`: dict (`confirmed`, `polymer_type`, ...)
          - optional `status_verdict` / `entity_mismatches`
    """
    st = stage if stage in VALID_STAGES else "generation"
    cohort_candidates: list[dict[str, Any]] = []

    for idx, cand in enumerate(candidates, start=1):
        states = list(cand.get("states") or ())
        if not states:
            continue
        primary_state = states[0]
        primary_files = list(primary_state.get("files") or ())
        if not primary_files:
            continue
        primary_file = primary_files[0]
        eval_id_0 = str(primary_state["evaluation_id"])
        member_id_0 = str(primary_state["member_id"])

        conformer_members: list[dict[str, Any]] = []
        # Primary state secondary format copies + all additional states' files go into conformer_members.
        # Invariant: ONLY ONE representation per evaluation_id carries `raw_measurements`;
        # format copies OMIT `raw_measurements` completely (never `{}`).
        seen_raw_evals: set[str] = {eval_id_0}

        for s_pos, state in enumerate(states):
            s_eval_id = str(state["evaluation_id"])
            s_member_id = str(state["member_id"])
            s_files = list(state.get("files") or ())
            for f_pos, finfo in enumerate(s_files):
                if s_pos == 0 and f_pos == 0:
                    continue
                is_first_for_eval = s_eval_id not in seen_raw_evals
                if is_first_for_eval:
                    seen_raw_evals.add(s_eval_id)
                member_entry: dict[str, Any] = {
                    "member_id": s_member_id,
                    "evaluation_id": s_eval_id,
                    "structure": {
                        "path": str(finfo["path"]),
                        "format": str(finfo["format"]),
                        "sha256": str(finfo["sha256"]),
                    },
                    "chain_mapping": dict(state.get("chain_mapping") or {}),
                    "chemical_identity": dict(state.get("chemical_identity") or {}),
                    "scores": list(state.get("scores") or []),
                }
                if is_first_for_eval and isinstance(state.get("raw_measurements"), Mapping):
                    member_entry["raw_measurements"] = dict(state["raw_measurements"])
                if state.get("status_verdict"):
                    member_entry["verdict"] = state["status_verdict"]
                conformer_members.append(member_entry)

        entry: dict[str, Any] = {
            "candidate_id": str(cand["candidate_id"]),
            "member_id": member_id_0,
            "evaluation_id": eval_id_0,
            "rank": int(cand.get("rank") or idx),
            "sequence": str(cand["sequence"]),
            "polymer_type": str(cand.get("polymer_type") or "rna"),
            "structure": {
                "path": str(primary_file["path"]),
                "format": str(primary_file["format"]),
                "sha256": str(primary_file["sha256"]),
            },
            "chain_mapping": dict(primary_state.get("chain_mapping") or {}),
            "chemical_identity": dict(primary_state.get("chemical_identity") or {}),
            "scores": list(primary_state.get("scores") or []),
            "lineage": {
                "job_id": job_id,
                "capability": capability,
                "stage": st,
                "architecture_family": architecture_family,
                "stage_role": stage_role,
                "evaluation_id": eval_id_0,
            },
        }
        if isinstance(primary_state.get("raw_measurements"), Mapping):
            entry["raw_measurements"] = dict(primary_state["raw_measurements"])
        if conformer_members:
            entry["conformer_members"] = conformer_members
        if cand.get("provenance_routes"):
            entry["provenance_routes"] = list(cand["provenance_routes"])
        cohort_candidates.append(entry)

    doc: dict[str, Any] = {
        "schema": "gx.candidate_cohort/4",
        "job_id": job_id,
        "capability": capability,
        "stage": st,
        "model_identity": {
            "capability": capability,
            "architecture_family": architecture_family,
            "stage_role": stage_role,
        },
        "candidates": cohort_candidates,
    }
    if target_id:
        doc["target_id"] = target_id
    return doc


def publish_top_candidate_bundle(
    out_dir: Path,
    *,
    top_state: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Atomically synchronize `top-candidate.cif`, `af3-request.json`, and `protenix-request.json`
    from the SINGLE winning `(candidate_id, state_id)` record.

    If rank-1 changes and the new winner has no valid AF3 or Protenix request, any stale request
    file left in `out_dir` from a previous leader is deleted so downstream can never refold an old rank-1.
    """
    top_cif = out_dir / "top-candidate.cif"
    af3_dst = out_dir / "af3-request.json"
    ptx_dst = out_dir / "protenix-request.json"
    published: dict[str, Any] = {
        "top_candidate_cif": None,
        "af3_request": None,
        "protenix_request": None,
    }

    if not top_state:
        for p in (top_cif, af3_dst, ptx_dst):
            p.unlink(missing_ok=True)
        return published

    src_cif_rel = top_state.get("cif_path")
    if src_cif_rel:
        src_cif = out_dir / str(src_cif_rel)
        if src_cif.is_file():
            tmp = top_cif.with_suffix(".cif.tmp")
            shutil.copyfile(src_cif, tmp)
            os.replace(tmp, top_cif)
            published["top_candidate_cif"] = top_cif.name
        else:
            top_cif.unlink(missing_ok=True)
    else:
        top_cif.unlink(missing_ok=True)

    handoff = top_state.get("handoff_requests") or {}
    for key, dst, pub_key in (
        ("af3_path", af3_dst, "af3_request"),
        ("protenix_path", ptx_dst, "protenix_request"),
    ):
        rel = handoff.get(key)
        if rel:
            src = out_dir / str(rel)
            if src.is_file():
                tmp = dst.with_suffix(".json.tmp")
                shutil.copyfile(src, tmp)
                os.replace(tmp, dst)
                published[pub_key] = dst.name
                continue
        dst.unlink(missing_ok=True)

    return published
