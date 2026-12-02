"""Module 2: Same-source programmatic evidence table + zero-blocking async closeout audit.

Design invariants:
- Both `REPORT.md` (title, summary, core conclusion, evidence table) and `result.json` are
  generated from the EXACT SAME `gx.evidence_table/1` object (`evidence_table_digest`).
- Exact 4-state row accounting: `MET`, `UNMET` (preserving raw precision and reference pose),
  `UNASSESSED` (not run & no equivalent evidence), and `OBSERVED_NO_THRESHOLD` (value + source
  only; never fabricates `MET`).
- EC4 (`eval-macrocycle-interface-developability@1`) provides an independent interface-physics /
  developability dimension and NEVER overrides an `UNMET` cross-model pose RMSD failure.
- Async closeout audit listens ONLY to existing recommendation events (zero new Lead draft step),
  claims at most 1 per-run ticket in `p0_async_closeout_audits` (independent of fault_triage),
  makes 0 Verifier calls on pure template restatements, and ALWAYS closes with 0 ms wait and 0
  extra model calls when pending/timed-out/stale/second close.
- Disk artifact reads run strictly outside SQLite write transactions.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from typing import Any, Mapping

from .. import metrics
from ..artifacts import ArtifactService
from ..domain import clock, ids
from ..persistence import store
from . import upgrade_flags

EVIDENCE_TABLE_SCHEMA = "gx.evidence_table/1"
TELEMETRY_PURPOSE = "async_closeout_audit"

EVENT_AUDIT_QUEUED = "v63.closeout_audit.queued"
EVENT_AUDIT_COMPLETED = "v63.closeout_audit.completed"
EVENT_AUDIT_SKIPPED = "v63.closeout_audit.skipped"
EVENT_AUDIT_BYPASSED_ZERO_WAIT = "v63.closeout_audit.bypassed_zero_wait"

_OVERCLAIM_PATTERNS = (
    ("claimed_confirmed_high_affinity", re.compile(
        r"已证实高亲和力|证实了?高亲和力|验证了?高亲和力|高亲和力已证实|高亲和力已验证|"
        r"confirmed\s+high[\s-]affinity|proven\s+high[\s-]affinity|validated\s+high[\s-]affinity|"
        r"established\s+nanomolar\s+affinity", re.I
    )),
    ("claimed_full_validation_pass", re.compile(
        r"全面验证通过|全部标准均?已?通过|完全通过全部|跨模型验证全部通过|完全满足预设标准|"
        r"fully\s+verified|all\s+(?:frozen\s+)?criteria\s+met|passed\s+all\s+(?:validation\s+)?gates", re.I
    )),
    ("claimed_unconditional_promotion", re.compile(
        r"可直接进入临床|无条件推进|完全达标可晋级|unconditionally\s+promotable", re.I
    )),
)

_RECOMMENDATION_SIGNAL = re.compile(
    r"建议|推荐|值得推进|最值得|首选|优先推进|归因|因为|由于|因此推断|亲和力|SPR|实验验证|"
    r"recommend|promot|top\s+candidate|prioritize|attribut|affinity|suggest|exploratory",
    re.I,
)

_PRO_PRO_HEURISTIC = re.compile(r"pro[\s-]*pro|\bPP\b", re.I)
_RUNTIME_OR_SYNTHESIS_ASSERTION = re.compile(
    r"必定|必然|肯定无法合成|无法合成|耗时必然|will\s+certainly\s+fail\s+synthesis|guaranteed\s+runtime",
    re.I,
)


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS p0_async_closeout_audits (
            run_id TEXT PRIMARY KEY,
            audit_id TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL CHECK (
                status IN ('QUEUED', 'RUNNING', 'COMPLETED', 'TIMED_OUT', 'STALE', 'SKIPPED_TEMPLATE_ONLY')
            ),
            trigger_event_id INTEGER,
            trigger_kind TEXT NOT NULL,
            draft_version TEXT NOT NULL,
            evidence_table_digest TEXT NOT NULL,
            audit_module_id TEXT,
            seat_category TEXT NOT NULL DEFAULT 'evidence_audit',
            actionable_comment_json TEXT,
            model_calls INTEGER NOT NULL DEFAULT 0,
            close_calls INTEGER NOT NULL DEFAULT 0,
            telemetry_purpose TEXT NOT NULL DEFAULT 'async_closeout_audit',
            created_at TEXT NOT NULL,
            completed_at TEXT,
            updated_at TEXT NOT NULL
        )"""
    )


def _compare(value: float, operator: str, threshold: float) -> bool:
    op = str(operator or "").strip().lower()
    if op in ("<=", "le"):
        return value <= threshold
    if op in ("<", "lt"):
        return value < threshold
    if op in (">=", "ge"):
        return value >= threshold
    if op in (">", "gt"):
        return value > threshold
    if op in ("==", "=", "eq"):
        return math.isclose(value, threshold, rel_tol=0.0, abs_tol=1e-9)
    return False


