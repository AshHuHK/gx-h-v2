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
import re
from typing import Any, Mapping

from ..artifacts import ArtifactService
from ..domain import ids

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

_OVERCLAIM_FORMAL_PASS_RE = re.compile(
    r"(正式通过(?:了)?(?:联合)?(?:模型)?门槛|通过(?:了)?正式(?:联合)?门槛|formally\s+passed\b|passed\s+the\s+(?:formal\s+)?joint\s+model\s+gate)",
    re.I,
)
_OVERCLAIM_MEASURED_SINGLE_RE = re.compile(
    r"(单酶实测(?:中)?证实|经单酶实测证实|实测(?:中)?证实.{0,24}(?:活性|保留|催化)|experimentally\s+confirmed\s+(?:single[- ]enzyme|30[- ]?min|retention|catalytic)|confirmed\s+(?:60\s*°?C|30[- ]?min|single[- ]enzyme)\s+(?:experimental|catalytic))",
    re.I,
)
_OVERCLAIM_MULTI_AS_SINGLE_RE = re.compile(
    r"(两段文献均已单酶实测|体系产率.{0,16}单酶实测|cocktail.{0,24}confirmed\s+single[- ]enzyme|Passage\s+1\s+confirmed\s+single[- ]enzyme|均已单酶实测证实)",
    re.I,
)


def _extract_attribution_class(doc: Mapping[str, Any]) -> str | None:
    explicit = doc.get("attribution_class")
    if isinstance(explicit, str) and explicit in EXPLICIT_ATTRIBUTION_CLASSES:
        return explicit
    # Only inspect structured applicability & claim fields of anchored source extractions/reviews
    for field in ("applicability", "claim"):
        text = str(doc.get(field) or "")
        for cls in EXPLICIT_ATTRIBUTION_CLASSES:
            if cls in text:
                return cls
    return None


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

    cohorts_paired = {
        str(c["endpoint"]): int(c["n_paired"])
        for c in (doc.get("cohorts") or ())
        if isinstance(c, dict) and "endpoint" in c and "n_paired" in c
    }
    if doc.get("schema") == "gx.glycosidase_activity_review/3":
        paired = {}
        for c in doc.get("cohorts") or ():
            paired.setdefault(c["endpoint"], set()).update(c.get("observed_log2_ratio_to_wt") or {})
        cohorts_paired = {ep: len(subjects) for ep, subjects in paired.items()}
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
        "target_observed_zero_ids": target_zero_ids,
        "target_endpoint_status": target_status,
        "target_endpoint_reason_code": target_reason,
        "target_endpoint": target_ep,
        **({"unmatched_cohorts": list(target_eval.get("unmatched_cohorts") or ())}
           if target_eval and doc.get("schema") == "gx.glycosidase_activity_review/3" else {}),
        "per_endpoint_paired": cohorts_paired,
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
                unit_verified = bool(exp.get("unit_verified") is True)
                if not unit_verified:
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
                    **({"unit_audit_note": "unverified_units_legacy_v1"} if not unit_verified else {}),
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
        "parent_id": doc.get("parent_id"),
        "conditions": conditions,
        "n_variants": int(doc.get("n_variants", 0)),
        "n_epistasis_quads": int(doc.get("n_epistasis_quads", len(quads))),
        "n_observed_variants": int(doc.get("n_observed_variants", 0)),
        "n_target_observed_variants": int(doc.get("n_target_observed_variants", 0)),
        "target_endpoint_status": str(t_eval.get("status") or "UNASSESSED"),
        "target_endpoint_reason_code": str(t_eval.get("reason_code") or "time_stage_unverified"),
        "quads": quads,
    }


