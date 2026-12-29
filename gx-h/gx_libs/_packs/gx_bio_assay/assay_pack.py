"""gx_bio_assay — Second independent DomainPack demonstrating zero-kernel-edit extensibility & cross-pack bridges.

Implements:
  - `assay.elisa_curve/1` (preserving plate/well/batch, condition, replicates, EC50, fit version, and unknown fields)
  - `assay.construct_map/1` (sealed `(bundle_ref, member_id) <-> construct_id <-> sample_id` + condition;
    `candidate_id` is display-only!)
  - Cross-pack bridge `calibrate(bio.evaluation_table/1, assay.elisa_curve/1[1..*], assay.construct_map/1)
    -> assay.calibrated_table/1`:
      * Preserves replicate hierarchy (NEVER forms model x well Cartesian product!).
      * Records exact per-row `parent_edges` linking each calibrated row ONLY to the specific ELISA curve
        artifact that supplied its wet-lab measurement.
      * Supports per-curve R15 retraction recomputation (`recompute_after_retraction`).
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence


def _preserve_unknown(raw: Mapping[str, Any], known: dict[str, Any]) -> dict[str, Any]:
    out = dict(known)
    extras = {k: v for k, v in raw.items() if k not in out}
    if extras:
        out["unknown_fields"] = extras
    return out


def read_elisa_curve(req: Mapping[str, Any]) -> dict[str, Any]:
    doc = json.loads(Path(req["raw_path"]).read_text(encoding="utf-8"))
    if not isinstance(doc, Mapping):
        raise ValueError("assay.elisa_curve/1 must be a JSON object")
    for k in ("plate_id", "batch_id", "construct_id", "sample_id", "condition"):
        if not str(doc.get(k) or "").strip():
            raise ValueError(f"assay.elisa_curve/1 missing required field {k!r}")
    wells = list(doc.get("wells") or ())
    replicates = list(doc.get("replicates") or ())
    ec50 = doc.get("ec50_nm")
    if ec50 is not None and (isinstance(ec50, bool) or not math.isfinite(float(ec50))):
        raise ValueError(f"invalid ec50_nm: {ec50!r}")
    known = {
        "schema": "gx.assay.elisa_curve/1",
        "object_type": "assay.elisa_curve/1",
        "raw_ref": str(req["raw_ref"]),
        "plate_id": str(doc["plate_id"]),
        "batch_id": str(doc["batch_id"]),
        "construct_id": str(doc["construct_id"]),
        "sample_id": str(doc["sample_id"]),
        "condition": str(doc["condition"]),
        "wells": wells,
        "replicates": replicates,
        "replicate_count": len(replicates) or len(wells),
        "ec50_nm": float(ec50) if ec50 is not None else None,
        "fit_version": str(doc["fit_version"]) if doc.get("fit_version") else None,
    }
    return _preserve_unknown(doc, known)


def read_construct_map(req: Mapping[str, Any]) -> dict[str, Any]:
    doc = json.loads(Path(req["raw_path"]).read_text(encoding="utf-8"))
    if not isinstance(doc, Mapping) or not isinstance(doc.get("mappings"), list):
        raise ValueError("assay.construct_map/1 requires 'mappings' list")
    known = {
        "schema": "gx.assay.construct_map/1",
        "object_type": "assay.construct_map/1",
        "raw_ref": str(req["raw_ref"]),
        "mappings": list(doc["mappings"]),
    }
    return _preserve_unknown(doc, known)


def read_calibrated_table(req: Mapping[str, Any]) -> dict[str, Any]:
    doc = json.loads(Path(req["raw_path"]).read_text(encoding="utf-8"))
    if not isinstance(doc, Mapping):
        raise ValueError("assay.calibrated_table/1 must be a JSON object")
    out = dict(doc)
    out["raw_ref"] = str(req["raw_ref"])
    return out


def _compute_summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    valid_rows = [r for r in rows if r.get("status", "VALID") == "VALID" and r.get("ec50_nm") is not None]
    retracted_rows = [r for r in rows if r.get("status") == "RETRACTED"]
    ec50s = [float(r["ec50_nm"]) for r in valid_rows]
    preds = [float(r["pred_score"]) for r in valid_rows if r.get("pred_score") is not None]
    return {
        "total_rows": len(rows),
        "valid_rows": len(valid_rows),
        "retracted_rows": len(retracted_rows),
        "mean_ec50_nm": round(sum(ec50s) / len(ec50s), 6) if ec50s else None,
        "mean_pred_score": round(sum(preds) / len(preds), 6) if preds else None,
    }


def bridge_calibrate(req: Mapping[str, Any]) -> dict[str, Any]:
    """Cross-pack bridge: calibrate(bio.evaluation_table/1, assay.elisa_curve/1[1..*], assay.construct_map/1)."""
    inputs = list(req.get("inputs") or ())
    pred_inp = next(i for i in inputs if i["role"] == "pred")
    map_inp = next(i for i in inputs if i["role"] == "mapping")
    wet_inps = [i for i in inputs if i["role"] == "wet"]

    pred_doc = json.loads(Path(pred_inp["path"]).read_text(encoding="utf-8"))
    map_doc = json.loads(Path(map_inp["path"]).read_text(encoding="utf-8"))
    params = dict(req.get("params") or {})
    metric_name = str(params.get("metric") or "iptm")

    # Index wet curves strictly by (construct_id, sample_id, condition) preserving exact artifact ref!
    wet_by_key: dict[tuple[str, str, str], tuple[dict[str, Any], dict[str, Any]]] = {}
    for w_inp in wet_inps:
        wdoc = json.loads(Path(w_inp["path"]).read_text(encoding="utf-8"))
        k = (str(wdoc["construct_id"]), str(wdoc["sample_id"]), str(wdoc["condition"]))
        if k in wet_by_key:
            raise ValueError(f"duplicate ELISA curve for {k!r}")
        wet_by_key[k] = (wdoc, w_inp)

    # Index sealed construct mapping strictly by (bundle_ref, member_id, condition) -> {construct_id, sample_id}
    # candidate_id is strictly display-only and NEVER used as join key!
    # Reject conflicting mappings for the same (bundle_ref, member_id, condition) loudly (never order-dependent overwrite!).
    origin_run = str(req.get("run_id") or "")
    map_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for m in map_doc.get("mappings") or ():
        bref_m = str(m["bundle_ref"])
        mid_m = str(m["member_id"])
        cond_m = str(m["condition"])
        cid_m = str(m["construct_id"])
        sid_m = str(m["sample_id"])
        mkey = (bref_m, mid_m, cond_m)
        if mkey in map_by_key:
            prev = map_by_key[mkey]
            if (str(prev["construct_id"]), str(prev["sample_id"])) != (cid_m, sid_m):
                raise ValueError(
                    f"ambiguous_construct_mapping:{mkey}: "
                    f"({prev['construct_id']},{prev['sample_id']}) vs ({cid_m},{sid_m})"
                )
        map_by_key[mkey] = dict(m)

    # Index prediction rows by (bundle_ref, member_id), collapsing multiple replicates into ONE construct-level row
    # (NO Cartesian product of models x wells!)
    pred_rows = list(pred_doc.get("rows") or ())
    pred_by_member: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for pr in pred_rows:
        # Only eligible general_downstream rows enter calibration (missing eligibility NEVER defaults to ELIGIBLE!)
        st = str((pr.get("eligibility_by_purpose") or {}).get("general_downstream") or "UNASSESSED").upper()
        if st != "ELIGIBLE":
            continue
        bref = str(pr.get("bundle_ref") or pred_doc.get("raw_ref") or pred_inp["ref"])
        pred_by_member.setdefault((bref, str(pr["member_id"])), []).append(pr)

    calibrated_rows: list[dict[str, Any]] = []
    row_lineage: list[dict[str, Any]] = []
    map_entries: list[dict[str, Any]] = []
    losses: list[dict[str, Any]] = []
    matched_wet_keys: set[tuple[str, str, str]] = set()

    for (bref, mid, cond), m_rec in sorted(map_by_key.items()):
        wkey = (str(m_rec["construct_id"]), str(m_rec["sample_id"]), cond)
        prows = pred_by_member.get((bref, mid)) or []
        wet_pair = wet_by_key.get(wkey)
        if not prows:
            losses.append({"reason": "unmatched_prediction", "bundle_ref": bref, "member_id": mid, "construct_id": wkey[0], "condition": cond})
            continue
        if wet_pair is None:
            losses.append({"reason": "unmatched_wet_curve", "bundle_ref": bref, "member_id": mid, "construct_id": wkey[0], "sample_id": wkey[1], "condition": cond})
            continue

        matched_wet_keys.add(wkey)
        wdoc, w_inp = wet_pair
        # Preserve per-model scores & interface status so cross-model divergence (e.g. AF3 0.9 vs AF2 0.1) is NEVER erased!
        scores_by_model: dict[str, list[float]] = {}
        iface_by_model: dict[str, list[str]] = {}
        all_scores: list[float] = []
        for pr in prows:
            mname = str(pr.get("model") or "unknown")
            ist = str((pr.get("eligibility_by_purpose") or {}).get("interface_check") or "UNASSESSED").upper()
            iface_by_model.setdefault(mname, []).append(ist)
            cell = (pr.get("metrics") or {}).get(metric_name)
            val = cell.get("value") if isinstance(cell, Mapping) else cell
            if val is not None and not isinstance(val, bool) and math.isfinite(float(val)):
                fv = float(val)
                all_scores.append(fv)
                scores_by_model.setdefault(mname, []).append(fv)
        pred_by_model = {m: round(sum(vs) / len(vs), 6) for m, vs in sorted(scores_by_model.items()) if vs}
        model_spread = round(max(pred_by_model.values()) - min(pred_by_model.values()), 6) if len(pred_by_model) > 1 else 0.0
        # Equal-model-weighted mean prevents duplicate seeds from one model biasing cross-model summary!
        pred_model_mean = round(sum(pred_by_model.values()) / len(pred_by_model), 6) if pred_by_model else None
        pred_row_mean = round(sum(all_scores) / len(all_scores), 6) if all_scores else None
        iface_passed = sum(1 for sts in iface_by_model.values() for s in sts if s == "PASS")
        iface_total = sum(len(sts) for sts in iface_by_model.values())
        distinct_models = sorted(set(scores_by_model) | set(iface_by_model))

        row_parents = [
            {"origin_run": origin_run, "role": "pred", "ref": pred_inp["ref"], "sha256": pred_inp["sha256"]},
            {"origin_run": origin_run, "role": "mapping", "ref": map_inp["ref"], "sha256": map_inp["sha256"]},
            {"origin_run": origin_run, "role": "wet", "ref": w_inp["ref"], "sha256": w_inp["sha256"]},
        ]
        row_id = f"cal::{bref}::{mid}::{wkey[0]}::{wkey[1]}::{cond}"
        cal_row = {
            "row_id": row_id,
            "bundle_ref": bref,
            "member_id": mid,
            "candidate_id_display": m_rec.get("candidate_id"),
            "construct_id": wkey[0],
            "sample_id": wkey[1],
            "condition": wkey[2],
            "plate_id": wdoc["plate_id"],
            "batch_id": wdoc["batch_id"],
            "wells": list(wdoc.get("wells") or ()),
            "wet_replicate_count": len(wdoc.get("replicates") or ()) or len(wdoc.get("wells") or ()),
            "pred_model_count": len(distinct_models),
            "pred_row_count": len(prows),
            "pred_metric": metric_name,
            "pred_score": pred_model_mean,
            "pred_score_weighting": "equal_per_model" if len(pred_by_model) > 1 else "single_model",
            "pred_row_mean": pred_row_mean,
            "pred_scores_by_model": pred_by_model,
            "pred_model_spread": model_spread,
            "pred_score_is_cross_model_mean": len(pred_by_model) > 1,
            "interface_check_by_model": {m: sorted(set(sts)) for m, sts in sorted(iface_by_model.items())},
            "interface_check_passed": iface_passed,
            "interface_check_total": iface_total,
            "ec50_nm": float(wdoc["ec50_nm"]) if wdoc.get("ec50_nm") is not None else None,
            "fit_version": str(wdoc["fit_version"]) if wdoc.get("fit_version") else None,
            "wet_curve_ref": w_inp["ref"],
            "status": "VALID",
            "parent_edges": row_parents,
        }
        calibrated_rows.append(cal_row)
        row_lineage.append({"row_id": row_id, "parent_edges": row_parents})
        map_entries.append(
            {
                "row_id": row_id,
                "bundle_ref": bref,
                "member_id": mid,
                "construct_id": wkey[0],
                "sample_id": wkey[1],
                "condition": wkey[2],
                "wet_curve_ref": w_inp["ref"],
                "cardinality": {"pred_models": len(distinct_models), "pred_rows": len(prows), "wet_replicates": cal_row["wet_replicate_count"]},
            }
        )

    for wkey, (_wdoc, w_inp) in sorted(wet_by_key.items()):
        if wkey not in matched_wet_keys:
            losses.append({"reason": "unused_wet_curve", "construct_id": wkey[0], "sample_id": wkey[1], "condition": wkey[2], "wet_curve_ref": w_inp["ref"]})

    calibrated_doc = {
        "schema": "gx.assay.calibrated_table/1",
        "object_type": "assay.calibrated_table/1",
        "bridge_pin": req.get("bridge_pin"),
        "rows": calibrated_rows,
        "summary": _compute_summary(calibrated_rows),
        "losses": losses,
    }
    return {
        "outputs": {"calibrated_table.json": {"content_json": calibrated_doc, "media_type": "application/json"}},
        "map_data": {"schema": "gx.assay.calibration_map/1", "entries": map_entries},
        "losses": losses,
        "row_lineage": row_lineage,
    }


def recompute_after_retraction(
    calibrated_doc: Mapping[str, Any],
    *,
    retracted_refs: Sequence[str],
) -> dict[str, Any]:
    """R15 single-curve retraction: invalidate rows hitting retracted refs while preserving prior retractions."""
    rset = {str(x) for x in retracted_refs}
    new_rows: list[dict[str, Any]] = []
    for row in calibrated_doc.get("rows") or ():
        r = dict(row)
        prev_by = list(r.get("retracted_by") or ())
        hit = [e["ref"] for e in (r.get("parent_edges") or ()) if str(e.get("ref")) in rset]
        if hit or r.get("status") == "RETRACTED":
            r["status"] = "RETRACTED"
            merged = list(dict.fromkeys([*prev_by, *hit]))
            if merged:
                r["retracted_by"] = merged
        else:
            r["status"] = "VALID"
        new_rows.append(r)
    out = dict(calibrated_doc)
    out["rows"] = new_rows
    out["summary"] = _compute_summary(new_rows)
    return out
