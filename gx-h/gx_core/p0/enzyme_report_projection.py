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
    return {
        "artifact_ref": ref,
        "sha256": sha256,
        "schema": doc.get("schema"),
        "parent_id": doc.get("parent_id"),
        "substrate_id": doc.get("substrate_id"),
        "temperature_c": doc.get("temperature_c"),
        "ph": doc.get("ph"),
        "duration_minutes": doc.get("duration_minutes"),
        "n_variants": n_variants,
        "n_concordant_favorable": n_fav,
        "concordant_favorable_ids": fav_ids,
        "n_observed_variants": n_obs,
        "n_target_observed_variants": n_target_obs,
        "target_observed_zero_ids": target_zero_ids,
        "target_endpoint_status": target_status,
        "target_endpoint_reason_code": target_reason,
        "target_endpoint": target_ep,
        "per_endpoint_paired": cohorts_paired,
        "favorable_vs_observed": fvo,
        "prospective_holdout_evaluation": doc.get("prospective_holdout_evaluation"),
        "training_overlap_by_method": doc.get("training_overlap_by_method"),
        "exploratory_analyses": exploratory,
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


def build_projection(
    conn,
    run_id: str,
    *,
    through_event: int,
    draft_reason: str = "",
    draft_rationale: str = "",
    zh: bool = True,
) -> dict[str, Any] | None:
    """Build deterministic, read-only enzyme formal facts strictly at event_id <= through_event.

    Returns None for all non-enzyme runs (zero overhead, zero keyword scanning).
    """
    assets = ArtifactService(conn)

    # 1. Declared glycosidase_activity_review job outputs settled at event_id <= through_event
    review_rows = conn.execute(
        """SELECT DISTINCT a.artifact_ref, a.sha256, MIN(e.event_id) AS first_event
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
             AND a.published = 1
             AND a.kind = 'glycosidase_activity_review'
             AND (a.job_id IS NULL OR j.status = 'SUCCEEDED')
           GROUP BY a.artifact_ref, a.sha256
           ORDER BY first_event ASC, a.artifact_ref ASC""",
        (run_id, through_event),
    ).fetchall()

    reviews: list[dict[str, Any]] = []
    for row in review_rows:
        try:
            doc = json.loads(assets.read_bytes(row["artifact_ref"], expected_sha256=row["sha256"]))
        except Exception:
            continue
        if not isinstance(doc, dict) or doc.get("schema") not in (
            "gx.glycosidase_activity_review/1",
            "gx.glycosidase_activity_review/2",
        ):
            continue
        reviews.append(_summarize_review_artifact(row["artifact_ref"], row["sha256"], doc))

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
        if attr_cls is None:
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

    if not reviews and not attributions:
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

    body = {
        "schema": "gx.enzyme_formal_summary/1",
        "run_id": run_id,
        "through_event": through_event,
        "reviews": reviews,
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
            for exp in r.get("exploratory_analyses") or ():
                heading = "### 探索性敏感度分析（非正式门槛）" if zh else "### Exploratory Sensitivity Analysis (Non-Formal)"
                lines.extend([
                    heading,
                    "",
                    f"- {exp.get('label') or exp.get('analysis_id')}: **{exp.get('n_matching')}/{exp.get('n_variants')}** "
                    f"({', '.join(exp.get('matching_ids') or ()) or 'none'}) · formal_gate=False · calibrated={exp.get('calibrated')}",
                    "",
                ])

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