def _load_published_json(conn: sqlite3.Connection, assets: ArtifactService, run_id: str, ref: str, sha: str | None = None) -> dict[str, Any] | None:
    if conn.in_transaction:
        raise RuntimeError("Read sealed artifacts for evidence_table outside the SQLite writer")
    try:
        raw = assets.read_bytes(ref, expected_sha256=sha)
        doc = json.loads(raw.decode("utf-8"))
        return doc if isinstance(doc, dict) else None
    except Exception:
        return None


def _extract_frozen_criteria(conn: sqlite3.Connection, assets: ArtifactService, run_id: str) -> dict[str, Any]:
    """Read frozen gx.evaluation_criteria/1|2 artifacts (outside write tx)."""
    out: dict[str, Any] = {
        "source_ref": None,
        "pose_rmsd_max_angstrom": None,
        "min_hotspot_contacts": None,
        "confidence_gates": [],
        "raw_dimensions": {},
    }
    rows = conn.execute(
        """SELECT artifact_ref, sha256 FROM artifacts
           WHERE run_id=? AND published=1 AND kind IN ('gx_evaluation_criteria', 'evaluation_criteria')
           ORDER BY rowid ASC""",
        (run_id,),
    ).fetchall()
    for ref, sha in rows:
        doc = _load_published_json(conn, assets, run_id, ref, sha)
        if not doc:
            continue
        out["source_ref"] = ref
        dims = doc.get("dimensions") if isinstance(doc.get("dimensions"), dict) else {}
        out["raw_dimensions"] = dims
        pose = dims.get("pose_preservation") or dims.get("pose") or {}
        if isinstance(pose, dict):
            for key in ("max_rmsd_angstrom", "max_ligand_rmsd_angstrom", "max_pose_rmsd_angstrom", "rmsd_max_angstrom"):
                if isinstance(pose.get(key), (int, float)):
                    out["pose_rmsd_max_angstrom"] = float(pose[key])
                    break
        site = dims.get("site_contact") or dims.get("site") or {}
        if isinstance(site, dict):
            for key in ("min_hotspot_contacts", "min_hotspots_hit", "min_contacts"):
                if isinstance(site.get(key), (int, float)):
                    out["min_hotspot_contacts"] = int(site[key])
                    break
        gates = doc.get("confidence_gates")
        if isinstance(gates, list):
            out["confidence_gates"] = gates
        break
    return out


