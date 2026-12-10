"""Minimal, strictly read-only formal enzyme domain projection for closeout export.

Activated ONLY when the closed Run contains (at event_id <= through_event):
1. A published, succeeded Job artifact of declared kind 'glycosidase_activity_review'
   (schema gx.glycosidase_activity_review/1 or /2), OR
2. A published, anchored source-evidence record (v62_source_extraction / v62_evidence_review)
   declaring an explicit enzyme attribution class (e.g. multi_enzyme_system_yield or
   single_enzyme_initial_rate_kinetics) or schema gx.enzyme_literature_attribution/1.

Never performs site-wide keyword scanning of non-enzyme runs, never invokes a model at
export time, and never rejects or bounces run closeout. Both default-OFF and 3-flags-ON
(RSI=shadow) configurations consume this exact same projection.
"""
from __future__ import annotations

import json
from typing import Any, Mapping

from adapters.scientific import enzyme_claims

from ..artifacts import ArtifactService
from ..domain import ids
from . import upcasters

LEGAL_PATTERNS = frozenset({"concordant_favorable", "concordant_unfavorable", "mixed_or_tied"})

EXPLICIT_ATTRIBUTION_CLASSES = (
    "multi_enzyme_system_yield",
    "single_enzyme_initial_rate_kinetics",
    "post_preheat_residual_activity",
    "continuous_reaction_timepoint_rate",
    "cumulative_yield_through_timepoint",
)

SINGLE_ENZYME_ATTRIBUTION_CLASSES = frozenset({
    "single_enzyme_initial_rate_kinetics",
    "post_preheat_residual_activity",
    "continuous_reaction_timepoint_rate",
})


def _extract_attribution_class(doc: Mapping[str, Any]) -> str | None:
    explicit = doc.get("attribution_class")
    if isinstance(explicit, str) and explicit in EXPLICIT_ATTRIBUTION_CLASSES:
        return explicit
    # Historical extractions put the declared category first in applicability,
    # sometimes followed by a parenthesized account of the experimental context.
    legacy = str(doc.get("applicability") or "").partition(" (")[0].strip()
    return legacy if legacy in EXPLICIT_ATTRIBUTION_CLASSES else None


def _summarize_review_artifact(ref: str, sha256: str, doc: Mapping[str, Any]) -> dict[str, Any]:
    rows = doc.get("rows") if isinstance(doc.get("rows"), list) else []
    formal_summary = doc.get("formal_model_summary") if isinstance(doc.get("formal_model_summary"), dict) else None
    if formal_summary is not None:
        n_variants = int(formal_summary.get("n_variants", doc.get("n_variants", len(rows))))
        n_fav = int(formal_summary.get("concordant_favorable", 0))
        fav_ids = list(formal_summary.get("concordant_favorable_ids") or ())
        fvo = list(formal_summary.get("favorable_vs_observed") or ())
    else:
        n_variants = int(doc.get("n_variants", len(rows)))
        fav_ids = [str(r["id"]) for r in rows if isinstance(r, dict) and r.get("point_estimate_pattern") == "concordant_favorable"]
        n_fav = len(fav_ids)
        fvo = []

    n_obs = int(doc.get("n_observed_variants", 0))
    target_eval = doc.get("target_endpoint_evaluation") if isinstance(doc.get("target_endpoint_evaluation"), dict) else None
    if target_eval is not None:
        n_target_obs = int(target_eval.get("n_target_paired_variants", doc.get("n_target_observed_variants", 0)))
        target_status = str(target_eval.get("status") or "UNASSESSED")
        target_reason = str(target_eval.get("reason_code") or "time_stage_unverified")
        target_ep = target_eval.get("target_endpoint")
        target_zero_ids = list(target_eval.get("target_observed_zero_ids") or ())
    else:
        n_target_obs = int(doc["n_target_observed_variants"]) if "n_target_observed_variants" in doc else 0
        target_status = "UNASSESSED"
        target_reason = "time_stage_unverified"
        target_ep = None
        target_zero_ids = []

    exploratory = []
    for item in doc.get("exploratory_analyses") or ():
        if isinstance(item, dict):
            exploratory.append({
                "analysis_id": item.get("analysis_id"),
                "label": item.get("label"),
                "formal_gate": False,
                "exploratory_only": True,
                "calibrated": bool(item.get("calibrated", False)),
                "n_variants": item.get("n_variants", n_variants),
                "n_matching": item.get("n_matching"),
                "matching_ids": list(item.get("matching_ids") or ()),
                "provenance": item.get("provenance"),
            })

    cohort_groups, populations, cohorts_paired = enzyme_claims.cohort_populations(doc)
    conditions = {
        k: doc[k]
        for k in ("substrate_id", "temperature_c", "ph", "duration_minutes")
        if doc.get(k) is not None
    }
    return {
        "artifact_ref": ref,
        "sha256": sha256,
        "schema": doc.get("schema"),
        "method_version": doc.get("capability_version"),
        "conditioned_on_by_method": doc.get("conditioned_on_by_method", {}),
        "evidence_summary": list(doc.get("evidence_summary") or ()),
        "parent_id": doc.get("parent_id"),
        "substrate_id": doc.get("substrate_id"),
        "temperature_c": doc.get("temperature_c"),
        "ph": doc.get("ph"),
        "duration_minutes": doc.get("duration_minutes"),
        "conditions": conditions,
        "source_type_distinction": {
            "formal_model_counts": "model_prediction",
            "paired_observations": "experimental_measurement",
        },
        "n_variants": n_variants,
        "n_concordant_favorable": n_fav,
        "concordant_favorable_ids": fav_ids,
        "n_observed_variants": n_obs,
        "n_target_observed_variants": n_target_obs,
        **({"target_counts": {"absolute": target_eval["n_target_absolute_variants"],
                               "paired": n_target_obs, "log2_effect": target_eval["n_target_log2_effect_variants"]}}
           if target_eval and "n_target_absolute_variants" in target_eval else {}),
        "target_observed_zero_ids": target_zero_ids,
        "target_endpoint_status": target_status,
        "target_endpoint_reason_code": target_reason,
        "target_endpoint": target_ep,
        **({"unmatched_cohorts": list(target_eval.get("unmatched_cohorts") or ())}
           if target_eval and doc.get("schema") == "gx.glycosidase_activity_review/3" else {}),
        "per_endpoint_paired": cohorts_paired,
        "endpoint_cohorts": cohort_groups,
        "condition_populations": populations,
        "favorable_vs_observed": fvo,
        "prospective_holdout_evaluation": doc.get("prospective_holdout_evaluation"),
        "training_overlap_by_method": doc.get("training_overlap_by_method"),
        "exploratory_analyses": exploratory,
    }


