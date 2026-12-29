"""gx_bio_structure Views 4-5 + Pack Verifier: PredictionBundle, EvaluationTable, R8/R9, G-341.

Closes historical bio failure class #6:
  - Deduplicates equivalent CIF/PDB, `ranked_0` aliases, reruns, and cache hits by
    `observation_id = (origin_run, producer_job_or_acquisition_id, local_eval_id)` while
    keeping `relaxed` and `unrelaxed` as distinct states without inflating independent n.
  - Enforces whole-row selection on `(observation_id, member_id, model, seed, sample, state, structure_ref)`,
    explicitly forbidding cross-model best-column cherry-picking.
  - Preserves full-union R8/R9 receptor provenance aggregation across cohort, candidate, primary,
    and all conformers BEFORE dedup, delegating staged verification to `gx_bio_entity.verify_v3.verify_staged_job_v4`.
  - Preserves multi-axis G-341 denominators (`verified_jobs`, `general_downstream`, `interface_check`)
    and mixed-batch eligible-only delivery with full denominators and rejection reasons.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

import gx_bio_entity as gbe
from gx_bio_entity import verify_v3

_ELIG_SEVERITY = {
    "INELIGIBLE_CONTRADICTED": 5,
    "CONTRADICTED": 5,
    "FAIL": 5,
    "INELIGIBLE": 4,
    "INELIGIBLE_UNASSESSED": 3,
    "UNASSESSED": 2,
    "ELIGIBLE": 1,
    "PASS": 1,
}


def _merge_elig_status(cur: str | None, new: str | None) -> str | None:
    if not new:
        return cur
    nu = str(new).strip().upper()
    if not cur:
        return nu
    cu = str(cur).strip().upper()
    return nu if _ELIG_SEVERITY.get(nu, 3) > _ELIG_SEVERITY.get(cu, 3) else cu


def _rep_rank_key(rep: Mapping[str, Any]) -> tuple[int, int, int, str, str]:
    fmt_pri = 0 if str(rep.get("format") or "").lower() == "mmcif" else 1
    return (
        1 if rep.get("is_summary_alias") else 0,
        1 if rep.get("is_cache_or_rerun") else 0,
        fmt_pri,
        str(rep.get("structure_ref") or ""),
        str(rep.get("structure_sha256") or ""),
    )


def _metric_val_equal(a: Any, b: Any) -> bool:
    av = a.get("value") if isinstance(a, Mapping) else a
    bv = b.get("value") if isinstance(b, Mapping) else b
    if isinstance(av, bool) or isinstance(bv, bool):
        return av is bv
    if isinstance(av, (int, float)) and isinstance(bv, (int, float)):
        af, bf = float(av), float(bv)
        return math.isfinite(af) and math.isfinite(bf) and abs(af - bf) <= 1e-9
    return av == bv


def _obs_tuple(rec: Mapping[str, Any]) -> tuple[str, str, str]:
    oid = rec.get("observation_id")
    if isinstance(oid, (list, tuple)) and len(oid) == 3:
        return str(oid[0]), str(oid[1]), str(oid[2])
    if isinstance(oid, Mapping):
        return (
            str(oid.get("origin_run") or ""),
            str(oid.get("producer_job_or_acquisition_id") or oid.get("activity_id") or ""),
            str(oid.get("local_eval_id") or ""),
        )
    return (
        str(rec.get("origin_run") or ""),
        str(rec.get("producer_job_id") or rec.get("acquisition_id") or ""),
        str(rec.get("local_eval_id") or rec.get("evaluation_id") or ""),
    )


def _obs_key_str(t: tuple[str, str, str]) -> str:
    return f"{t[0]}::{t[1]}::{t[2]}"


# ---------------------------------------------------------------- View 4: PredictionBundle (bio.prediction_bundle/1)


def deduplicate_prediction_bundle(doc: Mapping[str, Any], *, raw_ref: str) -> dict[str, Any]:
    """Deduplicate CIF/PDB/`ranked_0`/reruns/caches by observation_id; split relaxed vs unrelaxed states.

    Idempotent on already-read `gx.bio.prediction_bundle/1` views (expands `representations` and preserves
    `canonical_structure_ref` + `representation_discrepancies`) and NEVER splices metric keys across distinct
    representations (order-independent whole-representation metric selection!).
    """
    incoming = list(doc.get("predictions") or doc.get("records") or ())
    raw_records: list[dict[str, Any]] = []
    for rec in incoming:
        if not isinstance(rec, Mapping):
            continue
        reps = rec.get("representations")
        if isinstance(reps, list) and reps:
            canon_ref = str(rec.get("canonical_structure_ref") or rec.get("structure_ref") or "")
            for rep in reps:
                if not isinstance(rep, Mapping):
                    continue
                flat = dict(rec)
                flat.pop("representations", None)
                flat["structure_ref"] = str(rep.get("structure_ref") or "")
                flat["structure_sha256"] = str(rep.get("structure_sha256") or "")
                flat["format"] = str(rep.get("format") or "mmcif").lower()
                flat["rank"] = rep.get("rank")
                flat["is_summary_alias"] = bool(rep.get("is_summary_alias", False))
                flat["is_cache_or_rerun"] = bool(rep.get("is_cache_or_rerun", False))
                flat["entity_digest"] = rep.get("entity_digest")
                flat["ligand_comp_ids"] = list(rep.get("ligand_comp_ids") or ())
                if "metrics" in rep:
                    flat["metrics"] = dict(rep.get("metrics") or {})
                elif flat["structure_ref"] == canon_ref and not flat["is_summary_alias"]:
                    flat["metrics"] = dict(rec.get("metrics") or {})
                else:
                    flat["metrics"] = {}
                raw_records.append(flat)
        else:
            flat = dict(rec)
            if not flat.get("structure_ref") and flat.get("canonical_structure_ref"):
                flat["structure_ref"] = flat["canonical_structure_ref"]
            if not flat.get("structure_sha256") and flat.get("canonical_structure_sha256"):
                flat["structure_sha256"] = flat["canonical_structure_sha256"]
            raw_records.append(flat)

    grouped_states: dict[tuple[str, str, str, str, str, str, str, str], dict[str, Any]] = {}
    independent_obs_ids: set[tuple[str, str, str]] = set()
    discrepancies: list[dict[str, Any]] = []
    for existing_disc in doc.get("representation_discrepancies") or ():
        if isinstance(existing_disc, Mapping):
            d = dict(existing_disc)
            if d not in discrepancies:
                discrepancies.append(d)

    for idx, rec in enumerate(raw_records):
        ot = _obs_tuple(rec)
        independent_obs_ids.add(ot)
        member_id = str(rec.get("member_id") or "m0")
        model = str(rec.get("model") or "model_1")
        seed = str(rec.get("seed") if rec.get("seed") is not None else "0")
        sample = str(rec.get("sample") if rec.get("sample") is not None else "0")
        state = str(rec.get("state") or "unrelaxed").strip().lower()
        if state not in ("relaxed", "unrelaxed"):
            raise ValueError(f"invalid structure state {state!r} on prediction[{idx}]")

        state_key = (ot[0], ot[1], ot[2], member_id, model, seed, sample, state)
        rep = {
            "structure_ref": str(rec.get("structure_ref") or ""),
            "structure_sha256": str(rec.get("structure_sha256") or ""),
            "format": str(rec.get("format") or "mmcif").lower(),
            "rank": rec.get("rank"),
            "is_summary_alias": bool(rec.get("is_summary_alias", False)),
            "is_cache_or_rerun": bool(rec.get("is_cache_or_rerun", False)),
            "entity_digest": rec.get("entity_digest"),
            "ligand_comp_ids": sorted(set(str(c).upper() for c in (rec.get("ligand_comp_ids") or ()))),
            "metrics": dict(rec.get("metrics") or {}),
        }
        if state_key not in grouped_states:
            grouped_states[state_key] = {
                "observation_id": list(ot),
                "observation_key": _obs_key_str(ot),
                "member_id": member_id,
                "model": model,
                "seed": seed,
                "sample": sample,
                "state": state,
                "canonical_structure_ref": rep["structure_ref"],
                "canonical_structure_sha256": rep["structure_sha256"],
                "representations": [rep],
                "parent_edges": list(rec.get("parent_edges") or ()),
                "target_ref": rec.get("target_ref") or doc.get("target_ref"),
                "metrics": {},
                "eligibility_by_purpose": {
                    str(pk): str(pv).strip().upper()
                    for pk, pv in (rec.get("eligibility_by_purpose") or {}).items()
                    if pv is not None and str(pv).strip()
                },
                "rejection_reasons": list(dict.fromkeys(str(r) for r in (rec.get("rejection_reasons") or ()) if str(r))),
                "verified_job_id": rec.get("verified_job_id"),
                "evaluator_version": rec.get("evaluator_version"),
                "independent": bool(rec.get("independent", False)),
            }
        else:
            slot = grouped_states[state_key]
            # Check cross-format molecular & metric discrepancies against ALL prior reps (order-independent!)
            for prev in slot["representations"]:
                if prev["ligand_comp_ids"] and rep["ligand_comp_ids"] and prev["ligand_comp_ids"] != rep["ligand_comp_ids"]:
                    pair_sorted = sorted([prev["ligand_comp_ids"], rep["ligand_comp_ids"]])
                    disc = {
                        "observation_key": _obs_key_str(ot),
                        "state": state,
                        "reason": "cross_format_ligand_comp_mismatch",
                        "first": pair_sorted[0],
                        "other": pair_sorted[1],
                    }
                    if disc not in discrepancies:
                        discrepancies.append(disc)
                if prev["entity_digest"] and rep["entity_digest"] and prev["entity_digest"] != rep["entity_digest"]:
                    pair_sorted = sorted([str(prev["entity_digest"]), str(rep["entity_digest"])])
                    disc = {
                        "observation_key": _obs_key_str(ot),
                        "state": state,
                        "reason": "cross_format_entity_digest_mismatch",
                        "first": pair_sorted[0],
                        "other": pair_sorted[1],
                    }
                    if disc not in discrepancies:
                        discrepancies.append(disc)
                shared_metrics = sorted(set(prev["metrics"]) & set(rep["metrics"]))
                for mk in shared_metrics:
                    if not _metric_val_equal(prev["metrics"][mk], rep["metrics"][mk]):
                        vals_sorted = sorted(
                            [json.dumps(prev["metrics"][mk], sort_keys=True), json.dumps(rep["metrics"][mk], sort_keys=True)]
                        )
                        disc = {
                            "observation_key": _obs_key_str(ot),
                            "state": state,
                            "reason": "cross_format_metric_mismatch",
                            "metric": mk,
                            "first": json.loads(vals_sorted[0]),
                            "other": json.loads(vals_sorted[1]),
                        }
                        if disc not in discrepancies:
                            discrepancies.append(disc)
            for pk, pv in (rec.get("eligibility_by_purpose") or {}).items():
                if pv is not None and str(pv).strip():
                    merged_st = _merge_elig_status(slot["eligibility_by_purpose"].get(str(pk)), str(pv))
                    if merged_st:
                        slot["eligibility_by_purpose"][str(pk)] = merged_st
            for rr in rec.get("rejection_reasons") or ():
                if str(rr) and str(rr) not in slot["rejection_reasons"]:
                    slot["rejection_reasons"].append(str(rr))
            for pe in rec.get("parent_edges") or ():
                if pe not in slot["parent_edges"]:
                    slot["parent_edges"].append(pe)
            if not slot["verified_job_id"] and rec.get("verified_job_id"):
                slot["verified_job_id"] = rec["verified_job_id"]
            if not slot["evaluator_version"] and rec.get("evaluator_version"):
                slot["evaluator_version"] = rec["evaluator_version"]
            if rec.get("independent"):
                slot["independent"] = True
            slot["representations"].append(rep)

    dedup_rows = []
    for k in sorted(grouped_states):
        row = dict(grouped_states[k])
        reps_sorted = sorted(row["representations"], key=_rep_rank_key)
        row["representations"] = reps_sorted
        canon = reps_sorted[0]
        row["canonical_structure_ref"] = canon["structure_ref"]
        row["canonical_structure_sha256"] = canon["structure_sha256"]
        # Whole-representation metric selection ONLY (NEVER splice metric keys across CIF and PDB!)
        chosen_metrics: dict[str, Any] = {}
        for r in reps_sorted:
            if r["metrics"]:
                chosen_metrics = dict(r["metrics"])
                break
        row["metrics"] = chosen_metrics
        dedup_rows.append(row)
    out = {
        "schema": "gx.bio.prediction_bundle/1",
        "object_type": "bio.prediction_bundle/1",
        "raw_ref": raw_ref,
        "target_ref": doc.get("target_ref"),
        "raw_record_count": int(doc.get("raw_record_count", len(raw_records))) if doc.get("schema") == "gx.bio.prediction_bundle/1" else len(raw_records),
        "deduplicated_state_count": len(dedup_rows),
        "n_independent_observations": len(independent_obs_ids),
        "records": dedup_rows,
        "representation_discrepancies": discrepancies,
    }
    extras = {k: v for k, v in doc.items() if k not in out and k not in ("predictions",)}
    if extras:
        out["unknown_fields"] = extras
    return out


def read_prediction_bundle(req: Mapping[str, Any]) -> dict[str, Any]:
    doc = json.loads(Path(req["raw_path"]).read_text(encoding="utf-8"))
    if not isinstance(doc, Mapping):
        raise ValueError("bio.prediction_bundle/1 input must be JSON object")
    return deduplicate_prediction_bundle(doc, raw_ref=str(req["raw_ref"]))


# ---------------------------------------------------------------- View 5: EvaluationTable (bio.evaluation_table/1)


def _row_identity(row: Mapping[str, Any]) -> tuple[str, str, str, str, str, str, str]:
    ot = _obs_tuple(row)
    return (
        _obs_key_str(ot),
        str(row.get("member_id") or ""),
        str(row.get("model") or ""),
        str(row.get("seed") if row.get("seed") is not None else ""),
        str(row.get("sample") if row.get("sample") is not None else ""),
        str(row.get("state") or "unrelaxed"),
        str(row.get("structure_ref") or row.get("canonical_structure_ref") or ""),
    )


def build_evaluation_table(bundle_view: Mapping[str, Any], *, raw_ref: str) -> dict[str, Any]:
    """Build `bio.evaluation_table/1` from deduplicated PredictionBundle with G-341 multi-axis denominators."""
    rows: list[dict[str, Any]] = []
    verified_jobs: set[str] = set()
    gen_eligible = 0
    gen_rejected = 0
    iface_pass = 0
    iface_fail = 0

    for rec in bundle_view.get("records") or ():
        sref = str(rec.get("canonical_structure_ref") or rec.get("structure_ref") or "")
        elig = dict(rec.get("eligibility_by_purpose") or {})
        # Missing eligibility NEVER silently defaults to ELIGIBLE!
        gen_status = str(elig.get("general_downstream") or "UNASSESSED").upper()
        iface_status = str(elig.get("interface_check") or "UNASSESSED").upper()
        if rec.get("verified_job_id"):
            verified_jobs.add(str(rec["verified_job_id"]))
        if gen_status == "ELIGIBLE":
            gen_eligible += 1
        else:
            gen_rejected += 1
        if iface_status == "PASS":
            iface_pass += 1
        elif iface_status == "FAIL":
            iface_fail += 1

        row = {
            "observation_id": list(_obs_tuple(rec)),
            "observation_key": _obs_key_str(_obs_tuple(rec)),
            "member_id": str(rec.get("member_id") or ""),
            "model": str(rec.get("model") or ""),
            "seed": str(rec.get("seed") if rec.get("seed") is not None else ""),
            "sample": str(rec.get("sample") if rec.get("sample") is not None else ""),
            "state": str(rec.get("state") or "unrelaxed"),
            "structure_ref": sref,
            "bundle_ref": raw_ref,
            "metrics": dict(rec.get("metrics") or {}),
            "evaluator_version": rec.get("evaluator_version"),
            "independent": bool(rec.get("independent", False)),
            "eligibility_by_purpose": {
                "general_downstream": gen_status,
                "backbone_downstream": str(elig.get("backbone_downstream") or gen_status).upper(),
                "interface_check": iface_status,
            },
            "rejection_reasons": list(rec.get("rejection_reasons") or ()),
            "parent_edges": list(rec.get("parent_edges") or ()),
        }
        row["row_id"] = "|".join(_row_identity(row))
        rows.append(row)

    total = len(rows)
    return {
        "schema": "gx.bio.evaluation_table/1",
        "object_type": "bio.evaluation_table/1",
        "raw_ref": raw_ref,
        "n_independent_observations": int(bundle_view.get("n_independent_observations", total)),
        "rows": rows,
        "denominators": {
            "verified_jobs_count": len(verified_jobs),
            "verified_job_ids": sorted(verified_jobs),
            "general_downstream": {"eligible": gen_eligible, "rejected": gen_rejected, "total": total},
            "interface_check": {"passed": iface_pass, "failed": iface_fail, "total": iface_pass + iface_fail},
        },
        "representation_discrepancies": list(bundle_view.get("representation_discrepancies") or ()),
    }


def filter_mixed_batch_for_purpose(
    eval_table: Mapping[str, Any],
    *,
    purpose: str = "general_downstream",
) -> dict[str, Any]:
    """Mixed-batch delivery: pass ONLY eligible rows downstream while preserving full denominator & rejections."""
    rows = list(eval_table.get("rows") or ())
    eligible: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for r in rows:
        st = str((r.get("eligibility_by_purpose") or {}).get(purpose) or "INELIGIBLE").upper()
        if st in ("ELIGIBLE", "PASS"):
            eligible.append(r)
        else:
            rejected.append(
                {
                    "row_id": r["row_id"],
                    "member_id": r["member_id"],
                    "status": st,
                    "rejection_reasons": list(r.get("rejection_reasons") or ()),
                }
            )
    return {
        "purpose": purpose,
        "full_denominator": len(rows),
        "eligible_count": len(eligible),
        "rejected_count": len(rejected),
        "eligible_rows": eligible,
        "rejected_summary": rejected,
    }


def select_best_row(
    eval_table: Mapping[str, Any],
    *,
    metric: str,
    direction: str = "max",
    purpose: str = "general_downstream",
) -> dict[str, Any]:
    """Whole-row selection: returns ONE complete eligible row (NEVER mixes columns across models!)."""
    filtered = filter_mixed_batch_for_purpose(eval_table, purpose=purpose)
    scored: list[tuple[float, str, dict[str, Any]]] = []
    for r in filtered["eligible_rows"]:
        m = (r.get("metrics") or {}).get(metric)
        val = m.get("value") if isinstance(m, Mapping) else m
        if val is None or isinstance(val, bool):
            continue
        scored.append((float(val), str(r["row_id"]), r))
    if not scored:
        return {"selected": None, "reason": "no_eligible_rows_with_metric", "full_denominator": filtered["full_denominator"]}
    if direction == "min":
        scored.sort(key=lambda x: (x[0], x[1]))
    else:
        scored.sort(key=lambda x: (-x[0], x[1]))
    chosen = scored[0][2]
    return {
        "selected": chosen,
        "selected_row_id": chosen["row_id"],
        "selection_metric": metric,
        "direction": direction,
        "full_denominator": filtered["full_denominator"],
        "eligible_count": filtered["eligible_count"],
    }


def validate_claimed_row_metrics(
    eval_table: Mapping[str, Any],
    claimed_metrics: Mapping[str, float],
    *,
    claimed_row_id: str | None = None,
) -> dict[str, Any]:
    """Reject cross-model best-column cherry-picking and NaN/non-finite comparisons."""
    for k, v in claimed_metrics.items():
        if v is None or isinstance(v, bool) or not math.isfinite(float(v)):
            return {"valid": False, "error": "NON_FINITE_CLAIMED_METRIC", "detail": f"metric {k!r}={v!r} is non-finite"}
    rows = list(eval_table.get("rows") or ())
    candidates = [r for r in rows if claimed_row_id is None or r["row_id"] == claimed_row_id]
    for r in candidates:
        rm = r.get("metrics") or {}
        ok = True
        for k, v in claimed_metrics.items():
            cell = rm.get(k)
            rval = cell.get("value") if isinstance(cell, Mapping) else cell
            if rval is None or isinstance(rval, bool):
                ok = False
                break
            try:
                rf = float(rval)
                vf = float(v)
            except (TypeError, ValueError):
                ok = False
                break
            if not (math.isfinite(rf) and math.isfinite(vf) and abs(rf - vf) <= 1e-9):
                ok = False
                break
        if ok:
            return {"valid": True, "matched_row_id": r["row_id"]}
    return {
        "valid": False,
        "error": "CHERRY_PICKED_CROSS_ROW_METRICS",
        "detail": "claimed metric combination does not exist on any single (observation_id, member_id, model, seed, sample, state, structure_ref) row",
    }


def read_evaluation_table(req: Mapping[str, Any]) -> dict[str, Any]:
    doc = json.loads(Path(req["raw_path"]).read_text(encoding="utf-8"))
    if not isinstance(doc, Mapping):
        raise ValueError("bio.evaluation_table/1 input must be JSON object")
    if doc.get("schema") == "gx.bio.evaluation_table/1" and isinstance(doc.get("rows"), list):
        out = dict(doc)
        out["raw_ref"] = str(req["raw_ref"])
        return out
    bundle = deduplicate_prediction_bundle(doc, raw_ref=str(req["raw_ref"]))
    return build_evaluation_table(bundle, raw_ref=str(req["raw_ref"]))


def bridge_collect_evaluation(req: Mapping[str, Any]) -> dict[str, Any]:
    by_role = {inp["role"]: inp for inp in req.get("inputs") or ()}
    b_inp = by_role["bundle"]
    bdoc = json.loads(Path(b_inp["path"]).read_text(encoding="utf-8"))
    origin_run = str(req.get("run_id") or "")
    # ALWAYS run deduplicate_prediction_bundle (even if schema=='gx.bio.prediction_bundle/1' is already set!)
    bundle = deduplicate_prediction_bundle(bdoc, raw_ref=b_inp["ref"])
    table = build_evaluation_table(bundle, raw_ref=b_inp["ref"])
    bundle_edge: dict[str, Any] = {"role": "bundle", "ref": b_inp["ref"]}
    if b_inp.get("sha256"):
        bundle_edge["sha256"] = b_inp["sha256"]
    if origin_run:
        bundle_edge["origin_run"] = origin_run
    row_lineage: list[dict[str, Any]] = []
    for r in table["rows"]:
        pedges = list(r.get("parent_edges") or ())
        if not any(isinstance(e, Mapping) and str(e.get("ref") or "") == b_inp["ref"] for e in pedges):
            pedges.append(dict(bundle_edge))
        r["parent_edges"] = pedges
        row_lineage.append({"row_id": r["row_id"], "parent_edges": pedges})
    return {
        "outputs": {"evaluation_table.json": {"content_json": table, "media_type": "application/json"}},
        "map_data": {"bundle_ref": b_inp["ref"], "row_count": len(table["rows"])},
        "losses": [],
        "row_lineage": row_lineage,
    }


# ---------------------------------------------------------------- Pack Verifier (delegates to gx_bio_entity.verify_v3 v4!)


def verify_structure_job(req: Mapping[str, Any]) -> dict[str, Any]:
    """Isolated read-only pack verifier (`gx_bio_structure.verifier/2`) reusing R8/R9 verified v4 core."""
    admission = dict(req.get("admission") or {})
    params = dict(admission.get("params") or {})
    staged_in = req.get("staged_files") or {}
    staged_files: dict[str, tuple[Path, str]] = {
        str(name): (Path(meta["path"]), str(meta["sha256"]))
        for name, meta in staged_in.items()
    }
    admitted_inputs = dict(req.get("admitted_inputs") or {})
    published = [{"output_name": k, "sha256": sha} for k, (_, sha) in sorted(staged_files.items())]

    # 1. Load AUTHORITATIVE frozen admitted inputs FIRST (inline params can NEVER override frozen artifacts!)
    admitted_ts = None
    admitted_ec = None
    admitted_req = None
    ref_struct_path = None
    for edge in admission.get("inputs") or ():
        if not isinstance(edge, Mapping):
            continue
        role = str(edge.get("role") or "")
        eref = str(edge.get("ref") or edge.get("artifact_ref") or "")
        meta = admitted_inputs.get(eref)
        if not isinstance(meta, Mapping):
            continue
        epath = Path(meta["path"])
        if role == "target_spec" and admitted_ts is None:
            admitted_ts = json.loads(epath.read_text(encoding="utf-8"))
        elif role == "evaluation_criteria" and admitted_ec is None:
            admitted_ec = json.loads(epath.read_text(encoding="utf-8"))
        elif role == "request" and admitted_req is None:
            admitted_req = json.loads(epath.read_text(encoding="utf-8"))
        elif role == "reference_structure" and ref_struct_path is None:
            ref_struct_path = epath

    # Detect inline param attempting to contradict a frozen admitted target_spec!
    inline_ts = params.get("target_spec")
    if admitted_ts is not None and inline_ts is not None and inline_ts != admitted_ts:
        return {
            "schema": "gx.sci_verification_receipt/1",
            "job_id": str(req["job_id"]),
            "run_id": str(req["run_id"]),
            "capability": str(req["capability"]),
            "verifier_id": "gx_bio_structure.verifier/2",
            "operator_version": "gx.bio_structure/2.0.0",
            "overall_scientific_verdict": "CONTRADICTED",
            "reason": "inline_target_spec_conflicts_with_frozen_admitted_input",
            "published_outputs": published,
        }
    target_spec = admitted_ts if admitted_ts is not None else inline_ts
    eval_criteria = admitted_ec if admitted_ec is not None else params.get("evaluation_criteria")
    request_doc = admitted_req if admitted_req is not None else params.get("request_doc")

    # 2. Honor ALL real target-chain selection params (`selected_target_chain`, `antigen_chain`, `target_chain`)!
    chain_candidates = {
        k: str(params[k]).strip()
        for k in ("selected_target_chain", "antigen_chain", "target_chain")
        if params.get(k) is not None and str(params[k]).strip()
    }
    if len(set(chain_candidates.values())) > 1:
        return {
            "schema": "gx.sci_verification_receipt/1",
            "job_id": str(req["job_id"]),
            "run_id": str(req["run_id"]),
            "capability": str(req["capability"]),
            "verifier_id": "gx_bio_structure.verifier/2",
            "operator_version": "gx.bio_structure/2.0.0",
            "overall_scientific_verdict": "CONTRADICTED",
            "reason": f"conflicting_selected_target_chain_params:{chain_candidates}",
            "published_outputs": published,
        }
    selected_target_chain = next(iter(chain_candidates.values()), None)

    contract_schemas = params.get("contract_schemas")
    if contract_schemas is None:
        default_schema = Path(__file__).resolve().parents[3] / "contracts" / "science_io.schema.json"
        if default_schema.is_file():
            contract_schemas = {
                "science_io": {
                    "path": str(default_schema),
                    "sha256": hashlib.sha256(default_schema.read_bytes()).hexdigest(),
                }
            }

    return verify_v3.verify_staged_job_v4(
        job_id=str(req["job_id"]),
        run_id=str(req["run_id"]),
        capability=str(req["capability"]),
        staged_files=staged_files,
        target_spec=target_spec,
        evaluation_criteria=eval_criteria,
        reference_structure_path=ref_struct_path,
        request_doc=request_doc,
        selected_target_chain=selected_target_chain,
        contract_schemas=contract_schemas,
        verifier_id="gx_bio_structure.verifier/2",
        operator_version="gx.bio_structure/2.0.0",
    )
