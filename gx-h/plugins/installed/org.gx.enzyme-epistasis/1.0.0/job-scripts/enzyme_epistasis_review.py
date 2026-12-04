"""Stage-aware and epistasis-aware CPU enzyme joint review (supports arbitrary parents & {WT, A, B, AB}).

Inherits all four stage-aware endpoint boundaries from glycosidase-activity-review@3:
- initial_rate_kinetics
- post_preheat_residual_activity
- continuous_reaction_timepoint_rate
- cumulative_yield_through_timepoint

Adds full combinatorial epistasis adjudication:
- Verifies exact (parent_sequence_sha256, canonical_variant_id, sequence_sha256) identity binding
  across panel, kinetic models, coupled stability models, single-site stability models, and measurements;
- Computes delta(A), delta(B), delta(AB), non-additive coupling epsilon = M(AB) - [M(A)+M(B)-M(WT)],
  direction-aware epistasis_class (positive_epistasis / additive / negative_epistasis), and
  beats_best_single separated strictly into model_predicted vs paired same-stage experimental;
- Strictly quarantines single-site-only stability models (SA-MPNN / ThermoMPNN): multi-mutant
  coupled predictions remain UNASSESSED (single_site_model_scope) and additive_reference_only
  is never promoted as a coupled prediction or beats_best_single signal;
- Blocks false synergistic promotion whenever AB exhibits negative epistasis, steric clash, or
  experimental degradation relative to best single mutant.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Mapping

VALID_STAGES = frozenset({
    "initial_rate_kinetics",
    "post_preheat_residual_activity",
    "continuous_reaction_timepoint_rate",
    "cumulative_yield_through_timepoint",
})

ENDPOINT_DIRECTION = {
    "kcat": "higher_is_better",
    "Km": "lower_is_better",
    "kcat_over_Km": "higher_is_better",
    "residual_activity_fraction": "higher_is_better",
    "continuous_rate": "higher_is_better",
    "cumulative_yield": "higher_is_better",
    "tm_c": "higher_is_better",
    "ddg": "lower_is_better",
    "delta_joint_nll": "lower_is_better",
}


def _load_optional_json(path: Path | None) -> dict[str, Any] | None:
    if path is None or str(path) in ("", "NONE", "none", "null", "/dev/null"):
        return None
    if not path.is_file():
        return None
    raw = path.read_text(encoding="utf-8").strip()
    if not raw or raw == "{}":
        return None
    doc = json.loads(raw)
    if not isinstance(doc, dict) or not doc:
        return None
    if doc.get("sentinel") is True or doc.get("empty") is True:
        return None
    return doc


def _classify_epistasis(eps: float, direction: str, tol: float = 0.05) -> str:
    if direction == "higher_is_better":
        if eps > tol:
            return "positive_epistasis"
        if eps < -tol:
            return "negative_epistasis"
        return "additive"
    if eps < -tol:
        return "positive_epistasis"
    if eps > tol:
        return "negative_epistasis"
    return "additive"


def _beats_best_single(m_a: float, m_b: float, m_ab: float, direction: str) -> tuple[bool, float]:
    if direction == "higher_is_better":
        best = max(m_a, m_b)
        return (m_ab > best), (m_ab - best)
    best = min(m_a, m_b)
    return (m_ab < best), (best - m_ab)


def _verify_identity_binding(
    panel: Mapping[str, Any],
    report: Mapping[str, Any],
    *,
    label: str,
    require_all_variants: bool = True,
) -> dict[str, Mapping[str, Any]]:
    if report.get("parent_id") != panel["parent_id"]:
        raise ValueError(
            f"{label}: parent_id conflict ({report.get('parent_id')!r} vs panel {panel['parent_id']!r})."
        )
    rep_pseq = report.get("parent_sequence_sha256") or report.get("sequence_sha256")
    if rep_pseq != panel["parent_sequence_sha256"]:
        raise ValueError(
            f"{label}: parent_sequence_sha256 conflict ({rep_pseq!r} vs panel {panel['parent_sequence_sha256']!r})."
        )
    if report.get("panel_sha256") and report["panel_sha256"] != panel["panel_sha256"]:
        raise ValueError(
            f"{label}: panel_sha256 conflict ({report['panel_sha256']!r} vs panel {panel['panel_sha256']!r})."
        )

    expected_by_id = {v["id"]: v for v in panel["variants"]}
    rows_by_id: dict[str, Mapping[str, Any]] = {}
    for r in report.get("rows") or ():
        vid = r.get("id")
        if vid == "WT":
            if r.get("sequence_sha256") and r["sequence_sha256"] != panel["parent_sequence_sha256"]:
                raise ValueError(f"{label}: WT sequence_sha256 mismatch.")
            rows_by_id["WT"] = r
            continue
        if vid not in expected_by_id:
            continue
        pv = expected_by_id[vid]
        if r.get("canonical_variant_id") and r["canonical_variant_id"] != pv["canonical_variant_id"]:
            raise ValueError(
                f"{label}: canonical_variant_id mismatch for {vid}: {r['canonical_variant_id']} vs {pv['canonical_variant_id']}."
            )
        if r.get("sequence_sha256") and r["sequence_sha256"] != pv["sequence_sha256"]:
            raise ValueError(
                f"{label}: sequence_sha256 mismatch for {vid}: {r['sequence_sha256']} vs {pv['sequence_sha256']}."
            )
        rows_by_id[vid] = r

    if require_all_variants:
        missing = sorted(set(expected_by_id) - set(rows_by_id))
        if missing:
            raise ValueError(f"{label}: missing variant rows {missing}.")
    return rows_by_id


def _eval_quad_metric(
    m_wt: float,
    m_a: float,
    m_b: float,
    m_ab: float,
    *,
    direction: str,
    unit: str,
    tol: float = 0.05,
) -> dict[str, Any]:
    d_a = m_a - m_wt
    d_b = m_b - m_wt
    d_ab = m_ab - m_wt
    expected_add = m_a + m_b - m_wt
    eps = m_ab - expected_add
    beats, margin = _beats_best_single(m_a, m_b, m_ab, direction)
    epi_cls = _classify_epistasis(eps, direction, tol=tol)
    a_fav = (d_a > 0) if direction == "higher_is_better" else (d_a < 0)
    b_fav = (d_b > 0) if direction == "higher_is_better" else (d_b < 0)
    return {
        "direction": direction,
        "unit": unit,
        "wt": round(m_wt, 6),
        "a": round(m_a, 6),
        "b": round(m_b, 6),
        "ab": round(m_ab, 6),
        "delta_a": round(d_a, 6),
        "delta_b": round(d_b, 6),
        "delta_ab": round(d_ab, 6),
        "additive_expectation": round(expected_add, 6),
        "epsilon": round(eps, 6),
        "epistasis_class": epi_cls,
        "beats_best_single": bool(beats),
        "margin_vs_best_single": round(margin, 6),
        "both_singles_favorable_but_ab_degraded": bool(a_fav and b_fav and not beats),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel", required=True, type=Path)
    parser.add_argument("--activity-a", required=True, type=Path)
    parser.add_argument("--activity-b", required=True, type=Path)
    parser.add_argument("--temperature-model", required=True, type=Path)
    parser.add_argument("--coupled-stability", required=True, type=Path)
    parser.add_argument("--measurements", required=True, type=Path)
    parser.add_argument("--single-site-a", default=None, type=Path)
    parser.add_argument("--single-site-b", default=None, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()

    panel_raw = args.panel.read_bytes()
    panel = json.loads(panel_raw)
    if panel.get("schema") != "gx.enzyme_variant_panel/2":
        raise ValueError(f"Expected gx.enzyme_variant_panel/2 panel, got {panel.get('schema')!r}.")
    import hashlib
    panel["panel_sha256"] = hashlib.sha256(panel_raw).hexdigest()

    act_docs = [
        ("activity_a", json.loads(args.activity_a.read_bytes())),
        ("activity_b", json.loads(args.activity_b.read_bytes())),
        ("temperature_model", json.loads(args.temperature_model.read_bytes())),
    ]
    coupled_doc = json.loads(args.coupled_stability.read_bytes())
    if not coupled_doc.get("multi_mutation_coupled", False):
        raise ValueError(
            f"coupled_stability input ({coupled_doc.get('method')!r}) is NOT a multi-mutation coupled model; "
            f"single-site models must be passed via single_site_a / single_site_b."
        )

    meas_doc = json.loads(args.measurements.read_bytes())
    single_a_doc = _load_optional_json(args.single_site_a)
    single_b_doc = _load_optional_json(args.single_site_b)

    # Verify strict (parent_sequence_sha256, canonical_variant_id, sequence_sha256) across all model inputs
    act_maps: dict[str, tuple[dict[str, Any], dict[str, Mapping[str, Any]]]] = {}
    for slot, doc in act_docs:
        if doc.get("schema") != "gx.enzyme_activity_scores/2":
            raise ValueError(f"{slot}: expected gx.enzyme_activity_scores/2, got {doc.get('schema')!r}.")
        mname = str(doc["method"])
        act_maps[mname] = (doc, _verify_identity_binding(panel, doc, label=mname))

    coupled_name = str(coupled_doc["method"])
    coupled_rows = _verify_identity_binding(panel, coupled_doc, label=coupled_name)

    single_site_models: list[tuple[str, dict[str, Any], dict[str, Mapping[str, Any]]]] = []
    seen_single_methods: set[str] = set()
    for slot_lbl, sdoc in (("single_site_a", single_a_doc), ("single_site_b", single_b_doc)):
        if sdoc is None:
            continue
        # Padded sentinel (measurements ref aliased to omitted optional slot)
        if sdoc.get("schema") != "gx.enzyme_stability_scores/2":
            continue
        sname = str(sdoc["method"])
        if sname in seen_single_methods:
            continue
        seen_single_methods.add(sname)
        srows = _verify_identity_binding(panel, sdoc, label=sname)
        single_site_models.append((sname, sdoc, srows))

    # Parse stage-aware experimental measurements (supports empty or multi-stage paired observations)
    target_stage = meas_doc.get("target_stage") or "initial_rate_kinetics"
    if target_stage not in VALID_STAGES:
        raise ValueError(f"Unsupported target_stage {target_stage!r}; valid stages: {sorted(VALID_STAGES)}.")

    exp_parent = meas_doc.get("parent_id")
    if exp_parent and exp_parent != panel["parent_id"]:
        raise ValueError(f"measurements.parent_id ({exp_parent!r}) disagrees with panel ({panel['parent_id']!r}).")
    if meas_doc.get("parent_sequence_sha256") and meas_doc["parent_sequence_sha256"] != panel["parent_sequence_sha256"]:
        raise ValueError("measurements.parent_sequence_sha256 disagrees with panel.")

    # Index experimental records by (stage, endpoint, variant_id)
    variant_by_id = {v["id"]: v for v in panel["variants"]}
    variant_by_canon = {v["canonical_variant_id"]: v for v in panel["variants"]}
    exp_records: list[dict[str, Any]] = []
    observed_any_ids: set[str] = set()
    observed_target_ids: set[str] = set()
    observed_zero_ids: set[str] = set()
    stage_buckets: dict[str, list[dict[str, Any]]] = {s: [] for s in sorted(VALID_STAGES)}

    for raw_rec in meas_doc.get("records") or meas_doc.get("measurements") or ():
        stage = str(raw_rec.get("stage") or "initial_rate_kinetics")
        if stage not in VALID_STAGES:
            raise ValueError(f"Unknown experimental stage {stage!r} in measurements.")
        ep = str(raw_rec.get("endpoint") or "kcat")
        vid_raw = str(raw_rec.get("variant_id") or raw_rec.get("id") or "")
        if vid_raw == "WT":
            vid = "WT"
        elif vid_raw in variant_by_id:
            vid = vid_raw
        elif vid_raw in variant_by_canon:
            vid = variant_by_canon[vid_raw]["id"]
        else:
            continue
        if vid != "WT" and raw_rec.get("sequence_sha256"):
            if raw_rec["sequence_sha256"] != variant_by_id[vid]["sequence_sha256"]:
                raise ValueError(f"Measurement sequence_sha256 mismatch for {vid}.")
        val = raw_rec.get("value")
        if val is None:
            continue
        if type(val) not in (int, float) or not math.isfinite(val) or val < 0:
            raise ValueError(f"Invalid experimental measurement value {val!r} for {vid}/{ep}.")
        norm_rec = {
            "variant_id": vid,
            "stage": stage,
            "endpoint": ep,
            "value": float(val),
            "unit": raw_rec.get("unit"),
            "wt_value": raw_rec.get("wt_value"),
            "condition_key": str(raw_rec.get("condition_key") or "default"),
            "source_ref": raw_rec.get("source_ref"),
        }
        exp_records.append(norm_rec)
        stage_buckets[stage].append(norm_rec)
        if vid != "WT":
            observed_any_ids.add(vid)
            if stage == target_stage:
                observed_target_ids.add(vid)
            if float(val) == 0.0:
                observed_zero_ids.add(vid)

    # Index experimental values by (stage, condition_key, endpoint) -> {vid: value}
    exp_grid: dict[tuple[str, str, str], dict[str, float]] = {}
    for rec in exp_records:
        key = (rec["stage"], rec["condition_key"], rec["endpoint"])
        bucket = exp_grid.setdefault(key, {})
        bucket[rec["variant_id"]] = rec["value"]
        if rec["wt_value"] is not None and "WT" not in bucket:
            bucket["WT"] = float(rec["wt_value"])

    # Per-quad {WT, A, B, AB} epistasis analysis
    quad_analyses: list[dict[str, Any]] = []
    for g in panel.get("epistasis_groups") or ():
        if not g.get("complete_quad"):
            continue
        a_id, b_id = g["component_single_ids"][0], g["component_single_ids"][1]
        ab_id = g["combined_id"]

        # 1. Full-sequence kinetic models (log2 scale, where additivity = multiplicative fold change)
        model_activity_epi: dict[str, dict[str, Any]] = {}
        for mname, (mdoc, mrows) in act_maps.items():
            ep_out: dict[str, Any] = {}
            for ep in mdoc["units"]:
                direction = ENDPOINT_DIRECTION.get(ep, "higher_is_better")
                m_wt = 0.0  # log2(WT/WT) = 0
                m_a = float(mrows[a_id]["log2_ratio_to_wt"][ep])
                m_b = float(mrows[b_id]["log2_ratio_to_wt"][ep])
                m_ab = float(mrows[ab_id]["log2_ratio_to_wt"][ep])
                ep_out[ep] = _eval_quad_metric(
                    m_wt, m_a, m_b, m_ab,
                    direction=direction,
                    unit=f"log2_ratio_to_wt({mdoc['units'][ep]})",
                    tol=0.05,
                )
            model_activity_epi[mname] = ep_out

        # 2. Coupled structural/sequence stability model (e.g. LigandMPNN delta_joint_nll)
        c_dir = "lower_is_better" if coupled_doc.get("direction") == "lower_is_more_stable" else "higher_is_better"
        coupled_epi = {
            coupled_name: _eval_quad_metric(
                0.0,
                float(coupled_rows[a_id]["score"]),
                float(coupled_rows[b_id]["score"]),
                float(coupled_rows[ab_id]["score"]),
                direction=c_dir,
                unit=str(coupled_doc.get("unit") or "nats"),
                tol=0.05,
            )
        }

        # 3. Single-site stability models — STRICTLY QUARANTINED (never promoted as coupled prediction!)
        single_site_refs: dict[str, dict[str, Any]] = {}
        for sname, sdoc, srows in single_site_models:
            ab_row = srows[ab_id]
            single_site_refs[sname] = {
                "model_scope_status": "UNASSESSED (single_site_model_scope)",
                "is_coupled_prediction": False,
                "single_a_score": srows[a_id].get("score"),
                "single_b_score": srows[b_id].get("score"),
                "ab_coupled_score": None,
                "additive_reference_only": ab_row.get("additive_reference_only"),
                "epsilon": None,
                "beats_best_single": None,
                "unit": sdoc.get("unit"),
                "direction": sdoc.get("direction"),
                "note": "Single-site predictor cannot estimate AB epistasis; additive_reference_only is excluded from coupled synergy & beats_best_single gates.",
            }

        # 4. Paired same-stage experimental epistasis
        exp_epi_by_stage: list[dict[str, Any]] = []
        target_exp_beats: bool | None = None
        target_exp_class: str | None = None
        for (st, ckey, ep), vals in sorted(exp_grid.items()):
            if {"WT", a_id, b_id, ab_id} <= set(vals):
                direction = ENDPOINT_DIRECTION.get(ep, "higher_is_better")
                res = _eval_quad_metric(
                    vals["WT"], vals[a_id], vals[b_id], vals[ab_id],
                    direction=direction,
                    unit=f"measured({ep})",
                    tol=0.05 * max(abs(vals["WT"]), 1e-6),
                )
                entry = {
                    "stage": st,
                    "condition_key": ckey,
                    "endpoint": ep,
                    "matches_target_stage": st == target_stage,
                    **res,
                }
                exp_epi_by_stage.append(entry)
                if st == target_stage and target_exp_beats is None:
                    target_exp_beats = res["beats_best_single"]
                    target_exp_class = res["epistasis_class"]

        # Model-predicted beats_best_single summary (ONLY across true multi-mutation models!)
        coupled_beats = coupled_epi[coupled_name]["beats_best_single"]
        coupled_neg_clash = (
            coupled_epi[coupled_name]["epistasis_class"] == "negative_epistasis"
            or coupled_epi[coupled_name]["both_singles_favorable_but_ab_degraded"]
        )
        act_kcat_beats = [
            ep_d["kcat"]["beats_best_single"]
            for ep_d in model_activity_epi.values()
            if "kcat" in ep_d
        ]
        act_kcat_neg = any(
            ep_d["kcat"]["epistasis_class"] == "negative_epistasis"
            for ep_d in model_activity_epi.values()
            if "kcat" in ep_d
        )

        # Anti-masquerade adjudication: never promote AB as synergistic if coupled model or experiment shows negative epistasis / clash
        if target_exp_beats is False or target_exp_class == "negative_epistasis":
            adjudication = "NEGATIVE_EPISTASIS_OR_SUBOPTIMAL_EXPERIMENTAL"
            synergy_blocked = True
        elif coupled_neg_clash or not coupled_beats:
            adjudication = "COUPLED_MODEL_ANTAGONISTIC_OR_NON_SUPERIOR"
            synergy_blocked = True
        elif target_exp_beats is True and target_exp_class == "positive_epistasis":
            adjudication = "EXPERIMENTALLY_SUPPORTED_POSITIVE_EPISTASIS"
            synergy_blocked = False
        else:
            adjudication = "MODEL_PREDICTED_CANDIDATE_UNVERIFIED_EXPERIMENTALLY"
            synergy_blocked = False

        quad_analyses.append({
            "group_id": g["group_id"],
            "wt_id": "WT",
            "single_a_id": a_id,
            "single_b_id": b_id,
            "combined_id": ab_id,
            "combined_canonical_id": g["combined_canonical_id"],
            "min_pair_distance_angstrom": g.get("min_pair_distance_angstrom"),
            "spatial_proximity_class": g.get("spatial_proximity_class"),
            "coupled_stability_epistasis": coupled_epi,
            "activity_models_epistasis": model_activity_epi,
            "single_site_stability_references": single_site_refs,
            "experimental_epistasis": exp_epi_by_stage,
            "summary": {
                "coupled_stability_beats_best_single": coupled_beats,
                "coupled_stability_epistasis_class": coupled_epi[coupled_name]["epistasis_class"],
                "activity_kcat_beats_best_single_votes": f"{sum(act_kcat_beats)}/{len(act_kcat_beats)}",
                "any_activity_kcat_negative_epistasis": act_kcat_neg,
                "experimental_target_stage_status": "ASSESSED" if target_exp_beats is not None else "UNASSESSED",
                "experimental_beats_best_single": target_exp_beats,
                "experimental_epistasis_class": target_exp_class,
                "synergistic_claim_blocked": synergy_blocked,
                "adjudication": adjudication,
            },
        })

    # Build per-variant consolidated summary table
    variant_rows: list[dict[str, Any]] = []
    for v in panel["variants"]:
        vid = v["id"]
        variant_rows.append({
            "id": vid,
            "canonical_variant_id": v["canonical_variant_id"],
            "n_mutations": v["n_mutations"],
            "sequence_sha256": v["sequence_sha256"],
            "coupled_stability": {
                "method": coupled_name,
                "score": coupled_rows[vid]["score"],
                "rank": coupled_rows[vid]["rank"],
                "is_coupled_prediction": True,
            },
            "single_site_stability_references": {
                sname: {
                    "score": srows[vid].get("score"),
                    "model_scope_status": srows[vid].get("model_scope_status"),
                    "additive_reference_only": srows[vid].get("additive_reference_only"),
                }
                for sname, _, srows in single_site_models
            },
            "activity_log2_ratio_to_wt": {
                mname: mrows[vid]["log2_ratio_to_wt"]
                for mname, (_, mrows) in act_maps.items()
            },
            "observed_any_stage": vid in observed_any_ids,
            "observed_target_stage": vid in observed_target_ids,
        })

    first_act = act_docs[0][1]
    report = {
        "schema": "gx.enzyme_epistasis_review/1",
        "parent_id": panel["parent_id"],
        "parent_sequence_sha256": panel["parent_sequence_sha256"],
        "panel_sha256": panel["panel_sha256"],
        "assay_sha256": first_act.get("assay_sha256"),
        "substrate_id": first_act.get("substrate_id"),
        "substrate_name": first_act.get("substrate_name"),
        "substrate_smiles": first_act.get("substrate_smiles"),
        "temperature_c": first_act.get("temperature_c"),
        "ph": first_act.get("ph"),
        "duration_minutes": first_act.get("duration_minutes"),
        "target_stage": target_stage,
        "n_variants": len(panel["variants"]),
        "n_single_variants": panel["n_single_variants"],
        "n_multi_variants": panel["n_multi_variants"],
        "n_epistasis_quads": len(quad_analyses),
        "n_observed_variants": len(observed_any_ids),
        "n_target_observed_variants": len(observed_target_ids),
        "n_observed_zero_variants": len(observed_zero_ids),
        "observed_zero_ids": sorted(observed_zero_ids),
        "target_endpoint_evaluation": {
            "target_stage": target_stage,
            "n_target_paired_variants": len(observed_target_ids),
            "status": "ASSESSED" if observed_target_ids else "UNASSESSED",
            "reason_code": "paired_target_stage_observed" if observed_target_ids else "time_stage_unverified",
        },
        "stage_record_counts": {st: len(recs) for st, recs in stage_buckets.items()},
        "conditioned_on_by_method": {
            mname: list(mdoc.get("conditioned_on") or ())
            for mname, (mdoc, _) in act_maps.items()
        },
        "training_overlap_by_method": {
            mname: {
                "status": "unaudited_arbitrary_parent",
                "recorded_note": (mdoc.get("metadata") or {}).get("training_overlap"),
                "supports_prospective_holdout": False,
            }
            for mname, (mdoc, _) in act_maps.items()
        },
        "epistasis_quads": quad_analyses,
        "rows": variant_rows,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