def _summarize_epistasis_artifact(ref: str, sha256: str, doc: Mapping[str, Any]) -> dict[str, Any]:
    """Project plugin-derived {WT, A, B, AB} epistasis review strictly read-only, keeping model vs experimental and @1 vs @2 distinct."""
    schema_name = str(doc.get("schema") or "gx.enzyme_epistasis_review/1")
    cap_version = str(
        doc.get("capability_version")
        or "enzyme-epistasis-review@" + schema_name.rsplit("/", 1)[-1]
    )
    conditions = {
        k: doc[k]
        for k in ("substrate_id", "temperature_c", "ph", "duration_minutes", "target_stage")
        if doc.get(k) is not None
    }
    recorded = doc.get("conditioned_on_by_method") or {}
    quads = []
    any_unverified_legacy_units = False
    for q in doc.get("epistasis_quads") or ():
        if not isinstance(q, dict):
            continue
        objects = [q.get("wt_id") or "WT", q.get("single_a_id"), q.get("single_b_id"), q.get("combined_id")]
        model_entries = []
        for mname, mval in (q.get("coupled_stability_epistasis") or {}).items():
            if isinstance(mval, dict):
                model_entries.append({
                    "source_type": "model_prediction",
                    "conditioned_on": recorded.get(mname, "unknown"),
                    "method": mname,
                    "output_claim": "coupled_stability",
                    "metric": "coupled_stability_epistasis",
                    "scale": mval.get("unit"),
                    "epsilon": mval.get("epsilon"),
                    "beats_best_single": mval.get("beats_best_single"),
                    "epistasis_class": mval.get("epistasis_class"),
                    "operands": {k: mval[k] for k in ("wt", "a", "b", "ab") if k in mval},
                })
        for mname, ep_map in (q.get("activity_models_epistasis") or {}).items():
            if not isinstance(ep_map, dict):
                continue
            for ep_name, ep_val in ep_map.items():
                if isinstance(ep_val, dict):
                    model_entries.append({
                        "source_type": "model_prediction",
                        "conditioned_on": recorded.get(mname, "unknown"),
                        "method": mname,
                        "output_claim": enzyme_claims.prediction_claim(mname),
                        "metric": ep_name,
                        "scale": ep_val.get("unit"),
                        "epsilon": ep_val.get("epsilon"),
                        "beats_best_single": ep_val.get("beats_best_single"),
                        "epistasis_class": ep_val.get("epistasis_class"),
                        "operands": {k: ep_val[k] for k in ("wt", "a", "b", "ab") if k in ep_val},
                    })
        experimental_entries = []
        for exp in q.get("experimental_epistasis") or ():
            if isinstance(exp, dict):
                unit_verified = exp.get("unit_verified") is True
                audit_note = exp.get("unit_audit_note", "unverified_units_legacy_v1")
                if not unit_verified and audit_note == "unverified_units_legacy_v1":
                    any_unverified_legacy_units = True
                experimental_entries.append({
                    "source_type": "experimental_measurement",
                    **({k: exp[k] for k in ("observations_by_variant", "replicate_aggregation", "operand_statistics") if k in exp}),
                    "stage": exp.get("stage"),
                    "condition_key": exp.get("condition_key"),
                    "matches_target_stage": bool(exp.get("matches_target_stage")),
                    "metric": exp.get("endpoint"),
                    "scale": exp.get("unit"),
                    "unit_verified": unit_verified,
                    **({"unit_audit_note": audit_note} if not unit_verified else {}),
                    **({"raw_units_by_variant": dict(exp["raw_units_by_variant"])} if isinstance(exp.get("raw_units_by_variant"), dict) else {}),
                    "epsilon": exp.get("epsilon"),
                    "beats_best_single": exp.get("beats_best_single"),
                    "epistasis_class": exp.get("epistasis_class"),
                    "operands": {k: exp[k] for k in ("wt", "a", "b", "ab") if k in exp},
                })
        quads.append({
            "group_id": q.get("group_id"),
            "objects": [o for o in objects if o],
            "combined_canonical_id": q.get("combined_canonical_id"),
            "min_pair_distance_angstrom": q.get("min_pair_distance_angstrom"),
            "model_predictions": model_entries,
            "experimental_measurements": experimental_entries,
            "summary": dict(q.get("summary") or {}),
        })
    t_eval = doc.get("target_endpoint_evaluation") if isinstance(doc.get("target_endpoint_evaluation"), dict) else {}
    return {
        "artifact_ref": ref,
        "sha256": sha256,
        "schema": schema_name,
        "evidence_summary": list(doc.get("evidence_summary") or ()),
        "capability_version": cap_version,
        "has_unverified_legacy_units": any_unverified_legacy_units,
        **({"target_endpoint": t_eval["target_endpoint"]} if "target_endpoint" in t_eval else {}),
        "parent_id": doc.get("parent_id"),
        "conditions": conditions,
        "n_variants": int(doc.get("n_variants", 0)),
        "n_epistasis_quads": int(doc.get("n_epistasis_quads", len(quads))),
        "n_observed_variants": int(doc.get("n_observed_variants", 0)),
        "n_target_observed_variants": (int(doc.get("n_target_observed_variants", 0))
                                       if doc.get("n_target_observed_variants", 0) is not None else None),
        "target_endpoint_status": str(t_eval.get("status") or "UNASSESSED"),
        "target_endpoint_reason_code": str(t_eval.get("reason_code") or "time_stage_unverified"),
        **({"target_counts": {"absolute": doc["n_target_observed_variants"],
                              "paired": t_eval["n_target_paired_variants"],
                              "log2_effect": t_eval["n_target_log2_effect_variants"],
                              "complete_quads": t_eval["n_target_complete_quads"]}}
           if t_eval.get("n_target_complete_quads") is not None else {}),
        "quads": quads,
    }


def _target_scope(review):
    target = review.get("target_endpoint") or {}
    fields = [target.get("measurement_stage"), target.get("endpoint")]
    fields.extend(f"{key}={value}" for key, value in (target.get("conditions") or {}).items())
    label = ", ".join(field for field in fields if field)
    return f" [{label}]" if label else ""


def _display_count(value):
    return "—" if value is None else str(value)


def _statistic_text(row, zh):
    text = f"{row['subject']} / {row['metric']} ({row.get('condition_key') or row.get('stage') or '—'})"
    if row.get("statistic") == "mean":
        if zh:
            text += (f"：收到 {row['n_received']} 行，定位 {row['n_located']} 行，采用 {row['n_used']} 行，"
                     f"均值 {row['value']:.6g}，范围 {row['min']:.6g}–{row['max']:.6g} {row.get('unit') or ''}")
        else:
            text += (f": received {row['n_received']}, located {row['n_located']}, used {row['n_used']}; "
                     f"mean {row['value']:.6g}, range {row['min']:.6g}–{row['max']:.6g} {row.get('unit') or ''}")
    reference = row.get("reference")
    if isinstance(reference, dict) and isinstance(reference.get("value"), (int, float)):
        text += f" (vs {reference.get('subject') or 'reference'} {reference['value']:.6g} {reference.get('unit') or ''})"
    if row.get("directions"):
        text += f" ({', '.join(row['directions'])})"
    if row.get("judgment_note"):
        text += " — " + row["judgment_note"]
    return text