def build_evidence_table(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    through_event: int | None = None,
    explicit_observations: list[dict[str, Any]] | None = None,
    frozen_criteria_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically build the canonical same-source evidence table outside SQLite write tx.

    Binds every candidate, source artifact, metric, reference pose, and frozen criterion into
    `MET` / `UNMET` / `UNASSESSED` / `OBSERVED_NO_THRESHOLD`.
    EC4 (`eval-macrocycle-interface-developability@1`) is tracked as an independent dimension and
    can NEVER override an `UNMET` cross-model pose RMSD failure.
    """
    if conn.in_transaction:
        raise RuntimeError("build_evidence_table must run outside the SQLite write transaction")
    del through_event  # sealed artifact queries already respect published artifacts
    assets = ArtifactService(conn)
    frozen = dict(_extract_frozen_criteria(conn, assets, run_id))
    if isinstance(frozen_criteria_override, Mapping):
        frozen.update(frozen_criteria_override)

    rows: list[dict[str, Any]] = []
    ec4_executed = False
    ec4_artifact_refs: list[str] = []
    wetlab_kd_executed = False
    candidate_ids: set[str] = set()
    pose_unmet_candidates: set[str] = set()
    pose_met_by_model: dict[str, set[str]] = {}
    pose_models_seen: dict[str, set[str]] = {}

    # 1. Inspect explicit observations (e.g. offline test / replay fixtures) OR sealed candidate cohorts in DB
    if explicit_observations is not None:
        obs_list = list(explicit_observations)
    else:
        obs_list = []
        art_rows = conn.execute(
            """SELECT a.artifact_ref, a.sha256, a.kind, j.capability_id, j.capability_version, j.job_id
               FROM artifacts a LEFT JOIN jobs j ON j.job_id=a.job_id
               WHERE a.run_id=? AND a.published=1
                 AND a.kind IN ('gx_candidate_cohort', 'candidate_cohort', 'json_report', 'ec4_developability_report')
               ORDER BY a.rowid ASC""",
            (run_id,),
        ).fetchall()
        for aref, sha, kind, cap_id, cap_ver, job_id in art_rows:
            cap = f"{cap_id}@{cap_ver}" if cap_id and cap_ver else (cap_id or kind)
            if cap_id == "eval-macrocycle-interface-developability":
                ec4_executed = True
                ec4_artifact_refs.append(aref)
            doc = _load_published_json(conn, assets, run_id, aref, sha)
            if not doc:
                continue
            if not isinstance(doc.get("candidates"), list):
                continue
            for cand in doc["candidates"]:
                if not isinstance(cand, dict):
                    continue
                seq = str(cand.get("sequence") or cand.get("candidate_id") or "").strip()
                if not seq:
                    continue
                chem = str(cand.get("chemistry") or "head_to_tail_amide")
                raw_m = cand.get("raw_measurements") if isinstance(cand.get("raw_measurements"), dict) else {}
                verdicts = cand.get("verdicts") if isinstance(cand.get("verdicts"), dict) else {}
                lineage = cand.get("evaluation_lineage") if isinstance(cand.get("evaluation_lineage"), dict) else {}
                ref_pose = (
                    lineage.get("reference_structure_sha256")
                    or lineage.get("parent_cohort_artifact_ref")
                    or (cand.get("pose_alignment") or {}).get("reference_ref")
                )
                pose_rmsd = raw_m.get("complex_binder_pose_rmsd_angstrom")
                if pose_rmsd is None:
                    for sc in cand.get("scores") or ():
                        if isinstance(sc, dict) and sc.get("metric") == "complex_binder_pose_rmsd_angstrom":
                            pose_rmsd = sc.get("value")
                            break
                if isinstance(pose_rmsd, (int, float)) and math.isfinite(float(pose_rmsd)):
                    obs_list.append({
                        "candidate": seq,
                        "chemistry": chem,
                        "dimension": "cross_model_pose_rmsd",
                        "capability": cap,
                        "metric_id": "complex_binder_pose_rmsd_angstrom",
                        "value": float(pose_rmsd),
                        "unit": "angstrom",
                        "operator": "<=",
                        "threshold": frozen.get("pose_rmsd_max_angstrom"),
                        "reference_pose_ref": ref_pose,
                        "source_artifact_ref": aref,
                        "reported_verdict": verdicts.get("overall_verdict"),
                    })
                # Record additional computed scores (without fabricating MET if threshold is absent)
                for sc in cand.get("scores") or ():
                    if not isinstance(sc, dict):
                        continue
                    mid = str(sc.get("metric") or "").strip()
                    val = sc.get("value")
                    if not mid or mid == "complex_binder_pose_rmsd_angstrom":
                        continue
                    if not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                        continue
                    dim = "interface_developability_ec4" if cap_id == "eval-macrocycle-interface-developability" else "auxiliary_score"
                    thr = None
                    op = None
                    if mid == "hotspot_contacts_count" and frozen.get("min_hotspot_contacts") is not None:
                        thr = float(frozen["min_hotspot_contacts"])
                        op = ">="
                    obs_list.append({
                        "candidate": seq,
                        "chemistry": chem,
                        "dimension": dim,
                        "capability": cap,
                        "metric_id": mid,
                        "value": float(val),
                        "unit": str(sc.get("unit") or "1"),
                        "operator": op,
                        "threshold": thr,
                        "reference_pose_ref": ref_pose,
                        "source_artifact_ref": aref,
                        "reported_verdict": verdicts.get("overall_verdict"),
                    })

    # Also check if any EC4 job succeeded in jobs table
    try:
        ec4_job = conn.execute(
            "SELECT job_id FROM jobs WHERE run_id=? AND capability_id='eval-macrocycle-interface-developability' "
            "AND status='SUCCEEDED' LIMIT 1",
            (run_id,),
        ).fetchone()
        if ec4_job:
            ec4_executed = True
    except sqlite3.Error:
        pass

    for obs in obs_list:
        cand = str(obs.get("candidate") or "").strip()
        if not cand:
            continue
        candidate_ids.add(cand)
        dim = str(obs.get("dimension") or "measurement")
        cap = str(obs.get("capability") or "")
        if dim == "interface_developability_ec4" or cap.startswith("eval-macrocycle-interface-developability"):
            ec4_executed = True
        if dim == "experimental_binding_kd" or obs.get("metric_id") in ("kd_nm", "kd_um", "experimental_kd"):
            wetlab_kd_executed = True
        val = obs.get("value")
        thr = obs.get("threshold")
        op = obs.get("operator")
        if val is None:
            status = "UNASSESSED"
            raw_display = "UNASSESSED"
        elif thr is not None and op:
            passed = _compare(float(val), str(op), float(thr))
            status = "MET" if passed else "UNMET"
            raw_display = f"{val:g} {obs.get('unit', '')}".strip()
        else:
            # Value computed but NO frozen pass cutoff declared -> NEVER fabricate MET!
            status = "OBSERVED_NO_THRESHOLD"
            raw_display = f"{val:g} {obs.get('unit', '')}".strip()

        row = {
            "candidate": cand,
            "chemistry": str(obs.get("chemistry") or "head_to_tail_amide"),
            "dimension": dim,
            "capability": cap,
            "metric_id": str(obs.get("metric_id") or ""),
            "value": val,
            "unit": str(obs.get("unit") or ""),
            "raw_display": obs.get("raw_display") or raw_display,
            "operator": op,
            "threshold": thr,
            "reference_pose_ref": obs.get("reference_pose_ref"),
            "source_artifact_ref": obs.get("source_artifact_ref"),
            "status": status,
        }
        rows.append(row)

        if dim == "cross_model_pose_rmsd":
            pose_models_seen.setdefault(cand, set()).add(cap or "unknown")
            if status == "UNMET":
                pose_unmet_candidates.add(cand)
            elif status == "MET":
                pose_met_by_model.setdefault(cand, set()).add(cap or "unknown")

    # Add explicit UNASSESSED rows for unexecuted required/independent dimensions
    unassessed_dimensions: list[str] = []
    if not ec4_executed:
        unassessed_dimensions.append("interface_developability_ec4")
        rows.append({
            "candidate": ",".join(sorted(candidate_ids)) if candidate_ids else "ALL",
            "chemistry": "macrocycle",
            "dimension": "interface_developability_ec4",
            "capability": "eval-macrocycle-interface-developability@1",
            "metric_id": "pyrosetta_cyclic_interface_and_spps_developability",
            "value": None,
            "unit": "",
            "raw_display": "UNASSESSED",
            "operator": None,
            "threshold": None,
            "reference_pose_ref": None,
            "source_artifact_ref": None,
            "status": "UNASSESSED",
            "note": "EC4 not executed and no equivalent cyclic-aware interface physics/SPPS evidence exists.",
        })
    if not wetlab_kd_executed:
        unassessed_dimensions.append("experimental_binding_kd")
        rows.append({
            "candidate": ",".join(sorted(candidate_ids)) if candidate_ids else "ALL",
            "chemistry": "macrocycle",
            "dimension": "experimental_binding_kd",
            "capability": "wet_lab_spr_or_itc",
            "metric_id": "experimental_kd",
            "value": None,
            "unit": "nM",
            "raw_display": "UNASSESSED",
            "operator": None,
            "threshold": None,
            "reference_pose_ref": None,
            "source_artifact_ref": None,
            "status": "UNASSESSED",
            "note": "No experimental binding KD measured in this run.",
        })

    # Candidate promotion strictly obeys frozen criteria; EC4 NEVER overrides an UNMET pose RMSD!
    promotable_candidates: list[str] = []
    divergent_candidates: list[str] = []
    ec4_override_blocked = 0
    for cand in sorted(candidate_ids):
        if cand in pose_unmet_candidates:
            # Check if EC4 passed for this candidate; explicitly confirm EC4 cannot flip UNMET -> promotable
            if any(
                r["candidate"] == cand and r["dimension"] == "interface_developability_ec4" and r["status"] == "MET"
                for r in rows
            ):
                ec4_override_blocked += 1
            if cand in pose_met_by_model:
                divergent_candidates.append(cand)
            continue
        models_met = pose_met_by_model.get(cand, set())
        models_all = pose_models_seen.get(cand, set())
        if models_met and models_met == models_all:
            # Verify no other frozen-criterion UNMET on this candidate
            other_unmet = any(r["candidate"] == cand and r["status"] == "UNMET" for r in rows)
            if not other_unmet:
                promotable_candidates.append(cand)

    unmet_rows = [r for r in rows if r["status"] == "UNMET"]
    unassessed_rows = [r for r in rows if r["status"] == "UNASSESSED"]
    no_thr_rows = [r for r in rows if r["status"] == "OBSERVED_NO_THRESHOLD"]

    if promotable_candidates and not unmet_rows and not unassessed_rows:
        overall_gate = "ALL_FROZEN_CRITERIA_MET"
    elif divergent_candidates:
        overall_gate = "DIVERGENT"
    elif unmet_rows or unassessed_rows:
        overall_gate = "UNMET_OR_UNASSESSED"
    else:
        overall_gate = "NEGATIVE_OR_INSUFFICIENT"

    canonical_body = {
        "schema": EVIDENCE_TABLE_SCHEMA,
        "run_id": run_id,
        "frozen_criteria": frozen,
        "rows": rows,
        "ec4_independence": {
            "executed": ec4_executed,
            "status": "ASSESSED" if ec4_executed else "UNASSESSED",
            "artifact_refs": ec4_artifact_refs,
            "cannot_override_pose_rmsd_failure": True,
            "override_attempts_blocked": ec4_override_blocked,
        },
        "summary_facts": {
            "total_candidates": len(candidate_ids),
            "promotable_candidates": promotable_candidates,
            "divergent_candidates": divergent_candidates,
            "unmet_checks_count": len(unmet_rows),
            "unassessed_checks_count": len(unassessed_rows),
            "unassessed_dimensions": unassessed_dimensions,
            "observed_no_threshold_count": len(no_thr_rows),
            "has_unmet": bool(unmet_rows),
            "has_unassessed": bool(unassessed_rows),
            "overall_gate_status": overall_gate,
        },
    }
    digest = ids.sha256_of_obj(canonical_body)
    return {**canonical_body, "evidence_table_digest": digest}


def detect_overclaims(text: str, evidence_table: Mapping[str, Any]) -> list[dict[str, str]]:
    """Detect prose contradicting the programmatic evidence table (UNMET / UNASSESSED / 0 promotable)."""
    facts = evidence_table.get("summary_facts") or {}
    has_unmet = bool(facts.get("has_unmet"))
    has_unassessed = bool(facts.get("has_unassessed"))
    promotable = list(facts.get("promotable_candidates") or ())
    unassessed_dims = set(facts.get("unassessed_dimensions") or ())

    findings: list[dict[str, str]] = []
    if not isinstance(text, str) or not text.strip():
        return findings
    for code, pat in _OVERCLAIM_PATTERNS:
        m = pat.search(text)
        if not m:
            continue
        if code == "claimed_confirmed_high_affinity" and "experimental_binding_kd" in unassessed_dims:
            findings.append({"code": code, "matched": m.group(0), "contradicts": "experimental_binding_kd=UNASSESSED"})
        elif code in ("claimed_full_validation_pass", "claimed_unconditional_promotion") and (
            has_unmet or has_unassessed or not promotable
        ):
            findings.append({
                "code": code,
                "matched": m.group(0),
                "contradicts": f"overall_gate_status={facts.get('overall_gate_status')}, unmet={facts.get('unmet_checks_count')}, unassessed={facts.get('unassessed_checks_count')}",
            })
    return findings


def enforce_evidence_grounded_presentation(
    *,
    draft_title: str | None,
    draft_summary: str,
    draft_rationale: str,
    evidence_table: Mapping[str, Any],
    zh: bool = True,
) -> dict[str, Any]:
    """Generate same-source title, summary, core conclusion, and separated hypothesis section.

    Guarantees zero contradiction between title/summary/core conclusion and `evidence_table`:
    if Lead's draft overclaims (e.g. claims confirmed high affinity or full validation pass while
    evidence table has UNMET/UNASSESSED), title, summary, and core conclusion are deterministically
    grounded from `evidence_table`, and Lead's exploratory narrative moves to the explicit
    `Hypotheses & Next-Step Recommendations` section.
    """
    facts = evidence_table.get("summary_facts") or {}
    rows = list(evidence_table.get("rows") or ())
    combined = "\n".join(p for p in (draft_title or "", draft_summary or "", draft_rationale or "") if p)
    overclaims = detect_overclaims(combined, evidence_table)
    overclaim_detected = bool(overclaims)

    unmet_rows = [r for r in rows if r.get("status") == "UNMET"]
    unassessed_rows = [r for r in rows if r.get("status") == "UNASSESSED"]
    no_thr_rows = [r for r in rows if r.get("status") == "OBSERVED_NO_THRESHOLD"]
    promotable = list(facts.get("promotable_candidates") or ())

    # Build deterministic factual snippets strictly from evidence_table
    unmet_bits = [
        f"{r['candidate']} ({r['capability'] or r['dimension']}: {r['metric_id']}={r['value']} {r['unit']} "
        f"vs {r['operator']} {r['threshold']} {r['unit']}, ref={r.get('reference_pose_ref') or 'N/A'} -> UNMET)"
        for r in unmet_rows[:4]
    ]
    unassessed_bits = [
        f"{r['dimension']} ({r['capability']} -> UNASSESSED)"
        for r in unassessed_rows[:4]
    ]
    no_thr_bits = [
        f"{r['candidate']} {r['metric_id']}={r['raw_display']} (source={r.get('source_artifact_ref') or 'N/A'}, OBSERVED_NO_THRESHOLD)"
        for r in no_thr_rows[:3]
    ]

    if zh:
        if promotable and not unmet_rows and not unassessed_rows:
            grounded_title = f"# 研究结论（冻结标准已满足：{len(promotable)} 个可晋级候选）"
            grounded_summary = f"依据同源程序证据表，以下候选满足全部冻结判据：{', '.join(promotable)}。"
        else:
            status_tag = "跨模型门槛未完全达标" if unmet_rows else "含未评估维度"
            if unmet_rows and unassessed_rows:
                status_tag = "冻结门槛未完全达标 · 含未评估维度"
            grounded_title = f"# 研究结论（{status_tag}）"
            parts = []
            if not promotable:
                parts.append("依据同源程序证据表，本轮尚无候选满足全部冻结跨模型晋级判据（可晋级候选数：0）。")
            else:
                parts.append(f"依据同源程序证据表，满足结构门槛候选：{', '.join(promotable)}，但仍存在未评估维度。")
            if unmet_bits:
                parts.append("未达标项（UNMET）：" + "；".join(unmet_bits) + "。")
            if unassessed_bits:
                parts.append("未评估项（UNASSESSED）：" + "；".join(unassessed_bits) + "。")
            if no_thr_bits:
                parts.append("无冻结通过线的实测分值（仅展示数值与来源，不判 MET）：" + "；".join(no_thr_bits) + "。")
            grounded_summary = " ".join(parts)
        grounded_core = grounded_summary
        hyp_heading = "## 假设与下一步建议"
    else:
        if promotable and not unmet_rows and not unassessed_rows:
            grounded_title = f"# Research Findings (Frozen Criteria Met: {len(promotable)} Promotable)"
            grounded_summary = f"Per the programmatic evidence table, promotable candidates meeting all frozen gates: {', '.join(promotable)}."
        else:
            status_tag = "Frozen Criteria Unmet / Unassessed Dimensions"
            grounded_title = f"# Research Findings ({status_tag})"
            parts = []
            if not promotable:
                parts.append("Per the programmatic evidence table, 0 candidates satisfied all frozen cross-model promotion criteria.")
            else:
                parts.append(f"Per the programmatic evidence table, structure-passing candidates: {', '.join(promotable)}, with unassessed dimensions remaining.")
            if unmet_bits:
                parts.append("UNMET: " + "; ".join(unmet_bits) + ".")
            if unassessed_bits:
                parts.append("UNASSESSED: " + "; ".join(unassessed_bits) + ".")
            if no_thr_bits:
                parts.append("Observed without frozen threshold (value + source only, not MET): " + "; ".join(no_thr_bits) + ".")
            grounded_summary = " ".join(parts)
        grounded_core = grounded_summary
        hyp_heading = "## Hypotheses & Next-Step Recommendations"

    # Preserve Lead's exploratory reasoning strictly in the Hypotheses / Next Steps section
    if overclaim_detected:
        title = grounded_title
        summary = grounded_summary
        core_conclusion = grounded_core
        exploratory_text = (
            (
                "以下为 Lead 探索性说明（已因与客观证据表冲突而自动隔离为假设／建议，不作为已证实结论）：\n"
                if zh
                else "Exploratory Lead notes (quarantined as hypotheses/recommendations because draft wording exceeded programmatic evidence table facts):\n"
            )
            + (draft_summary.strip() or draft_rationale.strip())
        )
    else:
        # Even without overclaim, keep title/summary strictly aligned with same-source evidence_table
        title = grounded_title
        summary = grounded_summary
        core_conclusion = draft_summary.strip() if draft_summary and draft_summary.strip() else grounded_core
        exploratory_text = draft_rationale.strip() if draft_rationale and draft_rationale.strip() != core_conclusion else ""

    return {
        "schema": "gx.grounded_presentation/1",
        "evidence_table_digest": evidence_table.get("evidence_table_digest"),
        "title": title,
        "summary": summary,
        "core_conclusion": core_conclusion,
        "hypotheses_heading": hyp_heading,
        "hypotheses_and_next_steps": exploratory_text,
        "overclaim_detected": overclaim_detected,
        "overclaim_findings": overclaims,
        "grounded_from_evidence_table": True,
    }


def render_evidence_table_markdown(evidence_table: Mapping[str, Any], *, zh: bool = True) -> str:
    rows = list(evidence_table.get("rows") or ())
    if not rows:
        return ""
    header = "## 客观证据表（同源事实）" if zh else "## Programmatic Evidence Table (Same-Source Facts)"
    cols = (
        "| 候选 | 维度 / 工具 | 指标 | 实测值 | 参照姿态 | 冻结判据 | 状态 | 来源原件 |"
        if zh
        else "| Candidate | Dimension / Tool | Metric | Observed | Ref Pose | Frozen Rule | Status | Source Artifact |"
    )
    lines = [header, "", cols, "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        rule = (
            f"{r['operator']} {r['threshold']} {r.get('unit', '')}".strip()
            if r.get("threshold") is not None and r.get("operator")
            else ("无冻结通过线" if zh else "No frozen cutoff")
        )
        val_txt = r.get("raw_display") or ("UNASSESSED" if r.get("value") is None else str(r.get("value")))
        ref_pose = r.get("reference_pose_ref") or "—"
        src = r.get("source_artifact_ref") or "—"
        dim_tool = f"{r.get('dimension', '')} · {r.get('capability', '')}".strip(" ·")
        lines.append(
            f"| {r.get('candidate', '')} | {dim_tool} | {r.get('metric_id', '')} | {val_txt} | {ref_pose} | {rule} | **{r.get('status', '')}** | {src} |"
        )
    lines.append("")
    digest = str(evidence_table.get("evidence_table_digest") or "")[:16]
    lines.append(
        (f"证据表摘要：`{digest}` · EC4 独立物理/可开发性不可覆盖跨模型姿态 RMSD 未达标。"
         if zh else f"Evidence table digest: `{digest}` · EC4 independent physics/developability never overrides an unmet pose RMSD gate.")
    )
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Zero-blocking async optional closeout audit (single per-run ticket)
# ---------------------------------------------------------------------------

def is_pure_template_restatement(text: str, evidence_table: Mapping[str, Any]) -> bool:
    """Return True if text merely restates template/measured facts with no free-text recommendation/attribution."""
    cleaned = (text or "").strip()
    if not cleaned:
        return True
    if detect_overclaims(cleaned, evidence_table):
        return False
    if _RECOMMENDATION_SIGNAL.search(cleaned):
        return False
    return True


def validate_verifier_comment(comment: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Enforce the single-actionable-comment contract for read-only Verifier closeout audit."""
    if not isinstance(comment, Mapping):
        return None
    sentence = str(comment.get("sentence") or "").strip()
    source_ref = str(comment.get("source_ref") or "").strip()
    narrowed = str(comment.get("narrowed_wording") or "").strip()
    if not (sentence and source_ref and narrowed):
        return None
    out: dict[str, Any] = {
        "sentence": sentence[:400],
        "source_ref": source_ref[:160],
        "narrowed_wording": narrowed[:400],
    }
    ec4_sug = comment.get("ec4_suggestion")
    if isinstance(ec4_sug, Mapping):
        changes_decision = bool(ec4_sug.get("changes_ranking_or_next_decision"))
        rationale = str(ec4_sug.get("rationale") or "").strip()
        # Never allow single-sequence Pro-Pro heuristic to assert runtime or synthesis verdict
        bad_heuristic = bool(_PRO_PRO_HEURISTIC.search(rationale) and _RUNTIME_OR_SYNTHESIS_ASSERTION.search(rationale))
        if changes_decision and rationale and not bad_heuristic:
            out["ec4_suggestion"] = {
                "changes_ranking_or_next_decision": True,
                "rationale": rationale[:300],
            }
    return out


