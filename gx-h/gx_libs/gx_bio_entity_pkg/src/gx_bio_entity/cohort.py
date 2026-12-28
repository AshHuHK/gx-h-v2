"""Strict official Draft 2020-12 `gx.candidate_cohort/4` writer & atomic top-candidate publication.

Every emitted document conforms 100% to frozen `contracts/science_io.schema.json#/$defs/CandidateCohortV4`:
  1. Valid top-level `cohort_id`, `target_id`, `produced_by`, `eval_role`, `lineage_chain`, `candidates`.
  2. Official `structure.format` enum (`mmcif`, `pdb`, `mmcif_gz`, `pdb_gz`) and `structure.artifact_ref`.
  3. Valid `scores[]` entries (`metric`, `value`, `capability`, optional `unit`, `higher_is_better`, `scope`).
  4. One logical `evaluation_id` per state: CIF and PDB formats each get their own `(member_id, sha256)`
     entry sharing `evaluation_id`, while ONLY the primary format carries `raw_measurements` — format
     copies OMIT `raw_measurements` completely (never `{}`) so frozen evaluation cards count 1 = 1.
  5. Atomic top-candidate + AF3/Protenix handoff publication from the SINGLE winning state record.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any, Mapping, Sequence

from .topology import canonical_cyclic_key


def compute_multichain_entity_key(
    binder_chains: Sequence[str],
    chain_sequences: Mapping[str, str],
    chemistry: str = "linear",
) -> str:
    """Deterministic composite canonical_entity_key over ALL ordered binder chains."""
    ordered = [str(c).strip() for c in binder_chains if str(c).strip()]
    parts = [f"{cid}={str(chain_sequences.get(cid) or '').strip().upper()}" for cid in ordered]
    payload = f"{_norm_chemistry(chemistry)}|" + ";".join(parts)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
    return f"multichain:{_norm_chemistry(chemistry)}:{digest}"

VALID_EVAL_ROLES = frozenset({
    "candidate_eval",
    "parent_baseline",
    "reference_creation",
    "positive_control",
    "generation",
    "sequence_design",
    "bridge",
})
_STAGE_TO_EVAL_ROLE = {
    "generation": "generation",
    "generator": "generation",
    "sequence_design": "sequence_design",
    "evaluation": "candidate_eval",
    "evaluator": "candidate_eval",
    "refolding": "candidate_eval",
    "stage1": "candidate_eval",
    "stage2": "candidate_eval",
    "stage1_filter": "candidate_eval",
    "stage2_cofold": "candidate_eval",
    "candidate_eval": "candidate_eval",
    "parent_baseline": "parent_baseline",
    "reference_creation": "reference_creation",
    "positive_control": "positive_control",
    "bridge": "bridge",
}


def normalize_eval_role_family(raw_val: Any) -> str:
    """Single-source canonical role-family normalizer shared by writers and verifiers."""
    s = str(raw_val or "").strip().lower()
    if not s:
        return ""
    mapped = _STAGE_TO_EVAL_ROLE.get(s)
    if mapped == "generation":
        return "generation"
    if mapped == "candidate_eval":
        return "evaluation"
    return mapped or s
_SCHEMA_CHEMISTRY_MAP = {
    "linear": "linear",
    "none": "linear",
    "": "linear",
    "head_to_tail_amide": "head_to_tail_amide",
    "disulfide": "disulfide",
    "sidechain_lactam": "sidechain_lactam",
    "lactam": "sidechain_lactam",
    "isopeptide": "sidechain_lactam",
    "thioether": "sidechain_lactam",
}


def _norm_format(fmt: str, path: str = "") -> str:
    f = str(fmt or "").strip().lower()
    p = str(path or "").strip().lower()
    if f in ("mmcif", "pdb", "mmcif_gz", "pdb_gz"):
        return f
    if f in ("cif.gz", "mmcif.gz") or p.endswith((".cif.gz", ".mmcif.gz")):
        return "mmcif_gz"
    if f == "pdb.gz" or p.endswith(".pdb.gz"):
        return "pdb_gz"
    if f == "cif" or p.endswith((".cif", ".mmcif")):
        return "mmcif"
    return "pdb"


def _norm_chemistry(chem: str) -> str:
    return _SCHEMA_CHEMISTRY_MAP.get(str(chem or "linear").strip().lower(), "linear")


def _default_topology_evidence(
    *,
    chemistry: str,
    source_artifact: str,
    structure_sha256: str,
    closure_obs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    schema_chem = _norm_chemistry(chemistry)
    cyclic = schema_chem != "linear"
    obs = closure_obs if isinstance(closure_obs, Mapping) else {}
    raw_dist = obs.get("bond_length_angstrom")
    raw_rng = obs.get("accepted_range_angstrom")
    in_rng = bool(obs.get("bond_length_in_range")) if "bond_length_in_range" in obs else (obs.get("verdict") == "PASS")
    conn_cnt = int(obs.get("matching_struct_conn_count") or 0)
    atom_pair = None
    if schema_chem == "head_to_tail_amide":
        atom_pair = "C_last-N_first"
    elif schema_chem == "disulfide":
        atom_pair = "SG-SG"
    elif schema_chem == "sidechain_lactam":
        atom_pair = "sidechain_amide"
    return {
        "input_closure_requirement": {
            "chemistry": schema_chem,
            "cyclic_requested": cyclic,
            "source": "gx_bio_entity.cohort",
            "details": str(chemistry or "linear"),
        },
        "raw_model_connectivity": {
            "present": conn_cnt > 0,
            "declared_connections": conn_cnt,
            "connection_ids": [],
            "inspected_before_gx_annotation": True,
            "source_artifact": source_artifact or "unknown",
            "raw_structure_sha256": structure_sha256 if len(structure_sha256) == 64 else None,
        },
        "gx_added_annotation": {
            "appended": False,
            "counts_as_independent_evidence": False,
            "reason": "raw_coordinates_preserved",
        },
        "coordinate_measured_closure": {
            "atom_pair": atom_pair,
            "raw_bond_length_angstrom": float(raw_dist) if isinstance(raw_dist, (int, float)) else None,
            "accepted_range_angstrom": (
                [float(raw_rng[0]), float(raw_rng[1])]
                if isinstance(raw_rng, (list, tuple)) and len(raw_rng) == 2
                else None
            ),
            "in_range": bool(in_rng) if cyclic else False,
        },
    }


def _norm_scores(raw_scores: Sequence[Mapping[str, Any]], capability: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in raw_scores or ():
        if not isinstance(item, Mapping):
            continue
        metric = str(item.get("metric") or "").strip()
        if not metric:
            continue
        val = item.get("value")
        entry: dict[str, Any] = {
            "metric": metric,
            "value": float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None,
            "capability": str(item.get("capability") or capability),
        }
        if item.get("unit") is not None:
            entry["unit"] = str(item["unit"])
        if isinstance(item.get("higher_is_better"), bool):
            entry["higher_is_better"] = item["higher_is_better"]
        if isinstance(item.get("scope"), Mapping):
            entry["scope"] = {
                str(k): v
                for k, v in item["scope"].items()
                if isinstance(v, (str, int, float, bool)) or v is None
            }
        out.append(entry)
    return out


def _norm_chain_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        toks = [t.strip() for t in raw.split(",") if t.strip()]
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        toks = [str(x).strip() for x in raw if str(x or "").strip()]
    else:
        toks = []
    seen: set[str] = set()
    out: list[str] = []
    for t in toks:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def resolve_cohort_member_chain_mapping(
    cohort_doc: Mapping[str, Any] | None,
    candidate_doc: Mapping[str, Any] | None = None,
    member_doc: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Single canonical cohort -> candidate -> member chain-mapping merger (shared by verifier and consumers).

    - Deep-merges `chain_sequences` and `target_chain_map` key-by-key so cohort-level chain sequences
      (e.g. inherited Light chain L) are NEVER discarded by member-level partial sequence maps.
    - Preserves ordered `binder_chains` and `receptor_chains`; an explicit empty inner `binder_chains: []`
      (or `receptor_chains: []`) when an outer layer declared non-empty roles is recorded as a
      contradiction and NEVER erases outer roles.
    """
    layers: list[tuple[str, Mapping[str, Any], Mapping[str, Any]]] = []
    for label, doc in (("cohort", cohort_doc), ("candidate", candidate_doc), ("member", member_doc)):
        if not isinstance(doc, Mapping):
            continue
        cm = doc.get("chain_mapping")
        layers.append((label, doc, cm if isinstance(cm, Mapping) else {}))

    binder_chains: list[str] = []
    receptor_chains: list[str] = []
    chain_sequences: dict[str, str] = {}
    target_chain_map: dict[str, str] = {}
    source_chain_map: dict[str, str] = {}
    contradictions: list[str] = []

    for label, doc, cm in layers:
        if "binder_chains" in cm:
            vals = _norm_chain_list(cm.get("binder_chains"))
            if not vals:
                if binder_chains:
                    contradictions.append(f"empty_{label}_binder_chains_override")
            elif binder_chains and not set(binder_chains).issubset(set(vals)):
                contradictions.append(
                    f"narrowed_{label}_binder_chains_override:outer={','.join(binder_chains)},inner={','.join(vals)}"
                )
            elif binder_chains and vals[:len(binder_chains)] != binder_chains:
                contradictions.append(
                    f"reordered_{label}_binder_chains_override:outer={','.join(binder_chains)},inner={','.join(vals)}"
                )
            else:
                binder_chains = vals
        elif cm.get("binder_chain") or doc.get("binder_chain"):
            vals = _norm_chain_list(cm.get("binder_chain") or doc.get("binder_chain"))
            if vals:
                if binder_chains and not set(binder_chains).issubset(set(vals)):
                    contradictions.append(
                        f"narrowed_{label}_binder_chain_override:outer={','.join(binder_chains)},inner={','.join(vals)}"
                    )
                elif binder_chains and vals[:len(binder_chains)] != binder_chains:
                    contradictions.append(
                        f"reordered_{label}_binder_chain_override:outer={','.join(binder_chains)},inner={','.join(vals)}"
                    )
                else:
                    binder_chains = vals

        if "receptor_chains" in cm:
            vals = _norm_chain_list(cm.get("receptor_chains"))
            if not vals:
                if receptor_chains:
                    contradictions.append(f"empty_{label}_receptor_chains_override")
            elif receptor_chains and not set(receptor_chains).issubset(set(vals)):
                contradictions.append(
                    f"narrowed_{label}_receptor_chains_override:outer={','.join(receptor_chains)},inner={','.join(vals)}"
                )
            elif receptor_chains and vals[:len(receptor_chains)] != receptor_chains:
                contradictions.append(
                    f"reordered_{label}_receptor_chains_override:outer={','.join(receptor_chains)},inner={','.join(vals)}"
                )
            else:
                receptor_chains = vals

        for seq_src in (doc.get("chain_sequences"), cm.get("chain_sequences")):
            if isinstance(seq_src, Mapping):
                for ck, cv in seq_src.items():
                    ck_s = str(ck).strip()
                    if not ck_s:
                        continue
                    cv_s = str(cv or "").strip().upper()
                    if cv_s:
                        chain_sequences[ck_s] = cv_s
                    elif ck_s in chain_sequences:
                        contradictions.append(f"empty_{label}_chain_sequence_override:{ck_s}")

        tmap = cm.get("target_chain_map")
        if isinstance(tmap, Mapping):
            for tk, tv in tmap.items():
                tk_s = str(tk).strip()
                tv_s = str(tv or "").strip()
                if tk_s and tv_s:
                    if tk_s in target_chain_map and target_chain_map[tk_s] != tv_s:
                        contradictions.append(
                            f"conflicting_{label}_target_chain_map_override:{tk_s}:{target_chain_map[tk_s]}->{tv_s}"
                        )
                    target_chain_map[tk_s] = tv_s

        smap = cm.get("source_chain_map")
        if isinstance(smap, Mapping):
            for sk, sv in smap.items():
                sk_s = str(sk).strip()
                sv_s = str(sv or "").strip()
                if sk_s and sv_s:
                    if sk_s in source_chain_map and source_chain_map[sk_s] != sv_s:
                        contradictions.append(
                            f"conflicting_{label}_source_chain_map_override:{sk_s}:{source_chain_map[sk_s]}->{sv_s}"
                        )
                    source_chain_map[sk_s] = sv_s

    # Unified forward map (reference/TargetSpec chain -> output receptor chain):
    # explicit target_chain_map takes precedence, augmented by receptor entries from source_chain_map
    # (e.g. source_chain_map={"A": "C"} on receptor_chains=["A"] => {"C": "A"}).
    effective_target_chain_map = dict(target_chain_map)
    rec_set = set(receptor_chains)
    for out_cid, src_cid in source_chain_map.items():
        if out_cid in rec_set and src_cid not in effective_target_chain_map:
            effective_target_chain_map[src_cid] = out_cid

    return {
        "binder_chains": binder_chains,
        "receptor_chains": receptor_chains,
        "chain_sequences": chain_sequences,
        "target_chain_map": target_chain_map,
        "source_chain_map": source_chain_map,
        "effective_target_chain_map": effective_target_chain_map,
        "contradictions": contradictions,
    }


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
    env_id: str = "gx-bio-entity",
    chemistry: str = "linear",
    randomness: Mapping[str, Any] | None = None,
    parent_lineage_chain: Sequence[Mapping[str, Any]] = (),
    require_complete: bool = False,
    chain_mapping: Mapping[str, Any] | None = None,
    denominators: Mapping[str, Any] | None = None,
    limitations: str | Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build a strictly valid frozen `gx.candidate_cohort/4` document (Draft 2020-12 compliant).

    - When a multi-chain candidate omits scalar `sequence` (`sequence=None`), BOTH `sequence`
      and `length` are omitted (Draft 2020-12 valid; zero chain concatenation or partial-chain
      misrepresentation) while ordered `binder_chains`, `receptor_chains`, and `chain_sequences`
      live in `chain_mapping` and `canonical_entity_key` is a deterministic composite over all
      ordered binder chains.
    - When `require_complete=True`, raises `ValueError` instead of silently skipping incomplete
      candidates so emitted membership strictly matches input membership.
    """
    eff_stage = str(stage or "generation").strip()
    eval_role = _STAGE_TO_EVAL_ROLE.get(eff_stage, "candidate_eval")
    eff_target_id = str(target_id or "unspecified").strip() or "unspecified"
    eff_cohort_id = str(job_id or "cohort").strip() or "cohort"
    base_step: dict[str, Any] = {
        "step_index": len(parent_lineage_chain),
        "stage_role": str(stage_role or eff_stage),
        "capability": str(capability),
        "architecture_family": str(architecture_family),
        "job_id": eff_cohort_id,
    }
    doc_lineage = [dict(x) for x in parent_lineage_chain] + [base_step]

    cohort_candidates: list[dict[str, Any]] = []
    for idx, cand in enumerate(candidates):
        states = list(cand.get("states") or ())
        if not states:
            if require_complete:
                raise ValueError(f"Candidate[{idx}] ({cand.get('candidate_id')!r}) has no states")
            continue
        primary_state = states[0]
        primary_files = list(primary_state.get("files") or ())
        if not primary_files:
            if require_complete:
                raise ValueError(f"Candidate[{idx}] ({cand.get('candidate_id')!r}) primary state has no files")
            continue
        primary_file = primary_files[0]
        eval_id_0 = str(primary_state["evaluation_id"])
        member_id_0 = str(primary_state["member_id"])
        cand_chem_raw = str(cand.get("chemistry") or primary_state.get("chemistry") or chemistry or "linear")
        cand_chem = _norm_chemistry(cand_chem_raw)
        raw_seq = cand.get("sequence")
        seq = str(raw_seq).strip().upper() if isinstance(raw_seq, str) else None
        primary_cm = dict(primary_state.get("chain_mapping") or {})
        comp_ids = (
            (primary_state.get("chemical_identity") or {}).get("comp_ids")
            if isinstance(primary_state.get("chemical_identity"), Mapping)
            else None
        )
        if cand.get("canonical_entity_key"):
            canon_key = str(cand["canonical_entity_key"])
        elif seq is None and isinstance(primary_cm.get("binder_chains"), list) and isinstance(primary_cm.get("chain_sequences"), Mapping):
            canon_key = compute_multichain_entity_key(primary_cm["binder_chains"], primary_cm["chain_sequences"], cand_chem_raw)
        else:
            canon_key = str(
                canonical_cyclic_key(seq or "", cand_chem_raw, comp_ids=comp_ids or ())
                or cand["candidate_id"]
            )

        primary_path = str(primary_file.get("artifact_ref") or primary_file.get("path") or "")
        primary_sha = str(primary_file["sha256"])
        primary_fmt = _norm_format(str(primary_file.get("format") or ""), primary_path)

        primary_topo = (
            dict(primary_state["topology_evidence"])
            if isinstance(primary_state.get("topology_evidence"), Mapping)
            else _default_topology_evidence(
                chemistry=cand_chem_raw,
                source_artifact=primary_path,
                structure_sha256=primary_sha,
                closure_obs=primary_state.get("closure") if isinstance(primary_state.get("closure"), Mapping) else None,
            )
        )
        primary_eval_lineage: dict[str, Any] = {
            "evaluation_id": eval_id_0,
            "stage": eff_stage,
            "canonical_entity_key": canon_key,
            "member_id": member_id_0,
            "conformer_structure_sha256": primary_sha if len(primary_sha) == 64 else None,
            "lineage_chain": list(doc_lineage),
        }

        conformer_members: list[dict[str, Any]] = []
        # Invariant: ONLY ONE representation per evaluation_id carries `raw_measurements`;
        # format copies OMIT `raw_measurements` completely (never `{}`).
        seen_raw_evals: set[str] = {eval_id_0}

        for s_pos, state in enumerate(states):
            s_eval_id = str(state["evaluation_id"])
            s_member_id = str(state["member_id"])
            s_files = list(state.get("files") or ())
            s_chem_raw = str(state.get("chemistry") or cand_chem_raw)
            for f_pos, finfo in enumerate(s_files):
                if s_pos == 0 and f_pos == 0:
                    continue
                is_first_for_eval = s_eval_id not in seen_raw_evals
                if is_first_for_eval:
                    seen_raw_evals.add(s_eval_id)
                fpath_str = str(finfo.get("artifact_ref") or finfo.get("path") or "")
                fsha = str(finfo["sha256"])
                ffmt = _norm_format(str(finfo.get("format") or ""), fpath_str)
                s_topo = (
                    dict(state["topology_evidence"])
                    if isinstance(state.get("topology_evidence"), Mapping)
                    else _default_topology_evidence(
                        chemistry=s_chem_raw,
                        source_artifact=fpath_str,
                        structure_sha256=fsha,
                        closure_obs=state.get("closure") if isinstance(state.get("closure"), Mapping) else None,
                    )
                )
                member_entry: dict[str, Any] = {
                    "member_id": s_member_id,
                    "conformer_structure_sha256": fsha,
                    "canonical_entity_key": canon_key,
                    "evaluation_id": s_eval_id,
                    "structure": {
                        "artifact_ref": fpath_str,
                        "format": ffmt,
                        "sha256": fsha,
                    },
                    "evaluation_lineage": {
                        "evaluation_id": s_eval_id,
                        "stage": eff_stage,
                        "canonical_entity_key": canon_key,
                        "member_id": s_member_id,
                        "conformer_structure_sha256": fsha if len(fsha) == 64 else None,
                        "lineage_chain": list(doc_lineage),
                    },
                    "topology_evidence": s_topo,
                    "lineage_chain": list(doc_lineage),
                    "chain_mapping": dict(state.get("chain_mapping") or {}),
                    "chemical_identity": dict(state.get("chemical_identity") or {}),
                    "scores": _norm_scores(state.get("scores") or (), capability),
                }
                if is_first_for_eval and isinstance(state.get("raw_measurements"), Mapping):
                    member_entry["raw_measurements"] = {
                        str(k): (float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None)
                        for k, v in state["raw_measurements"].items()
                        if v is None or (isinstance(v, (int, float)) and not isinstance(v, bool))
                    }
                if state.get("status_verdict"):
                    member_entry["verdict"] = state["status_verdict"]
                conformer_members.append(member_entry)

        entry: dict[str, Any] = {
            "candidate_id": str(cand["candidate_id"]),
            "member_id": member_id_0,
            "evaluation_id": eval_id_0,
            "chemistry": cand_chem,
            "canonical_entity_key": canon_key,
            "eval_role": eval_role,
            "structure": {
                "artifact_ref": primary_path,
                "format": primary_fmt,
                "sha256": primary_sha,
            },
            "chain_mapping": primary_cm,
            "chemical_identity": dict(primary_state.get("chemical_identity") or {}),
            "evaluation_lineage": primary_eval_lineage,
            "lineage_chain": list(doc_lineage),
            "topology_evidence": primary_topo,
            "scores": _norm_scores(primary_state.get("scores") or (), capability),
        }
        if seq is not None:
            entry["sequence"] = seq
            if len(seq) > 0:
                entry["length"] = len(seq)
        if isinstance(primary_state.get("raw_measurements"), Mapping):
            entry["raw_measurements"] = {
                str(k): (float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None)
                for k, v in primary_state["raw_measurements"].items()
                if v is None or (isinstance(v, (int, float)) and not isinstance(v, bool))
            }
        if conformer_members:
            entry["conformer_members"] = conformer_members
        if cand.get("provenance_routes"):
            entry["provenance_routes"] = list(cand["provenance_routes"])
        if isinstance(primary_state.get("closure"), Mapping):
            entry["closure"] = dict(primary_state["closure"])
        if isinstance(primary_state.get("chirality_verification"), Mapping):
            entry["chirality_verification"] = dict(primary_state["chirality_verification"])
        if isinstance(primary_state.get("verdicts"), Mapping):
            entry["verdicts"] = dict(primary_state["verdicts"])
        if isinstance(primary_state.get("chain_mapping"), Mapping):
            if primary_state["chain_mapping"].get("binder_chain"):
                entry["binder_chain"] = str(primary_state["chain_mapping"]["binder_chain"])
            if isinstance(primary_state["chain_mapping"].get("designed_chains"), list):
                entry["designed_chains"] = [str(c) for c in primary_state["chain_mapping"]["designed_chains"]]
        cohort_candidates.append(entry)

    if require_complete and len(cohort_candidates) != len(candidates):
        raise ValueError(
            f"CandidateCohortV4 completeness mismatch: input={len(candidates)} emitted={len(cohort_candidates)}"
        )

    produced_by: dict[str, Any] = {
        "capability": str(capability),
        "env_id": str(env_id or "gx-bio-entity"),
        "model_identity": {
            "capability": str(capability),
            "architecture_family": str(architecture_family),
            "stage_role": str(stage_role),
        },
        "randomness": dict(randomness) if isinstance(randomness, Mapping) else {"mode": "unknown", "seed": None},
    }
    doc: dict[str, Any] = {
        "schema": "gx.candidate_cohort/4",
        "cohort_id": eff_cohort_id,
        "target_id": eff_target_id,
        "produced_by": produced_by,
        "eval_role": eval_role,
        "lineage_chain": doc_lineage,
        "candidates": cohort_candidates,
    }
    if isinstance(chain_mapping, Mapping) and chain_mapping:
        doc["chain_mapping"] = dict(chain_mapping)
    if isinstance(denominators, Mapping) and denominators:
        doc["denominators"] = dict(denominators)
    if limitations:
        doc["limitations"] = limitations if isinstance(limitations, str) else "; ".join(str(x) for x in limitations)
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