def _review_rows(conn, run_id, through_event, visible=None):
    visible = json.dumps(list(visible)) if visible is not None else None
    return conn.execute(
        """SELECT DISTINCT a.artifact_ref, a.sha256, a.kind, a.job_id, MIN(e.event_id) AS first_event
           FROM events e
           JOIN artifacts a ON a.run_id = e.run_id
                            AND a.artifact_ref = COALESCE(
                                json_extract(e.payload_json, '$.result_ref'),
                                json_extract(e.payload_json, '$.artifact_ref')
                            )
           LEFT JOIN jobs j ON j.job_id = a.job_id
           WHERE e.run_id = ?
             AND e.event_id <= ?
             AND e.kind = 'v6.node.settled'
             AND json_extract(e.payload_json, '$.status') IN ('SUCCEEDED', 'REUSED')
             AND (? IS NULL OR a.artifact_ref IN (SELECT value FROM json_each(?)))
             AND a.published = 1
             AND a.kind IN (SELECT value FROM json_each(?))
             AND (a.job_id IS NULL OR j.status = 'SUCCEEDED')
           GROUP BY a.artifact_ref, a.sha256, a.kind
           ORDER BY first_event ASC, a.artifact_ref ASC""",
        (run_id, through_event, visible, visible, json.dumps(list(enzyme_claims.REVIEW_SCHEMAS))),
    ).fetchall()


def _claim_support(use, ref, claims, visible):
    support = {}
    for claim in claims:
        decision = use.assess(ref, "REPORT_FORMAL_METRIC", measurement={"output_claim": claim})
        basis = decision.provenance_basis
        inputs = []
        for pin in basis.get("inputs", ()):
            if visible is None:
                inputs.append(pin)
            elif pin["artifact_ref"] in visible:
                inputs.append({**pin, **({"dependency_refs": [r for r in pin["dependency_refs"] if r in visible]}
                                         if "dependency_refs" in pin else {})})
        support[claim] = {"status": decision.status, "reason_code": decision.reason_code, "inputs": inputs,
                          "missing_roles": basis.get("missing_roles", []),
                          **({"empty_counts": basis["empty_counts"]} if "empty_counts" in basis else {})}
    return support


def _epistasis_projection(ref, sha256, doc, use, visible):
    review = _summarize_epistasis_artifact(ref, sha256, doc)
    claims = {"panel", *enzyme_claims.EPISTASIS_SUMMARY_FIELDS}
    if "target_endpoint" in (doc.get("target_endpoint_evaluation") or {}):
        claims.update(("target_endpoint", "paired_count"))
    for quad in review["quads"]:
        claims.update(p["output_claim"] for p in quad["model_predictions"])
    support = _claim_support(use, ref, sorted(claims), visible)
    review["claim_support"] = support
    if support["panel"]["status"] != "ELIGIBLE":
        review.update(n_variants=None, n_epistasis_quads=None)
    observations = support["observations"]
    if observations["status"] != "ELIGIBLE":
        review.update(target_endpoint_status="UNASSESSED", target_endpoint_reason_code=observations["reason_code"],
                      n_observed_variants=None, n_target_observed_variants=None, evidence_summary=[])
        review.pop("target_counts", None)
    target = support.get("target_endpoint", observations)
    count = support.get("paired_count", observations)
    if target["status"] != "ELIGIBLE":
        if "target_endpoint" in support:
            review.update(conditions={}, target_endpoint=None)
        review.update(target_endpoint_status="UNASSESSED", target_endpoint_reason_code=target["reason_code"])
        review.pop("target_counts", None)
    if count["status"] != "ELIGIBLE":
        review["n_target_observed_variants"] = None
    ranking = support["model_ranking"]
    for quad in review["quads"]:
        if support["panel"]["status"] != "ELIGIBLE":
            quad.update(min_pair_distance_angstrom=None, panel_reason_code=support["panel"]["reason_code"])
        active = []
        withheld = []
        for row in quad["model_predictions"]:
            claim = support[row["output_claim"]]
            if claim["status"] == "ELIGIBLE":
                active.append(row)
            else:
                withheld.append({"method": row["method"], "metric": row["metric"], "output_claim": row["output_claim"],
                                 "status": "UNASSESSED", "reason_code": claim["reason_code"]})
        quad.update(model_predictions=active, withheld_model_predictions=withheld)
        summary = quad["summary"]
        for claim, fields in enzyme_claims.EPISTASIS_SUMMARY_FIELDS.items():
            if support[claim]["status"] != "ELIGIBLE":
                summary.update(fields)
        summary.update(model_ranking_status="ASSESSED" if ranking["status"] == "ELIGIBLE" else "UNASSESSED",
                       model_ranking_reason_code=ranking["reason_code"])
        if target["status"] != "ELIGIBLE":
            summary.update(enzyme_claims.EPISTASIS_SUMMARY_FIELDS["observations"])
            for measurement in quad["experimental_measurements"]:
                measurement["matches_target_stage"] = None
        if observations["status"] != "ELIGIBLE":
            quad["experimental_measurements"] = []
            summary.pop("measurement_identity_notes", None)
    return review