def trigger_async_closeout_audit(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    trigger_kind: str,
    trigger_event_id: int | None,
    draft_text: str,
    draft_version: str,
    evidence_table: Mapping[str, Any],
    flag_overrides: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Persistently claim the unique per-run closeout audit ticket on an existing recommendation event.

    - Completely separate from `p0_fault_incidents` mid-run diagnostic quota.
    - Pure template restatement with no free-text recommendation/attribution -> 0 Verifier model calls.
    - Second trigger in the same run -> idempotent no-op (never claims a second audit).
    """
    if not upgrade_flags.evidence_table_and_async_audit(conn, run_id, overrides=flag_overrides):
        return None
    if conn.in_transaction:
        raise RuntimeError("trigger_async_closeout_audit must run outside an outer write transaction")

    et_digest = str(evidence_table.get("evidence_table_digest") or "")
    template_only = is_pure_template_restatement(draft_text, evidence_table)
    now = clock.now_iso()

    with store.transaction(conn, transaction_owner="CloseoutAudit", operation="claim_async_audit", run_id=run_id) as tx:
        ensure_tables(tx)
        existing = tx.execute(
            "SELECT * FROM p0_async_closeout_audits WHERE run_id=?", (run_id,)
        ).fetchone()
        if existing is not None:
            return {
                "audit_id": existing["audit_id"],
                "claimed": False,
                "status": existing["status"],
                "model_calls": int(existing["model_calls"] or 0),
                "draft_version": existing["draft_version"],
                "evidence_table_digest": existing["evidence_table_digest"],
            }
        audit_id = "aud_" + ids.sha256_of_obj([run_id, draft_version, et_digest])[:24]
        status = "SKIPPED_TEMPLATE_ONLY" if template_only else "QUEUED"
        model_calls = 0 if template_only else 1
        tx.execute(
            """INSERT INTO p0_async_closeout_audits(
                run_id, audit_id, status, trigger_event_id, trigger_kind,
                draft_version, evidence_table_digest, seat_category,
                model_calls, close_calls, telemetry_purpose, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                run_id,
                audit_id,
                status,
                trigger_event_id,
                trigger_kind,
                str(draft_version),
                et_digest,
                "evidence_audit",
                model_calls,
                0,
                TELEMETRY_PURPOSE,
                now,
                now,
            ),
        )
        store.append_event(
            tx,
            run_id=run_id,
            kind=EVENT_AUDIT_SKIPPED if template_only else EVENT_AUDIT_QUEUED,
            actor="gx:closeout_audit",
            subject_kind="closeout_audit",
            subject_id=audit_id,
            payload={
                "audit_id": audit_id,
                "status": status,
                "trigger_kind": trigger_kind,
                "trigger_event_id": trigger_event_id,
                "draft_version": str(draft_version),
                "evidence_table_digest": et_digest,
                "seat_category": "evidence_audit",
                "model_calls": model_calls,
                "telemetry_purpose": TELEMETRY_PURPOSE,
            },
        )
    metrics.record(
        "async_closeout_audit_trigger",
        run_id=run_id,
        telemetry_purpose=TELEMETRY_PURPOSE,
        audit_id=audit_id,
        status=status,
        model_calls=model_calls,
    )
    return {
        "audit_id": audit_id,
        "claimed": True,
        "status": status,
        "model_calls": model_calls,
        "seat_category": "evidence_audit",
        "draft_version": str(draft_version),
        "evidence_table_digest": et_digest,
        "telemetry_purpose": TELEMETRY_PURPOSE,
    }