def _detect_enzyme_overclaims(
    draft_text: str,
    reviews: list[dict[str, Any]],
    attributions: list[dict[str, Any]],
) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    if not isinstance(draft_text, str) or not draft_text.strip():
        return findings

    if reviews:
        max_fav = max(r["n_concordant_favorable"] for r in reviews)
        max_target_obs = max(r["n_target_observed_variants"] for r in reviews)
        if max_fav == 0:
            m = _OVERCLAIM_FORMAL_PASS_RE.search(draft_text)
            if m:
                findings.append({
                    "code": "enzyme_formal_gate_overclaim",
                    "matched": m.group(0),
                    "contradicts": f"formal concordant_favorable={max_fav}/{reviews[0]['n_variants']}",
                })
        if max_target_obs == 0:
            m = _OVERCLAIM_MEASURED_SINGLE_RE.search(draft_text)
            if m:
                findings.append({
                    "code": "enzyme_unmeasured_target_overclaim",
                    "matched": m.group(0),
                    "contradicts": (
                        f"n_target_observed_variants={max_target_obs}/{reviews[0]['n_variants']} "
                        f"({reviews[0]['target_endpoint_status']}/{reviews[0]['target_endpoint_reason_code']})"
                    ),
                })

    if attributions:
        classes = {a["attribution_class"] for a in attributions}
        has_multi_only = "multi_enzyme_system_yield" in classes
        has_single = bool(classes & SINGLE_ENZYME_ATTRIBUTION_CLASSES)
        if has_multi_only:
            m = _OVERCLAIM_MULTI_AS_SINGLE_RE.search(draft_text)
            if m:
                findings.append({
                    "code": "multi_enzyme_attributed_as_single_enzyme",
                    "matched": m.group(0),
                    "contradicts": "multi_enzyme_system_yield cannot be claimed as isolated single-enzyme catalytic measurement",
                })
            elif not has_single:
                m2 = _OVERCLAIM_MEASURED_SINGLE_RE.search(draft_text)
                if m2:
                    findings.append({
                        "code": "multi_enzyme_attributed_as_single_enzyme",
                        "matched": m2.group(0),
                        "contradicts": "only multi_enzyme_system_yield evidence is present; single-enzyme attribution unsupported",
                    })
    return findings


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
             AND a.kind IN ('glycosidase_activity_review', 'enzyme_epistasis_review')
             AND (a.job_id IS NULL OR j.status = 'SUCCEEDED')
           GROUP BY a.artifact_ref, a.sha256, a.kind
           ORDER BY first_event ASC, a.artifact_ref ASC""",
        (run_id, through_event, visible, visible),
    ).fetchall()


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
    if doc.get("schema") in ("gx.enzyme_epistasis_review/1", "gx.enzyme_epistasis_review/2",
                             "gx.enzyme_epistasis_review/3", "gx.enzyme_epistasis_review/4"):
        return _summarize_epistasis_artifact(ref, row["sha256"], doc)
    if doc.get("schema") not in ("gx.glycosidase_activity_review/1", "gx.glycosidase_activity_review/2",
                                 "gx.glycosidase_activity_review/3"):
        return None
    rev = _summarize_review_artifact(ref, row["sha256"], doc)
    rev["model_sources"] = []
    try:
        receipt = manifest.read_manifest(conn, row["job_id"], missing_ok=True) if row["job_id"] else None
    except (GxError, OSError, ValueError):
        return rev
    for item in (receipt or {}).get("admission", {}).get("inputs", ()):
        if item["role"] not in ("activity_a", "activity_b", "temperature_model"):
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
        rev["model_sources"].append({"method":method, "artifact_ref":model_ref, "sha256":item["sha256"],
                                     "source_kind":"model_prediction", "used_conditions":{key:report.get(key) for key in actual},
                                     "source_status":use.source(model_ref).status})
    return rev


def endpoint_brief(conn, run_id, through_event, visible_refs, *, after_event=0):
    """Only recipient-visible, settled reviews can report a change or a measured gap."""
    from .v62_sources import EvidenceQuery
    from .v621_policy import pinned
    use = EvidenceQuery(conn, run_id, through_event, pinned(conn, run_id), "LEAD")
    assets = ArtifactService(conn)
    cards = []
    for row in _review_rows(conn, run_id, through_event, visible_refs):
        if row["kind"] != "glycosidase_activity_review":
            continue
        rev = _review_projection(conn, assets, row, use, visible=visible_refs)
        if rev is None:
            continue
        cards.append({key: rev[key] for key in ("artifact_ref", "sha256", "method_version", "conditions",
                          "n_variants", "conditioned_on_by_method", "model_sources", "target_endpoint_status", "target_endpoint_reason_code",
                          "n_target_observed_variants", "target_endpoint", "source_type_distinction")})
        card = cards[-1]
        card.update(settlement_cursor=row["first_event"], changed_since_previous=row["first_event"] > after_event)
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
            destination = reviews if row["kind"] == "glycosidase_activity_review" else epistasis_reviews
            destination.append(projected)

    # 2. Anchored enzyme literature extractions/reviews recorded at event_id <= through_event
    ev_rows = conn.execute(
        """SELECT a.artifact_ref, a.sha256, a.kind, MIN(e.event_id) AS first_event
           FROM events e
           JOIN artifacts a ON a.run_id = e.run_id AND a.artifact_ref = e.subject_id
           WHERE e.run_id = ?
             AND e.event_id <= ?
             AND e.kind IN ('v62.source.extracted', 'v62.source.reviewed')
             AND a.published = 1
             AND a.kind IN ('v62_source_extraction', 'v62_evidence_review')
           GROUP BY a.artifact_ref, a.sha256, a.kind
           ORDER BY first_event ASC, a.artifact_ref ASC""",
        (run_id, through_event),
    ).fetchall()

    attributions: list[dict[str, Any]] = []
    for row in ev_rows:
        try:
            doc = json.loads(assets.read_bytes(row["artifact_ref"], expected_sha256=row["sha256"]))
        except Exception:
            continue
        if not isinstance(doc, dict):
            continue
        if doc.get("anchor_status") not in (None, "VERBATIM") and doc.get("verdict") != "SUPPORTED":
            continue
        attr_cls = _extract_attribution_class(doc)
        if attr_cls is None or evidence_query.assess(doc.get("source_ref"), "ENDORSE_QUALITATIVE").status != "ELIGIBLE":
            continue
        attributions.append({
            "evidence_ref": row["artifact_ref"],
            "evidence_sha256": row["sha256"],
            "source_ref": doc.get("source_ref"),
            "source_sha256": doc.get("source_sha256"),
            "segment_id": doc.get("segment_id"),
            "locator": doc.get("locator") or doc.get("label"),
            "attribution_class": attr_cls,
            "supports_single_enzyme_kinetics": attr_cls in SINGLE_ENZYME_ATTRIBUTION_CLASSES,
            "claim": doc.get("claim"),
            "limitations": doc.get("limitations"),
        })

    if not reviews and not epistasis_reviews and not attributions:
        return None

    combined_draft = "\n".join(p for p in (draft_reason or "", draft_rationale or "") if p)
    overclaims = _detect_enzyme_overclaims(combined_draft, reviews, attributions)
    overclaim_detected = bool(overclaims)

    summary_parts: list[str] = []
    for rev in reviews:
        nv = rev["n_variants"]
        nf = rev["n_concordant_favorable"]
        no = rev["n_observed_variants"]
        nt = rev["n_target_observed_variants"]
        tst = rev["target_endpoint_status"]
        trs = rev["target_endpoint_reason_code"]
        if zh:
            line = (
                f"亲本 {rev['parent_id']}（底物 {rev['substrate_id']}）："
                f"正式模型联合门槛通过 {nf}/{nv}；原终点配对实测 {no}/{nv}；"
                f"目标终点配对实测 {nt}/{nv}（{tst} / {trs}）。"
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
                f"formal joint model gate {nf}/{nv}; original-endpoint paired observations {no}/{nv}; "
                f"target-endpoint paired observations {nt}/{nv} ({tst} / {trs})."
            )
            if rev["exploratory_analyses"]:
                exp_bits = [
                    f"{e.get('label') or e.get('analysis_id')} {e.get('n_matching')}/{e.get('n_variants')} (exploratory only, not formal gate)"
                    for e in rev["exploratory_analyses"]
                ]
                line += " Exploratory sensitivity: " + "; ".join(exp_bits) + "."
        summary_parts.append(line)

    if attributions:
        multi_cnt = sum(1 for a in attributions if a["attribution_class"] == "multi_enzyme_system_yield")
        single_cnt = sum(1 for a in attributions if a["supports_single_enzyme_kinetics"])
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
            if zh:
                summary_parts.append(
                    f"亲本 {erev['parent_id']}（{ver}，{cond_str}）：{erev['n_epistasis_quads']} 组 {{WT, A, B, AB}} 上位性四元组；"
                    f"原终点实测 {erev['n_observed_variants']}/{erev['n_variants']}；"
                    f"目标阶段实测 {erev['n_target_observed_variants']}/{erev['n_variants']}（{erev['target_endpoint_status']}）。"
                    f"模型预测值与实验测定值按来源类型严格分列。{legacy_note_zh}"
                )
            else:
                summary_parts.append(
                    f"Parent {erev['parent_id']} ({ver}, {cond_str}): {erev['n_epistasis_quads']} {{WT, A, B, AB}} epistasis quad(s); "
                    f"observed {erev['n_observed_variants']}/{erev['n_variants']}; "
                    f"target-stage paired {erev['n_target_observed_variants']}/{erev['n_variants']} ({erev['target_endpoint_status']}). "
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
        "overclaim_detected": overclaim_detected,
        "overclaim_findings": overclaims,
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
                "| 亲本 | 变体总数 | 正式模型有利 | 原终点配对实测 | 目标终点配对实测 | 目标阶段状态 | 来源产物 |",
                "|---|---:|---:|---:|---:|---|---|",
            ])
        else:
            lines.extend([
                "| Parent | Variants | Formal Favorable | Original Paired | Target Paired | Target Stage Status | Artifact |",
                "|---|---:|---:|---:|---:|---|---|",
            ])
        for r in reviews:
            nv = r["n_variants"]
            lines.append(
                f"| {r['parent_id']} | {nv} | {r['n_concordant_favorable']}/{nv} | "
                f"{r['n_observed_variants']}/{nv} | {r['n_target_observed_variants']}/{nv} | "
                f"{r['target_endpoint_status']} ({r['target_endpoint_reason_code']}) | {r['artifact_ref']} |"
            )
        lines.append("")
        for r in reviews:
            for source in r.get("model_sources", ()):
                condition_text = ", ".join(f"{key}={value}" for key, value in source["used_conditions"].items())
                field = "已入模条件" if zh else "Model inputs"
                empty = "无测定条件入模" if zh else "no assay conditions used"
                lines.append(f"- {source['method']} · {field}: {condition_text or empty} · "
                             f"{source['source_status']} · {source['artifact_ref']} · SHA-256 {source['sha256']}")
            for mismatch in r.get("unmatched_cohorts", ()):
                lines.append(f"- {mismatch['endpoint']} · {' / '.join(mismatch.get('differences', []))} · {r['artifact_ref']}")
            if r.get("schema") == "gx.glycosidase_activity_review/3":
                for method, audit in (r.get("training_overlap_by_method") or {}).items():
                    sources = ", ".join(audit.get("evidence_sources") or ()) or "unknown"
                    lines.append(f"- {method} · training overlap {audit['status']} · {audit.get('recorded_note') or '—'} · {sources}")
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

    attributions = list(summary.get("literature_attributions") or ())
    if attributions:
        if zh:
            lines.extend([
                "### 酶学文献归因核查",
                "",
                "| 证据引用 | 来源定位 | 归因类别 | 支持单酶动力学 |",
                "|---|---|---|---|",
            ])
        else:
            lines.extend([
                "### Enzyme Literature Attribution",
                "",
                "| Evidence Ref | Locator | Attribution Class | Supports Single-Enzyme Kinetics |",
                "|---|---|---|---|",
            ])
        for a in attributions:
            lines.append(
                f"| {a['evidence_ref']} | {a.get('locator') or a.get('segment_id') or '—'} | "
                f"`{a['attribution_class']}` | {'Yes' if a['supports_single_enzyme_kinetics'] else 'No'} |"
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