def project_publications(reviews, publications):
    """Project the same affected claims on generic Job outputs and Lead settlements."""
    affected = {r["artifact_ref"]: r for r in reviews if
                any(c["status"] != "ELIGIBLE" for c in r.get("claim_support", {}).values())}
    for output in publications:
        review = affected.get(output.get("artifact_ref"))
        if review is None:
            continue
        # A raw preview can contain withdrawn predictions and live measurements mixed together.
        if "observation" in output:
            output.pop("observation")
            output["read_with"] = "gx_read_artifact"
        support = review["claim_support"]
        summary = output.get("summary")
        is_epistasis = "quads" in review
        inactive = set()
        if support.get("panel", {}).get("status", "ELIGIBLE") != "ELIGIBLE":
            inactive.update(("n_variants", "n_epistasis_quads"))
            if isinstance(summary, dict):
                summary["n_variants"] = None
                if is_epistasis:
                    summary.update(n_epistasis_quads=None, n_single_variants=None, n_multi_variants=None)
        if support.get("observations", {}).get("status", "ELIGIBLE") != "ELIGIBLE":
            inactive.add("n_observed_variants")
            if is_epistasis:
                inactive.update(enzyme_claims.EPISTASIS_OBSERVATION_METRICS)
            output.pop("evidence_summary", None)
            if isinstance(summary, dict):
                summary["n_observed_variants"] = None
                for field in ("n_observed_zero_variants", "observed_zero_ids"):
                    if field in summary or is_epistasis:
                        summary[field] = None
                if is_epistasis:
                    summary["n_target_observed_variants"] = None
            output["experimental_support"] = {"status": review["target_endpoint_status"],
                                              "reason_code": review["target_endpoint_reason_code"]}
        if support.get("paired_count", {}).get("status", "ELIGIBLE") != "ELIGIBLE":
            inactive.add("n_target_observed_variants")
            if isinstance(summary, dict) and "n_target_observed_variants" in summary:
                summary["n_target_observed_variants"] = None
        if support.get("target_endpoint", {}).get("status", "ELIGIBLE") != "ELIGIBLE":
            output.pop("evidence_summary", None)
            output["experimental_support"] = {"status": review["target_endpoint_status"],
                                              "reason_code": review["target_endpoint_reason_code"]}
        if support.get("model_ranking", {}).get("status", "ELIGIBLE") != "ELIGIBLE":
            output["model_ranking_support"] = {"status": "UNASSESSED", "reason_code": support["model_ranking"]["reason_code"]}
            if isinstance(summary, dict):
                for field in ("n_concordant_favorable", "concordant_favorable_ids"):
                    if field in summary:
                        summary[field] = None
        for rows, key in (("metrics", "metric_id"), ("verified_metrics", "metric_id"), ("endpoint_rows", "id")):
            if rows in output:
                output[rows] = [m for m in output[rows] if m[key] not in inactive]
        if "endpoint_rows" in output:
            output["endpoint_total"] = len(output["endpoint_rows"])


def _review_projection(conn, assets, row, use, *, visible=None):
    """Resolve the review and its model inputs using the same pins for a brief and a report."""
    from ..errors import GxError
    from . import manifest
    ref = row["artifact_ref"]
    if use.assess(ref, "REPORT_FORMAL_METRIC").status != "ELIGIBLE":
        return None
    try:
        doc = json.loads(assets.read_bytes(ref, expected_sha256=row["sha256"]))
    except (OSError, ValueError, GxError):
        return None
    if not isinstance(doc, dict):
        return None
    if doc.get("schema") not in enzyme_claims.REVIEW_SCHEMAS[row["kind"]]:
        return None
    doc = upcasters.unsplit_stage_cohorts(doc)
    if row["kind"] == enzyme_claims.EPISTASIS:
        if not row["job_id"]:
            # Imported historical reports have a document origin but no GX job/input bindings.
            return {**_summarize_epistasis_artifact(ref, row["sha256"], doc), "input_binding_status": "UNRECORDED"}
        return _epistasis_projection(ref, row["sha256"], doc, use, visible)
    rev = _summarize_review_artifact(ref, row["sha256"], doc)
    support = _claim_support(use, ref, ("model_ranking", "panel", "observations", "target_endpoint", "paired_count"), visible)
    rev["claim_support"] = support
    if support["panel"]["status"] != "ELIGIBLE":
        rev["n_variants"] = None
    if support["model_ranking"]["status"] != "ELIGIBLE":
        rev.update(n_concordant_favorable=None, concordant_favorable_ids=[], favorable_vs_observed=[],
                   exploratory_analyses=[])
    if support["observations"]["status"] != "ELIGIBLE":
        rev.update(n_observed_variants=None, per_endpoint_paired={}, endpoint_cohorts=[], condition_populations=[], evidence_summary=[], favorable_vs_observed=[])
        if "unmatched_cohorts" in rev:
            rev["unmatched_cohorts"] = []
    if support["target_endpoint"]["status"] != "ELIGIBLE":
        rev.update(target_endpoint_status="UNASSESSED", target_endpoint_reason_code=support["target_endpoint"]["reason_code"],
                   target_observed_zero_ids=[], prospective_holdout_evaluation=None)
        if "unmatched_cohorts" in rev:
            rev["unmatched_cohorts"] = []
    if support["paired_count"]["status"] != "ELIGIBLE":
        rev["n_target_observed_variants"] = None
        rev.pop("target_counts", None)
    rev["model_sources"] = []
    try:
        receipt = manifest.read_manifest(conn, row["job_id"], missing_ok=True) if row["job_id"] else None
    except (GxError, OSError, ValueError):
        return rev
    pins = (receipt or {}).get("admission", {}).get("inputs", ())
    overlaps = rev.get("training_overlap_by_method") or {}
    context_pin = next((p for p in pins if p["role"] == "review_context"), None)
    context_doc = {}
    context = None if context_pin else {}
    if overlaps and context_pin and (visible is None or context_pin["artifact_ref"] in visible):
        try:
            context_doc = json.loads(assets.read_bytes(context_pin["artifact_ref"], expected_sha256=context_pin["sha256"]))
            context = context_doc.get("training_overlap_evidence", {}) if isinstance(context_doc, dict) else None
        except (GxError, OSError, ValueError):
            context = None
    if overlaps and pins:
        rev["training_overlap_by_method"] = {
            method: {"status": "UNASSESSED", "reason_code": "DEPENDENCY_PIN_UNPROVEN"} for method in overlaps}
    for item in pins:
        if item["role"] not in enzyme_claims.MODEL_INPUT_ROLES:
            continue
        model_ref = item["artifact_ref"]
        if visible is not None and model_ref not in visible:
            continue
        try:
            report = json.loads(assets.read_bytes(model_ref, expected_sha256=item["sha256"]))
        except (GxError, OSError, ValueError):
            continue
        if not isinstance(report, dict) or report.get("schema") != "gx.glycosidase_activity_scores/1":
            continue
        method = report.get("method")
        actual = report.get("conditioned_on")
        if not isinstance(actual, list) or rev["conditioned_on_by_method"].get(method) != actual:
            continue
        if method in overlaps and isinstance(context, dict):
            name = enzyme_claims.overlap_claim(item["role"], from_context=enzyme_claims.overlap_from_context(
                rev["schema"], overlaps[method], context.get(method)))
            support.update(_claim_support(use, ref, (name,), visible))
            rev["training_overlap_by_method"][method] = (overlaps[method] if support[name]["status"] == "ELIGIBLE"
                else {"status": "UNASSESSED", "reason_code": support[name]["reason_code"]})
        rev["model_sources"].append({"method":method, "artifact_ref":model_ref, "sha256":item["sha256"],
                                     "source_kind":"model_prediction", "used_conditions":{key:report.get(key) for key in actual},
                                     "source_status":use.source(model_ref).status})
    holdout = rev.get("prospective_holdout_evaluation")
    if isinstance(holdout, dict) and holdout.get("applicable"):
        overlap_audits = rev.get("training_overlap_by_method") or {}
        unassessed_methods = {
            method: audit.get("reason_code") or "UNASSESSED"
            for method, audit in overlap_audits.items()
            if isinstance(audit, dict) and audit.get("status") == "UNASSESSED"
        }
        if support["observations"]["status"] != "ELIGIBLE":
            rev["prospective_holdout_evaluation"] = {
                **holdout,
                "status": "UNASSESSED",
                "reason_code": support["observations"]["reason_code"],
                "n_verifiable_holdout_variants": None,
                "verifiable_holdout_ids": [],
                "excluded_reasons": {},
            }
        elif unassessed_methods and holdout.get("n_paired_denominator"):
            # Re-evaluate just the overlap term for the signed worker's paired
            # variants. Independent exclusion receipts still resolve their own rows.
            exclusions = dict(holdout.get("excluded_reasons") or {})
            verified = set(holdout.get("verifiable_holdout_ids") or ())
            records = ((context_doc or {}).get("prospective_holdout") or {}).get("variant_evidence", {})
            confirmed = any(a.get("status") == "confirmed_overlap" for a in overlap_audits.values())
            unknown = set()
            for variant in sorted(set(exclusions) | verified):
                evidence = records.get(variant) or {}
                if (confirmed or evidence.get("model_overlap_cleared") or evidence.get("training_overlap_detected")
                        or (variant in exclusions and exclusions[variant] != "training_overlap_not_cleared")):
                    continue
                unknown.add(variant)
                verified.discard(variant)
                exclusions.pop(variant, None)
            if unknown:
                priority = {"SOURCE_RETRACTED": 0, "DEPENDENCY_PIN_UNPROVEN": 1}
                reason = min(unassessed_methods.values(), key=lambda r: (priority.get(r, 2), r))
                rev["prospective_holdout_evaluation"] = {
                    **holdout, "status": "UNASSESSED", "reason_code": reason,
                    "n_verifiable_holdout_variants": None, "verifiable_holdout_ids": sorted(verified),
                    "unassessed_ids": sorted(unknown), "excluded_reasons": exclusions,
                    "affected_methods": sorted(unassessed_methods),
                }
    return rev