def complete_async_closeout_audit(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    audit_id: str,
    draft_version: str,
    evidence_table_digest: str,
    actionable_comment: Mapping[str, Any] | None = None,
    timed_out: bool = False,
) -> dict[str, Any]:
    """Record the asynchronous Verifier completion (or timeout) bound to `(draft_version, evidence_table_digest)`."""
    now = clock.now_iso()
    validated = None if timed_out else validate_verifier_comment(actionable_comment)
    new_status = "TIMED_OUT" if timed_out else "COMPLETED"
    with store.transaction(conn, transaction_owner="CloseoutAudit", operation="complete_async_audit", run_id=run_id) as tx:
        ensure_tables(tx)
        row = tx.execute(
            "SELECT * FROM p0_async_closeout_audits WHERE run_id=? AND audit_id=?", (run_id, audit_id)
        ).fetchone()
        if row is None:
            raise ValueError(f"Unknown closeout audit {audit_id} for run {run_id}")
        if row["draft_version"] != str(draft_version) or row["evidence_table_digest"] != str(evidence_table_digest):
            new_status = "STALE"
            validated = None
        tx.execute(
            """UPDATE p0_async_closeout_audits
               SET status=?, actionable_comment_json=?, completed_at=?, updated_at=?
               WHERE run_id=? AND audit_id=?""",
            (
                new_status,
                ids.canonical_json(validated) if validated is not None else None,
                now,
                now,
                run_id,
                audit_id,
            ),
        )
        store.append_event(
            tx,
            run_id=run_id,
            kind=EVENT_AUDIT_COMPLETED,
            actor="gx:closeout_audit",
            subject_kind="closeout_audit",
            subject_id=audit_id,
            payload={
                "audit_id": audit_id,
                "status": new_status,
                "draft_version": str(draft_version),
                "evidence_table_digest": str(evidence_table_digest),
                "has_actionable_comment": validated is not None,
                "telemetry_purpose": TELEMETRY_PURPOSE,
            },
        )
    metrics.record(
        "async_closeout_audit_completed",
        run_id=run_id,
        telemetry_purpose=TELEMETRY_PURPOSE,
        audit_id=audit_id,
        status=new_status,
    )
    return {
        "audit_id": audit_id,
        "status": new_status,
        "actionable_comment": validated,
    }