def endpoint_brief(conn, run_id, through_event, visible_refs, *, after_event=0):
    """Only recipient-visible, settled reviews can report a change or a measured gap."""
    from .v62_sources import EvidenceQuery
    from .v621_policy import pinned
    use = EvidenceQuery(conn, run_id, through_event, pinned(conn, run_id), "LEAD")
    assets = ArtifactService(conn)
    cards = []
    for row in _review_rows(conn, run_id, through_event, visible_refs):
        rev = _review_projection(conn, assets, row, use, visible=visible_refs)
        if rev is None or "claim_support" not in rev:
            continue
        keys = ("artifact_ref", "sha256", "conditions", "n_variants", "target_endpoint_status",
                "target_endpoint_reason_code", "n_target_observed_variants", "claim_support")
        if row["kind"] == enzyme_claims.EPISTASIS:
            keys += ("capability_version", "n_observed_variants", "n_epistasis_quads", "quads", "evidence_summary")
        else:
            keys += ("method_version", "conditioned_on_by_method", "model_sources", "target_endpoint",
                     "source_type_distinction", "training_overlap_by_method", "prospective_holdout_evaluation")
        cards.append({key: rev[key] for key in keys})
        card = cards[-1]
        if "target_counts" in rev:
            card["target_counts"] = rev["target_counts"]
        changed = max([row["first_event"], *(p.get("changed_seq", 0) for claim in rev["claim_support"].values()
                                             for p in claim["inputs"])])
        card.update(settlement_cursor=row["first_event"], evidence_cursor=through_event,
                    changed_since_previous=changed > after_event)
        if card["target_endpoint_status"] == "UNASSESSED":
            card["available_action"] = "Compare paired parent and variant observations at the requested stage and conditions."
    return cards


def build_projection(
    conn,
    run_id: str,
    *,
    through_event: int,
    evidence_query=None,
    draft_reason: str = "",
    draft_rationale: str = "",
    zh: bool = True,
) -> dict[str, Any] | None:
    """Build deterministic, read-only enzyme formal facts strictly at event_id <= through_event.

    Returns None for all non-enzyme runs (zero overhead, zero keyword scanning).
    """
    assets = ArtifactService(conn)

    # 1. Declared glycosidase_activity_review / enzyme_epistasis_review job outputs settled at event_id <= through_event
    review_rows = _review_rows(conn, run_id, through_event)
    if evidence_query is None:
        from .v62_sources import EvidenceQuery
        from .v621_policy import pinned

        evidence_query = EvidenceQuery(conn, run_id, through_event, pinned(conn, run_id), "LEAD")

    reviews: list[dict[str, Any]] = []
    epistasis_reviews: list[dict[str, Any]] = []
    for row in review_rows:
        projected = _review_projection(conn, assets, row, evidence_query)
        if projected is not None:
            destination = reviews if row["kind"] == enzyme_claims.ACTIVITY else epistasis_reviews
            destination.append(projected)

    # 2. Anchored enzyme literature extractions/reviews recorded at event_id <= through_event
    from .v62_sources import claim_ground
    from ..errors import VersionImmutable
    ev_rows = conn.execute("""SELECT subject_id FROM events WHERE run_id=? AND event_id<=?
        AND kind IN ('v62.source.extracted','v62.source.reviewed') ORDER BY event_id""", (run_id, through_event))

    attributions = []
    delivered_reviews = {}
    review_history = []
    active_extractions = set()
    for (ref,) in ev_rows:
        try:
            doc = claim_ground(conn, run_id, ref, "run", through_event, allow_retracted=True)
        except VersionImmutable:
            continue
        if not doc or doc["anchor_status"] != "VERBATIM":
            continue
        attr_cls = _extract_attribution_class(doc)
        if not attr_cls:
            continue
        # One judgment of the paper serves the attribution and the review history.
        paper = evidence_query.assess(doc["source_ref"], "ENDORSE_QUALITATIVE")
        if doc["review_ref"]:
            # Delivery remains true after a review is withdrawn. Its verdict contributes
            # to the current finding only while both the extraction and review are active.
            delivered_reviews.setdefault(doc["evidence_ref"], []).append(ref)
            outcomes = {"source_ref": paper, **{key: evidence_query.source(doc[key]) for key in ("evidence_ref", "review_ref")}}
            statuses = {key: {"ref": doc[key], "status": outcome.status, "reason_code": outcome.reason_code}
                        for key, outcome in outcomes.items()}
            review_history.append({**statuses, "verdict": doc["verdict"]})
            if doc["evidence_ref"] not in active_extractions:
                continue
        if paper.status != "ELIGIBLE" or evidence_query.source(ref).status != "ELIGIBLE":
            continue
        if not doc["review_ref"]:
            active_extractions.add(ref)
        attributions.append({
            "evidence_ref": ref,
            "evidence_sha256": doc["sha256"],
            "source_ref": doc.get("source_ref"),
            "source_sha256": doc.get("source_sha256"),
            "segment_id": doc.get("segment_id"),
            "locator": doc.get("locator") or doc.get("label"),
            "attribution_class": attr_cls,
            "extraction_ref": doc["evidence_ref"],
            "direction": doc.get("direction"), "status": doc.get("status"), "verdict": doc.get("verdict"),
            "review_note": doc.get("note"), "quote": doc.get("quote"),
            "source_coverage": doc.get("source_coverage") or doc.get("text_coverage"),
            "supports_single_enzyme_kinetics": False,
            "claim": doc.get("claim"),
            "limitations": doc.get("limitations"),
        })

    disputed = {item["extraction_ref"] for item in attributions if item["status"] == "DISPUTED"}
    supported = {item["extraction_ref"] for item in attributions if item["verdict"] == "SUPPORTED"}
    for item in attributions:
        extraction = item["extraction_ref"]
        item["disputed"] = extraction in disputed
        item["supports_attribution"] = (item["direction"] == "supports" and not item["disputed"]
                                       and (extraction not in delivered_reviews or extraction in supported))
        if extraction in delivered_reviews and extraction not in disputed | supported:
            item["review_support"] = "UNASSESSED"
        item["supports_single_enzyme_kinetics"] = (
            item["supports_attribution"] and item["attribution_class"] in SINGLE_ENZYME_ATTRIBUTION_CLASSES)

    if not reviews and not epistasis_reviews and not attributions and not delivered_reviews:
        return None


    summary_parts: list[str] = []
    for rev in reviews:
        nv, nf, no, nt = (_display_count(rev[k]) for k in (
            "n_variants", "n_concordant_favorable", "n_observed_variants", "n_target_observed_variants"))
        tst = rev["target_endpoint_status"]
        trs = rev["target_endpoint_reason_code"]
        if zh:
            line = (
                f"亲本 {rev['parent_id']}（底物 {rev['substrate_id']}）："
                f"正式模型联合门槛通过 {nf}/{nv}；原终点实测 {no}/{nv}；"
                f"目标终点配对实测 {nt}/{nv}（{tst} / {trs}）{_target_scope(rev)}。"
            )
            if rev["exploratory_analyses"]:
                exp_bits = [
                    f"{e.get('label') or e.get('analysis_id')} {e.get('n_matching')}/{e.get('n_variants')}（仅探索性分析，非正式门槛）"
                    for e in rev["exploratory_analyses"]
                ]
                line += " 探索性敏感度分析：" + "；".join(exp_bits) + "。"
            if rev["favorable_vs_observed"]:
                rev_bits = [
                    f"{item['id']}（模型方向一致有利，但实测逆转：{', '.join(item['reversed_by_observed_endpoints'])}）"
                    for item in rev["favorable_vs_observed"]
                    if item.get("reversed_by_observed_endpoints")
                ]
                if rev_bits:
                    line += " 反向实测提示：" + "；".join(rev_bits) + "。"
        else:
            line = (
                f"Parent {rev['parent_id']} ({rev['substrate_id']}): "
                f"formal joint model gate {nf}/{nv}; original-endpoint observations {no}/{nv}; "
                f"target-endpoint paired observations {nt}/{nv} ({tst} / {trs}){_target_scope(rev)}."
            )
            if rev["exploratory_analyses"]:
                exp_bits = [
                    f"{e.get('label') or e.get('analysis_id')} {e.get('n_matching')}/{e.get('n_variants')} (exploratory only, not formal gate)"
                    for e in rev["exploratory_analyses"]
                ]
                line += " Exploratory sensitivity: " + "; ".join(exp_bits) + "."
        if counts := rev.get("target_counts"):
            line += (f" 目标端点有绝对实测的变体 {counts['absolute']} 个，WT 配对 {counts['paired']} 个，"
                     f"可计算 log₂ 效应 {counts['log2_effect']} 个。" if zh else
                     f" Target variants with absolute observations: {counts['absolute']}, "
                     f"WT pairs: {counts['paired']}, calculable log2 effects: {counts['log2_effect']}.")
        summary_parts.append(line)

    if attributions:
        multi_cnt = len({a["extraction_ref"] for a in attributions
                         if a["attribution_class"] == "multi_enzyme_system_yield" and a["supports_attribution"]})
        single_cnt = len({a["extraction_ref"] for a in attributions if a["supports_single_enzyme_kinetics"]})
        if zh:
            summary_parts.append(
                f"可追溯酶学文献归因：多酶体系产率（multi_enzyme_system_yield）{multi_cnt} 条（不可归为孤立单酶实测）；"
                f"单酶催化归因（single_enzyme_initial_rate_kinetics 等）{single_cnt} 条。"
            )
        else:
            summary_parts.append(
                f"Traceable enzyme literature attributions: {multi_cnt} multi_enzyme_system_yield (not isolated single-enzyme measurement); "
                f"{single_cnt} single-enzyme attribution(s)."
            )

    if epistasis_reviews:
        for erev in epistasis_reviews:
            cond_parts = [f"{k}={v}" for k, v in (erev.get("conditions") or {}).items()]
            cond_str = ", ".join(cond_parts)
            ver = erev.get("capability_version") or "enzyme-epistasis-review@1"
            legacy_note_zh = "（历史 @1 汇总缺失逐条单位，实验派生结论未经单位复核。）" if erev.get("has_unverified_legacy_units") else ""
            legacy_note_en = " (Legacy @1 summary lacks per-record unit verification; experimental derived conclusion is unverified for units.)" if erev.get("has_unverified_legacy_units") else ""
            variants = _display_count(erev["n_variants"])
            quads = _display_count(erev["n_epistasis_quads"])
            obs = _display_count(erev["n_observed_variants"])
            target_obs = _display_count(erev["n_target_observed_variants"])
            status = erev["target_endpoint_status"]
            if erev["n_target_observed_variants"] is None:
                status += f" / {erev['target_endpoint_reason_code']}"
            target_zh = f"目标阶段实测 {target_obs}/{variants}（{status}）。"
            target_en = f"target-stage paired {target_obs}/{variants} ({status}). "
            if counts := erev.get("target_counts"):
                target_zh = (f"目标阶段实测 {counts['absolute']} 个变体，可与 WT 配对 {counts['paired']} 个，"
                             f"可算 log2 效应 {counts['log2_effect']} 个，完整实验四元组 {counts['complete_quads']} 组（{status}）。")
                target_en = (f"target-stage measured variants {counts['absolute']}, WT-paired {counts['paired']}, "
                             f"with log2 effects {counts['log2_effect']}, complete experimental quads {counts['complete_quads']} ({status}). ")
            if zh:
                summary_parts.append(
                    f"亲本 {erev['parent_id']}（{ver}，{cond_str}）：{quads} 组 {{WT, A, B, AB}} 上位性四元组；"
                    f"原终点实测 {obs}/{variants}；"
                    f"{target_zh}"
                    f"模型预测值与实验测定值按来源类型严格分列。{legacy_note_zh}"
                )
            else:
                summary_parts.append(
                    f"Parent {erev['parent_id']} ({ver}, {cond_str}): {quads} {{WT, A, B, AB}} epistasis quad(s); "
                    f"observed {obs}/{variants}; "
                    f"{target_en}"
                    f"Model predictions and experimental measurements are strictly separated by source_type.{legacy_note_en}"
                )

    for review in [*reviews, *epistasis_reviews]:
        for row in review.get("evidence_summary") or ():
            if row.get("n_received", 0) > 1:
                summary_parts.append(_statistic_text(row, zh) + f" [{review['artifact_ref']}]")
                break

    body = {
        "schema": "gx.enzyme_formal_summary/1",
        "run_id": run_id,
        "through_event": through_event,
        "reviews": reviews,
        **({"epistasis_reviews": epistasis_reviews} if epistasis_reviews else {}),
        "literature_attributions": attributions,
        **({"delivered_literature_reviews": delivered_reviews, "literature_review_history": review_history} if delivered_reviews else {}),
        "overclaim_detected": False,
        "overclaim_findings": [],
        "grounded_summary": " ".join(summary_parts),
    }
    return {**body, "digest": ids.sha256_of_obj(body)}