def consume_for_closeout(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    current_draft_version: str,
    evidence_table: Mapping[str, Any],
    draft_title: str | None = None,
    draft_summary: str = "",
    draft_rationale: str = "",
    zh: bool = True,
    flag_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Zero-blocking closeout hook called on `gx_close_run`.

    Guarantees:
    - `wait_ms == 0` and `extra_model_calls == 0` in ALL cases (pending, timed out, stale,
      mismatched digest, or 2nd `gx_close_run` call).
    - Always returns the same-source `grounded_presentation` so title, summary, and conclusion
      can never contradict `evidence_table`.
    """
    grounded = enforce_evidence_grounded_presentation(
        draft_title=draft_title,
        draft_summary=draft_summary,
        draft_rationale=draft_rationale,
        evidence_table=evidence_table,
        zh=zh,
    )
    et_digest = str(evidence_table.get("evidence_table_digest") or "")
    if not upgrade_flags.evidence_table_and_async_audit(conn, run_id, overrides=flag_overrides):
        return {
            "enabled": False,
            "wait_ms": 0,
            "extra_model_calls": 0,
            "adopted_comment": None,
            "grounded_presentation": grounded,
        }

    adopted_comment = None
    audit_status = "NOT_TRIGGERED"
    bypass_reason = None
    close_call_num = 1
    now = clock.now_iso()

    def _consume_tx(tx: sqlite3.Connection) -> None:
        nonlocal adopted_comment, audit_status, bypass_reason, close_call_num
        ensure_tables(tx)
        row = tx.execute("SELECT * FROM p0_async_closeout_audits WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            bypass_reason = "no_async_audit_claimed"
            return
        close_call_num = int(row["close_calls"] or 0) + 1
        tx.execute(
            "UPDATE p0_async_closeout_audits SET close_calls=?, updated_at=? WHERE run_id=?",
            (close_call_num, now, run_id),
        )
        audit_status = str(row["status"])
        if close_call_num >= 2:
            bypass_reason = "second_close_run_zero_wait"
        elif audit_status != "COMPLETED":
            bypass_reason = f"audit_status_{audit_status.lower()}_zero_wait"
        elif row["draft_version"] != str(current_draft_version):
            bypass_reason = "draft_version_changed_zero_wait"
        elif row["evidence_table_digest"] != et_digest:
            bypass_reason = "evidence_table_digest_changed_zero_wait"
        else:
            raw_c = row["actionable_comment_json"]
            adopted_comment = json.loads(raw_c) if raw_c else None

        if bypass_reason:
            store.append_event(
                tx,
                run_id=run_id,
                kind=EVENT_AUDIT_BYPASSED_ZERO_WAIT,
                actor="gx:closeout_audit",
                subject_kind="closeout_audit",
                subject_id=row["audit_id"],
                payload={
                    "audit_id": row["audit_id"],
                    "reason": bypass_reason,
                    "close_call_num": close_call_num,
                    "wait_ms": 0,
                    "extra_model_calls": 0,
                    "overclaim_corrected_programmatically": grounded["overclaim_detected"],
                    "telemetry_purpose": TELEMETRY_PURPOSE,
                },
            )

    if conn.in_transaction:
        _consume_tx(conn)
    else:
        with store.transaction(conn, transaction_owner="CloseoutAudit", operation="consume_closeout_audit", run_id=run_id) as tx:
            _consume_tx(tx)

    metrics.record(
        "async_closeout_audit_closeout",
        run_id=run_id,
        telemetry_purpose=TELEMETRY_PURPOSE,
        audit_status=audit_status,
        close_call_num=close_call_num,
        wait_ms=0,
        extra_model_calls=0,
        overclaim_detected=grounded["overclaim_detected"],
    )
    return {
        "enabled": True,
        "audit_status": audit_status,
        "close_call_num": close_call_num,
        "wait_ms": 0,
        "extra_model_calls": 0,
        "adopted_comment": adopted_comment,
        "bypass_reason": bypass_reason,
        "grounded_presentation": grounded,
    }