def render_markdown(summary: Mapping[str, Any], *, zh: bool = True) -> str:
    """Render deterministic Markdown section for enzyme formal facts, denominators, and attributions."""
    lines = [
        "## 酶学正式事实与分母" if zh else "## Formal Enzyme Facts & Denominators",
        "",
    ]
    reviews = list(summary.get("reviews") or ())
    for review in [*reviews, *(summary.get("epistasis_reviews") or ())]:
        if review.get("evidence_summary"):
            lines.extend(["### 实测读数与原始行" if zh else "### Measurement values and original rows", ""])
            for row in review["evidence_summary"]:
                sources = ", ".join(
                    "#".join(str(loc[k]) for k in ("source_ref", "row_id", "measurement_id") if loc.get(k) is not None)
                    for loc in row.get("source_rows", ()) if isinstance(loc, dict))
                lines.append(f"- {_statistic_text(row, zh)} · {sources or 'unknown'} · {review['artifact_ref']}")
            lines.append("")
    if reviews:
        if zh:
            lines.extend([
                "| 亲本 | 变体总数 | 正式模型有利 | 原终点实测 | 目标终点配对实测 | 目标阶段状态 | 来源产物 |",
                "|---|---:|---:|---:|---:|---|---|",
            ])
        else:
            lines.extend([
                "| Parent | Variants | Formal Favorable | Original Observed | Target Paired | Target Stage Status | Artifact |",
                "|---|---:|---:|---:|---:|---|---|",
            ])
        for r in reviews:
            nv, nf, no, nt = (_display_count(r[k]) for k in (
                "n_variants", "n_concordant_favorable", "n_observed_variants", "n_target_observed_variants"))
            lines.append(
                f"| {r['parent_id']} | {nv} | {nf}/{nv} | "
                f"{no}/{nv} | {nt}/{nv} | "
                f"{r['target_endpoint_status']} ({r['target_endpoint_reason_code']}){_target_scope(r)} | {r['artifact_ref']} |"
            )
        lines.append("")
        for r in reviews:
            for claim, finding in r.get("claim_support", {}).items():
                refs = ", ".join(f"{p['role']}={p['artifact_ref']}" for p in finding["inputs"])
                scope = _target_scope(r).strip() if claim == "target_endpoint" else ""
                lines.append(f"- {r['parent_id']} · {claim} · {scope} · {finding['status']} "
                             f"({finding['reason_code']}) · {refs}")
            for source in r.get("model_sources", ()):
                condition_text = ", ".join(f"{key}={value}" for key, value in source["used_conditions"].items())
                field = "已入模条件" if zh else "Model inputs"
                empty = "无测定条件入模" if zh else "no assay conditions used"
                lines.append(f"- {source['method']} · {field}: {condition_text or empty} · "
                             f"{source['source_status']} · {source['artifact_ref']} · SHA-256 {source['sha256']}")
            for pop in r.get("condition_populations", ()):
                counts = pop["counts"]
                display = " / ".join(_display_count(counts[k]) for k in ("absolute", "paired", "log2_effect"))
                lines.append(f"- {pop['endpoint']} · {pop.get('measurement_stage', '')} "
                             f"{json.dumps(pop.get('conditions', {}), sort_keys=True, ensure_ascii=False)} "
                             f"· absolute / WT-paired / finite log₂: {display}")
            for endpoint, paired in r["per_endpoint_paired"].items():
                if paired is None:
                    groups = [str(g["counts"]["paired"]) for g in r.get("endpoint_cohorts", ()) if g["endpoint"] == endpoint]
                    lines.append(f"- {endpoint} · paired by cohort: {', '.join(groups)} · unique total: UNKNOWN")
            for mismatch in r.get("unmatched_cohorts", ()):
                lines.append(f"- {mismatch['endpoint']} · {' / '.join(mismatch.get('differences', []))} · {r['artifact_ref']}")
            if r.get("schema") == "gx.glycosidase_activity_review/3":
                for method, audit in (r.get("training_overlap_by_method") or {}).items():
                    sources = ", ".join(audit.get("evidence_sources") or ()) or "unknown"
                    note = audit.get("reason_code") or audit.get("recorded_note") or "—"
                    lines.append(f"- {method} · training overlap {audit['status']} · {note} · {sources}")
                phe = r.get("prospective_holdout_evaluation")
                if isinstance(phe, dict) and phe.get("applicable"):
                    vh = _display_count(phe.get("n_verifiable_holdout_variants"))
                    den = _display_count(phe.get("n_paired_denominator"))
                    phe_reason = phe.get("reason_code") or "—"
                    lines.append(f"- prospective_holdout_evaluation · {phe.get('status')} ({phe_reason}) · {vh}/{den}")
            for exp in r.get("exploratory_analyses") or ():
                heading = "### 探索性敏感度分析（非正式门槛）" if zh else "### Exploratory Sensitivity Analysis (Non-Formal)"
                lines.extend([
                    heading,
                    "",
                    f"- {exp.get('label') or exp.get('analysis_id')}: **{exp.get('n_matching')}/{exp.get('n_variants')}** "
                    f"({', '.join(exp.get('matching_ids') or ()) or 'none'}) · formal_gate=False · calibrated={exp.get('calibrated')}",
                    "",
                ])

    epistasis_reviews = list(summary.get("epistasis_reviews") or ())
    if epistasis_reviews:
        lines.extend([
            "### 上位性四元组（模型预测 vs 实验测定分列）" if zh else "### Epistasis Quads (Model Prediction vs Experimental Measurement)",
            "",
            "| 四元组对象 | 来源类型 | 方法 / 指标 | ε | 尺度 | 条件 | 操作数 (WT/A/B/AB) | 来源产物 |"
            if zh else "| Quad Objects | Source Type | Method / Metric | ε | Scale | Conditions | Operands (WT/A/B/AB) | Artifact |",
            "|---|---|---|---|---|---|---|---|",
        ])
        for erev in epistasis_reviews:
            cond_txt = ", ".join(f"{k}={v}" for k, v in (erev.get("conditions") or {}).items()) or "—"
            art = erev["artifact_ref"]
            ver = erev.get("capability_version") or "enzyme-epistasis-review@1"
            art_disp = f"`{art}` (`{ver}`)"
            for q in erev.get("quads") or ():
                obj_txt = "/".join(str(o) for o in (q.get("objects") or ()))
                if q.get("min_pair_distance_angstrom") is not None or q.get("panel_reason_code"):
                    distance = (f"{q['min_pair_distance_angstrom']} Å" if q.get("min_pair_distance_angstrom") is not None
                                else f"UNASSESSED ({q['panel_reason_code']})")
                    lines.append(f"| {obj_txt} | panel | min_pair_distance_angstrom | {distance} | — | — | — | {art_disp} |")
                for mp in q.get("model_predictions") or ():
                    ops = mp.get("operands") or {}
                    op_txt = "/".join(f"{k}={ops[k]}" for k in ("wt", "a", "b", "ab") if k in ops) or "—"
                    actual = mp.get("conditioned_on", "unknown")
                    used = (", ".join(actual) or "none") if isinstance(actual, list) else "unknown"
                    lines.append(
                        f"| {obj_txt} | {'模型预测' if zh else 'Model prediction'} | "
                        f"{mp.get('method')} · {mp.get('metric')} | {mp.get('epsilon')} | "
                        f"{mp.get('scale') or '—'} | conditioned_on={used} | {op_txt} | {art_disp} |"
                    )
                for missing in q.get("withheld_model_predictions", ()):
                    claim = erev["claim_support"][missing["output_claim"]]
                    refs = ", ".join(p["artifact_ref"] for p in claim["inputs"])
                    lines.append(f"| {obj_txt} | {missing['method']} | {missing['metric']}: UNASSESSED "
                                 f"({missing['reason_code']}) | — | — | {cond_txt} | — | {art_disp} {refs} |")
                ranking = q.get("summary") or {}
                if ranking.get("model_ranking_status"):
                    votes = ranking.get("activity_kcat_beats_best_single_votes")
                    label = "活性模型合计" if zh else "Activity model aggregate"
                    value = votes if votes is not None else f"UNASSESSED ({ranking['model_ranking_reason_code']})"
                    lines.append(f"| {obj_txt} | {label} | {value} | — | — | {cond_txt} | — | {art_disp} |")
                observations = erev.get("claim_support", {}).get("observations", {})
                if observations and observations["status"] != "ELIGIBLE":
                    inputs = ", ".join(f"{p['role']}={p['artifact_ref']}" for p in observations["inputs"])
                    label = "实验测定" if zh else "Experimental measurement"
                    lines.append(f"| {obj_txt} | {label} | UNASSESSED ({observations['reason_code']}) | "
                                 f"— | — | {cond_txt} | — | {art_disp} {inputs} |")
                for em in q.get("experimental_measurements") or ():
                    ops = em.get("operands") or {}
                    op_txt = "/".join(f"{k}={ops[k]}" for k in ("wt", "a", "b", "ab") if k in ops) or "—"
                    ec = ", ".join(p for p in (f"stage={em.get('stage')}" if em.get("stage") else "", f"cond={em.get('condition_key')}" if em.get("condition_key") else "", cond_txt) if p and p != "—") or "—"
                    for operand, records in (em.get("observations_by_variant") or {}).items():
                        for observation in records:
                            source = observation.get("source_ref") or "unknown"
                            op_txt += f"; {operand}={observation.get('value')} {observation.get('unit') or ''} [{source}]"
                    scale_disp = em.get("scale") or "—"
                    if em.get("unit_verified") is False:
                        scale_disp += " [未经单位复核]" if zh else " [units unverified]"
                    lines.append(
                        f"| {obj_txt} | {'实验测定' if zh else 'Experimental measurement'} | "
                        f"{em.get('metric')} | {em.get('epsilon')} | "
                        f"{scale_disp} | {ec} | {op_txt} | {art_disp} |"
                    )
        lines.append("")

    if summary.get("delivered_literature_reviews"):
        lines.extend(["### 已交付的文献复核" if zh else "### Delivered literature reviews", ""])
        if "literature_review_history" not in summary:
            for ref, reviews in summary["delivered_literature_reviews"].items():
                lines.append(f"- `{ref}` → " + ", ".join(f"`{review}`" for review in reviews))
        for event in summary.get("literature_review_history", ()):
            entries = [f"`{item['ref']}` {item['status']} ({item['reason_code']})"
                       for item in (event["source_ref"], event["evidence_ref"], event["review_ref"])]
            lines.append("- " + " → ".join(entries) + f" · {event['verdict']}")
        lines.append("")
    attributions = list(summary.get("literature_attributions") or ())
    if attributions:
        if zh:
            lines.extend([
                "### 酶学文献归因核查",
                "",
                "| 证据引用 | 来源定位 | 归因类别 | 支持单酶动力学 | 方向与复核 |",
                "|---|---|---|---|---|",
            ])
        else:
            lines.extend([
                "### Enzyme Literature Attribution",
                "",
                "| Evidence Ref | Locator | Attribution Class | Supports Single-Enzyme Kinetics | Direction and review |",
                "|---|---|---|---|---|",
            ])
        for a in attributions:
            lines.append(
                f"| {a['evidence_ref']} | {a.get('locator') or a.get('segment_id') or '—'} | "
                f"`{a['attribution_class']}` | {'Yes' if a['supports_single_enzyme_kinetics'] else 'No'} | {a.get('direction') or '—'} · {a.get('review_support') or a.get('verdict') or a.get('status') or '—'}{' · DISPUTED' if a.get('disputed') else ''} |"
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
